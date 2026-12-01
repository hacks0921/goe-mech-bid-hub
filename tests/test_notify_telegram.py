"""신규 입찰공고 텔레그램 알림(notify_telegram.py) 단위 테스트."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

import notify_telegram as notifier
from bid_core import KST

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=KST)


@pytest.fixture(autouse=True)
def isolate_paths(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """테스트가 저장소의 실제 docs/ 파일을 건드리지 않도록 경로를 임시 폴더로 돌린다."""
    monkeypatch.setattr(notifier, "DATA_PATH", tmp_path / "data.json")
    monkeypatch.setattr(notifier, "NOTIFIED_PATH", tmp_path / "notified_ids.json")


def make_item(
    bid_key: str,
    title: str = "문산초 급식실 환기설비 개선 기계설비공사",
    agency: str = "경기도파주교육지원청",
    region: str = "경기도",
    close_dt: str = "2027-01-05 10:00:00",
    bssamt: int = 27_184_000,
    priority: int = 1,
    priority_label: str = "1순위 (파주시 관내·소액)",
    detail_url: str = "https://www.g2b.go.kr/link/PNPE027_01/single/?bidPbancNo=R26BK01855688&bidPbancOrd=000",
    is_closed: int = 0,
    standard_price: int = 24_615_700,
) -> dict[str, Any]:
    """테스트용 공고 항목(docs/data.json 실제 스키마 준수)을 만든다."""
    return {
        "source_system": "G2B",
        "bid_key": bid_key,
        "title": title,
        "agency": agency,
        "region": region,
        "close_dt": close_dt,
        "bssamt": bssamt,
        "presmpt_prce": 24_712_728,
        "a_value": 2_020_682,
        "lwlt_rate": 89.745,
        "priority": priority,
        "priority_label": priority_label,
        "is_revised": 0,
        "detail_url": detail_url,
        "options": [
            {"label": "보수안", "rate": 99.65, "price": 24_518_115},
            {"label": "표준안", "rate": 100.05, "price": standard_price},
            {"label": "상단안", "rate": 100.45, "price": 24_713_286},
        ],
        "updated_at": "2026-11-30 21:56 KST",
        "is_closed": is_closed,
    }


def test_신규공고필터_기준에없는진행공고만_선별() -> None:
    """직전 커밋(HEAD)에 없던 공고만 신규로 잡고, 마감·이미발송 공고는 제외한다."""
    baseline = {"G2B-A-000"}
    current = [
        make_item("G2B-A-000", title="기존 공고"),
        make_item("G2B-B-000", title="신규 공고 1", priority=2, priority_label="2순위 (도내 소액)"),
        make_item("G2B-C-000", title="신규 공고 2", close_dt="2027-01-02 10:00:00"),
        make_item("G2B-D-000", title="마감된 공고", close_dt="2026-11-30 10:00:00"),
        make_item("G2B-E-000", title="마감 플래그 공고", is_closed=1),
        make_item("G2B-F-000", title="이미 알림 보낸 공고"),
    ]
    result = notifier.select_new_items(current, baseline, {"G2B-F-000"}, now_kst=NOW)
    # 1순위(마감 1/2)인 C가 2순위인 B보다 앞선다.
    assert [item["bid_key"] for item in result] == ["G2B-C-000", "G2B-B-000"]


def test_신규공고필터_우선순위와마감순으로정렬() -> None:
    """1순위가 2순위보다, 같은 순위면 마감이 임박한 공고가 앞에 온다."""
    current = [
        make_item("G2B-3", priority=3, priority_label="3순위 (2억 초과·광역)", close_dt="2027-01-03 10:00:00"),
        make_item("G2B-2b", priority=2, priority_label="2순위 (도내 소액)", close_dt="2027-01-09 10:00:00"),
        make_item("G2B-2a", priority=2, priority_label="2순위 (도내 소액)", close_dt="2027-01-02 10:00:00"),
        make_item("G2B-1", priority=1, close_dt="2027-01-05 10:00:00"),
    ]
    result = notifier.select_new_items(current, set(), set(), now_kst=NOW)
    assert [item["bid_key"] for item in result] == ["G2B-1", "G2B-2a", "G2B-2b", "G2B-3"]


def test_메시지포맷_핵심정보와이스케이프_포함() -> None:
    """제목·수요기관·지역·기초금액·마감·우선순위·표준안 투찰가가 HTML로 포함되고 특수문자는 이스케이프된다."""
    item = make_item("G2B-A-000", title="A&B <기계설비> 공사")
    text = notifier.build_message(item, now_kst=NOW)

    assert "<b>A&amp;B &lt;기계설비&gt; 공사</b>" in text
    assert "경기도파주교육지원청" in text
    assert "기초금액: 27,184,000원 (2,718만 4,000원)" in text
    assert "2027-01-05(화) 10:00" in text
    assert "남음" in text
    assert "1순위 (파주시 관내·소액)" in text
    assert "추천(표준안) 투찰가: <b>24,615,700원</b> · 사정률 100.05%" in text


def test_메시지포맷_표준안없으면_안내문구() -> None:
    """투찰가 옵션이 비어 있으면 금액 대신 산출 불가 안내를 넣는다."""
    item = make_item("G2B-A-000")
    item["options"] = []
    item["bssamt"] = 0
    text = notifier.build_message(item, now_kst=NOW)
    assert "기초금액: 미공개" in text
    assert "산출 불가" in text


def test_인라인버튼_유효한공고URL이면_2개() -> None:
    """공고 원문 URL이 유효한 http 링크면 입찰 비서·나라장터 버튼 2개를 만든다."""
    markup = notifier.build_reply_markup(make_item("G2B-A-000"))
    buttons = markup["inline_keyboard"][0]
    assert len(buttons) == 2
    assert buttons[0] == {"text": "🔍 입찰 비서에서 바로 보기", "url": "https://hacks0921.github.io/goe-mech-bid-hub/"}
    assert buttons[1]["text"] == "📄 나라장터 공고 보기"
    assert buttons[1]["url"].startswith("https://www.g2b.go.kr/")


@pytest.mark.parametrize("bad_url", ["", "  ", "javascript:alert(1)", "www.g2b.go.kr/abc", "ftp://example.com/x"])
def test_인라인버튼_공고URL없거나잘못되면_1개(bad_url: str) -> None:
    """공고 URL이 없거나 http·https가 아니면 입찰 비서 버튼만 남긴다."""
    markup = notifier.build_reply_markup(make_item("G2B-A-000", detail_url=bad_url))
    assert len(markup["inline_keyboard"][0]) == 1


def test_요약메시지_나머지공고_건수표기() -> None:
    """10건 초과분은 요약 메시지에 제목과 건수로 묶인다."""
    overflow = [make_item(f"G2B-X{i:02d}", title=f"신규 공고 {i}") for i in range(12)]
    text = notifier.build_summary_message(overflow, total_new=22)
    assert "신규 공고 12건 추가" in text
    assert "신규 공고 0" in text
    assert "외 2건" in text
    assert "모두 22건" in text


def test_dry_run_전송없이_메시지생성(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """--dry-run은 네트워크 없이 생성된 메시지를 출력만 하고, 최초 실행은 3건으로 제한한다."""
    items = [make_item(f"G2B-N{i:02d}", close_dt=f"2027-01-{i + 1:02d} 10:00:00") for i in range(12)]
    monkeypatch.setattr(notifier, "load_payload", lambda *a, **k: {"items": items})
    monkeypatch.setattr(notifier, "load_head_payload", lambda *a, **k: None)
    monkeypatch.setattr(notifier, "load_notified_ids", lambda *a, **k: set())

    result = notifier.notify(dry_run=True)

    assert result["reason"] == "dry_run"
    assert result["skipped"] == 3
    out = capsys.readouterr().out
    assert "첫 실행이라 마감이 급한 3건만 보냈습니다(전체 신규 12건)." in out
    assert out.count("새 입찰공고") == 3


def test_10건초과_10건개별_나머지요약_발송(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """신규 12건이면 개별 10건 + 요약 1건을 보내고, 개별 발송분만 발송 이력에 남긴다."""
    items = [make_item(f"G2B-N{i:02d}", close_dt=f"2027-02-{i + 1:02d} 10:00:00") for i in range(12)]
    head = {"items": [make_item("G2B-OLD")]}
    calls: list[dict[str, Any]] = []

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setattr(notifier, "load_payload", lambda *a, **k: {"items": items})
    monkeypatch.setattr(notifier, "load_head_payload", lambda *a, **k: head)
    monkeypatch.setattr(notifier, "NOTIFIED_PATH", tmp_path / "notified_ids.json")
    monkeypatch.setattr(notifier, "load_notified_ids", lambda *a, **k: set())
    monkeypatch.setattr(notifier, "SEND_INTERVAL_SEC", 0)
    monkeypatch.setattr(
        notifier,
        "send_message",
        lambda session, token, chat_id, text, reply_markup=None, logger_obj=None: calls.append(
            {"text": text, "reply_markup": reply_markup}
        )
        or True,
    )

    result = notifier.notify()

    assert result["sent"] == 10
    assert result["failed"] == 0
    assert len(calls) == 11
    assert "신규 공고 2건 추가" in calls[-1]["text"]
    assert len(calls[-1]["reply_markup"]["inline_keyboard"][0]) == 1

    saved = json.loads((tmp_path / "notified_ids.json").read_text(encoding="utf-8"))
    assert len(saved["ids"]) == 10
    assert "G2B-N00" in saved["ids"]
    assert "G2B-N10" not in saved["ids"]


def test_발송이력에있으면_HEAD정보없어도_재발송없음(monkeypatch: pytest.MonkeyPatch) -> None:
    """직전 커밋 데이터가 없어도 발송 이력(docs/notified_ids.json)이 있으면 같은 공고를 다시 보내지 않는다."""
    sent_item = make_item("G2B-SENT-000")
    notifier.save_notified_ids({"G2B-SENT-000"}, {"G2B-SENT-000"})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setattr(notifier, "load_payload", lambda *a, **k: {"items": [sent_item]})
    monkeypatch.setattr(notifier, "load_head_payload", lambda *a, **k: None)

    result = notifier.notify()
    assert result["reason"] == "no_new_items"


def test_신규공고없으면_발송없음(monkeypatch: pytest.MonkeyPatch) -> None:
    """직전 커밋과 동일한 목록이면 아무 것도 보내지 않는다."""
    items = [make_item("G2B-A-000")]
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100123456")
    monkeypatch.setattr(notifier, "load_payload", lambda *a, **k: {"items": items})
    monkeypatch.setattr(notifier, "load_head_payload", lambda *a, **k: {"items": items})
    monkeypatch.setattr(notifier, "load_notified_ids", lambda *a, **k: set())

    result = notifier.notify()
    assert result == {"sent": 0, "failed": 0, "skipped": 0, "reason": "no_new_items"}


def test_토큰미설정이면_안내로그후_정상종료(monkeypatch: pytest.MonkeyPatch) -> None:
    """환경변수가 비어 있으면 예외 없이 종료 코드 0으로 끝나 기존 Actions가 실패하지 않는다."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert notifier.main([]) == 0

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:TEST")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert notifier.main([]) == 0


class FakeResponse:
    """sendMessage 응답을 흉내 내는 테스트용 응답 객체."""

    def __init__(self, status_code: int, body: dict[str, Any]) -> None:
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body, ensure_ascii=False)

    def json(self) -> dict[str, Any]:
        return self._body


class FakeSession:
    """정해진 응답을 순서대로 돌려주는 테스트용 세션."""

    def __init__(self, responses: list[FakeResponse]) -> None:
        self.responses = responses
        self.sent: list[dict[str, Any]] = []

    def post(self, url: str, json: dict[str, Any], timeout: int) -> FakeResponse:  # noqa: A002 - requests 시그니처 맞춤
        self.sent.append(json)
        return self.responses.pop(0)


def test_전송_429응답은_재시도후_성공(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 요청 제한 응답을 받으면 retry_after만큼 기다렸다가 다시 보내 성공 처리한다."""
    monkeypatch.setattr(notifier.time, "sleep", lambda seconds: None)
    session = FakeSession(
        [
            FakeResponse(429, {"ok": False, "parameters": {"retry_after": 3}}),
            FakeResponse(200, {"ok": True, "result": {"message_id": 1}}),
        ]
    )
    assert notifier.send_message(session, "123:TEST", "-100123456", "<b>테스트</b>") is True  # type: ignore[arg-type]
    assert len(session.sent) == 2
    assert session.sent[0]["parse_mode"] == "HTML"


def test_전송_API오류는_실패반환(monkeypatch: pytest.MonkeyPatch) -> None:
    """토큰 오류 같은 4xx 응답은 재시도 없이 실패로 처리한다(중복 발송 방지)."""
    monkeypatch.setattr(notifier.time, "sleep", lambda seconds: None)
    session = FakeSession([FakeResponse(401, {"ok": False, "description": "Unauthorized"})])
    assert notifier.send_message(session, "bad", "-100123456", "테스트") is False  # type: ignore[arg-type]
    assert len(session.sent) == 1
