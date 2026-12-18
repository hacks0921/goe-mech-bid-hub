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


def test_load_rows_applies_default_from_date(tmp_path):
    """기본값(2026-01-30) 이전 개찰건은 집계에서 빠지고, 제외 내역이 기록되는지 확인."""
    csv_path = _write_sample_csv(tmp_path)
    rows = bas.load_rows(csv_path)
    assert all(r["date"] >= bas.DEFAULT_FROM_DATE for r in rows)
    assert len(rows) == 3

    all_rows = bas.load_rows(csv_path, from_date=None)
    assert len(all_rows) == 5
    body = bas.exclusion_summary(all_rows, rows, bas.DEFAULT_FROM_DATE)
    assert body is not None
    assert body["excluded_rows"] == 2
    assert body["excluded_by_biz"] == {"물품": 1, "시설": 1}
    assert body["excluded_by_sector"] == {"건축": 1, "냉난방기물품": 1}
    assert body["excluded_period"] == {"from": "2026-01-02", "to": "2026-01-29"}
    assert body["kept_by_biz"] == {"시설": 2, "물품": 1}


def test_load_rows_from_date_all_and_custom(tmp_path):
    csv_path = _write_sample_csv(tmp_path)
    assert len(bas.load_rows(csv_path, from_date="all")) == 5
    assert len(bas.load_rows(csv_path, from_date="2026-11-03")) == 2
    assert bas.exclusion_summary(bas.load_rows(csv_path, from_date=None),
                                 bas.load_rows(csv_path, from_date=None), "all") is None


def test_build_payload_records_period_filter(tmp_path):
    csv_path = _write_sample_csv(tmp_path)
    kept = bas.load_rows(csv_path)
    exclusions = bas.exclusion_summary(bas.load_rows(csv_path, from_date=None), kept, bas.DEFAULT_FROM_DATE)
    payload = bas.build_payload(kept, str(csv_path), exclusion=exclusions)
    assert payload["source"]["filter"]["from_date"] == bas.DEFAULT_FROM_DATE
    assert payload["source"]["filter"]["csv_rows_total"] == 5
    assert payload["source"]["rows"] == 3
    assert payload["source"]["period"]["from"] == "2026-11-01"


def _write_sample_csv(tmp_path: Path) -> Path:
    """개정일 전후가 섞인 소규모 개찰 결과 CSV를 만든다."""
    csv_path = tmp_path / "period.csv"
    header = ["개찰일", "사업구분", "발주기관", "기관유형", "업종군", "사정률", "1순위투찰률", "1순위여유율", "참여업체수", "유찰"]
    rows = [
        ["2026-01-02", "시설", "경기도교육청 경기도파주교육지원청", "교육지원청", "건축", "100.1", "89.75", "0.05", "120", ""],
        ["2026-01-29", "물품", "경기도교육청 경기도파주교육지원청 파주송화초등학교", "교육지원청", "냉난방기물품", "99.4", "88.0", "0.02", "80", ""],
        ["2026-11-01", "시설", "경기도교육청 경기도파주교육지원청", "교육지원청", "기계설비", "99.9", "88.745", "0.30", "60", ""],
        ["2026-11-03", "시설", "경기도교육청 김포고등학교", "학교", "기계설비", "100.2", "89.745", "0.60", "300", ""],
        ["2026-11-05", "물품", "경기도교육청 경기도파주교육지원청", "교육지원청", "냉난방기물품", "99.2", "88.0", "0.02", "40", ""],
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)
    return csv_path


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


def test_cli_from_date_all_keeps_every_row(tmp_path):
    csv_path = _write_sample_csv(tmp_path)
    out_json = tmp_path / "stats.json"
    out_js = tmp_path / "stats.js"
    subprocess.run(
        [sys.executable, str(ROOT / "build_agency_stats.py"), "--csv", str(csv_path),
         "--from-date", "all", "--out-json", str(out_json), "--out-js", str(out_js)],
        check=True, cwd=ROOT, capture_output=True,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["overall"]["count"] == 5
    assert "filter" not in payload["source"]


def test_cli_from_date_excludes_earlier_rows(tmp_path):
    csv_path = _write_sample_csv(tmp_path)
    out_json = tmp_path / "stats.json"
    out_js = tmp_path / "stats.js"
    result = subprocess.run(
        [sys.executable, str(ROOT / "build_agency_stats.py"), "--csv", str(csv_path),
         "--out-json", str(out_json), "--out-js", str(out_js)],
        check=True, cwd=ROOT, capture_output=True, text=True,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert payload["source"]["rows"] == 3
    assert payload["source"]["filter"]["excluded_rows"] == 2
    assert "2건 제외" in result.stdout


def test_build_payload_by_industry_blocks(tmp_path):
    """업종군(전기·통신·소방 등)별 통계 블록이 전체 행을 빠짐없이 나눠 갖는지 확인."""
    csv_path = tmp_path / "industry.csv"
    header = ["개찰일", "발주기관", "기관유형", "업종군", "사정률", "1순위투찰률", "1순위여유율", "참여업체수", "유찰"]
    rows = [
        ["2026-11-01", "경기도교육청 경기도파주교육지원청", "교육지원청", "전기", "100.1", "89.75", "0.05", "60", ""],
        ["2026-11-02", "경기도교육청 경기도화성오산교육지원청", "교육지원청", "전기", "99.9", "89.75", "0.30", "40", ""],
        ["2026-11-03", "경기도교육청 경기도파주교육지원청", "교육지원청", "통신", "100.2", "89.75", "0.60", "300", ""],
        ["2026-11-04", "경기도교육청 경기도파주교육지원청", "교육지원청", "소방", "", "", "", "", "유찰"],
        ["2026-11-05", "경기도교육청 김포고등학교", "학교", "기계설비", "99.2", "89.75", "0.02", "40", ""],
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerows(rows)

    payload = bas.build_payload(bas.load_rows(csv_path), str(csv_path))
    industries = payload["by_industry"]
    assert industries["전기"]["count"] == 2
    assert industries["전기"]["median"] == pytest.approx(100.0, abs=0.05)
    assert industries["통신"]["count"] == 1
    assert industries["소방"]["count"] == 0
    assert industries["기계설비"]["count"] == 1
    assert sum(b["count"] for b in industries.values()) == payload["overall"]["count"]
    # 기존 키(overall_sectors)도 같은 업종 블록을 가리킨다.
    assert set(payload["overall_sectors"]) == set(industries)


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
    # 업종별 블록도 원본 CSV 집계와 일치해야 한다.
    assert set(committed["by_industry"]) == set(payload["by_industry"])
    for key, block in committed["by_industry"].items():
        assert block["count"] == payload["by_industry"][key]["count"]
        assert block["median"] == payload["by_industry"][key]["median"]
        assert [x["count"] for x in block["bands"]] == [x["count"] for x in payload["by_industry"][key]["bands"]]
