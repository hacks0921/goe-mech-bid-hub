"""테스트 공통 설정.

참가가능지역(지역제한) 보완 단계는 실제 나라장터 API를 호출하므로,
단위 테스트에서는 기본적으로 빈 결과로 대체해 네트워크·재시도 대기 없이 실행한다.
개별 테스트가 필요하면 monkeypatch로 다시 바꿔 끼울 수 있다.
"""

from __future__ import annotations

from typing import Any

import pytest

import app as web_app
import fetch_bids


@pytest.fixture(autouse=True)
def _stub_prtcpt_region_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """참가가능지역 API 호출을 빈 결과 스텁으로 대체한다."""
    monkeypatch.setattr(fetch_bids, "fetch_prtcpt_region_window", lambda **kwargs: ({}, False))
    monkeypatch.setattr(fetch_bids, "fetch_prtcpt_region_detail", lambda **kwargs: [])
    monkeypatch.setattr(web_app, "fetch_prtcpt_region_window", lambda **kwargs: ({}, False))
    monkeypatch.setattr(web_app, "fetch_prtcpt_region_detail", lambda **kwargs: [])
