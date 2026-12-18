#!/usr/bin/env python3
"""발주기관(교육지원청)별 실제 사정률 분포 통계 생성기.

입력: 한국입찰(hkbid.co.kr)에서 수집한 경기도교육청 개찰 결과 CSV
      (기본값: data/hkbid-경기도교육청-입찰결과-백테스팅용.csv)
출력: docs/agency_stats.json  (HTTP 환경용 fetch)
      docs/agency_stats.js    (file:// 로컬 실행용 폴백, window.__AGENCY_STATS__)

집계 기간
  - 기본값으로 조달청 시설공사 낙찰하한율 개정 시행일(2026-01-30) 이후 개찰건만 집계한다.
    (개정 전후 하한율이 섞이지 않도록 기간을 자른다. --from-date 로 바꾸거나 all 로 해제)
  - 제외된 건수·기간·업종 구성은 결과 JSON 의 source.filter 에 기록한다.

집계 지표
  - 사정률(예정가격 ÷ 기초금액 × 100) 건수·평균·중위·1/4분위·최소·최대
  - 0.5% 구간별 건수와 비율 (99.5% 미만 / 99.5~100.0 / 100.0~100.5 / 100.5% 이상)
  - 중간 50% 집중 구간(최소 폭 슬라이딩 윈도, 0.05% 격자로 반올림)
  - 낙찰률(1순위투찰률) 중위, 1순위 여유 중위, 하한 근접(<0.1%) 비율, 참여업체수 중위
  - 업종군(기계설비·냉난방기물품·건축 등)별 중위

사용법
  python build_agency_stats.py                          # 기본 경로·기본 기간(2026-01-30~)
  python build_agency_stats.py --csv 다른파일.csv
  python build_agency_stats.py --from-date 2026-05-26   # 물품·용역 하한율 개정 이후만
  python build_agency_stats.py --from-date all          # 전체 기간
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

KST = timezone(timedelta(hours=9))
DEFAULT_CSV = Path("data/hkbid-경기도교육청-입찰결과-2026-전체.csv")
FALLBACK_CSV = Path("../downloads/hkbid-경기도교육청-입찰결과-2026-전체.csv")
OUT_JSON = Path("docs/agency_stats.json")
OUT_JS = Path("docs/agency_stats.js")

LOW_SAMPLE_THRESHOLD = 5

# 조달청 국가계약 시설공사 낙찰하한율 개정 시행일 (10억 미만 89.745% 등 구간별 +2%p)
DEFAULT_FROM_DATE = "2026-01-30"
DATE_FILTER_REASON = "조달청 국가계약 시설공사 낙찰하한율 개정 시행일"

# 0.5% 단위 사정률 구간 (상한 미포함)
BANDS: list[dict[str, Any]] = [
    {"key": "lt995", "label": "99.5% 미만", "min": None, "max": 99.5},
    {"key": "995_1000", "label": "99.5~100.0%", "min": 99.5, "max": 100.0},
    {"key": "1000_1005", "label": "100.0~100.5%", "min": 100.0, "max": 100.5},
    {"key": "ge1005", "label": "100.5% 이상", "min": 100.5, "max": None},
]

# 실제 데이터에 섞여 있는 구(舊) 기관명·표기 차이를 정규화 그룹으로 묶는다.
AGENCY_ALIASES = {
    "동두천교육지원청": "동두천양주교육지원청",
    "경기도교육청": "경기도교육청 본청",
}

AGENCY_PATTERN = re.compile(r"([가-힣]{2,10}?)교육(?:지원)?청")
DIRECT_ORG_PATTERN = re.compile(r"교육청([가-힣]+(?:연수원|도서관|교육원|과학교육원|평생학습관|체육관|수련원))")
DIRECT_ORG_KEYWORD = re.compile(r"(연수원|도서관|교육원|과학교육원|평생학습관|체육관|수련원)")
SCHOOL_PATTERN = re.compile(r"(초등학교|중학교|고등학교|특수학교|학교)$")

AGENCY_BUCKETS = {
    "경기도교육청 본청": "경기도교육청 본청",
    "경기도교육청 직속기관": "경기도교육청 직속기관",
    "단위학교 직발주": "단위학교 직발주",
}


def _num(value: Any) -> float | None:
    """쉼표·공백·빈 문자열을 견디는 숫자 파서."""
    raw = str(value or "").strip().replace(",", "").replace(" ", "")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def normalize_agency(raw_agency: str, agency_type: str = "") -> str:
    """발주기관 문자열을 통계 키(교육지원청명)로 정규화한다.

    - "경기도교육청 경기도파주교육지원청 파주송화초등학교" -> "파주교육지원청"
    - "경기도교육청 경기도동두천교육청 회천중학교"        -> "동두천양주교육지원청"
    - "경기도교육청" (본청)                              -> "경기도교육청 본청"
    - "경기도교육청 경기도교육청미래과학교육원"           -> "경기도교육청 직속기관"
    - "경기도교육청 파주고등학교"                         -> "단위학교 직발주"
    """
    text = str(raw_agency or "").strip()
    if not text:
        return AGENCY_BUCKETS["경기도교육청 본청"] if agency_type == "본청" else AGENCY_BUCKETS["단위학교 직발주"]

    # 본청 표기(경기도교육청)를 떼어야 '경기도교육청 파주고등학교'를 지원청으로 오인하지 않는다.
    cleaned = re.sub(r"\s+", " ", text.replace("경기도교육청", " ")).strip()
    match = AGENCY_PATTERN.search(cleaned)
    if match:
        base = match.group(1).replace("경기도", "").strip()
        if base:
            name = f"{base}교육지원청"
            return AGENCY_ALIASES.get(name, name)

    if text.replace(" ", "") == "경기도교육청":
        return AGENCY_BUCKETS["경기도교육청 본청"]
    if agency_type == "본청":
        return AGENCY_BUCKETS["경기도교육청 본청"]
    if agency_type == "학교" or SCHOOL_PATTERN.search(text):
        return AGENCY_BUCKETS["단위학교 직발주"]
    if DIRECT_ORG_PATTERN.search(text) or DIRECT_ORG_KEYWORD.search(text):
        return AGENCY_BUCKETS["경기도교육청 직속기관"]
    return AGENCY_BUCKETS["단위학교 직발주"]


def percentile(sorted_values: list[float], q: float) -> float:
    """선형 보간 분위수 (0<=q<=1)."""
    if not sorted_values:
        raise ValueError("empty sample")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return sorted_values[int(pos)]
    weight = pos - lower
    return sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight


def concentration_window(values: list[float], share: float = 0.5) -> dict[str, Any] | None:
    """표본의 `share` 비율을 담는 최소 폭 구간을 찾아 0.05% 격자로 넓힌다."""
    if not values:
        return None
    ordered = sorted(values)
    need = max(1, math.ceil(len(ordered) * share))
    best: tuple[float, float, float] | None = None
    for start in range(0, len(ordered) - need + 1):
        lo = ordered[start]
        hi = ordered[start + need - 1]
        width = hi - lo
        if best is None or width < best[0] - 1e-12:
            best = (width, lo, hi)
    assert best is not None
    _, lo_raw, hi_raw = best
    lo = math.floor(lo_raw * 20) / 20
    hi = math.ceil(hi_raw * 20) / 20
    return {
        "low": round(lo, 3),
        "high": round(hi, 3),
        "count": need,
        "share": round(need / len(ordered), 4),
    }


def band_counts(values: list[float]) -> list[dict[str, Any]]:
    total = len(values)
    out = []
    for band in BANDS:
        lo, hi = band["min"], band["max"]
        count = 0
        for value in values:
            if lo is not None and value < lo:
                continue
            if hi is not None and value >= hi:
                continue
            count += 1
        out.append({
            "key": band["key"],
            "label": band["label"],
            "count": count,
            "share": round(count / total, 4) if total else 0.0,
        })
    return out


def summary_block(rates: list[float], margins: list[float | None], winner_rates: list[float | None],
                  participants: list[float | None], dates: list[str]) -> dict[str, Any]:
    """한 그룹(기관/업종/전체)의 통계 블록."""
    if not rates:
        return {"count": 0, "low_sample": True, "bands": [], "concentration": None}
    ordered = sorted(rates)
    margin_values = [m for m in margins if m is not None]
    winner_values = [w for w in winner_rates if w is not None]
    part_values = [p for p in participants if p is not None]
    near_floor = sum(1 for m in margin_values if m < 0.1)
    return {
        "count": len(ordered),
        "mean": round(statistics.fmean(ordered), 3),
        "median": round(statistics.median(ordered), 3),
        "q1": round(percentile(ordered, 0.25), 3),
        "q3": round(percentile(ordered, 0.75), 3),
        "min": round(ordered[0], 3),
        "max": round(ordered[-1], 3),
        "bands": band_counts(ordered),
        "concentration": concentration_window(ordered),
        "winner_rate_median": round(statistics.median(winner_values), 3) if winner_values else None,
        "margin_median": round(statistics.median(margin_values), 3) if margin_values else None,
        "near_floor_share": round(near_floor / len(margin_values), 4) if margin_values else None,
        "participants_median": round(statistics.median(part_values), 1) if part_values else None,
        "period": {"from": min(dates), "to": max(dates)} if dates else None,
        "low_sample": len(ordered) < LOW_SAMPLE_THRESHOLD,
    }


def load_rows(csv_path: Path, from_date: str | None = DEFAULT_FROM_DATE) -> list[dict[str, Any]]:
    """개찰 결과 CSV를 읽어 정규화한다. from_date(YYYY-MM-DD) 이후 개찰건만 남긴다."""
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = []
        for raw in reader:
            rate = _num(raw.get("사정률"))
            rows.append({
                "date": (raw.get("개찰일") or "").strip(),
                "biz": (raw.get("사업구분") or "").strip() or "기타",
                "agency": normalize_agency(raw.get("발주기관", ""), (raw.get("기관유형") or "").strip()),
                "agency_raw": (raw.get("발주기관") or "").strip(),
                "sector": (raw.get("업종군") or "").strip() or "기타",
                "rate": rate,
                "winner_rate": _num(raw.get("1순위투찰률")),
                "margin": _num(raw.get("1순위여유율")),
                "participants": _num(raw.get("참여업체수")),
                "failed": bool((raw.get("유찰") or "").strip()),
            })
    return filter_rows(rows, from_date)


def filter_rows(rows: Iterable[dict[str, Any]], from_date: str | None) -> list[dict[str, Any]]:
    """개찰일이 from_date 이후인 행만 남긴다. from_date 가 None/빈 값/all 이면 전체를 유지한다."""
    cleaned = str(from_date or "").strip()
    if not cleaned or cleaned.lower() == "all":
        return list(rows)
    return [r for r in rows if r["date"] and r["date"] >= cleaned]


def exclusion_summary(all_rows: list[dict[str, Any]], kept_rows: list[dict[str, Any]],
                      from_date: str | None) -> dict[str, Any] | None:
    """기간 필터로 빠진 건수를 기간·업종·업무구분별로 요약한다."""
    cleaned = str(from_date or "").strip()
    if not cleaned or cleaned.lower() == "all":
        return None

    dropped = [r for r in all_rows if not (r["date"] and r["date"] >= cleaned)]
    by_sector = Counter(r["sector"] for r in dropped)
    by_biz = Counter(r["biz"] for r in dropped)
    kept_biz = Counter(r["biz"] for r in kept_rows)
    dropped_dates = sorted(r["date"] for r in dropped if r["date"])
    return {
        "from_date": cleaned,
        "reason": DATE_FILTER_REASON,
        "csv_rows_total": len(all_rows),
        "excluded_rows": len(dropped),
        "excluded_with_rate": sum(1 for r in dropped if r["rate"] is not None),
        "excluded_period": {
            "from": dropped_dates[0], "to": dropped_dates[-1],
        } if dropped_dates else None,
        "excluded_by_sector": dict(by_sector.most_common()),
        "excluded_by_biz": dict(by_biz.most_common()),
        "kept_by_biz": dict(kept_biz.most_common()),
        "all_by_biz": dict(Counter(r["biz"] for r in all_rows).most_common()),
    }


def group_summary(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    rates = [r["rate"] for r in rows if r["rate"] is not None]
    return summary_block(
        rates,
        [r["margin"] for r in rows if r["rate"] is not None],
        [r["winner_rate"] for r in rows if r["rate"] is not None],
        [r["participants"] for r in rows if r["rate"] is not None],
        [r["date"] for r in rows if r["rate"] is not None and r["date"]],
    )


def build_payload(rows: list[dict[str, Any]], source_name: str,
                  exclusion: dict[str, Any] | None = None) -> dict[str, Any]:
    dated_rows = [r for r in rows if r["rate"] is not None and r["date"]]
    overall = group_summary(rows)

    by_agency: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        by_agency[row["agency"]].append(row)

    agencies = []
    for key, group in by_agency.items():
        block = group_summary(group)
        block["key"] = key
        block["name"] = key
        block["short"] = re.sub(r"교육지원청$", "", key) if key.endswith("교육지원청") else key
        block["sector_medians"] = sector_medians(group)
        agencies.append(block)
    agencies.sort(key=lambda a: (-a["count"], a["key"]))

    sectors: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        sectors[row["sector"]].append(row)
    sector_blocks = {}
    for key, group in sorted(sectors.items(), key=lambda x: -len(x[1])):
        block = group_summary(group)
        block["key"] = key
        sector_blocks[key] = block

    total_rows = len(rows)
    failed = sum(1 for r in rows if r["failed"] or r["rate"] is None)
    source: dict[str, Any] = {
        "file": source_name,
        "rows": total_rows,
        "rows_with_rate": len(dated_rows),
        "failed_bids": failed,
        "period": overall.get("period"),
        "provider": "조달청 나라장터(G2B) 개찰 통계 기반",
    }
    if exclusion:
        source["filter"] = exclusion
    return {
        "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "source": source,
        "bands": BANDS,
        "low_sample_threshold": LOW_SAMPLE_THRESHOLD,
        "overall": overall,
        "overall_sectors": sector_blocks,
        "by_industry": sector_blocks,
        "agencies": agencies,
        "aliases": AGENCY_ALIASES,
    }


def sector_medians(group: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in group:
        if row["rate"] is not None:
            buckets[row["sector"]].append(row["rate"])
    out = {}
    for key, values in sorted(buckets.items(), key=lambda x: -len(x[1])):
        out[key] = {"count": len(values), "median": round(statistics.median(values), 3)}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="교육지원청별 실제 사정률 분포 통계 생성")
    parser.add_argument("--csv", type=Path, default=None, help="개찰 결과 CSV 경로")
    parser.add_argument(
        "--from-date", default=DEFAULT_FROM_DATE,
        help=f"이 날짜(YYYY-MM-DD) 이후 개찰건만 집계합니다. 기본 {DEFAULT_FROM_DATE}, all 이면 전체 기간",
    )
    parser.add_argument("--out-json", type=Path, default=OUT_JSON)
    parser.add_argument("--out-js", type=Path, default=OUT_JS)
    args = parser.parse_args()

    csv_path = args.csv
    if csv_path is None:
        csv_path = DEFAULT_CSV if DEFAULT_CSV.exists() else FALLBACK_CSV
    if not csv_path.exists():
        parser.error(f"CSV 파일을 찾을 수 없습니다: {csv_path}")

    all_rows = load_rows(csv_path, from_date=None)
    rows = filter_rows(all_rows, args.from_date)
    exclusion = exclusion_summary(all_rows, rows, args.from_date)
    payload = build_payload(rows, str(csv_path), exclusion=exclusion)

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    args.out_json.write_text(json_text, encoding="utf-8")
    args.out_js.write_text(f"window.__AGENCY_STATS__ = {json_text};\n", encoding="utf-8")

    overall = payload["overall"]
    print(f"[ok] {csv_path} -> {args.out_json} / {args.out_js.name}")
    print(f"     개찰 {payload['source']['rows']}건 중 사정률 산출 {overall['count']}건 · "
          f"기관 {len(payload['agencies'])}개 · 전체 중위 {overall['median']}%")
    print(f"     집계 기간: {(payload['source']['period'] or {}).get('from')} ~ "
          f"{(payload['source']['period'] or {}).get('to')}", end="")
    if exclusion:
        print(f" · CSV 전체 {exclusion['csv_rows_total']}건 중 {exclusion['excluded_rows']}건 제외"
              f" ({exclusion['from_date']} 이전, {DATE_FILTER_REASON})")
        print(f"     제외 업무구분: {exclusion['excluded_by_biz']} / 제외 업종군: {exclusion['excluded_by_sector']}")
        print(f"     집계 업무구분: {exclusion['kept_by_biz']}")
    else:
        print(" (기간 필터 없음)")
    for agency in payload["agencies"][:5]:
        conc = agency.get("concentration") or {}
        print(f"     - {agency['key']}: {agency['count']}건 중위 {agency['median']}% "
              f"(집중 {conc.get('low')}~{conc.get('high')}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
