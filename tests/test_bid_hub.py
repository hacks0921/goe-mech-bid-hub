"""경기도교육청 기계설비 입찰 비서 핵심 비즈니스 로직 및 웹 API 단위 테스트."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app as web_app
from bid_core import (
    A_VALUE_FIELDS,
    G2BApiError,
    KST,
    LWLT_10_TO_50EOK,
    LWLT_50_TO_100EOK,
    LWLT_100_TO_300EOK,
    LWLT_UNDER_10EOK,
    calc_bid_options,
    classify_contract_method,
    classify_mech_sector,
    classify_priority,
    configure_logger,
    default_lwlt,
    enrich_bsis_amount,
    extract_g2b_items,
    is_goe_mech,
    is_notice_closed,
    normalize_g2b_notice,
    notice_sort_key,
    request_g2b_json,
    small_bid_limit_for,
)
from fetch_bids import collect_and_save, write_lightweight_bundles


def test_공고필터링_경기도교육청기계설비공고_매칭성공() -> None:
    """경기도교육청 산하 기관의 기계설비 공고는 필터를 통과해야 한다."""
    sample = {
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": "경기도파주교육지원청",
        "bidNtceNm": "문산초 급식실 환기설비 개선 기계설비공사",
    }
    assert is_goe_mech(sample) is True


def test_공고필터링_타공종단독전기공사_매칭제외() -> None:
    """기계설비 키워드가 없는 단독 전기공사나 타 시도 교육청 공고는 제외되어야 한다."""
    elec_only = {
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": "경기도수원교육지원청",
        "bidNtceNm": "매탄고 냉난방 전기공사",
    }
    other_office = {
        "ntceInsttNm": "서울특별시교육청",
        "dminsttNm": "서울특별시강서양천교육지원청",
        "bidNtceNm": "등촌중 기계설비공사",
    }
    assert is_goe_mech(elec_only) is False
    assert is_goe_mech(other_office) is False


def test_공고필터링_복합공종기계설비포함_매칭유지() -> None:
    """제외 키워드(철거 등)가 함께 있어도 기계설비 또는 가스배관이 명시되면 유지해야 한다."""
    mixed = {
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": "경기도고양교육지원청",
        "bidNtceNm": "일산중 보일러 철거 및 기계설비공사",
    }
    assert is_goe_mech(mixed) is True


def test_우선순위분류_관내소액공고_1순위반환() -> None:
    """2.2억 이하이면서 관내 시·군이 포함된 공고는 1순위로 분류되어야 한다."""
    prio, label = classify_priority(
        bssamt=150_000_000,
        region="경기도 파주시",
        agency="경기도파주교육지원청",
        title="교하초 기계설비공사",
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
    )
    assert prio == 1
    assert "1순위" in label


def test_우선순위분류_인접시군및도내소액_2순위반환() -> None:
    """2.2억 이하 인접 시·군 및 기타 도내 시·군 공고는 각각 2순위로 분류되어야 한다."""
    p_neighbor, lbl_neighbor = classify_priority(
        bssamt=180_000_000,
        region="경기도",
        agency="경기도고양교육지원청",
        title="백석고 냉난방공사",
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
    )
    p_prov, lbl_prov = classify_priority(
        bssamt=95_000_000,
        region="경기도",
        agency="경기도시흥교육지원청",
        title="배곧초 기계설비공사",
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
    )
    assert p_neighbor == 2 and "인접" in lbl_neighbor
    assert p_prov == 2 and "도내" in lbl_prov


def test_우선순위분류_2억2천초과대형공고_3순위반환() -> None:
    """기초금액이 2.2억 원을 초과하는 공고는 관내라도 3순위로 분류되어야 한다."""
    prio, label = classify_priority(
        bssamt=350_000_000,
        region="경기도 파주시",
        agency="경기도파주교육지원청",
        title="운정고 전면개선 기계설비공사",
        my_city="파주시",
    )
    assert prio == 3
    assert "3순위" in label


def test_낙찰하한율_추정가격구간별_정확한하한율반환() -> None:
    """추정가격 규모(10억 미만 / 10~50억 / 50~100억 / 100억 이상)별 낙찰하한율이 정확해야 한다."""
    assert default_lwlt(500_000_000) == LWLT_UNDER_10EOK
    assert default_lwlt(1_500_000_000) == LWLT_10_TO_50EOK
    assert default_lwlt(6_000_000_000) == LWLT_50_TO_100EOK
    assert default_lwlt(12_000_000_000) == LWLT_100_TO_300EOK


def test_낙찰하한율_2026개정_구간경계값정확() -> None:
    """2026 개정 기준 구간 경계(10억·50억·100억)에서 상위 구간이 적용되어야 한다."""
    assert (LWLT_UNDER_10EOK, LWLT_10_TO_50EOK, LWLT_50_TO_100EOK, LWLT_100_TO_300EOK) == (
        89.745, 88.745, 87.495, 81.995,
    )
    assert default_lwlt(999_999_999) == 89.745
    assert default_lwlt(1_000_000_000) == 88.745
    assert default_lwlt(4_999_999_999) == 88.745
    assert default_lwlt(5_000_000_000) == 87.495
    assert default_lwlt(9_999_999_999) == 87.495
    assert default_lwlt(10_000_000_000) == 81.995
    assert default_lwlt(0) == 89.745


def test_투찰가계산_기초금액과A값반영_3가지옵션산출() -> None:
    """기초금액과 A값, 낙찰하한율을 대입했을 때 보수·표준·상단 3개 투찰가가 정확히 계산되어야 한다."""
    options = calc_bid_options(bssamt=142_653_000, a_value=5_939_667, lwlt_rate=89.745)
    assert len(options) == 3
    assert [opt["label"] for opt in options] == ["보수안", "표준안", "상단안"]
    assert options[0]["price"] == 128_184_964
    assert options[1]["price"] == 128_697_060
    assert options[2]["price"] == 129_209_155
    assert calc_bid_options(bssamt=0, a_value=0, lwlt_rate=89.745) == []


def test_아이템정규화_중첩딕셔너리응답_리스트변환성공() -> None:
    """G2B API가 단일 건일 때 {'items': {'item': {...}}} 형태로 반환해도 정상 파싱되어야 한다."""
    single_nested = {"items": {"item": {"bssamt": "100000000", "npnInsrprm": "1500000"}}}
    multi_nested = {"items": {"item": [{"bssamt": "100"}, {"bssamt": "200"}]}}
    empty_body = {"items": ""}

    res_single = extract_g2b_items(single_nested)
    res_multi = extract_g2b_items(multi_nested)
    assert len(res_single) == 1
    assert res_single[0]["bssamt"] == "100000000"
    assert len(res_multi) == 2
    assert extract_g2b_items(empty_body) == []


def test_기초금액보완_단일아이템중첩응답_기초금액및A값합산반영() -> None:
    """기초금액 상세 API가 중첩 dict를 반환할 때도 해당 차수의 기초금액과 7대 A값을 정확히 합산해야 한다."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = '{"response":{"header":{"resultCode":"00"},"body":{}}}'
    mock_resp.json.return_value = {
        "response": {
            "header": {"resultCode": "00"},
            "body": {
                "items": {
                    "item": {
                        "bidNtceOrd": "001",
                        "bssamt": "120,000,000",
                        "npnInsrprm": "1,000,000",
                        "mrfnHealthInsrprm": "800,000",
                        "odsnLngtrmrcprInsrprm": "100,000",
                        "rtrfundNon": "500,000",
                        "sftyMngcst": "1,200,000",
                        "sftyChckMngcst": "0",
                        "qltyMngcst": "400,000",
                    }
                }
            },
        }
    }
    mock_session = MagicMock()
    mock_session.get.return_value = mock_resp

    bssamt, a_val = enrich_bsis_amount(
        session=mock_session,
        api_key="dummy-key",
        ntce_no="R26BK00000001",
        ntce_ord="001",
        bssamt=0,
        a_val=0,
        logger=configure_logger("test_bsis"),
    )
    assert bssamt == 120_000_000
    assert a_val == 4_000_000


def test_인증오류감지_만료된인증키XML응답_G2BApiError발생() -> None:
    """공공데이터포털이 XML 인증 만료 응답을 반환하면 즉시 G2BApiError(is_auth_error=True)를 발생시켜야 한다."""
    xml_error = """<OpenAPI_ServiceResponse>
        <cmmMsgHeader>
            <errMsg>SERVICE ERROR</errMsg>
            <returnAuthMsg>DEADLINE_HAS_EXPIRED_ERROR</returnAuthMsg>
            <returnReasonCode>31</returnReasonCode>
        </cmmMsgHeader>
    </OpenAPI_ServiceResponse>"""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.text = xml_error
    mock_session = MagicMock()
    mock_session.get.return_value = mock_resp

    with pytest.raises(G2BApiError) as exc_info:
        request_g2b_json(
            session=mock_session,
            url="https://apis.data.go.kr/test",
            params={},
            timeout_sec=5,
            logger=configure_logger("test_auth"),
        )
    assert exc_info.value.is_auth_error is True
    assert "만료" in str(exc_info.value)
    assert mock_session.get.call_count == 1


def test_마감판별및정렬_마감공고와진행공고혼재_진행공고상단배치() -> None:
    """마감일시가 지난 공고는 마감으로 판별되고 정렬 시 진행 중 공고보다 아래에 배치되어야 한다."""
    ref_now = datetime(2026, 11, 30, 22, 0, 0, tzinfo=KST)
    closed_notice = {"bid_key": "G2B-1", "priority": 1, "close_dt": "2026-11-26 10:00:00"}
    open_notice = {"bid_key": "G2B-2", "priority": 2, "close_dt": "2026-12-03 10:00:00"}

    assert is_notice_closed(closed_notice["close_dt"], now_kst=ref_now) is True
    assert is_notice_closed(open_notice["close_dt"], now_kst=ref_now) is False

    sorted_items = sorted([closed_notice, open_notice], key=lambda x: notice_sort_key(x, now_kst=ref_now))
    assert sorted_items[0]["bid_key"] == "G2B-2"
    assert sorted_items[1]["bid_key"] == "G2B-1"


def test_수집기저장_공고변동없음_파일재작성생략(tmp_path: Path) -> None:
    """동일한 공고 목록이 재수집되어 실질적 변동이 없을 경우 기존 파일 타임스탬프를 보존해야 한다."""
    target_json = tmp_path / "data.json"
    fake_raw = [
        {
            "bidNtceNo": "R26BK99999999",
            "bidNtceOrd": "000",
            "ntceInsttNm": "경기도교육청",
            "dminsttNm": "경기도파주교육지원청",
            "bidNtceNm": "한빛초 냉난방 기계설비공사",
            "prtcptLmtRgnNm": "경기도 파주시",
            "bidClseDt": "2099-12-31 10:00:00",
            "bssamt": "100000000",
            "presmptPrce": "90909090",
            "bidPrceCalclAYnAmt": "3000000",
            "sucsfbidLwltRate": "89.745",
            "bidNtceDtlUrl": "https://www.g2b.go.kr/test",
        }
    ]

    with patch("fetch_bids.fetch_cnstwk_window", side_effect=[fake_raw, []]), patch("fetch_bids.fetch_bsis_window", return_value={}):
        first_payload = collect_and_save(api_key="test-key", data_path=target_json, sync_days=6, bid_types=["공사"])
    first_mtime = target_json.stat().st_mtime_ns

    with patch("fetch_bids.fetch_cnstwk_window", side_effect=[fake_raw, []]), patch("fetch_bids.fetch_bsis_window", return_value={}):
        second_payload = collect_and_save(api_key="test-key", data_path=target_json, sync_days=6, bid_types=["공사"])
    second_mtime = target_json.stat().st_mtime_ns

    assert first_payload["total"] == 1
    assert second_payload == first_payload
    assert first_mtime == second_mtime
    js_bundle = target_json.with_suffix(".js")
    assert js_bundle.exists()
    assert js_bundle.read_text(encoding="utf-8").startswith("window.__GOE_BID_DATA__ = ")


def test_웹API_수동공고등록조회및상태변경_정상동작(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FastAPI 서버에서 공고 수동 등록, 진행중 필터 조회, 상태/메모 패치가 정상 동작해야 한다."""
    db_file = tmp_path / "test_web.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.setenv("MY_CITY", "파주시")

    with TestClient(web_app.app) as client:
        res_create = client.post(
            "/api/notices",
            json={
                "source_system": "S2B",
                "bid_no": "2026-PAJU-01",
                "title": "파주초 급식실 기계설비 소액수의",
                "agency": "파주교육지원청",
                "region": "경기도 파주시",
                "close_dt": "2099-12-20 10:00",
                "bssamt": 85_000_000,
                "a_value": 2_500_000,
                "lwlt_rate": 89.745,
                "detail_url": "https://www.s2b.kr/",
                "memo": "현장설명회 없음",
            },
        )
        assert res_create.status_code == 200
        assert res_create.json()["bid_key"] == "S2B-2026-PAJU-01"

        res_list = client.get("/api/notices?include_closed=false")
        assert res_list.status_code == 200
        body: dict[str, Any] = res_list.json()
        assert body["total"] == 1
        notice = body["items"][0]
        assert notice["priority"] == 1
        assert len(notice["options"]) == 3

        res_patch = client.patch(
            f"/api/notices/{notice['id']}",
            json={"bid_status": "BIDDED", "memo": "표준안으로 투찰 완료"},
        )
        assert res_patch.status_code == 200

        res_bidded = client.get("/api/notices?bid_status=BIDDED")
        assert res_bidded.json()["items"][0]["memo"] == "표준안으로 투찰 완료"


def test_웹API_악성자바스크립트URL등록_유효성검증차단(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """원문 링크에 javascript: 스킴을 입력하면 422 유효성 검증 에러로 차단되어야 한다."""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "xss_test.db"))
    with TestClient(web_app.app) as client:
        res = client.post(
            "/api/notices",
            json={
                "source_system": "S2B",
                "bid_no": "XSS-01",
                "title": "악성 링크 테스트 공고",
                "agency": "파주교육지원청",
                "bssamt": 50_000_000,
                "detail_url": "javascript:alert(1)",
            },
        )
        assert res.status_code == 422


def test_세부업종분류_공고명키워드별_정확한공종태그반환() -> None:
    """인포21C 스타일 세부 공종 필터링을 위해 공고명별 업종 태그가 정확히 분류되어야 한다."""
    assert classify_mech_sector("운정고 도시가스배관 개선공사") == "가스설비"
    assert classify_mech_sector("하중초 조리실 환기설비 개선 기계설비공사") == "급식·환기"
    assert classify_mech_sector("쌍령초 냉난방개선 기계설비공사") == "냉난방·공조"
    assert classify_mech_sector("청심국제고 노후 보일러 교체공사") == "위생·배관·보일러"
    assert classify_mech_sector("문산제일고 체육관 전면보수 기계설비공사") == "기계설비일반"


def test_계약방식분류_수의견적및제한경쟁_정확한약어반환() -> None:
    """계약체결방법·공고명·기초금액에 따라 수의 또는 제한 약어를 정확히 반환해야 한다."""
    assert classify_contract_method("삼성초 화장실 개선 2인이상 견적제출 공고", "", 98_000_000) == "수의"
    assert classify_contract_method("하중초 환기설비 제한경쟁 입찰공고", "제한경쟁", 476_000_000) == "제한"
    assert classify_contract_method("일반 소액 기계설비공사", "", 150_000_000) == "수의"
    assert classify_contract_method("대형 기계설비공사", "", 500_000_000) == "제한"


def test_공고정규화_개찰일시및긴급공고메타데이터_정상추출() -> None:
    """나라장터 원본 데이터에서 개찰일시, 입력일시, 긴급 여부, 업종·계약 태그가 추출되어야 한다."""
    raw = {
        "bidNtceNo": "R26BK01881533",
        "bidNtceOrd": "000",
        "ntceKindNm": "긴급",
        "cntrctCnclsMthdNm": "제한경쟁",
        "mainCnsttyNm": "기계설비·가스공사업",
        "bidNtceNm": "[긴급] 박달초 조리실 환기설비 개선공사",
        "dminsttNm": "경기도안양과천교육지원청",
        "prtcptLmtRgnNm": "경기도",
        "bidClseDt": "2026-12-10 10:00:00",
        "opengDt": "2026-12-10 11:00:00",
        "bidNtceDt": "2026-12-04 15:20:00",
        "presmptPrce": "426210909",
    }
    norm = normalize_g2b_notice(
        item=raw,
        bssamt=468_832_000,
        a_val=18_500_000,
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
        updated_at="2026-12-05 07:00 KST",
    )
    assert norm is not None
    assert norm["open_dt"] == "2026-12-10 11:00:00"
    assert norm["notice_dt"] == "2026-12-04 15:20:00"
    assert norm["is_urgent"] == 1
    assert norm["contract_method"] == "제한"
    assert norm["sector_tag"] == "급식·환기"


def test_지방계약법_업종별소액한도_및_A값환경보전비포함_정상동작() -> None:
    """업종별 소액 수의계약 한도와 A값 환경보전비 필드 포함이 법령 기준에 맞아야 한다."""
    assert "envrnmntCnsrvtnCst" in A_VALUE_FIELDS
    assert small_bid_limit_for("공사", "건축·토목") == 440_000_000
    assert small_bid_limit_for("공사", "기계설비") == 220_000_000
    assert small_bid_limit_for("공사", "전기") == 176_000_000
    assert small_bid_limit_for("물품", "물품") == 110_000_000

    # 종합공사 3.5억은 관내 1순위, 물품 1.5억은 1.1억 초과이므로 3순위
    prio_civil, _ = classify_priority(
        350_000_000, "경기도 파주시", "파주시청", "파주 청사 증축 건축공사",
        my_city="파주시", bid_type="공사", main_category="건축·토목",
    )
    prio_goods, _ = classify_priority(
        150_000_000, "경기도 파주시", "파주시청", "물품 구매",
        my_city="파주시", bid_type="물품", main_category="물품",
    )
    assert prio_civil == 1
    assert prio_goods == 3


def test_경량번들생성_summary및open_data_정상생성(tmp_path: Path) -> None:
    """write_lightweight_bundles가 진행 중 공고만 담은 open_data.json과 summary.json을 만든다."""
    payload = {
        "updated_at": "2026-12-14 17:00 KST",
        "my_city": "파주시",
        "items": [
            {
                "bid_key": "G2B-OPEN-1",
                "title": "파주초 냉난방 공사",
                "agency": "경기도파주교육지원청",
                "region": "경기도 파주시",
                "bid_type": "공사",
                "main_category": "기계설비",
                "agency_group": "경기도교육청",
                "close_dt": "2099-12-31 10:00:00",
                "bssamt": 120_000_000,
                "priority": 1,
            },
            {
                "bid_key": "G2B-CLOSED-1",
                "title": "마감된 옛 공고",
                "agency": "경기도파주교육지원청",
                "region": "경기도",
                "bid_type": "물품",
                "main_category": "물품",
                "agency_group": "경기도교육청",
                "close_dt": "2020-01-01 10:00:00",
                "bssamt": 50_000_000,
                "priority": 2,
            },
        ],
    }
    s_path = tmp_path / "summary.json"
    o_path = tmp_path / "open_data.json"
    summary, open_data = write_lightweight_bundles(payload, summary_path=s_path, open_path=o_path)
    assert s_path.exists() and o_path.exists()
    assert summary["open_count"] == 1
    assert summary["p1_count"] == 1
    assert len(open_data["items"]) == 1
    assert open_data["items"][0]["bid_key"] == "G2B-OPEN-1"

