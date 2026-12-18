"""참가 가능 지역(지역제한) 정규화·수집·필터 테스트."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app as web_app
import bid_core
import fetch_bids
from bid_core import (
    KST,
    MY_REGION_GYEONGGI,
    REGION_LIMIT_CITY,
    REGION_LIMIT_GYEONGGI,
    REGION_LIMIT_NATIONWIDE,
    REGION_LIMIT_OTHER,
    REGION_LIMIT_UNKNOWN,
    normalize_g2b_notice,
    normalize_my_region,
    normalize_region_limit,
    region_limit_matches,
)


def _raw(
    ntce_no: str,
    *,
    title: str = "문산초 급식실 환기설비 개선 기계설비공사",
    agency: str = "경기파주교육지원청",
    bssamt: str = "110000000",
    **extra: Any,
) -> dict[str, Any]:
    """나라장터 원본 공고 dict(경기도 기관)를 만든다."""
    item: dict[str, Any] = {
        "bidNtceNo": ntce_no,
        "bidNtceOrd": "000",
        "bidNtceNm": title,
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": agency,
        "bidClseDt": "2099-12-31 10:00:00",
        "bidNtceDt": "2026-12-10 10:00:00",
        "bssamt": bssamt,
        "presmptPrce": "100000000",
        "bidPrceCalclAYnAmt": "0",
        "bidNtceDtlUrl": f"https://www.g2b.go.kr/link/{ntce_no}",
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
# 1) 정규화 규칙
# ---------------------------------------------------------------------------
def test_지역제한_경기도전체_bidPrtcptLmtYn과_무관하게_경기도전체() -> None:
    """시·군 제한이 없는 경기도 공고는 '경기도 전체'로 정규화된다."""
    rtype, regions, note = normalize_region_limit(possible_regions=["경기도"])
    assert rtype == REGION_LIMIT_GYEONGGI
    assert regions == ["경기도"]
    assert note == ""


def test_지역제한_시군제한_단일과_복수() -> None:
    """특정 시·군 제한 공고는 그 시·군 목록으로 정규화된다."""
    assert normalize_region_limit(possible_regions=["파주시"])[:2] == (REGION_LIMIT_CITY, ["파주시"])
    assert normalize_region_limit(limit_region="경기도 고양시")[:2] == (REGION_LIMIT_CITY, ["고양시"])
    assert normalize_region_limit(possible_regions=["고양시", "김포시"])[:2] == (
        REGION_LIMIT_CITY,
        ["고양시", "김포시"],
    )


def test_지역제한_전국과_타시도_구분() -> None:
    """전국(제한없음)과 타 시·도 제한을 구분한다."""
    assert normalize_region_limit(possible_regions=["전국"])[:2] == (REGION_LIMIT_NATIONWIDE, [])
    assert normalize_region_limit(possible_regions=["광주광역시"])[:2] == (
        REGION_LIMIT_OTHER,
        ["광주광역시"],
    )
    # 경기도 광주시는 타 시·도가 아니라 시·군 제한으로 본다.
    assert normalize_region_limit(possible_regions=["경기 광주시"])[:2] == (REGION_LIMIT_CITY, ["광주시"])


def test_지역제한_정보가없을때_참가제한여부로_판단() -> None:
    """지역명이 없으면 입찰참가제한여부가 'N'일 때만 제한없음으로 본다."""
    assert normalize_region_limit(limit_yn="N")[0] == REGION_LIMIT_NATIONWIDE
    assert normalize_region_limit(limit_yn="Y")[0] == REGION_LIMIT_UNKNOWN
    assert normalize_region_limit()[0] == REGION_LIMIT_UNKNOWN


def test_지역제한_공동도급의무지역은_비고로만_남긴다() -> None:
    """공동도급 의무지역은 참가 가능 지역 판정에 쓰지 않고 비고로만 기록한다."""
    rtype, regions, note = normalize_region_limit(
        possible_regions=["경기도"],
        joint_regions=["경기도", ""],
        joint_rate="49",
    )
    assert rtype == REGION_LIMIT_GYEONGGI
    assert regions == ["경기도"]
    assert note == "지역의무공동도급 경기도 49%"


def test_내소재지_표기정규화() -> None:
    """'파주'·'경기도' 같은 표기를 표준 표기로 맞춘다."""
    assert normalize_my_region("파주") == "파주시"
    assert normalize_my_region("파주시") == "파주시"
    assert normalize_my_region("경기도") == MY_REGION_GYEONGGI
    assert normalize_my_region("") == ""


def test_내소재지_참가가능_판정() -> None:
    """제한없음·경기도 전체는 어느 시·군에서나, 시·군 제한은 해당 시·군만 통과한다."""
    assert region_limit_matches(REGION_LIMIT_NATIONWIDE, [], "파주시")
    assert region_limit_matches(REGION_LIMIT_GYEONGGI, ["경기도"], "고양시")
    assert region_limit_matches(REGION_LIMIT_CITY, ["파주시"], "파주시")
    assert not region_limit_matches(REGION_LIMIT_CITY, ["파주시"], "고양시")
    # '경기도 전체'를 고르면 광역(경기도) 제한만 참가 가능하다.
    assert region_limit_matches(REGION_LIMIT_GYEONGGI, ["경기도"], MY_REGION_GYEONGGI)
    assert not region_limit_matches(REGION_LIMIT_CITY, ["파주시"], MY_REGION_GYEONGGI)
    # 미확인은 옵션에 따라 포함 여부가 갈린다.
    assert region_limit_matches(REGION_LIMIT_UNKNOWN, [], "파주시", include_unknown=True)
    assert not region_limit_matches(REGION_LIMIT_UNKNOWN, [], "파주시", include_unknown=False)
    # 전체 보기(빈 값)는 모두 통과한다.
    assert region_limit_matches(REGION_LIMIT_CITY, ["파주시"], "")


# ---------------------------------------------------------------------------
# 2) 수집 스키마 반영
# ---------------------------------------------------------------------------
def test_정규화_공고에_지역제한필드_저장() -> None:
    """참가가능지역 API로 받은 지역명이 공고 스키마에 저장된다."""
    normalized = normalize_g2b_notice(
        item=_raw("R26BK900001"),
        bssamt=110_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
        updated_at="2026-12-12 10:00 KST",
        possible_regions=["파주시"],
    )
    assert normalized is not None
    assert normalized["region_limit_type"] == REGION_LIMIT_CITY
    assert normalized["eligible_regions"] == ["파주시"]
    assert normalized["region_limit_note"] == ""


def test_정규화_참가제한없음_공고는_전국() -> None:
    """입찰참가제한여부가 'N'이면 지역제한 정보가 없어도 전국으로 저장된다."""
    normalized = normalize_g2b_notice(
        item=_raw("R26BK900002", bidPrtcptLmtYn="N"),
        bssamt=50_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=[],
        updated_at="2026-12-12 10:00 KST",
        bid_type="물품",
    )
    assert normalized is not None
    assert normalized["region_limit_type"] == REGION_LIMIT_NATIONWIDE


def test_참가가능지역_구간수집_응답파싱(monkeypatch: pytest.MonkeyPatch) -> None:
    """참가가능지역 오퍼레이션 응답을 공고번호-차수별 지역명으로 모은다."""
    calls: list[dict[str, Any]] = []

    def fake_request(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs["params"])
        return {
            "body": {
                "totalCount": 3,
                "items": [
                    {"bidNtceNo": "R26BK900011", "bidNtceOrd": "000", "prtcptPsblRgnNm": "파주시"},
                    {"bidNtceNo": "R26BK900011", "bidNtceOrd": "000", "prtcptPsblRgnNm": "파주시"},
                    {"bidNtceNo": "R26BK900012", "bidNtceOrd": "000", "prtcptPsblRgnNm": "경기도"},
                ],
            }
        }

    monkeypatch.setattr(bid_core, "request_g2b_json", fake_request)
    window = bid_core.fetch_prtcpt_region_window(
        session=None,  # type: ignore[arg-type]
        api_key="test",
        start_dt=datetime(2026, 12, 1, 0, 0, tzinfo=KST),
        end_dt=datetime(2026, 12, 6, 0, 0, tzinfo=KST),
        logger=bid_core.configure_logger("test_region"),
    )
    assert window[0] == {"R26BK900011-000": ["파주시"], "R26BK900012-000": ["경기도"]}
    assert window[1] is True
    assert calls and calls[0]["inqryDiv"] == "1"


def test_참가가능지역_조회실패시_빈결과로_계속(monkeypatch: pytest.MonkeyPatch) -> None:
    """참가가능지역 오퍼레이션이 실패해도 수집 전체가 깨지지 않는다."""

    def fake_request(**kwargs: Any) -> dict[str, Any]:
        raise bid_core.G2BApiError("오퍼레이션 미지원")

    monkeypatch.setattr(bid_core, "request_g2b_json", fake_request)
    window = bid_core.fetch_prtcpt_region_window(
        session=None,  # type: ignore[arg-type]
        api_key="test",
        start_dt=datetime(2026, 12, 1, 0, 0, tzinfo=KST),
        end_dt=datetime(2026, 12, 6, 0, 0, tzinfo=KST),
        logger=bid_core.configure_logger("test_region_fail"),
    )
    assert window == ({}, False)


def test_지역제한_보완_미확인공고만_조회(monkeypatch: pytest.MonkeyPatch) -> None:
    """지역제한 보완은 미확인 공고만 마감 임박 순으로 조회하고 결과를 반영한다."""
    merged = {
        "G2B-R26BK900021-000": {
            "bid_key": "G2B-R26BK900021-000",
            "region_limit_type": REGION_LIMIT_UNKNOWN,
            "close_dt": "2099-12-31 10:00:00",
            "region": "경기도",
        },
        "G2B-R26BK900022-000": {
            "bid_key": "G2B-R26BK900022-000",
            "region_limit_type": REGION_LIMIT_NATIONWIDE,
            "close_dt": "2099-12-30 10:00:00",
            "region": "경기도",
        },
    }
    looked_up: list[str] = []

    def fake_detail(**kwargs: Any) -> list[str]:
        looked_up.append(kwargs["ntce_no"])
        return ["고양시", "김포시"]

    monkeypatch.setattr(fetch_bids, "fetch_prtcpt_region_detail", fake_detail)
    stats = fetch_bids.refresh_region_limits(
        merged=merged,
        session=None,
        api_key="test",
        now_kst=datetime(2026, 12, 12, 10, 0, tzinfo=KST),
        now_iso="2026-12-12 10:00 KST",
        max_lookups=5,
        api_budget={"calls": 0, "max": 10},
        logger=bid_core.configure_logger("test_region_refresh"),
    )
    assert looked_up == ["R26BK900021"]
    assert stats["filled"] == 1
    assert merged["G2B-R26BK900021-000"]["region_limit_type"] == REGION_LIMIT_CITY
    assert merged["G2B-R26BK900021-000"]["eligible_regions"] == ["고양시", "김포시"]
    assert merged["G2B-R26BK900021-000"]["region_limit_attempts"] == 1
    assert merged["G2B-R26BK900022-000"]["region_limit_type"] == REGION_LIMIT_NATIONWIDE


def test_구스키마_공고는_미확인으로_보완() -> None:
    """지역제한 필드가 없는 구 스키마 공고는 '미확인'으로 채워 다음 실행에서 보완된다."""
    merged = {
        "G2B-R26BK900031-000": {
            "bid_key": "G2B-R26BK900031-000",
            "title": "파주시 청사 기계설비공사",
            "agency": "경기도 파주시",
            "region": "경기도",
            "close_dt": "2099-12-31 10:00:00",
            "bssamt": 90_000_000,
        }
    }
    items = fetch_bids.finalize_items(merged, now_kst=datetime(2026, 12, 12, 10, 0, tzinfo=KST))
    assert items and items[0]["region_limit_type"] == REGION_LIMIT_UNKNOWN
    assert items[0]["eligible_regions"] == []


def test_수집기_참가가능지역_정보를_공고에_반영(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """구간 수집으로 받은 참가가능지역 정보가 공고에 저장되고, 행이 없으면 전국이 된다."""
    target = tmp_path / "data.json"
    # 수집 창(최근 sync_days일) 안에 들어오도록 공고일을 지금 시각으로 둔다(날짜가 흘러도 실패하지 않게).
    now_notice = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S")
    window = [raw for raw in [
        _raw("R26BK900041", bidPrtcptLmtYn="Y", bidPrceCalclAYnAmt="1000000", bidNtceDt=now_notice),
        _raw("R26BK900042", bidPrtcptLmtYn="Y", bidPrceCalclAYnAmt="1000000", bidNtceDt=now_notice),
    ]]

    def fake_window(**kwargs: Any) -> tuple[dict[str, list[str]], bool]:
        return {"R26BK900041-000": ["파주시"]}, True

    monkeypatch.setattr(fetch_bids, "fetch_prtcpt_region_window", fake_window)
    with patch("fetch_bids.fetch_cnstwk_window", return_value=window), patch(
        "fetch_bids.fetch_thng_window", return_value=[]
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = fetch_bids.collect_and_save(
            api_key="k", data_path=target, sync_days=6, bid_types=["공사"]
        )

    items = {item["bid_key"]: item for item in payload["items"]}
    assert items["G2B-R26BK900041-000"]["region_limit_type"] == REGION_LIMIT_CITY
    assert items["G2B-R26BK900041-000"]["eligible_regions"] == ["파주시"]
    # 구간을 끝까지 읽었는데 행이 없는 공고는 지역제한 없음(전국)으로 본다.
    assert items["G2B-R26BK900042-000"]["region_limit_type"] == REGION_LIMIT_NATIONWIDE
    assert payload["region_stats"]["by_type"][REGION_LIMIT_NATIONWIDE] == 1


def test_지역제한_구간은_필요한_만큼만_조회(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """이미 지역제한이 있는 공고는 건너뛰고, 필요한 공고가 채워지면 다음 구간을 조회하지 않는다."""
    target = tmp_path / "data.json"
    previous_item = {
        "bid_key": "G2B-R26BK900051-000",
        "title": "기존 공고",
        "agency": "경기도 파주시",
        "region": "경기도",
        "region_limit_type": REGION_LIMIT_NATIONWIDE,
        "eligible_regions": [],
        "bid_type": "공사",
        "close_dt": "2099-12-31 10:00:00",
        "notice_dt": "2026-12-10 10:00:00",
        "bssamt": 110_000_000,
        "a_value": 1_000_000,
    }
    target.write_text(
        json.dumps({"scope": "gyeonggi", "items": [previous_item]}, ensure_ascii=False),
        encoding="utf-8",
    )
    raws = [
        _raw("R26BK900051", bidPrceCalclAYnAmt="1000000", bssamt="110000000"),
        _raw("R26BK900052", bidPrceCalclAYnAmt="1000000", bssamt="110000000"),
    ]
    windows: list[datetime] = []

    def fake_window(**kwargs: Any) -> tuple[dict[str, list[str]], bool]:
        windows.append(kwargs["start_dt"])
        return {"R26BK900052-000": ["고양시"]}, True

    monkeypatch.setattr(fetch_bids, "fetch_prtcpt_region_window", fake_window)
    with patch("fetch_bids.fetch_cnstwk_window", return_value=raws), patch(
        "fetch_bids.fetch_thng_window", return_value=[]
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = fetch_bids.collect_and_save(
            api_key="k", data_path=target, sync_days=6, bid_types=["공사"]
        )

    assert len(windows) == 1, "필요한 공고가 첫 구간에서 채워지면 다음 구간은 조회하지 않는다"
    items = {item["bid_key"]: item for item in payload["items"]}
    assert items["G2B-R26BK900052-000"]["eligible_regions"] == ["고양시"]
    assert items["G2B-R26BK900051-000"]["region_limit_type"] == REGION_LIMIT_NATIONWIDE


def test_지역제한_집계() -> None:
    """지역제한 유형별 집계에 표준 순서와 미확인 건수가 담긴다."""
    summary = fetch_bids.summarize_regions(
        [
            {"region_limit_type": REGION_LIMIT_CITY},
            {"region_limit_type": REGION_LIMIT_GYEONGGI},
            {"region_limit_type": REGION_LIMIT_CITY},
            {"region_limit_type": REGION_LIMIT_UNKNOWN},
            {},
        ]
    )
    assert summary["by_type"][REGION_LIMIT_CITY] == 2
    assert summary["by_type"][REGION_LIMIT_GYEONGGI] == 1
    assert summary["unknown"] == 2


# ---------------------------------------------------------------------------
# 3) 사내 서버(app.py) 스키마·API
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """임시 SQLite 파일을 쓰는 테스트 클라이언트."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "region_test.db"))
    monkeypatch.setenv("MY_CITY", "파주시")
    with TestClient(web_app.app) as test_client:
        yield test_client


def _insert(conn: sqlite3.Connection, bid_key: str, region_type: str, regions: list[str]) -> None:
    """지역제한 필드를 포함한 공고 1건을 직접 저장한다."""
    conn.execute(
        """
        INSERT INTO notices (bid_key, title, agency, region, region_limit_type, eligible_regions,
            close_dt, bssamt, updated_at)
        VALUES (?, ?, ?, '경기도', ?, ?, '2099-12-31 10:00:00', 90000000, '2026-12-12 10:00 KST')
        """,
        (bid_key, f"공고 {bid_key}", "경기도 파주시", region_type, json.dumps(regions, ensure_ascii=False)),
    )


def test_api_내소재지_필터(client: TestClient, tmp_path: Path) -> None:
    """my_region 필터는 제한없음·경기도 전체·해당 시·군 공고만 돌려준다."""
    conn = sqlite3.connect(tmp_path / "region_test.db")
    _insert(conn, "G2B-A-000", REGION_LIMIT_NATIONWIDE, [])
    _insert(conn, "G2B-B-000", REGION_LIMIT_GYEONGGI, ["경기도"])
    _insert(conn, "G2B-C-000", REGION_LIMIT_CITY, ["파주시"])
    _insert(conn, "G2B-D-000", REGION_LIMIT_CITY, ["고양시"])
    _insert(conn, "G2B-E-000", REGION_LIMIT_UNKNOWN, [])
    conn.commit()
    conn.close()

    data = client.get("/api/notices", params={"my_region": "파주시", "include_closed": "true"}).json()
    keys = {item["bid_key"] for item in data["items"]}
    assert keys == {"G2B-A-000", "G2B-B-000", "G2B-C-000", "G2B-E-000"}

    strict = client.get(
        "/api/notices",
        params={"my_region": "파주시", "include_unknown_region": "false", "include_closed": "true"},
    ).json()
    assert {item["bid_key"] for item in strict["items"]} == {"G2B-A-000", "G2B-B-000", "G2B-C-000"}

    gyeonggi = client.get(
        "/api/notices",
        params={"my_region": MY_REGION_GYEONGGI, "include_unknown_region": "false", "include_closed": "true"},
    ).json()
    assert {item["bid_key"] for item in gyeonggi["items"]} == {"G2B-A-000", "G2B-B-000"}

    type_only = client.get(
        "/api/notices", params={"region_limit": REGION_LIMIT_CITY, "include_closed": "true"}
    ).json()
    assert {item["bid_key"] for item in type_only["items"]} == {"G2B-C-000", "G2B-D-000"}

    assert data["items"][0]["eligible_regions"] == [] or isinstance(data["items"][0]["eligible_regions"], list)


def test_api_메타에_지역제한_선택지(client: TestClient, tmp_path: Path) -> None:
    """/api/meta가 지역제한 유형과 내 소재지 선택지를 제공한다."""
    conn = sqlite3.connect(tmp_path / "region_test.db")
    _insert(conn, "G2B-A-000", REGION_LIMIT_NATIONWIDE, [])
    _insert(conn, "G2B-C-000", REGION_LIMIT_CITY, ["파주시"])
    conn.commit()
    conn.close()

    meta = client.get("/api/meta").json()
    values = [row["value"] for row in meta["region_limit"]]
    assert REGION_LIMIT_NATIONWIDE in values and REGION_LIMIT_CITY in values
    assert any(row["value"] == MY_REGION_GYEONGGI for row in meta["my_region"])
    assert any(row["value"] == "파주시" for row in meta["my_region"])


def test_동기화가_확보한_지역제한을_미확인으로_되돌리지_않음(client: TestClient, tmp_path: Path) -> None:
    """목록 응답에 지역제한 정보가 없는 재수집이 들어와도 기존 확보값을 유지한다."""
    conn = sqlite3.connect(tmp_path / "region_test.db")
    _insert(conn, "G2B-keep-000", REGION_LIMIT_CITY, ["파주시"])
    conn.commit()
    conn.close()

    with web_app.db_session() as db:
        web_app._upsert_notice(
            db,
            {
                "bid_key": "G2B-keep-000",
                "title": "공고 G2B-keep-000",
                "agency": "경기도 파주시",
                "region": "경기도",
                "region_limit_type": REGION_LIMIT_UNKNOWN,
                "eligible_regions": [],
                "region_limit_note": "",
                "region_limit_attempts": 0,
                "region_limit_checked_at": "2026-12-12 11:00 KST",
            },
            "2026-12-12 11:00:00",
        )

    conn = sqlite3.connect(tmp_path / "region_test.db")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM notices WHERE bid_key = 'G2B-keep-000'").fetchone()
    conn.close()
    assert row["region_limit_type"] == REGION_LIMIT_CITY
    assert json.loads(row["eligible_regions"]) == ["파주시"]
    assert row["region_limit_checked_at"] == "2026-12-12 11:00 KST"


def test_내장화면에_지역제한_필터요소(client: TestClient) -> None:
    """사내 서버 내장 화면에 내 소재지·지역제한 필터와 배지 로직이 들어 있다."""
    html = client.get("/").text
    for element_id in ("f-my-region", "f-region-limit", "include-unknown-region"):
        assert element_id in html
    assert "regionLimitText" in html
    assert "지역 미확인" in html


def test_수동등록_지역제한_자동분류(client: TestClient) -> None:
    """S2B·자체 등록에서 입력한 지역제한 문자열이 유형으로 정규화된다."""
    payload = {
        "source_system": "S2B",
        "bid_no": "2026-01",
        "title": "운정초 기계설비공사",
        "agency": "파주교육지원청",
        "region": "파주시",
        "bid_type": "공사",
        "bssamt": 80_000_000,
        "a_value": 0,
        "lwlt_rate": 89.745,
    }
    assert client.post("/api/notices", json=payload).status_code == 200
    data = client.get("/api/notices", params={"include_closed": "true"}).json()
    saved = next(item for item in data["items"] if item["bid_key"] == "S2B-2026-01")
    assert saved["region_limit_type"] == REGION_LIMIT_CITY
    assert saved["eligible_regions"] == ["파주시"]
