#!/usr/bin/env python3
"""
경기도 공공입찰(전 공종·전 기관) 사내 전용 웹 서비스 (FastAPI + SQLite + 반응형 웹 UI).

제공 엔드포인트:
- GET   /                 : 공고 보드 + 즉석 계산기 + S2B/자체 등록 반응형 웹 UI
- GET   /api/meta         : 필터용 구분·공종·기관구분·세부공종·지역제한 목록
- GET   /api/notices      : 저장 공고 목록 조회 (구분·공종·기관·지역제한·우선순위·상태·금액 누락 필터)
- POST  /api/sync         : 나라장터 실시간 수집 실행 (전 공종 구간 분할 조회 + 기초금액 보완)
- POST  /api/notices      : S2B·교육청 자체 공고 직접 등록
- PATCH /api/notices/{id} : 투찰 상태 및 사내 메모·기초금액 수정
- GET   /api/health       : 서버 및 동기화 상태 점검

수집·저장 스키마는 `bid_core.py`의 표준 공고 스키마(공사·물품·용역, bid_type·main_category·
sub_categories·agency_group 등)와 같으며, 기존 `goe_bid_web.db`가 있어도 `init_db()`의
컬럼 마이그레이션으로 데이터를 잃지 않고 새 컬럼을 채운다.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Generator
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

from bid_core import (
    AGENCY_GROUP_ORDER,
    BID_TYPE_CNSTWK,
    BSIS_STATUS_CONFIRMED,
    BSIS_STATUS_PENDING,
    BSIS_STATUS_UNPUBLISHED,
    DEFAULT_BID_TYPES,
    G2BApiError,
    GYEONGGI_CITIES,
    KST,
    LWLT_UNDER_10EOK,
    MAIN_CATEGORY_ORDER,
    MY_REGION_GYEONGGI,
    REGION_LIMIT_NATIONWIDE,
    REGION_LIMIT_ORDER,
    REGION_LIMIT_UNKNOWN,
    VAT_DIVISOR,
    agency_group_for_item,
    build_time_windows,
    calc_bid_options,
    classify_main_category,
    classify_contract_method,
    classify_priority,
    classify_sector,
    classify_sub_categories,
    configure_logger,
    estimate_bssamt_from_presmpt,
    fetch_bid_window,
    fetch_bsis_detail,
    fetch_bsis_window,
    fetch_prtcpt_region_detail,
    fetch_prtcpt_region_window,
    is_gyeonggi_bid,
    is_notice_closed,
    load_dotenv_file,
    normalize_g2b_notice,
    normalize_my_region,
    normalize_region_limit,
    notice_sort_key,
    parse_int,
    resolve_bsis_amounts,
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
# 동기화 1회당 나라장터 API 호출 예산(일일 트래픽 한도 보호)
MAX_API_CALLS_PER_RUN = int(os.environ.get("MAX_API_CALLS_PER_RUN", "80") or 80)
# 수집 직후 기초금액이 비어 있는 저장 공고를 다시 조회하는 한도
MAX_BSIS_REFRESH_LOOKUPS = int(os.environ.get("MAX_BSIS_REFRESH_LOOKUPS", "20") or 20)
MAX_BSIS_ATTEMPTS = int(os.environ.get("MAX_BSIS_ATTEMPTS", "3") or 3)
BSIS_RETRY_COOLDOWN_HOURS = int(os.environ.get("BSIS_RETRY_COOLDOWN_HOURS", "12") or 12)
# 지역제한(참가 가능 지역) 보완: 동기화 1회당 조회 수·공고별 최대 시도·재시도 대기시간
MAX_REGION_LOOKUPS = int(os.environ.get("MAX_REGION_LOOKUPS", "20") or 20)
MAX_REGION_ATTEMPTS = int(os.environ.get("MAX_REGION_ATTEMPTS", "3") or 3)
REGION_RETRY_COOLDOWN_HOURS = int(os.environ.get("REGION_RETRY_COOLDOWN_HOURS", "24") or 24)
# 참가가능지역 구간 수집 전용 호출 한도
MAX_REGION_WINDOW_CALLS = int(os.environ.get("MAX_REGION_WINDOW_CALLS", "30") or 30)

_sync_lock = threading.Lock()
_last_sync_info: dict[str, Any] = {
    "last_run": None,
    "fetched": 0,
    "matched": 0,
    "saved": 0,
    "filled": 0,
    "error": None,
}

# 테이블 정의: (컬럼명, SQL 타입/기본값) — 기존 DB에는 없는 컬럼만 ALTER TABLE로 추가한다.
NOTICE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("source_system", "TEXT NOT NULL DEFAULT 'G2B'"),
    ("bid_key", "TEXT"),
    ("title", "TEXT NOT NULL DEFAULT ''"),
    ("agency", "TEXT NOT NULL DEFAULT ''"),
    ("region", "TEXT DEFAULT '경기도'"),
    ("region_limit_type", "TEXT DEFAULT '미확인'"),
    ("eligible_regions", "TEXT DEFAULT '[]'"),
    ("region_limit_note", "TEXT DEFAULT ''"),
    ("region_limit_attempts", "INTEGER DEFAULT 0"),
    ("region_limit_checked_at", "TEXT DEFAULT ''"),
    ("bid_type", "TEXT DEFAULT '공사'"),
    ("main_category", "TEXT DEFAULT ''"),
    ("sector_tag", "TEXT DEFAULT ''"),
    ("sub_categories", "TEXT DEFAULT '[]'"),
    ("agency_group", "TEXT DEFAULT ''"),
    ("close_dt", "TEXT DEFAULT ''"),
    ("open_dt", "TEXT DEFAULT ''"),
    ("notice_dt", "TEXT DEFAULT ''"),
    ("bssamt", "INTEGER DEFAULT 0"),
    ("presmpt_prce", "INTEGER DEFAULT 0"),
    ("bssamt_est", "INTEGER DEFAULT 0"),
    ("a_value", "INTEGER DEFAULT 0"),
    ("lwlt_rate", "REAL DEFAULT 89.745"),
    ("priority", "INTEGER DEFAULT 3"),
    ("priority_label", "TEXT DEFAULT '3순위 (2억 초과·광역)'"),
    ("contract_method", "TEXT DEFAULT ''"),
    ("ntce_kind", "TEXT DEFAULT ''"),
    ("bid_method", "TEXT DEFAULT ''"),
    ("is_cancelled", "INTEGER DEFAULT 0"),
    ("is_participable", "INTEGER DEFAULT 1"),
    ("is_urgent", "INTEGER DEFAULT 0"),
    ("is_revised", "INTEGER DEFAULT 0"),
    ("is_closed", "INTEGER DEFAULT 0"),
    ("bsis_status", "TEXT DEFAULT 'pending'"),
    ("bsis_attempts", "INTEGER DEFAULT 0"),
    ("bsis_checked_at", "TEXT DEFAULT ''"),
    ("bid_status", "TEXT DEFAULT 'TODO'"),
    ("memo", "TEXT DEFAULT ''"),
    ("detail_url", "TEXT DEFAULT ''"),
    ("options", "TEXT DEFAULT '[]'"),
    ("updated_at", "TEXT DEFAULT ''"),
)

_UPSERT_COLUMNS: tuple[str, ...] = tuple(name for name, _ in NOTICE_COLUMNS)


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


def _column_names(conn: sqlite3.Connection) -> set[str]:
    """notices 테이블의 현재 컬럼 이름 집합을 반환한다."""
    return {str(row["name"]) for row in conn.execute("PRAGMA table_info(notices)").fetchall()}


def init_db() -> None:
    """공고 저장용 SQLite 테이블·인덱스를 만들고, 기존 DB에는 없는 컬럼을 안전하게 추가한다."""
    with db_session() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_system TEXT NOT NULL DEFAULT 'G2B',
                bid_key TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                agency TEXT NOT NULL DEFAULT '',
                region TEXT DEFAULT '경기도',
                region_limit_type TEXT DEFAULT '미확인',
                eligible_regions TEXT DEFAULT '[]',
                region_limit_note TEXT DEFAULT '',
                region_limit_attempts INTEGER DEFAULT 0,
                region_limit_checked_at TEXT DEFAULT '',
                bid_type TEXT DEFAULT '공사',
                main_category TEXT DEFAULT '',
                sector_tag TEXT DEFAULT '',
                sub_categories TEXT DEFAULT '[]',
                agency_group TEXT DEFAULT '',
                close_dt TEXT DEFAULT '',
                open_dt TEXT DEFAULT '',
                notice_dt TEXT DEFAULT '',
                bssamt INTEGER DEFAULT 0,
                presmpt_prce INTEGER DEFAULT 0,
                bssamt_est INTEGER DEFAULT 0,
                a_value INTEGER DEFAULT 0,
                lwlt_rate REAL DEFAULT 89.745,
                priority INTEGER DEFAULT 3,
                priority_label TEXT DEFAULT '3순위 (2억 초과·광역)',
                contract_method TEXT DEFAULT '',
                ntce_kind TEXT DEFAULT '',
                bid_method TEXT DEFAULT '',
                is_cancelled INTEGER DEFAULT 0,
                is_participable INTEGER DEFAULT 1,
                is_urgent INTEGER DEFAULT 0,
                is_revised INTEGER DEFAULT 0,
                is_closed INTEGER DEFAULT 0,
                bsis_status TEXT DEFAULT 'pending',
                bsis_attempts INTEGER DEFAULT 0,
                bsis_checked_at TEXT DEFAULT '',
                bid_status TEXT DEFAULT 'TODO',
                memo TEXT DEFAULT '',
                detail_url TEXT DEFAULT '',
                options TEXT DEFAULT '[]',
                updated_at TEXT DEFAULT ''
            )
            """
        )
        existing = _column_names(conn)
        added: list[str] = []
        for name, ddl in NOTICE_COLUMNS:
            if name in existing:
                continue
            # 기존 데이터가 깨지지 않도록 기본값이 있는 컬럼으로만 추가한다.
            conn.execute(f"ALTER TABLE notices ADD COLUMN {name} {ddl}")
            added.append(name)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_notices_priority_close ON notices(priority, close_dt)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_notices_type_category ON notices(bid_type, main_category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_notices_amount ON notices(bid_type, bssamt)")
        if added:
            logger.info("notices 테이블에 %d개 컬럼을 추가했습니다: %s", len(added), ", ".join(added))


def _parse_sub_categories(raw: Any) -> list[str]:
    """DB에 JSON 문자열로 저장된 세부 공종 목록을 파싱한다."""
    if isinstance(raw, list):
        return [str(item) for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return [text]
    if isinstance(parsed, list):
        return [str(item) for item in parsed if str(item).strip()]
    return [str(parsed)]


def _row_to_item(row: sqlite3.Row, now_kst: datetime) -> dict[str, Any]:
    """DB 행을 API 응답용 공고 dict로 변환한다(마감 여부·투찰가 재계산 포함)."""
    entry = dict(row)
    entry["sub_categories"] = _parse_sub_categories(entry.get("sub_categories"))
    entry["eligible_regions"] = _parse_sub_categories(entry.get("eligible_regions"))
    entry["options"] = _parse_sub_categories_options(entry.get("options"))
    bssamt = parse_int(entry.get("bssamt"))
    a_val = parse_int(entry.get("a_value"))
    lwlt = float(entry.get("lwlt_rate") or LWLT_UNDER_10EOK)
    if bssamt > 0 and not entry["options"]:
        entry["options"] = calc_bid_options(bssamt, a_val, lwlt)
    est = parse_int(entry.get("bssamt_est"))
    entry["options_est"] = calc_bid_options(est, a_val, lwlt) if est > 0 else []
    closed = is_notice_closed(str(entry.get("close_dt") or ""), now_kst=now_kst)
    entry["is_closed"] = 1 if closed else 0
    return entry


def _parse_sub_categories_options(raw: Any) -> list[dict[str, Any]]:
    """DB에 JSON 문자열로 저장된 투찰가 옵션 목록을 파싱한다."""
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


def _resolve_bid_types(raw: str | list[str] | None = None) -> list[str]:
    """환경변수·인자에서 업무구분 목록을 정한다(기본: 공사·물품·용역)."""
    if raw is None:
        raw = os.environ.get("BID_TYPES", "")
    if isinstance(raw, str):
        candidates = [token.strip() for token in raw.split(",") if token.strip()]
    else:
        candidates = [str(token).strip() for token in raw if str(token).strip()]
    resolved = [bid_type for bid_type in candidates if bid_type in DEFAULT_BID_TYPES]
    return resolved or list(DEFAULT_BID_TYPES)


def _notice_amount_window(item: dict[str, Any], now_kst: datetime) -> tuple[datetime, datetime]:
    """공고 게시일 기준 7일 이내 창을 만든다(기초금액 상세 조회의 기간 제한)."""
    raw = str(item.get("bidNtceDt") or item.get("rgstDt") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            base = datetime.strptime(raw[: len(fmt) + 2].strip(), fmt).replace(tzinfo=KST)
            start = base - timedelta(days=1)
            return start, start + timedelta(days=6)
        except ValueError:
            continue
    return now_kst - timedelta(days=6), now_kst


def _upsert_notice(conn: sqlite3.Connection, item: dict[str, Any], now_iso: str) -> None:
    """정규화된 공고를 notices 테이블에 저장한다(사내 상태·메모는 보존)."""
    values = {
        "source_system": item.get("source_system") or "G2B",
        "bid_key": item.get("bid_key"),
        "title": item.get("title") or "",
        "agency": item.get("agency") or "",
        "region": item.get("region") or "경기도",
        "region_limit_type": item.get("region_limit_type") or REGION_LIMIT_UNKNOWN,
        "eligible_regions": json.dumps(item.get("eligible_regions") or [], ensure_ascii=False),
        "region_limit_note": item.get("region_limit_note") or "",
        "region_limit_attempts": parse_int(item.get("region_limit_attempts")),
        "region_limit_checked_at": item.get("region_limit_checked_at") or "",
        "bid_type": item.get("bid_type") or BID_TYPE_CNSTWK,
        "main_category": item.get("main_category") or "",
        "sector_tag": item.get("sector_tag") or "",
        "sub_categories": json.dumps(item.get("sub_categories") or [], ensure_ascii=False),
        "agency_group": item.get("agency_group") or "",
        "close_dt": item.get("close_dt") or "",
        "open_dt": item.get("open_dt") or "",
        "notice_dt": item.get("notice_dt") or "",
        "bssamt": parse_int(item.get("bssamt")),
        "presmpt_prce": parse_int(item.get("presmpt_prce")),
        "bssamt_est": parse_int(item.get("bssamt_est")),
        "a_value": parse_int(item.get("a_value")),
        "lwlt_rate": float(item.get("lwlt_rate") or LWLT_UNDER_10EOK),
        "priority": parse_int(item.get("priority")) or 3,
        "priority_label": item.get("priority_label") or "",
        "contract_method": item.get("contract_method") or "",
        "ntce_kind": item.get("ntce_kind") or "",
        "bid_method": item.get("bid_method") or "",
        "is_cancelled": parse_int(item.get("is_cancelled")),
        "is_participable": parse_int(item.get("is_participable", 1)),
        "is_urgent": parse_int(item.get("is_urgent")),
        "is_revised": parse_int(item.get("is_revised")),
        "is_closed": parse_int(item.get("is_closed")),
        "bsis_status": item.get("bsis_status") or BSIS_STATUS_PENDING,
        "bsis_attempts": parse_int(item.get("bsis_attempts")),
        "bsis_checked_at": item.get("bsis_checked_at") or "",
        "bid_status": item.get("bid_status") or "TODO",
        "memo": item.get("memo") or "",
        "detail_url": item.get("detail_url") or "",
        "options": json.dumps(item.get("options") or [], ensure_ascii=False),
        "updated_at": now_iso,
    }
    placeholders = ", ".join("?" for _ in _UPSERT_COLUMNS)
    columns = ", ".join(_UPSERT_COLUMNS)
    updates = ", ".join(
        f"{col} = excluded.{col}"
        for col in _UPSERT_COLUMNS
        if col not in ("bid_key", "bid_status", "memo")
    )
    conn.execute(
        f"""
        INSERT INTO notices ({columns}) VALUES ({placeholders})
        ON CONFLICT(bid_key) DO UPDATE SET
            {updates},
            bssamt = CASE WHEN excluded.bssamt > 0 THEN excluded.bssamt ELSE notices.bssamt END,
            a_value = CASE WHEN excluded.a_value > 0 THEN excluded.a_value ELSE notices.a_value END,
            presmpt_prce = CASE WHEN excluded.presmpt_prce > 0 THEN excluded.presmpt_prce ELSE notices.presmpt_prce END,
            detail_url = CASE WHEN excluded.detail_url != '' THEN excluded.detail_url ELSE notices.detail_url END,
            -- 목록 응답에 지역제한 정보가 없어 '미확인'으로 들어와도 이미 확보한 값을 지우지 않는다.
            region_limit_type = CASE
                WHEN excluded.region_limit_type = '미확인' AND COALESCE(notices.region_limit_type, '미확인') != '미확인'
                THEN notices.region_limit_type ELSE excluded.region_limit_type END,
            eligible_regions = CASE
                WHEN excluded.region_limit_type = '미확인' AND COALESCE(notices.region_limit_type, '미확인') != '미확인'
                THEN notices.eligible_regions ELSE excluded.eligible_regions END,
            region_limit_note = CASE
                WHEN excluded.region_limit_type = '미확인' AND COALESCE(notices.region_limit_type, '미확인') != '미확인'
                THEN notices.region_limit_note ELSE excluded.region_limit_note END,
            region_limit_attempts = MAX(
                COALESCE(notices.region_limit_attempts, 0), COALESCE(excluded.region_limit_attempts, 0)
            ),
            region_limit_checked_at = CASE
                WHEN excluded.region_limit_checked_at != '' THEN excluded.region_limit_checked_at
                ELSE notices.region_limit_checked_at END
        """,
        [values[col] for col in _UPSERT_COLUMNS],
    )


def _refresh_stored_amounts(
    session: requests.Session,
    api_key: str,
    now_kst: datetime,
    now_iso: str,
    my_city: str,
    neighbor_cities: list[str],
    api_budget: dict[str, int],
    max_lookups: int = MAX_BSIS_REFRESH_LOOKUPS,
) -> dict[str, int]:
    """DB에 저장된 기초금액 미확보 공고를 다시 조회해 보완한다(마감 전 공고 우선)."""
    stats = {
        "candidates": 0,
        "attempted": 0,
        "filled": 0,
        "a_value_filled": 0,
        "unpublished": 0,
        "skipped": 0,
    }
    if max_lookups <= 0:
        return stats

    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM notices
            WHERE (bssamt <= 0 OR (bid_type = ? AND a_value <= 0))
              AND COALESCE(is_participable, 1) = 1
              AND COALESCE(bsis_status, 'pending') != ?
            ORDER BY CASE WHEN close_dt = '' THEN 1 ELSE 0 END,
                     CASE WHEN close_dt >= ? THEN 0 ELSE 1 END,
                     close_dt ASC
            LIMIT ?
            """,
            (BID_TYPE_CNSTWK, BSIS_STATUS_UNPUBLISHED, now_kst.strftime("%Y-%m-%d %H:%M:%S"), max_lookups * 5),
        ).fetchall()

    for row in rows:
        entry = _row_to_item(row, now_kst)
        if entry.get("is_closed") and parse_int(entry.get("bsis_attempts")) >= 1:
            continue
        attempts = parse_int(entry.get("bsis_attempts"))
        if attempts >= MAX_BSIS_ATTEMPTS:
            continue
        checked = str(entry.get("bsis_checked_at") or "").strip()
        if checked:
            try:
                elapsed = (now_kst - datetime.strptime(checked[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)).total_seconds()
            except ValueError:
                elapsed = None
            if elapsed is not None and elapsed / 3600 < BSIS_RETRY_COOLDOWN_HOURS:
                stats["skipped"] += 1
                continue
        stats["candidates"] += 1
        if stats["attempted"] >= max_lookups:
            stats["skipped"] += 1
            continue
        if api_budget.get("calls", 0) >= api_budget.get("max", 0):
            stats["skipped"] += 1
            continue

        parts = str(entry.get("bid_key") or "").split("-")
        if len(parts) < 3 or parts[0] != "G2B":
            continue
        ntce_no, ntce_ord = parts[1], parts[2]
        bid_type = str(entry.get("bid_type") or BID_TYPE_CNSTWK)
        detail = fetch_bsis_detail(
            session=session,
            api_key=api_key,
            ntce_no=ntce_no,
            ntce_ord=ntce_ord,
            logger=logger,
            bid_type=bid_type,
            api_budget=api_budget,
        )
        stats["attempted"] += 1
        before_amount = parse_int(entry.get("bssamt"))
        before_a = parse_int(entry.get("a_value"))
        bssamt, a_val = resolve_bsis_amounts(detail, before_amount, before_a)
        attempts += 1
        if bssamt > before_amount or (a_val > before_a and before_amount > 0):
            lwlt = float(entry.get("lwlt_rate") or LWLT_UNDER_10EOK)
            prio, prio_label = classify_priority(
                bssamt=bssamt,
                region=str(entry.get("region") or ""),
                agency=str(entry.get("agency") or ""),
                title=str(entry.get("title") or ""),
                my_city=my_city,
                neighbor_cities=neighbor_cities,
            )
            with db_session() as conn:
                conn.execute(
                    """
                    UPDATE notices SET bssamt = ?, a_value = ?, presmpt_prce = CASE WHEN presmpt_prce > 0 THEN presmpt_prce ELSE ? END,
                        lwlt_rate = ?, priority = ?, priority_label = ?, options = ?, bssamt_est = 0,
                        bsis_status = ?, bsis_attempts = ?, bsis_checked_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        bssamt,
                        a_val,
                        round(bssamt / VAT_DIVISOR),
                        lwlt,
                        prio,
                        prio_label,
                        json.dumps(calc_bid_options(bssamt, a_val, lwlt), ensure_ascii=False),
                        BSIS_STATUS_CONFIRMED,
                        attempts,
                        now_iso,
                        now_iso,
                        entry["id"],
                    ),
                )
            if bssamt > before_amount:
                stats["filled"] += 1
            else:
                stats["a_value_filled"] += 1
            continue
        if before_amount > 0:
            # 기초금액은 이미 확보한 공고 — A값만 확인되지 않은 상태로 둔다.
            continue

        status = BSIS_STATUS_UNPUBLISHED if attempts >= MAX_BSIS_ATTEMPTS else BSIS_STATUS_PENDING
        if status == BSIS_STATUS_UNPUBLISHED:
            stats["unpublished"] += 1
        with db_session() as conn:
            conn.execute(
                "UPDATE notices SET bsis_status = ?, bsis_attempts = ?, bsis_checked_at = ?, updated_at = ? WHERE id = ?",
                (status, attempts, now_iso, now_iso, entry["id"]),
            )

    logger.info(
        "저장 공고 기초금액 보완: 대상 %d건 · 조회 %d건 · 확보 %d건(A값 %d건) · 미공개 %d건 · 건너뜀 %d건",
        stats["candidates"],
        stats["attempted"],
        stats["filled"],
        stats["a_value_filled"],
        stats["unpublished"],
        stats["skipped"],
    )
    return stats


def _refresh_stored_regions(
    session: requests.Session,
    api_key: str,
    now_kst: datetime,
    now_iso: str,
    api_budget: dict[str, int],
    max_lookups: int = MAX_REGION_LOOKUPS,
) -> dict[str, int]:
    """지역제한이 미확인인 저장 공고(마감 임박 우선)를 참가가능지역 API로 보완한다."""
    stats: dict[str, int] = {
        "candidates": 0,
        "attempted": 0,
        "filled": 0,
        "none": 0,
        "skipped": 0,
    }
    if max_lookups <= 0:
        return stats
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT id, bid_key, close_dt, region, region_limit_attempts, region_limit_checked_at
            FROM notices
            WHERE COALESCE(region_limit_type, ?) = ?
              AND COALESCE(region_limit_attempts, 0) < ?
              AND bid_key LIKE 'G2B-%'
            ORDER BY is_closed ASC, close_dt ASC
            LIMIT ?
            """,
            (REGION_LIMIT_UNKNOWN, REGION_LIMIT_UNKNOWN, MAX_REGION_ATTEMPTS, max_lookups),
        ).fetchall()
    stats["candidates"] = len(rows)

    for row in rows:
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            stats["skipped"] += 1
            continue
        checked_at = str(row["region_limit_checked_at"] or "").strip()
        if checked_at:
            try:
                elapsed = now_kst - datetime.strptime(checked_at[:16], "%Y-%m-%d %H:%M").replace(tzinfo=KST)
                if elapsed.total_seconds() / 3600 < REGION_RETRY_COOLDOWN_HOURS:
                    stats["skipped"] += 1
                    continue
            except ValueError:
                pass
        parts = str(row["bid_key"] or "").split("-")
        if len(parts) < 3:
            continue
        ntce_no, ntce_ord = parts[1], parts[2]
        attempts = parse_int(row["region_limit_attempts"]) + 1
        stats["attempted"] += 1
        region_names = fetch_prtcpt_region_detail(
            session=session,
            api_key=api_key,
            ntce_no=ntce_no,
            ntce_ord=ntce_ord,
            logger=logger,
            api_budget=api_budget,
        )
        if not region_names:
            stats["none"] += 1
            with db_session() as conn:
                conn.execute(
                    "UPDATE notices SET region_limit_attempts = ?, region_limit_checked_at = ?, updated_at = ? WHERE id = ?",
                    (attempts, now_iso, now_iso, row["id"]),
                )
            continue
        rtype, regions, note = normalize_region_limit(
            possible_regions=region_names,
            limit_region=row["region"],
            limit_yn="Y",
        )
        stats["filled"] += 1
        with db_session() as conn:
            conn.execute(
                """
                UPDATE notices SET region_limit_type = ?, eligible_regions = ?, region_limit_note = ?,
                    region_limit_attempts = ?, region_limit_checked_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (rtype, json.dumps(regions, ensure_ascii=False), note, attempts, now_iso, now_iso, row["id"]),
            )

    logger.info(
        "지역제한 보완: 대상 %d건 · 조회 %d건 · 확보 %d건 · 정보없음 %d건 · 건너뜀 %d건",
        stats["candidates"],
        stats["attempted"],
        stats["filled"],
        stats["none"],
        stats["skipped"],
    )
    return stats


def sync_from_g2b(
    days: int = DEFAULT_API_SYNC_DAYS,
    bid_types: list[str] | str | None = None,
) -> dict[str, Any]:
    """나라장터 API에서 최근 지정 일수만큼 경기도 전 기관·전 공종 공고를 수집해 DB에 반영한다."""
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
        resolved_types = _resolve_bid_types(bid_types)
        now_kst = datetime.now(KST).replace(second=0, microsecond=0)
        now_iso = now_kst.strftime("%Y-%m-%d %H:%M:%S")
        windows = build_time_windows(
            now_kst=now_kst, total_days=min(max(days, MIN_SYNC_DAYS), MAX_SYNC_DAYS)
        )
        api_budget: dict[str, int] = {"calls": 0, "max": MAX_API_CALLS_PER_RUN}

        raw_items: list[tuple[str, dict[str, Any]]] = []
        bsis_by_type: dict[str, dict[str, tuple[int, int]]] = {}
        region_by_key: dict[str, list[str]] = {}
        type_errors: dict[str, str] = {}
        saved = 0
        filled = 0
        fetch_attempts = 0

        with requests.Session() as session:
            for bid_type in resolved_types:
                try:
                    for start_dt, end_dt in windows:
                        if api_budget["calls"] >= api_budget["max"]:
                            break
                        for item in fetch_bid_window(
                            session=session,
                            api_key=api_key,
                            start_dt=start_dt,
                            end_dt=end_dt,
                            logger=logger,
                            bid_type=bid_type,
                            api_budget=api_budget,
                        ):
                            raw_items.append((bid_type, item))
                    for start_dt, end_dt in windows:
                        if api_budget["calls"] >= api_budget["max"]:
                            break
                        bsis_by_type.setdefault(bid_type, {}).update(
                            fetch_bsis_window(
                                session=session,
                                api_key=api_key,
                                start_dt=start_dt,
                                end_dt=end_dt,
                                logger=logger,
                                bid_type=bid_type,
                                api_budget=api_budget,
                            )
                        )
                except G2BApiError as api_err:
                    if api_err.is_auth_error:
                        raise
                    type_errors[bid_type] = str(api_err)
                    logger.warning("%s 수집을 건너뜁니다(다른 구분은 계속): %s", bid_type, api_err)
                    continue

            matched = [(t, it) for t, it in raw_items if is_gyeonggi_bid(it)]
            if not matched and type_errors and len(type_errors) == len(resolved_types):
                raise G2BApiError(f"모든 업무구분 수집에 실패했습니다: {type_errors}")

            # 참가 가능 지역(지역제한) 정보를 조회 구간별로 한 번에 모은다.
            region_windows = list(windows)
            if len(region_windows) > 1:
                offset = now_kst.hour % len(region_windows)
                region_windows = region_windows[offset:] + region_windows[:offset]
            region_budget: dict[str, int] = {"calls": 0, "max": MAX_REGION_WINDOW_CALLS}
            region_complete = True
            for start_dt, end_dt in region_windows:
                collected, complete = fetch_prtcpt_region_window(
                    session=session,
                    api_key=api_key,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    logger=logger,
                    api_budget=region_budget,
                )
                region_by_key.update(collected)
                region_complete = region_complete and complete

            normalized_items: list[dict[str, Any]] = []
            for bid_type, item in matched:
                ntce_no = str(item.get("bidNtceNo") or "").strip()
                if not ntce_no:
                    continue
                ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
                bssamt = parse_int(item.get("bssamt")) or parse_int(item.get("asignBdgtAmt"))
                a_val = parse_int(item.get("bidPrceCalclAYnAmt"))
                bulk = bsis_by_type.get(bid_type, {}).get(f"{ntce_no}-{ntce_ord}")
                if bulk:
                    bssamt = bssamt or bulk[0]
                    a_val = a_val or bulk[1]

                lookup_done = False
                if (bssamt <= 0 or (a_val <= 0 and bid_type == BID_TYPE_CNSTWK)) and (
                    fetch_attempts < MAX_BSIS_REFRESH_LOOKUPS
                    and api_budget["calls"] < api_budget["max"]
                ):
                    fetch_attempts += 1
                    lookup_done = True
                    amount_window = _notice_amount_window(item, now_kst)
                    detail = fetch_bsis_detail(
                        session=session,
                        api_key=api_key,
                        ntce_no=ntce_no,
                        ntce_ord=ntce_ord,
                        logger=logger,
                        bid_type=bid_type,
                        start_dt=amount_window[0],
                        end_dt=amount_window[1],
                        api_budget=api_budget,
                    )
                    bssamt, a_val = resolve_bsis_amounts(detail, bssamt, a_val)

                normalized = normalize_g2b_notice(
                    item=item,
                    bssamt=bssamt,
                    a_val=a_val,
                    my_city=my_city,
                    neighbor_cities=neighbor_cities,
                    updated_at=now_iso,
                    bid_type=bid_type,
                    possible_regions=region_by_key.get(f"{ntce_no}-{ntce_ord}"),
                )
                if normalized is None:
                    continue
                if f"{ntce_no}-{ntce_ord}" in region_by_key:
                    normalized["region_limit_checked_at"] = now_iso
                elif region_complete and normalized.get("region_limit_type") == REGION_LIMIT_UNKNOWN:
                    # 구간을 끝까지 읽었는데 행이 없으면 지역제한 자체가 없는 공고다.
                    normalized["region_limit_type"] = REGION_LIMIT_NATIONWIDE
                    normalized["eligible_regions"] = []
                normalized["is_closed"] = 1 if is_notice_closed(normalized["close_dt"], now_kst=now_kst) else 0
                if lookup_done:
                    normalized["bsis_attempts"] = 1
                    normalized["bsis_checked_at"] = now_iso
                normalized_items.append(normalized)

            # 네트워크 호출이 끝난 뒤에만 짧은 쓰기 트랜잭션으로 저장한다(서버 동시 요청 보호).
            if normalized_items:
                with db_session() as conn:
                    for normalized in normalized_items:
                        _upsert_notice(conn, normalized, now_iso)
                        saved += 1

            refresh_stats = _refresh_stored_amounts(
                session=session,
                api_key=api_key,
                now_kst=now_kst,
                now_iso=now_iso,
                my_city=my_city,
                neighbor_cities=neighbor_cities,
                api_budget=api_budget,
            )
            filled = refresh_stats.get("filled", 0)
            region_stats = _refresh_stored_regions(
                session=session,
                api_key=api_key,
                now_kst=now_kst,
                now_iso=now_iso,
                api_budget=api_budget,
            )

        _last_sync_info.update(
            {
                "last_run": now_iso,
                "fetched": len(raw_items),
                "matched": len(matched),
                "saved": saved,
                "filled": filled,
                "error": None,
            }
        )
        logger.info(
            "나라장터 동기화 성공: 전체 %d건 조회 / 경기도 %d건 매칭 / %d건 DB 반영 / 기초금액 보완 %d건",
            len(raw_items),
            len(matched),
            saved,
            filled,
        )
        return {"status": "ok", "type_errors": type_errors, "refresh": refresh_stats, "region_refresh": region_stats, **_last_sync_info}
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


app = FastAPI(title="경기도 입찰 비서 (전 공종·전 기관)", lifespan=lifespan)


class ManualNoticeCreate(BaseModel):
    """S2B 또는 자체 공고 수동 등록 요청 스키마."""

    source_system: Literal["S2B", "GOE", "MANUAL"] = "S2B"
    bid_no: str = Field(..., min_length=MIN_TEXT_LENGTH)
    title: str = Field(..., min_length=MIN_TEXT_LENGTH)
    agency: str = Field(..., min_length=MIN_TEXT_LENGTH)
    region: str = "경기도"
    bid_type: Literal["공사", "물품", "용역"] = "공사"
    main_category: str = ""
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
    return {"status": "ok", "my_city": my_city, "bid_types": _resolve_bid_types(), "sync": _last_sync_info}


@app.get("/api/meta")
def api_meta() -> dict[str, Any]:
    """필터 선택지(업무구분·대분류·기관구분·세부공종·지역제한)를 표준 순서로 반환한다."""
    with db_session() as conn:
        rows = conn.execute(
            "SELECT bid_type, main_category, agency_group, sector_tag, sub_categories, COUNT(*) AS cnt "
            "FROM notices GROUP BY bid_type, main_category, agency_group, sector_tag, sub_categories"
        ).fetchall()
        region_rows = conn.execute(
            "SELECT COALESCE(region_limit_type, ?) AS rtype, COUNT(*) AS cnt FROM notices GROUP BY rtype",
            (REGION_LIMIT_UNKNOWN,),
        ).fetchall()

    counts: dict[str, dict[str, int]] = {
        "bid_type": {},
        "main_category": {},
        "agency_group": {},
        "sector": {},
        "region_limit": {},
    }
    for row in region_rows:
        label = str(row["rtype"] or REGION_LIMIT_UNKNOWN)
        counts["region_limit"][label] = counts["region_limit"].get(label, 0) + parse_int(row["cnt"])
    for row in rows:
        cnt = parse_int(row["cnt"])
        for key, value in (
            ("bid_type", row["bid_type"]),
            ("main_category", row["main_category"]),
            ("agency_group", row["agency_group"]),
        ):
            label = str(value or "").strip()
            if label:
                counts[key][label] = counts[key].get(label, 0) + cnt
        for label in _parse_sub_categories(row["sub_categories"]) or [str(row["sector_tag"] or "")]:
            label = label.strip()
            if label:
                counts["sector"][label] = counts["sector"].get(label, 0) + cnt

    def _ordered(values: dict[str, int], order: tuple[str, ...]) -> list[dict[str, Any]]:
        known = [{"value": v, "count": values[v]} for v in order if v in values]
        rest = [
            {"value": v, "count": c}
            for v, c in sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
            if v not in order
        ]
        return known + rest

    return {
        "bid_type": _ordered(counts["bid_type"], DEFAULT_BID_TYPES),
        "main_category": _ordered(counts["main_category"], MAIN_CATEGORY_ORDER),
        "agency_group": _ordered(counts["agency_group"], AGENCY_GROUP_ORDER),
        "sector": _ordered(counts["sector"], ()),
        "region_limit": _ordered(counts["region_limit"], REGION_LIMIT_ORDER),
        "my_region": [{"value": MY_REGION_GYEONGGI, "label": "경기도 전체 (광역·제한없음)"}]
        + [{"value": city, "label": city} for city in GYEONGGI_CITIES],
    }


@app.get("/api/notices")
def api_list_notices(
    priority: int | None = Query(default=None, ge=1, le=3),
    bid_status: Literal["TODO", "BIDDED", "SKIP"] | None = Query(default=None),
    bid_type: Literal["공사", "물품", "용역"] | None = Query(default=None),
    main_category: str | None = Query(default=None),
    sector: str | None = Query(default=None),
    agency_group: str | None = Query(default=None),
    my_region: str | None = Query(default=None),
    region_limit: str | None = Query(default=None),
    include_unknown_region: bool = Query(default=True),
    amount: Literal["all", "missing"] = Query(default="all"),
    include_closed: bool = Query(default=True),
    participable_only: bool = Query(default=False),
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
    if bid_type:
        clauses.append("bid_type = ?")
        params.append(bid_type)
    if main_category:
        clauses.append("main_category = ?")
        params.append(main_category)
    if agency_group:
        clauses.append("agency_group = ?")
        params.append(agency_group)
    if sector:
        clauses.append("(sector_tag = ? OR sub_categories LIKE ?)")
        params.extend([sector, f'%"{sector}"%'])
    if region_limit:
        clauses.append("COALESCE(region_limit_type, ?) = ?")
        params.extend([REGION_LIMIT_UNKNOWN, region_limit])
    resolved_region = normalize_my_region(my_region)
    if resolved_region:
        # 제한없음(전국)·경기도 전체 공고는 어느 경기도 시·군에서나 참가할 수 있다.
        region_clauses = ["COALESCE(region_limit_type, '미확인') IN ('전국', '경기도 전체')"]
        if resolved_region != MY_REGION_GYEONGGI:
            region_clauses.append("eligible_regions LIKE ?")
            params.append(f'%"{resolved_region}"%')
        if include_unknown_region:
            region_clauses.append("COALESCE(region_limit_type, '미확인') = '미확인'")
        clauses.append("(" + " OR ".join(region_clauses) + ")")
    if amount == "missing":
        clauses.append("bssamt <= 0")
    if participable_only:
        clauses.append("COALESCE(is_participable, 1) = 1 AND COALESCE(is_cancelled, 0) = 0")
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
        entry = _row_to_item(row, now_kst)
        if not include_closed and entry["is_closed"]:
            continue
        items.append(entry)

    items.sort(key=lambda x: notice_sort_key(x, now_kst=now_kst))
    return {"my_city": my_city, "my_region": resolved_region, "sync": _last_sync_info, "total": len(items), "items": items}


@app.post("/api/sync")
def api_sync(
    days: int = Query(default=DEFAULT_API_SYNC_DAYS, ge=MIN_SYNC_DAYS, le=MAX_SYNC_DAYS),
    bid_types: str = Query(default=""),
) -> dict[str, Any]:
    """나라장터 공고 동기화를 실행하고 결과를 반환한다."""
    try:
        return sync_from_g2b(days=days, bid_types=bid_types or None)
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
    title = payload.title.strip()
    prio, prio_label = classify_priority(
        bssamt=payload.bssamt,
        region=payload.region,
        agency=payload.agency,
        title=title,
        my_city=my_city,
        neighbor_cities=neighbor_cities,
    )
    main_category = payload.main_category.strip() or classify_main_category(title, payload.bid_type)
    sector_tag = classify_sector(title, main_category)
    sub_categories = classify_sub_categories(title, main_category)
    agency_group = agency_group_for_item(
        {"dminsttNm": payload.agency, "prtcptLmtRgnNm": payload.region}
    )
    region_limit_type, eligible_regions, region_limit_note = normalize_region_limit(
        possible_regions=payload.region
    )
    now_iso = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    presmpt = round(payload.bssamt / VAT_DIVISOR)
    bssamt_est = 0 if payload.bssamt > 0 else estimate_bssamt_from_presmpt(presmpt)
    item = {
        "source_system": payload.source_system,
        "bid_key": bid_key,
        "title": title,
        "agency": payload.agency.strip(),
        "region": payload.region.strip(),
        "region_limit_type": region_limit_type,
        "eligible_regions": eligible_regions,
        "region_limit_note": region_limit_note,
        "bid_type": payload.bid_type,
        "main_category": main_category,
        "sector_tag": sector_tag,
        "sub_categories": sub_categories,
        "agency_group": agency_group,
        "close_dt": payload.close_dt.strip(),
        "open_dt": "",
        "notice_dt": now_iso,
        "bssamt": payload.bssamt,
        "presmpt_prce": presmpt,
        "bssamt_est": bssamt_est,
        "a_value": payload.a_value,
        "lwlt_rate": payload.lwlt_rate,
        "priority": prio,
        "priority_label": prio_label,
        "contract_method": classify_contract_method(title, "", payload.bssamt),
        "is_cancelled": 0,
        "is_participable": 1,
        "is_closed": 0,
        "bsis_status": BSIS_STATUS_CONFIRMED if payload.bssamt > 0 else BSIS_STATUS_PENDING,
        "bsis_attempts": 0,
        "bsis_checked_at": "",
        "memo": payload.memo.strip(),
        "detail_url": payload.detail_url.strip(),
        "options": calc_bid_options(payload.bssamt, payload.a_value, payload.lwlt_rate),
    }
    with db_session() as conn:
        _upsert_notice(conn, item, now_iso)
        # 수동 등록은 사내 메모를 입력값으로 갱신한다(투찰 상태는 보존).
        conn.execute("UPDATE notices SET memo = ? WHERE bid_key = ?", (payload.memo.strip(), bid_key))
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
<title>경기도 입찰 비서 (전 공종·전 기관)</title>
<script src="https://cdn.tailwindcss.com/3.4.17"></script>
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen">
  <header class="sticky top-0 z-20 bg-white/95 backdrop-blur border-b border-slate-200">
    <div class="max-w-6xl mx-auto px-4 h-16 flex items-center justify-between gap-2">
      <div>
        <h1 class="text-base sm:text-lg font-bold text-slate-900">경기도 입찰 비서 <span class="text-slate-400 font-normal text-xs">전 공종·전 기관</span></h1>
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

  <main class="max-w-6xl mx-auto px-4 py-5 space-y-4">
    <div class="bg-white border border-slate-200 rounded-xl p-3.5 space-y-2.5">
      <div class="grid grid-cols-1 sm:grid-cols-4 gap-2.5">
        <input id="q" type="text" placeholder="공고명, 기관, 지역, 메모 검색..." class="sm:col-span-2 px-3 py-2 text-sm rounded-lg border border-slate-300" />
        <select id="f-type" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">구분: 전체</option>
        </select>
        <select id="f-category" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">공종: 전체</option>
        </select>
      </div>
      <div class="grid grid-cols-1 sm:grid-cols-4 gap-2.5">
        <select id="f-sector" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">세부업종: 전체</option>
        </select>
        <select id="f-agency" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white">
          <option value="">기관: 전체</option>
        </select>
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
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
        <select id="f-my-region" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white font-semibold" title="내 소재지(참가 가능 지역)">
          <option value="">내 소재지: 전체 보기(지역제한 무관)</option>
        </select>
        <select id="f-region-limit" class="px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white" title="지역제한 유형">
          <option value="">지역제한: 전체</option>
        </select>
        <label class="inline-flex items-center gap-2 px-3 py-2 text-sm rounded-lg border border-slate-300 bg-white cursor-pointer select-none">
          <input id="include-unknown-region" type="checkbox" checked class="rounded border-slate-300 text-blue-700" />
          <span class="text-slate-700">지역제한 미확인 공고 포함</span>
        </label>
      </div>
      <div class="flex flex-wrap items-center gap-3 text-xs text-slate-600">
        <label class="inline-flex items-center gap-1.5 cursor-pointer select-none">
          <input id="hide-closed" type="checkbox" checked class="rounded border-slate-300 text-blue-700" />
          <span>마감된 공고 숨기기</span>
        </label>
        <label class="inline-flex items-center gap-1.5 cursor-pointer select-none">
          <input id="hide-inactive" type="checkbox" checked class="rounded border-slate-300 text-blue-700" />
          <span>취소·수의시담(참여 불가) 숨기기</span>
        </label>
        <label class="inline-flex items-center gap-1.5 cursor-pointer select-none">
          <input id="only-missing" type="checkbox" class="rounded border-slate-300 text-blue-700" />
          <span>기초금액 미확보만 보기</span>
        </label>
      </div>
    </div>

    <div id="list" class="space-y-3"></div>
  </main>

  <div id="add-modal" class="fixed inset-0 z-30 hidden items-center justify-center bg-slate-900/50 p-4">
    <form id="add-form" class="bg-white rounded-2xl max-w-lg w-full p-5 space-y-3 shadow-xl max-h-[90vh] overflow-y-auto">
      <div class="flex items-center justify-between border-b pb-2.5">
        <h2 class="font-bold text-base">S2B · 자체 입찰 공고 등록</h2>
        <button type="button" id="btn-close-add" class="text-slate-400 hover:text-slate-700 text-lg">✕</button>
      </div>
      <div class="grid grid-cols-2 gap-2.5">
        <select id="a-src" class="px-3 py-2 text-sm border rounded-lg"><option value="S2B">학교장터 (S2B)</option><option value="GOE">교육청 자체</option><option value="MANUAL">기타</option></select>
        <input id="a-no" required minlength="2" placeholder="공고번호 (예: S2B-2026-01)" class="px-3 py-2 text-sm border rounded-lg" />
      </div>
      <input id="a-title" required minlength="2" placeholder="공고명 *" class="w-full px-3 py-2 text-sm border rounded-lg" />
      <div class="grid grid-cols-3 gap-2.5">
        <input id="a-agency" required minlength="2" placeholder="수요기관명 (예: 파주교육지원청)" class="col-span-2 px-3 py-2 text-sm border rounded-lg" />
        <select id="a-type" class="px-3 py-2 text-sm border rounded-lg"><option value="공사">공사</option><option value="물품">물품</option><option value="용역">용역</option></select>
      </div>
      <div class="grid grid-cols-2 gap-2.5">
        <input id="a-region" value="경기도" placeholder="지역제한" class="px-3 py-2 text-sm border rounded-lg" />
        <input id="a-category" placeholder="공종(비우면 자동 분류)" class="px-3 py-2 text-sm border rounded-lg" />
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

const STATUS_TEXT = {
  confirmed: '기초금액 확보',
  pending: '기초금액 재조회 중',
  unpublished: '기초금액 미공개(발주기관)',
  not_applicable: '기초금액 없음(취소·수의시담)',
};

const REGION_LIMIT_CLS = {
  '전국': 'bg-slate-100 text-slate-700',
  '경기도 전체': 'bg-sky-100 text-sky-800',
  '시·군 제한': 'bg-amber-100 text-amber-900',
  '타 시·도': 'bg-rose-100 text-rose-700',
  '미확인': 'bg-slate-100 text-slate-500',
};

function regionLimitText(n) {
  const rtype = String(n.region_limit_type || '미확인');
  const regions = Array.isArray(n.eligible_regions) ? n.eligible_regions : [];
  if (rtype === '시·군 제한') return regions.length ? `${regions.join('·')} 제한` : '시·군 제한';
  if (rtype === '타 시·도') return regions.length ? `${regions.join('·')} 제한` : '타 시·도 제한';
  if (rtype === '경기도 전체') return '경기도 전체';
  if (rtype === '전국') return '지역제한 없음';
  return '지역 미확인';
}

async function loadMeta() {
  try {
    const res = await fetch('/api/meta');
    if (!res.ok) return;
    const meta = await res.json();
    const fill = (id, label, rows) => {
      const sel = document.getElementById(id);
      rows.forEach((row) => {
        const opt = document.createElement('option');
        opt.value = row.value;
        opt.textContent = `${row.value} (${row.count})`;
        sel.appendChild(opt);
      });
      sel.setAttribute('title', label);
    };
    fill('f-type', '구분', meta.bid_type || []);
    fill('f-category', '공종', meta.main_category || []);
    fill('f-sector', '세부업종', meta.sector || []);
    fill('f-agency', '기관', meta.agency_group || []);
    const regionSel = document.getElementById('f-my-region');
    regionSel.innerHTML = '<option value="">내 소재지: 전체 보기(지역제한 무관)</option>';
    (meta.my_region || []).forEach((row) => {
      const opt = document.createElement('option');
      opt.value = row.value;
      opt.textContent = row.label || row.value;
      regionSel.appendChild(opt);
    });
    const limitSel = document.getElementById('f-region-limit');
    limitSel.innerHTML = '<option value="">지역제한: 전체</option>';
    (meta.region_limit || []).forEach((row) => {
      const opt = document.createElement('option');
      opt.value = row.value;
      opt.textContent = `${row.value} (${row.count})`;
      limitSel.appendChild(opt);
    });
  } catch {
    /* 필터 선택지는 없어도 목록 조회는 계속한다 */
  }
}

function optionRows(options, muted) {
  return (options || []).map((o) => `
    <div class="flex items-center justify-between text-xs py-1 border-t border-slate-100 ${muted ? 'opacity-80' : ''}">
      <span class="text-slate-600">${escapeHtml(o.label)} (${escapeHtml(o.rate)}%)</span>
      <div class="flex items-center gap-2">
        <strong class="font-mono ${muted ? 'text-slate-600' : 'text-blue-800'}">${formatWon(o.price)}</strong>
        <button type="button" data-copy-price="${escapeHtml(o.price)}" class="px-2 py-0.5 rounded border border-slate-300 hover:bg-slate-100">복사</button>
      </div>
    </div>`).join('');
}

async function loadNotices() {
  try {
    const params = new URLSearchParams();
    const q = document.getElementById('q').value.trim();
    const prio = document.getElementById('prio').value;
    const st = document.getElementById('st').value;
    const type = document.getElementById('f-type').value;
    const category = document.getElementById('f-category').value;
    const sector = document.getElementById('f-sector').value;
    const agency = document.getElementById('f-agency').value;
    const hideClosed = document.getElementById('hide-closed').checked;
    const hideInactive = document.getElementById('hide-inactive').checked;
    const onlyMissing = document.getElementById('only-missing').checked;
    const myRegion = document.getElementById('f-my-region').value;
    const regionLimit = document.getElementById('f-region-limit').value;
    const includeUnknownRegion = document.getElementById('include-unknown-region').checked;
    if (q) params.set('q', q);
    if (prio) params.set('priority', prio);
    if (st) params.set('bid_status', st);
    if (type) params.set('bid_type', type);
    if (category) params.set('main_category', category);
    if (sector) params.set('sector', sector);
    if (agency) params.set('agency_group', agency);
    if (hideInactive) params.set('participable_only', 'true');
    if (onlyMissing) params.set('amount', 'missing');
    if (myRegion) params.set('my_region', myRegion);
    if (regionLimit) params.set('region_limit', regionLimit);
    params.set('include_unknown_region', includeUnknownRegion ? 'true' : 'false');
    params.set('include_closed', hideClosed ? 'false' : 'true');

    const res = await fetch('/api/notices?' + params.toString());
    if (!res.ok) throw new Error('목록을 불러오지 못했습니다.');
    const data = await res.json();
    document.getElementById('sub-status').textContent =
      `표시 ${data.total}건 · 최근 동기화: ${data.sync.last_run || '아직 없음 (새로고침 클릭)'}` +
      (data.sync.filled ? ` · 직전 보완 ${data.sync.filled}건` : '');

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
      const opts = optionRows(n.options, false);
      const estOpts = (!opts && n.bssamt_est > 0) ? optionRows(n.options_est, true) : '';
      const missingHint = (!opts && !estOpts)
        ? `<p class="text-xs text-amber-700">${escapeHtml(STATUS_TEXT[n.bsis_status] || '기초금액 미확보')} (다음 새로고침 때 자동 재조회)</p>`
        : '';
      const estHint = estOpts
        ? `<p class="text-[11px] text-amber-700">기초금액 미공개 → 추정금액(${formatWon(n.bssamt_est)}) 기준 참고 계산입니다. 사정률에 따라 실제 기초금액과 다를 수 있습니다.</p>`
        : '';
      const safeDetailUrl = sanitizeUrl(n.detail_url);
      const badge = (text, cls) => `<span class="px-2 py-0.5 rounded text-xs font-semibold ${cls}">${escapeHtml(text)}</span>`;
      return `
        <article class="${cardBg} border border-slate-200 rounded-xl p-4 space-y-2 shadow-sm">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="px-2 py-0.5 rounded text-xs font-bold ${pCls}">${escapeHtml(n.priority_label)}</span>
              ${badge(n.bid_type || '공사', 'bg-indigo-100 text-indigo-800')}
              ${badge(n.main_category || '-', 'bg-slate-100 text-slate-700')}
              ${n.agency_group ? badge(n.agency_group, 'bg-slate-100 text-slate-700') : ''}
              ${badge(regionLimitText(n), REGION_LIMIT_CLS[n.region_limit_type] || REGION_LIMIT_CLS['미확인'])}
              ${n.is_revised ? badge('정정', 'bg-rose-100 text-rose-700') : ''}
              ${n.is_cancelled ? badge('취소공고', 'bg-rose-600 text-white') : ''}
              ${n.is_participable === 0 && !n.is_cancelled ? badge('수의시담·참여불가', 'bg-amber-200 text-amber-900') : ''}
              ${n.is_closed ? badge('마감됨', 'bg-slate-600 text-white') : ''}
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
            <span><strong>참가 가능 지역:</strong> ${escapeHtml(regionLimitText(n))}${n.region_limit_note ? ` (${escapeHtml(n.region_limit_note)})` : ''}</span>
            <span><strong>마감:</strong> ${escapeHtml(n.close_dt || '-')}</span>
            <span><strong>기초:</strong> ${n.bssamt > 0 ? formatWon(n.bssamt) : '미확보'} (A값 ${formatWon(n.a_value)} · 하한 ${escapeHtml(n.lwlt_rate)}%)</span>
          </div>
          ${estHint}
          ${opts ? `<div class="pt-1">${opts}</div>` : ''}
          ${estOpts ? `<div class="pt-1">${estOpts}</div>` : ''}
          ${missingHint}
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
    showToast(`수집 완료: 조회 ${data.fetched}건 · 경기도 ${data.matched}건 · 반영 ${data.saved}건 · 기초금액 보완 ${data.filled}건`);
    await loadMeta();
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
      bid_type: document.getElementById('a-type').value,
      main_category: document.getElementById('a-category').value.trim(),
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
    await loadMeta();
    await loadNotices();
  } catch (err) {
    showToast('등록 실패: ' + err.message);
  }
});

['q', 'prio', 'st', 'f-type', 'f-category', 'f-sector', 'f-agency', 'f-my-region', 'f-region-limit'].forEach((id) =>
  document.getElementById(id).addEventListener('input', loadNotices)
);
['hide-closed', 'hide-inactive', 'only-missing', 'include-unknown-region'].forEach((id) =>
  document.getElementById(id).addEventListener('change', loadNotices)
);
loadMeta().then(loadNotices);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """내장 모바일/PC 반응형 입찰 대시보드 HTML을 반환한다."""
    return INDEX_HTML
