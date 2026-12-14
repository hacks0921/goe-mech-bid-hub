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
    sector = classify_main_category(title=title, bid_type=bid_type)
    return {
        "no": f"{ntce_no}-{ntce_ord}",
        "dt": open_dt[:10],
        "tm": open_dt[11:16] if len(open_dt) >= 16 else "",
        "tp": bid_type,
        "org": org,
        "sector": sector,
        "region": region,
        "bss": bss,
        "est": est,
        "first": first,
        "winner": str(item.get("bidwinnrNm") or "").strip(),
        "rate": rate,
        "first_rate": first_rate,
        "lwlt": lwlt,
        "floor": None,
        "margin": None,
        "bidders": parse_int(item.get("prtcptCnum")),
        "title": title,
    }


def collect_awards(
    api_key: str,
    days: int = 30,
    out_json: Path = OUT_JSON,
    out_js: Path = OUT_JS,
) -> dict[str, Any]:
    """최근 N일 경기도 개찰 결과를 수집해 awards.json/awards.js로 저장한다."""
    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    windows = build_time_windows(now_kst=now_kst, total_days=max(1, min(days, 30)))
    existing_map: dict[str, dict[str, Any]] = {}
    if out_json.exists():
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
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(text + "\n", encoding="utf-8")
    out_js.write_text(f"window.__BID_AWARDS__ = {text};\n", encoding="utf-8")
    logger.info("공공 개찰 결과 저장 완료: %d건 (%s, %s)", len(rows), out_json, out_js)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="공공데이터포털 경기도 개찰결과 수집기")
    parser.add_argument("--days", type=int, default=30, help="최근 조회 일수 (1~30)")
    args = parser.parse_args()
    api_key = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
    if not api_key:
        logger.critical("DATA_GO_KR_API_KEY 환경변수가 설정되지 않았습니다.")
        return 1
    collect_awards(api_key=api_key, days=args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
