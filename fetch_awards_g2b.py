#!/usr/bin/env python3
"""
공공데이터포털 나라장터 낙찰정보서비스(ScsbidInfoService) 개찰결과 수집기.

민간 유료 입찰정보사 데이터에 의존하지 않고, 공공데이터법상 상업적 이용이 허용된
조달청 공식 OpenAPI로부터 경기도 소재 기관(공사·물품·용역)의 개찰 결과를 수집해
`docs/awards.json` 및 `docs/awards.js`를 생성·갱신한다.

사용법:
  python fetch_awards_g2b.py --days 30
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from bid_core import (
    API_PAGE_SIZE,
    API_TIMEOUT_CNSTWK_SEC,
    BID_TYPE_CNSTWK,
    BID_TYPE_SERVC,
    BID_TYPE_THNG,
    KST,
    build_time_windows,
    classify_main_category,
    configure_logger,
    default_lwlt_for,
    extract_g2b_items,
    is_gyeonggi_bid,
    load_dotenv_file,
    parse_float,
    parse_int,
    request_g2b_json,
)

load_dotenv_file()
logger = configure_logger("g2b_awards_collector")

SCSBID_BASE = "https://apis.data.go.kr/1230000/as/ScsbidInfoService"
SCSBID_OPS: dict[str, str] = {
    BID_TYPE_CNSTWK: "getScsbidListSttusCnstwk",
    BID_TYPE_THNG: "getScsbidListSttusThng",
    BID_TYPE_SERVC: "getScsbidListSttusServc",
}

OUT_JSON = Path("docs/awards.json")
OUT_JS = Path("docs/awards.js")
DEFAULT_SUPABASE_CHUNK_SIZE = 200
SUPABASE_TIMEOUT_SEC = 20


def fetch_scsbid_window(
    session: requests.Session,
    api_key: str,
    bid_type: str,
    start_dt: datetime,
    end_dt: datetime,
) -> list[dict[str, Any]]:
    """낙찰정보서비스 단일 시간 창(최대 7일)을 페이지네이션으로 조회한다."""
    op_name = SCSBID_OPS.get(bid_type, SCSBID_OPS[BID_TYPE_CNSTWK])
    url = f"{SCSBID_BASE}/{op_name}"
    items: list[dict[str, Any]] = []
    page_no = 1
    while True:
        params = {
            "serviceKey": api_key,
            "pageNo": page_no,
            "numOfRows": API_PAGE_SIZE,
            "type": "json",
            "inqryDiv": "1",
            "inqryBgnDt": start_dt.strftime("%Y%m%d%H%M"),
            "inqryEndDt": end_dt.strftime("%Y%m%d%H%M"),
        }
        resp_obj = request_g2b_json(
            session=session,
            url=url,
            params=params,
            timeout_sec=API_TIMEOUT_CNSTWK_SEC,
            logger=logger,
        )
        body = resp_obj.get("body") or {}
        page_items = extract_g2b_items(body)
        if not page_items:
            break
        items.extend(page_items)
        total_count = parse_int(body.get("totalCount"))
        if total_count <= len(items) or len(page_items) < API_PAGE_SIZE:
            break
        page_no += 1
    return items


def normalize_award_row(item: dict[str, Any], bid_type: str) -> dict[str, Any] | None:
    """나라장터 개찰결과 1건을 복기/통계용 표준 포맷으로 변환한다."""
    ntce_no = str(item.get("bidNtceNo") or "").strip()
    if not ntce_no:
        return None
    ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
    org = str(item.get("dminsttNm") or item.get("ntceInsttNm") or "").strip()
    title = str(item.get("bidNtceNm") or "").strip()
    region = str(item.get("prtcptLmtRgnNm") or "경기도").strip()

    if not is_gyeonggi_bid({"dminsttNm": org, "ntceInsttNm": org, "bidNtceNm": title, "prtcptLmtRgnNm": region}):
        return None

    est = parse_int(item.get("plnprc")) or parse_int(item.get("estPrice"))
    first = parse_int(item.get("sucsfbidAmt"))
    if est <= 0 or first <= 0:
        return None
    bss = parse_int(item.get("bssamt")) or est
    lwlt = parse_float(item.get("sucsfbidLwltRate")) or default_lwlt_for(round(bss / 1.1), bid_type=bid_type)
    rate = parse_float(item.get("bddprRate")) or (round(est / bss * 100, 3) if bss > 0 else None)
    first_rate = parse_float(item.get("sucsfbidRate")) or (round(first / est * 100, 3) if est > 0 else None)
    open_dt = str(item.get("rlOpengDt") or item.get("opengDt") or "").strip()
    if len(open_dt) == 8 and open_dt.isdigit():
        dt_str = f"{open_dt[:4]}-{open_dt[4:6]}-{open_dt[6:8]}"
        tm_str = ""
    else:
        dt_str = open_dt[:10]
        tm_str = open_dt[11:16] if len(open_dt) >= 16 else ""
    sector = classify_main_category(title=title, bid_type=bid_type)
    winner_bizno = str(item.get("bidwinnrBizno") or "").strip()
    floor_price: int | None = round(est * (lwlt / 100.0)) if (est > 0 and lwlt and lwlt > 0) else None
    margin_pct: float | None = (
        round(((first - floor_price) / floor_price) * 100.0, 3)
        if (floor_price and floor_price > 0)
        else None
    )
    return {
        "no": f"{ntce_no}-{ntce_ord}",
        "dt": dt_str,
        "tm": tm_str,
        "tp": bid_type,
        "org": org,
        "sector": sector,
        "region": region,
        "bss": bss,
        "est": est,
        "first": first,
        "winner": str(item.get("bidwinnrNm") or "").strip(),
        "winner_bizno": winner_bizno,
        "rate": rate,
        "first_rate": first_rate,
        "lwlt": lwlt,
        "floor": floor_price,
        "margin": margin_pct,
        "bidders": parse_int(item.get("prtcptCnum")),
        "title": title,
    }


def _to_supabase_award_record(row: dict[str, Any]) -> dict[str, Any] | None:
    """정규화된 개찰 결과 행을 Supabase `goe_awards` 테이블 레코드로 변환한다."""
    bid_no = str(row.get("no") or "").strip()
    open_date = str(row.get("dt") or "").strip()[:10]
    if not bid_no or len(open_date) != 10:
        return None
    return {
        "bid_no": bid_no,
        "open_date": open_date,
        "open_time": str(row.get("tm") or "")[:16],
        "bid_type": str(row.get("tp") or ""),
        "org": str(row.get("org") or ""),
        "sector": str(row.get("sector") or ""),
        "region": str(row.get("region") or ""),
        "bssamt": int(row.get("bss") or 0),
        "est_price": int(row.get("est") or 0),
        "first_price": int(row.get("first") or 0),
        "winner": str(row.get("winner") or ""),
        "winner_bizno": str(row.get("winner_bizno") or ""),
        "rate": row.get("rate"),
        "first_rate": row.get("first_rate"),
        "lwlt_rate": row.get("lwlt"),
        "floor_price": row.get("floor"),
        "margin_pct": row.get("margin"),
        "bidders": int(row.get("bidders") or 0),
        "title": str(row.get("title") or ""),
        "source": "g2b",
    }


def upsert_awards_to_supabase(
    rows: list[dict[str, Any]],
    supabase_url: str,
    service_role_key: str,
    session: requests.Session | None = None,
    chunk_size: int = DEFAULT_SUPABASE_CHUNK_SIZE,
) -> int:
    """개찰 결과 목록을 Supabase `goe_awards` 테이블에 청크 단위로 업서트한다."""
    base_url = supabase_url.strip().rstrip("/")
    key = service_role_key.strip()
    if not base_url or not key:
        logger.warning("SUPABASE_URL 또는 SUPABASE_SERVICE_ROLE_KEY가 없어 업서트를 건너뜁니다.")
        return 0

    deduped: dict[str, dict[str, Any]] = {}
    for row in rows:
        rec = _to_supabase_award_record(row)
        if rec:
            deduped[rec["bid_no"]] = rec
    records = list(deduped.values())
    if not records:
        return 0

    endpoint = f"{base_url}/rest/v1/goe_awards?on_conflict=bid_no"
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    own_session = session is None
    http = session or requests.Session()
    uploaded = 0
    try:
        step = max(1, chunk_size)
        for idx in range(0, len(records), step):
            chunk = records[idx : idx + step]
            try:
                resp = http.post(endpoint, headers=headers, json=chunk, timeout=SUPABASE_TIMEOUT_SEC)
                resp.raise_for_status()
            except requests.RequestException as exc:
                logger.error("Supabase goe_awards 업서트 실패 (%s): %s", type(exc).__name__, exc)
                raise RuntimeError(f"Supabase 개찰 결과 동기화 중 오류가 발생했습니다: {exc}") from exc
            uploaded += len(chunk)
    finally:
        if own_session:
            http.close()

    logger.info("Supabase goe_awards 업서트 완료: %d건", uploaded)
    return uploaded


def collect_awards(
    api_key: str,
    days: int = 30,
    out_json: Path = OUT_JSON,
    out_js: Path = OUT_JS,
    sync_supabase: bool = False,
    supabase_only: bool = False,
    supabase_url: str | None = None,
    supabase_service_key: str | None = None,
) -> dict[str, Any]:
    """최근 N일 경기도 개찰 결과를 수집해 저장 또는 Supabase에 동기화한다."""
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    windows = build_time_windows(now_kst=now_kst, total_days=max(1, min(days, 30)))
    existing_map: dict[str, dict[str, Any]] = {}
    fresh_rows: list[dict[str, Any]] = []
    if not supabase_only and out_json.exists():
        try:
            old = json.loads(out_json.read_text(encoding="utf-8"))
            for row in old.get("items", []):
                if row.get("no"):
                    existing_map[row["no"]] = row
        except (OSError, json.JSONDecodeError):
            pass

    with requests.Session() as session:
        for bid_type in (BID_TYPE_CNSTWK, BID_TYPE_THNG, BID_TYPE_SERVC):
            for start_dt, end_dt in windows:
                raw_rows = fetch_scsbid_window(session, api_key, bid_type, start_dt, end_dt)
                for raw in raw_rows:
                    row = normalize_award_row(raw, bid_type=bid_type)
                    if row:
                        existing_map[row["no"]] = row
                        fresh_rows.append(row)

        if sync_supabase or supabase_only:
            sb_url = (supabase_url or os.environ.get("SUPABASE_URL") or "").strip()
            sb_key = (supabase_service_key or os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
            upsert_awards_to_supabase(
                rows=fresh_rows if supabase_only else list(existing_map.values()),
                supabase_url=sb_url,
                service_role_key=sb_key,
                session=session,
            )

    rows = sorted(existing_map.values(), key=lambda x: (x.get("dt") or "", x.get("no") or ""), reverse=True)
    dates = [r["dt"] for r in rows if r.get("dt")]
    payload = {
        "source": {
            "csv": "g2b-gyeonggi-public-awards",
            "provider": "조달청 공공데이터포털 나라장터(G2B ScsbidInfoService)",
            "rows": len(rows),
            "period": {"from": min(dates), "to": max(dates)} if dates else {},
        },
        "items": rows,
    }
    if not supabase_only:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(text + "\n", encoding="utf-8")
        out_js.write_text(f"window.__BID_AWARDS__ = {text};\n", encoding="utf-8")
        logger.info("공공 개찰 결과 저장 완료: %d건 (%s, %s)", len(rows), out_json, out_js)
    else:
        logger.info("Supabase 전용 모드 개찰 결과 수집 완료: %d건", len(fresh_rows))
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="공공데이터포털 경기도 개찰결과 수집기")
    parser.add_argument("--days", type=int, default=30, help="최근 조회 일수 (1~30)")
    parser.add_argument("--sync-supabase", action="store_true", help="수집한 개찰 결과를 Supabase goe_awards에 업서트")
    parser.add_argument("--supabase-only", action="store_true", help="공개 JSON을 수정하지 않고 Supabase에만 업서트")
    args = parser.parse_args()
    api_key = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if not api_key:
        logger.critical("DATA_GO_KR_API_KEY 환경변수가 설정되지 않았습니다.")
        return 1
    try:
        collect_awards(
            api_key=api_key,
            days=args.days,
            sync_supabase=args.sync_supabase or args.supabase_only,
            supabase_only=args.supabase_only,
        )
    except Exception as exc:
        logger.error("개찰결과 수집·동기화 실패 (%s): %s", type(exc).__name__, exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
