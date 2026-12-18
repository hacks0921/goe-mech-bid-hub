// goe-mech-bid-hub 메인 홈(index.html) · 공고 리스트(v2.html) · 시뮬레이션(sim.html) 헤드리스 검증 테스트
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const REPO = process.argv[2] || '.';

// 0) 메인 홈페이지(docs/index.html) 3대 카드 링크 검증
const homeHtml = fs.readFileSync(path.join(REPO, 'docs/index.html'), 'utf8');
assert.ok(homeHtml.includes('href="./v2.html"'), '메인 홈에 공고 리스트(./v2.html) 카드 링크 없음');
assert.ok(homeHtml.includes('href="./sim.html"'), '메인 홈에 시뮬레이션(./sim.html) 카드 링크 없음');
assert.ok(homeHtml.includes('href="./guide.html"'), '메인 홈에 용어집(./guide.html) 카드 링크 없음');
assert.ok(homeHtml.includes('공고 리스트') && homeHtml.includes('시뮬레이션') && homeHtml.includes('용어집'), '메인 홈 3대 카드 타이틀 누락');
console.log('[ok] 메인 홈페이지(index.html) 3대 카드(공고 리스트·시뮬레이션·용어집) 검증');

// 0-b) 시뮬레이션(docs/sim.html) 및 회원·요청개선·관리자·가이드 검증
const simHtml = fs.readFileSync(path.join(REPO, 'docs/sim.html'), 'utf8');
const simScript = simHtml.match(/<script>([\s\S]*?)<\/script>/g).pop().replace(/^<script>|<\/script>$/g, '');
new Function(simScript);
assert.ok(simHtml.includes('class="sim-layout"') && simHtml.includes('id="simOfficeFilter"'), '시뮬레이션 2단 분할·교육지원청 리스트박스 누락');
assert.ok(simHtml.includes('Math.ceil(han * w)'), 'sim.html 원단위 올림(Math.ceil) 산식 누락');
assert.ok(!simHtml.includes('Math.floor((P - A)'), 'sim.html 구식 원단위 내림 수식 잔존');
assert.ok(simHtml.includes('id="sunganCost"') && simHtml.includes('id="histChart"') && simHtml.includes('id="simStickyBar"'), 'sim.html 순공사원가·히스토그램·스티키바 누락');
assert.ok(simHtml.includes('면책 고지'), 'sim.html 면책 고지 누락');

const guideHtml = fs.readFileSync(path.join(REPO, 'docs/guide.html'), 'utf8');
assert.ok(guideHtml.includes('±3%') && guideHtml.includes('±2%'), 'guide.html ±3% / ±2% 법령 구분 표기 누락');

const authClientSrc = fs.readFileSync(path.join(REPO, 'docs/auth-client.js'), 'utf8');
new Function(fs.readFileSync(path.join(REPO, 'docs/supabase-config.js'), 'utf8'));
new Function(authClientSrc);
assert.ok(
  authClientSrc.includes('loadUserSync')
    && authClientSrc.includes('saveUserSync')
    && authClientSrc.includes('updateMyCity')
    && authClientSrc.includes('mobile-bottom-nav'),
  'auth-client.js 클라우드 동기화·지역 설정·모바일 하단 탭바 누락'
);

for (const page of ['docs/auth.html', 'docs/feedback.html', 'docs/admin.html']) {
  const pageHtml = fs.readFileSync(path.join(REPO, page), 'utf8');
  const pageScript = pageHtml.match(/<script>([\s\S]*?)<\/script>/g).pop().replace(/^<script>|<\/script>$/g, '');
  new Function(pageScript);
  assert.ok(pageHtml.includes('href="./feedback.html"'), `${page}에 요청·개선 탭 누락`);
  if (page === 'docs/auth.html') {
    assert.ok(pageHtml.includes('id="s-agree-privacy"') && pageHtml.includes('id="s-region"'), 'auth.html 개인정보 동의 또는 주력 지역 선택 누락');
    assert.ok(pageHtml.includes('id="profile-panel"') && pageHtml.includes('id="btn-delete-account"'), 'auth.html 내 정보/즉시 회원탈퇴 UI 누락');
    assert.ok(!pageHtml.includes('최초 가입 계정'), 'auth.html 내부 관리자 안내 문구 잔존');
  }
}
console.log('[ok] 시뮬레이션 · 가이드 · auth-client · auth/feedback/admin JS 구문 및 신규 기능 검증');

// 공고 리스트(docs/v2.html) 전체 산식·렌더링 검증
const html = fs.readFileSync(path.join(REPO, 'docs/v2.html'), 'utf8');
const script = html.match(/<script>([\s\S]*?)<\/script>/g).pop().replace(/^<script>|<\/script>$/g, '');

const elements = new Map();
function makeEl(id) {
  const el = {
    id,
    value: id === 'c-lwlt' ? '89.745' : (id === 'c-rate' ? '100.05' : (id === 'c-bssamt' ? '100000000' : (id === 'c-aval' ? '0' : ''))),
    checked: id === 'hide-closed',
    textContent: '',
    innerHTML: '',
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {},
    appendChild() {},
  };
  elements.set(id, el);
  return el;
}
const document = {
  getElementById(id) { return elements.get(id) || makeEl(id); },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement() { return { style: {}, select() {}, appendChild() {}, removeChild() {}, click() {} }; },
  body: { appendChild() {}, removeChild() {} },
  execCommand() { return true; },
};
const storage = new Map();
global.document = document;
global.localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, v),
};
global.setTimeout = () => 0;
global.fetch = async () => { throw new Error('no network in test'); };

const window = { location: { protocol: 'file:', origin: 'null', hash: '' }, isSecureContext: false, addEventListener() {}, scrollTo() {} };
global.window = window;
global.navigator = { clipboard: null };
global.confirm = () => true;
global.Blob = function () {};

const bundle = script.replace(/\ninit\(\);\s*$/, '\n') + `
;module.exports = { renderList, renderCalc, agencyBadgeHtml, resolveAgencyKey, agencyStatsFor,
  makeJitter, calcPrice, buildAgencyIndex, getAgencyStats: () => agencyStats, setAgencyStats: (s) => { agencyStats = s; },
  setServerData: (d) => { serverData = d; },
  setListMode: (m) => { listMode = m; },
  getFilteredCount: () => lastFilteredItems.length,
  saveFolderKeys, renderFolderView,
  LWLT_PRESETS, applyLwltPreset, syncLwltPreset, lwltHintText, formatLwlt,
  sunganLine, minSafeRate, renderBids, loadMyBids, demoEntries,
  inferBidType, inferMainCategory, inferAgencyGroup, selectedTypes, selectedCategories,
  inferRegionLimit, regionLimitMatches, regionLimitLabel, regionLimitBadgeHtml, populateMyRegionOptions,
  saveFilterState, restoreFilterState, collectFilterState, LS_FILTERS,
  industryStatsFor, renderIndustryStats, getIndustryBlocks };
`;
const wrapper = new Function('module', 'exports', 'window', 'document', 'localStorage', 'navigator', 'fetch', 'setTimeout',
  `with (window) { ${bundle} }`);
const mod = { exports: {} };
new Function('window', fs.readFileSync(path.join(REPO, 'docs/agency_stats.js'), 'utf8'))(window);
new Function('window', fs.readFileSync(path.join(REPO, 'docs/data.js'), 'utf8'))(window);
wrapper(mod, mod.exports, window, document, global.localStorage, global.navigator, global.fetch, global.setTimeout);
const api = mod.exports;
api.setAgencyStats(window.__AGENCY_STATS__);
api.buildAgencyIndex();
api.setServerData(window.__GOE_BID_DATA__);

// 1) 기관 정규화 검증
const cases = {
  '경기도교육청 경기도파주교육지원청 파주송화초등학교': '파주교육지원청',
  '경기도교육청 경기도동두천교육청 회천중학교': '동두천양주교육지원청',
  '경기도교육청 경기도화성오산교육지원청': '화성오산교육지원청',
  '경기도교육청 경기도교육청미래과학교육원': '경기도교육청 직속기관',
  '경기도교육청 경기도교육청남부연수원': '경기도교육청 직속기관',
  '경기도교육청': '경기도교육청 본청',
  '경기도교육청 파주고등학교': '단위학교 직발주',
  'S2B 파주교육지원청': '파주교육지원청',
};
for (const [input, expected] of Object.entries(cases)) {
  const got = api.resolveAgencyKey(input);
  assert.strictEqual(got, expected, `resolveAgencyKey(${input}) => ${got}, 기대 ${expected}`);
}
console.log('[ok] 기관명 정규화 8건');

// 2) 통계 매칭 (경기도교육청 기관은 통계가 붙고, 타 기관은 비어 있어도 정상)
const stats = api.getAgencyStats();
const data = window.__GOE_BID_DATA__;
let matched = 0;
let goeMissing = 0;
for (const item of data.items) {
  const { stats: st } = api.agencyStatsFor(item.agency);
  if (st) matched += 1;
  else if (/교육지원청/.test(String(item.agency || '')) || String(item.agency || '').trim() === '경기도교육청') goeMissing += 1;
}
assert.strictEqual(goeMissing, 0, '경기도교육청 기관 공고의 기관통계 미매칭 발생');
assert.ok(matched > 0 && matched <= data.items.length, '기관통계 매칭 건수 이상');
console.log(`[ok] 공고 ${data.items.length}건 중 기관통계 매칭 ${matched}건 (타 기관 ${data.items.length - matched}건은 통계 없음)`);

// 2-b) 업종별 개찰 통계 매칭 (한국입찰 전 업종 확장 데이터)
const indStats = api.industryStatsFor({ main_category_label: '전기' });
assert.ok(indStats.stats && indStats.stats.count > 0, '전기 업종 통계 미매칭');
assert.ok(indStats.stats.median > 95 && indStats.stats.median < 105, '전기 업종 사정률 중위값 이상');
assert.ok(indStats.stats.bands && indStats.stats.bands.length === 4, '업종 구간 분포 누락');
assert.strictEqual(api.industryStatsFor({ main_category_label: '물품' }).stats, null, '물품은 업종통계 대상이 아니어야 함');
const indBlocks = api.getIndustryBlocks();
for (const key of ['기계설비', '전기', '통신', '소방', '건축·토목', '조경·기타']) {
  assert.ok(indBlocks[key] && indBlocks[key].count > 0, `업종 통계 블록 누락: ${key}`);
}
api.renderIndustryStats();
const chipsHtml = document.getElementById('industry-stats-chips').innerHTML;
assert.ok(chipsHtml.includes('data-industry-stat="전기"') && chipsHtml.includes('data-industry-stat="소방"'), '업종 통계 칩 미표시');
console.log('[ok] 업종별 개찰 통계(6업종) 매칭 · 칩 렌더 검증');

// 3) 공고 리스트(테이블 뷰 + 드로어) 렌더 검증
api.renderList();
const out = document.getElementById('list').innerHTML;
assert.ok(out.includes('공고명 / 공고번호'), '테이블 헤더 누락');
assert.ok(out.includes('📊') && out.includes('data-agency-toggle="') && out.includes('사정률 구간 분포'), '기관 분포 패널 누락');
assert.ok(out.includes('🎲 동가 회피') && out.includes('순공사원가 98% 방어선'), '동가 회피·순공사원가 방어선 누락');
assert.ok(out.includes('ibadge-bss') && out.includes('ibadge-aval') && out.includes('ibadge-sungan'), '마이크로 배지 누락');
assert.ok(out.includes('./sim.html?bid='), '시뮬레이션 연동 링크 누락');
console.log('[ok] 공고 리스트(v2.html) 테이블 뷰 · 마이크로배지 · 분석 드로어 · 시뮬레이션 링크 검증');

// 4) 동가 회피 2000회 검증
const sample = data.items.find((i) => Number(i.bssamt) > 0);
for (let i = 0; i < 2000; i += 1) {
  const j = api.makeJitter(sample);
  assert.ok(j.offset >= 0.003 - 1e-9 && j.offset <= 0.017 + 1e-9);
  assert.strictEqual(j.price, api.calcPrice(sample.bssamt, sample.a_value || 0, sample.lwlt_rate || 89.745, j.rate));
}
console.log('[ok] 동가 회피 2000회 검증');

// 5) 계산기 · 하한율 프리셋 · 순공사원가 98% 검증
api.renderCalc();
assert.ok(document.getElementById('calc-result').innerHTML.includes('표준안'));
assert.strictEqual(api.sunganLine(100000000, 100, 'base'), 98000000);
const safeRate = api.minSafeRate(100000000, 2500000, 89.745, 90200000);
assert.ok(safeRate !== null && api.calcPrice(100000000, 2500000, 89.745, safeRate) >= 90200000);
console.log('[ok] 계산기 · 하한율 프리셋 · 순공사원가 98% 검증');

// 6) 결과내 재검색 · 카드 뷰 · 서류함 · 투찰함 검증
document.getElementById('q').value = '화장실';
document.getElementById('q-sub').value = '';
api.renderList();
const cntPrimary = api.getFilteredCount();
document.getElementById('q-sub').value = '초';
api.renderList();
const cntSub = api.getFilteredCount();
assert.ok(cntPrimary > 0 && cntSub <= cntPrimary);
document.getElementById('q').value = '';
document.getElementById('q-sub').value = '';

api.setListMode('card');
api.renderList();
assert.ok(document.getElementById('list').innerHTML.includes('<article'));
api.setListMode('table');

api.saveFolderKeys([data.items[0].bid_key]);
api.renderFolderView();
assert.ok(document.getElementById('folder-list').innerHTML.includes(data.items[0].title));
api.saveFolderKeys([]);

api.renderBids();
assert.ok(document.getElementById('bids-list').innerHTML.includes('아직 저장한 투찰이 없습니다'));
console.log(`[ok] 결과내 재검색(${cntPrimary}→${cntSub}건) · 카드 뷰 · 서류함 · 내 투찰함 검증`);

// 7) 전 공종·전 기관 필터 · 추론 · localStorage 저장/복원 검증
const mixedItems = [
  { bid_key: 'G2B-M1', title: '매탄고 냉난방 전기공사', agency: '경기도 수원시청', region: '경기도', bid_type: '공사', main_category: '전기', agency_group: '경기도·지자체', close_dt: '2099-12-31 10:00:00', bssamt: 120000000, priority: 3, priority_label: '3순위', options: [] },
  { bid_key: 'G2B-M2', title: '급식실 환기설비 기계설비공사', agency: '경기도교육청 경기도파주교육지원청', region: '경기도', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 1, priority_label: '1순위', options: [] },
  { bid_key: 'G2B-M3', title: '노트북 30대 구입', agency: '경기주택도시공사', region: '전국', bid_type: '물품', main_category: '물품', close_dt: '2099-12-31 10:00:00', bssamt: 60000000, priority: 3, priority_label: '3순위', options: [] },
  { bid_key: 'G2B-M4', title: '청사 청소 용역', agency: '경기도청', region: '경기도', bid_type: '용역', main_category: '용역', close_dt: '2099-12-31 10:00:00', bssamt: 40000000, priority: 3, priority_label: '3순위', options: [] },
  { bid_key: 'G2B-M5', title: '노후 소방설비 보수공사', agency: '경기도 파주시청', region: '경기도', bid_type: '공사', main_category: '소방', agency_group: '경기도·지자체', close_dt: '2099-12-31 10:00:00', bssamt: 30000000, priority: 3, priority_label: '3순위', options: [] },
];
api.setServerData({ updated_at: '2026-12-12 10:00 KST', my_city: '파주시', neighbor_cities: ['고양시', '김포시'], scope: 'gyeonggi', items: mixedItems });
api.selectedTypes.clear();
api.selectedCategories.clear();
api.renderList();
assert.strictEqual(api.getFilteredCount(), 5, '혼 합 데이터 전체 건수');

assert.strictEqual(api.inferBidType(mixedItems[1]), '공사', '구 데이터 bid_type 추론');
assert.strictEqual(api.inferMainCategory(mixedItems[1]), '기계설비', '구 데이터 main_category 추론');
assert.strictEqual(api.inferMainCategory(mixedItems[0]), '전기', '전기공사 업종 추론');
assert.strictEqual(api.inferAgencyGroup(mixedItems[2]), '기타 경기도 기관', '공사·공단 기관구분 추론');
assert.strictEqual(api.inferAgencyGroup(mixedItems[3]), '경기도·지자체', '시·군청 기관구분 추론');

api.selectedTypes.add('물품');
api.renderList();
assert.strictEqual(api.getFilteredCount(), 1, '물품 구분 필터');
api.selectedTypes.clear();

api.selectedCategories.add('전기');
api.renderList();
assert.strictEqual(api.getFilteredCount(), 1, '전기 업종 필터');
api.selectedCategories.clear();

document.getElementById('agency-group-filter').value = '경기도·지자체';
api.renderList();
assert.strictEqual(api.getFilteredCount(), 3, '기관구분 필터');
document.getElementById('agency-group-filter').value = '';

api.selectedTypes.add('물품');
api.selectedCategories.add('물품');
api.saveFilterState();
const savedFilters = JSON.parse(storage.get(api.LS_FILTERS));
assert.deepStrictEqual(savedFilters.types, ['물품'], '필터 types 저장');
assert.deepStrictEqual(savedFilters.categories, ['물품'], '필터 categories 저장');
assert.strictEqual(savedFilters.hideClosed, true, '필터 hideClosed 저장');
api.selectedTypes.clear();
api.selectedCategories.clear();
assert.strictEqual(api.restoreFilterState(), true, '필터 복원 성공');
assert.ok(api.selectedTypes.has('물품') && api.selectedCategories.has('물품'), '필터 복원 내용');
api.renderList();
assert.strictEqual(api.getFilteredCount(), 1, '복원된 필터로 목록 1건');
api.selectedTypes.clear();
api.selectedCategories.clear();
api.setServerData(window.__GOE_BID_DATA__);
api.renderList();
console.log('[ok] 전 공종·기관 필터(구분·업종·기관구분) · localStorage 저장/복원 검증');

// 8) 참가 가능 지역(지역제한) 필터 · 배지 · localStorage 검증
const regionItems = [
  { bid_key: 'G2B-R1', title: '전국 물품 구매', agency: '경기도청', region: '경기도', region_limit_type: '전국', eligible_regions: [], bid_type: '물품', main_category: '물품', close_dt: '2099-12-31 10:00:00', bssamt: 60000000, priority: 3, priority_label: '3순위', options: [] },
  { bid_key: 'G2B-R2', title: '경기도 전체 제한 공사', agency: '경기도 파주시청', region: '경기도', region_limit_type: '경기도 전체', eligible_regions: ['경기도'], bid_type: '공사', main_category: '기계설비', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 2, priority_label: '2순위', options: [] },
  { bid_key: 'G2B-R3', title: '파주시 제한 공사', agency: '경기도 파주시청', region: '경기도', region_limit_type: '시·군 제한', eligible_regions: ['파주시'], bid_type: '공사', main_category: '기계설비', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 1, priority_label: '1순위', options: [] },
  { bid_key: 'G2B-R4', title: '고양시 제한 공사', agency: '경기도 고양시청', region: '경기도', region_limit_type: '시·군 제한', eligible_regions: ['고양시'], bid_type: '공사', main_category: '기계설비', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 2, priority_label: '2순위', options: [] },
  { bid_key: 'G2B-R5', title: '지역제한 미확인 공사', agency: '경기도교육청 경기도파주교육지원청', region: '경기도', region_limit_type: '미확인', eligible_regions: [], bid_type: '공사', main_category: '기계설비', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 1, priority_label: '1순위', options: [] },
];
api.setServerData({ updated_at: '2026-12-12 10:00 KST', my_city: '파주시', neighbor_cities: ['고양시', '김포시'], scope: 'gyeonggi', items: regionItems });
api.selectedTypes.clear();
api.selectedCategories.clear();
document.getElementById('include-unknown-region').checked = true;
document.getElementById('my-region-filter').value = '';
document.getElementById('region-limit-filter').value = '';
api.renderList();
assert.strictEqual(api.getFilteredCount(), 5, '지역제한 전체 보기');
assert.ok(document.getElementById('list').innerHTML.includes('파주시 제한'), '지역제한 배지(파주시 제한) 누락');
assert.ok(document.getElementById('list').innerHTML.includes('경기도 전체'), '지역제한 배지(경기도 전체) 누락');

assert.deepStrictEqual(api.inferRegionLimit(regionItems[2]), { type: '시·군 제한', regions: ['파주시'] });
assert.deepStrictEqual(api.inferRegionLimit({ region: '전국' }), { type: '전국', regions: [] });
assert.deepStrictEqual(api.inferRegionLimit({ region: '파주시' }), { type: '시·군 제한', regions: ['파주시'] });
assert.strictEqual(api.inferRegionLimit({ region: '' }).type, '미확인');
assert.strictEqual(api.regionLimitLabel(regionItems[0]), '제한없음');

// 파주시를 고르면 전국·경기도 전체·파주시 제한·미확인이 남는다.
document.getElementById('my-region-filter').value = '파주시';
api.renderList();
assert.strictEqual(api.getFilteredCount(), 4, '파주시 기준 참가 가능 공고');
assert.ok(document.getElementById('list').innerHTML.includes('파주시 제한'));
assert.ok(!document.getElementById('list').innerHTML.includes('고양시 제한'), '다른 시·군 제한 공고는 제외');

// 미확인 제외 시 3건.
document.getElementById('include-unknown-region').checked = false;
api.renderList();
assert.strictEqual(api.getFilteredCount(), 3, '지역제한 미확인 제외');

// 경기도 전체를 고르면 전국·경기도 전체만 남는다.
document.getElementById('my-region-filter').value = '경기도 전체';
api.renderList();
assert.strictEqual(api.getFilteredCount(), 2, '경기도 전체 기준 참가 가능 공고');

// 지역제한 유형 직접 선택.
document.getElementById('my-region-filter').value = '';
document.getElementById('include-unknown-region').checked = true;
document.getElementById('region-limit-filter').value = '시·군 제한';
api.renderList();
assert.strictEqual(api.getFilteredCount(), 2, '시·군 제한 유형 필터');
document.getElementById('region-limit-filter').value = '';

// 복원용 저장·불러오기.
document.getElementById('my-region-filter').value = '파주시';
document.getElementById('include-unknown-region').checked = false;
api.saveFilterState();
const savedRegion = JSON.parse(storage.get(api.LS_FILTERS));
assert.strictEqual(savedRegion.myRegion, '파주시', '내 소재지 저장');
assert.strictEqual(savedRegion.includeUnknownRegion, false, '미확인 포함 여부 저장');
document.getElementById('my-region-filter').value = '';
document.getElementById('include-unknown-region').checked = true;
assert.strictEqual(api.restoreFilterState(), true);
assert.strictEqual(document.getElementById('my-region-filter').value, '파주시', '내 소재지 복원');
assert.strictEqual(document.getElementById('include-unknown-region').checked, false, '미확인 포함 여부 복원');
api.populateMyRegionOptions();
assert.strictEqual(api.regionLimitMatches(regionItems[2], '파주시', true), true);
assert.strictEqual(api.regionLimitMatches(regionItems[3], '파주시', true), false);
api.setServerData(window.__GOE_BID_DATA__);
api.renderList();
console.log('[ok] 참가 가능 지역(지역제한) 필터 · 배지 · localStorage 저장/복원 검증');

// 9) 앱 출시 법적 문서 · 금지 문구 · 경량 번들 · 정적 Tailwind CSS 검증
const termsHtml = fs.readFileSync(path.join(REPO, 'docs/terms.html'), 'utf8');
assert.ok(termsHtml.includes('민간 정보 서비스') && termsHtml.includes('data.go.kr') && termsHtml.includes('g2b.go.kr'), 'terms.html 비공식 서비스·출처 고지 누락');

const twBundlePath = path.join(REPO, 'docs/tailwind-bundle.css');
assert.ok(fs.existsSync(twBundlePath) && fs.statSync(twBundlePath).size > 10000, 'docs/tailwind-bundle.css 정적 빌드 누락');

for (const fn of ['index.html', 'v2.html', 'sim.html', 'guide.html', 'privacy.html', 'terms.html', 'auth.html', 'feedback.html', 'admin.html', 'intel.html']) {
  const src = fs.readFileSync(path.join(REPO, 'docs', fn), 'utf8');
  assert.ok(!/hkbid/i.test(src), `${fn}에 HKBID 참조 잔존`);
  assert.ok(!src.includes('ROUNDDOWN'), `${fn}에 ROUNDDOWN(원단위 내림) 잔존`);
  assert.ok(!src.includes('81.795'), `${fn}에 81.795 오기 잔존`);
  assert.ok(!src.includes('예정가격 100억'), `${fn}에 예정가격 100억 오기 잔존`);
  assert.ok(!src.includes('최초 가입 계정'), `${fn}에 최초 가입 계정 문구 잔존`);
  if (['index.html', 'v2.html', 'sim.html'].includes(fn)) {
    assert.ok(!src.includes('<script src="./data.js"></script>'), `${fn}에 동기 data.js 태그 잔존`);
  }
  if (['index.html', 'v2.html', 'sim.html', 'guide.html', 'feedback.html', 'privacy.html', 'terms.html', 'auth.html'].includes(fn)) {
    assert.ok(!src.includes('intel.html'), `${fn} 공개 페이지에 시크릿 분석실 링크 노출`);
  }
}

const intelHtml = fs.readFileSync(path.join(REPO, 'docs/intel.html'), 'utf8');
assert.ok(intelHtml.includes('requireVip: true') && intelHtml.includes('isVipOrAdmin'), 'intel.html VIP 가드 누락');
const intelScripts = [...intelHtml.matchAll(/<script(?![^>]*\bsrc=)[^>]*>([\s\S]*?)<\/script>/gi)];
assert.ok(intelScripts.length >= 2, 'intel.html 인라인 스크립트 누락');
for (const m of intelScripts) {
  new Function(m[1]);
}
console.log('[ok] intel.html JS 구문 및 공개 페이지 격리 검증');

const sumObj = JSON.parse(fs.readFileSync(path.join(REPO, 'docs/summary.json'), 'utf8'));
const openObj = JSON.parse(fs.readFileSync(path.join(REPO, 'docs/open_data.json'), 'utf8'));
assert.ok(sumObj.open_count > 0 && Array.isArray(sumObj.preview_items) && sumObj.preview_items.length > 0, 'summary.json 내용 비정상');
assert.ok(Array.isArray(openObj.items) && openObj.items.length === sumObj.open_count, 'open_data.json 건수 불일치');
console.log('[ok] 앱 출시 법적 문서 · 금지 문구 0건 · 경량 번들 · 정적 Tailwind CSS 검증');

console.log('ALL PASS');
