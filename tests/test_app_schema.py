"""사내 FastAPI 서버(app.py)의 전 공종·타기관 스키마 동기화와 필터 API 테스트."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app as web_app
from bid_core import (
    BSIS_STATUS_CONFIRMED,
    BSIS_STATUS_NOT_APPLICABLE,
    G2BApiError,
)


def _raw(
    ntce_no: str,
    title: str,
    *,
    bid_type_instt: str = "경기도교육청",
    agency: str = "경기파주교육지원청",
    region: str = "경기도 파주시",
    bssamt: str = "0",
    **extra: Any,
) -> dict[str, Any]:
    """나라장터 원본 공고 dict(경기도 기관)를 만든다."""
    item: dict[str, Any] = {
        "bidNtceNo": ntce_no,
        "bidNtceOrd": "000",
        "bidNtceNm": title,
        "ntceInsttNm": bid_type_instt,
        "dminsttNm": agency,
        "prtcptLmtRgnNm": region,
        "bidClseDt": "2099-12-31 10:00:00",
        "bidNtceDt": "2026-12-10 10:00:00",
        "bssamt": bssamt,
        "presmptPrce": "90000000",
        "bidPrceCalclAYnAmt": "0",
        "bidNtceDtlUrl": f"https://www.g2b.go.kr/link/{ntce_no}",
    }
    item.update(extra)
    return item


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """임시 SQLite 파일을 쓰는 테스트 클라이언트."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "schema_test.db"))
    monkeypatch.setenv("MY_CITY", "파주시")
    with TestClient(web_app.app) as test_client:
        yield test_client


def test_init_db_기존DB에_신규컬럼만_안전하게추가(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """구 스키마 DB가 있어도 init_db가 컬럼만 추가하고 기존 행은 보존한다."""
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.execute(
        """
        CREATE TABLE notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_system TEXT NOT NULL DEFAULT 'G2B',
            bid_key TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            agency TEXT NOT NULL,
            region TEXT DEFAULT '경기도',
            close_dt TEXT DEFAULT '',
            bssamt INTEGER DEFAULT 0,
            presmpt_prce INTEGER DEFAULT 0,
            a_value INTEGER DEFAULT 0,
            lwlt_rate REAL DEFAULT 89.745,
            priority INTEGER DEFAULT 3,
            priority_label TEXT DEFAULT '3순위',
            is_revised INTEGER DEFAULT 0,
            bid_status TEXT DEFAULT 'TODO',
            memo TEXT DEFAULT '',
            detail_url TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO notices (bid_key, title, agency, close_dt, bssamt, updated_at) "
        "VALUES ('G2B-OLD-000', '기존 공고', '파주교육지원청', '2099-12-31 10:00:00', 90000000, '2026-12-01 10:00:00')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("DB_PATH", str(db_file))
    web_app.init_db()

    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(notices)").fetchall()}
    for expected in ("bid_type", "main_category", "sub_categories", "agency_group", "bsis_status", "bssamt_est"):
        assert expected in columns
    row = conn.execute("SELECT * FROM notices WHERE bid_key = 'G2B-OLD-000'").fetchone()
    conn.close()
    assert row["title"] == "기존 공고"
    assert row["bssamt"] == 90_000_000
    assert row["bid_type"] == "공사"  # 기본값으로 채워진다

    # 두 번 실행해도 오류 없이 같은 상태를 유지한다(멱등).
    web_app.init_db()


def test_동기화_전공종타기관_스키마로저장(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """동기화는 공사·물품·용역과 타기관(지자체·공공기관) 공고를 새 스키마로 저장한다."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "sync.db"))
    monkeypatch.setenv("DATA_GO_KR_API_KEY", "test-key")
    web_app.init_db()
    constr = [
        _raw("R26BK700001", "문산초 급식실 환기설비 기계설비공사", bssamt="110000000"),
        _raw("R26BK700002", "고양국제고 냉난방개선 기계설비공사", ntceKindNm="취소공고"),
        _raw(
            "R26BK700003",
            "동아동백 삼거리 배선로 정비공사",
            bid_type_instt="경기도 평택시",
            agency="경기도 평택시",
            region="경기도 평택시",
            bidMethdNm="전자시담",
        ),
    ]
    goods = [
        _raw(
            "R26BD700001",
            "노트북 30대 구입",
            bid_type_instt="경기도 파주시",
            agency="경기도 파주시",
            bssamt="60000000",
        )
    ]
    servc = [
        _raw(
            "R26BS700001",
            "공영주차장 콜센터 용역",
            bid_type_instt="경기도시공사",
            agency="경기도시공사",
            bssamt="169020000",
        )
    ]

    def fake_window(bid_type: str, **_: Any) -> list[dict[str, Any]]:
        return {
            "공사": constr,
            "물품": goods,
            "용역": servc,
        }.get(bid_type, [])

    with patch("app.fetch_bid_window", side_effect=fake_window), patch(
        "app.fetch_bsis_window", return_value={}
    ), patch("app.fetch_bsis_detail", return_value=None):
        result = web_app.sync_from_g2b(days=6, bid_types=["공사", "물품", "용역"])

    assert result["status"] == "ok"
    assert result["saved"] == 5

    with TestClient(web_app.app) as client:
        body = client.get("/api/notices?include_closed=false").json()
        items = {item["bid_key"]: item for item in body["items"]}
        assert items["G2B-R26BK700001-000"]["bid_type"] == "공사"
        assert items["G2B-R26BK700001-000"]["main_category"] == "기계설비"
        assert items["G2B-R26BK700001-000"]["agency_group"] == "경기도교육청"
        assert items["G2B-R26BD700001-000"]["bid_type"] == "물품"
        assert items["G2B-R26BD700001-000"]["main_category"] == "물품"
        assert items["G2B-R26BD700001-000"]["agency_group"] == "경기도·지자체"
        assert items["G2B-R26BS700001-000"]["bid_type"] == "용역"
        assert items["G2B-R26BS700001-000"]["agency_group"] == "기타 경기도 기관"
        # 취소공고 / 수의시담은 참여 불가로 표시된다.
        assert items["G2B-R26BK700002-000"]["is_cancelled"] == 1
        assert items["G2B-R26BK700002-000"]["is_participable"] == 0
        assert items["G2B-R26BK700002-000"]["bsis_status"] == BSIS_STATUS_NOT_APPLICABLE
        assert items["G2B-R26BK700003-000"]["is_participable"] == 0
        # 미확보 공고는 참고금액(추정가격+부가세)과 대기 상태를 갖는다.
        assert items["G2B-R26BK700002-000"]["bssamt_est"] > 0


def test_동기화_기초금액상세조회로_보완(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """목록·일괄 조회에 금액이 없어도 상세 조회로 기초금액을 채운다."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "fill.db"))
    monkeypatch.setenv("DATA_GO_KR_API_KEY", "test-key")
    web_app.init_db()
    constr = [_raw("R26BK700101", "교하중 화장실 개선 기계설비공사")]

    with patch("app.fetch_bid_window", side_effect=lambda bid_type, **_: constr if bid_type == "공사" else []), patch(
        "app.fetch_bsis_window", return_value={}
    ), patch(
        "app.fetch_bsis_detail",
        return_value={"bidNtceOrd": "000", "bssamt": "120000000", "npnInsrprm": "2000000"},
    ):
        result = web_app.sync_from_g2b(days=6, bid_types=["공사"])

    assert result["status"] == "ok"
    with TestClient(web_app.app) as client:
        item = client.get("/api/notices").json()["items"][0]
    assert item["bssamt"] == 120_000_000
    assert item["a_value"] == 2_000_000
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert item["bsis_attempts"] == 1
    assert len(item["options"]) == 3


def test_동기화_저장공고_미확보금액_재조회보완(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """이전 실행에서 금액이 비어 있던 저장 공고도 다음 동기화에서 자동 보완한다."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "refresh.db"))
    monkeypatch.setenv("DATA_GO_KR_API_KEY", "test-key")
    now_iso = "2026-12-12 10:00:00"
    with TestClient(web_app.app) as client:
        old = web_app.normalize_g2b_notice(
            item=_raw("R26BK700201", "지산초 후관 내진보강공사"),
            bssamt=0,
            a_val=0,
            my_city="파주시",
            neighbor_cities=["고양시"],
            updated_at=now_iso,
        )
        with web_app.db_session() as conn:
            web_app._upsert_notice(conn, old, now_iso)

        with patch("app.fetch_bid_window", return_value=[]), patch(
            "app.fetch_bsis_window", return_value={}
        ), patch(
            "app.fetch_bsis_detail",
            return_value={"bidNtceOrd": "000", "bssamt": "51272000"},
        ):
            result = web_app.sync_from_g2b(days=1, bid_types=["공사"])

        assert result["refresh"]["filled"] == 1
        item = client.get("/api/notices").json()["items"][0]
    assert item["bssamt"] == 51_272_000
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED


def test_필터API_구분공종세부업종기관_조합조회(client: TestClient) -> None:
    """구분·대분류·세부업종·기관 필터가 각각 동작한다."""
    now_iso = "2026-12-12 10:00:00"
    rows = [
        _raw("R26BK600001", "문산초 급식실 환기설비 기계설비공사", bssamt="90000000"),
        _raw("R26BK600002", "매탄고 냉난방 전기공사", bssamt="150000000"),
        _raw(
            "R26BK600003",
            "처인구 수목 유지관리공사",
            bid_type_instt="경기도 용인시",
            agency="경기도 용인시",
            region="경기도 용인시",
            bssamt="35000000",
        ),
        _raw(
            "R26BD600001",
            "노트북 30대 구입",
            bid_type_instt="경기도 파주시",
            agency="경기도 파주시",
            bssamt="60000000",
        ),
    ]
    types = {"공사": rows[:3], "물품": rows[3:], "용역": []}
    with web_app.db_session() as conn:
        for bid_type, items in types.items():
            for item in items:
                normalized = web_app.normalize_g2b_notice(
                    item=item,
                    bssamt=int(item["bssamt"]),
                    a_val=0,
                    my_city="파주시",
                    neighbor_cities=["고양시"],
                    updated_at=now_iso,
                    bid_type=bid_type,
                )
                web_app._upsert_notice(conn, normalized, now_iso)

    assert {i["bid_type"] for i in client.get("/api/notices?bid_type=물품").json()["items"]} == {"물품"}
    mech = client.get("/api/notices?main_category=기계설비").json()["items"]
    assert [i["bid_key"] for i in mech] == ["G2B-R26BK600001-000"]
    goe = client.get("/api/notices?agency_group=경기도교육청").json()["items"]
    assert len(goe) == 2
    sector = client.get("/api/notices?sector=급식·환기").json()["items"]
    assert [i["bid_key"] for i in sector] == ["G2B-R26BK600001-000"]
    missing = client.get("/api/notices?amount=missing&bid_type=공사").json()["items"]
    assert missing == []
    combinable = client.get(
        "/api/notices?bid_type=공사&agency_group=경기도·지자체&main_category=조경·기타"
    ).json()["items"]
    assert [i["bid_key"] for i in combinable] == ["G2B-R26BK600003-000"]


def test_메타API_필터선택지반환(client: TestClient) -> None:
    """메타 API는 구분·공종·기관·세부업종 선택지를 표준 순서로 돌려준다."""
    now_iso = "2026-12-12 10:00:00"
    normalized = web_app.normalize_g2b_notice(
        item=_raw("R26BK600101", "문산초 급식실 환기설비 기계설비공사", bssamt="90000000"),
        bssamt=90_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=[],
        updated_at=now_iso,
    )
    with web_app.db_session() as conn:
        web_app._upsert_notice(conn, normalized, now_iso)

    meta = client.get("/api/meta").json()
    assert meta["bid_type"][0]["value"] == "공사"
    assert any(row["value"] == "기계설비" for row in meta["main_category"])
    assert meta["agency_group"][0]["value"] == "경기도교육청"
    assert any(row["value"] == "급식·환기" for row in meta["sector"])


def test_내장UI_전공종타기관_필터포함(client: TestClient) -> None:
    """내장 HTML UI는 구분·공종·기관 필터와 참여불가 표시를 제공한다."""
    html = client.get("/").text
    for marker in ('id="f-type"', 'id="f-category"', 'id="f-sector"', 'id="f-agency"', "수의시담", "취소공고"):
        assert marker in html


def test_동기화_인증오류는_400반환(client: TestClient) -> None:
    """인증키 오류는 400으로 안내한다."""
    with patch("app.sync_from_g2b", side_effect=G2BApiError("인증키 만료", is_auth_error=True)):
        res = client.post("/api/sync?days=1")
    assert res.status_code == 400
    assert "인증키" in res.json()["detail"]


def test_수동등록_구분공종지정_저장(client: TestClient) -> None:
    """수동 등록에서 업무구분·공종을 지정하면 그대로 저장된다."""
    res = client.post(
        "/api/notices",
        json={
            "source_system": "S2B",
            "bid_no": "2026-PAJU-09",
            "title": "파주초 기계설비 보수",
            "agency": "파주교육지원청",
            "region": "경기도 파주시",
            "bid_type": "용역",
            "main_category": "용역",
            "bssamt": 30_000_000,
            "lwlt_rate": 88.0,
        },
    )
    assert res.status_code == 200
    item = client.get("/api/notices?bid_type=용역").json()["items"][0]
    assert item["main_category"] == "용역"
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert item["bssamt_est"] == 0
    assert item["is_participable"] == 1
    assert item["options"]
