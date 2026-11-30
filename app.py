#!/usr/bin/env python3
"""
경기도교육청 기계설비 사내 전용 웹 서비스 (FastAPI + SQLite + 모바일/PC 웹 UI)

어디서나 접속 가능한 단일 웹 서버 앱:
  - /                     : 공고 보드 + S2B/자체 등록 폼 + A값 반영 ±3% 계산기 웹 UI
  - GET  /api/notices     : DB 저장 공고 조회 (우선순위/검색/상태 필터)
  - POST /api/sync        : 나라장터(BidPublicInfoService02 + BsisAmount02) 실시간 수집 실행
  - POST /api/notices     : S2B·자체 공고 웹에서 직접 등록
  - PATCH /api/notices/id : 투찰 상태(미투찰/투찰완료/패스) 및 사내 메모 저장
  - GET  /api/health      : 서버 상태 확인

로컬 실행:
  pip install -r requirements.txt
  export DATA_GO_KR_API_KEY="발급받은_일반인증키"
  export MY_CITY="파주시"
  uvicorn app:app --host 0.0.0.0 --port 8000

클라우드 배포 (Render / Railway / Docker):
  GitHub에 올리고 환경변수 DATA_GO_KR_API_KEY, MY_CITY만 설정하면 즉시 HTTPS 웹 주소 발급
"""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

KST = timezone(timedelta(hours=9))
DB_PATH = Path(os.environ.get("DB_PATH", "goe_bid_web.db"))
API_KEY = os.environ.get("DATA_GO_KR_API_KEY", "")
MY_CITY = os.environ.get("MY_CITY", "파주시")
NEIGHBOR_CITIES = [c.strip() for c in os.environ.get("NEIGHBOR_CITIES", "고양시,김포시").split(",") if c.strip()]

BID_NOTICE_BASE = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02"
OP_CNSTWK = "getBidPblancListInfoCnstwk02"
OP_BSIS = "getBidPblancListInfoCnstwkBsisAmount02"

LWLT_UNDER_10EOK = 89.745
LWLT_10_TO_50EOK = 88.745

GOE_KEYWORDS = (
    "경기도교육청", "수원교육지원청", "성남교육지원청", "의정부교육지원청", "안양과천교육지원청",
    "부천교육지원청", "광명교육지원청", "동두천양주교육지원청", "안산교육지원청", "고양교육지원청",
    "구리남양주교육지원청", "여주교육지원청", "화성오산교육지원청", "광주하남교육지원청", "양평교육지원청",
    "이천교육지원청", "용인교육지원청", "안성교육지원청", "김포교육지원청", "시흥교육지원청",
    "파주교육지원청", "연천교육지원청", "포천교육지원청", "가평교육지원청", "평택교육지원청", "군포의왕교육지원청",
)
INCLUDE_MECH = ("기계설비", "기계가스", "기계공사", "가스설비", "가스배관", "급식실 환기", "조리실 환기", "환기설비", "냉난방", "보일러", "급수배관", "공조")
EXCLUDE_OTHER = ("전기공사", "전기 공사", "소방공사", "소방설비공사", "통신공사", "건축공사", "철거공사", "철거 및", "부대공사")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("goe_web_app")

_sync_lock = threading.Lock()
_last_sync_info: dict[str, Any] = {"last_run": None, "fetched": 0, "saved": 0, "error": None}


# ---------------------------------------------------------------------------
# SQLite 초기화 및 헬퍼
# ---------------------------------------------------------------------------

def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute("""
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
                priority_label TEXT DEFAULT '3순위 (광역 경쟁)',
                is_revised INTEGER DEFAULT 0,
                bid_status TEXT DEFAULT 'TODO',
                memo TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
        """)
        conn.commit()


def _parse_int(v: Any) -> int:
    if v in (None, "", "-"):
        return 0
    try:
        return int(float(str(v).replace(",", "").strip()))
    except ValueError:
        return 0


def _parse_float(v: Any) -> float | None:
    if v in (None, "", "-"):
        return None
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def is_goe_mech(item: dict[str, Any]) -> bool:
    agency = f"{item.get('ntceInsttNm') or ''} {item.get('dminsttNm') or ''}"
    if not any(kw in agency for kw in GOE_KEYWORDS):
        return False
    title = str(item.get("bidNtceNm") or "")
    if not any(kw in title for kw in INCLUDE_MECH):
        return False
    if any(ex in title for ex in EXCLUDE_OTHER):
        return ("기계설비" in title) or ("가스배관" in title)
    return True


def classify_priority(bssamt: int, region: str, agency: str, title: str) -> tuple[int, str]:
    def norm(c: str) -> str:
        return c.replace("시", "").replace("군", "").strip()

    hay = f"{region} {agency} {title}"
    is_small = 0 < bssamt <= 220_000_000
    if is_small and norm(MY_CITY) and norm(MY_CITY) in hay:
        return 1, f"1순위 ({MY_CITY} 관내·소액)"
    if is_small and any(norm(c) in hay for c in NEIGHBOR_CITIES if norm(c)):
        return 2, "2순위 (인접 시·군 소액)"
    if is_small:
        return 2, "2순위 (도내 소액)"
    return 3, "3순위 (2억 초과·광역)"


def calc_bid_options(bssamt: int, a_value: int, lwlt_rate: float) -> list[dict[str, Any]]:
    if bssamt <= 0:
        return []
    out = []
    for label, rate in (("보수안", 99.65), ("표준안", 100.05), ("상단안", 100.45)):
        plnprc = round(bssamt * (rate / 100.0))
        price = math.ceil((plnprc - a_value) * (lwlt_rate / 100.0) + a_value)
        out.append({"label": label, "rate": rate, "price": price})
    return out


# ---------------------------------------------------------------------------
# 나라장터 API 동기화 로직
# ---------------------------------------------------------------------------

def sync_from_g2b(days: int = 5) -> dict[str, Any]:
    api_key = os.environ.get("DATA_GO_KR_API_KEY", API_KEY).strip()
    if not api_key:
        raise RuntimeError("환경변수 DATA_GO_KR_API_KEY가 설정되어 있지 않습니다.")

    if not _sync_lock.acquire(blocking=False):
        return {"status": "already_running", **_last_sync_info}

    try:
        end_dt = datetime.now(KST).replace(second=0, microsecond=0)
        start_dt = (end_dt - timedelta(days=min(max(days, 1), 6))).replace(hour=0, minute=0)
        bgn_str = start_dt.strftime("%Y%m%d%H%M")
        end_str = end_dt.strftime("%Y%m%d%H%M")

        session = requests.Session()
        raw_items: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = session.get(
                f"{BID_NOTICE_BASE}/{OP_CNSTWK}",
                params={
                    "serviceKey": api_key,
                    "numOfRows": 900,
                    "pageNo": page,
                    "inqryDiv": "1",
                    "inqryBgnDt": bgn_str,
                    "inqryEndDt": end_str,
                    "type": "json",
                },
                timeout=20,
            )
            resp.raise_for_status()
            data = resp.json()
            if "response" not in data:
                raise RuntimeError(f"G2B API 응답 오류: {resp.text[:250]}")
            body = data["response"].get("body") or {}
            items = body.get("items") or []
            if isinstance(items, dict):
                items = items.get("item", [items])
                if isinstance(items, dict):
                    items = [items]
            if not items:
                break
            raw_items.extend(items)
            if len(raw_items) >= int(body.get("totalCount") or 0) or len(items) < 900:
                break
            page += 1

        matched = [it for it in raw_items if is_goe_mech(it)]
        saved = 0
        now_iso = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")

        with get_conn() as conn:
            for it in matched:
                ntce_no = str(it.get("bidNtceNo") or "").strip()
                ntce_ord = str(it.get("bidNtceOrd") or "000").strip().zfill(3)
                if not ntce_no:
                    continue
                bid_key = f"G2B-{ntce_no}-{ntce_ord}"
                bssamt = _parse_int(it.get("bssamt"))
                presmpt = _parse_int(it.get("presmptPrce"))
                a_val = _parse_int(it.get("bidPrceCalclAYnAmt"))

                # 기초금액/A값 상세 보완 (매칭 건만 소수 호출)
                if bssamt == 0 or a_val == 0:
                    try:
                        r2 = session.get(
                            f"{BID_NOTICE_BASE}/{OP_BSIS}",
                            params={
                                "serviceKey": api_key,
                                "numOfRows": 10,
                                "pageNo": 1,
                                "inqryDiv": "2",
                                "bidNtceNo": ntce_no,
                                "type": "json",
                            },
                            timeout=15,
                        )
                        if r2.status_code == 200:
                            d2 = r2.json()
                            b_items = (d2.get("response", {}).get("body") or {}).get("items") or []
                            if isinstance(b_items, dict):
                                b_items = [b_items]
                            if b_items:
                                b0 = b_items[0]
                                bssamt = bssamt or _parse_int(b0.get("bssamt"))
                                a_sum = sum(
                                    _parse_int(b0.get(f))
                                    for f in ("npnInsrprm", "mrfnHealthInsrprm", "odsnLngtrmrcprInsrprm", "rtrfundNon", "sftyMngcst", "sftyChckMngcst", "qltyMngcst")
                                )
                                if a_sum > 0:
                                    a_val = a_sum
                    except Exception:
                        pass

                lwlt = _parse_float(it.get("sucsfbidLwltRate"))
                if lwlt is None:
                    est = presmpt or round(bssamt / 1.1)
                    lwlt = LWLT_10_TO_50EOK if est >= 1_000_000_000 else LWLT_UNDER_10EOK

                title = str(it.get("bidNtceNm") or "").strip()
                agency = str(it.get("dminsttNm") or it.get("ntceInsttNm") or "").strip()
                region = str(it.get("prtcptLmtRgnNm") or "경기도").strip()
                prio, prio_label = classify_priority(bssamt or presmpt, region, agency, title)
                is_rev = 1 if (ntce_ord != "000" or "변경" in str(it.get("ntceKindNm") or "")) else 0

                conn.execute("""
                    INSERT INTO notices (
                        source_system, bid_key, title, agency, region, close_dt,
                        bssamt, presmpt_prce, a_value, lwlt_rate, priority, priority_label,
                        is_revised, detail_url, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(bid_key) DO UPDATE SET
                        title = excluded.title,
                        close_dt = excluded.close_dt,
                        bssamt = CASE WHEN excluded.bssamt > 0 THEN excluded.bssamt ELSE notices.bssamt END,
                        a_value = CASE WHEN excluded.a_value > 0 THEN excluded.a_value ELSE notices.a_value END,
                        lwlt_rate = excluded.lwlt_rate,
                        priority = excluded.priority,
                        priority_label = excluded.priority_label,
                        updated_at = excluded.updated_at
                """, (
                    "G2B", bid_key, title, agency, region, str(it.get("bidClseDt") or ""),
                    bssamt, presmpt, a_val, lwlt, prio, prio_label, is_rev,
                    str(it.get("bidNtceDtlUrl") or ""), now_iso,
                ))
                saved += 1
            conn.commit()

        _last_sync_info.update({"last_run": now_iso, "fetched": len(raw_items), "saved": saved, "error": None})
        return {"status": "ok", **_last_sync_info}
    except Exception as exc:
        _last_sync_info["error"] = str(exc)
        logger.exception("동기화 실패: %s", exc)
        raise
    finally:
        _sync_lock.release()


# ---------------------------------------------------------------------------
# FastAPI 앱 및 엔드포인트
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield

app = FastAPI(title="경기도교육청 기계설비 사내 입찰 웹", lifespan=lifespan)


class ManualNoticeCreate(BaseModel):
    source_system: Literal["S2B", "GOE", "MANUAL"] = "S2B"
    bid_no: str = Field(..., min_length=2)
    title: str = Field(..., min_length=2)
    agency: str = Field(..., min_length=2)
    region: str = "경기도"
    close_dt: str = ""
    bssamt: int = Field(..., ge=0)
    a_value: int = Field(default=0, ge=0)
    lwlt_rate: float = Field(default=89.745, ge=50.0, le=100.0)
    detail_url: str = ""
    memo: str = ""


class NoticePatch(BaseModel):
    bid_status: Literal["TODO", "BIDDED", "SKIP"] | None = None
    memo: str | None = None
    bssamt: int | None = None
    a_value: int | None = None


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "my_city": MY_CITY, "sync": _last_sync_info}


@app.get("/api/notices")
def api_list_notices(
    priority: int | None = Query(default=None),
    bid_status: str | None = Query(default=None),
    q: str | None = Query(default=None),
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if priority:
        clauses.append("priority = ?")
        params.append(priority)
    if bid_status:
        clauses.append("bid_status = ?")
        params.append(bid_status)
    if q:
        clauses.append("(title LIKE ? OR agency LIKE ? OR region LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like])

    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM notices WHERE {' AND '.join(clauses)} ORDER BY priority ASC, close_dt ASC, id DESC LIMIT 200",
            params,
        ).fetchall()

    items = []
    for r in rows:
        d = dict(r)
        d["options"] = calc_bid_options(d["bssamt"], d["a_value"], d["lwlt_rate"])
        items.append(d)
    return {"my_city": MY_CITY, "sync": _last_sync_info, "total": len(items), "items": items}


@app.post("/api/sync")
def api_sync(days: int = Query(default=5, ge=1, le=6)) -> dict[str, Any]:
    try:
        return sync_from_g2b(days=days)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/notices")
def api_create_notice(payload: ManualNoticeCreate) -> dict[str, Any]:
    bid_key = f"{payload.source_system}-{payload.bid_no.strip()}"
    prio, prio_label = classify_priority(payload.bssamt, payload.region, payload.agency, payload.title)
    now_iso = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        conn.execute("""
            INSERT INTO notices (
                source_system, bid_key, title, agency, region, close_dt,
                bssamt, presmpt_prce, a_value, lwlt_rate, priority, priority_label,
                memo, detail_url, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(bid_key) DO UPDATE SET
                title = excluded.title, bssamt = excluded.bssamt, a_value = excluded.a_value,
                memo = excluded.memo, updated_at = excluded.updated_at
        """, (
            payload.source_system, bid_key, payload.title.strip(), payload.agency.strip(),
            payload.region.strip(), payload.close_dt.strip(), payload.bssamt,
            round(payload.bssamt / 1.1), payload.a_value, payload.lwlt_rate,
            prio, prio_label, payload.memo.strip(), payload.detail_url.strip(), now_iso,
        ))
        conn.commit()
    return {"status": "saved", "bid_key": bid_key}


@app.patch("/api/notices/{notice_id}")
def api_patch_notice(notice_id: int, payload: NoticePatch) -> dict[str, Any]:
    updates = payload.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(status_code=400, detail="수정할 항목이 없습니다.")
    sets = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"), notice_id]
    with get_conn() as conn:
        cur = conn.execute(f"UPDATE notices SET {sets}, updated_at = ? WHERE id = ?", vals)
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="공고를 찾을 수 없습니다.")
    return {"status": "updated"}


# ---------------------------------------------------------------------------
# 내장 모바일/PC 반응형 웹 UI (/)
# ---------------------------------------------------------------------------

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
    <div class="bg-white border border-slate-200 rounded-xl p-3.5 grid grid-cols-1 sm:grid-cols-4 gap-2.5">
      <input id="q" type="text" placeholder="학교명, 교육지원청, 공고명 검색..." class="sm:col-span-2 px-3 py-2 text-sm rounded-lg border border-slate-300" />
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

    <div id="list" class="space-y-3"></div>
  </main>

  <!-- S2B/자체 공고 등록 모달 -->
  <div id="add-modal" class="fixed inset-0 z-30 hidden items-center justify-center bg-slate-900/50 p-4">
    <form id="add-form" class="bg-white rounded-2xl max-w-lg w-full p-5 space-y-3 shadow-xl">
      <div class="flex items-center justify-between border-b pb-2.5">
        <h2 class="font-bold text-base">S2B · 자체 입찰 공고 등록</h2>
        <button type="button" id="btn-close-add" class="text-slate-400 hover:text-slate-700 text-lg">✕</button>
      </div>
      <div class="grid grid-cols-2 gap-2.5">
        <select id="a-src" class="px-3 py-2 text-sm border rounded-lg"><option value="S2B">학교장터 (S2B)</option><option value="GOE">교육청 자체</option><option value="MANUAL">기타</option></select>
        <input id="a-no" required placeholder="공고번호 (예: S2B-2026-01)" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <input id="a-title" required placeholder="공고명 *" class="w-full px-3 py-2 text-sm border rounded-lg" />
      <div class="grid grid-cols-2 gap-2.5">
        <input id="a-agency" required placeholder="수요기관명 (예: 파주교육지원청)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-region" value="경기도" placeholder="지역제한" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <div class="grid grid-cols-3 gap-2.5">
        <input id="a-bssamt" type="number" required placeholder="기초금액(원)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-aval" type="number" value="0" placeholder="A값(원)" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-lwlt" type="number" step="0.001" value="89.745" placeholder="하한율(%)" class="px-3 py-2 text-sm border rounded-lg" />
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
const toast = (m) => {
  const el = document.getElementById('toast');
  el.textContent = m; el.classList.remove('hidden');
  setTimeout(() => el.classList.add('hidden'), 2500);
};
const won = (n) => Number(n || 0).toLocaleString('ko-KR') + '원';
const esc = (s) => String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');

async function loadNotices() {
  const params = new URLSearchParams();
  const q = document.getElementById('q').value.trim();
  const prio = document.getElementById('prio').value;
  const st = document.getElementById('st').value;
  if (q) params.set('q', q);
  if (prio) params.set('priority', prio);
  if (st) params.set('bid_status', st);

  const res = await fetch('/api/notices?' + params.toString());
  const data = await res.json();
  document.getElementById('sub-status').textContent =
    `기준 지역: ${data.my_city} · 총 ${data.total}건 · 최근 동기화: ${data.sync.last_run || '아직 없음 (새로고침 클릭)'}`;

  const list = document.getElementById('list');
  if (!data.items.length) {
    list.innerHTML = `<div class="bg-white border border-dashed border-slate-300 rounded-xl p-10 text-center text-sm text-slate-500">
      등록된 공고가 없습니다. 우측 상단 <strong>나라장터 새로고침</strong> 버튼을 눌러 최신 경기도교육청 기계설비 공고를 불러오세요.
    </div>`;
    return;
  }

  list.innerHTML = data.items.map(n => {
    const pCls = n.priority === 1 ? 'bg-blue-700 text-white' : (n.priority === 2 ? 'bg-teal-700 text-white' : 'bg-slate-200 text-slate-700');
    const opts = (n.options || []).map(o => `
      <div class="flex items-center justify-between text-xs py-1 border-t border-slate-100">
        <span class="text-slate-600">${o.label} (${o.rate}%)</span>
        <div class="flex items-center gap-2">
          <strong class="font-mono text-blue-800">${won(o.price)}</strong>
          <button type="button" onclick="copyPrice('${o.price}')" class="px-2 py-0.5 rounded border border-slate-300 hover:bg-slate-100">복사</button>
        </div>
      </div>`).join('');
    return `
      <article class="bg-white border border-slate-200 rounded-xl p-4 space-y-2 shadow-sm">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="px-2 py-0.5 rounded text-xs font-bold ${pCls}">${esc(n.priority_label)}</span>
            <span class="px-2 py-0.5 rounded text-xs font-semibold bg-slate-100 text-slate-700">${esc(n.source_system)}</span>
            ${n.is_revised ? '<span class="px-2 py-0.5 rounded text-xs font-bold bg-rose-100 text-rose-700">정정</span>' : ''}
            <span class="text-xs text-slate-400">${esc(n.bid_key)}</span>
          </div>
          <select onchange="updateStatus(${n.id}, this.value)" class="text-xs border rounded-md px-2 py-1 bg-slate-50 font-semibold">
            <option value="TODO" ${n.bid_status==='TODO'?'selected':''}>미투찰</option>
            <option value="BIDDED" ${n.bid_status==='BIDDED'?'selected':''}>투찰완료</option>
            <option value="SKIP" ${n.bid_status==='SKIP'?'selected':''}>패스</option>
          </select>
        </div>
        <h3 class="font-bold text-slate-900 text-base">${esc(n.title)}</h3>
        <div class="text-xs text-slate-600 flex flex-wrap gap-x-3 gap-y-1">
          <span><strong>기관:</strong> ${esc(n.agency)}</span>
          <span><strong>지역:</strong> ${esc(n.region)}</span>
          <span><strong>마감:</strong> ${esc(n.close_dt || '-')}</span>
          <span><strong>기초:</strong> ${won(n.bssamt)} (A값 ${won(n.a_value)} · 하한 ${n.lwlt_rate}%)</span>
        </div>
        ${opts ? `<div class="pt-1">${opts}</div>` : '<p class="text-xs text-amber-700">기초금액 미발표 공고 (추후 새로고침으로 자동 반영)</p>'}
        <div class="flex items-center justify-between pt-2 border-t border-slate-100 text-xs">
          <span class="text-slate-500">${esc(n.memo)}</span>
          ${n.detail_url ? `<a href="${esc(n.detail_url)}" target="_blank" class="font-semibold text-blue-700 underline">나라장터 원문 →</a>` : ''}
        </div>
      </article>`;
  }).join('');
}

window.copyPrice = (val) => {
  if (navigator.clipboard) navigator.clipboard.writeText(val);
  toast(won(val) + ' 복사됨');
};

window.updateStatus = async (id, bid_status) => {
  await fetch('/api/notices/' + id, {
    method: 'PATCH', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({bid_status})
  });
  toast('상태가 변경되었습니다.');
};

document.getElementById('btn-sync').addEventListener('click', async (e) => {
  const btn = e.target; btn.disabled = true; btn.textContent = '수집 중...';
  try {
    const res = await fetch('/api/sync?days=5', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || '동기화 오류');
    toast(`수집 완료: 전체 ${data.fetched}건 중 경기도교육청 기계설비 ${data.saved}건 반영`);
    await loadNotices();
  } catch (err) {
    toast('오류: ' + err.message);
  } finally {
    btn.disabled = false; btn.textContent = '나라장터 새로고침';
  }
});

const modal = document.getElementById('add-modal');
document.getElementById('btn-open-add').onclick = () => { modal.classList.remove('hidden'); modal.classList.add('flex'); };
document.getElementById('btn-close-add').onclick = () => { modal.classList.add('hidden'); modal.classList.remove('flex'); };
document.getElementById('add-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const payload = {
    source_system: document.getElementById('a-src').value,
    bid_no: document.getElementById('a-no').value,
    title: document.getElementById('a-title').value,
    agency: document.getElementById('a-agency').value,
    region: document.getElementById('a-region').value,
    bssamt: Number(document.getElementById('a-bssamt').value),
    a_value: Number(document.getElementById('a-aval').value) || 0,
    lwlt_rate: Number(document.getElementById('a-lwlt').value) || 89.745,
    close_dt: document.getElementById('a-close').value,
    detail_url: document.getElementById('a-url').value,
    memo: document.getElementById('a-memo').value,
  };
  await fetch('/api/notices', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload) });
  e.target.reset(); modal.classList.add('hidden'); modal.classList.remove('flex');
  toast('새 공고가 저장되었습니다.'); loadNotices();
});

['q', 'prio', 'st'].forEach(id => document.getElementById(id).addEventListener('input', loadNotices));
loadNotices();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML