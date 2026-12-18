# 경기도 입찰 허브 (Gyeonggi Bid Hub)
경기도 전 기관(경기도교육청·교육지원청·각급 학교, 경기도청·31개 시군청, 경기도 공사·공단·출연기관)에서 발주하는 **공사·물품·용역** 입찰공고를 조달청 나라장터(G2B) API로 자동 수집하고, 사용자가 원하는 업종·기관·지역만 골라 보도록 필터를 제공하며, A값 반영 ±3% 투찰가(보수안·표준안·상단안)를 즉시 계산하는 입찰 지원 서비스입니다.

> 저장소·배포 주소는 기존 `goe-mech-bid-hub` 이름을 그대로 씁니다. `app.py`(FastAPI 사내 서버)도 `docs/data.json`과 같은 전 공종·전 기관 스키마로 동작하며, 기존 `goe_bid_web.db`는 `init_db()`의 컬럼 마이그레이션으로 그대로 이어서 씁니다.

## 주요 기능
- **전 공종 수집**: 공사(`getBidPblancListInfoCnstwk02`)·물품(`getBidPblancListInfoThng02`)·용역(`getBidPblancListInfoServc02`)을 함께 수집하고, 업무구분별로 실패해도 나머지 구분 수집은 계속됩니다.
- **전 기관 수집**: `ntceInsttNm`·`dminsttNm`·`prtcptLmtRgnNm`으로 경기도 공고를 판별해 타 시·도 공고가 섞이지 않게 하고, 각 공고에 기관구분(`경기도교육청` / `경기도·지자체` / `기타 경기도 기관`)을 부여합니다.
- **업종 분류**: 대분류 `기계설비`·`전기`·`통신`·`소방`·`건축·토목`·`조경·기타`·`물품`·`용역`과 세부 공종(예: 급식·환기, 수배전·전력, 방송·CCTV)을 공고명·주공종명으로 분류합니다.
- **사용자 선택형 필터**: 공고 구분·업종·기관구분·교육지원청·지역·계약방식·긴급·A값·마감 필터를 조합하고, 고른 조건은 브라우저 `localStorage`에 저장되어 다음 접속에도 그대로 보입니다. `전체 초기화` 버튼으로 한 번에되돌립니다.
- **참가 가능 지역(지역제한) 필터**: 나라장터 참가가능지역정보(`getBidPblancListInfoPrtcptPsblRgn02`)·참가제한지역명·입찰참가제한여부를 합쳐 공고마다 `region_limit_type`(`전국` / `경기도 전체` / `시·군 제한` / `타 시·도` / `미확인`)과 `eligible_regions`(예: `["파주시"]`)를 정규화해 저장합니다. 내 소재지를 파주시로 고르면 **전국·경기도 전체·파주시 제한** 공고만 남고 고양시 제한 공고는 빠지며, 공고 카드·표·CSV에 지역제한 배지가 표시됩니다. 지역제한 정보를 아직 못 받은 공고는 `미확인` 배지로 두고 매 주기 마감 임박 순으로 자동 보완합니다(호출 예산 내).
- **텔레그램 알림**: 신규 공고를 구분·공종·기관구분과 함께 알리고, 10건 초과분은 공종별·기관별 건수로 묶어 요약합니다.
- 기초금액 및 A값(국민연금·건강보험·안전관리비 등 7개 법정비용 합산) 자동 보완 조회 (호출 예산 내에서만)
- **기초금액 미확보 공고 자동 재조회**: 주기 동기화마다 `bssamt == 0`인 저장 공고(마감 전 공고 우선)를 다시 조회해 채우고, 공고별로 시도 횟수·마지막 조회 시각을 남겨 같은 공고를 무한 재호출하지 않습니다. 취소공고·수의시담처럼 원래 기초금액이 없는 공고는 `bsis_status=not_applicable`로, 여러 번 조회해도 없으면 `unpublished`(발주기관 미공개)로 확정합니다. 미확보 공고에는 추정가격 기반 참고금액(`bssamt_est`)만 별도로 담고 `bssamt`는 0으로 둡니다.
- **참여 불가 공고 구분**: 공고종류가 취소공고이거나 입찰방식이 전자시담(수의시담)인 공고는 `is_cancelled`·`is_participable=0`으로 표시해 목록 배지(취소·참여불가)와 텔레그램 알림에서 제외합니다.
- 관내 시·군(`MY_CITY`) 및 인접 시·군(`NEIGHBOR_CITIES`) 기준 1~3순위 자동 분류
- 진행 중 공고 상단 배치 및 마감된 공고 자동 숨김/구분 표시
- 학교장터(S2B) 및 기관 자체 공고 수동 등록 및 투찰 상태·메모 관리
- 발주처(교육지원청)별 실제 사정률 분포 배지 — 2026-01-30(낙찰하한율 개정 시행일) 이후 개찰 결과 546건을 기관별로 집계한 구간 분포·중위·집중 구간·낙찰률·1순위 여유를 카드에서 바로 확인
- 동가(같은 금액) 회피 미세 분산 — 표준안 100.05%에 +0.003~0.017%p만 더해 소수점 셋째 자리까지 비튼 투찰가 제안(즉석 계산기·공고 카드)
- 순공사원가 98% 실격 방어선 — 공고문의 「기초금액 중 순공사원가」를 예정가격 기준으로 환산해 98% 기준선·실질 최저선(낙찰하한가와 비교)·안전 최저 사정률을 계산하고, 기준선 미만 투찰안에 경고 배지 표시
- 내 투찰함 · 개찰 복기 — 내가 낸 투찰가·사정률을 공고별로 이 브라우저(localStorage)에 저장하고, 공고번호로 실제 개찰 결과(예정가격·낙찰하한가·1순위)와 대조해 사정률 오차·순위 차이·무효 여부를 카드로 복기
- 업종별 개찰 통계 — 한국입찰 상세검색(업종 전체)으로 받은 경기도교육청 2026년 전 업종 개찰 4,349건(2026-01-30 이후 4,233건)을 기계설비·전기·통신·소방·건축·토목·조경·기타 6개 업종군으로 나눠 사정률 분포·낙찰률·성공 여유를 보여 주고, 업종 칩을 누르면 그 업종만 필터
- 두 가지 배포 모드 지원: GitHub Pages 정적 배포(`docs/` + GitHub Actions) 및 FastAPI 사내 웹 서버(`app.py` + SQLite)

## 낙찰하한율 기준
- 공고문의 `sucsfbidLwltRate`가 있으면 그 값을 우선합니다.
- 없을 때 공사는 2026 개정 구간값(10억 미만 89.745%, 10~50억 88.745%, 50~100억 87.495%, 100억 이상 81.995%), 물품·용역은 고시금액(2.3억) 기준 소액 90.0%·일반 88.0% 참고값을 씁니다.

## 프로젝트 구조
- `bid_core.py`: 공고 판별·기관구분·업종/공종 분류, 우선순위 분류, 투찰가 산식, 나라장터 API 재시도 및 인증 오류 검증 공통 모듈
- `fetch_bids.py`: GitHub Actions 정적 배포용 수집기 (공사·물품·용역 -> `docs/data.json` 생성, 무변동 시 빈 커밋 방지)
- `docs/`: GitHub Pages 정적 웹 대시보드 (`index.html`, `data.json`, `agency_stats.json`, `guide.html`)
- `build_agency_stats.py`: 개찰 결과 CSV → `docs/agency_stats.json`(HTTP) / `docs/agency_stats.js`(file:// 폴백) 기관별 사정률 통계 생성기
- `build_awards.py`: 개찰 결과 CSV → `docs/awards.json`(HTTP) / `docs/awards.js`(file:// 폴백) 내 투찰함 복기용 개찰 결과 데이터 생성기
- `data/`: 기관·업종 통계 원본 개찰 결과 CSV — `hkbid-경기도교육청-입찰결과-2026-전체.csv`(한국입찰 경기도교육청 전 업종, 2026-01-02~2026-12-18 4,349건 중 2026-01-30 이후 4,233건 집계, 건축·토목 1,621·전기 913·기계설비 756·통신 474·조경·기타 329·소방 256), 구 `hkbid-…-백테스팅용.csv`(576건, 계정 업종 설정 기준)도 보존
- `app.py`: 사내 공유용 FastAPI + SQLite 단일 웹 서버 애플리케이션
- `tests/`: 핵심 도메인 로직, 수집기 및 FastAPI 엔드포인트 단위 테스트
- `tests/check_hub_logic.py`: `docs/index.html` 홈 화면(전 공종·기관 현황 요약) 렌더 로직을 DOM 스텁 + QuickJS로 검증(Node.js 없이 실행)
- `tests/check_index_render.js`: 홈·공고 리스트·시뮬레이션·계산기를 Node.js 스텁으로 검증(전 공종 필터·지역제한 필터·localStorage 저장/복원 포함)

## 로컬 실행 방법
### 환경변수 설정
`.env.example` 파일을 복사하여 `.env` 파일을 생성하고 공공데이터포털 일반인증키를 입력합니다.
```powershell
Copy-Item .env.example .env
```
수집 범위는 `BID_TYPES`(기본 `공사,물품,용역`), 보관 건수는 `MAX_STORED_ITEMS`(기본 6000), 기초금액 상세 조회 예산은 `MAX_BSIS_LOOKUPS`(기본 40), 실행 1회당 API 호출 총 예산은 `MAX_API_CALLS_PER_RUN`(기본 80회 ≒ 하루 1,920회)로 조정합니다. 기초금액은 공고별 호출 대신 기간 단위 일괄 조회로 채웁니다.

### 패키지 설치 및 서버 기동
```powershell
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

### 단위 테스트 실행
```powershell
pip install -r requirements-dev.txt
pytest tests/ -v
python tests/check_hub_logic.py       # QuickJS 홈 화면 검증
node tests/check_index_render.js .    # Node.js 화면·필터 검증
node --test tests/telegram_webhook.test.cjs
```

### 기존 데이터 스키마 보완 (API 호출 없음)
```powershell
python fetch_bids.py --migrate-only
```
새 필드(`sub_categories`, `ntce_kind`, `bid_method`, `is_cancelled`, `is_participable`, `bsis_status`, `bsis_attempts`, `bsis_checked_at`, `bssamt_est`)와 `amount_stats`(공사 기초금액 확보 현황)를 기존 `docs/data.json`에 채웁니다. API를 부르지 않습니다.

### 기관별 사정률 통계 갱신
개찰 결과 CSV를 새로 받았다면 아래처럼 통계를 다시 만듭니다(테스트가 커밋된 통계와 CSV의 일치를 검증합니다).
기본값은 조달청 시설공사 낙찰하한율 개정 시행일(`2026-01-30`) 이후 개찰건만 집계하며, 제외 건수는 `docs/agency_stats.json`의 `source.filter`에 기록됩니다.
```powershell
python build_agency_stats.py --csv "data/hkbid-경기도교육청-입찰결과-2026-전체.csv"
pytest tests/test_agency_stats.py -v
```- 결과 JSON의 `by_industry`(= `overall_sectors`)에 업종군별 블록이 들어갑니다.
- 다른 기준일로 자르려면 `--from-date 2026-05-26`(물품·일반용역 개정 이후), 전체 기간은 `--from-date all`을 씁니다.

### 개찰 결과 복기 데이터 갱신
「내 투찰함」의 개찰 복기는 `docs/awards.json`(file:// 실행은 `docs/awards.js`)을 씁니다. 개찰 결과 CSV를 새로 받았다면 아래처럼 다시 만듭니다.
유찰(예정가격·1순위 금액 없음) 건은 제외하고, 공고번호·기초금액·예정가격·낙찰하한가·1순위 금액/업체·사정률·낙찰하한율·참여업체수를 담습니다.
```powershell
python build_awards.py --csv "data/hkbid-경기도교육청-입찰결과-백테스팅용.csv"
pytest tests/test_awards.py -v
```
- 낙찰하한율 프리셋(2026 개정): 공사 10억 미만 89.745% · 10~50억 88.745% · 50~100억 87.495% · 100억 이상 81.995%, 물품·용역 소액 90.0% · 일반 88.0%, 조달청 시설용역 89.995%. 즉석 계산기에서 바로 고를 수 있습니다.

## GitHub Actions + GitHub Pages 배포 가이드
- 저장소 `Settings > Secrets and variables > Actions`에서 `DATA_GO_KR_API_KEY` 시크릿에 공공데이터포털 일반인증키를 등록합니다.
- 기준 지역을 변경하려면 `Actions > Variables`에 `MY_CITY`(기본값 `파주시`), `NEIGHBOR_CITIES`(기본값 `고양시,김포시`)를 등록합니다.
- 수집 구분은 `Actions > Variables`의 `BID_TYPES`(기본값 `공사,물품,용역`)로, 보관 건수는 `MAX_STORED_ITEMS`(기본 6000)로 바꿉니다.
- `Settings > Pages`에서 `Deploy from a branch` 선택 후 `main` 브랜치의 `/docs` 폴더를 지정합니다.
- 매시 정각 GitHub Actions(`sync-bids.yml`)가 공고를 점검하며, 신규·정정·마감 전환 등 실제 변동이 있을 때만 `docs/data.json`을 커밋·갱신합니다.

## 텔레그램 봇 (`@goe_mech_bid_bot`) — Vercel 웹훅
채널 알림(`notify_telegram.py`)에 더해, 봇에게 말을 걸면 바로 답하는 웹훅을 Vercel 서버리스 함수(`api/telegram.js`)로 돌립니다. Node.js 런타임 기본 모듈만 쓰므로 별도 의존성이 없습니다.

- 데이터: `https://hacks0921.github.io/goe-mech-bid-hub/data.json` 을 요청 시점에 fetch (인스턴스별 60초 캐시, 실패 시 `raw.githubusercontent.com` 폴백)
- 지원 질문 (봇 1:1 채팅 또는 봇이 관리자인 알림 채널 `@goe_mech_bid` 에서 그대로 물어보면 답합니다)
  - `/start`, `/help`, `도움말` — 봇 소개 + 질문 예시 + `🔍 입찰 비서 열기` / `📢 알림 채널` 버튼
  - `/today`, `오늘 공고`, `신규 공고`, `최근 공고` — 마감 전 공고 최대 5건 (제목·발주처·기초금액·마감일시·공고 링크)
  - `파주 공고`, `수원`, `냉난방`, `급식실` 등 — 제목·발주처·지역 키워드 검색(마감 전 우선, 최대 5건)
  - `/closing`, `마감 임박` — 마감이 가까운 순 5건
  - `/stats`, `통계` — 전체·진행 중·마감 건수, 기준 도시, 마지막 수집 시각
- 보안: 토큰은 코드에 넣지 않고 `TELEGRAM_BOT_TOKEN` 환경변수로만 읽습니다. `TELEGRAM_WEBHOOK_SECRET` 이 있으면 `x-telegram-bot-api-secret-token` 헤더가 일치하지 않는 요청은 403으로 거절합니다.
- 로컬 테스트: `node --test tests/telegram_webhook.test.cjs`

### Vercel 설정
1. Vercel에서 `hacks0921/goe-mech-bid-hub` 저장소를 Import 하고 Framework Preset을 **Other** 로 지정합니다(루트의 `app.py` FastAPI 자동 감지를 막기 위해 `vercel.json` 에 `"framework": null` 을 둡니다).
2. Project Settings → Environment Variables 에 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET` 을 등록합니다.
3. 배포 후 엔드포인트: `https://goe-mech-bid-hub.vercel.app/api/telegram` (GET으로 상태 확인 가능, 프로젝트: https://vercel.com/hacks0921-s-projects/goe-mech-bid-hub)
4. 웹훅 등록:
```bash
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  -d "url=https://goe-mech-bid-hub.vercel.app/api/telegram" \
  -d "secret_token=$TELEGRAM_WEBHOOK_SECRET" \
  -d "drop_pending_updates=true" \
  -d 'allowed_updates=["message","channel_post","edited_message"]'
curl -s "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getWebhookInfo"
```
