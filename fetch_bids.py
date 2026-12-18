#!/usr/bin/env python3
"""
경기도 공공입찰(전 기관·전 공종) 나라장터 자동 수집기 (GitHub Actions + GitHub Pages용).

주요 동작:
- 조달청 나라장터 입찰공고정보서비스(BidPublicInfoService02)의 공사·물품·용역 오퍼레이션 호출
- 7일 조회 제한 회피를 위해 구간 분할(최근 12일) 수집
- 경기도 소재 기관(경기도교육청·지자체·공공기관) 공고를 업무구분·대분류·기관구분과 함께 적재
- 실질적인 공고 변동(신규·정정·기초금액 발표·마감 상태 전환·보관 기한 만료) 시에만
  docs/data.json을 갱신하여 불필요한 빈 Git 커밋 생성을 방지
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from bid_core import (
    AGENCY_GROUP_ORDER,
    OTHER_REGION_TOKENS,
    BID_TYPE_CNSTWK,
    BID_TYPE_SERVC,
    BID_TYPE_THNG,
    BSIS_STATUS_CONFIRMED,
    BSIS_STATUS_NOT_APPLICABLE,
    BSIS_STATUS_PENDING,
    BSIS_STATUS_UNPUBLISHED,
    DEFAULT_BID_TYPES,
    DEFAULT_SYNC_DAYS,
    G2BApiError,
    KST,
    MAIN_CATEGORY_ORDER,
    REGION_LIMIT_NATIONWIDE,
    REGION_LIMIT_ORDER,
    REGION_LIMIT_UNKNOWN,
    RETENTION_DAYS,
    VAT_DIVISOR,
    agency_group_for_item,
    build_time_windows,
    calc_bid_options,
    classify_contract_method,
    classify_main_category,
    classify_priority,
    classify_sector,
    configure_logger,
    default_lwlt_for,
    estimate_bssamt_from_presmpt,
    fetch_bsis_detail,
    fetch_bsis_window,
    fetch_cnstwk_window,
    fetch_prtcpt_region_detail,
    fetch_prtcpt_region_window,
    fetch_servc_window,
    fetch_thng_window,
    is_gyeonggi_bid,
    is_notice_closed,
    load_dotenv_file,
    normalize_g2b_notice,
    normalize_region_limit,
    notice_sort_key,
    parse_int,
    resolve_bsis_amounts,
)

load_dotenv_file()
logger = configure_logger("goe_bid_collector")

DATA_PATH = Path("docs/data.json")
DATA_JS_PATH = Path("docs/data.js")
SUMMARY_PATH = Path("docs/summary.json")
OPEN_DATA_PATH = Path("docs/open_data.json")
MAX_PREVIEW_ITEMS = 200
# 한 번에 보관할 최대 공고 수(파일 비대화 방지, 진행 중·마감 임박 순으로 남긴다)
MAX_STORED_ITEMS = int(os.environ.get("MAX_STORED_ITEMS", "6000") or 6000)
# 기초금액 상세 API 호출 한도(물품·용역 누락분이 많아 호출 폭증하는 것을 막는다)
MAX_BSIS_LOOKUPS = int(os.environ.get("MAX_BSIS_LOOKUPS", "40") or 40)
# 저장된 미확보 공고를 다시 조회하는 한 실행당 호출 한도(주기 동기화마다 자동 보완용)
MAX_BSIS_REFRESH_LOOKUPS = int(os.environ.get("MAX_BSIS_REFRESH_LOOKUPS", "20") or 20)
# 한 공고를 최대 몇 번까지 재조회할지(발주기관 미공개 공고에 무한 호출하지 않도록)
MAX_BSIS_ATTEMPTS = int(os.environ.get("MAX_BSIS_ATTEMPTS", "3") or 3)
# 같은 공고를 다시 조회하기까지 기다리는 시간(시간 단위)
BSIS_RETRY_COOLDOWN_HOURS = int(os.environ.get("BSIS_RETRY_COOLDOWN_HOURS", "12") or 12)
# 지역제한(참가가능지역) 보완: 실행 1회당 조회 수·공고별 최대 시도·재시도 대기시간
MAX_REGION_LOOKUPS = int(os.environ.get("MAX_REGION_LOOKUPS", "40") or 40)
MAX_REGION_ATTEMPTS = int(os.environ.get("MAX_REGION_ATTEMPTS", "3") or 3)
REGION_RETRY_COOLDOWN_HOURS = int(os.environ.get("REGION_RETRY_COOLDOWN_HOURS", "24") or 24)
# 참가가능지역 구간 수집 전용 호출 한도(공고 목록·기초금액 호출 예산을 잠식하지 않게 따로 둔다)
MAX_REGION_WINDOW_CALLS = int(os.environ.get("MAX_REGION_WINDOW_CALLS", "45") or 45)
# 실행 1회당 나라장터 API 호출 총 예산(일일 트래픽 한도 보호, 기본 40회/시간 ≒ 960회/일)
MAX_API_CALLS_PER_RUN = int(os.environ.get("MAX_API_CALLS_PER_RUN", "80") or 80)
COMPARE_KEYS: tuple[str, ...] = (
    "source_system",
    "bid_key",
    "title",
    "agency",
    "region",
    "region_limit_type",
    "eligible_regions",
    "region_limit_note",
    "bid_type",
    "main_category",
    "agency_group",
    "close_dt",
    "open_dt",
    "notice_dt",
    "bssamt",
    "presmpt_prce",
    "a_value",
    "lwlt_rate",
    "priority",
    "priority_label",
    "contract_method",
    "sector_tag",
    "sub_categories",
    "ntce_kind",
    "bid_method",
    "is_cancelled",
    "is_participable",
    "is_urgent",
    "is_revised",
    "is_closed",
    "detail_url",
    "options",
    "bssamt_est",
    "bsis_status",
)


def _parse_notice_datetime(value: Any) -> datetime | None:
    """공고 일시 문자열을 KST 기준 datetime으로 변환한다(파싱 불가 시 None)."""
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned[: len(fmt) + 2].strip(), fmt).replace(tzinfo=KST)
        except ValueError:
            continue
    return None


def _entry_lwlt(entry: dict[str, Any]) -> float:
    """공고의 낙찰하한율을 읽고, 비어 있거나 이상하면 업무구분·금액 기준 기본값을 쓴다."""
    try:
        rate = float(entry.get("lwlt_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    if 0 < rate <= 100:
        return rate
    base = parse_int(entry.get("bssamt")) or parse_int(entry.get("presmpt_prce"))
    return default_lwlt_for(base, bid_type=str(entry.get("bid_type") or BID_TYPE_CNSTWK))


def sync_amount_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """공고 항목의 금액 관련 파생 필드(상태·참고금액·참고투찰가)를 일관되게 맞춘다."""
    bssamt = parse_int(entry.get("bssamt"))
    presmpt = parse_int(entry.get("presmpt_prce"))
    entry.setdefault("bsis_attempts", 0)
    entry.setdefault("bsis_checked_at", "")
    if bssamt > 0:
        entry["bsis_status"] = BSIS_STATUS_CONFIRMED
        entry["bssamt_est"] = 0
        return entry

    if not entry.get("is_participable"):
        entry["bsis_status"] = BSIS_STATUS_NOT_APPLICABLE
    elif str(entry.get("bsis_status") or "") not in (BSIS_STATUS_PENDING, BSIS_STATUS_UNPUBLISHED):
        entry["bsis_status"] = BSIS_STATUS_PENDING

    if not entry.get("bssamt_est"):
        entry["bssamt_est"] = estimate_bssamt_from_presmpt(presmpt)
    return entry


def apply_bsis_amounts(
    entry: dict[str, Any],
    bssamt: int,
    a_val: int,
    my_city: str,
    neighbor_cities: list[str],
    now_iso: str | None = None,
) -> bool:
    """기초금액을 확보한 공고의 금액·투찰가·우선순위를 다시 계산한다(확보 실패 시 False)."""
    if bssamt <= 0:
        return False
    entry["bssamt"] = bssamt
    if a_val > 0:
        entry["a_value"] = a_val
    resolved_a = parse_int(entry.get("a_value"))
    if parse_int(entry.get("presmpt_prce")) <= 0:
        entry["presmpt_prce"] = round(bssamt / VAT_DIVISOR)
    lwlt = _entry_lwlt(entry)
    entry["lwlt_rate"] = lwlt
    entry["options"] = calc_bid_options(bssamt, resolved_a, lwlt)
    prio, prio_label = classify_priority(
        bssamt=bssamt,
        region=str(entry.get("region") or ""),
        agency=str(entry.get("agency") or ""),
        title=str(entry.get("title") or ""),
        my_city=my_city,
        neighbor_cities=neighbor_cities,
        bid_type=str(entry.get("bid_type") or ""),
        main_category=str(entry.get("main_category") or ""),
    )
    entry["priority"] = prio
    entry["priority_label"] = prio_label
    entry["bsis_status"] = BSIS_STATUS_CONFIRMED
    entry["bssamt_est"] = 0
    if now_iso:
        entry["updated_at"] = now_iso
    return True


def _needs_amount_refresh(entry: dict[str, Any]) -> bool:
    """기초금액 재조회가 필요한 공고인지 판단한다(공사는 A값 누락도 포함)."""
    if parse_int(entry.get("bssamt")) <= 0:
        return True
    if str(entry.get("bid_type") or BID_TYPE_CNSTWK) == BID_TYPE_CNSTWK:
        # 기초금액은 있는데 A값만 비어 있는 공고는 정해진 횟수까지만 다시 확인한다.
        return parse_int(entry.get("a_value")) <= 0 and (
            parse_int(entry.get("bsis_attempts")) < MAX_BSIS_ATTEMPTS
        )
    return False


def refresh_missing_amounts(
    merged: dict[str, dict[str, Any]],
    session: Any,
    api_key: str,
    now_kst: datetime,
    now_iso: str,
    my_city: str,
    neighbor_cities: list[str],
    max_lookups: int = MAX_BSIS_REFRESH_LOOKUPS,
    api_budget: dict[str, int] | None = None,
    logger: Any = None,
) -> dict[str, int]:
    """기초금액이 비어 있는 저장 공고(마감 전 우선)를 다시 조회해 자동 보완한다.

    이미 확보한 공고·취소/수의시담처럼 실제로 금액이 없는 공고는 건너뛰고,
    조회 결과가 없는 공고는 일정 횟수까지만 재시도한 뒤 '미공개'로 확정한다.
    """
    log = logger if logger is not None else globals()["logger"]
    stats: dict[str, int] = {
        "candidates": 0,
        "attempted": 0,
        "filled": 0,
        "a_value_filled": 0,
        "unpublished": 0,
        "not_applicable": 0,
        "skipped_cooldown": 0,
        "skipped_budget": 0,
    }
    if max_lookups <= 0:
        return stats

    candidates: list[dict[str, Any]] = []
    for entry in merged.values():
        if not _needs_amount_refresh(entry):
            continue
        if not entry.get("is_participable", 1):
            entry["bsis_status"] = BSIS_STATUS_NOT_APPLICABLE
            stats["not_applicable"] += 1
            continue
        if str(entry.get("bsis_status") or "") == BSIS_STATUS_UNPUBLISHED:
            continue
        if parse_int(entry.get("bsis_attempts")) >= MAX_BSIS_ATTEMPTS:
            if parse_int(entry.get("bssamt")) <= 0:
                entry["bsis_status"] = BSIS_STATUS_UNPUBLISHED
            continue
        candidates.append(entry)
    stats["candidates"] = len(candidates)

    def _order(entry: dict[str, Any]) -> tuple[int, float]:
        closed = 1 if is_notice_closed(str(entry.get("close_dt") or ""), now_kst=now_kst) else 0
        close_dt = _parse_notice_datetime(entry.get("close_dt"))
        if close_dt is None:
            return (closed, float("inf"))
        stamp = close_dt.timestamp()
        # 마감 전 공고는 마감이 임박한 순, 마감된 공고는 최근 마감분 순으로 보완한다.
        return (closed, stamp if closed == 0 else -stamp)

    candidates.sort(key=_order)

    for entry in candidates:
        if stats["attempted"] >= max_lookups:
            stats["skipped_budget"] += 1
            continue
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            stats["skipped_budget"] += 1
            continue
        attempts = parse_int(entry.get("bsis_attempts"))
        checked_at = _parse_notice_datetime(entry.get("bsis_checked_at"))
        if checked_at is not None:
            elapsed_hours = (now_kst - checked_at).total_seconds() / 3600
            if elapsed_hours < BSIS_RETRY_COOLDOWN_HOURS:
                stats["skipped_cooldown"] += 1
                continue
        closed = is_notice_closed(str(entry.get("close_dt") or ""), now_kst=now_kst)
        if closed and attempts >= 1 and parse_int(entry.get("bssamt")) <= 0:
            # 마감된 공고는 한 번 확인했으면 더 조회하지 않고 미공개로 정리한다.
            entry["bsis_status"] = BSIS_STATUS_UNPUBLISHED
            stats["unpublished"] += 1
            continue

        parts = str(entry.get("bid_key") or "").split("-")
        if len(parts) < 3 or parts[0] != "G2B":
            continue
        ntce_no, ntce_ord = parts[1], parts[2]
        bid_type = str(entry.get("bid_type") or BID_TYPE_CNSTWK)
        amount_start, amount_end = notice_amount_window(entry, now_kst)
        detail = fetch_bsis_detail(
            session=session,
            api_key=api_key,
            ntce_no=ntce_no,
            ntce_ord=ntce_ord,
            logger=log,
            bid_type=bid_type,
            start_dt=amount_start,
            end_dt=amount_end,
            api_budget=api_budget,
        )
        stats["attempted"] += 1
        before_amount = parse_int(entry.get("bssamt"))
        before_a = parse_int(entry.get("a_value"))
        bssamt, a_val = resolve_bsis_amounts(detail, before_amount, before_a)
        entry["bsis_attempts"] = attempts + 1
        entry["bsis_checked_at"] = now_iso
        gained_amount = bssamt > before_amount
        gained_a = a_val > before_a
        if gained_amount or (gained_a and before_amount > 0):
            # 새로 얻은 값이 있으면 금액·투찰가·우선순위를 다시 계산한다.
            apply_bsis_amounts(entry, bssamt, a_val, my_city, neighbor_cities, now_iso=now_iso)
            stats["filled" if gained_amount else "a_value_filled"] += 1
            continue
        if before_amount > 0:
            # 기초금액은 이미 확보한 공고 — A값만 확인되지 않은 상태로 둔다.
            entry["bsis_status"] = BSIS_STATUS_CONFIRMED
            continue
        if entry["bsis_attempts"] >= MAX_BSIS_ATTEMPTS:
            entry["bsis_status"] = BSIS_STATUS_UNPUBLISHED
            stats["unpublished"] += 1
        else:
            entry["bsis_status"] = BSIS_STATUS_PENDING

    log.info(
        "기초금액 보완: 대상 %d건 · 조회 %d건 · 확보 %d건 · 미공개 %d건 · 예산대기 %d건 · 쿨다운 %d건",
        stats["candidates"],
        stats["attempted"],
        stats["filled"],
        stats["unpublished"],
        stats["skipped_budget"],
        stats["skipped_cooldown"],
    )
    return stats


def summarize_regions(items: list[dict[str, Any]], refresh_stats: dict[str, int] | None = None) -> dict[str, Any]:
    """지역제한(참가 가능 지역) 유형별 건수를 집계한다."""
    counts: Counter[str] = Counter()
    for entry in items:
        rtype = str(entry.get("region_limit_type") or REGION_LIMIT_UNKNOWN)
        counts[rtype] += 1
    summary: dict[str, Any] = {
        "by_type": {rtype: counts[rtype] for rtype in REGION_LIMIT_ORDER if counts.get(rtype)},
        "unknown": counts.get(REGION_LIMIT_UNKNOWN, 0),
    }
    if refresh_stats is not None:
        summary["last_refresh"] = dict(refresh_stats)
    return summary


def _needs_region_refresh(entry: dict[str, Any]) -> bool:
    """지역제한 정보를 다시 조회할 공고인지 판단한다(아직 미확인인 공고만)."""
    rtype = str(entry.get("region_limit_type") or "").strip()
    if rtype and rtype != REGION_LIMIT_UNKNOWN:
        return False
    return True


def refresh_region_limits(
    merged: dict[str, dict[str, Any]],
    session: Any,
    api_key: str,
    now_kst: datetime,
    now_iso: str,
    max_lookups: int = MAX_REGION_LOOKUPS,
    api_budget: dict[str, int] | None = None,
    logger: Any = None,
) -> dict[str, int]:
    """지역제한이 미확인인 저장 공고(마감 임박 우선)를 참가가능지역 API로 보완한다.

    참가가능지역 조회는 공고 1건단위 호출이라 매 실행 정해진 건수만 확인하고,
    확보한 공고는 attempts/checked_at을 남겨 같은 공고를 반복 호출하지 않는다.
    """
    log = logger if logger is not None else globals()["logger"]
    stats: dict[str, int] = {
        "candidates": 0,
        "attempted": 0,
        "filled": 0,
        "none": 0,
        "skipped_cooldown": 0,
        "skipped_budget": 0,
    }
    if max_lookups <= 0:
        return stats

    candidates: list[dict[str, Any]] = [
        entry
        for entry in merged.values()
        if _needs_region_refresh(entry)
        and str(entry.get("bid_key") or "").startswith("G2B-")
        and parse_int(entry.get("region_limit_attempts")) < MAX_REGION_ATTEMPTS
    ]
    stats["candidates"] = len(candidates)

    def _order(entry: dict[str, Any]) -> tuple[int, float]:
        closed = 1 if is_notice_closed(str(entry.get("close_dt") or ""), now_kst=now_kst) else 0
        close_dt = _parse_notice_datetime(entry.get("close_dt"))
        stamp = close_dt.timestamp() if close_dt is not None else float("inf")
        return (closed, stamp if closed == 0 else -stamp)

    candidates.sort(key=_order)

    for entry in candidates:
        if stats["attempted"] >= max_lookups:
            stats["skipped_budget"] += 1
            continue
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            stats["skipped_budget"] += 1
            continue
        checked_at = _parse_notice_datetime(entry.get("region_limit_checked_at"))
        if checked_at is not None:
            elapsed_hours = (now_kst - checked_at).total_seconds() / 3600
            if elapsed_hours < REGION_RETRY_COOLDOWN_HOURS:
                stats["skipped_cooldown"] += 1
                continue

        parts = str(entry.get("bid_key") or "").split("-")
        if len(parts) < 3 or parts[0] != "G2B":
            continue
        ntce_no, ntce_ord = parts[1], parts[2]
        attempts = parse_int(entry.get("region_limit_attempts")) + 1
        stats["attempted"] += 1
        region_names = fetch_prtcpt_region_detail(
            session=session,
            api_key=api_key,
            ntce_no=ntce_no,
            ntce_ord=ntce_ord,
            logger=log,
            api_budget=api_budget,
        )
        entry["region_limit_attempts"] = attempts
        entry["region_limit_checked_at"] = now_iso
        if not region_names:
            stats["none"] += 1
            continue
        rtype, regions, note = normalize_region_limit(
            possible_regions=region_names,
            limit_region=entry.get("region"),
            limit_yn="Y",  # 참가가능지역 응답이 있으면 제한이 있는 공고다.
        )
        entry["region_limit_type"] = rtype
        entry["eligible_regions"] = regions
        if note:
            entry["region_limit_note"] = note
        stats["filled"] += 1

    log.info(
        "지역제한 보완: 대상 %d건 · 조회 %d건 · 확보 %d건 · 정보없음 %d건 · 쿨다운 %d건 · 예산대기 %d건",
        stats["candidates"],
        stats["attempted"],
        stats["filled"],
        stats["none"],
        stats["skipped_cooldown"],
        stats["skipped_budget"],
    )
    return stats


def summarize_amounts(
    items: list[dict[str, Any]],
    refresh_stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """공사 공고의 기초금액 확보 현황을 상태별로 집계한다."""
    construction = [
        it for it in items if str(it.get("bid_type") or BID_TYPE_CNSTWK) == BID_TYPE_CNSTWK
    ]
    missing = [it for it in construction if parse_int(it.get("bssamt")) <= 0]
    open_missing = [it for it in missing if not is_notice_closed(str(it.get("close_dt") or ""))]
    status_counts: dict[str, int] = {}
    for entry in items:
        key = str(entry.get("bsis_status") or BSIS_STATUS_PENDING)
        status_counts[key] = status_counts.get(key, 0) + 1
    summary: dict[str, Any] = {
        "construction_total": len(construction),
        "construction_with_amount": len(construction) - len(missing),
        "construction_missing": len(missing),
        "construction_missing_open": len(open_missing),
        "status_counts": status_counts,
    }
    if refresh_stats is not None:
        summary["last_refresh"] = dict(refresh_stats)
    return summary


def load_existing_payload(data_path: Path = DATA_PATH) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """기존 docs/data.json 파일에서 전체 페이로드와 bid_key 인덱스 맵을 읽어온다."""
    if not data_path.exists():
        return {}, {}
    try:
        obj = json.loads(data_path.read_text(encoding="utf-8"))
        indexed = {it["bid_key"]: it for it in obj.get("items", []) if it.get("bid_key")}
        return obj, indexed
    except (OSError, json.JSONDecodeError, KeyError, TypeError) as exc:
        logger.warning("기존 데이터 파일 로드 실패로 빈 상태에서 재구축합니다 [%s]: %s", type(exc).__name__, exc)
        return {}, {}


def has_substantive_item_change(old_item: dict[str, Any] | None, new_item: dict[str, Any]) -> bool:
    """기존 공고와 신규 수집 공고 간에 실질적인 필드 변경이 있는지 비교한다."""
    if old_item is None:
        return True
    return any(old_item.get(key) != new_item.get(key) for key in COMPARE_KEYS)


def notice_amount_window(item: dict[str, Any], now_kst: datetime) -> tuple[datetime, datetime]:
    """공고 게시일 기준 7일 이내 창을 만들어 기초금액 상세 조회에 쓴다(API 조회기간 제한)."""
    raw = str(item.get("bidNtceDt") or item.get("rgstDt") or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            base = datetime.strptime(raw[: len(fmt) + 2].strip(), fmt).replace(tzinfo=KST)
            start = base - timedelta(days=1)
            return start, start + timedelta(days=6)
        except ValueError:
            continue
    return now_kst - timedelta(days=6), now_kst


def _fetch_window_for(bid_type: str, **kwargs: Any) -> list[dict[str, Any]]:
    """업무구분에 맞는 수집 함수를 호출한다(테스트에서 함수 단위로 대체할 수 있도록 모듈 전역을 참조)."""
    if bid_type == BID_TYPE_THNG:
        return fetch_thng_window(**kwargs)
    if bid_type == BID_TYPE_SERVC:
        return fetch_servc_window(**kwargs)
    return fetch_cnstwk_window(**kwargs)


def resolve_bid_types(raw: str | list[str] | None = None) -> list[str]:
    """환경변수·인자에서 업무구분 목록을 정한다(기본: 공사·물품·용역)."""
    if raw is None:
        raw = os.environ.get("BID_TYPES", "")
    if isinstance(raw, str):
        candidates = [token.strip() for token in raw.split(",") if token.strip()]
    else:
        candidates = [str(token).strip() for token in raw if str(token).strip()]
    resolved = [bid_type for bid_type in candidates if bid_type in DEFAULT_BID_TYPES]
    return resolved or list(DEFAULT_BID_TYPES)


def summarize_items(items: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """공고 목록을 업무구분·대분류·기관구분별로 집계한다."""
    by_type = Counter(str(it.get("bid_type") or BID_TYPE_CNSTWK) for it in items)
    by_category = Counter(str(it.get("main_category") or "") for it in items)
    by_group = Counter(str(it.get("agency_group") or "") for it in items)
    ordered_categories = {key: by_category[key] for key in MAIN_CATEGORY_ORDER if by_category.get(key)}
    ordered_groups = {key: by_group[key] for key in AGENCY_GROUP_ORDER if by_group.get(key)}
    return {
        "by_type": {bid_type: by_type[bid_type] for bid_type in DEFAULT_BID_TYPES if by_type.get(bid_type)},
        "by_main_category": ordered_categories,
        "by_agency_group": ordered_groups,
    }


def finalize_items(merged: dict[str, dict[str, Any]], now_kst: datetime) -> list[dict[str, Any]]:
    """보관 기한 지난 공고를 정리하고, 구 스키마 공고에 구분·업종·기관구분 필드를 보완한다."""
    cutoff_date = (now_kst - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    cleaned_items: list[dict[str, Any]] = []
    for entry in merged.values():
        close_dt_str = str(entry.get("close_dt") or "")
        if close_dt_str and close_dt_str[:10] < cutoff_date:
            continue
        notice_date = str(entry.get("notice_dt") or entry.get("updated_at") or "")[:10]
        if not close_dt_str and notice_date and notice_date < cutoff_date:
            # 마감일이 없는 공고도 수집일 기준으로 보관 기한을 지킨다.
            continue
        updated_entry = dict(entry)
        title_str = str(updated_entry.get("title") or "")
        base_amt = parse_int(updated_entry.get("bssamt")) or parse_int(updated_entry.get("presmpt_prce"))
        updated_entry.setdefault("open_dt", "")
        updated_entry.setdefault("notice_dt", str(updated_entry.get("updated_at") or "")[:10])
        if not updated_entry.get("contract_method"):
            updated_entry["contract_method"] = classify_contract_method(title_str, "", base_amt)
        # 구 스키마(경기도교육청 기계설비 전용) 공고도 새 필터에서 보이도록 보완한다.
        if not updated_entry.get("bid_type"):
            updated_entry["bid_type"] = BID_TYPE_CNSTWK
        # 분류 기준이 개선되면 기존 공고에도 바로 적용되도록 매번 다시 계산한다.
        updated_entry["main_category"] = classify_main_category(
            title_str, str(updated_entry["bid_type"])
        )
        if not updated_entry.get("sector_tag"):
            updated_entry["sector_tag"] = classify_sector(title_str, str(updated_entry["main_category"]))
        # 구 스키마 공고도 새 필터·금액 상태 필드를 갖추도록 보완한다.
        if not updated_entry.get("sub_categories"):
            updated_entry["sub_categories"] = (
                [updated_entry["sector_tag"]] if updated_entry.get("sector_tag") else []
            )
        updated_entry.setdefault("ntce_kind", "")
        updated_entry.setdefault("bid_method", "")
        updated_entry.setdefault("is_cancelled", 0)
        updated_entry.setdefault("is_participable", 1)
        # 구 스키마 공고는 지역제한 정보가 없으므로 '미확인'으로 두고 다음 실행에서 보완한다.
        updated_entry.setdefault("region_limit_type", REGION_LIMIT_UNKNOWN)
        updated_entry.setdefault("eligible_regions", [])
        updated_entry.setdefault("region_limit_note", "")
        updated_entry.setdefault("region_limit_attempts", 0)
        updated_entry.setdefault("region_limit_checked_at", "")
        sync_amount_fields(updated_entry)
        # 기관구분 기준이 바뀌어도 기존 공고에 바로 적용되도록 다시 판별한다.
        agency_compact = str(updated_entry.get("agency") or "").replace(" ", "")
        if any(token in agency_compact for token in OTHER_REGION_TOKENS):
            # 타 시·도 기관 공고는 지역제한과 무관하게 목록에서 제외한다(파일 비대화·오분류 방지).
            continue
        recomputed_group = agency_group_for_item(
            {"dminsttNm": updated_entry.get("agency"), "prtcptLmtRgnNm": updated_entry.get("region")}
        )
        if not recomputed_group:
            # 기관·지역 모두 경기도와 무관한 공고도 제외한다.
            continue
        updated_entry["agency_group"] = recomputed_group
        if "is_urgent" not in updated_entry:
            updated_entry["is_urgent"] = 1 if "긴급" in title_str else 0
        updated_entry["is_closed"] = 1 if is_notice_closed(close_dt_str, now_kst=now_kst) else 0
        cleaned_items.append(updated_entry)

    cleaned_items.sort(key=lambda x: notice_sort_key(x, now_kst=now_kst))
    if len(cleaned_items) > MAX_STORED_ITEMS:
        dropped = len(cleaned_items) - MAX_STORED_ITEMS
        cleaned_items = cleaned_items[:MAX_STORED_ITEMS]
        logger.info("보관 한도(%d건) 초과로 마감 공고 %d건을 목록에서 정리했습니다.", MAX_STORED_ITEMS, dropped)
    return cleaned_items


def write_lightweight_bundles(
    payload: dict[str, Any],
    summary_path: Path = SUMMARY_PATH,
    open_path: Path = OPEN_DATA_PATH,
    now_kst: datetime | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """홈 고속 로딩용 summary.json과 진행 중 공고 전용 open_data.json을 생성한다."""
    items = list(payload.get("items") or [])
    open_items = [
        it for it in items if not is_notice_closed(str(it.get("close_dt") or ""), now_kst=now_kst)
    ]

    type_counts: dict[str, int] = {t: 0 for t in DEFAULT_BID_TYPES}
    category_counts: dict[str, int] = {}
    group_counts: dict[str, int] = {}
    p1_count = 0

    for it in open_items:
        bt = str(it.get("bid_type") or BID_TYPE_CNSTWK)
        if bt not in type_counts:
            bt = BID_TYPE_CNSTWK
        type_counts[bt] += 1
        cat = str(it.get("main_category") or (bt if bt != BID_TYPE_CNSTWK else "기계설비"))
        category_counts[cat] = category_counts.get(cat, 0) + 1
        grp = str(it.get("agency_group") or "기타 경기도 기관")
        group_counts[grp] = group_counts.get(grp, 0) + 1
        if int(it.get("priority") or 9) == 1:
            p1_count += 1

    # 홈 맞춤 공고 미리보기용: 업종·마감 임박 순으로 기초금액 확정 공고 우선 추출 (최대 MAX_PREVIEW_ITEMS건)
    scored_open = [it for it in open_items if parse_int(it.get("bssamt")) > 0]
    if len(scored_open) < MAX_PREVIEW_ITEMS:
        seen_keys = {it.get("bid_key") for it in scored_open}
        for it in open_items:
            if it.get("bid_key") not in seen_keys:
                scored_open.append(it)
            if len(scored_open) >= MAX_PREVIEW_ITEMS * 2:
                break

    # 각 업종에서 골고루 추출해 온보딩 업종 필터 시 공백이 생기지 않게 한다.
    selected_preview: list[dict[str, Any]] = []
    selected_keys: set[str] = set()
    per_cat_limit = 25
    by_cat_taken: dict[str, int] = {}
    for it in scored_open:
        cat = str(it.get("main_category") or "기타")
        if by_cat_taken.get(cat, 0) >= per_cat_limit:
            continue
        bk = str(it.get("bid_key") or "")
        if not bk or bk in selected_keys:
            continue
        selected_keys.add(bk)
        by_cat_taken[cat] = by_cat_taken.get(cat, 0) + 1
        selected_preview.append(it)
        if len(selected_preview) >= MAX_PREVIEW_ITEMS:
            break
    if len(selected_preview) < MAX_PREVIEW_ITEMS:
        for it in scored_open:
            bk = str(it.get("bid_key") or "")
            if bk and bk not in selected_keys:
                selected_keys.add(bk)
                selected_preview.append(it)
                if len(selected_preview) >= MAX_PREVIEW_ITEMS:
                    break

    preview_compact = [
        {
            "bid_key": it.get("bid_key", ""),
            "title": it.get("title", ""),
            "agency": it.get("agency", ""),
            "region": it.get("region", ""),
            "region_limit_type": it.get("region_limit_type", ""),
            "eligible_regions": it.get("eligible_regions") or [],
            "bid_type": it.get("bid_type", ""),
            "main_category": it.get("main_category", ""),
            "agency_group": it.get("agency_group", ""),
            "close_dt": it.get("close_dt", ""),
            "bssamt": parse_int(it.get("bssamt")),
            "priority": int(it.get("priority") or 9),
            "priority_label": it.get("priority_label", ""),
            "contract_method": it.get("contract_method", ""),
            "options": it.get("options") or [],
        }
        for it in selected_preview
    ]

    summary_payload: dict[str, Any] = {
        "updated_at": payload.get("updated_at", ""),
        "my_city": payload.get("my_city", "파주시"),
        "total": len(items),
        "open_count": len(open_items),
        "p1_count": p1_count,
        "type_counts": type_counts,
        "category_counts": category_counts,
        "group_counts": group_counts,
        "preview_items": preview_compact,
    }

    open_payload: dict[str, Any] = {
        **payload,
        "total": len(open_items),
        "full_total": len(items),
        "items": open_items,
    }

    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(summary_payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    open_path.write_text(
        json.dumps(open_payload, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    return summary_payload, open_payload


def migrate_schema(data_path: Path = DATA_PATH, force_write: bool = False) -> dict[str, Any]:
    """API 호출 없이 기존 docs/data.json에 새 필드(구분·업종·기관구분·통계)를 보완한다."""
    old_payload, merged = load_existing_payload(data_path=data_path)
    if not merged:
        logger.warning("보완할 기존 데이터가 없습니다: %s", data_path)
        return old_payload
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    cleaned_items = finalize_items(merged, now_kst=now_kst)
    old_items = old_payload.get("items") or []
    js_path = data_path.with_suffix(".js")
    summary_path = data_path.with_name("summary.json")
    open_path = data_path.with_name("open_data.json")
    if (
        not force_write
        and old_items == cleaned_items
        and old_payload.get("scope") == "gyeonggi"
        and summary_path.exists()
        and open_path.exists()
    ):
        logger.info("스키마 보완이 필요 없습니다(이미 최신).")
        return old_payload
    payload = {
        "updated_at": old_payload.get("updated_at") or now_kst.strftime("%Y-%m-%d %H:%M KST"),
        "my_city": old_payload.get("my_city") or "파주시",
        "neighbor_cities": old_payload.get("neighbor_cities") or ["고양시", "김포시"],
        "bid_types": old_payload.get("bid_types") or list(DEFAULT_BID_TYPES),
        "scope": "gyeonggi",
        "fetched_raw": old_payload.get("fetched_raw", 0),
        "fetched_by_type": old_payload.get("fetched_by_type", {}),
        "matched_now": old_payload.get("matched_now", 0),
        "type_errors": {},
        "stats": summarize_items(cleaned_items),
        "amount_stats": summarize_amounts(cleaned_items),
        "region_stats": summarize_regions(cleaned_items),
        "total": len(cleaned_items),
        "items": cleaned_items,
    }
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_path.write_text(json_text + "\n", encoding="utf-8")
    js_path.write_text(f"window.__GOE_BID_DATA__ = {json_text};\n", encoding="utf-8")
    write_lightweight_bundles(payload, summary_path=summary_path, open_path=open_path, now_kst=now_kst)
    logger.info("스키마 보완 완료: %d건 (%s, %s, %s, %s)", len(cleaned_items), data_path, js_path, summary_path, open_path)
    return payload


def collect_and_save(
    api_key: str,
    my_city: str = "파주시",
    neighbor_cities: list[str] | None = None,
    data_path: Path = DATA_PATH,
    sync_days: int = DEFAULT_SYNC_DAYS,
    force_write: bool = False,
    bid_types: list[str] | str | None = None,
    max_bsis_lookups: int = MAX_BSIS_LOOKUPS,
    max_bsis_refresh: int = MAX_BSIS_REFRESH_LOOKUPS,
    max_region_lookups: int = MAX_REGION_LOOKUPS,
    max_region_window_calls: int = MAX_REGION_WINDOW_CALLS,
) -> dict[str, Any]:
    """나라장터 공고(공사·물품·용역)를 수집·정규화하고 변동 사항이 있으면 JSON 파일로 저장한다."""
    resolved_neighbors = neighbor_cities if neighbor_cities is not None else ["고양시", "김포시"]
    resolved_types = resolve_bid_types(bid_types)
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    now_iso = now_kst.strftime("%Y-%m-%d %H:%M KST")

    windows = build_time_windows(now_kst=now_kst, total_days=sync_days)
    typed_raw: list[tuple[str, dict[str, Any]]] = []
    type_errors: dict[str, str] = {}
    # 구분별 실패 원인이 '일시 네트워크 불통'인지('network') 그 밖(인증·파싱·API 오류)인지('other') 기록한다.
    type_error_kinds: dict[str, str] = {}
    succeeded_types: list[str] = []
    raw_counts: dict[str, int] = {}
    bsis_by_type: dict[str, dict[str, tuple[int, int]]] = {}
    api_budget: dict[str, int] = {"calls": 0, "max": MAX_API_CALLS_PER_RUN}
    # 호출 예산이 부족해 뒤쪽 구분이 밀리지 않도록 실행 시각에 따라 수집 순서를 돌린다.
    type_order = list(resolved_types)
    if len(type_order) > 1:
        offset = now_kst.hour % len(type_order)
        type_order = type_order[offset:] + type_order[:offset]
    logger.info("수집 순서: %s (호출 예산 %d회)", " → ".join(type_order), MAX_API_CALLS_PER_RUN)

    with requests.Session() as session:
        for bid_type in type_order:
            collected: list[dict[str, Any]] = []
            try:
                for start_dt, end_dt in windows:
                    if api_budget["calls"] >= api_budget["max"]:
                        break
                    logger.info(
                        "나라장터 %s 조회 구간 수집 시작: %s ~ %s",
                        bid_type,
                        start_dt.strftime("%Y-%m-%d %H:%M"),
                        end_dt.strftime("%Y-%m-%d %H:%M"),
                    )
                    collected.extend(
                        _fetch_window_for(
                            bid_type,
                            session=session,
                            api_key=api_key,
                            start_dt=start_dt,
                            end_dt=end_dt,
                            logger=logger,
                            api_budget=api_budget,
                        )
                    )
            except G2BApiError as api_err:
                # 인증키 문제는 전체 수집을 중단하고, 오퍼레이션 미지원·일시 오류는 해당 구분만 건너뛴다.
                if api_err.is_auth_error:
                    raise
                type_errors[bid_type] = str(api_err)
                type_error_kinds[bid_type] = "network" if api_err.is_network_error else "other"
                logger.warning("%s 공고 수집을 건너뜁니다(다른 구분 수집은 계속): %s", bid_type, api_err)
                continue
            succeeded_types.append(bid_type)
            raw_counts[bid_type] = len(collected)
            typed_raw.extend((bid_type, item) for item in collected)

            # 기초금액·A값을 공고별 호출 대신 기간 단위로 한번에 확보한다.
            for start_dt, end_dt in windows:
                if api_budget["calls"] >= api_budget["max"]:
                    break
                try:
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
                except G2BApiError as bsis_err:
                    logger.warning("%s 기초금액 일괄 조회를 건너뜁니다: %s", bid_type, bsis_err)
                    break

        if not succeeded_types:
            # 전 공종이 '일시 접속 불통'으로만 실패했는지 판별한다(인증·파싱·기타 오류가 하나라도 섞이면 False).
            all_network_failure = (
                bool(type_errors)
                and len(type_error_kinds) == len(type_errors)
                and all(kind == "network" for kind in type_error_kinds.values())
            )
            raise G2BApiError(
                f"공사·물품·용역 수집이 모두 실패했습니다. 원인: {type_errors or '알 수 없음'}",
                is_network_error=all_network_failure,
            )

        matched: list[tuple[str, dict[str, Any]]] = [
            (bid_type, item) for bid_type, item in typed_raw if is_gyeonggi_bid(item)
        ]
        logger.info(
            "경기도 공고 매칭: 원본 %d건 중 %d건 (구분별 원본: %s)",
            len(typed_raw),
            len(matched),
            ", ".join(f"{key} {value}건" for key, value in raw_counts.items()),
        )

        old_payload, merged = load_existing_payload(data_path=data_path)
        bsis_lookups = 0
        # 참가 가능 지역(지역제한) 정보를 조회 구간별로 한 번에 모은다(업무구분 공통 오퍼레이션).
        # 지역제한 정보가 비어 있는 공고만 대상으로 삼아, 한 번 채운 뒤에는 호출을 거의 쓰지 않는다.
        region_by_key: dict[str, list[str]] = {}
        needed_region_keys: set[str] = set()
        for _bid_type, _item in matched:
            _ntce_no = str(_item.get("bidNtceNo") or "").strip()
            if not _ntce_no:
                continue
            _ntce_ord = str(_item.get("bidNtceOrd") or "000").strip().zfill(3)
            _key = f"{_ntce_no}-{_ntce_ord}"
            _previous = str((merged.get(f"G2B-{_key}") or {}).get("region_limit_type") or "")
            if _previous in ("", REGION_LIMIT_UNKNOWN):
                needed_region_keys.add(_key)
        region_needed_total = len(needed_region_keys)
        region_complete = True
        region_windows = sorted(windows, key=lambda span: span[0], reverse=True)
        region_fetched_start: datetime | None = None
        region_budget: dict[str, int] = {"calls": 0, "max": max_region_window_calls}
        for start_dt, end_dt in region_windows:
            if not needed_region_keys or region_budget["calls"] >= region_budget["max"]:
                break
            calls_before = region_budget["calls"]
            collected, complete = fetch_prtcpt_region_window(
                session=session,
                api_key=api_key,
                start_dt=start_dt,
                end_dt=end_dt,
                logger=logger,
                api_budget=region_budget,
            )
            logger.info(
                "참가가능지역 구간 %s ~ %s: %d건 · 호출 %d회 · %s",
                start_dt.strftime("%Y-%m-%d %H:%M"),
                end_dt.strftime("%Y-%m-%d %H:%M"),
                len(collected),
                region_budget["calls"] - calls_before,
                "완전" if complete else "부분",
            )
            region_by_key.update(collected)
            needed_region_keys -= set(collected)
            region_complete = region_complete and complete
            if region_fetched_start is None or start_dt < region_fetched_start:
                region_fetched_start = start_dt
        if region_needed_total:
            logger.info(
                "참가가능지역 보완 필요 %d건 → 구간 수집 후 %d건 남음",
                region_needed_total,
                len(needed_region_keys),
            )


        for bid_type, item in matched:
            ntce_no = str(item.get("bidNtceNo") or "").strip()
            if not ntce_no:
                continue
            ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
            bid_key = f"G2B-{ntce_no}-{ntce_ord}"
            existing = merged.get(bid_key)

            bssamt = (
                parse_int(item.get("bssamt"))
                or parse_int(item.get("asignBdgtAmt"))
                or parse_int((existing or {}).get("bssamt"))
            )
            a_val = parse_int(item.get("bidPrceCalclAYnAmt")) or parse_int((existing or {}).get("a_value"))
            bulk_amount = bsis_by_type.get(bid_type, {}).get(f"{ntce_no}-{ntce_ord}")
            if bulk_amount:
                bssamt = bssamt or bulk_amount[0]
                a_val = a_val or bulk_amount[1]
            stored_amount = parse_int((existing or {}).get("bssamt"))
            needs_lookup = bssamt <= 0 or (
                a_val <= 0 and bid_type == BID_TYPE_CNSTWK and stored_amount <= 0
            )
            lookup_done = False
            if needs_lookup and bsis_lookups < max_bsis_lookups:
                bsis_lookups += 1
                lookup_done = True
                amount_start, amount_end = notice_amount_window(item, now_kst)
                detail = fetch_bsis_detail(
                    session=session,
                    api_key=api_key,
                    ntce_no=ntce_no,
                    ntce_ord=ntce_ord,
                    logger=logger,
                    bid_type=bid_type,
                    start_dt=amount_start,
                    end_dt=amount_end,
                    api_budget=api_budget,
                )
                bssamt, a_val = resolve_bsis_amounts(detail, bssamt, a_val)

            normalized = normalize_g2b_notice(
                item=item,
                bssamt=bssamt,
                a_val=a_val,
                my_city=my_city,
                neighbor_cities=resolved_neighbors,
                updated_at=now_iso,
                bid_type=bid_type,
                possible_regions=region_by_key.get(f"{ntce_no}-{ntce_ord}"),
            )
            if normalized is None:
                continue
            if f"{ntce_no}-{ntce_ord}" in region_by_key:
                normalized["region_limit_checked_at"] = now_iso
                normalized["region_limit_attempts"] = 0
            else:
                # 오퍼레이션 자체가 미지원·실패해도 직전 실행에 확보한 지역제한 정보는 유지한다.
                for key in (
                    "region_limit_type",
                    "eligible_regions",
                    "region_limit_note",
                    "region_limit_attempts",
                    "region_limit_checked_at",
                ):
                    if existing and existing.get(key) not in (None, "", []):
                        normalized[key] = existing[key]
                # 구간을 끝까지 다 읽었는데 행이 없으면 지역제한 자체가 없는 공고다.
                # (조회한 구간에 등록된 공고일 때만 판단한다.)
                _notice_dt = _parse_notice_datetime(normalized.get("notice_dt"))
                _in_range = (
                    region_fetched_start is not None
                    and _notice_dt is not None
                    and _notice_dt >= region_fetched_start
                )
                if region_complete and _in_range and normalized.get("region_limit_type") == REGION_LIMIT_UNKNOWN:
                    normalized["region_limit_type"] = REGION_LIMIT_NATIONWIDE
                    normalized["eligible_regions"] = []

            # 이전 실행에서 쌓인 재조회 횟수·시각을 이어받아 무한 재호출을 막는다.
            previous_attempts = parse_int((existing or {}).get("bsis_attempts"))
            normalized["bsis_attempts"] = previous_attempts + (1 if lookup_done else 0)
            normalized["bsis_checked_at"] = (
                now_iso if lookup_done else str((existing or {}).get("bsis_checked_at") or "")
            )
            if (
                normalized["bsis_status"] == BSIS_STATUS_PENDING
                and normalized["bsis_attempts"] >= MAX_BSIS_ATTEMPTS
            ):
                normalized["bsis_status"] = BSIS_STATUS_UNPUBLISHED

            normalized["is_closed"] = 1 if is_notice_closed(normalized["close_dt"], now_kst=now_kst) else 0
            if existing and not has_substantive_item_change(existing, normalized):
                normalized["updated_at"] = existing.get("updated_at", now_iso)
            merged[bid_key] = normalized

        # 기간 창 밖으로 벗어난 옛 공고(기초금액 미확보)도 매 주기 재조회해 조금씩 보완한다.
        refresh_stats = refresh_missing_amounts(
            merged=merged,
            session=session,
            api_key=api_key,
            now_kst=now_kst,
            now_iso=now_iso,
            my_city=my_city,
            neighbor_cities=resolved_neighbors,
            max_lookups=max_bsis_refresh,
            api_budget=api_budget,
            logger=logger,
        )

        # 지역제한이 미확인인 공고(마감 임박 순)도 매 주기 조금씩 보완한다.
        region_stats = refresh_region_limits(
            merged=merged,
            session=session,
            api_key=api_key,
            now_kst=now_kst,
            now_iso=now_iso,
            max_lookups=max_region_lookups,
            api_budget=api_budget,
            logger=logger,
        )
        logger.info(
            "API 호출 사용: 공용 %d/%d · 지역제한 구간 %d/%d",
            api_budget["calls"],
            api_budget["max"],
            region_budget["calls"],
            region_budget["max"],
        )

    cleaned_items = finalize_items(merged, now_kst=now_kst)
    stats = summarize_items(cleaned_items)
    amount_stats = summarize_amounts(cleaned_items, refresh_stats=refresh_stats)
    region_stats = summarize_regions(cleaned_items, refresh_stats=region_stats)
    old_items = old_payload.get("items") or []
    js_path = data_path.with_suffix(".js")
    summary_path = data_path.with_name("summary.json")
    open_path = data_path.with_name("open_data.json")
    is_unchanged = (
        not force_write
        and data_path.exists()
        and js_path.exists()
        and summary_path.exists()
        and open_path.exists()
        and old_payload.get("my_city") == my_city
        and old_payload.get("neighbor_cities") == resolved_neighbors
        and old_payload.get("bid_types") == resolved_types
        and old_items == cleaned_items
    )

    if is_unchanged:
        logger.info(
            "수집 완료 (변동 없음): 원본 %d건 / 경기도 매칭 %d건 / 유지 %d건 - 불필요한 커밋 방지를 위해 파일 갱신을 생략합니다.",
            len(typed_raw),
            len(matched),
            len(cleaned_items),
        )
        return old_payload

    payload = {
        "updated_at": now_iso,
        "my_city": my_city,
        "neighbor_cities": resolved_neighbors,
        "bid_types": resolved_types,
        "scope": "gyeonggi",
        "fetched_raw": len(typed_raw),
        "fetched_by_type": raw_counts,
        "matched_now": len(matched),
        "type_errors": type_errors,
        "stats": stats,
        "amount_stats": amount_stats,
        "region_stats": region_stats,
        "total": len(cleaned_items),
        "items": cleaned_items,
    }
    data_path.parent.mkdir(parents=True, exist_ok=True)
    # 파일 크기를 줄이기 위해 공백 없는 JSON으로 쓴다(페이지 로딩·커밋 용량 절감).
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_path.write_text(json_text + "\n", encoding="utf-8")
    # 로컬 탐색기에서 index.html을 직접 더블클릭(file://)해도 CORS 없이 로드되도록 JS 번들 동시 생성
    js_path.write_text(f"window.__GOE_BID_DATA__ = {json_text};\n", encoding="utf-8")
    write_lightweight_bundles(payload, summary_path=summary_path, open_path=open_path, now_kst=now_kst)
    logger.info(
        "수집 및 저장 완료: 원본 %d건 중 경기도 전 기관·전 공종 %d건 매칭 / 총 %d건 저장 (%s, %s)",
        len(typed_raw),
        len(matched),
        len(cleaned_items),
        data_path,
        js_path,
    )
    return payload


def is_scheduled_github_run() -> bool:
    """GitHub Actions 정기(schedule) 트리거 실행인지 판별한다(수동 실행·로컬 실행은 False)."""
    return os.environ.get("GITHUB_EVENT_NAME", "").strip().lower() == "schedule"


def main() -> None:
    """CLI 진입점: 환경변수를 검증하고 자동 수집을 실행한다."""
    if "--migrate-only" in sys.argv:
        migrate_schema(force_write=True)
        return

    api_key = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if not api_key:
        logger.critical(
            "치명적 오류 [MissingApiKey]: DATA_GO_KR_API_KEY 환경변수가 설정되지 않았습니다. "
            "복구 방법: 로컬 실행 시 .env 파일에 인증키를 입력하거나, "
            "GitHub Actions 실행 시 Settings > Secrets and variables > Actions에 DATA_GO_KR_API_KEY를 등록해 주세요."
        )
        sys.exit(1)

    my_city = os.environ.get("MY_CITY", "파주시").strip() or "파주시"
    neighbor_cities = [
        city.strip()
        for city in os.environ.get("NEIGHBOR_CITIES", "고양시,김포시").split(",")
        if city.strip()
    ]
    force_write = "--force" in sys.argv

    try:
        collect_and_save(
            api_key=api_key,
            my_city=my_city,
            neighbor_cities=neighbor_cities,
            force_write=force_write,
            bid_types=resolve_bid_types(),
        )
    except G2BApiError as api_err:
        if api_err.is_network_error and not api_err.is_auth_error and is_scheduled_github_run():
            # 정기 스케줄 실행에서 공공데이터포털 일시 접속 불통으로 전 공종이 실패한 경우:
            # 수집 단계에서 예외가 나 문서를 쓰기 전에 중단했으므로 기존 docs/data.json은 그대로 남는다.
            # 불필요한 GitHub 실패 메일이 매시간 반복되지 않도록 WARNING만 남기고 정상 종료한다.
            preserved = f"기존 {DATA_PATH} 보존" if DATA_PATH.exists() else f"{DATA_PATH} 없음(변경 없음)"
            logger.warning(
                "공공데이터포털 일시 접속 불통으로 전 공종 수집이 실패해 이번 정기 동기화를 건너뜁니다. "
                "%s, 다음 정기 실행에서 다시 시도합니다. [%s]: %s",
                preserved,
                type(api_err).__name__,
                api_err,
            )
            return
        logger.critical(
            "치명적 오류 [%s]: %s | 복구 방법: 공공데이터포털 인증키 상태와 네트워크 연결을 점검한 뒤 재실행해 주세요.",
            type(api_err).__name__,
            api_err,
        )
        sys.exit(1)
    except Exception as exc:
        logger.critical(
            "예기치 못한 수집 중단 [%s]: %s | 복구 방법: 상세 로그를 확인하고 재실행해 주세요.",
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
