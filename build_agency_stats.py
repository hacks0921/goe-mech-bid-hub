#!/usr/bin/env python3
"""발주기관(교육지원청)별 실제 사정률 분포 통계 생성기.

입력: 한국입찰(hkbid.co.kr)에서 수집한 경기도교육청 개찰 결과 CSV
      (기본값: data/hkbid-경기도교육청-입찰결과-백테스팅용.csv)
출력: docs/agency_stats.json  (HTTP 환경용 fetch)
      docs/agency_stats.js    (file:// 로컬 실행용 폴백, window.__AGENCY_STATS__)

집계 지표
  - 사정률(예정가격 ÷ 기초금액 × 100) 건수·평균·중위·1/4분위·최소·최대
  - 0.5% 구간별 건수와 비율 (99.5% 미만 / 99.5~100.0 / 100.0~100.5 / 100.5% 이상)
  - 중간 50% 집중 구간(최소 폭 슬라이딩 윈도, 0.05% 격자로 반올림)
  - 낙찰률(1순위투찰률) 중위, 1순위 여유 중위, 하한 근접(<0.1%) 비율, 참여업체수 중위
  - 업종군(기계설비·냉난방기물품·건축 등)별 중위

사용법
  python build_agency_stats.py                  # 기본 경로로 생성
  python build_agency_stats.py --csv 다른파일.csv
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
DEFAULT_CSV = Path("data/hkbid-경기도교육청-입찰결과-백테스팅용.csv")
FALLBACK_CSV = Path("../downloads/hkbid-경기도교육청-입찰결과-백테스팅용.csv")
OUT_JSON = Path("docs/agency_stats.json")
OUT_JS = Path("docs/agency_stats.js")

LOW_SAMPLE_THRESHOLD = 5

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


def load_rows(csv_path: Path) -> list[dict[str, Any]]:
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        rows = []
        for raw in reader:
            rate = _num(raw.get("사정률"))
            rows.append({
                "date": (raw.get("개찰일") or "").strip(),
                "agency": normalize_agency(raw.get("발주기관", ""), (raw.get("기관유형") or "").strip()),
                "agency_raw": (raw.get("발주기관") or "").strip(),
                "sector": (raw.get("업종군") or "").strip() or "기타",
                "rate": rate,
                "winner_rate": _num(raw.get("1순위투찰률")),
                "margin": _num(raw.get("1순위여유율")),
                "participants": _num(raw.get("참여업체수")),
                "failed": bool((raw.get("유찰") or "").strip()),
            })
    return rows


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


def build_payload(rows: list[dict[str, Any]], source_name: str) -> dict[str, Any]:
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
    return {
        "generated_at": datetime.now(KST).strftime("%Y-%m-%d %H:%M KST"),
        "source": {
            "file": source_name,
            "rows": total_rows,
            "rows_with_rate": len(dated_rows),
            "failed_bids": failed,
            "period": overall.get("period"),
        },
        "bands": BANDS,
        "low_sample_threshold": LOW_SAMPLE_THRESHOLD,
        "overall": overall,
        "overall_sectors": sector_blocks,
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
    parser.add_argument("--out-json", type=Path, default=OUT_JSON)
    parser.add_argument("--out-js", type=Path, default=OUT_JS)
    args = parser.parse_args()

    csv_path = args.csv
    if csv_path is None:
        csv_path = DEFAULT_CSV if DEFAULT_CSV.exists() else FALLBACK_CSV
    if not csv_path.exists():
        parser.error(f"CSV 파일을 찾을 수 없습니다: {csv_path}")

    rows = load_rows(csv_path)
    payload = build_payload(rows, str(csv_path))

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    args.out_json.write_text(json_text, encoding="utf-8")
    args.out_js.write_text(f"window.__AGENCY_STATS__ = {json_text};\n", encoding="utf-8")

    overall = payload["overall"]
    print(f"[ok] {csv_path} -> {args.out_json} / {args.out_js.name}")
    print(f"     개찰 {payload['source']['rows']}건 중 사정률 산출 {overall['count']}건 · "
          f"기관 {len(payload['agencies'])}개 · 전체 중위 {overall['median']}%")
    for agency in payload["agencies"][:5]:
        conc = agency.get("concentration") or {}
        print(f"     - {agency['key']}: {agency['count']}건 중위 {agency['median']}% "
              f"(집중 {conc.get('low')}~{conc.get('high')}%)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
