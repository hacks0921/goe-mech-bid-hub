#!/usr/bin/env python3
"""
경기도교육청 기계설비·가스공사 나라장터 자동 수집기 (GitHub Actions + GitHub Pages용)
- 조달청 나라장터 입찰공고정보서비스 v1.3 (BidPublicInfoService02) 사용
- 7일 조회 제한 회피를 위해 6일 단위 2구간(최근 12일) 분할 수집
- 결과를 docs/data.json으로 저장해 GitHub Pages 정적 웹에서 즉시 표시
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

KST = timezone(timedelta(hours=9))
API_KEY = os.environ.get("DATA_GO_KR_API_KEY", "").strip()
MY_CITY = os.environ.get("MY_CITY", "파주시").strip()
NEIGHBOR_CITIES = [
    c.strip() for c in os.environ.get("NEIGHBOR_CITIES", "고양시,김포시").split(",") if c.strip()
]

BID_NOTICE_BASE = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02"
OP_CNSTWK = "getBidPblancListInfoCnstwk02"
OP_BSIS = "getBidPblancListInfoCnstwkBsisAmount02"

LWLT_UNDER_10EOK = 89.745
LWLT_10_TO_50EOK = 88.745
LWLT_50_TO_100EOK = 87.495
LWLT_100_TO_300EOK = 81.995

GOE_KEYWORDS = (
    "경기도교육청", "수원교육지원청", "성남교육지원청", "의정부교육지원청", "안양과천교육지원청",
    "부천교육지원청", "광명교육지원청", "동두천양주교육지원청", "안산교육지원청", "고양교육지원청",
    "구리남양주교육지원청", "여주교육지원청", "화성오산교육지원청", "광주하남교육지원청", "양평교육지원청",
    "이천교육지원청", "용인교육지원청", "안성교육지원청", "김포교육지원청", "시흥교육지원청",
    "파주교육지원청", "연천교육지원청", "포천교육지원청", "가평교육지원청", "평택교육지원청", "군포의왕교육지원청",
)
INCLUDE_MECH = (
    "기계설비", "기계가스", "기계공사", "가스설비", "가스배관",
    "급식실 환기", "조리실 환기", "환기설비", "냉난방", "보일러", "급수배관", "공조",
)
EXCLUDE_OTHER = (
    "전기공사", "전기 공사", "소방공사", "소방설비공사", "통신공사",
    "건축공사", "철거공사", "철거 및", "부대공사",
)

DATA_PATH = Path("docs/data.json")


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


def default_lwlt(est_price: int) -> float:
    if est_price >= 10_000_000_000:
        return LWLT_100_TO_300EOK
    if est_price >= 5_000_000_000:
        return LWLT_50_TO_100EOK
    if est_price >= 1_000_000_000:
        return LWLT_10_TO_50EOK
    return LWLT_UNDER_10EOK


def calc_bid_options(bssamt: int, a_value: int, lwlt_rate: float) -> list[dict[str, Any]]:
    if bssamt <= 0:
        return []
    out = []
    for label, rate in (("보수안", 99.65), ("표준안", 100.05), ("상단안", 100.45)):
        plnprc = round(bssamt * (rate / 100.0))
        price = math.ceil((plnprc - a_value) * (lwlt_rate / 100.0) + a_value)
        out.append({"label": label, "rate": rate, "price": price})
    return out


def fetch_window(session: requests.Session, start_dt: datetime, end_dt: datetime) -> list[dict[str, Any]]:
    bgn_str = start_dt.strftime("%Y%m%d%H%M")
    end_str = end_dt.strftime("%Y%m%d%H%M")
    rows: list[dict[str, Any]] = []
    page = 1
    while True:
        resp = session.get(
            f"{BID_NOTICE_BASE}/{OP_CNSTWK}",
            params={
                "serviceKey": API_KEY,
                "numOfRows": 900,
                "pageNo": page,
                "inqryDiv": "1",
                "inqryBgnDt": bgn_str,
                "inqryEndDt": end_str,
                "type": "json",
            },
            timeout=25,
        )
        resp.raise_for_status()
        data = resp.json()
        if "response" not in data:
            raise RuntimeError(f"G2B API 응답 오류: {resp.text[:300]}")
        body = data["response"].get("body") or {}
        items = body.get("items") or []
        if isinstance(items, dict):
            items = items.get("item", [items])
            if isinstance(items, dict):
                items = [items]
        if not items:
            break
        rows.extend(items)
        total = int(body.get("totalCount") or 0)
        if len(rows) >= total or len(items) < 900:
            break
        page += 1
    return rows


def enrich_bsis(session: requests.Session, ntce_no: str, bssamt: int, a_val: int) -> tuple[int, int]:
    if bssamt > 0 and a_val > 0:
        return bssamt, a_val
    try:
        r2 = session.get(
            f"{BID_NOTICE_BASE}/{OP_BSIS}",
            params={
                "serviceKey": API_KEY,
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
                    for f in (
                        "npnInsrprm", "mrfnHealthInsrprm", "odsnLngtrmrcprInsrprm",
                        "rtrfundNon", "sftyMngcst", "sftyChckMngcst", "qltyMngcst",
                    )
                )
                if a_sum > 0:
                    a_val = a_sum
    except Exception:
        pass
    return bssamt, a_val


def load_existing() -> dict[str, dict[str, Any]]:
    if not DATA_PATH.exists():
        return {}
    try:
        obj = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        return {it["bid_key"]: it for it in obj.get("items", []) if it.get("bid_key")}
    except Exception:
        return {}


def main() -> None:
    if not API_KEY:
        print("ERROR: DATA_GO_KR_API_KEY 환경변수(GitHub Secret)가 설정되지 않았습니다.", file=sys.stderr)
        sys.exit(1)

    now_kst = datetime.now(KST).replace(second=0, microsecond=0)
    # 7일 제한 회피: 6일 단위 2구간 (최근 12일)
    w2_end = now_kst
    w2_start = (now_kst - timedelta(days=5)).replace(hour=0, minute=0)
    w1_end = w2_start - timedelta(minutes=1)
    w1_start = (w1_end - timedelta(days=5)).replace(hour=0, minute=0)

    session = requests.Session()
    raw_items: list[dict[str, Any]] = []
    for s_dt, e_dt in ((w1_start, w1_end), (w2_start, w2_end)):
        print(f"조회 구간: {s_dt.strftime('%Y-%m-%d %H:%M')} ~ {e_dt.strftime('%Y-%m-%d %H:%M')}")
        raw_items.extend(fetch_window(session, s_dt, e_dt))

    matched = [it for it in raw_items if is_goe_mech(it)]
    merged = load_existing()
    now_iso = now_kst.strftime("%Y-%m-%d %H:%M KST")

    for it in matched:
        ntce_no = str(it.get("bidNtceNo") or "").strip()
        ntce_ord = str(it.get("bidNtceOrd") or "000").strip().zfill(3)
        if not ntce_no:
            continue
        bid_key = f"G2B-{ntce_no}-{ntce_ord}"
        bssamt = _parse_int(it.get("bssamt"))
        presmpt = _parse_int(it.get("presmptPrce"))
        a_val = _parse_int(it.get("bidPrceCalclAYnAmt"))
        bssamt, a_val = enrich_bsis(session, ntce_no, bssamt, a_val)

        lwlt = _parse_float(it.get("sucsfbidLwltRate"))
        if lwlt is None:
            est = presmpt or round(bssamt / 1.1)
            lwlt = default_lwlt(est)

        title = str(it.get("bidNtceNm") or "").strip()
        agency = str(it.get("dminsttNm") or it.get("ntceInsttNm") or "").strip()
        region = str(it.get("prtcptLmtRgnNm") or "경기도").strip()
        prio, prio_label = classify_priority(bssamt or presmpt, region, agency, title)
        is_rev = 1 if (ntce_ord != "000" or "변경" in str(it.get("ntceKindNm") or "")) else 0

        merged[bid_key] = {
            "source_system": "G2B",
            "bid_key": bid_key,
            "title": title,
            "agency": agency,
            "region": region,
            "close_dt": str(it.get("bidClseDt") or "").strip(),
            "bssamt": bssamt,
            "presmpt_prce": presmpt,
            "a_value": a_val,
            "lwlt_rate": lwlt,
            "priority": prio,
            "priority_label": prio_label,
            "is_revised": is_rev,
            "detail_url": str(it.get("bidNtceDtlUrl") or "").strip(),
            "options": calc_bid_options(bssamt, a_val, lwlt),
            "updated_at": now_iso,
        }

    # 마감 지난 지 14일 초과된 오래된 항목 자동 정리
    cutoff = (now_kst - timedelta(days=14)).strftime("%Y-%m-%d")
    items = [
        v for v in merged.values()
        if not v.get("close_dt") or v["close_dt"][:10] >= cutoff
    ]
    items.sort(key=lambda x: (x.get("priority", 9), x.get("close_dt") or "9999-99-99", x.get("bid_key", "")))

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": now_iso,
        "my_city": MY_CITY,
        "neighbor_cities": NEIGHBOR_CITIES,
        "fetched_raw": len(raw_items),
        "matched_now": len(matched),
        "total": len(items),
        "items": items,
    }
    DATA_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"완료: 전체 {len(raw_items)}건 중 경기도교육청 기계설비 {len(matched)}건 수집 / 누적 {len(items)}건 저장")


if __name__ == "__main__":
    main()
