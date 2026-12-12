"""경기도 전 기관·전 공종(공사·물품·용역) 확장에 대한 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import notify_telegram as notifier
from bid_core import (
    AGENCY_GROUP_GOE,
    AGENCY_GROUP_LOCAL,
    AGENCY_GROUP_OTHER,
    BID_TYPE_CNSTWK,
    BID_TYPE_SERVC,
    BID_TYPE_THNG,
    G2BApiError,
    MAIN_CATEGORY_CIVIL,
    MAIN_CATEGORY_COMM,
    MAIN_CATEGORY_ELEC,
    MAIN_CATEGORY_FIRE,
    MAIN_CATEGORY_GOODS,
    MAIN_CATEGORY_LAND,
    MAIN_CATEGORY_MECH,
    MAIN_CATEGORY_SERVC,
    classify_agency_group,
    classify_main_category,
    classify_sector,
    default_lwlt_for,
    fetch_bid_window,
    is_gyeonggi_bid,
    normalize_g2b_notice,
)
from fetch_bids import collect_and_save, migrate_schema, summarize_items


def make_g2b(
    ntce_no: str,
    title: str,
    agency: str = "경기도파주교육지원청",
    region: str = "경기도",
    close_dt: str = "2099-12-31 10:00:00",
    bssamt: str = "100000000",
    notice_instt: str = "경기도교육청",
    lwlt: str = "",
) -> dict[str, Any]:
    """정규화 입력용 나라장터 원본 공고를 만든다."""
    item = {
        "bidNtceNo": ntce_no,
        "bidNtceOrd": "000",
        "bidNtceNm": title,
        "ntceInsttNm": notice_instt,
        "dminsttNm": agency,
        "prtcptLmtRgnNm": region,
        "bidClseDt": close_dt,
        "bssamt": bssamt,
        "bidPrceCalclAYnAmt": "1000000",
        "bidNtceDtlUrl": f"https://www.g2b.go.kr/link/{ntce_no}",    }
    if lwlt:
        item["sucsfbidLwltRate"] = lwlt
    return item


def test_기관구분_교육청지자체공공기관_정확히분류() -> None:
    """교육청·지자체·경기도 공공기관·타 시도를 기관구분으로 나눈다."""
    assert classify_agency_group("경기도교육청 경기도파주교육지원청") == AGENCY_GROUP_GOE
    assert classify_agency_group("파주교육지원청") == AGENCY_GROUP_GOE
    assert classify_agency_group("동두천양주교육청") == AGENCY_GROUP_GOE
    assert classify_agency_group("경기도청") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도 파주시청") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도수원시청") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도 고양시") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도 수원시 영통구") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기도 소방재난본부") == AGENCY_GROUP_LOCAL
    assert classify_agency_group("경기주택도시공사") == AGENCY_GROUP_OTHER
    assert classify_agency_group("경기도경제과학진흥원") == AGENCY_GROUP_OTHER
    assert classify_agency_group("재단법인성남시청소년청년재단") == AGENCY_GROUP_OTHER
    assert classify_agency_group("경기도 수원시시설관리공단") == AGENCY_GROUP_OTHER
    assert classify_agency_group("서울특별시교육청") == ""
    assert classify_agency_group("부산광역시 사하구청") == ""


def test_경기도공고판별_타기관포함_타시도제외() -> None:
    """경기도 기관·경기도 제한 공고는 포함하고, 타 시도 기관 공고는 제외한다."""
    assert is_gyeonggi_bid(make_g2b("R26BK000001", "기계설비공사"))
    assert is_gyeonggi_bid(
        make_g2b("R26BK000002", "도로포장공사", agency="경기도 파주시청", notice_instt="경기도 파주시청")
    )
    assert is_gyeonggi_bid(
        make_g2b(
            "R26BK000003",
            "사무용 가구 구입",
            agency="경기주택도시공사",
            notice_instt="경기주택도시공사",
            region="전국",
        )
    )
    assert is_gyeonggi_bid(
        make_g2b("R26BK000004", "청사 청소 용역", agency="조달청", notice_instt="조달청", region="경기도 수원시")
    )
    assert not is_gyeonggi_bid(
        make_g2b(
            "R26BK000005",
            "기계설비공사",
            agency="서울특별시강서양천교육지원청",
            notice_instt="서울특별시교육청",
            region="서울특별시",
        )
    )
    assert not is_gyeonggi_bid(
        make_g2b("R26BK000006", "도로공사", agency="부산광역시", notice_instt="부산광역시", region="전국")
    )


def test_대분류분류_전공종_공사물품용역() -> None:
    """공사 공고명을 기계설비·전기·통신·소방·건축·조경으로, 물품·용역은 구분대로 분류한다."""
    assert classify_main_category("급식실 환기설비 개선 기계설비공사") == MAIN_CATEGORY_MECH
    assert classify_main_category("매탄고 냉난방 전기공사") == MAIN_CATEGORY_ELEC
    assert classify_main_category("교실 LED 조명 교체공사") == MAIN_CATEGORY_ELEC
    assert classify_main_category("학교 정보통신공사") == MAIN_CATEGORY_COMM
    assert classify_main_category("CCTV 설치 및 방송설비 공사") == MAIN_CATEGORY_COMM
    assert classify_main_category("노후 소방설비 보수공사") == MAIN_CATEGORY_FIRE
    assert classify_main_category("본관동 증축공사") == MAIN_CATEGORY_CIVIL
    assert classify_main_category("운동장 조경공사") == MAIN_CATEGORY_LAND
    assert classify_main_category("노트북 30대 구입", bid_type=BID_TYPE_THNG) == MAIN_CATEGORY_GOODS
    assert classify_main_category("청사 청소 용역", bid_type=BID_TYPE_SERVC) == MAIN_CATEGORY_SERVC
    # 공사인데 어떤 키워드에도 걸리지 않으면 조경·기타로 둔다.
    assert classify_main_category("기타 사업") == MAIN_CATEGORY_LAND


def test_세부공종_대분류별_라벨반환() -> None:
    """대분류별 세부 공종 라벨이 표시·필터용으로 채워진다."""
    assert classify_sector("냉난방개선 기계설비공사", MAIN_CATEGORY_MECH) == "냉난방·공조"
    assert classify_sector("수배전설비 교체공사", MAIN_CATEGORY_ELEC) == "수배전·전력"
    assert classify_sector("CCTV 설치공사", MAIN_CATEGORY_COMM) == "방송·CCTV"
    assert classify_sector("스프링클러 배관 교체", MAIN_CATEGORY_FIRE) == "소방시설"
    assert classify_sector("교량 보수공사", MAIN_CATEGORY_CIVIL) == "토목·도로"
    assert classify_sector("수목 전정공사", MAIN_CATEGORY_LAND) == "조경"
    assert classify_sector("노트북 30대 구입", MAIN_CATEGORY_GOODS) == "컴퓨터·전산"
    assert classify_sector("청사 청소 용역", MAIN_CATEGORY_SERVC) == "청소·미화"
    assert classify_sector("일반 물품 구입", MAIN_CATEGORY_GOODS) == "기타물품"


def test_낙찰하한율_물품용역_소액일반구분() -> None:
    """물품·용역은 고시금액(2.3억) 기준으로 소액 90%·일반 88% 참고값을 쓴다."""
    assert default_lwlt_for(100_000_000, BID_TYPE_THNG) == 90.0
    assert default_lwlt_for(300_000_000, BID_TYPE_THNG) == 88.0
    assert default_lwlt_for(100_000_000, BID_TYPE_SERVC) == 90.0
    assert default_lwlt_for(300_000_000, BID_TYPE_SERVC) == 88.0
    assert default_lwlt_for(500_000_000, BID_TYPE_CNSTWK) == 89.745


def test_물품공고정규화_구분공종기관구분_필드부여() -> None:
    """물품 공고도 bid_type·main_category·agency_group이 채워지고 하한율이 계산된다."""
    raw = make_g2b(
        "R26BD000001",
        "노트북 30대 및 주변기기 구입",
        agency="경기도파주교육지원청",
        bssamt="80000000",
    )
    norm = normalize_g2b_notice(
        item=raw,
        bssamt=80_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=["고양시"],
        updated_at="2026-12-12 10:00 KST",
        bid_type=BID_TYPE_THNG,
    )
    assert norm is not None
    assert norm["bid_type"] == BID_TYPE_THNG
    assert norm["main_category"] == MAIN_CATEGORY_GOODS
    assert norm["sector_tag"] == "컴퓨터·전산"
    assert norm["agency_group"] == AGENCY_GROUP_GOE
    assert norm["lwlt_rate"] == 90.0
    assert len(norm["options"]) == 3


def test_공고문하한율있으면_우선존중() -> None:
    """공고문 sucsfbidLwltRate가 있으면 물품·용역 기본값 대신 그 값을 쓴다."""
    raw = make_g2b("R26BD000002", "실습기자재 구입", bssamt="50000000", lwlt="88.000")
    norm = normalize_g2b_notice(
        item=raw,
        bssamt=50_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=[],
        updated_at="2026-12-12 10:00 KST",
        bid_type=BID_TYPE_THNG,
    )
    assert norm is not None
    assert norm["lwlt_rate"] == 88.0


def _json_response(body: dict[str, Any]) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.text = json.dumps(body, ensure_ascii=False)
    resp.json.return_value = body
    return resp


def test_업무구분별_오퍼레이션호출() -> None:
    """공사·물품·용역 수집이 각각 알맞은 오퍼레이션 URL로 호출된다."""
    from datetime import datetime, timedelta

    from bid_core import KST

    session = MagicMock()
    session.get.return_value = _json_response(
        {"response": {"header": {"resultCode": "00"}, "body": {"totalCount": 1, "items": {"item": {"bidNtceNo": "X"}}}}}
    )
    now = datetime.now(KST)
    seen: list[str] = []
    for bid_type in (BID_TYPE_CNSTWK, BID_TYPE_THNG, BID_TYPE_SERVC):
        session.get.reset_mock()
        fetch_bid_window(
            session=session,
            api_key="k",
            start_dt=now - timedelta(days=1),
            end_dt=now,
            logger=notifier.logger,
            bid_type=bid_type,
        )
        seen.append(session.get.call_args.args[0].rsplit("/", 1)[-1])
    assert seen == [
        "getBidPblancListInfoCnstwk02",
        "getBidPblancListInfoThng02",
        "getBidPblancListInfoServc02",
    ]


def test_수집기_세구분동시적재_구분별집계(tmp_path: Path) -> None:
    """공사·물품·용역을 함께 모아 경기도 공고만 남기고 구분·공종·기관 통계를 남긴다."""
    target = tmp_path / "data.json"
    constr = [
        make_g2b("R26BK000101", "문산초 급식실 환기설비 기계설비공사"),
        make_g2b(
            "R26BK000102",
            "서울 학교 증축공사",
            agency="서울특별시교육청",
            notice_instt="서울특별시교육청",
            region="서울특별시",
        ),
    ]
    goods = [make_g2b("R26BD000101", "노트북 30대 구입", bssamt="60000000")]
    servc = [make_g2b("R26BS000101", "청사 청소 용역", agency="경기도 파주시청", notice_instt="경기도 파주시청")]

    with patch("fetch_bids.fetch_cnstwk_window", return_value=constr), patch(
        "fetch_bids.fetch_thng_window", return_value=goods
    ), patch("fetch_bids.fetch_servc_window", return_value=servc), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = collect_and_save(
            api_key="test-key", data_path=target, sync_days=6, bid_types=["공사", "물품", "용역"]
        )

    assert payload["bid_types"] == ["공사", "물품", "용역"]
    assert payload["fetched_raw"] == 4
    assert payload["matched_now"] == 3
    assert payload["stats"]["by_type"] == {"공사": 1, "물품": 1, "용역": 1}
    assert payload["stats"]["by_main_category"].get("기계설비") == 1
    assert payload["stats"]["by_main_category"].get("물품") == 1
    assert payload["stats"]["by_main_category"].get("용역") == 1
    assert payload["stats"]["by_agency_group"].get("경기도교육청") == 2
    assert payload["stats"]["by_agency_group"].get("경기도·지자체") == 1
    items = {item["bid_key"]: item for item in payload["items"]}
    assert items["G2B-R26BD000101-000"]["bid_type"] == "물품"
    assert items["G2B-R26BS000101-000"]["agency_group"] == "경기도·지자체"


def test_수집기_한구분오류_다른구분계속(tmp_path: Path) -> None:
    """물품 오퍼레이션이 실패해도 공사·용역 수집은 이어지고 오류가 payload에 남는다."""
    target = tmp_path / "data.json"
    constr = [make_g2b("R26BK000201", "냉난방 기계설비공사")]

    with patch("fetch_bids.fetch_cnstwk_window", return_value=constr), patch(
        "fetch_bids.fetch_thng_window", side_effect=G2BApiError("오퍼레이션 미지원")
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = collect_and_save(api_key="k", data_path=target, sync_days=6)

    assert payload["stats"]["by_type"].get("공사") == 1
    assert "물품" in payload["type_errors"]
    assert "오퍼레이션 미지원" in payload["type_errors"]["물품"]


def test_수집기_인증오류는_전체중단(tmp_path: Path) -> None:
    """인증키 오류는 다른 구분을 시도하지 않고 즉시 예외로 올린다."""
    with patch(
        "fetch_bids.fetch_cnstwk_window",
        side_effect=G2BApiError("인증키 만료", is_auth_error=True),
    ), patch("fetch_bids.fetch_thng_window", return_value=[]), patch(
        "fetch_bids.fetch_servc_window", return_value=[]
    ), patch("fetch_bids.fetch_bsis_window", return_value={}):
        with pytest.raises(G2BApiError):
            collect_and_save(api_key="bad", data_path=tmp_path / "data.json", sync_days=6)


def test_구데이터_백필_구분공종기관구분보완(tmp_path: Path) -> None:
    """기존 data.json(구 스키마)도 수집 시 bid_type·main_category·agency_group이 채워진다."""
    target = tmp_path / "data.json"
    legacy = {
        "updated_at": "2026-12-01 10:00 KST",
        "my_city": "파주시",
        "neighbor_cities": ["고양시", "김포시"],
        "items": [
            {
                "source_system": "G2B",
                "bid_key": "G2B-LEGACY-000",
                "title": "교하중 화장실 개선 기계설비공사",
                "agency": "경찰청",
                "region": "경기도",
                "close_dt": "2099-12-31 10:00:00",
                "bssamt": 100_000_000,
                "lwlt_rate": 89.745,
                "priority": 1,
                "priority_label": "1순위",
                "sector_tag": "위생·배관·보일러",
                "detail_url": "",
                "options": [],
            }
        ],
    }
    target.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    with patch("fetch_bids.fetch_cnstwk_window", return_value=[]), patch(
        "fetch_bids.fetch_thng_window", return_value=[]
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = collect_and_save(api_key="k", data_path=target, sync_days=6, force_write=True)

    item = payload["items"][0]
    assert item["bid_type"] == "공사"
    assert item["main_category"] == MAIN_CATEGORY_MECH
    assert item["agency_group"] == "기타 경기도 기관"


def test_스키마보완_API호출없이_기존데이터갱신(tmp_path: Path) -> None:
    """--migrate-only는 API 없이 기존 공고에 구분·업종·기관구분과 통계를 더하고 updated_at을 보존한다."""
    target = tmp_path / "data.json"
    legacy = {
        "updated_at": "2026-12-12 03:45 KST",
        "my_city": "파주시",
        "neighbor_cities": ["고양시", "김포시"],
        "items": [
            {
                "bid_key": "G2B-OLD-000",
                "title": "교하중 화장실 개선 기계설비공사",
                "agency": "경기도교육청 경기도파주교육지원청",
                "region": "경기도",
                "close_dt": "2099-12-31 10:00:00",
                "bssamt": 100_000_000,
                "priority": 1,
                "priority_label": "1순위",
                "detail_url": "",
                "options": [],
            }
        ],
    }
    target.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    payload = migrate_schema(data_path=target, force_write=True)

    assert payload["updated_at"] == "2026-12-12 03:45 KST"
    assert payload["scope"] == "gyeonggi"
    assert payload["stats"]["by_type"] == {"공사": 1}
    assert payload["stats"]["by_agency_group"] == {"경기도교육청": 1}
    item = payload["items"][0]
    assert item["bid_type"] == "공사"
    assert item["main_category"] == MAIN_CATEGORY_MECH
    assert item["agency_group"] == AGENCY_GROUP_GOE
    assert target.with_suffix(".js").read_text(encoding="utf-8").startswith("window.__GOE_BID_DATA__ = ")


def test_수집기_기초금액일괄보완_적용(tmp_path: Path) -> None:
    """기초금액 일괄 조회 결과가 금액이 비어 있는 공고에 채워진다."""
    target = tmp_path / "data.json"
    raw = make_g2b("R26BK000401", "냉난방 기계설비공사", bssamt="0")
    raw["bidPrceCalclAYnAmt"] = "0"

    with patch("fetch_bids.fetch_cnstwk_window", return_value=[raw]), patch(
        "fetch_bids.fetch_thng_window", return_value=[]
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={"R26BK000401-000": (90_000_000, 3_000_000)}
    ):
        payload = collect_and_save(api_key="k", data_path=target, sync_days=6)

    item = payload["items"][0]
    assert item["bssamt"] == 90_000_000
    assert item["a_value"] == 3_000_000
    assert item["options"] and item["options"][1]["price"] > 0


def test_기초금액일괄조회_기간조회로_호출() -> None:
    """기초금액 일괄 조회는 조회구분 1(등록일시)·기간으로 호출한다."""
    from datetime import datetime, timedelta

    from bid_core import KST, fetch_bsis_window

    session = MagicMock()
    session.get.return_value = _json_response(
        {
            "response": {
                "header": {"resultCode": "00"},
                "body": {
                    "totalCount": 1,
                    "items": {
                        "item": {
                            "bidNtceNo": "R26BK1",
                            "bidNtceOrd": "000",
                            "bssamt": "100000000",
                            "npnInsrprm": "2000000",
                            "sftyMngcst": "1000000",
                        }
                    },
                },
            }
        }
    )
    now = datetime.now(KST)
    amounts = fetch_bsis_window(
        session=session,
        api_key="k",
        start_dt=now - timedelta(days=1),
        end_dt=now,
        logger=notifier.logger,
        bid_type=BID_TYPE_CNSTWK,
    )
    url = session.get.call_args.args[0]
    params = session.get.call_args.kwargs["params"]
    assert url.endswith("getBidPblancListInfoCnstwkBsisAmount02")
    assert params["inqryDiv"] == "1"
    assert params["inqryBgnDt"] and params["inqryEndDt"]
    assert amounts == {"R26BK1-000": (100_000_000, 3_000_000)}


def test_알림메시지_구분공종기관구분표시() -> None:
    """텔레그램 메시지에 [구분 · 공종]과 기관구분이 표시된다."""
    item = {
        "bid_key": "G2B-R26BD1-000",
        "title": "노트북 30대 구입",
        "agency": "경기도파주교육지원청",
        "region": "경기도",
        "bid_type": "물품",
        "main_category": "물품",
        "sector_tag": "컴퓨터·전산",
        "agency_group": "경기도교육청",
        "close_dt": "2099-12-31 10:00:00",
        "bssamt": 60_000_000,
        "options": [{"label": "표준안", "rate": 100.05, "price": 56_000_000}],
    }
    text = notifier.build_message(item)
    assert "[물품 · 컴퓨터·전산]" in text
    assert "기관구분: 경기도교육청" in text


def test_알림요약_공종기관별_집계표시() -> None:
    """넘친 신규 공고 요약에 공종별·기관별 건수가 함께 표시된다."""
    def mk(key: str, bid_type: str, category: str, group: str) -> dict[str, Any]:
        return {
            "bid_key": key,
            "title": f"{category} 공고 {key}",
            "agency": "경기도 파주시청",
            "bid_type": bid_type,
            "main_category": category,
            "agency_group": group,
            "bssamt": 50_000_000,
        }

    items = [
        mk("A", "공사", "전기", "경기도교육청"),
        mk("B", "공사", "전기", "경기도교육청"),
        mk("C", "물품", "물품", "경기도·지자체"),
        mk("D", "용역", "용역", "기타 경기도 기관"),
    ]
    text = notifier.build_summary_message(items, total_new=14)
    assert "공종별: 전기 2 · 물품 1 · 용역 1" in text
    assert "기관별: 경기도교육청 2 · 경기도·지자체 1 · 기타 경기도 기관 1" in text


def test_요약통계_순서고정() -> None:
    """구분·공종·기관 통계는 화면 필터와 같은 순서로 정렬된다."""
    stats = summarize_items(
        [
            {"bid_type": "용역", "main_category": "용역", "agency_group": "기타 경기도 기관"},
            {"bid_type": "공사", "main_category": "전기", "agency_group": "경기도교육청"},
        ]
    )
    assert list(stats["by_main_category"]) == ["전기", "용역"]
    assert list(stats["by_agency_group"]) == ["경기도교육청", "기타 경기도 기관"]


def test_수집후_알림dryrun_전공종메시지(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """수집한 공사·물품·용역 공고가 텔레그램 dry-run 메시지까지 이어지는지 확인한다."""
    data_path = tmp_path / "data.json"
    constr = [make_g2b("R26BK000301", "급식실 환기설비 기계설비공사")]
    goods = [make_g2b("R26BD000301", "노트북 30대 구입", bssamt="60000000")]
    servc = [make_g2b("R26BS000301", "청사 청소 용역", agency="경기도 파주시청", notice_instt="경기도 파주시청")]

    with patch("fetch_bids.fetch_cnstwk_window", return_value=constr), patch(
        "fetch_bids.fetch_thng_window", return_value=goods
    ), patch("fetch_bids.fetch_servc_window", return_value=servc), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        collect_and_save(api_key="k", data_path=data_path, sync_days=6)

    monkeypatch.setattr(notifier, "DATA_PATH", data_path)
    monkeypatch.setattr(notifier, "NOTIFIED_PATH", tmp_path / "notified_ids.json")
    monkeypatch.setattr(notifier, "load_head_payload", lambda *a, **k: None)
    monkeypatch.setattr(notifier, "load_notified_ids", lambda *a, **k: set())

    result = notifier.notify(dry_run=True)
    assert result["reason"] == "dry_run"
    out = capsys.readouterr().out
    assert "[공사 · 기계설비]" in out
    assert "[물품 · 컴퓨터·전산]" in out
    assert "[용역 · 청소·미화]" in out
    assert "기관구분: 경기도교육청" in out
    assert "기관구분: 경기도·지자체" in out
    assert out.count("새 입찰공고") == 3
