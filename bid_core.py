#!/usr/bin/env python3
"""
경기도 공공입찰(전 공종·전 기관) 도메인 공통 모듈.

주요 기능:
- 환경변수 및 .env 파일 안전 로드
- 표준 로거 초기화
- 경기도 소재 기관(교육청·지자체·공공기관) 공고 판별 및 기관구분·업무구분·공종 분류
- 우선순위(관내 소액 등) 분류
- A값 및 낙찰하한율 반영 ±3% 투찰가 옵션 계산
- 공공데이터포털(G2B) 물품·용역·공사 API 호출, 인증/만료 오류 감지, 자동 재시도 및 기초금액 보완

기존 `is_goe_mech()`(경기도교육청 기계설비 전용 필터)는 하위 호환을 위해 그대로 두고,
수집기는 `is_gyeonggi_bid()`로 경기도 전 기관·전 공종을 적재한다.
"""

from __future__ import annotations

import logging
import math
import os
import re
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
OP_THNG = "getBidPblancListInfoThng02"
OP_THNG_BSIS = "getBidPblancListInfoThngBsisAmount02"
OP_SERVC = "getBidPblancListInfoServc02"
OP_SERVC_BSIS = "getBidPblancListInfoServcBsisAmount02"
# 참가가능지역(지역제한) 정보 오퍼레이션 — 공고번호·차수 단위 조회
OP_PRTCPT_RGN = "getBidPblancListInfoPrtcptPsblRgn02"

# 업무구분(입찰 구분) 상수와 구분별 (목록 오퍼레이션, 기초금액 오퍼레이션) 매핑
BID_TYPE_CNSTWK = "공사"
BID_TYPE_THNG = "물품"
BID_TYPE_SERVC = "용역"
DEFAULT_BID_TYPES: tuple[str, ...] = (BID_TYPE_CNSTWK, BID_TYPE_THNG, BID_TYPE_SERVC)
BID_TYPE_OPS: dict[str, tuple[str, str]] = {
    BID_TYPE_CNSTWK: (OP_CNSTWK, OP_BSIS),
    BID_TYPE_THNG: (OP_THNG, OP_THNG_BSIS),
    BID_TYPE_SERVC: (OP_SERVC, OP_SERVC_BSIS),
}

# 대분류(업종) 상수
MAIN_CATEGORY_MECH = "기계설비"
MAIN_CATEGORY_ELEC = "전기"
MAIN_CATEGORY_COMM = "통신"
MAIN_CATEGORY_FIRE = "소방"
MAIN_CATEGORY_CIVIL = "건축·토목"
MAIN_CATEGORY_LAND = "조경·기타"
MAIN_CATEGORY_GOODS = "물품"
MAIN_CATEGORY_SERVC = "용역"
MAIN_CATEGORY_ORDER: tuple[str, ...] = (
    MAIN_CATEGORY_MECH,
    MAIN_CATEGORY_ELEC,
    MAIN_CATEGORY_COMM,
    MAIN_CATEGORY_FIRE,
    MAIN_CATEGORY_CIVIL,
    MAIN_CATEGORY_LAND,
    MAIN_CATEGORY_GOODS,
    MAIN_CATEGORY_SERVC,
)

# 기관구분 상수
AGENCY_GROUP_GOE = "경기도교육청"
AGENCY_GROUP_LOCAL = "경기도·지자체"
AGENCY_GROUP_OTHER = "기타 경기도 기관"
AGENCY_GROUP_ORDER: tuple[str, ...] = (
    AGENCY_GROUP_GOE,
    AGENCY_GROUP_LOCAL,
    AGENCY_GROUP_OTHER,
)

# API 조회 및 네트워크 상수
API_PAGE_SIZE = 900
BSIS_PAGE_SIZE = 20
API_TIMEOUT_CNSTWK_SEC = 25
API_TIMEOUT_BSIS_SEC = 15
MAX_API_RETRIES = 3
RETRY_BACKOFF_SEC = 1.5
# 재시도 대기(초)는 1.5 → 3.0 → 6.0 … 지수 백오프로 늘리되 이 값을 넘지 않는다.
RETRY_BACKOFF_MAX_SEC = 12.0
MAX_SINGLE_WINDOW_DAYS = 6
DEFAULT_SYNC_DAYS = 12
RETENTION_DAYS = 14

# 참가 가능 지역(지역제한) 유형 상수
REGION_LIMIT_NATIONWIDE = "전국"          # 지역제한 없음(전국)
REGION_LIMIT_GYEONGGI = "경기도 전체"      # 경기도 단위 제한(어느 경기도 시·군도 참가 가능)
REGION_LIMIT_CITY = "시·군 제한"           # 특정 시·군 단위 제한
REGION_LIMIT_OTHER = "타 시·도"            # 경기도 외 지역 제한
REGION_LIMIT_UNKNOWN = "미확인"            # 아직 지역제한 정보를 확보하지 못함
REGION_LIMIT_ORDER: tuple[str, ...] = (
    REGION_LIMIT_NATIONWIDE,
    REGION_LIMIT_GYEONGGI,
    REGION_LIMIT_CITY,
    REGION_LIMIT_OTHER,
    REGION_LIMIT_UNKNOWN,
)
# '경기도 전체'를 가리키는 선택 값(웹 UI·API 공통)
MY_REGION_GYEONGGI = "경기도 전체"

# 기초금액 보완 상태 값 (공고별 재조회 이력 관리용)
BSIS_STATUS_CONFIRMED = "confirmed"            # 기초금액 확보
BSIS_STATUS_PENDING = "pending"                # 아직 확보 못함(재조회 대기)
BSIS_STATUS_UNPUBLISHED = "unpublished"        # 발주기관 미공개(재조회 한도 소진)
BSIS_STATUS_NOT_APPLICABLE = "not_applicable"  # 취소공고·수의시담 등 조회 대상 아님
BSIS_STATUS_LABELS: dict[str, str] = {
    BSIS_STATUS_CONFIRMED: "기초금액 확보",
    BSIS_STATUS_PENDING: "기초금액 재조회 중",
    BSIS_STATUS_UNPUBLISHED: "기초금액 미공개",
    BSIS_STATUS_NOT_APPLICABLE: "기초금액 없음(취소·수의시담)",
}

# 금액 구간 및 낙찰하한율(%) 상수
# 지방계약법 시행령 제25조 제1항 제5호 업종별 소액 수의계약 한도 (기초금액 = 추정가격 * 1.1 환산 기준)
SMALL_BID_LIMIT_WON = 220_000_000
SMALL_BID_LIMIT_GENERAL_CNSTWK = 440_000_000  # 종합공사(건축·토목): 추정가격 4억 이하
SMALL_BID_LIMIT_SPEC_CNSTWK = 220_000_000     # 전문공사(기계설비·조경 등): 추정가격 2억 이하
SMALL_BID_LIMIT_ETC_CNSTWK = 176_000_000      # 전기·통신·소방공사: 추정가격 1.6억 이하
SMALL_BID_LIMIT_GOODS_SERVC = 110_000_000     # 물품·용역: 추정가격 1억 이하
EST_PRICE_10EOK = 1_000_000_000
EST_PRICE_50EOK = 5_000_000_000
EST_PRICE_100EOK = 10_000_000_000
VAT_DIVISOR = 1.1
VAT_MULTIPLIER = 1.1
PERCENT_DIVISOR = 100.0

LWLT_UNDER_10EOK = 89.745
LWLT_10_TO_50EOK = 88.745
LWLT_50_TO_100EOK = 87.495
LWLT_100_TO_300EOK = 81.995
# 물품·용역 참고 하한율(공고문 sucsfbidLwltRate가 없을 때만 사용)
LWLT_GOODS_SMALL = 90.0
LWLT_GOODS_GENERAL = 88.0
NOTICE_AMOUNT_LIMIT_WON = 230_000_000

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
    "envrnmntCnsrvtnCst",
)

# 경기도 31개 시·군 (기관·지역 판별용)
GYEONGGI_CITIES: tuple[str, ...] = (
    "수원시", "성남시", "의정부시", "안양시", "부천시", "광명시", "평택시", "안산시",
    "고양시", "과천시", "구리시", "남양주시", "오산시", "시흥시", "군포시", "의왕시",
    "하남시", "용인시", "파주시", "이천시", "안성시", "김포시", "화성시", "광주시",
    "양주시", "포천시", "동두천시", "여주시", "연천군", "가평군", "양평군",
)
# 기관명에 '시'·'군' 없이 붙는 경우(예: 파주교육지원청)를 잡기 위한 어간
GYEONGGI_CITY_STEMS: tuple[str, ...] = tuple(
    city[:-1] for city in GYEONGGI_CITIES
) + ("동두천양주",)
# 경기도 외 시·도 기관 판별 토큰 (전국 공고가 섞이는 것을 막는다)
OTHER_REGION_TOKENS: tuple[str, ...] = (
    "서울특별시", "부산광역시", "대구광역시", "인천광역시", "광주광역시", "대전광역시",
    "울산광역시", "세종특별자치시", "강원특별자치도", "충청북도", "충청남도",
    "전북특별자치도", "전라남도", "전라북도", "경상북도", "경상남도", "제주특별자치도",
    # 축약·개편 명칭(2026년 전남·광주 통합 등)
    "강원도", "전남광주통합특별시", "전남광주", "전라남북도", "제주도",
    "서울시", "부산시", "대구시", "인천시", "대전시", "울산시", "충북", "충남", "경북", "경남",
)

# 경기도 공공기관(공사·공단·재단 등) 표시 키워드 — 시·군청과 구분한다.
PUBLIC_CORP_MARKERS: tuple[str, ...] = (
    "재단", "공사", "공단", "진흥원", "연구원", "의료원", "대학교", "대학", "병원",
    "청소년", "시설관리", "도시개발", "테크노파크", "문화원", "체육회", "협회", "조합",
    "농협", "버스", "철도", "관광공사",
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

# 대분류별 키워드 가중치 (공사 공고명·주공종명 기준, 높은 점수 업종으로 분류)
MAIN_CATEGORY_KEYWORDS: dict[str, tuple[tuple[str, int], ...]] = {
    MAIN_CATEGORY_MECH: (
        ("기계설비", 5), ("기계가스", 5), ("기계공사", 3), ("가스설비", 2), ("가스배관", 2),
        ("냉난방", 2), ("공조", 2), ("보일러", 2), ("환기", 2), ("저수조", 2), ("급탕", 2),
        ("에어컨", 2), ("ghp", 2), ("ehp", 2), ("급수", 1), ("배관", 1), ("위생", 1),
        ("가스", 1),
    ),
    MAIN_CATEGORY_FIRE: (
        ("소방", 3), ("스프링클러", 3), ("화재", 2), ("소화", 2), ("경보설비", 2),
    ),
    MAIN_CATEGORY_ELEC: (
        ("전기공사", 3), ("전기설비", 3), ("수배전", 3), ("변압기", 2), ("태양광", 2),
        ("전기", 1), ("배전", 1), ("조명", 1), ("전력", 1), ("충전", 1), ("발전", 1),
    ),
    MAIN_CATEGORY_COMM: (
        ("통신공사", 3), ("정보통신", 3), ("cctv", 2), ("네트워크", 2), ("통신", 1),
        ("방송", 1), ("무선", 1), ("출입통제", 1), ("lan", 1),
    ),
    MAIN_CATEGORY_CIVIL: (
        ("건축", 2), ("신축", 2), ("증축", 2), ("개축", 2), ("리모델링", 2), ("토목", 2),
        ("상하수도", 2), ("도로", 1), ("하천", 1), ("교량", 1), ("오수", 1), ("우수", 1),
        ("포장", 1), ("옹벽", 1), ("배수", 1), ("단열", 1), ("지붕", 1), ("창호", 1),
        ("방수", 1), ("도장", 1), ("보수", 1), ("철거", 1), ("해체", 1),
    ),
    MAIN_CATEGORY_LAND: (
        ("조경", 3), ("수목", 2), ("식재", 2), ("잔디", 2), ("정원", 2), ("운동장", 2),
        ("우레탄", 2), ("트랙", 1), ("펜스", 1), ("휀스", 1), ("담장", 1), ("조형물", 1),
    ),
}

# 대분류별 세부 공종 키워드 (표시·필터용)
SECTOR_KEYWORDS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    MAIN_CATEGORY_ELEC: (
        ("수배전·전력", ("수배전", "변압기", "배전", "전력", "분전반")),
        ("조명·신재생", ("조명", "태양광", "발전", "충전", "led")),
    ),
    MAIN_CATEGORY_COMM: (
        ("정보통신", ("정보통신", "네트워크", "무선", "lan", "인터넷")),
        ("방송·CCTV", ("cctv", "방송", "영상", "출입통제")),
    ),
    MAIN_CATEGORY_FIRE: (
        ("소방시설", ("스프링클러", "소화설비", "옥내소화전", "소화배관")),
        ("화재경보", ("화재", "경보", "감지기")),
    ),
    MAIN_CATEGORY_CIVIL: (
        ("철거·해체", ("철거", "해체")),
        ("상하수도", ("상수도", "하수도", "오수", "우수", "배수", "정화조")),
        ("토목·도로", ("토목", "도로", "하천", "교량", "포장", "옹벽")),
    ),
    MAIN_CATEGORY_LAND: (
        ("조경", ("조경", "수목", "식재", "잔디", "정원", "운동장", "우레탄", "트랙")),
        ("기타공사", ("담장", "펜스", "휀스", "조형물")),
    ),
    MAIN_CATEGORY_GOODS: (
        ("컴퓨터·전산", ("컴퓨터", "노트북", "서버", "프린터", "소프트웨어", "태블릿", "전산")),
        ("가구·비품", ("가구", "책상", "의자", "사무용품", "칠판", "비품")),
        ("급식·주방", ("급식", "식자재", "주방", "조리", "냉장고")),
        ("전기·설비자재", ("전등", "케이블", "배관자재", "공구", "자재", "부품")),
        ("차량·장비", ("차량", "버스", "승용", "트럭", "굴착기", "장비")),
        ("의료·실험", ("의료", "실험", "약품", "시약", "기자재")),
        ("도서·교재", ("도서", "교재", "교과서", "도서구입")),
    ),
    MAIN_CATEGORY_SERVC: (
        ("청소·미화", ("청소", "미화", "방역", "소독")),
        ("시설관리", ("시설관리", "유지보수", "승강기", "설비관리")),
        ("경비·보안", ("경비", "보안", "경호")),
        ("설계·감리", ("설계", "감리", "측량", "컨설팅", "타당성")),
        ("학술·연구", ("연구", "학술", "분석", "평가")),
        ("교육·연수", ("교육", "연수", "강사", "프로그램 운영")),
        ("운송·물류", ("운송", "물류", "배송", "차량운행", "통학")),
        ("폐기물·환경", ("폐기물", "환경", "수질", "대기", "재활용")),
        ("급식·조리", ("급식", "조리", "식단")),
    ),
}

# 대분류별 기본 세부 공종 라벨
DEFAULT_SECTOR_LABELS: dict[str, str] = {
    MAIN_CATEGORY_MECH: "기계설비일반",
    MAIN_CATEGORY_ELEC: "전기일반",
    MAIN_CATEGORY_COMM: "통신일반",
    MAIN_CATEGORY_FIRE: "소방일반",
    MAIN_CATEGORY_CIVIL: "건축",
    MAIN_CATEGORY_LAND: "조경·기타",
    MAIN_CATEGORY_GOODS: "기타물품",
    MAIN_CATEGORY_SERVC: "일반용역",
}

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

    def __init__(
        self,
        message: str,
        is_auth_error: bool = False,
        is_network_error: bool = False,
    ) -> None:
        """예외 메시지와 인증 오류·일시 네트워크 불통 여부를 초기화한다."""
        super().__init__(message)
        self.is_auth_error = is_auth_error
        # 공공데이터포털 일시 접속 불통(ConnectTimeout·ReadTimeout·ConnectionError)으로 인한 실패인지 나타낸다.
        self.is_network_error = is_network_error


def is_transient_network_error(exc: BaseException | None) -> bool:
    """공공데이터포털 일시 접속 불통(ConnectTimeout·ReadTimeout·ConnectionError)인지 판별한다.

    requests.ConnectTimeout은 ConnectionError와 Timeout을 함께 상속하므로 이 둘만 확인하면
    세 가지 일시 네트워크 오류를 모두 덮는다. HTTP 응답 오류(HTTPError)나 JSON 파싱 오류(ValueError),
    인증/게이트웨이 오류(G2BApiError)는 일시 접속 불통이 아니므로 False다.
    """
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def retry_backoff_seconds(attempt: int) -> float:
    """재시도 회차(1부터)에 대한 지수 백오프 대기 시간(초)을 계산한다(상한 RETRY_BACKOFF_MAX_SEC)."""
    exponent = max(attempt - 1, 0)
    return min(RETRY_BACKOFF_SEC * (2 ** exponent), RETRY_BACKOFF_MAX_SEC)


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


def classify_agency_group(*agency_texts: str) -> str:
    """기관명 문자열들을 보고 경기도교육청 / 경기도·지자체 / 기타 경기도 기관을 판별한다.

    경기도와 무관한(타 시·도) 기관이면 빈 문자열을 반환한다.
    """
    compact = "".join(str(text or "").replace(" ", "") for text in agency_texts)
    if not compact:
        return ""
    if any(token in compact for token in OTHER_REGION_TOKENS):
        return ""
    has_gyeonggi = "경기도" in compact or compact.startswith("경기")
    has_city = any(city in compact for city in GYEONGGI_CITIES) or any(
        stem in compact for stem in GYEONGGI_CITY_STEMS
    )
    # 교육청·교육지원청·단위학교 직발주(경기도교육청 관할만)
    if "경기도교육청" in compact or "경기도교육감" in compact:
        return AGENCY_GROUP_GOE
    if ("교육청" in compact or "교육지원청" in compact) and (has_gyeonggi or has_city):
        return AGENCY_GROUP_GOE
    # 공사·공단·재단 등 출연기관은 시·군청과 구분해 '기타 경기도 기관'으로 둔다.
    if any(marker in compact for marker in PUBLIC_CORP_MARKERS):
        return AGENCY_GROUP_OTHER if (has_gyeonggi or has_city) else ""

    # 경기도청·의회·소방·경찰 등 광역 지자체
    if any(
        token in compact
        for token in (
            "경기도청", "경기도의회", "경기도소방", "경기도경찰", "경기도재난",
            "경기도북부", "경기도남부", "경기도건설본부",
        )
    ):
        return AGENCY_GROUP_LOCAL
    if compact == "경기도":
        return AGENCY_GROUP_LOCAL
    # 31개 시·군 본청·구청·사업소 및 시·군의회
    if has_city:
        return AGENCY_GROUP_LOCAL
    if has_gyeonggi:
        return AGENCY_GROUP_OTHER
    return ""


def is_gyeonggi_region(region_text: str) -> bool:
    """참가제한지역 문자열이 경기도(시·군 포함)를 가리키는지 확인한다."""
    compact = str(region_text or "").replace(" ", "")
    if not compact:
        return False
    if "경기도" in compact or "경기" == compact:
        return True
    return any(city in compact for city in GYEONGGI_CITIES)


def _split_region_tokens(*values: Any) -> list[str]:
    """지역 문자열(단일·콤마 구분·목록)을 공백을 정리한 토큰 목록으로 나눈다."""
    tokens: list[str] = []
    for value in values:
        if value is None:
            continue
        parts = value if isinstance(value, (list, tuple, set)) else re.split(r"[,;/|·\n]+", str(value))
        for part in parts:
            text = re.sub(r"\s+", " ", str(part or "")).strip()
            if text:
                tokens.append(text)
    return tokens


def _classify_region_token(text: str) -> tuple[str, str] | None:
    """지역 표기 1건을 (종류, 값)으로 분류한다.

    종류는 nationwide(제한없음)·gyeonggi(경기도 전체)·city(경기도 시·군)·other(경기도 외)이며,
    '경기도 파주시'처럼 광역명이 붙은 표기는 시·군 제한으로 본다.
    """
    compact = str(text or "").replace(" ", "").strip()
    if not compact:
        return None
    if compact in {"전국", "전국일원", "제한없음", "지역제한없음", "없음"}:
        return ("nationwide", "")
    # '광주광역시'처럼 경기도 외 광역단체가 먼저 걸리도록 시·군 판별보다 앞서 검사한다.
    if any(token in compact for token in OTHER_REGION_TOKENS):
        return ("other", compact)
    if compact in {"경기도", "경기", "경기도전체", "경기도일원"}:
        return ("gyeonggi", "")

    body = compact
    for prefix in ("경기도", "경기"):
        if body.startswith(prefix):
            body = body[len(prefix):]
            break
    if body in {"", "전체", "일원"}:
        return ("gyeonggi", "")
    for city in GYEONGGI_CITIES:
        if city in body:
            return ("city", city)
    # '파주'처럼 '시·군' 접미사가 빠진 표기
    for city in GYEONGGI_CITIES:
        stem = city[:-1]
        if len(stem) >= 2 and body == stem:
            return ("city", city)
    if "경기" in compact:
        return ("gyeonggi", "")
    return ("other", compact)


def region_joint_contract_note(joint_regions: Any = None, joint_rate: Any = None) -> str:
    """지역의무공동도급(공동도급의무지역·비율)을 짧은 비고 문구로 만든다.

    공동도급 의무지역은 '내 사무실 소재지' 제한이 아니라 공동수급 상대의 지역 조건이므로
    참가 가능 지역 판정에는 쓰지 않고 안내 문구로만 남긴다.
    """
    names = [token for token in _split_region_tokens(joint_regions) if token]
    if not names:
        return ""
    unique = list(dict.fromkeys(names))[:3]
    rate = str(joint_rate or "").strip()
    label = ", ".join(unique)
    return f"지역의무공동도급 {label}" + (f" {rate}%" if rate else "")


def normalize_region_limit(
    possible_regions: Any = None,
    limit_region: Any = None,
    limit_yn: Any = None,
    joint_regions: Any = None,
    joint_rate: Any = None,
) -> tuple[str, list[str], str]:
    """참가 가능 지역(지역제한)을 유형·허용 지역 목록·비고로 정규화한다.

    possible_regions(참가가능지역명)를 우선 쓰고, 없으면 limit_region(참가제한지역명)을 쓴다.
    둘 다 비어 있으면 bidPrtcptLmtYn(입찰참가제한여부)이 'N'일 때만 제한없음(전국)으로 본다.
    반환값은 (region_limit_type, eligible_regions, region_limit_note)이다.
    """
    tokens = _split_region_tokens(possible_regions) or _split_region_tokens(limit_region)
    classified = [entry for entry in (_classify_region_token(token) for token in tokens) if entry]
    note = region_joint_contract_note(joint_regions, joint_rate)

    kinds = [kind for kind, _ in classified]
    if "nationwide" in kinds:
        return (REGION_LIMIT_NATIONWIDE, [], note)
    if "gyeonggi" in kinds:
        return (REGION_LIMIT_GYEONGGI, ["경기도"], note)
    cities = list(dict.fromkeys(value for kind, value in classified if kind == "city"))
    if cities:
        return (REGION_LIMIT_CITY, cities, note)
    others = list(dict.fromkeys(value for kind, value in classified if kind == "other"))
    if others:
        return (REGION_LIMIT_OTHER, others[:4], note)

    if str(limit_yn or "").strip().upper() == "N":
        # 참가 제한(지역·업종) 자체가 없는 공고는 어디서든 참가할 수 있다.
        return (REGION_LIMIT_NATIONWIDE, [], note)
    return (REGION_LIMIT_UNKNOWN, [], note)


def normalize_my_region(my_region: Any) -> str:
    """내 소재지 선택 값을 표준 표기(경기도 전체 또는 31개 시·군)로 맞춘다."""
    text = str(my_region or "").replace(" ", "").strip()
    if not text:
        return ""
    if text in {"경기도", "경기", "경기도전체", "전체", MY_REGION_GYEONGGI}:
        return MY_REGION_GYEONGGI
    for city in GYEONGGI_CITIES:
        if text == city:
            return city
    for city in GYEONGGI_CITIES:
        if len(city) >= 3 and text == city[:-1]:
            return city
    return ""


def region_limit_matches(
    region_limit_type: Any,
    eligible_regions: Any,
    my_region: Any,
    include_unknown: bool = True,
) -> bool:
    """내 소재지 기준으로 해당 공고에 참가할 수 있는지 판단한다.

    - 제한없음(전국)·경기도 전체 공고는 어느 경기도 시·군을 골라도 참가 가능
    - 시·군 제한 공고는 그 시·군을 골랐을 때만 참가 가능
    - '경기도 전체'를 고르면 광역(경기도) 제한·제한없음만 참가 가능
    - 미확인 공고는 include_unknown일 때만 포함
    """
    my = normalize_my_region(my_region)
    if not my:
        return True
    rtype = str(region_limit_type or "").strip() or REGION_LIMIT_UNKNOWN
    regions = [str(value).strip() for value in (eligible_regions or []) if str(value).strip()]
    if rtype in (REGION_LIMIT_NATIONWIDE, REGION_LIMIT_GYEONGGI):
        return True
    if rtype == REGION_LIMIT_UNKNOWN:
        return include_unknown
    if my == MY_REGION_GYEONGGI:
        return "경기도" in regions
    return my in regions


def is_gyeonggi_bid(item: dict[str, Any]) -> bool:
    """공고가 경기도 소재 기관의 것이거나 경기도로 참가가 제한된 공고인지 판별한다.

    타 시·도 기관 공고는 전국 단위로 섞이지 않도록 제외한다(공고 파일 비대화 방지).
    """
    ntce_instt = str(item.get("ntceInsttNm") or "")
    dminstt = str(item.get("dminsttNm") or "")
    agency_text = f"{ntce_instt} {dminstt}"
    if classify_agency_group(agency_text):
        return True
    region = str(item.get("prtcptLmtRgnNm") or "")
    if is_gyeonggi_region(region):
        compact = agency_text.replace(" ", "")
        return not any(token in compact for token in OTHER_REGION_TOKENS)
    return False


def agency_group_for_item(item: dict[str, Any]) -> str:
    """공고의 기관구분을 반환한다(판별 불가하지만 경기도 공고면 '기타 경기도 기관')."""
    group = classify_agency_group(
        str(item.get("ntceInsttNm") or ""),
        str(item.get("dminsttNm") or ""),
    )
    if group:
        return group
    if is_gyeonggi_region(str(item.get("prtcptLmtRgnNm") or "")):
        return AGENCY_GROUP_OTHER
    return ""


def classify_main_category(title: str, bid_type: str = BID_TYPE_CNSTWK, raw_sector: str = "") -> str:
    """공고명·업무구분·주공종명으로 대분류(업종)를 분류한다."""
    if bid_type == BID_TYPE_THNG:
        return MAIN_CATEGORY_GOODS
    if bid_type == BID_TYPE_SERVC:
        return MAIN_CATEGORY_SERVC

    combined = f"{title} {raw_sector}".lower()
    best_category = ""
    best_score = 0
    for category in (
        MAIN_CATEGORY_MECH,
        MAIN_CATEGORY_FIRE,
        MAIN_CATEGORY_ELEC,
        MAIN_CATEGORY_COMM,
        MAIN_CATEGORY_CIVIL,
        MAIN_CATEGORY_LAND,
    ):
        score = sum(weight for keyword, weight in MAIN_CATEGORY_KEYWORDS[category] if keyword in combined)
        if score > best_score:
            best_score = score
            best_category = category
    return best_category or MAIN_CATEGORY_LAND


def classify_sector(title: str, main_category: str, raw_sector: str = "") -> str:
    """대분류에 맞는 세부 공종(표시·필터용) 라벨을 반환한다."""
    if main_category == MAIN_CATEGORY_MECH:
        return classify_mech_sector(title, raw_sector)
    combined = f"{title} {raw_sector}".lower()
    for label, keywords in SECTOR_KEYWORDS.get(main_category, ()):
        if any(keyword in combined for keyword in keywords):
            return label
    return DEFAULT_SECTOR_LABELS.get(main_category, main_category)


def default_lwlt_for(est_price: int, bid_type: str = BID_TYPE_CNSTWK) -> float:
    """업무구분·추정가격에 따른 참고 낙찰하한율(%)을 반환한다.

    공고문의 `sucsfbidLwltRate`가 있을 때는 그 값을 우선하므로 이 값은 보조 기준이다.
    """
    if bid_type in (BID_TYPE_THNG, BID_TYPE_SERVC):
        if 0 < est_price < NOTICE_AMOUNT_LIMIT_WON:
            return LWLT_GOODS_SMALL
        return LWLT_GOODS_GENERAL
    return default_lwlt(est_price)


def small_bid_limit_for(bid_type: str = "", main_category: str = "") -> int:
    """지방계약법 시행령 제25조 기준 업종·업무구분별 소액 수의계약 한도(기초금액 환산)를 반환한다."""
    if bid_type in (BID_TYPE_THNG, BID_TYPE_SERVC) or main_category in (
        MAIN_CATEGORY_GOODS,
        MAIN_CATEGORY_SERVC,
    ):
        return SMALL_BID_LIMIT_GOODS_SERVC
    if main_category == MAIN_CATEGORY_CIVIL:
        return SMALL_BID_LIMIT_GENERAL_CNSTWK
    if main_category in (MAIN_CATEGORY_ELEC, MAIN_CATEGORY_COMM, MAIN_CATEGORY_FIRE):
        return SMALL_BID_LIMIT_ETC_CNSTWK
    return SMALL_BID_LIMIT_SPEC_CNSTWK


def classify_priority(
    bssamt: int,
    region: str,
    agency: str,
    title: str,
    my_city: str = "파주시",
    neighbor_cities: list[str] | tuple[str, ...] = ("고양시", "김포시"),
    bid_type: str = "",
    main_category: str = "",
) -> tuple[int, str]:
    """기초금액(추정가격)과 지역·기관·업종 정보를 바탕으로 입찰 우선순위(1~3순위)를 분류한다."""
    def normalize_city(city_name: str) -> str:
        return city_name.replace("시", "").replace("군", "").strip()

    haystack = f"{region} {agency} {title}"
    small_limit = (
        small_bid_limit_for(bid_type=bid_type, main_category=main_category)
        if (bid_type or main_category)
        else SMALL_BID_LIMIT_WON
    )
    is_small = 0 < bssamt <= small_limit
    norm_my_city = normalize_city(my_city)

    if is_small and norm_my_city and norm_my_city in haystack:
        return PRIORITY_FIRST, f"1순위 ({my_city} 관내·소액)"
    if is_small and any(normalize_city(city) in haystack for city in neighbor_cities if normalize_city(city)):
        return PRIORITY_SECOND, "2순위 (인접 시·군 소액)"
    if is_small:
        return PRIORITY_SECOND, "2순위 (도내 소액)"
    limit_eok = f"{small_limit / 100_000_000:.1f}".rstrip("0").rstrip(".")
    return PRIORITY_THIRD, f"3순위 ({limit_eok}억 초과·광역)"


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
            # 응답 코드로 돌아온 오류(인증·입력범위 초과 등)는 다시 호출해도 같은 결과라 즉시 중단한다.
            raise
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

        wait_sec = retry_backoff_seconds(attempt)
        logger.info("G2B API 재시도 대기 %.1f초 후 (%d/%d) 다시 시도합니다.", wait_sec, attempt + 1, MAX_API_RETRIES)
        time.sleep(wait_sec)

    raise G2BApiError(
        f"나라장터 API 연결에 {MAX_API_RETRIES}회 연속 실패했습니다. "
        f"네트워크 상태 또는 공공데이터포털 서비스 상태를 확인해 주세요. (원인: {type(last_exc).__name__}: {last_exc})",
        is_network_error=is_transient_network_error(last_exc),
    ) from last_exc


def fetch_cnstwk_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """지정된 시작·종료 시각 구간의 나라장터 시설공사 입찰공고 목록을 전 페이지 수집한다."""
    return fetch_bid_window(
        session=session,
        api_key=api_key,
        start_dt=start_dt,
        end_dt=end_dt,
        logger=logger,
        bid_type=BID_TYPE_CNSTWK,
        api_budget=api_budget,
    )


def fetch_thng_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """지정된 구간의 나라장터 물품 입찰공고 목록을 전 페이지 수집한다."""
    return fetch_bid_window(
        session=session,
        api_key=api_key,
        start_dt=start_dt,
        end_dt=end_dt,
        logger=logger,
        bid_type=BID_TYPE_THNG,
        api_budget=api_budget,
    )


def fetch_servc_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """지정된 구간의 나라장터 용역 입찰공고 목록을 전 페이지 수집한다."""
    return fetch_bid_window(
        session=session,
        api_key=api_key,
        start_dt=start_dt,
        end_dt=end_dt,
        logger=logger,
        bid_type=BID_TYPE_SERVC,
        api_budget=api_budget,
    )


def fetch_bid_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    bid_type: str = BID_TYPE_CNSTWK,
    api_budget: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """업무구분(공사·물품·용역)에 맞는 오퍼레이션으로 입찰공고 목록을 전 페이지 수집한다.

    api_budget은 하루 API 호출 한도 보호를 위한 공유 카운터(`{"calls": n, "max": m}`)다.
    """
    operation = BID_TYPE_OPS.get(bid_type, BID_TYPE_OPS[BID_TYPE_CNSTWK])[0]
    bgn_str = start_dt.strftime("%Y%m%d%H%M")
    end_str = end_dt.strftime("%Y%m%d%H%M")
    rows: list[dict[str, Any]] = []
    page = 1

    while True:
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            logger.warning(
                "API 호출 예산(%d회)을 모두 사용해 %s 수집을 여기서 멈춥니다(다음 실행에서 이어집니다).",
                api_budget.get("max", 0),
                bid_type,
            )
            break
        if api_budget is not None:
            api_budget["calls"] = api_budget.get("calls", 0) + 1
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{operation}",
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

    logger.info("%s 공고 %d건 수집 (%s ~ %s)", bid_type, len(rows), bgn_str, end_str)
    return rows


def fetch_bsis_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    bid_type: str = BID_TYPE_CNSTWK,
    api_budget: dict[str, int] | None = None,
) -> dict[str, tuple[int, int]]:
    """기간 내 기초금액(A값 포함)을 업무구분별 기초금액 API로 한번에 모아 맵으로 만진다.

    공고번호-차수 키 → (기초금액, A값 합계). 공고별로 따로 호출하는 것보다 훨씬 적은 호출로 끝난다.
    """
    operation = BID_TYPE_OPS.get(bid_type, BID_TYPE_OPS[BID_TYPE_CNSTWK])[1]
    bgn_str = start_dt.strftime("%Y%m%d%H%M")
    end_str = end_dt.strftime("%Y%m%d%H%M")
    amounts: dict[str, tuple[int, int]] = {}
    page = 1

    while True:
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            logger.warning("API 호출 예산을 모두 사용해 %s 기초금액 수집을 멈춥니다.", bid_type)
            break
        if api_budget is not None:
            api_budget["calls"] = api_budget.get("calls", 0) + 1
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{operation}",
            params={
                "serviceKey": api_key,
                "numOfRows": API_PAGE_SIZE,
                "pageNo": page,
                "inqryDiv": "1",
                "inqryBgnDt": bgn_str,
                "inqryEndDt": end_str,
                "type": "json",
            },
            timeout_sec=API_TIMEOUT_BSIS_SEC,
            logger=logger,
        )
        body = response_obj.get("body") or {}
        items = extract_g2b_items(body)
        if not items:
            break
        for item in items:
            ntce_no = str(item.get("bidNtceNo") or "").strip()
            if not ntce_no:
                continue
            ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
            bssamt = parse_int(item.get("bssamt"))
            a_sum = sum(parse_int(item.get(field)) for field in A_VALUE_FIELDS)
            if bssamt > 0 or a_sum > 0:
                amounts[f"{ntce_no}-{ntce_ord}"] = (bssamt, a_sum)
        total_count = parse_int(body.get("totalCount"))
        if len(items) < API_PAGE_SIZE or len(amounts) >= total_count:
            break
        page += 1

    logger.info("%s 기초금액 %d건 확보", bid_type, len(amounts))
    return amounts


def fetch_bsis_detail(
    session: requests.Session,
    api_key: str,
    ntce_no: str,
    ntce_ord: str,
    logger: logging.Logger,
    bid_type: str = BID_TYPE_CNSTWK,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    api_budget: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    """공고 1건(차수)의 기초금액 상세를 조회해 일치하는 응답 항목을 돌려준다(없으면 None)."""
    if api_budget is not None:
        if api_budget.get("calls", 0) >= api_budget.get("max", 0):
            return None
        api_budget["calls"] = api_budget.get("calls", 0) + 1

    operation = BID_TYPE_OPS.get(bid_type, BID_TYPE_OPS[BID_TYPE_CNSTWK])[1]
    params: dict[str, Any] = {
        "serviceKey": api_key,
        "numOfRows": BSIS_PAGE_SIZE,
        "pageNo": 1,
        "inqryDiv": "2",
        "bidNtceNo": ntce_no,
        "type": "json",
    }
    # 기초금액 조회는 화면 명세상 조회기간이 필수인 경우가 있어 항상 함께 보낸다.
    ref_end = end_dt or datetime.now(KST)
    # 공공데이터포털 조회기간 제한(7일)을 넘지 않도록 기본값은 6일로 둔다.
    ref_start = start_dt or (ref_end - timedelta(days=6))
    params["inqryBgnDt"] = ref_start.strftime("%Y%m%d%H%M")
    params["inqryEndDt"] = ref_end.strftime("%Y%m%d%H%M")

    try:
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{operation}",
            params=params,
            timeout_sec=API_TIMEOUT_BSIS_SEC,
            logger=logger,
        )
    except G2BApiError as api_err:
        if api_err.is_auth_error:
            raise
        logger.warning(
            "기초금액 상세 조회 건너뜀 (공고번호=%s-%s): %s", ntce_no, ntce_ord, api_err
        )
        return None
    except Exception as exc:  # noqa: BLE001 - 네트워크/파싱 오류는 해당 건만 건너뛴다.
        logger.warning(
            "기초금액 상세 조회 건너뜀 (공고번호=%s-%s) [%s]: %s",
            ntce_no,
            ntce_ord,
            type(exc).__name__,
            exc,
        )
        return None

    b_items = extract_g2b_items(response_obj.get("body"))
    if not b_items:
        return None

    # 동일 공고차수(bidNtceOrd) 항목을 우선 선택하고, 없으면 최신 차수 항목을 사용한다.
    return next(
        (
            item
            for item in b_items
            if str(item.get("bidNtceOrd") or "").strip().zfill(3) == ntce_ord
        ),
        b_items[-1],
    )


def _collect_prtcpt_region(
    session: requests.Session,
    api_key: str,
    params: dict[str, Any],
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> tuple[dict[str, list[str]], bool]:
    """참가가능지역 API를 전 페이지 조회해 공고번호-차수별 지역명 목록으로 모은다.

    두 번째 반환값은 전체 페이지를 끝까지 읽었는지(완전 수집 여부)다.
    예산이 먼저 떨어지면 False가 되고, 그 구간의 '지역제한 없음' 판단에는 쓰지 않는다.
    """
    result: dict[str, list[str]] = {}
    page = 1
    complete = False
    while True:
        if api_budget is not None and api_budget.get("calls", 0) >= api_budget.get("max", 0):
            logger.warning("API 호출 예산을 모두 사용해 참가가능지역 조회를 멈춥니다.")
            break
        if api_budget is not None:
            api_budget["calls"] = api_budget.get("calls", 0) + 1
        response_obj = request_g2b_json(
            session=session,
            url=f"{BID_NOTICE_BASE}/{OP_PRTCPT_RGN}",
            params={
                "serviceKey": api_key,
                "numOfRows": API_PAGE_SIZE,
                "pageNo": page,
                "type": "json",
                **params,
            },
            timeout_sec=API_TIMEOUT_BSIS_SEC,
            logger=logger,
        )
        body = response_obj.get("body") or {}
        items = extract_g2b_items(body)
        if not items:
            complete = True
            break
        for item in items:
            ntce_no = str(item.get("bidNtceNo") or "").strip()
            region_name = str(item.get("prtcptPsblRgnNm") or "").strip()
            if not ntce_no or not region_name:
                continue
            ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
            bucket = result.setdefault(f"{ntce_no}-{ntce_ord}", [])
            if region_name not in bucket:
                bucket.append(region_name)
        total_count = parse_int(body.get("totalCount"))
        if len(items) < API_PAGE_SIZE or (total_count and page * API_PAGE_SIZE >= total_count):
            complete = True
            break
        page += 1
    return result, complete


def fetch_prtcpt_region_window(
    session: requests.Session,
    api_key: str,
    start_dt: datetime,
    end_dt: datetime,
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> tuple[dict[str, list[str]], bool]:
    """기간 내 공고의 참가가능지역(지역제한) 정보를 한 번에 모은다.

    참가가능지역 오퍼레이션은 공고차수(bidNtceOrd)를 필수로 요구하는 경우가 있어,
    먼저 차수 없이 조회하고 실패하면 000차수(최초 공고)로 한 번 더 시도한다.
    끝내 실패하면 빈 맵을 돌려주고 공고 수집은 그대로 계속한다.
    반환값은 (공고번호-차수별 지역명 목록, 구간 전체 수집 완료 여부)다.
    """
    base_params: dict[str, Any] = {
        "inqryDiv": "1",
        "inqryBgnDt": start_dt.strftime("%Y%m%d%H%M"),
        "inqryEndDt": end_dt.strftime("%Y%m%d%H%M"),
    }
    for ntce_ord in ("", "000"):
        params = dict(base_params)
        if ntce_ord:
            params["bidNtceOrd"] = ntce_ord
        try:
            collected, complete = _collect_prtcpt_region(session, api_key, params, logger, api_budget)
        except G2BApiError as err:
            if err.is_auth_error:
                raise
            logger.warning(
                "참가가능지역 조회를 건너뜁니다(차수 %s): %s",
                ntce_ord or "생략",
                err,
            )
            continue
        if collected or ntce_ord:
            logger.info(
                "참가가능지역 정보 %d건 확보 (%s ~ %s, 차수 %s, %s)",
                len(collected),
                base_params["inqryBgnDt"],
                base_params["inqryEndDt"],
                ntce_ord or "생략",
                "완전" if complete else "부분(예산 한도)",
            )
            # 차수를 지정해야만 응답하는 경우에는 000차수만 담기므로 '제한없음' 판단에 쓰지 않는다.
            return collected, complete and not ntce_ord
    return {}, False


def fetch_prtcpt_region_detail(
    session: requests.Session,
    api_key: str,
    ntce_no: str,
    ntce_ord: str,
    logger: logging.Logger,
    api_budget: dict[str, int] | None = None,
) -> list[str]:
    """공고 1건(차수)의 참가가능지역명 목록을 조회한다(조회구분 2)."""
    try:
        collected, _complete = _collect_prtcpt_region(
            session,
            api_key,
            {
                "inqryDiv": "2",
                "bidNtceNo": ntce_no,
                "bidNtceOrd": ntce_ord or "000",
            },
            logger,
            api_budget,
        )
    except G2BApiError as err:
        if err.is_auth_error:
            raise
        logger.warning("참가가능지역 상세 조회 실패(%s-%s): %s", ntce_no, ntce_ord, err)
        return []
    names: list[str] = []
    for values in collected.values():
        for value in values:
            if value not in names:
                names.append(value)
    return names


def resolve_bsis_amounts(
    detail: dict[str, Any] | None,
    bssamt: int = 0,
    a_val: int = 0,
) -> tuple[int, int]:
    """기초금액 상세 응답에서 기초금액·A값을 뽑아 이미 알고 있는 값과 합친다."""
    if not detail:
        return bssamt, a_val
    resolved_bssamt = bssamt or parse_int(detail.get("bssamt"))
    resolved_bssamt = resolved_bssamt or parse_int(detail.get("asignBdgtAmt"))
    a_sum = sum(parse_int(detail.get(field)) for field in A_VALUE_FIELDS)
    resolved_a_val = a_sum if a_sum > 0 else a_val
    return resolved_bssamt, resolved_a_val


def enrich_bsis_amount(
    session: requests.Session,
    api_key: str,
    ntce_no: str,
    ntce_ord: str,
    bssamt: int,
    a_val: int,
    logger: logging.Logger,
    bid_type: str = BID_TYPE_CNSTWK,
    start_dt: datetime | None = None,
    end_dt: datetime | None = None,
    api_budget: dict[str, int] | None = None,
) -> tuple[int, int]:
    """기초금액 또는 A값이 비어 있는 공고에 대해 기초금액 상세 API를 호출하여 보완한다."""
    if bssamt > 0 and a_val > 0:
        return bssamt, a_val
    detail = fetch_bsis_detail(
        session=session,
        api_key=api_key,
        ntce_no=ntce_no,
        ntce_ord=ntce_ord,
        logger=logger,
        bid_type=bid_type,
        start_dt=start_dt,
        end_dt=end_dt,
        api_budget=api_budget,
    )
    return resolve_bsis_amounts(detail, bssamt, a_val)


def classify_sub_categories(title: str, main_category: str, raw_sector: str = "") -> list[str]:
    """대분류에 해당하는 세부 공종 라벨을 모두 모아 목록으로 반환한다(첫 항목이 대표 공종)."""
    primary = classify_sector(title=title, main_category=main_category, raw_sector=raw_sector)
    combined = f"{title} {raw_sector}".lower()
    labels: list[str] = [primary]
    for label, keywords in SECTOR_KEYWORDS.get(main_category, ()):
        if label in labels:
            continue
        if any(keyword in combined for keyword in keywords):
            labels.append(label)
    return labels


def is_cancelled_notice(item: dict[str, Any]) -> bool:
    """공고종류명·공고명에 '취소'가 있으면 취소공고로 본다."""
    combined = f"{item.get('ntceKindNm') or ''} {item.get('bidNtceNm') or ''}"
    return "취소" in combined


def is_direct_negotiation_notice(item: dict[str, Any]) -> bool:
    """입찰방식이 전자시담(수의시담)인 공고인지 확인한다(계약대상자 외 참가 불가)."""
    method = str(item.get("bidMethdNm") or "").strip()
    return "시담" in method


def is_participable_notice(item: dict[str, Any]) -> bool:
    """일반 업체가 실제로 투찰할 수 있는 공고인지 판단한다(취소공고·수의시담 제외)."""
    if is_cancelled_notice(item):
        return False
    if is_direct_negotiation_notice(item):
        return False
    return True


def estimate_bssamt_from_presmpt(presmpt: int) -> int:
    """기초금액이 공개되지 않은 공고의 참고 금액(추정가격+부가세)을 계산한다.

    기초금액 공개 공고의 실제 값은 추정금액과 같거나 사정률만큼 차이가 나므로,
    이 값은 '참고용 추정'으로만 쓰고 실제 기초금액으로 저장하지 않는다.
    """
    if presmpt <= 0:
        return 0
    return presmpt + round(presmpt * (VAT_MULTIPLIER - 1))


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
    bid_type: str = BID_TYPE_CNSTWK,
    possible_regions: Any = None,
) -> dict[str, Any] | None:
    """나라장터 원본 공고 dict를 서비스 표준 공고 스키마로 변환한다.

    possible_regions에는 참가가능지역 API로 따로 받아 온 지역명 목록을 넘길 수 있다.
    """
    ntce_no = str(item.get("bidNtceNo") or "").strip()
    if not ntce_no:
        return None
    ntce_ord = str(item.get("bidNtceOrd") or "000").strip().zfill(3)
    bid_key = f"G2B-{ntce_no}-{ntce_ord}"
    presmpt = parse_int(item.get("presmptPrce")) or parse_int(item.get("asignBdgtAmt"))

    lwlt = parse_float(item.get("sucsfbidLwltRate"))
    if lwlt is None or not (0 < lwlt <= 100):
        est_price = presmpt or round(bssamt / VAT_DIVISOR)
        lwlt = default_lwlt_for(est_price, bid_type=bid_type)

    title = str(item.get("bidNtceNm") or "").strip()
    agency = str(item.get("dminsttNm") or item.get("ntceInsttNm") or "").strip()
    region = str(item.get("prtcptLmtRgnNm") or "경기도").strip()
    raw_sector = str(item.get("mainCnsttyNm") or "").strip()
    main_category = classify_main_category(title=title, bid_type=bid_type, raw_sector=raw_sector)
    base_amt = bssamt or presmpt
    prio, prio_label = classify_priority(
        bssamt=base_amt,
        region=region,
        agency=agency,
        title=title,
        my_city=my_city,
        neighbor_cities=neighbor_cities,
        bid_type=bid_type,
        main_category=main_category,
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
    sector_tag = classify_sector(title=title, main_category=main_category, raw_sector=raw_sector)
    sub_categories = classify_sub_categories(
        title=title, main_category=main_category, raw_sector=raw_sector
    )
    agency_group = agency_group_for_item(item)

    # 참가 가능 지역(지역제한): 참가가능지역명 > 참가제한지역명 > 입찰참가제한여부 순으로 판단한다.
    region_limit_type, eligible_regions, region_limit_note = normalize_region_limit(
        possible_regions=possible_regions if possible_regions else item.get("prtcptPsblRgnNm"),
        limit_region=item.get("prtcptLmtRgnNm"),
        limit_yn=item.get("bidPrtcptLmtYn"),
        joint_regions=(
            item.get("jntcontrctDutyRgnNm1"),
            item.get("jntcontrctDutyRgnNm2"),
            item.get("jntcontrctDutyRgnNm3"),
        ),
        joint_rate=item.get("rgnDutyJntcontrctRt"),
    )

    # 취소공고·수의시담은 기초금액이 공개되지 않고 일반 업체가 참여할 수도 없다.
    cancelled = is_cancelled_notice(item)
    participable = is_participable_notice(item)
    if bssamt > 0:
        bsis_status = BSIS_STATUS_CONFIRMED
    elif not participable:
        bsis_status = BSIS_STATUS_NOT_APPLICABLE
    else:
        bsis_status = BSIS_STATUS_PENDING
    bssamt_est = 0 if bssamt > 0 else estimate_bssamt_from_presmpt(presmpt)

    return {
        "source_system": "G2B",
        "bid_key": bid_key,
        "title": title,
        "agency": agency,
        "region": region,
        "region_limit_type": region_limit_type,
        "eligible_regions": eligible_regions,
        "region_limit_note": region_limit_note,
        "bid_type": bid_type,
        "main_category": main_category,
        "agency_group": agency_group,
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
        "sub_categories": sub_categories,
        "ntce_kind": ntce_kind,
        "bid_method": str(item.get("bidMethdNm") or "").strip(),
        "is_cancelled": 1 if cancelled else 0,
        "is_participable": 1 if participable else 0,
        "is_urgent": is_urgent,
        "is_revised": is_revised,
        "detail_url": str(item.get("bidNtceDtlUrl") or "").strip(),
        "options": calc_bid_options(bssamt, a_val, lwlt),
        "bssamt_est": bssamt_est,
        "bsis_status": bsis_status,
        "bsis_attempts": 0,
        "bsis_checked_at": "",
        "updated_at": updated_at,
    }
