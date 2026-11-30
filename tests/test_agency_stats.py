"""build_agency_stats.py 검증 테스트."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_agency_stats as bas  # noqa: E402


@pytest.mark.parametrize(
    "raw, agency_type, expected",
    [
        ("경기도교육청 경기도파주교육지원청 파주송화초등학교", "교육지원청", "파주교육지원청"),
        ("경기도교육청 경기도화성오산교육지원청", "교육지원청", "화성오산교육지원청"),
        ("경기도교육청 경기도동두천교육청 회천중학교", "교육지원청", "동두천양주교육지원청"),
        ("경기도교육청 경기도교육청미래과학교육원", "교육지원청", "경기도교육청 직속기관"),
        ("경기도교육청 경기도교육청남부연수원", "교육지원청", "경기도교육청 직속기관"),
        ("경기도교육청", "본청", "경기도교육청 본청"),
        ("경기도교육청 파주고등학교", "학교", "단위학교 직발주"),
        ("S2B 파주교육지원청", "교육지원청", "파주교육지원청"),
    ],
)
def test_normalize_agency(raw, agency_type, expected):
    assert bas.normalize_agency(raw, agency_type) == expected


def test_band_counts_cover_all():
    values = [98.0, 99.5, 100.0, 100.5, 101.2]
    bands = bas.band_counts(values)
    assert [b["count"] for b in bands] == [1, 1, 1, 2]
    assert pytest.approx(sum(b["share"] for b in bands)) == 1.0


def test_concentration_window_contains_half():
    values = [99.8, 99.9, 99.95, 100.0, 100.02, 100.05, 100.4, 101.0]
    window = bas.concentration_window(values)
    inside = [v for v in values if window["low"] <= v <= window["high"]]
    assert window["count"] == 4
    assert len(inside) >= window["count"]
    assert round(window["low"] / 0.05) * 0.05 == pytest.approx(window["low"], abs=1e-9)
    assert round(window["high"] / 0.05) * 0.05 == pytest.approx(window["high"], abs=1e-9)


def test_build_payload_from_synthetic_csv(tmp_path):
    csv_path = tmp_path / "sample.csv"
    header = ["개찰일", "발주기관", "기관유형", "업종군", "사정률", "1순위투찰률", "1순위여유율", "참여업체수", "유찰"]
    rows = [
        ["2026-11-01", "경기도교육청 경기도파주교육지원청", "교육지원청", "기계설비", "100.1", "89.75", "0.05", "120", ""],
        ["2026-11-02", "경기도교육청 경기도파주교육지원청", "교육지원청", "기계설비", "99.9", "89.75", "0.30", "80", ""],
        ["2026-11-03", "경기도교육청 경기도파주교육지원청", "교육지원청", "건축", "100.2", "89.75", "0.60", "300", ""],
        ["2026-11-04", "경기도교육청 경기도파주교육지원청", "교육지원청", "건축", "", "", "", "", "유찰"],
        ["2026-11-05", "경기도교육청 김포고등학교", "학교", "냉난방기물품", "99.2", "89.75", "0.02", "40", ""],
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)

    payload = bas.build_payload(bas.load_rows(csv_path), str(csv_path))

    assert payload["source"]["rows"] == 5
    assert payload["source"]["rows_with_rate"] == 4
    assert payload["overall"]["count"] == 4
    assert payload["overall"]["median"] == pytest.approx(100.0, abs=0.05)

    agencies = {a["key"]: a for a in payload["agencies"]}
    paju = agencies["파주교육지원청"]
    assert paju["count"] == 3
    assert paju["low_sample"] is True  # 5건 미만 -> 참고용
    assert paju["sector_medians"]["건축"]["count"] == 1
    assert agencies["단위학교 직발주"]["count"] == 1
    assert sum(a["count"] for a in payload["agencies"]) == payload["overall"]["count"]


def test_cli_writes_json_and_js(tmp_path):
    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(
        "개찰일,발주기관,기관유형,업종군,사정률,1순위투찰률,1순위여유율,참여업체수,유찰\n"
        "2026-11-01,경기도교육청 경기도파주교육지원청,교육지원청,기계설비,100.1,89.75,0.05,120,\n",
        encoding="utf-8-sig",
    )
    out_json = tmp_path / "agency_stats.json"
    out_js = tmp_path / "agency_stats.js"
    subprocess.run(
        [sys.executable, str(ROOT / "build_agency_stats.py"), "--csv", str(csv_path),
         "--out-json", str(out_json), "--out-js", str(out_js)],
        check=True, cwd=ROOT, capture_output=True,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["overall"]["count"] == 1
    assert out_js.read_text(encoding="utf-8").startswith("window.__AGENCY_STATS__ = ")


def test_committed_stats_match_source_csv():
    """저장소에 커밋된 docs/agency_stats.json 이 원본 CSV 집계와 일치하는지 확인."""
    csv_path = ROOT / bas.DEFAULT_CSV
    stats_path = ROOT / bas.OUT_JSON
    if not csv_path.exists() or not stats_path.exists():
        pytest.skip("CSV 또는 통계 파일 없음")
    payload = bas.build_payload(bas.load_rows(csv_path), str(csv_path))
    committed = json.loads(stats_path.read_text(encoding="utf-8"))
    assert committed["overall"]["count"] == payload["overall"]["count"]
    assert committed["overall"]["median"] == payload["overall"]["median"]
    assert [a["key"] for a in committed["agencies"]] == [a["key"] for a in payload["agencies"]]
    for a, b in zip(committed["agencies"], payload["agencies"]):
        assert a["count"] == b["count"]
        assert a["median"] == b["median"]
        assert [x["count"] for x in a["bands"]] == [x["count"] for x in b["bands"]]
