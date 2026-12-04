#!/usr/bin/env python3
"""
경기도교육청 기계설비·가스공사 나라장터 자동 수집기 (GitHub Actions + GitHub Pages용).

주요 동작:
- 조달청 나라장터 입찰공고정보서비스(BidPublicInfoService02) 호출
- 7일 조회 제한 회피를 위해 구간 분할(최근 12일) 수집
- 실질적인 공고 변동(신규·정정·기초금액 발표·마감 상태 전환·보관 기한 만료) 시에만
  docs/data.json을 갱신하여 불필요한 빈 Git 커밋 생성을 방지
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from bid_core import (
    DEFAULT_SYNC_DAYS,
    G2BApiError,
    KST,
    RETENTION_DAYS,
    build_time_windows,
    classify_contract_method,
    classify_mech_sector,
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
logger = configure_logger("goe_bid_collector")

DATA_PATH = Path("docs/data.json")
DATA_JS_PATH = Path("docs/data.js")
COMPARE_KEYS: tuple[str, ...] = (
    "source_system",
    "bid_key",
    "title",
    "agency",
    "region",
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


def collect_and_save(
    api_key: str,
    my_city: str = "파주시",
    neighbor_cities: list[str] | None = None,
    data_path: Path = DATA_PATH,
    sync_days: int = DEFAULT_SYNC_DAYS,
    force_write: bool = False,
) -> dict[str, Any]:
    """나라장터 공고를 수집·정규화하고 변동 사항이 있으면 JSON 파일로 저장한다."""
    resolved_neighbors = neighbor_cities if neighbor_cities is not None else ["고양시", "김포시"]
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    now_iso = now_kst.strftime("%Y-%m-%d %H:%M KST")

    windows = build_time_windows(now_kst=now_kst, total_days=sync_days)
    raw_items: list[dict[str, Any]] = []

    with requests.Session() as session:
        for start_dt, end_dt in windows:
            logger.info(
                "나라장터 조회 구간 수집 시작: %s ~ %s",
                start_dt.strftime("%Y-%m-%d %H:%M"),
                end_dt.strftime("%Y-%m-%d %H:%M"),
            )
            raw_items.extend(
                fetch_cnstwk_window(
                    session=session,
                    api_key=api_key,
                    start_dt=start_dt,
                    end_dt=end_dt,
                    logger=logger,
                )
            )

        matched = [item for item in raw_items if is_goe_mech(item)]
        old_payload, merged = load_existing_payload(data_path=data_path)

        for item in matched:
            ntce_no = str(item.get("bidNtceNo") or "").strip()
            if not ntce_no:
                continue
            ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
            bid_key = f"G2B-{ntce_no}-{ntce_ord}"
            existing = merged.get(bid_key)

            bssamt = parse_int(item.get("bssamt")) or parse_int((existing or {}).get("bssamt"))
            a_val = parse_int(item.get("bidPrceCalclAYnAmt")) or parse_int((existing or {}).get("a_value"))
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
                item=item,
                bssamt=bssamt,
                a_val=a_val,
                my_city=my_city,
                neighbor_cities=resolved_neighbors,
                updated_at=now_iso,
            )
            if normalized is None:
                continue

            normalized["is_closed"] = 1 if is_notice_closed(normalized["close_dt"], now_kst=now_kst) else 0
            if existing and not has_substantive_item_change(existing, normalized):
                normalized["updated_at"] = existing.get("updated_at", now_iso)
            merged[bid_key] = normalized

    # 마감 후 RETENTION_DAYS(14일) 초과된 오래된 공고 정리 및 마감 상태 최신화
    cutoff_date = (now_kst - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    cleaned_items: list[dict[str, Any]] = []
    for entry in merged.values():
        close_dt_str = str(entry.get("close_dt") or "")
        if close_dt_str and close_dt_str[:10] < cutoff_date:
            continue
        updated_entry = dict(entry)
        title_str = str(updated_entry.get("title") or "")
        base_amt = parse_int(updated_entry.get("bssamt")) or parse_int(updated_entry.get("presmpt_prce"))
        updated_entry.setdefault("open_dt", "")
        updated_entry.setdefault("notice_dt", str(updated_entry.get("updated_at") or "")[:10])
        if not updated_entry.get("contract_method"):
            updated_entry["contract_method"] = classify_contract_method(title_str, "", base_amt)
        if not updated_entry.get("sector_tag"):
            updated_entry["sector_tag"] = classify_mech_sector(title_str, "")
        if "is_urgent" not in updated_entry:
            updated_entry["is_urgent"] = 1 if "긴급" in title_str else 0
        updated_entry["is_closed"] = 1 if is_notice_closed(close_dt_str, now_kst=now_kst) else 0
        cleaned_items.append(updated_entry)

    cleaned_items.sort(key=lambda x: notice_sort_key(x, now_kst=now_kst))

    old_items = old_payload.get("items") or []
    js_path = data_path.with_suffix(".js")
    is_unchanged = (
        not force_write
        and data_path.exists()
        and js_path.exists()
        and old_payload.get("my_city") == my_city
        and old_payload.get("neighbor_cities") == resolved_neighbors
        and old_items == cleaned_items
    )

    if is_unchanged:
        logger.info(
            "수집 완료 (변동 없음): 원본 %d건 / 매칭 %d건 / 유지 %d건 - 불필요한 커밋 방지를 위해 파일 갱신을 생략합니다.",
            len(raw_items),
            len(matched),
            len(cleaned_items),
        )
        return old_payload

    payload = {
        "updated_at": now_iso,
        "my_city": my_city,
        "neighbor_cities": resolved_neighbors,
        "fetched_raw": len(raw_items),
        "matched_now": len(matched),
        "total": len(cleaned_items),
        "items": cleaned_items,
    }
    data_path.parent.mkdir(parents=True, exist_ok=True)
    json_text = json.dumps(payload, ensure_ascii=False, indent=2)
    data_path.write_text(json_text + "\n", encoding="utf-8")
    # 로컬 탐색기에서 index.html을 직접 더블클릭(file://)해도 CORS 없이 로드되도록 JS 번들 동시 생성
    js_path.write_text(f"window.__GOE_BID_DATA__ = {json_text};\n", encoding="utf-8")
    logger.info(
        "수집 및 저장 완료: 전체 %d건 중 경기도교육청 기계설비 %d건 매칭 / 총 %d건 저장 (%s, %s)",
        len(raw_items),
        len(matched),
        len(cleaned_items),
        data_path,
        js_path,
    )
    return payload


def main() -> None:
    """CLI 진입점: 환경변수를 검증하고 자동 수집을 실행한다."""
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
