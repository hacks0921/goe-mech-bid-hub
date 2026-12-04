#!/usr/bin/env python3
"""
경기도교육청 기계설비·가스공사 입찰 도메인 공통 모듈.

주요 기능:
- 환경변수 및 .env 파일 안전 로드
- 표준 로거 초기화
- 경기도교육청 산하 기계설비 공고 필터링 및 우선순위 분류
- A값 및 낙찰하한율 반영 ±3% 투찰가 옵션 계산
- 공공데이터포털(G2B) API 호출, 인증/만료 오류 감지, 자동 재시도 및 기초금액 보완
"""

from __future__ import annotations

import logging
import math
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

# 시간대 및 포맷 상수
KST_OFFSET_HOURS = 9
KST = timezone(timedelta(hours=KST_OFFSET_HOURS))
LOG_FORMAT = "[%(asctime)s] %(levelname)s - %(name)s - %(message)s"

# 공공데이터포털 나라장터 API 엔드포인트 상수
BID_NOTICE_BASE = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService02"
OP_CNSTWK = "getBidPblancListInfoCnstwk02"
OP_BSIS = "getBidPblancListInfoCnstwkBsisAmount02"

# API 조회 및 네트워크 상수
API_PAGE_SIZE = 900
BSIS_PAGE_SIZE = 20
API_TIMEOUT_CNSTWK_SEC = 25
API_TIMEOUT_BSIS_SEC = 15
MAX_API_RETRIES = 3
RETRY_BACKOFF_SEC = 1.5
MAX_SINGLE_WINDOW_DAYS = 6
DEFAULT_SYNC_DAYS = 12
RETENTION_DAYS = 14

# 금액 구간 및 낙찰하한율(%) 상수
SMALL_BID_LIMIT_WON = 220_000_000
EST_PRICE_10EOK = 1_000_000_000
EST_PRICE_50EOK = 5_000_000_000
EST_PRICE_100EOK = 10_000_000_000
VAT_DIVISOR = 1.1
PERCENT_DIVISOR = 100.0

LWLT_UNDER_10EOK = 89.745
LWLT_10_TO_50EOK = 88.745
LWLT_50_TO_100EOK = 87.495
LWLT_100_TO_300EOK = 81.995

# 사정률 옵션 상수 (보수안 / 표준안 / 상단안)
BID_OPTION_RATES: tuple[tuple[str, float], ...] = (
    ("보수안", 99.65),
    ("표준안", 100.05),
    ("상단안", 100.45),
)

# 우선순위 코드 상수
PRIORITY_FIRST = 1
PRIORITY_SECOND = 2
PRIORITY_THIRD = 3
PRIORITY_FALLBACK = 9

# A값 합산 대상 필드명 상수
A_VALUE_FIELDS: tuple[str, ...] = (
    "npnInsrprm",
    "mrfnHealthInsrprm",
    "odsnLngtrmrcprInsrprm",
    "rtrfundNon",
    "sftyMngcst",
    "sftyChckMngcst",
    "qltyMngcst",
)

# 경기도교육청 및 25개 교육지원청 키워드
GOE_KEYWORDS: tuple[str, ...] = (
    "경기도교육청",
    "수원교육지원청",
    "성남교육지원청",
    "의정부교육지원청",
    "안양과천교육지원청",
    "부천교육지원청",
    "광명교육지원청",
    "동두천양주교육지원청",
    "안산교육지원청",
    "고양교육지원청",
    "구리남양주교육지원청",
    "여주교육지원청",
    "화성오산교육지원청",
    "광주하남교육지원청",
    "양평교육지원청",
    "이천교육지원청",
    "용인교육지원청",
    "안성교육지원청",
    "김포교육지원청",
    "시흥교육지원청",
    "파주교육지원청",
    "연천교육지원청",
    "포천교육지원청",
    "가평교육지원청",
    "평택교육지원청",
    "군포의왕교육지원청",
)

# 기계설비 포함 및 타 공종 제외 키워드
INCLUDE_MECH: tuple[str, ...] = (
    "기계설비",
    "기계가스",
    "기계공사",
    "가스설비",
    "가스배관",
    "급식실 환기",
    "조리실 환기",
    "환기설비",
    "냉난방",
    "보일러",
    "급수배관",
    "공조",
)
EXCLUDE_OTHER: tuple[str, ...] = (
    "전기공사",
    "전기 공사",
    "소방공사",
    "소방설비공사",
    "통신공사",
    "건축공사",
    "철거공사",
    "철거 및",
    "부대공사",
)

# 공공데이터포털 인증/쿼터 에러 코드별 한국어 복구 안내
G2B_AUTH_ERROR_GUIDES: dict[str, str] = {
    "SERVICE_KEY_IS_NOT_REGISTERED_ERROR": (
        "등록되지 않은 공공데이터포털 API 인증키입니다. "
        "일반인증키(Decoding)가 정확히 설정되었는지 확인해 주세요."
    ),
    "DEADLINE_HAS_EXPIRED_ERROR": (
        "공공데이터포털 API 활용 기간(인증키 유효기간)이 만료되었습니다. "
        "공공데이터포털 마이페이지에서 활용 연장을 신청한 뒤 다시 시도해 주세요."
    ),
    "UNREGISTERED_IP_ERROR": (
        "허용되지 않은 IP에서의 API 호출입니다. 공공데이터포털 활용 설정의 IP 제한을 확인해 주세요."
    ),
    "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR": (
        "일일 API 트래픽 한도를 초과했습니다. 잠시 후 또는 자정 이후에 다시 실행해 주세요."
    ),
}


class G2BApiError(RuntimeError):
    """공공데이터포털 나라장터 API 호출 또는 인증 오류 예외 클래스."""

    def __init__(self, message: str, is_auth_error: bool = False) -> None:
        """예외 메시지와 인증 오류 여부를 초기화한다."""
        super().__init__(message)
        self.is_auth_error = is_auth_error


def load_dotenv_file(dotenv_path: Path | None = None) -> None:
    """로컬 .env 파일이 존재하면 아직 설정되지 않은 환경변수를 로드한다."""
    target = dotenv_path or Path(".env")
    if not target.is_file():
        return
    try:
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            clean_key = key.strip()
            clean_val = val.strip().strip('"').strip("'")
            if clean_key and clean_key not in os.environ:
                os.environ[clean_key] = clean_val
    except OSError:
        # 파일 읽기 권한 등의 문제가 있어도 프로세스 기동은 유지한다.
        pass


def configure_logger(name: str) -> logging.Logger:
    """표준 포맷과 실행 환경(APP_ENV)에 맞는 로그 레벨로 로거를 구성한다."""
    app_env = os.environ.get("APP_ENV", "production").strip().lower()
    level = logging.DEBUG if app_env in ("dev", "development", "local") else logging.INFO
    root_logger = logging.getLogger()
    if not root_logger.handlers:
        logging.basicConfig(level=level, format=LOG_FORMAT)
    logger = logging.getLogger(name)
    logger.setLevel(level)
    return logger


def parse_int(value: Any) -> int:
    """문자열·숫자 값을 안전하게 정수로 변환한다."""
    if value in (None, "", "-"):
        return 0
    try:
        return int(float(str(value).replace(",", "").strip()))
    except (ValueError, TypeError):
        return 0


def parse_float(value: Any) -> float | None:
    """문자열·숫자 값을 안전하게 실수로 변환하며 빈 값은 None을 반환한다."""
    if value in (None, "", "-"):
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (ValueError, TypeError):
        return None


def is_goe_mech(item: dict[str, Any]) -> bool:
    """공고 항목이 경기도교육청(산하 지원청 포함) 기계설비·가스 공고인지 판별한다."""
    agency = f"{item.get('ntceInsttNm') or ''} {item.get('dminsttNm') or ''}"
    if not any(keyword in agency for keyword in GOE_KEYWORDS):
        return False
    title = str(item.get("bidNtceNm") or "")
    if not any(keyword in title for keyword in INCLUDE_MECH):
        return False
    if any(excluded in title for excluded in EXCLUDE_OTHER):
        return ("기계설비" in title) or ("가스배관" in title)
    return True


def classify_priority(
    bssamt: int,
    region: str,
    agency: str,
    title: str,
    my_city: str = "파주시",
    neighbor_cities: list[str] | tuple[str, ...] = ("고양시", "김포시"),
) -> tuple[int, str]:
    """기초금액(추정가격)과 지역·기관 정보를 바탕으로 입찰 우선순위(1~3순위)를 분류한다."""
    def normalize_city(city_name: str) -> str:
        return city_name.replace("시", "").replace("군", "").strip()

    haystack = f"{region} {agency} {title}"
    is_small = 0 < bssamt <= SMALL_BID_LIMIT_WON
    norm_my_city = normalize_city(my_city)

    if is_small and norm_my_city and norm_my_city in haystack:
        return PRIORITY_FIRST, f"1순위 ({my_city} 관내·소액)"
    if is_small and any(normalize_city(city) in haystack for city in neighbor_cities if normalize_city(city)):
        return PRIORITY_SECOND, "2순위 (인접 시·군 소액)"
    if is_small:
        return PRIORITY_SECOND, "2순위 (도내 소액)"
    return PRIORITY_THIRD, "3순위 (2억 초과·광역)"


def default_lwlt(est_price: int) -> float:
    """추정가격 구간에 따른 기본 낙찰하한율(%)을 반환한다."""
    if est_price >= EST_PRICE_100EOK:
        return LWLT_100_TO_300EOK
    if est_price >= EST_PRICE_50EOK:
        return LWLT_50_TO_100EOK
    if est_price >= EST_PRICE_10EOK:
        return LWLT_10_TO_50EOK
    return LWLT_UNDER_10EOK


def calc_bid_options(bssamt: int, a_value: int, lwlt_rate: float) -> list[dict[str, Any]]:
    """기초금액, A값, 낙찰하한율을 기반으로 보수안·표준안·상단안 투찰가를 계산한다."""
    if bssamt <= 0:
        return []
    options: list[dict[str, Any]] = []
    for label, rate in BID_OPTION_RATES:
        planned_price = round(bssamt * (rate / PERCENT_DIVISOR))
        bid_price = math.ceil((planned_price - a_value) * (lwlt_rate / PERCENT_DIVISOR) + a_value)
        options.append({"label": label, "rate": rate, "price": bid_price})
    return options


def is_notice_closed(close_dt: str, now_kst: datetime | None = None) -> bool:
    """공고 마감일시 문자열을 현재 시각(KST)과 비교하여 마감 여부를 반환한다."""
    cleaned = (close_dt or "").strip()
    if not cleaned:
        return False
    ref_dt = now_kst or datetime.now(KST)
    ref_naive = ref_dt.astimezone(KST).replace(tzinfo=None) if ref_dt.tzinfo else ref_dt

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(cleaned[: len(fmt) + 2].strip(), fmt)
            if fmt == "%Y-%m-%d":
                parsed = parsed.replace(hour=23, minute=59, second=59)
            return parsed < ref_naive
        except ValueError:
            continue

    # 비표준 문자열일 경우 앞 16자리(YYYY-MM-DD HH:MM) 사전순 비교 폴백
    return cleaned[:16] < ref_naive.strftime("%Y-%m-%d %H:%M")


def notice_sort_key(notice: dict[str, Any], now_kst: datetime | None = None) -> tuple[int, int, str, str]:
    """진행 중 공고를 상단에, 마감된 공고를 하단에 배치하는 정렬 키를 생성한다."""
    closed_flag = 1 if is_notice_closed(str(notice.get("close_dt") or ""), now_kst=now_kst) else 0
    priority = int(notice.get("priority") or PRIORITY_FALLBACK)
    close_dt = str(notice.get("close_dt") or "") or "9999-99-99 99:99:99"
    bid_key = str(notice.get("bid_key") or "")
    return (closed_flag, priority, close_dt, bid_key)


def build_time_windows(now_kst: datetime, total_days: int = DEFAULT_SYNC_DAYS) -> list[tuple[datetime, datetime]]:
    """공공데이터포털 7일 조회 제한을 회피하기 위해 조회 기간을 안전한 구간들로 분할한다."""
    clamped_days = max(1, min(total_days, 30))
    end_cursor = now_kst.replace(second=0, microsecond=0)
    remaining_days = clamped_days
    windows: list[tuple[datetime, datetime]] = []

    while remaining_days > 0:
        span = min(remaining_days, MAX_SINGLE_WINDOW_DAYS - 1)
        start_cursor = (end_cursor - timedelta(days=span)).replace(hour=0, minute=0)
        windows.append((start_cursor, end_cursor))
        remaining_days -= span + 1
        end_cursor = start_cursor - timedelta(minutes=1)

    windows.reverse()
    return windows


def extract_g2b_items(body: dict[str, Any] | None) -> list[dict[str, Any]]:
    """G2B API 응답 body 내 items 구조를 일관된 dict 리스트로 정규화한다."""
    if not body or not isinstance(body, dict):
        return []
    raw_items = body.get("items")
    if not raw_items:
        return []
    if isinstance(raw_items, list):
        return [it for it in raw_items if isinstance(it, dict)]
    if isinstance(raw_items, dict):
        inner = raw_items.get("item")
        if isinstance(inner, list):
            return [it for it in inner if isinstance(it, dict)]
        if isinstance(inner, dict):
            return [inner]
        return [raw_items]
    return []


def _check_xml_error_response(text: str) -> None:
    """XML 형태로 반환된 공공데이터포털 인증키/쿼터 오류를 파싱하여 G2BApiError를 발생시킨다."""
    stripped = text.lstrip()
    if not stripped.startswith("<"):
        return
    try:
        root = ET.fromstring(stripped)
        reason_code = (root.findtext(".//returnReasonCode") or "").strip()
        auth_msg = (root.findtext(".//returnAuthMsg") or "").strip()
        err_msg = (root.findtext(".//errMsg") or "").strip()
    except ET.ParseError:
        return

    for key_code, guide in G2B_AUTH_ERROR_GUIDES.items():
        if key_code in auth_msg or key_code in err_msg:
            raise G2BApiError(f"{guide} (코드: {reason_code or auth_msg})", is_auth_error=True)

    if auth_msg or err_msg:
        raise G2BApiError(
            f"공공데이터포털 게이트웨이 오류 응답을 수신했습니다: {auth_msg or err_msg} (코드: {reason_code})",
            is_auth_error=reason_code in ("12", "20", "22", "30", "31", "32"),
        )


def request_g2b_json(
    session: requests.Session,
    url: str,
    params: dict[str, Any],
    timeout_sec: int,
    logger: logging.Logger,
) -> dict[str, Any]:
    """재시도, 인증 만료 감지, 한국어 에러 로깅을 포함하여 G2B JSON API를 안전하게 호출한다."""
    last_exc: Exception | None = None

    for attempt in range(1, MAX_API_RETRIES + 1):
        try:
            resp = session.get(url, params=params, timeout=timeout_sec)
            resp.raise_for_status()
            _check_xml_error_response(resp.text)

            data = resp.json()
            if "nkoneps.com.response.ResponseError" in data:
                err_hdr = data["nkoneps.com.response.ResponseError"].get("header") or {}
                raise G2BApiError(
                    f"나라장터 API 요청 오류: {err_hdr.get('resultMsg', '알 수 없는 오류')} "
                    f"(코드: {err_hdr.get('resultCode', '-')})"
                )

            response_obj = data.get("response")
            if not isinstance(response_obj, dict):
                raise G2BApiError(f"예상치 못한 나라장터 API 응답 형식입니다: {resp.text[:200]}")

            header = response_obj.get("header") or {}
            result_code = str(header.get("resultCode") or "00").strip()
            if result_code != "00":
                result_msg = str(header.get("resultMsg") or "상세 사유 없음").strip()
                raise G2BApiError(
                    f"나라장터 API 응답 실패 (코드 {result_code}): {result_msg}",
                    is_auth_error=result_code in ("12", "20", "22", "30", "31", "32"),
                )
            return response_obj

        except G2BApiError as api_err:
            logger.error("G2B API 오류 [%s]: %s", type(api_err).__name__, api_err)
            if api_err.is_auth_error or attempt == MAX_API_RETRIES:
                raise
            last_exc = api_err
        except (requests.RequestException, ValueError) as net_err:
            last_exc = net_err
            logger.warning(
                "G2B API 통신/파싱 재시도 (%d/%d) [%s]: %s",
                attempt,
                MAX_API_RETRIES,
                type(net_err).__name__,
                net_err,
            )
            if attempt == MAX_API_RETRIES:
                break

        time.sleep(RETRY_BACKOFF_SEC * attempt)

    raise G2BApiError(
        f"나라장터 API 연결에 {MAX_API_RETRIES}회 연속 실패했습니다. "
        f"네트워크 상태 또는 공공데이터포털 서비스 상태를 확인해 주세요. (원인: {type(last_exc).__name__}: {last_exc})"
    ) from last_exc


def fetch_cnstwk_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
) -> list[dict[str, Any]]:
    """지정된 시작·종료 시각 구간의 나라장터 시설공사 입찰공고 목록을 전 페이지 수집한다."""
    bgn_str = start_dt.strftime("%Y%m%d%H%M")
    end_str = end_dt.strftime("%Y%m%d%H%M")
    rows: list[dict[str, Any]] = []
    page = 1

    while True:
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{OP_CNSTWK}",
            params={
                "serviceKey": api_key,
                "numOfRows": API_PAGE_SIZE,
                "pageNo": page,
                "inqryDiv": "1",
                "inqryBgnDt": bgn_str,
                "inqryEndDt": end_str,
                "type": "json",
            },
            timeout_sec=API_TIMEOUT_CNSTWK_SEC,
            logger=logger,
        )
        body = response_obj.get("body") or {}
        items = extract_g2b_items(body)
        if not items:
            break
        rows.extend(items)
        total_count = parse_int(body.get("totalCount"))
        if len(rows) >= total_count or len(items) < API_PAGE_SIZE:
            break
        page += 1

    return rows


def enrich_bsis_amount(
    session: requests.Session,
    api_key: str,
    ntce_no: str,
    ntce_ord: str,
    bssamt: int,
    a_val: int,
    logger: logging.Logger,
) -> tuple[int, int]:
    """기초금액 또는 A값이 비어 있는 공고에 대해 기초금액 상세 API를 호출하여 보완한다."""
    if bssamt > 0 and a_val > 0:
        return bssamt, a_val

    try:
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{OP_BSIS}",
            params={
                "serviceKey": api_key,
                "numOfRows": BSIS_PAGE_SIZE,
                "pageNo": 1,
                "inqryDiv": "2",
                "bidNtceNo": ntce_no,
                "type": "json",
            },
            timeout_sec=API_TIMEOUT_BSIS_SEC,
            logger=logger,
        )
        b_items = extract_g2b_items(response_obj.get("body"))
        if not b_items:
            return bssamt, a_val

        # 동일 공고차수(bidNtceOrd) 항목을 우선 선택하고, 없으면 최신 차수 항목을 사용한다.
        matched_item = next(
            (
                item
                for item in b_items
                if str(item.get("bidNtceOrd") or "").strip().zfill(3) == ntce_ord
            ),
            b_items[-1],
        )
        resolved_bssamt = bssamt or parse_int(matched_item.get("bssamt"))
        a_sum = sum(parse_int(matched_item.get(field)) for field in A_VALUE_FIELDS)
        resolved_a_val = a_sum if a_sum > 0 else a_val
        return resolved_bssamt, resolved_a_val
    except Exception as exc:
        logger.warning(
            "기초금액 상세 조회 건너뜀 (공고번호=%s-%s) [%s]: %s",
            ntce_no,
            ntce_ord,
            type(exc).__name__,
            exc,
        )
        return bssamt, a_val


def classify_mech_sector(title: str, raw_sector: str = "") -> str:
    """공고명과 주공종명을 바탕으로 인포21C 스타일 세부 기계설비 공종을 분류한다."""
    # 대업종 통합 명칭('기계설비·가스공사업', '기계가스')의 '가스'는 제외하고 실제 가스공사만 가스설비로 분류한다.
    cleaned_sector = (
        raw_sector.replace("기계설비·가스공사업", "")
        .replace("기계설비가스공사업", "")
        .replace("기계가스", "")
    )
    cleaned_title = title.replace("기계가스", "")
    combined = f"{cleaned_title} {cleaned_sector}"
    if any(kw in combined for kw in ("급식", "조리실", "환기", "후드")):
        return "급식·환기"
    if any(kw in combined for kw in ("냉난방", "공조", "에어컨", "GHP", "EHP")):
        return "냉난방·공조"
    if any(kw in combined for kw in ("가스", "가스시설")):
        return "가스설비"
    if any(kw in combined for kw in ("화장실", "급수", "배관", "보일러", "온수")):
        return "위생·배관·보일러"
    return "기계설비일반"


def classify_contract_method(title: str, raw_method: str = "", base_amount: int = 0) -> str:
    """계약체결방법명·공고명·금액 구간을 바탕으로 계약방식 약어(수의/제한/일반)를 반환한다."""
    combined = f"{raw_method} {title}"
    if any(kw in combined for kw in ("수의", "견적", "소액")):
        return "수의"
    if "제한" in combined:
        return "제한"
    if 0 < base_amount <= SMALL_BID_LIMIT_WON:
        return "수의"
    if base_amount > SMALL_BID_LIMIT_WON:
        return "제한"
    return "제한"


def normalize_g2b_notice(
    item: dict[str, Any],
    bssamt: int,
    a_val: int,
    my_city: str,
    neighbor_cities: list[str],
    updated_at: str,
) -> dict[str, Any] | None:
    """나라장터 원본 공고 dict를 서비스 표준 공고 스키마로 변환한다."""
    ntce_no = str(item.get("bidNtceNo") or "").strip()
    if not ntce_no:
        return None
    ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
    bid_key = f"G2B-{ntce_no}-{ntce_ord}"
    presmpt = parse_int(item.get("presmptPrce"))

    lwlt = parse_float(item.get("sucsfbidLwltRate"))
    if lwlt is None:
        est_price = presmpt or round(bssamt / VAT_DIVISOR)
        lwlt = default_lwlt(est_price)

    title = str(item.get("bidNtceNm") or "").strip()
    agency = str(item.get("dminsttNm") or item.get("ntceInsttNm") or "").strip()
    region = str(item.get("prtcptLmtRgnNm") or "경기도").strip()
    base_amt = bssamt or presmpt
    prio, prio_label = classify_priority(
        bssamt=base_amt,
        region=region,
        agency=agency,
        title=title,
        my_city=my_city,
        neighbor_cities=neighbor_cities,
    )
    ntce_kind = str(item.get("ntceKindNm") or "").strip()
    is_revised = 1 if (ntce_ord != "000" or "변경" in ntce_kind or "정정" in title) else 0
    is_urgent = 1 if ("긴급" in ntce_kind or "긴급" in title) else 0
    close_dt = str(item.get("bidClseDt") or "").strip()
    open_dt = str(item.get("opengDt") or "").strip()
    notice_dt = str(item.get("bidNtceDt") or item.get("rgstDt") or "").strip()
    contract_method = classify_contract_method(
        title=title,
        raw_method=str(item.get("cntrctCnclsMthdNm") or "").strip(),
        base_amount=base_amt,
    )
    sector_tag = classify_mech_sector(
        title=title,
        raw_sector=str(item.get("mainCnsttyNm") or "").strip(),
    )

    return {
        "source_system": "G2B",
        "bid_key": bid_key,
        "title": title,
        "agency": agency,
        "region": region,
        "close_dt": close_dt,
        "open_dt": open_dt,
        "notice_dt": notice_dt,
        "bssamt": bssamt,
        "presmpt_prce": presmpt,
        "a_value": a_val,
        "lwlt_rate": lwlt,
        "priority": prio,
        "priority_label": prio_label,
        "contract_method": contract_method,
        "sector_tag": sector_tag,
        "is_urgent": is_urgent,
        "is_revised": is_revised,
        "detail_url": str(item.get("bidNtceDtlUrl") or "").strip(),
        "options": calc_bid_options(bssamt, a_val, lwlt),
        "updated_at": updated_at,
    }
