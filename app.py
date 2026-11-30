#!/usr/bin/env python3
"""
경기도교육청 기계설비 사내 전용 웹 서비스 (FastAPI + SQLite + 모바일/PC 반응형 웹 UI).

제공 엔드포인트:
- GET   /                 : 공고 보드 + 즉석 계산기 + S2B/자체 등록 반응형 웹 UI
- GET   /api/notices      : 저장 공고 목록 조회 (우선순위·상태·검색어·마감여부 필터)
- POST  /api/sync         : 나라장터 실시간 수집 실행 (구간 분할 조회 및 기초금액 보완)
- POST  /api/notices      : S2B·교육청 자체 공고 직접 등록
- PATCH /api/notices/{id} : 투찰 상태 및 사내 메모·기초금액 수정
- GET   /api/health       : 서버 및 동기화 상태 점검
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

from bid_core import (
    DEFAULT_SYNC_DAYS,
    G2BApiError,
    KST,
    LWLT_UNDER_10EOK,
    VAT_DIVISOR,
    build_time_windows,
    calc_bid_options,
    classify_priority,
    configure_logger,
    enrich_bsis_amount,
    fetch_cnstwk_window,
    is_goe_mech,
    is_notice_closed,
    load_dotenv_file,
    normalize_g2b_notice,
    notice_sort_key,
    parse_int,
)

load_dotenv_file()
logger = configure_logger("goe_web_app")

# 앱 설정 및 검증 상수
MAX_LIST_LIMIT = 500
MAX_SYNC_DAYS = 12
MIN_SYNC_DAYS = 1
DEFAULT_API_SYNC_DAYS = 6
MIN_TEXT_LENGTH = 2
MIN_LWLT_RATE = 50.0
MAX_LWLT_RATE = 100.0
ALLOWED_PATCH_COLUMNS: frozenset[str] = frozenset({"bid_status", "memo", "bssamt", "a_value"})

_sync_lock = threading.Lock()
_last_sync_info: dict[str, Any] = {"last_run": None, "fetched": 0, "saved": 0, "error": None}


def get_db_path() -> Path:
    """환경변수 DB_PATH에서 SQLite 파일 경로를 조회한다."""
    return Path(os.environ.get("DB_PATH", "goe_bid_web.db"))


def get_city_config() -> tuple[str, list[str]]:
    """환경변수에서 기준 관내 시·군과 인접 시·군 목록을 읽어 반환한다."""
    my_city = os.environ.get("MY_CITY", "파주시").strip() or "파주시"
    neighbor_cities = [
        city.strip()
        for city in os.environ.get("NEIGHBOR_CITIES", "고양시,김포시").split(",")
        if city.strip()
    ]
    return my_city, neighbor_cities


@contextmanager
def db_session() -> Generator[sqlite3.Connection, None, None]:
    """트랜잭션 커밋/롤백과 연결 종료(close)를 모두 보장하는 SQLite 세션 컨텍스트 매니저."""
    conn = sqlite3.connect(get_db_path())
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """공고 저장용 SQLite 테이블과 조회 인덱스를 초기화한다."""
    with db_session() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_system TEXT NOT NULL DEFAULT 'G2B',
                bid_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL,
                agency TEXT NOT NULL,
                region TEXT DEFAULT '경기도',
                close_dt TEXT DEFAULT '',
                bssamt INTEGER DEFAULT 0,
                presmpt_prce INTEGER DEFAULT 0,
                a_value INTEGER DEFAULT 0,
                lwlt_rate REAL DEFAULT 89.745,
                priority INTEGER DEFAULT 3,
                priority_label TEXT DEFAULT '3순위 (2억 초과·광역)',
                is_revised INTEGER DEFAULT 0,
                bid_status TEXT DEFAULT 'TODO',
                memo TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_notices_priority_close ON notices(priority, close_dt)")


def sync_from_g2b(days: int = DEFAULT_API_SYNC_DAYS) -> dict[str, Any]:
    """나라장터 API에서 최근 지정 일수만큼 경기도교육청 기계설비 공고를 수집하여 DB에 반영한다."""
    api_key = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if not api_key:
        raise G2BApiError(
            "환경변수 DATA_GO_KR_API_KEY가 설정되어 있지 않습니다. "
            ".env 파일 또는 서버 환경변수에 공공데이터포털 일반인증키를 등록해 주세요.",
            is_auth_error=True,
        )

    if not _sync_lock.acquire(blocking=False):
        return {"status": "already_running", **_last_sync_info}

    try:
        my_city, neighbor_cities = get_city_config()
        now_kst = datetime.now(KST).replace(second=0, microsecond=0)
        now_iso = now_kst.strftime("%Y-%m-%d %H:%M:%S")
        windows = build_time_windows(now_kst=now_kst, total_days=min(max(days, MIN_SYNC_DAYS), DEFAULT_SYNC_DAYS))

        raw_items: list[dict[str, Any]] = []
        with requests.Session() as session:
            for start_dt, end_dt in windows:
                raw_items.extend(
                    fetch_cnstwk_window(
                        session=session,
                        api_key=api_key,
                        start_dt=start_dt,
                        end_dt=end_dt,
                        logger=logger,
                    )
                )

            matched = [it for it in raw_items if is_goe_mech(it)]
            saved = 0

            with db_session() as conn:
                for it in matched:
                    ntce_no = str(it.get("bidNtceNo") or "").strip()
                    if not ntce_no:
                        continue
                    ntce_ord = str(it.get("bidNtceOrd") or "000").strip().zfill(3)
                    bssamt = parse_int(it.get("bssamt"))
                    a_val = parse_int(it.get("bidPrceCalclAYnAmt"))
                    bssamt, a_val = enrich_bsis_amount(
                        session=session,
                        api_key=api_key,
                        ntce_no=ntce_no,
                        ntce_ord=ntce_ord,
                        bssamt=bssamt,
                        a_val=a_val,
                        logger=logger,
                    )

                    normalized = normalize_g2b_notice(
                        item=it,
                        bssamt=bssamt,
                        a_val=a_val,
                        my_city=my_city,
                        neighbor_cities=neighbor_cities,
                        updated_at=now_iso,
                    )
                    if normalized is None:
                        continue

                    conn.execute(
                        """
                        INSERT INTO notices (
                            source_system, bid_key, title, agency, region, close_dt,
                            bssamt, presmpt_prce, a_value, lwlt_rate, priority, priority_label,
                            is_revised, detail_url, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(bid_key) DO UPDATE SET
                            title = excluded.title,
                            agency = excluded.agency,
                            region = excluded.region,
                            close_dt = excluded.close_dt,
                            bssamt = CASE WHEN excluded.bssamt > 0 THEN excluded.bssamt ELSE notices.bssamt END,
                            presmpt_prce = CASE WHEN excluded.presmpt_prce > 0 THEN excluded.presmpt_prce ELSE notices.presmpt_prce END,
                            a_value = CASE WHEN excluded.a_value > 0 THEN excluded.a_value ELSE notices.a_value END,
                            lwlt_rate = excluded.lwlt_rate,
                            priority = excluded.priority,
                            priority_label = excluded.priority_label,
                            is_revised = excluded.is_revised,
                            detail_url = CASE WHEN excluded.detail_url != '' THEN excluded.detail_url ELSE notices.detail_url END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            normalized["source_system"],
                            normalized["bid_key"],
                            normalized["title"],
                            normalized["agency"],
                            normalized["region"],
                            normalized["close_dt"],
                            normalized["bssamt"],
                            normalized["presmpt_prce"],
                            normalized["a_value"],
                            normalized["lwlt_rate"],
                            normalized["priority"],
                            normalized["priority_label"],
                            normalized["is_revised"],
                            normalized["detail_url"],
                            now_iso,
                        ),
                    )
                    saved += 1

        _last_sync_info.update({"last_run": now_iso, "fetched": len(raw_items), "saved": saved, "error": None})
        logger.info("나라장터 동기화 성공: 전체 %d건 조회 / %d건 DB 반영", len(raw_items), saved)
        return {"status": "ok", **_last_sync_info}
    except Exception as exc:
        _last_sync_info["error"] = str(exc)
        logger.error("나라장터 동기화 실패 [%s]: %s", type(exc).__name__, exc, exc_info=True)
        raise
    finally:
        _sync_lock.release()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """애플리케이션 시작 시 데이터베이스 스키마를 준비한다."""
    init_db()
    yield


app = FastAPI(title="경기도교육청 기계설비 사내 입찰 웹", lifespan=lifespan)


class ManualNoticeCreate(BaseModel):
    """S2B 또는 자체 공고 수동 등록 요청 스키마."""

    source_system: Literal["S2B", "GOE", "MANUAL"] = "S2B"
    bid_no: str = Field(..., min_length=MIN_TEXT_LENGTH)
    title: str = Field(..., min_length=MIN_TEXT_LENGTH)
    agency: str = Field(..., min_length=MIN_TEXT_LENGTH)
    region: str = "경기도"
    close_dt: str = ""
    bssamt: int = Field(..., ge=0)
    a_value: int = Field(default=0, ge=0)
    lwlt_rate: float = Field(default=LWLT_UNDER_10EOK, ge=MIN_LWLT_RATE, le=MAX_LWLT_RATE)
    detail_url: str = ""
    memo: str = ""

    @field_validator("detail_url")
    @classmethod
    def validate_detail_url(cls, value: str) -> str:
        """원문 링크가 비어 있지 않다면 http:// 또는 https:// 스킴만 허용한다."""
        cleaned = value.strip()
        if cleaned and not cleaned.startswith(("http://", "https://")):
            raise ValueError("원문 링크는 http:// 또는 https://로 시작해야 합니다.")
        return cleaned


class NoticePatch(BaseModel):
    """공고 상태·메모·금액 부분 수정 요청 스키마."""

    bid_status: Literal["TODO", "BIDDED", "SKIP"] | None = None
    memo: str | None = None
    bssamt: int | None = Field(default=None, ge=0)
    a_value: int | None = Field(default=None, ge=0)


@app.get("/api/health")
def health() -> dict[str, Any]:
    """서버 가동 상태와 기준 도시 및 최근 동기화 정보를 반환한다."""
    my_city, _ = get_city_config()
    return {"status": "ok", "my_city": my_city, "sync": _last_sync_info}


@app.get("/api/notices")
def api_list_notices(
    priority: int | None = Query(default=None, ge=1, le=3),
    bid_status: Literal["TODO", "BIDDED", "SKIP"] | None = Query(default=None),
    include_closed: bool = Query(default=True),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    """조건에 맞는 공고 목록을 진행 중 공고 우선 순서로 정렬하여 반환한다."""
    my_city, _ = get_city_config()
    clauses = ["1=1"]
    params: list[Any] = []
    if priority:
        clauses.append("priority = ?")
        params.append(priority)
    if bid_status:
        clauses.append("bid_status = ?")
        params.append(bid_status)
    if q:
        clauses.append("(title LIKE ? OR agency LIKE ? OR region LIKE ? OR memo LIKE ?)")
        like = f"%{q.strip()}%"
        params.extend([like, like, like, like])

    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM notices WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
            [*params, MAX_LIST_LIMIT],
        ).fetchall()

    now_kst = datetime.now(KST)
    items: list[dict[str, Any]] = []
    for row in rows:
        entry = dict(row)
        closed = is_notice_closed(entry.get("close_dt") or "", now_kst=now_kst)
        if not include_closed and closed:
            continue
        entry["is_closed"] = 1 if closed else 0
        entry["options"] = calc_bid_options(entry["bssamt"], entry["a_value"], entry["lwlt_rate"])
        items.append(entry)

    items.sort(key=lambda x: notice_sort_key(x, now_kst=now_kst))
    return {"my_city": my_city, "sync": _last_sync_info, "total": len(items), "items": items}


@app.post("/api/sync")
def api_sync(days: int = Query(default=DEFAULT_API_SYNC_DAYS, ge=MIN_SYNC_DAYS, le=MAX_SYNC_DAYS)) -> dict[str, Any]:
    """나라장터 공고 동기화를 실행하고 결과를 반환한다."""
    try:
        return sync_from_g2b(days=days)
    except G2BApiError as api_err:
        status_code = 400 if api_err.is_auth_error else 502
        raise HTTPException(status_code=status_code, detail=str(api_err)) from api_err
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"나라장터 동기화 중 서버 오류가 발생했습니다: {exc}",
        ) from exc


@app.post("/api/notices")
def api_create_notice(payload: ManualNoticeCreate) -> dict[str, Any]:
    """S2B 또는 자체 입찰공고를 수동으로 등록하거나 갱신한다."""
    my_city, neighbor_cities = get_city_config()
    bid_key = f"{payload.source_system}-{payload.bid_no.strip()}"
    prio, prio_label = classify_priority(
        bssamt=payload.bssamt,
        region=payload.region,
        agency=payload.agency,
        title=payload.title,
        my_city=my_city,
        neighbor_cities=neighbor_cities,
    )
    now_iso = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO notices (
                source_system, bid_key, title, agency, region, close_dt,
                bssamt, presmpt_prce, a_value, lwlt_rate, priority, priority_label,
                memo, detail_url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(bid_key) DO UPDATE SET
                title = excluded.title,
                agency = excluded.agency,
                region = excluded.region,
                close_dt = excluded.close_dt,
                bssamt = excluded.bssamt,
                presmpt_prce = excluded.presmpt_prce,
                a_value = excluded.a_value,
                lwlt_rate = excluded.lwlt_rate,
                priority = excluded.priority,
                priority_label = excluded.priority_label,
                memo = excluded.memo,
                detail_url = excluded.detail_url,
                updated_at = excluded.updated_at
            """,
            (
                payload.source_system,
                bid_key,
                payload.title.strip(),
                payload.agency.strip(),
                payload.region.strip(),
                payload.close_dt.strip(),
                payload.bssamt,
                round(payload.bssamt / VAT_DIVISOR),
                payload.a_value,
                payload.lwlt_rate,
                prio,
                prio_label,
                payload.memo.strip(),
                payload.detail_url.strip(),
                now_iso,
            ),
        )
    return {"status": "saved", "bid_key": bid_key}


@app.patch("/api/notices/{notice_id}")
def api_patch_notice(notice_id: int, payload: NoticePatch) -> dict[str, Any]:
    """지정된 공고의 투찰 상태, 메모 또는 금액 정보를 부분 수정한다."""
    raw_updates = payload.model_dump(exclude_none=True)
    safe_updates = {k: v for k, v in raw_updates.items() if k in ALLOWED_PATCH_COLUMNS}
    if not safe_updates:
        raise HTTPException(status_code=400, detail="수정할 항목이 없습니다.")

    set_clause = ", ".join(f"{col} = ?" for col in safe_updates)
    values = [*safe_updates.values(), datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), notice_id]

    with db_session() as conn:
        cur = conn.execute(f"UPDATE notices SET {set_clause}, updated_at = ? WHERE id = ?", values)
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="대상 공고를 찾을 수 없습니다.")
    return {"status": "updated"}


INDEX_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>경기도교육청 기계설비 입찰 비서</title>
<script src="https://cdn.tailwindcss.com/3.4.17"></script>
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen">
  <header class="sticky top-0 z-20 bg-white/95 backdrop-blur border-b border-slate-200">
    <div class="max-w-5xl mx-auto px-4 h-16 flex items-center justify-between gap-2">
      <div>
        <h1 class="text-base sm:text-lg font-bold text-slate-900">경기도교육청 기계설비 입찰 비서</h1>
        <p id="sub-status" class="text-xs text-slate-500">불러오는 중...</p>
      </div>
      <div class="flex items-center gap-2">
        <button id="btn-sync" type="button" class="px-3.5 py-2 rounded-lg text-xs sm:text-sm font-semibold bg-blue-700 text-white hover:bg-blue-800 transition">
          나라장터 새로고침
        </button>
        <button id="btn-open-add" type="button" class="px-3 py-2 rounded-lg text-xs sm:text-sm font-semibold border border-slate-300 bg-white hover:bg-slate-50">
          + S2B/자체 등록
        </button>
      </div>
    </div>
  </header>

  <main class="max-w-5xl mx-auto px-4 py-5 space-y-4">
    <div class="bg-white border border-slate-200 rounded-xl p-3.5 space-y-2.5">
      <div class="grid grid-cols-1 sm:grid-cols-4 gap-2.5">
        <input id="q" type="text" placeholder="학교명, 교육지원청, 공고명, 메모 검색..." class="sm:col-span-2 px-3 py-2 text-sm rounded-lg border border-slate-300" />
        <select id="prio" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">우선순위: 전체</option>
          <option value="1">1순위 (관내 소액)</option>
          <option value="2">2순위 (도내 소액)</option>
          <option value="3">3순위 (2억 초과)</option>
        </select>
        <select id="st" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">상태: 전체</option>
          <option value="TODO">미투찰</option>
          <option value="BIDDED">투찰완료</option>
          <option value="SKIP">패스</option>
        </select>
      </div>
      <label class="inline-flex items-center gap-1.5 text-xs text-slate-600 cursor-pointer select-none">
        <input id="hide-closed" type="checkbox" checked class="rounded border-slate-300 text-blue-700" />
        <span>마감된 공고 숨기기 (진행 중 공고만 보기)</span>
      </label>
    </div>

    <div id="list" class="space-y-3"></div>
  </main>

  <div id="add-modal" class="fixed inset-0 z-30 hidden items-center justify-center bg-slate-900/50 p-4">
    <form id="add-form" class="bg-white rounded-2xl max-w-lg w-full p-5 space-y-3 shadow-xl">
      <div class="flex items-center justify-between border-b pb-2.5">
        <h2 class="font-bold text-base">S2B · 자체 입찰 공고 등록</h2>
        <button type="button" id="btn-close-add" class="text-slate-400 hover:text-slate-700 text-lg">✕</button>
      </div>
      <div class="grid grid-cols-2 gap-2.5">
        <select id="a-src" class="px-3 py-2 text-sm border rounded-lg"><option value="S2B">학교장터 (S2B)</option><option value="GOE">교육청 자체</option><option value="MANUAL">기타</option></select>
        <input id="a-no" required minlength="2" placeholder="공고번호 (예: S2B-2026-01)" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <input id="a-title" required minlength="2" placeholder="공고명 *" class="w-full px-3 py-2 text-sm border rounded-lg" />
      <div class="grid grid-cols-2 gap-2.5">
        <input id="a-agency" required minlength="2" placeholder="수요기관명 (예: 파주교육지원청)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-region" value="경기도" placeholder="지역제한" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <div class="grid grid-cols-3 gap-2.5">
        <input id="a-bssamt" type="number" min="0" required placeholder="기초금액(원)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-aval" type="number" min="0" value="0" placeholder="A값(원)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-lwlt" type="number" step="0.001" min="50" max="100" value="89.745" placeholder="하한율(%)" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <input id="a-close" placeholder="마감일시 (예: 2026-12-10 10:00)" class="w-full px-3 py-2 text-sm border rounded-lg" />
      <input id="a-url" placeholder="원문 링크 (https://...)" class="w-full px-3 py-2 text-sm border rounded-lg" />
      <textarea id="a-memo" rows="2" placeholder="사내 메모" class="w-full px-3 py-2 text-sm border rounded-lg"></textarea>
      <div class="flex justify-end gap-2 pt-2">
        <button type="submit" class="px-4 py-2 rounded-lg text-sm font-semibold bg-blue-700 text-white hover:bg-blue-800">저장</button>
      </div>
    </form>
  </div>

  <div id="toast" class="fixed bottom-5 right-5 z-40 hidden bg-slate-900 text-white text-xs px-4 py-2.5 rounded-lg shadow-lg"></div>

<script>
const showToast = (msg) => {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.remove('hidden');
  setTimeout(() => el.classList.add('hidden'), 2600);
};
const formatWon = (n) => Number(n || 0).toLocaleString('ko-KR') + '원';
const escapeHtml = (s) => String(s || '')
  .replace(/&/g, '&amp;')
  .replace(/</g, '&lt;')
  .replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;')
  .replace(/'/g, '&#39;');
const sanitizeUrl = (rawUrl) => {
  const trimmed = String(rawUrl || '').trim();
  if (!trimmed) return '';
  try {
    const parsed = new URL(trimmed, window.location.origin);
    return (parsed.protocol === 'http:' || parsed.protocol === 'https:') ? parsed.href : '';
  } catch {
    return '';
  }
};

async function loadNotices() {
  try {
    const params = new URLSearchParams();
    const q = document.getElementById('q').value.trim();
    const prio = document.getElementById('prio').value;
    const st = document.getElementById('st').value;
    const hideClosed = document.getElementById('hide-closed').checked;
    if (q) params.set('q', q);
    if (prio) params.set('priority', prio);
    if (st) params.set('bid_status', st);
    params.set('include_closed', hideClosed ? 'false' : 'true');

    const res = await fetch('/api/notices?' + params.toString());
    if (!res.ok) throw new Error('목록을 불러오지 못했습니다.');
    const data = await res.json();
    document.getElementById('sub-status').textContent =
      `기준 지역: ${data.my_city} · 표시 ${data.total}건 · 최근 동기화: ${data.sync.last_run || '아직 없음 (새로고침 클릭)'}`;

    const list = document.getElementById('list');
    if (!data.items.length) {
      list.innerHTML = `<div class="bg-white border border-dashed border-slate-300 rounded-xl p-10 text-center text-sm text-slate-500">
        표시할 공고가 없습니다. 우측 상단 <strong>나라장터 새로고침</strong>을 누르거나 필터를 변경해 보세요.
      </div>`;
      return;
    }

    list.innerHTML = data.items.map((n) => {
      const pCls = n.priority === 1 ? 'bg-blue-700 text-white' : (n.priority === 2 ? 'bg-teal-700 text-white' : 'bg-slate-200 text-slate-700');
      const cardBg = n.is_closed ? 'opacity-70 bg-slate-50/80' : 'bg-white';
      const opts = (n.options || []).map((o) => `
        <div class="flex items-center justify-between text-xs py-1 border-t border-slate-100">
          <span class="text-slate-600">${escapeHtml(o.label)} (${escapeHtml(o.rate)}%)</span>
          <div class="flex items-center gap-2">
            <strong class="font-mono text-blue-800">${formatWon(o.price)}</strong>
            <button type="button" data-copy-price="${escapeHtml(o.price)}" class="px-2 py-0.5 rounded border border-slate-300 hover:bg-slate-100">복사</button>
          </div>
        </div>`).join('');
      const safeDetailUrl = sanitizeUrl(n.detail_url);
      return `
        <article class="${cardBg} border border-slate-200 rounded-xl p-4 space-y-2 shadow-sm">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="px-2 py-0.5 rounded text-xs font-bold ${pCls}">${escapeHtml(n.priority_label)}</span>
              <span class="px-2 py-0.5 rounded text-xs font-semibold bg-slate-100 text-slate-700">${escapeHtml(n.source_system)}</span>
              ${n.is_revised ? '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-100 text-rose-700">정정</span>' : ''}
              ${n.is_closed ? '<span class="px-2 py-0.5 rounded text-xs font-bold bg-slate-600 text-white">마감됨</span>' : ''}
              <span class="text-xs text-slate-400">${escapeHtml(n.bid_key)}</span>
            </div>
            <select data-notice-id="${n.id}" data-action="status" class="text-xs border rounded-md px-2 py-1 bg-slate-50 font-semibold">
              <option value="TODO" ${n.bid_status === 'TODO' ? 'selected' : ''}>미투찰</option>
              <option value="BIDDED" ${n.bid_status === 'BIDDED' ? 'selected' : ''}>투찰완료</option>
              <option value="SKIP" ${n.bid_status === 'SKIP' ? 'selected' : ''}>패스</option>
            </select>
          </div>
          <h3 class="font-bold text-slate-900 text-base">${escapeHtml(n.title)}</h3>
          <div class="text-xs text-slate-600 flex flex-wrap gap-x-3 gap-y-1">
            <span><strong>기관:</strong> ${escapeHtml(n.agency)}</span>
            <span><strong>지역:</strong> ${escapeHtml(n.region)}</span>
            <span><strong>마감:</strong> ${escapeHtml(n.close_dt || '-')}</span>
            <span><strong>기초:</strong> ${formatWon(n.bssamt)} (A값 ${formatWon(n.a_value)} · 하한 ${escapeHtml(n.lwlt_rate)}%)</span>
          </div>
          ${opts ? `<div class="pt-1">${opts}</div>` : '<p class="text-xs text-amber-700">기초금액 미발표 공고 (추후 새로고침으로 자동 반영)</p>'}
          <div class="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-100 text-xs">
            <input type="text" value="${escapeHtml(n.memo)}" placeholder="사내 공유 메모 입력..." data-notice-id="${n.id}" data-action="memo" class="flex-1 min-w-[180px] px-2 py-1 border border-slate-200 rounded text-xs bg-white" />
            ${safeDetailUrl ? `<a href="${escapeHtml(safeDetailUrl)}" target="_blank" rel="noopener noreferrer" class="font-semibold text-blue-700 underline whitespace-nowrap">나라장터 원문 →</a>` : ''}
          </div>
        </article>`;
    }).join('');
  } catch (err) {
    showToast('오류: ' + err.message);
  }
}

document.addEventListener('click', (e) => {
  const copyBtn = e.target.closest('[data-copy-price]');
  if (copyBtn) {
    const val = copyBtn.getAttribute('data-copy-price');
    if (navigator.clipboard) navigator.clipboard.writeText(val);
    showToast(formatWon(val) + ' 복사됨');
  }
});

document.addEventListener('change', async (e) => {
  const target = e.target.closest('[data-notice-id]');
  if (!target) return;
  const id = target.getAttribute('data-notice-id');
  const action = target.getAttribute('data-action');
  const body = action === 'status' ? { bid_status: target.value } : { memo: target.value };
  try {
    const res = await fetch('/api/notices/' + id, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(errData.detail || '저장에 실패했습니다.');
    }
    showToast(action === 'status' ? '상태가 변경되었습니다.' : '메모가 저장되었습니다.');
  } catch (err) {
    showToast('오류: ' + err.message);
  }
});

document.getElementById('btn-sync').addEventListener('click', async (e) => {
  const btn = e.target;
  btn.disabled = true;
  btn.textContent = '수집 중...';
  try {
    const res = await fetch('/api/sync?days=12', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || '동기화 오류');
    showToast(`수집 완료: 전체 ${data.fetched}건 중 경기도교육청 기계설비 ${data.saved}건 반영`);
    await loadNotices();
  } catch (err) {
    showToast('오류: ' + err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '나라장터 새로고침';
  }
});

const modal = document.getElementById('add-modal');
document.getElementById('btn-open-add').onclick = () => { modal.classList.remove('hidden'); modal.classList.add('flex'); };
document.getElementById('btn-close-add').onclick = () => { modal.classList.add('hidden'); modal.classList.remove('flex'); };
document.getElementById('add-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    const payload = {
      source_system: document.getElementById('a-src').value,
      bid_no: document.getElementById('a-no').value.trim(),
      title: document.getElementById('a-title').value.trim(),
      agency: document.getElementById('a-agency').value.trim(),
      region: document.getElementById('a-region').value.trim(),
      bssamt: Number(document.getElementById('a-bssamt').value),
      a_value: Number(document.getElementById('a-aval').value) || 0,
      lwlt_rate: Number(document.getElementById('a-lwlt').value) || 89.745,
      close_dt: document.getElementById('a-close').value.trim(),
      detail_url: document.getElementById('a-url').value.trim(),
      memo: document.getElementById('a-memo').value.trim(),
    };
    const res = await fetch('/api/notices', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      const errData = await res.json().catch(() => ({}));
      throw new Error(typeof errData.detail === 'string' ? errData.detail : '입력값을 확인해 주세요.');
    }
    e.target.reset();
    modal.classList.add('hidden');
    modal.classList.remove('flex');
    showToast('새 공고가 저장되었습니다.');
    await loadNotices();
  } catch (err) {
    showToast('등록 실패: ' + err.message);
  }
});

['q', 'prio', 'st'].forEach((id) => document.getElementById(id).addEventListener('input', loadNotices));
document.getElementById('hide-closed').addEventListener('change', loadNotices);
loadNotices();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """내장 모바일/PC 반응형 입찰 대시보드 HTML을 반환한다."""
    return INDEX_HTML
