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
    DEFAULT_BID_TYPES,
    DEFAULT_SYNC_DAYS,
    G2BApiError,
    KST,
    MAIN_CATEGORY_ORDER,
    RETENTION_DAYS,
    agency_group_for_item,
    build_time_windows,
    classify_contract_method,
    classify_main_category,
    classify_sector,
    configure_logger,
    enrich_bsis_amount,
    fetch_bsis_window,
    fetch_cnstwk_window,
    fetch_servc_window,
    fetch_thng_window,
    is_gyeonggi_bid,
    is_notice_closed,
    load_dotenv_file,
    normalize_g2b_notice,
    notice_sort_key,
    parse_int,
)

load_dotenv_file()
logger = configure_logger("goe_bid_collector")

DATA_PATH = Path("docs/data.json")
DATA_JS_PATH = Path("docs/data.js")
# 한 번에 보관할 최대 공고 수(파일 비대화 방지, 진행 중·마감 임박 순으로 남긴다)
MAX_STORED_ITEMS = int(os.environ.get("MAX_STORED_ITEMS", "6000") or 6000)
# 기초금액 상세 API 호출 한도(물품·용역 누락분이 많아 호출 폭증하는 것을 막는다)
MAX_BSIS_LOOKUPS = int(os.environ.get("MAX_BSIS_LOOKUPS", "40") or 40)
# 실행 1회당 나라장터 API 호출 총 예산(일일 트래픽 한도 보호, 기본 40회/시간 ≒ 960회/일)
MAX_API_CALLS_PER_RUN = int(os.environ.get("MAX_API_CALLS_PER_RUN", "80") or 80)
COMPARE_KEYS: tuple[str, ...] = (
    "source_system",
    "bid_key",
    "title",
    "agency",
    "region",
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
    "is_urgent",
    "is_revised",
    "is_closed",
    "detail_url",
    "options",
)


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
    if not force_write and old_items == cleaned_items and old_payload.get("scope") == "gyeonggi":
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
        "total": len(cleaned_items),
        "items": cleaned_items,
    }
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_path.write_text(json_text + "\n", encoding="utf-8")
    js_path.write_text(f"window.__GOE_BID_DATA__ = {json_text};\n", encoding="utf-8")
    logger.info("스키마 보완 완료: %d건 (%s, %s)", len(cleaned_items), data_path, js_path)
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
) -> dict[str, Any]:
    """나라장터 공고(공사·물품·용역)를 수집·정규화하고 변동 사항이 있으면 JSON 파일로 저장한다."""
    resolved_neighbors = neighbor_cities if neighbor_cities is not None else ["고양시", "김포시"]
    resolved_types = resolve_bid_types(bid_types)
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    now_iso = now_kst.strftime("%Y-%m-%d %H:%M KST")

    windows = build_time_windows(now_kst=now_kst, total_days=sync_days)
    typed_raw: list[tuple[str, dict[str, Any]]] = []
    type_errors: dict[str, str] = {}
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
            raise G2BApiError(
                f"공사·물품·용역 수집이 모두 실패했습니다. 원인: {type_errors or '알 수 없음'}"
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
            needs_lookup = bssamt <= 0 or (a_val <= 0 and bid_type == BID_TYPE_CNSTWK)
            if needs_lookup and bsis_lookups < max_bsis_lookups:
                bsis_lookups += 1
                amount_start, amount_end = notice_amount_window(item, now_kst)
                bssamt, a_val = enrich_bsis_amount(
                    session=session,
                    api_key=api_key,
                    ntce_no=ntce_no,
                    ntce_ord=ntce_ord,
                    bssamt=bssamt,
                    a_val=a_val,
                    logger=logger,
                    bid_type=bid_type,
                    start_dt=amount_start,
                    end_dt=amount_end,
                    api_budget=api_budget,
                )

            normalized = normalize_g2b_notice(
                item=item,
                bssamt=bssamt,
                a_val=a_val,
                my_city=my_city,
                neighbor_cities=resolved_neighbors,
                updated_at=now_iso,
                bid_type=bid_type,
            )
            if normalized is None:
                continue

            normalized["is_closed"] = 1 if is_notice_closed(normalized["close_dt"], now_kst=now_kst) else 0
            if existing and not has_substantive_item_change(existing, normalized):
                normalized["updated_at"] = existing.get("updated_at", now_iso)
            merged[bid_key] = normalized

    cleaned_items = finalize_items(merged, now_kst=now_kst)
    stats = summarize_items(cleaned_items)
    old_items = old_payload.get("items") or []
    js_path = data_path.with_suffix(".js")
    is_unchanged = (
        not force_write
        and data_path.exists()
        and js_path.exists()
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
        "total": len(cleaned_items),
        "items": cleaned_items,
    }
    data_path.parent.mkdir(parents=True, exist_ok=True)
    # 파일 크기를 줄이기 위해 공백 없는 JSON으로 쓴다(페이지 로딩·커밋 용량 절감).
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_path.write_text(json_text + "\n", encoding="utf-8")
    # 로컬 탐색기에서 index.html을 직접 더블클릭(file://)해도 CORS 없이 로드되도록 JS 번들 동시 생성
    js_path.write_text(f"window.__GOE_BID_DATA__ = {json_text};\n", encoding="utf-8")
    logger.info(
        "수집 및 저장 완료: 원본 %d건 중 경기도 전 기관·전 공종 %d건 매칭 / 총 %d건 저장 (%s, %s)",
        len(typed_raw),
        len(matched),
        len(cleaned_items),
        data_path,
        js_path,
    )
    return payload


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
