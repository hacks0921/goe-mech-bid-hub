"""시크릿 Pro 분석실(VIP·RLS), 권한 가드, G2B Supabase 업서트 파이프라인 단위 테스트."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

import fetch_awards_g2b  # noqa: E402


def test_schema_vip_plan_and_rls_policies_configured() -> None:
    """supabase_schema.sql에 VIP 등급 컬럼, 권한상승 차단 함수, goe_awards RLS가 모두 정의되어 있어야 한다."""
    sql = (REPO / "supabase_schema.sql").read_text(encoding="utf-8")
    assert "plan text not null default 'free' check (plan in ('free', 'vip'))" in sql
    assert "create or replace function public.goe_own_privilege_unchanged" in sql
    assert "create or replace function public.goe_is_vip_or_admin()" in sql
    assert "create table if not exists public.goe_awards" in sql
    assert "revoke all on public.goe_awards from public, anon;" in sql
    assert "create policy \"goe_awards_select_vip_or_admin\" on public.goe_awards" in sql
    assert "using (public.goe_is_vip_or_admin());" in sql


def test_intel_html_auth_gate_and_public_isolation() -> None:
    """시크릿 Pro 분석실 페이지는 VIP 가드를 강제하고 공개 페이지·매니페스트에서 링크가 노출되지 않아야 한다."""
    intel_src = (REPO / "docs" / "intel.html").read_text(encoding="utf-8")
    assert "window.__GOE_AUTH_MANUAL_INIT__ = true;" in intel_src
    assert "guardAndInit({ requireAuth: true, requireVip: true })" in intel_src
    assert 'name="robots" content="noindex, nofollow"' in intel_src
    assert ".from('goe_awards')" in intel_src

    public_files = [
        "index.html",
        "v2.html",
        "sim.html",
        "guide.html",
        "feedback.html",
        "privacy.html",
        "terms.html",
        "auth.html",
        "manifest.webmanifest",
        "sw.js",
    ]
    for fn in public_files:
        text = (REPO / "docs" / fn).read_text(encoding="utf-8")
        assert "intel.html" not in text, f"공개 파일 {fn}에 intel.html 링크가 노출됨"


def test_auth_client_vip_guard_and_secret_menu_only_for_vip() -> None:
    """auth-client.js와 admin.html에 VIP 판별, 조건부 시크릿 메뉴, VIP 등급 부여/해제 UI가 포함되어야 한다."""
    auth_js = (REPO / "docs" / "auth-client.js").read_text(encoding="utf-8")
    assert "function isVipOrAdmin(profile)" in auth_js
    assert "opts.requireVip && !isVipOrAdmin(state.profile)" in auth_js
    assert "${isVip ? '<a href=\"./intel.html\"><span>🔒 Pro 분석실 (시크릿)</span></a>' : ''}" in auth_js

    admin_html = (REPO / "docs" / "admin.html").read_text(encoding="utf-8")
    assert "data-toggle-plan" in admin_html
    assert "VIP 부여" in admin_html
    assert "VIP 해제" in admin_html


def test_fetch_awards_normalize_computes_bizno_floor_and_margin() -> None:
    """normalize_award_row가 사업자번호, 투찰하한가, 하한대비 여유(%)를 정확히 산출해야 한다."""
    raw = {
        "bidNtceNo": "R26BK09990001",
        "bidNtceOrd": "0",
        "dminsttNm": "경기도 파주시",
        "bidNtceNm": "청사 기계설비 교체 공사",
        "prtcptLmtRgnNm": "파주시",
        "plnprc": "100000000",
        "bssamt": "99000000",
        "sucsfbidAmt": "90000000",
        "sucsfbidLwltRate": "87.745",
        "bddprRate": "101.010",
        "sucsfbidRate": "90.000",
        "rlOpengDt": "2026-12-10 11:00:00",
        "bidwinnrNm": "주식회사 경기기계",
        "bidwinnrBizno": "123-45-67890",
        "prtcptCnum": "24",
    }
    row = fetch_awards_g2b.normalize_award_row(raw, bid_type="공사")
    assert row is not None
    assert row["no"] == "R26BK09990001-000"
    assert row["winner_bizno"] == "123-45-67890"
    assert row["floor"] == 87745000
    assert row["margin"] == round(((90000000 - 87745000) / 87745000) * 100.0, 3)
    assert row["bidders"] == 24


def test_upsert_awards_to_supabase_chunks_and_handles_http_error() -> None:
    """upsert_awards_to_supabase가 청크 분할 업서트 및 실패 시 한국어 RuntimeError를 발생시켜야 한다."""
    rows = [
        {
            "no": f"BID-{idx:03d}-000",
            "dt": "2026-12-10",
            "tm": "11:00",
            "tp": "공사",
            "org": "경기도 파주시",
            "sector": "기계설비",
            "region": "파주시",
            "bss": 100000000,
            "est": 100500000,
            "first": 88500000,
            "winner": "테스트설비(주)",
            "winner_bizno": "111-22-33333",
            "rate": 100.5,
            "first_rate": 88.06,
            "lwlt": 87.745,
            "floor": 88183725,
            "margin": 0.359,
            "bidders": 18,
            "title": f"기계설비 공사 {idx}",
        }
        for idx in range(5)
    ]

    mock_session = MagicMock()
    mock_ok = MagicMock()
    mock_ok.raise_for_status.return_value = None
    mock_session.post.return_value = mock_ok

    uploaded = fetch_awards_g2b.upsert_awards_to_supabase(
        rows=rows,
        supabase_url="https://example.supabase.co",
        service_role_key="dummy-key",
        session=mock_session,
        chunk_size=2,
    )
    assert uploaded == 5
    assert mock_session.post.call_count == 3

    mock_session.post.side_effect = requests.RequestException("network timeout")
    with pytest.raises(RuntimeError, match="Supabase 개찰 결과 동기화 중 오류가 발생했습니다"):
        fetch_awards_g2b.upsert_awards_to_supabase(
            rows=rows[:1],
            supabase_url="https://example.supabase.co",
            service_role_key="dummy-key",
            session=mock_session,
            chunk_size=200,
        )


def test_collect_awards_supabase_only_keeps_public_json_untouched(tmp_path: Path) -> None:
    """supabase_only=True 모드에서는 공개 awards.json/awards.js를 수정하지 않고 Supabase 업서트만 수행해야 한다."""
    out_json = tmp_path / "awards.json"
    out_js = tmp_path / "awards.js"
    original_json = json.dumps({"items": [{"no": "OLD-1"}]}, ensure_ascii=False)
    out_json.write_text(original_json, encoding="utf-8")
    out_js.write_text("window.__BID_AWARDS__ = {};\n", encoding="utf-8")

    sample_item = {
        "bidNtceNo": "R26BK00001234",
        "bidNtceOrd": "000",
        "dminsttNm": "경기도청",
        "bidNtceNm": "기계설비 개선공사",
        "prtcptLmtRgnNm": "경기도",
        "plnprc": "200000000",
        "bssamt": "198000000",
        "sucsfbidAmt": "176000000",
        "sucsfbidLwltRate": "87.745",
        "rlOpengDt": "2026-12-12 14:00:00",
        "bidwinnrNm": "경기종합설비",
        "prtcptCnum": "22",
    }

    with (
        patch.object(fetch_awards_g2b, "fetch_scsbid_window", return_value=[sample_item]),
        patch.object(fetch_awards_g2b, "upsert_awards_to_supabase", return_value=3) as mock_upsert,
    ):
        fetch_awards_g2b.collect_awards(
            api_key="dummy-g2b-key",
            days=1,
            out_json=out_json,
            out_js=out_js,
            sync_supabase=True,
            supabase_only=True,
            supabase_url="https://example.supabase.co",
            supabase_service_key="dummy-service-key",
        )

    assert mock_upsert.called
    assert out_json.read_text(encoding="utf-8") == original_json
    assert out_js.read_text(encoding="utf-8") == "window.__BID_AWARDS__ = {};\n"


def test_sw_cache_bust_and_auth_client_network_first() -> None:
    """서비스워커가 bid-hub-v5로 갱신되고 auth-client.js를 networkFirst(DATA_FILES)로 처리해야 한다."""
    sw_src = (REPO / "docs" / "sw.js").read_text(encoding="utf-8")
    assert "const VERSION = 'bid-hub-v5';" in sw_src
    assert "'auth-client.js'" in sw_src
    assert "intel.html" not in sw_src


def test_intel_html_comparison_charts_and_vip_fallback() -> None:
    """intel.html에 5대 비교 차트 렌더링 함수와 구버전 캐시 방어 hasVipAccess가 포함되어야 한다."""
    intel_src = (REPO / "docs" / "intel.html").read_text(encoding="utf-8")
    for symbol in (
        "function hasVipAccess(",
        "function renderOverviewCharts(",
        "function renderWinnersCharts(",
        "function renderRadarCharts(",
        "function renderBiasChart(",
        "function renderLeadsCharts(",
    ):
        assert symbol in intel_src, f"intel.html에 필수 함수 누락: {symbol}"
