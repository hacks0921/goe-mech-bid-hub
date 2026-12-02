# 경기도교육청 기계설비 입찰 비서 (GOE Mech Bid Hub)
경기도교육청 및 산하 25개 교육지원청에서 발주하는 기계설비·가스공사 입찰공고를 조달청 나라장터(G2B) API로 자동 수집하고, 관내·소액 우선순위 분류 및 A값 반영 ±3% 투찰가(보수안·표준안·상단안)를 즉시 계산하는 입찰 지원 시스템입니다.

## 주요 기능
- 경기도교육청 및 25개 교육지원청 기계설비·가스·냉난방·환기 설비 공고 자동 필터링
- 기초금액 및 A값(국민연금·건강보험·안전관리비 등 7개 법정비용 합산) 자동 보완 조회
- 관내 시·군(`MY_CITY`) 및 인접 시·군(`NEIGHBOR_CITIES`) 기준 1~3순위 자동 분류
- 진행 중 공고 상단 배치 및 마감된 공고 자동 숨김/구분 표시
- 학교장터(S2B) 및 교육청 자체 공고 수동 등록 및 투찰 상태·메모 관리
- 발주처(교육지원청)별 실제 사정률 분포 배지 — 2026-01-30(낙찰하한율 개정 시행일) 이후 개찰 결과 546건을 기관별로 집계한 구간 분포·중위·집중 구간·낙찰률·1순위 여유를 카드에서 바로 확인
- 동가(같은 금액) 회피 미세 분산 — 표준안 100.05%에 +0.003~0.017%p만 더해 소수점 셋째 자리까지 비튼 투찰가 제안(즉석 계산기·공고 카드)
- 순공사원가 98% 실격 방어선 — 공고문의 「기초금액 중 순공사원가」를 예정가격 기준으로 환산해 98% 기준선·실질 최저선(낙찰하한가와 비교)·안전 최저 사정률을 계산하고, 기준선 미만 투찰안에 경고 배지 표시
- 내 투찰함 · 개찰 복기 — 내가 낸 투찰가·사정률을 공고별로 이 브라우저(localStorage)에 저장하고, 공고번호로 실제 개찰 결과(예정가격·낙찰하한가·1순위)와 대조해 사정률 오차·순위 차이·무효 여부를 카드로 복기
- 두 가지 배포 모드 지원: GitHub Pages 정적 배포(`docs/` + GitHub Actions) 및 FastAPI 사내 웹 서버(`app.py` + SQLite)

## 프로젝트 구조
- `bid_core.py`: 공고 필터링, 우선순위 분류, 투찰가 산식, 나라장터 API 재시도 및 인증 오류 검증 공통 모듈
- `fetch_bids.py`: GitHub Actions 정적 배포용 수집기 (`docs/data.json` 생성, 무변동 시 빈 커밋 방지)
- `docs/`: GitHub Pages 정적 웹 대시보드 (`index.html`, `data.json`, `agency_stats.json`, `guide.html`)
- `build_agency_stats.py`: 개찰 결과 CSV → `docs/agency_stats.json`(HTTP) / `docs/agency_stats.js`(file:// 폴백) 기관별 사정률 통계 생성기
- `build_awards.py`: 개찰 결과 CSV → `docs/awards.json`(HTTP) / `docs/awards.js`(file:// 폴백) 내 투찰함 복기용 개찰 결과 데이터 생성기
- `data/`: 기관 통계 원본 개찰 결과 CSV (한국입찰 경기도교육청, 2026-01-02~2026-11-27 576건 중 2026-01-30 이후 546건 집계)
- `app.py`: 사내 공유용 FastAPI + SQLite 단일 웹 서버 애플리케이션
- `tests/`: 핵심 도메인 로직, 수집기 및 FastAPI 엔드포인트 단위 테스트
- `tests/check_hub_logic.py`: `docs/index.html` 렌더·계산 로직을 DOM 스텁 + QuickJS로 검증(Node.js 없이 실행)

## 로컬 실행 방법
### 환경변수 설정
`.env.example` 파일을 복사하여 `.env` 파일을 생성하고 공공데이터포털 일반인증키를 입력합니다.
```powershell
Copy-Item .env.example .env
```

### 패키지 설치 및 서버 기동
```powershell
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

### 단위 테스트 실행
```powershell
pip install -r requirements-dev.txt
pytest tests/ -v
```

### 기관별 사정률 통계 갱신
개찰 결과 CSV를 새로 받았다면 아래처럼 통계를 다시 만듭니다(테스트가 커밋된 통계와 CSV의 일치를 검증합니다).
기본값은 조달청 시설공사 낙찰하한율 개정 시행일(`2026-01-30`) 이후 개찰건만 집계하며, 제외 건수는 `docs/agency_stats.json`의 `source.filter`에 기록됩니다.
```powershell
python build_agency_stats.py --csv "data/hkbid-경기도교육청-입찰결과-백테스팅용.csv"
pytest tests/test_agency_stats.py -v
```- 다른 기준일로 자르려면 `--from-date 2026-05-26`(물품·일반용역 개정 이후), 전체 기간은 `--from-date all`을 씁니다.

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
