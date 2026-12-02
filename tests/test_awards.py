"""build_awards.py (내 투찰함 복기용 개찰 결과 데이터) 검증 테스트."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import build_awards as ba  # noqa: E402

HEADER = [
    "개찰일", "개찰시각", "공고번호", "사업구분", "발주기관", "기관유형", "업종", "업종군",
    "지역제한", "계약방법", "기초금액", "예정가격", "1순위금액", "1순위업체", "사정률",
    "사정률_계산", "1순위사정률", "1순위투찰률", "투찰률_금액기준", "낙찰하한율",
    "낙찰하한율_역산", "낙찰하한가", "1순위여유율", "참여업체수", "유찰", "A값", "긴급",
    "공동도급", "전자입찰", "정정", "재입찰", "공고명",
]


def _write_csv(tmp_path: Path) -> Path:
    csv_path = tmp_path / "awards.csv"
    rows = [
        ["2026-11-26", "11:00", "R26BK00000001-000", "시설", "경기도교육청 경기도파주교육지원청", "교육지원청",
         "(대)기계가스설비", "기계설비", "경기", "경쟁입찰", "496316000", "493045325", "444394640",
         "테스트기업(주)", "99.341", "99.341", "89.7557", "89.7557", "89.7557", "89.7455", "89.7451",
         "442485992", "0.6589", "783", "", "A값", "", "", "전자", "", "", "[전자/결과]테스트 기계설비공사"],
        ["2026-11-27", "10:00", "R26BK00000002-000", "물품", "경기도교육청 경기도파주교육지원청 파주송화초등학교", "교육지원청",
         "(대)기계가스설비", "냉난방기물품", "경기", "경쟁입찰", "234442000", "232852525", "196173300",
         "교림건설(주)", "99.322", "99.322", "84.247", "84.247", "84.2479", "84.245", "84.2441",
         "196166610", "0.0034", "302", "", "", "", "", "전자", "", "", "[전자/결과]냉난방기 구매"],
        ["2026-11-27", "11:00", "R26BK00000003-000", "시설", "경기도교육청 경기도부천교육지원청", "교육지원청",
         "(대)기계가스설비", "기계설비", "경기", "경쟁입찰", "100000000", "", "", "", "", "", "", "", "", "", "",
         "", "", "", "유찰", "", "", "", "전자", "", "", "[전자/결과]유찰 건"],
    ]
    lines = [",".join(HEADER)]
    for row in rows:
        cells = []
        for cell in row:
            text = str(cell)
            cells.append(f'"{text}"' if "," in text else text)
        lines.append(",".join(cells))
    csv_path.write_text("\ufeff" + "\n".join(lines) + "\n", encoding="utf-8")
    return csv_path


def test_load_rows_skips_voided_and_parses_numbers(tmp_path):
    rows = ba.load_rows(_write_csv(tmp_path))
    assert len(rows) == 2  # 유찰 1건 제외
    first = rows[0]
    assert first["no"] == "R26BK00000001-000"
    assert first["bss"] == 496316000
    assert first["est"] == 493045325
    assert first["floor"] == 442485992
    assert first["lwlt"] == pytest.approx(89.7455)
    assert first["bidders"] == 783
    assert first["winner"] == "테스트기업(주)"


def test_build_payload_records_period(tmp_path):
    rows = ba.load_rows(_write_csv(tmp_path))
    payload = ba.build_payload(rows, "sample.csv", excluded_voided=1)
    assert payload["source"]["rows"] == 2
    assert payload["source"]["excluded_voided"] == 1
    assert payload["source"]["period"] == {"from": "2026-11-26", "to": "2026-11-27"}
    assert payload["items"][0]["tp"] == "시설"


def test_cli_writes_json_and_js(tmp_path):
    csv_path = _write_csv(tmp_path)
    out_json = tmp_path / "awards.json"
    out_js = tmp_path / "awards.js"
    subprocess.run(
        [sys.executable, str(ROOT / "build_awards.py"), "--csv", str(csv_path),
         "--out-json", str(out_json), "--out-js", str(out_js)],
        check=True, cwd=ROOT, capture_output=True,
    )
    payload = json.loads(out_json.read_text(encoding="utf-8"))
    assert len(payload["items"]) == 2
    assert out_js.read_text(encoding="utf-8").startswith("window.__BID_AWARDS__ = ")


def test_committed_awards_match_source_csv():
    """저장소에 커밋된 docs/awards.json 이 원본 CSV와 일치하는지 확인."""
    csv_path = ROOT / ba.DEFAULT_CSV
    awards_path = ROOT / ba.OUT_JSON
    if not csv_path.exists() or not awards_path.exists():
        pytest.skip("CSV 또는 개찰 결과 데이터 없음")
    payload = ba.build_payload(ba.load_rows(csv_path), str(csv_path), excluded_voided=0)
    committed = json.loads(awards_path.read_text(encoding="utf-8"))
    assert committed["source"]["rows"] == payload["source"]["rows"]
    assert committed["source"]["period"] == payload["source"]["period"]
    assert [a["no"] for a in committed["items"]] == [a["no"] for a in payload["items"]]
    for a, b in zip(committed["items"], payload["items"]):
        assert a["est"] == b["est"]
        assert a["floor"] == b["floor"]
        assert a["first"] == b["first"]
