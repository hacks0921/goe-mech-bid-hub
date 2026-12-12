#!/usr/bin/env python3
"""
경기도 공공입찰(전 기관·전 공종) 신규 입찰공고 텔레그램 알림 발송기 (GitHub Actions용).

주요 동작:
- 직전 커밋(HEAD:docs/data.json)과 현재 워킹트리(docs/data.json)를 비교해 신규 공고만 추려냄
- docs/notified_ids.json에 발송 이력을 남겨 같은 공고의 중복 발송을 방지
- HTML 포맷 메시지 + 인라인 버튼(입찰 비서 바로가기 / 나라장터 공고 원문)으로 전송
- 공사·물품·용역, 타기관 공고도 모두 알리되 메시지에 [구분 · 공종]과 기관구분을 표시
- 신규 공고가 10건을 넘으면 상위 10건만 개별 발송하고 나머지는 공종·기관별 요약 1건으로 묶어 발송
- TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID가 없으면 안내 로그만 남기고 정상 종료(exit 0)

사용법:
    python notify_telegram.py            # 실제 전송 (토큰 미설정 시 안내 후 종료 0)
    python notify_telegram.py --dry-run  # 전송 없이 발송 예정 메시지 출력
    python notify_telegram.py --strict   # 전송 실패 시 종료 코드 1 반환
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from bid_core import (
    AGENCY_GROUP_ORDER,
    BID_TYPE_CNSTWK,
    KST,
    MAIN_CATEGORY_ORDER,
    classify_agency_group,
    classify_main_category,
    configure_logger,
    is_notice_closed,
    load_dotenv_file,
    notice_sort_key,
    parse_int,
)

load_dotenv_file()
logger = configure_logger("goe_bid_notifier")

# 파일 경로 및 외부 URL 상수
DATA_PATH = Path("docs/data.json")
NOTIFIED_PATH = Path("docs/notified_ids.json")
WEB_APP_URL = "https://hacks0921.github.io/goe-mech-bid-hub/"
TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"

# 발송 정책 상수
MAX_INDIVIDUAL_MESSAGES = 10
FIRST_RUN_LIMIT = 3
SEND_INTERVAL_SEC = 1.0
TELEGRAM_TIMEOUT_SEC = 15
MAX_SEND_RETRIES = 2
MAX_RETRY_AFTER_SEC = 30
MAX_NOTIFIED_IDS = 3000
SUMMARY_TITLE_LIMIT = 10
SUMMARY_TITLE_LENGTH = 60

# 요일 표기 상수 (월요일 시작)
WEEKDAY_NAMES = ("월", "화", "수", "목", "금", "토", "일")


def load_payload(data_path: Path | None = None) -> dict[str, Any]:
    """워킹트리의 docs/data.json을 읽어온다. 파일이 없거나 깨졌으면 빈 dict를 반환한다."""
    data_path = data_path or DATA_PATH
    if not data_path.exists():
        logger.warning("데이터 파일이 없습니다: %s", data_path)
        return {}
    try:
        payload = json.loads(data_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("데이터 파일 로드 실패 [%s]: %s", type(exc).__name__, exc)
        return {}
    if not isinstance(payload, dict):
        logger.warning("데이터 파일 형식이 올바르지 않습니다(최상위가 객체가 아님): %s", data_path)
        return {}
    return payload


def load_head_payload(data_path: Path | None = None) -> dict[str, Any] | None:
    """직전 커밋의 docs/data.json(`git show HEAD:...`)을 읽어온다. 없으면 None을 반환한다."""
    data_path = data_path or DATA_PATH
    try:
        result = subprocess.run(
            ["git", "show", f"HEAD:{data_path.as_posix()}"],
            capture_output=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("직전 커밋 데이터를 읽지 못했습니다. 최초 실행으로 간주합니다 [%s]: %s", type(exc).__name__, exc)
        return None
    if result.returncode != 0:
        logger.info("직전 커밋에 %s가 없습니다. 최초 실행으로 간주합니다.", data_path.as_posix())
        return None
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("직전 커밋 데이터 형식 오류 [%s]: %s", type(exc).__name__, exc)
        return None
    return payload if isinstance(payload, dict) else None


def load_notified_ids(notified_path: Path | None = None) -> set[str]:
    """지금까지 발송한 공고 키 목록(docs/notified_ids.json)을 읽어온다."""
    notified_path = notified_path or NOTIFIED_PATH
    if not notified_path.exists():
        return set()
    try:
        payload = json.loads(notified_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("발송 이력 파일 로드 실패 [%s]: %s", type(exc).__name__, exc)
        return set()
    ids = payload.get("ids") if isinstance(payload, dict) else payload
    if not isinstance(ids, list):
        return set()
    return {str(item).strip() for item in ids if str(item).strip()}


def save_notified_ids(
    sent_ids: set[str],
    current_keys: set[str],
    notified_path: Path | None = None,
    now_kst: datetime | None = None,
) -> bool:
    """발송 이력을 저장한다. 현재 수집 목록에 남아 있는 키와 이번 발송 키만 남겨 파일을 작게 유지한다."""
    notified_path = notified_path or NOTIFIED_PATH
    kept = (sent_ids & current_keys) | sent_ids
    trimmed = sorted(kept)[-MAX_NOTIFIED_IDS:]
    previous = load_notified_ids(notified_path=notified_path)
    if previous == set(trimmed):
        return False
    payload = {
        "updated_at": (now_kst or datetime.now(KST)).strftime("%Y-%m-%d %H:%M KST"),
        "ids": trimmed,
    }
    try:
        notified_path.parent.mkdir(parents=True, exist_ok=True)
        notified_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("발송 이력 저장 실패 [%s]: %s", type(exc).__name__, exc)
        return False
    return True


def notice_key(item: dict[str, Any]) -> str:
    """공고 항목의 고유 키를 반환한다(bid_key 우선, 구 스키마의 bid_no·공고번호 대응)."""
    for field in ("bid_key", "bid_no", "bidNtceNo"):
        value = str(item.get(field) or "").strip()
        if value:
            return value
    return ""


def notice_url(item: dict[str, Any]) -> str:
    """공고 원문 URL을 반환한다(detail_url 우선, 구 스키마의 url 대응)."""
    return str(item.get("detail_url") or item.get("url") or "").strip()


def is_valid_http_url(url: str) -> bool:
    """http/https 스킴과 호스트를 갖춘 유효한 링크인지 확인한다."""
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def is_notice_open(item: dict[str, Any], now_kst: datetime | None = None) -> bool:
    """이미 마감된 공고인지 확인한다(마감일시 경과 또는 is_closed=1)."""
    if parse_int(item.get("is_closed")) == 1:
        return False
    return not is_notice_closed(str(item.get("close_dt") or ""), now_kst=now_kst)


def select_new_items(
    current_items: list[dict[str, Any]],
    baseline_keys: set[str],
    notified_ids: set[str],
    now_kst: datetime | None = None,
) -> list[dict[str, Any]]:
    """현재 공고 중 직전 커밋·발송 이력에 없고 아직 마감되지 않은 신규 공고를 우선순위·마감 순으로 반환한다."""
    fresh: list[dict[str, Any]] = []
    for item in current_items:
        if not isinstance(item, dict):
            continue
        key = notice_key(item)
        if not key or key in baseline_keys or key in notified_ids:
            continue
        # 취소공고·수의시담은 알릴 실제 입찰 기회가 아니다.
        if parse_int(item.get("is_cancelled")) == 1 or item.get("is_participable") in (0, "0"):
            continue
        if not is_notice_open(item, now_kst=now_kst):
            continue
        fresh.append(item)
    fresh.sort(key=lambda entry: notice_sort_key(entry, now_kst=now_kst))
    return fresh


def escape_html(text: Any) -> str:
    """텔레그램 HTML 파싱 모드에서 깨지지 않도록 특수문자를 이스케이프한다."""
    return (
        str(text if text is not None else "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def format_amount(amount: int) -> str:
    """금액을 '27,184,000원 (2,718만 4,000원)' 형태로 읽기 쉽게 표기한다."""
    if amount <= 0:
        return "미공개"
    eok, remainder = divmod(amount, 100_000_000)
    man, won = divmod(remainder, 10_000)
    parts: list[str] = []
    if eok:
        parts.append(f"{eok:,}억")
    if man:
        parts.append(f"{man:,}만")
    if won:
        parts.append(f"{won:,}")
    short = " ".join(parts) + "원" if parts else ""
    return f"{amount:,}원 ({short})" if short and short != f"{amount:,}원" else f"{amount:,}원"


def format_close_dt(close_dt: str, now_kst: datetime | None = None) -> str:
    """마감일시를 '12/01(화) 10:00 (2시간 30분 남음)' 형태로 표기한다."""
    cleaned = (close_dt or "").strip()
    if not cleaned:
        return "미정"
    parsed: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(cleaned[: len(fmt) + 2].strip(), fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        return cleaned

    if parsed.year == (now_kst or datetime.now(KST)).year:
        label = f"{parsed.month:02d}/{parsed.day:02d}({WEEKDAY_NAMES[parsed.weekday()]}) {parsed:%H:%M}"
    else:
        label = f"{parsed:%Y-%m-%d}({WEEKDAY_NAMES[parsed.weekday()]}) {parsed:%H:%M}"

    remaining = format_remaining(parsed, now_kst=now_kst)
    return f"{label} ({remaining})" if remaining else label


def format_remaining(close_at: datetime, now_kst: datetime | None = None) -> str | None:
    """마감까지 남은 시간을 '2일 3시간 남음' 형태로 반환한다(이미 지났으면 None)."""
    ref_dt = now_kst or datetime.now(KST)
    ref_naive = ref_dt.astimezone(KST).replace(tzinfo=None) if ref_dt.tzinfo else ref_dt
    delta_sec = int((close_at - ref_naive).total_seconds())
    if delta_sec <= 0:
        return None
    days, rest = divmod(delta_sec, 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes = rest // 60
    if days:
        return f"{days}일 {hours}시간 남음"
    if hours:
        return f"{hours}시간 {minutes}분 남음"
    return f"{max(minutes, 1)}분 남음"


def standard_option(item: dict[str, Any]) -> dict[str, Any] | None:
    """투찰가 옵션 중 표준안을 반환한다(없으면 첫 옵션)."""
    options = item.get("options") or []
    if not isinstance(options, list):
        return None
    candidates = [opt for opt in options if isinstance(opt, dict)]
    for opt in candidates:
        if str(opt.get("label") or "").strip() == "표준안":
            return opt
    return candidates[0] if candidates else None


def resolve_bid_labels(item: dict[str, Any]) -> tuple[str, str, str]:
    """공고의 (업무구분, 대분류, 기관구분) 라벨을 반환한다(구 데이터는 제목으로 추론)."""
    bid_type = str(item.get("bid_type") or BID_TYPE_CNSTWK).strip() or BID_TYPE_CNSTWK
    main_category = str(item.get("main_category") or "").strip()
    if not main_category:
        main_category = classify_main_category(str(item.get("title") or ""), bid_type)
    agency_group = str(item.get("agency_group") or "").strip()
    if not agency_group:
        agency_group = classify_agency_group(str(item.get("agency") or "")) or "기타"
    return bid_type, main_category, agency_group


def display_kind_label(item: dict[str, Any], bid_type: str, main_category: str) -> str:
    """메시지에 보여 줄 '[구분 · 공종]' 라벨을 만든다.

    물품·용역은 대분류가 구분과 같으므로 세부 공종(예: 컴퓨터·전산, 청소·미화)을 보여 준다.
    """
    sector = str(item.get("sector_tag") or "").strip()
    if main_category == bid_type and sector:
        return f"{bid_type} · {sector}"
    return f"{bid_type} · {main_category}"


def build_message(
    item: dict[str, Any],
    index: int = 1,
    total: int = 1,
    now_kst: datetime | None = None,
    note: str | None = None,
) -> str:
    """공고 1건에 대한 텔레그램 HTML 메시지 본문을 만든다."""
    bid_type, main_category, agency_group = resolve_bid_labels(item)
    kind_label = escape_html(display_kind_label(item, bid_type, main_category))
    heading = "🔔 <b>새 입찰공고</b>" if total <= 1 else f"🔔 <b>새 입찰공고</b> ({index}/{total})"
    lines = [
        f"{heading} · [{kind_label}]",
        "",
        f"<b>{escape_html(item.get('title') or '(제목 없음)')}</b>",
        "",
        f"🏢 수요기관: {escape_html(item.get('agency') or '미상')}",
        f"🏛 기관구분: {escape_html(agency_group)}",
        f"📍 지역: {escape_html(item.get('region') or '미상')}",
        f"💰 기초금액: {format_amount(parse_int(item.get('bssamt')))}",
        f"⏰ 마감: {format_close_dt(str(item.get('close_dt') or ''), now_kst=now_kst)}",
        f"🏷 우선순위: {escape_html(item.get('priority_label') or '-')}",
    ]

    option = standard_option(item)
    if option and parse_int(option.get("price")) > 0:
        rate = option.get("rate")
        rate_text = f" · 사정률 {rate}%" if rate not in (None, "") else ""
        lines.append(f"🎯 추천(표준안) 투찰가: <b>{parse_int(option.get('price')):,}원</b>{escape_html(rate_text)}")
    else:
        lines.append("🎯 추천(표준안) 투찰가: 기초금액 미공개로 산출 불가")
    if parse_int(item.get("is_revised")) == 1:
        lines.append("♻️ 정정공고")

    if note:
        lines.extend(["", f"ℹ️ {escape_html(note)}"])
    return "\n".join(lines)


def build_reply_markup(item: dict[str, Any]) -> dict[str, Any]:
    """인라인 버튼(입찰 비서 바로가기 / 나라장터 공고 원문) JSON을 만든다."""
    buttons: list[dict[str, str]] = [{"text": "🔍 입찰 비서에서 바로 보기", "url": WEB_APP_URL}]
    url = notice_url(item)
    if is_valid_http_url(url):
        buttons.append({"text": "📄 나라장터 공고 보기", "url": url})
    return {"inline_keyboard": [buttons]}


def build_summary_message(items: list[dict[str, Any]], total_new: int) -> str:
    """개별 발송에서 밀린 나머지 신규 공고를 공종·기관별로 묶은 요약 메시지로 만든다."""
    category_counts = Counter(resolve_bid_labels(item)[1] for item in items)
    group_counts = Counter(resolve_bid_labels(item)[2] for item in items)
    category_text = " · ".join(
        f"{name} {category_counts[name]}"
        for name in MAIN_CATEGORY_ORDER
        if category_counts.get(name)
    )
    group_text = " · ".join(
        f"{name} {group_counts[name]}" for name in AGENCY_GROUP_ORDER if group_counts.get(name)
    )
    other_categories = sum(
        count for name, count in category_counts.items() if name not in MAIN_CATEGORY_ORDER
    )
    other_groups = sum(count for name, count in group_counts.items() if name not in AGENCY_GROUP_ORDER)
    lines = [f"➕ <b>신규 공고 {len(items)}건 추가</b>", ""]
    if category_text or other_categories:
        lines.append(f"📊 공종별: {escape_html(category_text)}" + (f" · 기타 {other_categories}" if other_categories else ""))
    if group_text or other_groups:
        lines.append(f"🏛 기관별: {escape_html(group_text)}" + (f" · 기타 {other_groups}" if other_groups else ""))
    lines.append("")
    for item in items[:SUMMARY_TITLE_LIMIT]:
        title = str(item.get("title") or "(제목 없음)")
        if len(title) > SUMMARY_TITLE_LENGTH:
            title = title[:SUMMARY_TITLE_LENGTH] + "…"
        price = parse_int(item.get("bssamt"))
        price_text = f" · {price:,}원" if price > 0 else ""
        bid_type, main_category, _ = resolve_bid_labels(item)
        kind_text = f"[{display_kind_label(item, bid_type, main_category)}] "
        lines.append(f"• {escape_html(kind_text + title)}{escape_html(price_text)}")
    if len(items) > SUMMARY_TITLE_LIMIT:
        lines.append(f"• 외 {len(items) - SUMMARY_TITLE_LIMIT}건")
    lines.extend(
        [
            "",
            f"이번 회차 신규 공고는 모두 {total_new}건이며, 마감이 급한 상위 {MAX_INDIVIDUAL_MESSAGES}건은 따로 보냈습니다.",
            "👉 전체 목록은 입찰 비서에서 확인하세요.",
        ]
    )
    return "\n".join(lines)


def send_message(
    session: requests.Session,
    token: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    logger_obj: Any = None,
) -> bool:
    """텔레그램 sendMessage API로 메시지를 보낸다. 429 응답은 안내된 시간만큼 기다려 재시도한다."""
    log = logger_obj or logger
    url = TELEGRAM_API_URL.format(token=token)
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    for attempt in range(MAX_SEND_RETRIES + 1):
        try:
            response = session.post(url, json=payload, timeout=TELEGRAM_TIMEOUT_SEC)
        except requests.RequestException as exc:
            log.error("텔레그램 전송 요청 실패(%d/%d) [%s]: %s", attempt + 1, MAX_SEND_RETRIES + 1, type(exc).__name__, exc)
            if attempt < MAX_SEND_RETRIES:
                time.sleep(SEND_INTERVAL_SEC)
            continue

        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError:
                body = {}
            if body.get("ok"):
                return True
            log.error("텔레그램 응답 오류: %s", body.get("description") or response.text[:200])
            return False

        if response.status_code == 429:
            wait_sec = SEND_INTERVAL_SEC
            try:
                wait_sec = int(response.json().get("parameters", {}).get("retry_after", wait_sec))
            except (ValueError, AttributeError, TypeError):
                pass
            wait_sec = max(1, min(wait_sec, MAX_RETRY_AFTER_SEC))
            log.warning("텔레그램 요청 제한(429): %d초 대기 후 재시도합니다.", wait_sec)
            time.sleep(wait_sec)
            continue

        log.error("텔레그램 전송 실패 HTTP %s: %s", response.status_code, response.text[:300])
        return False

    log.error("텔레그램 전송을 %d회 시도했으나 실패했습니다.", MAX_SEND_RETRIES + 1)
    return False


def notify(dry_run: bool = False) -> dict[str, Any]:
    """신규 공고를 추려 메시지를 만들어 전송하고, 발송 결과 요약을 반환한다."""
    now_kst = datetime.now(KST)
    payload = load_payload()
    current_items = [item for item in (payload.get("items") or []) if isinstance(item, dict)]
    current_keys = {notice_key(item) for item in current_items if notice_key(item)}
    if not current_items:
        logger.warning("현재 수집된 공고가 없어 알림을 보내지 않습니다.")
        return {"sent": 0, "failed": 0, "skipped": 0, "reason": "no_items"}

    head_payload = load_head_payload()
    notified_ids = load_notified_ids()
    first_run = head_payload is None and not notified_ids
    baseline_keys: set[str] = set(notified_ids)
    if head_payload is not None:
        baseline_keys |= {
            notice_key(item)
            for item in (head_payload.get("items") or [])
            if isinstance(item, dict) and notice_key(item)
        }

    new_items = select_new_items(current_items, baseline_keys, notified_ids, now_kst=now_kst)
    if not new_items:
        logger.info("신규 공고가 없어 알림을 보내지 않습니다. (현재 %d건, 기준 %d건)", len(current_items), len(baseline_keys))
        return {"sent": 0, "failed": 0, "skipped": 0, "reason": "no_new_items"}

    note: str | None = None
    if first_run and len(new_items) > FIRST_RUN_LIMIT:
        total_new = len(new_items)
        new_items = new_items[:FIRST_RUN_LIMIT]
        note = f"첫 실행이라 마감이 급한 {FIRST_RUN_LIMIT}건만 보냈습니다(전체 신규 {total_new}건)."

    individual = new_items[:MAX_INDIVIDUAL_MESSAGES]
    overflow = new_items[MAX_INDIVIDUAL_MESSAGES:]
    total_new = len(new_items)

    messages: list[tuple[str, dict[str, Any] | None, dict[str, Any]]] = []
    for position, item in enumerate(individual, start=1):
        messages.append(
            (
                build_message(item, index=position, total=total_new, now_kst=now_kst, note=note),
                build_reply_markup(item),
                item,
            )
        )
    if overflow:
        messages.append((build_summary_message(overflow, total_new), {"inline_keyboard": [[{"text": "🔍 입찰 비서에서 바로 보기", "url": WEB_APP_URL}]]}, {}))

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    if dry_run:
        for text, markup, _ in messages:
            print("-----")
            print(text)
            print(json.dumps(markup, ensure_ascii=False))
        logger.info("[dry-run] 신규 공고 %d건에 대해 메시지 %d건을 생성했습니다(전송하지 않음).", total_new, len(messages))
        return {"sent": 0, "failed": 0, "skipped": total_new, "reason": "dry_run"}

    if not token or not chat_id:
        logger.info(
            "텔레그램 알림 건너뜀: %s가 비어 있습니다. 설정 방법 - ①텔레그램 @BotFather에서 봇 생성 후 토큰 발급, "
            "②봇과 대화(또는 채널에 봇 추가) 후 chat_id 확인, ③GitHub 저장소 Settings > Secrets and variables > Actions에 "
            "TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 등록. (신규 공고 %d건 대기 중)",
            "TELEGRAM_BOT_TOKEN" if not token else "TELEGRAM_CHAT_ID",
            len(new_items),
        )
        return {"sent": 0, "failed": 0, "skipped": len(new_items), "reason": "missing_config"}

    sent_keys: set[str] = set()
    failed = 0
    with requests.Session() as session:
        for position, (text, markup, item) in enumerate(messages, start=1):
            ok = send_message(session, token, chat_id, text, reply_markup=markup)
            if ok:
                key = notice_key(item)
                if key:
                    sent_keys.add(key)
                logger.info("텔레그램 발송 완료 (%d/%d): %s", position, len(messages), item.get("title") or "요약 메시지")
            else:
                failed += 1
            if position < len(messages):
                time.sleep(SEND_INTERVAL_SEC)

    if sent_keys:
        save_notified_ids(notified_ids | sent_keys, current_keys, now_kst=now_kst)

    logger.info(
        "텔레그램 알림 종료: 신규 %d건 / 메시지 %d건 / 성공 %d건 / 실패 %d건",
        total_new,
        len(messages),
        len(sent_keys),
        failed,
    )
    return {"sent": len(sent_keys), "failed": failed, "skipped": 0, "reason": "ok"}


def main(argv: list[str] | None = None) -> int:
    """CLI 진입점: 환경변수를 확인하고 신규 공고 알림을 발송한다."""
    args = list(sys.argv[1:] if argv is None else argv)
    dry_run = "--dry-run" in args
    strict = "--strict" in args

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not dry_run and (not token or not chat_id):
        logger.info(
            "텔레그램 알림을 건너뜁니다(정상 종료): %s가 비어 있습니다. 토큰을 등록하기 전에도 수집 작업은 그대로 동작합니다.",
            "TELEGRAM_BOT_TOKEN" if not token else "TELEGRAM_CHAT_ID",
        )
        return 0

    try:
        result = notify(dry_run=dry_run)
    except Exception as exc:  # 알림 실패가 공고 수집·커밋을 막지 않도록 예외를 흡수한다.
        logger.critical("알림 처리 중 예기치 못한 오류 [%s]: %s | 복구 방법: 상세 로그를 확인해 주세요.", type(exc).__name__, exc, exc_info=True)
        return 1 if strict else 0

    if strict and result.get("failed"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
