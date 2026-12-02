#!/usr/bin/env python3
"""개찰 결과 조회 데이터 생성기 (내 투찰함 복기용).

입력: 한국입찰(hkbid.co.kr)에서 수집한 경기도교육청 개찰 결과 CSV
      (기본값: data/hkbid-경기도교육청-입찰결과-백테스팅용.csv)
출력: docs/awards.json  (HTTP 환경용 fetch)
      docs/awards.js    (file:// 로컬 실행용 폴백, window.__BID_AWARDS__)

「내 투찰함」에 저장한 투찰 내역을 공고번호로 실제 개찰 결과와 맞춰
예정가격·낙찰하한가·1순위 금액과 내 투찰가를 한 화면에서 복기할 수 있게 한다.

사용법
  python build_awards.py
  python build_awards.py --csv 다른파일.csv --out-json docs/awards.json --out-js docs/awards.js
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from typing import Any

DEFAULT_CSV = Path("data/hkbid-경기도교육청-입찰결과-백테스팅용.csv")
FALLBACK_CSV = Path("../downloads/hkbid-경기도교육청-입찰결과-백테스팅용.csv")
OUT_JSON = Path("docs/awards.json")
OUT_JS = Path("docs/awards.js")


def _int(value: Any) -> int | None:
    text = str(value or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _float(value: Any) -> float | None:
    text = str(value or "").replace(",", "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def load_rows(csv_path: Path) -> list[dict[str, Any]]:
    """CSV를 읽어 유찰(예정가격·1순위 없음) 건을 제외한 개찰 결과를 돌려준다."""
    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        raw_rows = list(reader)

    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        no = (raw.get("공고번호") or "").strip()
        est = _int(raw.get("예정가격"))
        first = _int(raw.get("1순위금액"))
        if not no or est is None or first is None:
            continue
        rows.append({
            "no": no,
            "dt": (raw.get("개찰일") or "").strip(),
            "tm": (raw.get("개찰시각") or "").strip(),
            "tp": (raw.get("사업구분") or "").strip(),
            "org": (raw.get("발주기관") or "").strip(),
            "sector": (raw.get("업종군") or "").strip(),
            "region": (raw.get("지역제한") or "").strip(),
            "bss": _int(raw.get("기초금액")),
            "est": est,
            "first": first,
            "winner": (raw.get("1순위업체") or "").strip(),
            "rate": _float(raw.get("사정률")),
            "first_rate": _float(raw.get("1순위투찰률")),
            "lwlt": _float(raw.get("낙찰하한율")),
            "floor": _int(raw.get("낙찰하한가")),
            "margin": _float(raw.get("1순위여유율")),
            "bidders": _int(raw.get("참여업체수")),
            "title": (raw.get("공고명") or "").strip(),
        })
    return rows


def build_payload(rows: list[dict[str, Any]], source_name: str, excluded_voided: int) -> dict[str, Any]:
    dates = [r["dt"] for r in rows if r["dt"]]
    return {
        "source": {
            "csv": source_name,
            "rows": len(rows),
            "excluded_voided": excluded_voided,
            "period": {"from": min(dates), "to": max(dates)} if dates else {},
        },
        "items": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="개찰 결과(.json/.js) 생성")
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV)
    parser.add_argument("--out-json", type=Path, default=OUT_JSON)
    parser.add_argument("--out-js", type=Path, default=OUT_JS)
    args = parser.parse_args()

    csv_path = args.csv
    if not csv_path.exists() and FALLBACK_CSV.exists():
        csv_path = FALLBACK_CSV
    if not csv_path.exists():
        parser.error(f"개찰 결과 CSV를 찾을 수 없습니다: {args.csv}")

    with csv_path.open(encoding="utf-8-sig", newline="") as fh:
        total_raw = sum(1 for _ in csv.DictReader(fh))
    rows = load_rows(csv_path)
    payload = build_payload(rows, str(csv_path), excluded_voided=total_raw - len(rows))

    json_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json_text, encoding="utf-8")
    args.out_js.write_text(f"window.__BID_AWARDS__ = {json_text};\n", encoding="utf-8")

    period = payload["source"]["period"]
    print(f"개찰 결과 {len(rows)}건 → {args.out_json} / {args.out_js} "
          f"({period.get('from', '-')}~{period.get('to', '-')}, 유찰 제외 {total_raw - len(rows)}건)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
