"""공공데이터포털 일시 접속 불통 대응: 네트워크 재시도 백오프·구분별 오류 분류·정기 실행 정상 종료 테스트."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

import bid_core
import fetch_bids
from bid_core import (
    G2BApiError,
    MAX_API_RETRIES,
    RETRY_BACKOFF_MAX_SEC,
    RETRY_BACKOFF_SEC,
    configure_logger,
    is_transient_network_error,
    request_g2b_json,
    retry_backoff_seconds,
)
from fetch_bids import collect_and_save

LOGGER = configure_logger("test_resilience")


# ---------------------------------------------------------------------------
# 1) 일시적 네트워크 오류 판별 · 재시도 백오프
# ---------------------------------------------------------------------------


def test_네트워크오류판별_ConnectTimeout_ReadTimeout_ConnectionError만참() -> None:
    """ConnectTimeout·ReadTimeout·ConnectionError는 일시 접속 불통, HTTP/파싱/ValueError는 아니다."""
    assert is_transient_network_error(requests.ConnectTimeout("connect timed out")) is True
    assert is_transient_network_error(requests.ReadTimeout("read timed out")) is True
    assert is_transient_network_error(requests.ConnectionError("connection reset")) is True
    assert is_transient_network_error(requests.HTTPError("502 Bad Gateway")) is False
    assert is_transient_network_error(ValueError("Expecting value")) is False
    assert is_transient_network_error(None) is False


def test_재시도백오프_지수증가및상한() -> None:
    """재시도 대기는 1.5 → 3.0 → 6.0초로 지수 증가하고 상한(12초)을 넘지 않는다."""
    assert retry_backoff_seconds(1) == RETRY_BACKOFF_SEC
    assert retry_backoff_seconds(2) == RETRY_BACKOFF_SEC * 2
    assert retry_backoff_seconds(3) == RETRY_BACKOFF_SEC * 4
    assert retry_backoff_seconds(4) == RETRY_BACKOFF_MAX_SEC
    assert retry_backoff_seconds(10) == RETRY_BACKOFF_MAX_SEC


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: requests.ConnectTimeout("Connection to apis.data.go.kr timed out."),
        lambda: requests.ReadTimeout("Read timed out."),
        lambda: requests.ConnectionError("Connection reset by peer"),
    ],
)
def test_요청재시도_일시네트워크오류_재시도후_네트워크오류로_표시(
    monkeypatch: pytest.MonkeyPatch, exc_factory
) -> None:
    """ConnectTimeout·ReadTimeout·ConnectionError는 3회 재시도(1.5·3.0초 대기) 후 is_network_error=True로 실패한다."""
    sleeps: list[float] = []
    monkeypatch.setattr(bid_core.time, "sleep", sleeps.append)
    session = MagicMock()
    session.get.side_effect = exc_factory()

    with pytest.raises(G2BApiError) as exc_info:
        request_g2b_json(
            session=session,
            url="https://apis.data.go.kr/test",
            params={},
            timeout_sec=25,
            logger=LOGGER,
        )

    err = exc_info.value
    assert err.is_network_error is True
    assert err.is_auth_error is False
    assert session.get.call_count == MAX_API_RETRIES
    assert sleeps == [RETRY_BACKOFF_SEC, RETRY_BACKOFF_SEC * 2]


def test_요청재시도_JSON파싱오류_네트워크오류아님(monkeypatch: pytest.MonkeyPatch) -> None:
    """응답이 JSON이 아니어서 생긴 ValueError는 일시 접속 불통으로 보지 않는다."""
    sleeps: list[float] = []
    monkeypatch.setattr(bid_core.time, "sleep", sleeps.append)
    resp = MagicMock()
    resp.status_code = 200
    resp.text = "not-json"
    resp.json.side_effect = ValueError("Expecting value")
    session = MagicMock()
    session.get.return_value = resp

    with pytest.raises(G2BApiError) as exc_info:
        request_g2b_json(
            session=session,
            url="https://apis.data.go.kr/test",
            params={},
            timeout_sec=25,
            logger=LOGGER,
        )

    assert exc_info.value.is_network_error is False
    assert "ValueError" in str(exc_info.value)
    assert session.get.call_count == MAX_API_RETRIES


def test_요청재시도_HTTP오류_네트워크오류아님(monkeypatch: pytest.MonkeyPatch) -> None:
    """게이트웨이 HTTP 5xx 오류(HTTPError)는 ConnectTimeout/ReadTimeout이 아니므로 네트워크 오류 플래그를 세우지 않는다."""
    monkeypatch.setattr(bid_core.time, "sleep", lambda _sec: None)
    session = MagicMock()
    session.get.side_effect = requests.HTTPError("502 Server Error")

    with pytest.raises(G2BApiError) as exc_info:
        request_g2b_json(
            session=session,
            url="https://apis.data.go.kr/test",
            params={},
            timeout_sec=25,
            logger=LOGGER,
        )

    assert exc_info.value.is_network_error is False
    assert "HTTPError" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 2) 전 공종 실패 분류 (collect_and_save)
# ---------------------------------------------------------------------------


def test_전공종_일시네트워크오류_기존데이터보존및_네트워크플래그(tmp_path: Path) -> None:
    """공사·물품·용역이 모두 ConnectTimeout 계열로 실패하면 기존 data.json을 건드리지 않고 is_network_error=True로 올린다."""
    target = tmp_path / "data.json"
    original = '{"updated_at":"2026-12-18 05:00 KST","items":[]}\n'
    target.write_text(original, encoding="utf-8")
    original_mtime = target.stat().st_mtime_ns
    network_error = G2BApiError(
        "나라장터 API 연결에 3회 연속 실패했습니다. (원인: ConnectTimeout: Connection to apis.data.go.kr timed out.)",
        is_network_error=True,
    )

    with patch("fetch_bids.fetch_cnstwk_window", side_effect=network_error), patch(
        "fetch_bids.fetch_thng_window", side_effect=network_error
    ), patch("fetch_bids.fetch_servc_window", side_effect=network_error):
        with pytest.raises(G2BApiError) as exc_info:
            collect_and_save(
                api_key="k",
                data_path=target,
                sync_days=6,
                bid_types=["공사", "물품", "용역"],
            )

    assert exc_info.value.is_network_error is True
    assert exc_info.value.is_auth_error is False
    assert target.read_text(encoding="utf-8") == original
    assert target.stat().st_mtime_ns == original_mtime


def test_전공종중_일부만네트워크오류_네트워크플래그False(tmp_path: Path) -> None:
    """한 구분이라도 다른 원인(오퍼레이션 미지원 등)으로 실패하면 일시 접속 불통만의 실패로 보지 않는다."""
    target = tmp_path / "data.json"
    with patch(
        "fetch_bids.fetch_cnstwk_window",
        side_effect=G2BApiError("연결 실패 (원인: ConnectTimeout)", is_network_error=True),
    ), patch(
        "fetch_bids.fetch_thng_window",
        side_effect=G2BApiError("연결 실패 (원인: ReadTimeout)", is_network_error=True),
    ), patch(
        "fetch_bids.fetch_servc_window",
        side_effect=G2BApiError("오퍼레이션 미지원"),
    ):
        with pytest.raises(G2BApiError) as exc_info:
            collect_and_save(
                api_key="k",
                data_path=target,
                sync_days=6,
                bid_types=["공사", "물품", "용역"],
            )

    assert exc_info.value.is_network_error is False
    assert not target.exists()


def test_한구분성공_나머지네트워크오류_예외없음(tmp_path: Path) -> None:
    """한 구분이라도 성공하면 예외를 올리지 않고 정상 수집 결과를 저장한다."""
    target = tmp_path / "data.json"
    notice = {
        "bidNtceNo": "R26BK000901",
        "bidNtceOrd": "000",
        "ntceInsttNm": "경기도교육청",
        "dminsttNm": "경기도파주교육지원청",
        "bidNtceNm": "한빛초 냉난방 기계설비공사",
        "prtcptLmtRgnNm": "경기도 파주시",
        "bidClseDt": "2099-12-31 10:00:00",
        "bssamt": "100000000",
        "bidPrceCalclAYnAmt": "3000000",
        "bidNtceDtlUrl": "https://www.g2b.go.kr/test",
    }
    network_error = G2BApiError("연결 실패 (원인: ConnectTimeout)", is_network_error=True)

    with patch("fetch_bids.fetch_cnstwk_window", return_value=[notice]), patch(
        "fetch_bids.fetch_thng_window", side_effect=network_error
    ), patch("fetch_bids.fetch_servc_window", side_effect=network_error), patch(
        "fetch_bids.fetch_bsis_window", return_value={}
    ):
        payload = collect_and_save(
            api_key="k",
            data_path=target,
            sync_days=6,
            bid_types=["공사", "물품", "용역"],
        )

    assert payload["total"] == 1
    assert "물품" in payload["type_errors"]
    assert "용역" in payload["type_errors"]
    assert target.exists()


# ---------------------------------------------------------------------------
# 3) main() 종료 코드: schedule + 일시 접속 불통만 0, 나머지는 1
# ---------------------------------------------------------------------------


def _set_main_env(monkeypatch: pytest.MonkeyPatch, event_name: str | None) -> None:
    monkeypatch.setenv("DATA_GO_KR_API_KEY", "test-key")
    monkeypatch.setenv("BID_TYPES", "공사,물품,용역")
    if event_name is None:
        monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    else:
        monkeypatch.setenv("GITHUB_EVENT_NAME", event_name)


def test_main_정기실행_일시네트워크불통_WARNING만남기고정상종료(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """GITHUB_EVENT_NAME=schedule에서 전 공종이 ConnectTimeout으로 실패하면 WARNING만 남기고 종료 코드 0으로 끝난다."""
    _set_main_env(monkeypatch, "schedule")
    data_file = tmp_path / "data.json"
    data_file.write_text('{"items":[]}\n', encoding="utf-8")
    monkeypatch.setattr(fetch_bids, "DATA_PATH", data_file)
    network_error = G2BApiError(
        "공사·물품·용역 수집이 모두 실패했습니다. 원인: ConnectTimeout",
        is_network_error=True,
    )

    with patch("fetch_bids.collect_and_save", side_effect=network_error), caplog.at_level(
        logging.INFO, logger="goe_bid_collector"
    ):
        fetch_bids.main()  # SystemExit 없이 반환되어야 한다(종료 코드 0)

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("일시 접속 불통" in r.getMessage() and "보존" in r.getMessage() for r in warnings)
    assert not any(r.levelno >= logging.ERROR for r in caplog.records)
    assert data_file.read_text(encoding="utf-8") == '{"items":[]}\n'


def test_main_정기실행_실제수집경로_네트워크불통_기존파일그대로(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """schedule + 실제 collect_and_save 경로에서도 기존 data.json이 그대로 보존되고 예외 없이 끝난다."""
    _set_main_env(monkeypatch, "schedule")
    target = tmp_path / "data.json"
    original = '{"updated_at":"2026-12-18 05:00 KST","items":[]}\n'
    target.write_text(original, encoding="utf-8")
    original_mtime = target.stat().st_mtime_ns
    monkeypatch.setattr(fetch_bids, "DATA_PATH", target)
    network_error = G2BApiError("연결 실패 (원인: ConnectTimeout)", is_network_error=True)
    real_collect = fetch_bids.collect_and_save

    def wrapped_collect(**kwargs):
        return real_collect(
            api_key=kwargs["api_key"],
            my_city=kwargs["my_city"],
            neighbor_cities=kwargs["neighbor_cities"],
            data_path=target,
            sync_days=6,
            force_write=kwargs.get("force_write", False),
            bid_types=kwargs.get("bid_types"),
        )

    with patch("fetch_bids.collect_and_save", side_effect=wrapped_collect), patch(
        "fetch_bids.fetch_cnstwk_window", side_effect=network_error
    ), patch("fetch_bids.fetch_thng_window", side_effect=network_error), patch(
        "fetch_bids.fetch_servc_window", side_effect=network_error
    ), caplog.at_level(logging.INFO, logger="goe_bid_collector"):
        fetch_bids.main()

    assert target.read_text(encoding="utf-8") == original
    assert target.stat().st_mtime_ns == original_mtime
    assert any("건너뜁니다" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_main_정상수집_예외없음(monkeypatch: pytest.MonkeyPatch) -> None:
    """schedule 실행에서 수집이 성공하면 예외 없이 끝난다."""
    _set_main_env(monkeypatch, "schedule")
    with patch("fetch_bids.collect_and_save", return_value={"total": 0}):
        fetch_bids.main()


@pytest.mark.parametrize("event_name", ["workflow_dispatch", None])
def test_main_수동또는로컬실행_네트워크불통_실패종료(
    monkeypatch: pytest.MonkeyPatch, event_name: str | None
) -> None:
    """수동(workflow_dispatch)이나 로컬 실행에서는 같은 네트워크 불통도 기존처럼 종료 코드 1로 실패한다."""
    _set_main_env(monkeypatch, event_name)
    network_error = G2BApiError("공사·물품·용역 수집이 모두 실패했습니다.", is_network_error=True)

    with patch("fetch_bids.collect_and_save", side_effect=network_error):
        with pytest.raises(SystemExit) as exc_info:
            fetch_bids.main()

    assert exc_info.value.code == 1


@pytest.mark.parametrize(
    "error",
    [
        G2BApiError("인증키가 만료되었습니다.", is_auth_error=True),
        G2BApiError("오퍼레이션 미지원 등 일반 API 오류"),
        G2BApiError("인증키 만료", is_auth_error=True, is_network_error=True),
        RuntimeError("예상치 못한 코드 오류"),
    ],
)
def test_main_정기실행_인증오류또는기타예외_실패종료(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """schedule 실행이라도 인증 오류·네트워크 외 API 오류·기타 예외는 기존처럼 종료 코드 1로 실패한다."""
    _set_main_env(monkeypatch, "schedule")

    with patch("fetch_bids.collect_and_save", side_effect=error):
        with pytest.raises(SystemExit) as exc_info:
            fetch_bids.main()

    assert exc_info.value.code == 1


def test_is_scheduled_github_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """GITHUB_EVENT_NAME이 schedule일 때만 정기 실행으로 판별한다."""
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert fetch_bids.is_scheduled_github_run() is True
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    assert fetch_bids.is_scheduled_github_run() is False
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert fetch_bids.is_scheduled_github_run() is False
