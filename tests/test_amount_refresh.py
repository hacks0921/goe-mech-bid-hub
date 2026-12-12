"""기초금액 미확보 공고 자동 보완(재조회) 로직 단위 테스트."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import notify_telegram as notifier
from bid_core import (
    BSIS_STATUS_CONFIRMED,
    BSIS_STATUS_NOT_APPLICABLE,
    BSIS_STATUS_PENDING,
    BSIS_STATUS_UNPUBLISHED,
    KST,
    estimate_bssamt_from_presmpt,
    fetch_bsis_detail,
    normalize_g2b_notice,
    resolve_bsis_amounts,
)
from fetch_bids import (
    apply_bsis_amounts,
    collect_and_save,
    summarize_amounts,
    sync_amount_fields,
)


def _now_kst() -> datetime:
    return datetime.now(KST).replace(second=0, microsecond=0)


def _raw_notice(
    ntce_no: str,
    title: str,
    **extra: Any,
) -> dict[str, Any]:
    """정규화 입력용 나라장터 원본 공고(경기도교육청)를 만든다."""
    item: dict[str, Any] = {
        "bidNtceNo": ntce_no,
        "bidNtceOrd": "000",
        "bidNtceNm": title,
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": "경기파주교육지원청",
        "prtcptLmtRgnNm": "경기도 파주시",
        "bidClseDt": "2099-12-31 10:00:00",
        "bidNtceDt": "2026-12-10 10:00:00",
        "bssamt": "0",
        "presmptPrce": "100000000",
        "bidPrceCalclAYnAmt": "0",
        "bidNtceDtlUrl": f"https://www.g2b.go.kr/link/{ntce_no}",
    }
    item.update(extra)
    return item


def _stored_item(bid_key: str, **overrides: Any) -> dict[str, Any]:
    """기존 data.json 항목(미확보 공고)을 만든다."""
    now = _now_kst()
    item: dict[str, Any] = {
        "source_system": "G2B",
        "bid_key": bid_key,
        "title": "미확보 공고",
        "agency": "경기파주교육지원청",
        "region": "경기도 파주시",
        "bid_type": "공사",
        "main_category": "기계설비",
        "sector_tag": "기계설비일반",
        "sub_categories": ["기계설비일반"],
        "agency_group": "경기도교육청",
        "close_dt": (now + timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S"),
        "open_dt": "",
        "notice_dt": (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
        "bssamt": 0,
        "presmpt_prce": 100_000_000,
        "a_value": 0,
        "lwlt_rate": 89.745,
        "priority": 3,
        "priority_label": "3순위",
        "contract_method": "제한",
        "is_urgent": 0,
        "is_revised": 0,
        "is_cancelled": 0,
        "is_participable": 1,
        "detail_url": "",
        "options": [],
        "bsamst_est": 0,
        "bsis_status": BSIS_STATUS_PENDING,
        "bsis_attempts": 0,
        "bsis_checked_at": "",
        "updated_at": (now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M KST"),
    }
    item.update(overrides)
    return item


def _write_payload(path: Path, items: list[dict[str, Any]]) -> None:
    payload = {
        "updated_at": _now_kst().strftime("%Y-%m-%d %H:%M KST"),
        "my_city": "파주시",
        "neighbor_cities": ["고양시", "김포시"],
        "bid_types": ["공사", "물품", "용역"],
        "scope": "gyeonggi",
        "fetched_raw": 0,
        "fetched_by_type": {},
        "matched_now": 0,
        "type_errors": {},
        "stats": {},
        "total": len(items),
        "items": items,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _collect(data_path: Path, **kwargs: Any) -> dict[str, Any]:
    with patch("fetch_bids.fetch_cnstwk_window", return_value=[]), patch(
        "fetch_bids.fetch_thng_window", return_value=[]
    ), patch("fetch_bids.fetch_servc_window", return_value=[]), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        return collect_and_save(
            api_key="k",
            data_path=data_path,
            sync_days=6,
            bid_types=["공사"],
            **kwargs,
        )


# ---------------------------------------------------------------- 정규화


def test_정규화_기초금액미공개_참고금액과_대기상태부여() -> None:
    """기초금액이 없으면 추정가격 기반 참고금액과 '재조회 대기' 상태가 붙는다."""
    normalized = normalize_g2b_notice(
        item=_raw_notice("R26BK900001", "문산초 기계설비공사"),
        bssamt=0,
        a_val=0,
        my_city="파주시",
        neighbor_cities=["고양시"],
        updated_at="2026-12-12 10:00",
    )
    assert normalized is not None
    assert normalized["bssamt"] == 0
    assert normalized["bsis_status"] == BSIS_STATUS_PENDING
    assert normalized["bssamt_est"] == estimate_bssamt_from_presmpt(100_000_000) == 110_000_000
    assert normalized["bsis_attempts"] == 0


def test_정규화_취소공고_조회대상아님으로표시() -> None:
    """공고종류가 취소공고이면 참여불가·금액없음 상태로 정규화된다."""
    normalized = normalize_g2b_notice(
        item=_raw_notice("R26BK900002", "고양국제고 냉난방개선 기계설비공사", ntceKindNm="취소공고"),
        bssamt=0,
        a_val=0,
        my_city="파주시",
        neighbor_cities=[],
        updated_at="2026-12-12 10:00",
    )
    assert normalized is not None
    assert normalized["is_cancelled"] == 1
    assert normalized["is_participable"] == 0
    assert normalized["bsis_status"] == BSIS_STATUS_NOT_APPLICABLE


def test_정규화_수의시담공고_참여불가로표시() -> None:
    """입찰방식이 전자시담(수의시담)이면 참여 불가로 표시되어 알림·재조회에서 빠진다."""
    normalized = normalize_g2b_notice(
        item=_raw_notice("R26BK900003", "동아동백 삼거리 배수로 설치공사", bidMethdNm="전자시담"),
        bssamt=0,
        a_val=0,
        my_city="파주시",
        neighbor_cities=[],
        updated_at="2026-12-12 10:00",
    )
    assert normalized is not None
    assert normalized["bid_method"] == "전자시담"
    assert normalized["is_participable"] == 0
    assert normalized["bsis_status"] == BSIS_STATUS_NOT_APPLICABLE


def test_정규화_기초금액확보공고_확정상태와_투찰가산출() -> None:
    """기초금액이 있으면 상태가 확정되고 투찰가 3안이 계산된다."""
    normalized = normalize_g2b_notice(
        item=_raw_notice("R26BK900004", "천현초 냉난방개선 전기공사", bssamt="66247000"),
        bssamt=66_247_000,
        a_val=3_000_000,
        my_city="파주시",
        neighbor_cities=[],
        updated_at="2026-12-12 10:00",
    )
    assert normalized is not None
    assert normalized["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert normalized["bssamt_est"] == 0
    assert len(normalized["options"]) == 3


def test_기초금액상세조회_일치차수항목없으면_기존값유지() -> None:
    """상세 조회 응답이 비어 있으면 금액을 바꾸지 않고 None을 돌려준다."""
    session = MagicMock()
    response = MagicMock()
    response.raise_for_status.return_value = None
    response.text = '{"response":{"header":{"resultCode":"00"},"body":{}}}'
    response.json.return_value = {
        "response": {"header": {"resultCode": "00"}, "body": {"items": ""}}
    }
    session.get.return_value = response

    detail = fetch_bsis_detail(
        session=session,
        api_key="k",
        ntce_no="R26BK1",
        ntce_ord="000",
        logger=notifier.logger,
    )
    assert detail is None
    assert resolve_bsis_amounts(detail, 0, 0) == (0, 0)


# ---------------------------------------------------------------- 자동 보완


def test_재조회_미확보공고_기초금액자동보완(tmp_path: Path) -> None:
    """동기화 때 기초금액이 비어 있던 저장 공고가 자동 재조회로 채워진다."""
    target = tmp_path / "data.json"
    _write_payload(target, [_stored_item("G2B-R26BK800001-000")])

    with patch(
        "fetch_bids.fetch_bsis_detail",
        return_value={"bidNtceNo": "R26BK800001", "bidNtceOrd": "000", "bssamt": "110000000"},
    ):
        payload = _collect(target)

    item = payload["items"][0]
    assert item["bssamt"] == 110_000_000
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert item["bsis_attempts"] == 1
    assert item["bsis_checked_at"]
    assert item["bssamt_est"] == 0
    assert len(item["options"]) == 3
    assert payload["amount_stats"]["construction_missing"] == 0
    assert payload["amount_stats"]["last_refresh"]["filled"] == 1


def test_재조회_마감전공고를_먼저조회(tmp_path: Path) -> None:
    """재조회 한도가 1건이면 마감된 공고보다 진행 중 공고를 먼저 조회한다."""
    target = tmp_path / "data.json"
    now = _now_kst()
    closed = _stored_item(
        "G2B-R26BK800101-000",
        close_dt=(now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
    )
    open_item = _stored_item(
        "G2B-R26BK800102-000",
        close_dt=(now + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
    )
    _write_payload(target, [closed, open_item])

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        _collect(target, max_bsis_refresh=1)

    assert mocked.call_count == 1
    assert mocked.call_args.kwargs["ntce_no"] == "R26BK800102"


def test_재조회_쿨다운중이면_건너뜀(tmp_path: Path) -> None:
    """최근에 조회한 공고는 쿨다운 시간 안에서 다시 호출하지 않는다."""
    target = tmp_path / "data.json"
    recent = (_now_kst() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    _write_payload(
        target,
        [_stored_item("G2B-R26BK800201-000", bsis_attempts=1, bsis_checked_at=recent)],
    )

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        payload = _collect(target)

    assert mocked.call_count == 0
    item = payload["items"][0]
    assert item["bsis_attempts"] == 1
    assert item["bsis_status"] == BSIS_STATUS_PENDING


def test_재조회_시도횟수소진_미공개로확정(tmp_path: Path) -> None:
    """재조회 한도 횟수를 다 쓰고도 금액이 없으면 '미공개'로 확정하고 더 호출하지 않는다."""
    target = tmp_path / "data.json"
    _write_payload(target, [_stored_item("G2B-R26BK800301-000", bsis_attempts=2)])

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        payload = _collect(target)
        second = _collect(target)

    assert mocked.call_count == 1  # 두 번째 실행에서는 미공개 확정으로 재조회하지 않는다.
    item = payload["items"][0]
    assert item["bsis_attempts"] == 3
    assert item["bsis_status"] == BSIS_STATUS_UNPUBLISHED
    assert second["items"][0]["bsis_status"] == BSIS_STATUS_UNPUBLISHED


def test_재조회_취소와_수의시담은_호출하지않음(tmp_path: Path) -> None:
    """취소공고·수의시담은 실제 금액이 없는 공고라 재조회 대상에서 빠진다."""
    target = tmp_path / "data.json"
    _write_payload(
        target,
        [
            _stored_item("G2B-R26BK800401-000", is_cancelled=1, is_participable=0),
            _stored_item("G2B-R26BK800402-000", is_participable=0),
        ],
    )

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        payload = _collect(target)

    assert mocked.call_count == 0
    assert all(item["bsis_status"] == BSIS_STATUS_NOT_APPLICABLE for item in payload["items"])
    assert payload["amount_stats"]["last_refresh"]["not_applicable"] == 2


def test_재조회_기초금액있고_A값만없는공고_A값보완(tmp_path: Path) -> None:
    """기초금액은 있는데 A값이 비어 있는 공사 공고는 A값만 보완하고 확보 건수에 넣지 않는다."""
    target = tmp_path / "data.json"
    _write_payload(target, [_stored_item("G2B-R26BK800801-000", bssamt=90_000_000, a_value=0)])

    with patch(
        "fetch_bids.fetch_bsis_detail",
        return_value={"bidNtceOrd": "000", "bssamt": "90000000", "npnInsrprm": "1500000", "sftyMngcst": "500000"},
    ):
        payload = _collect(target)

    item = payload["items"][0]
    assert item["a_value"] == 2_000_000
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert payload["amount_stats"]["last_refresh"]["filled"] == 0
    assert payload["amount_stats"]["last_refresh"]["a_value_filled"] == 1


def test_재조회_A값만없는공고_시도한도후_중단(tmp_path: Path) -> None:
    """기초금액은 있고 A값만 없는 공사 공고는 시도 한도 뒤에 조용히 멈춘다(미공개 처리 안 함)."""
    target = tmp_path / "data.json"
    old = (_now_kst() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    _write_payload(
        target,
        [
            _stored_item(
                "G2B-R26BK800901-000",
                bssamt=90_000_000,
                a_value=0,
                bsis_attempts=2,
                bsis_checked_at=old,
            )
        ],
    )

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        first = _collect(target)
        second = _collect(target)

    assert mocked.call_count == 1
    item = first["items"][0]
    assert item["bsis_attempts"] == 3
    assert item["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert second["items"][0]["bsis_status"] == BSIS_STATUS_CONFIRMED


def test_재조회_금액확보공고는_조회하지않음(tmp_path: Path) -> None:
    """기초금액·A값이 모두 있는 공고는 재조회 대상에서 빠진다."""
    target = tmp_path / "data.json"
    _write_payload(
        target,
        [_stored_item("G2B-R26BK800902-000", bssamt=90_000_000, a_value=2_000_000)],
    )

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        payload = _collect(target)

    assert mocked.call_count == 0
    assert payload["amount_stats"]["last_refresh"]["candidates"] == 0


def test_재조회_예산한도_초과시_남은공고보류(tmp_path: Path) -> None:
    """실행 한도(max_bsis_refresh)를 넘는 공고는 다음 실행으로 미룬다."""
    target = tmp_path / "data.json"
    items = [_stored_item(f"G2B-R26BK8005{i:02d}-000") for i in range(3)]
    _write_payload(target, items)

    with patch("fetch_bids.fetch_bsis_detail", return_value=None) as mocked:
        payload = _collect(target, max_bsis_refresh=2)

    assert mocked.call_count == 2
    assert payload["amount_stats"]["last_refresh"]["attempted"] == 2


def test_금액필드동기화_확보공고는_확정상태유지() -> None:
    """금액 확인 함수는 기초금액이 있으면 참고금액을 지우고 상태를 확정으로 맞춘다."""
    entry = _stored_item("G2B-R26BK800601-000")
    entry["bssamt"] = 50_000_000
    entry["bsis_status"] = BSIS_STATUS_PENDING
    sync_amount_fields(entry)
    assert entry["bsis_status"] == BSIS_STATUS_CONFIRMED
    assert entry["bssamt_est"] == 0


def test_금액적용_우선순위와_투찰가_재계산() -> None:
    """금액을 확보하면 관내 소액 여부에 따라 우선순위와 투찰가가 다시 계산된다."""
    entry = _stored_item("G2B-R26BK800701-000")
    applied = apply_bsis_amounts(
        entry,
        bssamt=110_000_000,
        a_val=0,
        my_city="파주시",
        neighbor_cities=["고양시", "김포시"],
        now_iso="2026-12-12 10:00",
    )
    assert applied is True
    assert entry["priority"] == 1
    assert entry["priority_label"].startswith("1순위")
    assert entry["options"][0]["price"] < 110_000_000


def test_금액요약_확보와_미확보집계() -> None:
    """금액 현황 요약은 공사 공고 기준 확보·미확보·미확보(진행 중)건수를 센다."""
    now = _now_kst()
    items = [
        _stored_item("G2B-1-000", bssamt=100_000_000, bsis_status=BSIS_STATUS_CONFIRMED),
        _stored_item("G2B-2-000"),
        _stored_item(
            "G2B-3-000",
            close_dt=(now - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        ),
        {
            "bid_type": "물품",
            "bssamt": 0,
            "bsis_status": BSIS_STATUS_PENDING,
            "close_dt": "2099-12-31 10:00:00",
        },
    ]
    summary = summarize_amounts(items, refresh_stats={"filled": 1})
    assert summary["construction_total"] == 3
    assert summary["construction_with_amount"] == 1
    assert summary["construction_missing"] == 2
    assert summary["construction_missing_open"] == 1
    assert summary["status_counts"][BSIS_STATUS_PENDING] == 3
    assert summary["last_refresh"]["filled"] == 1


def test_알림_취소공고와_수의시담은_발송제외() -> None:
    """텔레그램 알림 대상에서 취소공고·수의시담 공고는 제외한다."""
    now = _now_kst()
    items = [
        {
            "bid_key": "G2B-A-000",
            "title": "정상 공고",
            "close_dt": (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        },
        {
            "bid_key": "G2B-B-000",
            "title": "취소 공고",
            "is_cancelled": 1,
            "close_dt": (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        },
        {
            "bid_key": "G2B-C-000",
            "title": "수의시담 공고",
            "is_participable": 0,
            "close_dt": (now + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
        },
    ]
    selected = notifier.select_new_items(items, baseline_keys=set(), notified_ids=set(), now_kst=now)
    assert [item["bid_key"] for item in selected] == ["G2B-A-000"]
