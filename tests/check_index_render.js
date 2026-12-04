// goe-mech-bid-hub/docs/index.html 의 렌더 로직을 DOM 스텁으로 검증하는 헤드리스 테스트
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const REPO = process.argv[2] || '.';
const html = fs.readFileSync(path.join(REPO, 'docs/index.html'), 'utf8');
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
global.setTimeout = (fn) => 0;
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
  LWLT_PRESETS, applyLwltPreset, syncLwltPreset, lwltHintText, formatLwlt,
  sunganLine, minSafeRate, renderBids, loadMyBids, demoEntries };
`;
const wrapper = new Function('module', 'exports', 'window', 'document', 'localStorage', 'navigator', 'fetch', 'setTimeout',
  `with (window) { ${bundle} }`);
const mod = { exports: {} };
// 먼저 데이터 스크립트 로드 (window.__GOE_BID_DATA__, window.__AGENCY_STATS__)
new Function('window', fs.readFileSync(path.join(REPO, 'docs/agency_stats.js'), 'utf8'))(window);
new Function('window', fs.readFileSync(path.join(REPO, 'docs/data.js'), 'utf8'))(window);
window.__AGENCY_STATS__ = window.__AGENCY_STATS__;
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

// 2) 통계 매칭: 데이터셋의 모든 수요기관이 통계를 갖는지
const stats = api.getAgencyStats();
api.buildAgencyIndex();
const data = window.__GOE_BID_DATA__;
let matched = 0, missing = [];
for (const item of data.items) {
  const { key, stats: st } = api.agencyStatsFor(item.agency);
  if (st) matched += 1; else missing.push(`${item.agency} -> ${key}`);
}
console.log(`[ok] 공고 ${data.items.length}건 중 기관통계 매칭 ${matched}건 (미매칭 ${missing.length}건)`);
if (missing.length) console.log('    미매칭 예시:', missing.slice(0, 5).join(' / '));

// 3) 카드 렌더: 배지·패널·동가 회피 버튼이 실제 HTML에 나오는지
api.renderList();
const listEl = document.getElementById('list');
const out = listEl.innerHTML;
assert.ok(out.includes('📊'), '기관 배지가 렌더되지 않음');
assert.ok(out.includes('data-agency-toggle="'), '배지 토글 속성 없음');
assert.ok(out.includes('data-agency-panel='), '구간 분포 패널 없음');
assert.ok(out.includes('🎲 동가 회피'), '카드 동가 회피 버튼 없음');
assert.ok(out.includes('사정률 구간 분포'), '구간 분포 제목 없음');
const badgeCount = (out.match(/data-agency-toggle=/g) || []).length;
console.log(`[ok] 카드 ${data.items.length}건 렌더 · 배지 ${badgeCount}개 · HTML ${out.length.toLocaleString()}자`);

// 4) 동가 회피 오프셋 범위·투찰가 변화 검증 (2000회)
const sample = data.items.find((i) => Number(i.bssamt) > 0);
let minRate = Infinity, maxRate = -Infinity, same = 0;
for (let i = 0; i < 2000; i += 1) {
  const j = api.makeJitter(sample);
  assert.ok(j.offset >= 0.003 - 1e-9 && j.offset <= 0.017 + 1e-9, `offset 범위 위반 ${j.offset}`);
  assert.ok(Math.abs(j.rate - 100.05 - j.offset) < 1e-9, 'rate 계산 불일치');
  assert.strictEqual(j.price, api.calcPrice(sample.bssamt, sample.a_value || 0, sample.lwlt_rate || 89.745, j.rate));
  minRate = Math.min(minRate, j.rate); maxRate = Math.max(maxRate, j.rate);
  const standard = api.calcPrice(sample.bssamt, sample.a_value || 0, sample.lwlt_rate || 89.745, 100.05);
  if (j.price === standard) same += 1;
}
console.log(`[ok] 동가 회피 2000회: 사정률 ${minRate.toFixed(3)}~${maxRate.toFixed(3)}% · 표준안과 동일가 ${same}건`);

// 5) 계산기 렌더(변경 없이) 동작
api.renderCalc();
assert.ok(document.getElementById('calc-result').innerHTML.includes('표준안'), '계산기 렌더 실패');
console.log('[ok] 계산기 렌더');

// 6) 저표본/미매칭 기관은 전체 분포를 함께 표기하는지
const missingItem = data.items.find((it) => it.agency.includes('미래과학교육원')) || { agency: '없는교육지원청', bssamt: 1 };
const vbHtml = api.agencyBadgeHtml({ ...missingItem, agency: '경기도교육청 없는교육지원청' });
console.log('[ok] 미매칭 기관 배지:', /📊[^<]*/.exec(vbHtml.replace(/\s+/g, ' '))[0].slice(0, 90));
const lowSample = stats.agencies.find((a) => a.low_sample);
if (lowSample) {
  const h = api.agencyBadgeHtml({ agency: `경기도교육청 경기도${lowSample.short}교육지원청` });
  assert.ok(h.includes('참고용'), '저표본 표기 누락');
  assert.ok(h.includes('경기도교육청 전체'), '저표본 시 전체 분포 비교 누락');
  console.log(`[ok] 저표본 기관(${lowSample.key}, ${lowSample.count}건) 참고용+전체 분포 표기`);
}
// 7) 낙찰하한율 프리셋 (2026 개정): 옵션 목록·선택 시 하한율·재계산 확인
const expectedPresets = [
  ['89.745', '공사 10억 미만'],
  ['88.745', '공사 10~50억'],
  ['87.495', '공사 50~100억'],
  ['81.995', '공사 100억 이상'],
  ['90', '물품·용역 소액'],
  ['88', '물품·용역 일반'],
  ['89.995', '조달청 시설용역'],
];
const ordered = api.LWLT_PRESETS.filter((p) => p.value !== null);
assert.strictEqual(ordered.length, expectedPresets.length, `프리셋 개수 ${ordered.length}`);
expectedPresets.forEach(([value, labelPart], i) => {
  assert.strictEqual(String(ordered[i].value), value, `프리셋 ${i} 값 ${ordered[i].value}`);
  assert.ok(ordered[i].label.includes(labelPart), `프리셋 ${i} 라벨 ${ordered[i].label}`);
});
assert.ok(api.LWLT_PRESETS.some((p) => p.id === 'custom' && p.value === null), '직접 입력 프리셋 없음');
const htmlPresets = (html.match(/id="c-lwlt-preset"[\s\S]*?<\/select>/) || [''])[0];
assert.strictEqual((htmlPresets.match(/<option/g) || []).length, 8, '셀렉트 옵션 수');
for (const [, labelPart] of expectedPresets) {
  assert.ok(htmlPresets.includes(labelPart), `셀렉트 라벨에 "${labelPart}" 없음`);
}
console.log('[ok] 하한율 프리셋 8옵션(공사 4·물품용역 3·직접입력 1)');

// 프리셋 선택 → 입력값 변경 + 결과 재계산
const lwltEl = document.getElementById('c-lwlt');
for (const preset of ordered) {
  api.applyLwltPreset(preset.id);
  assert.strictEqual(Number(lwltEl.value), preset.value, `${preset.id} 적용 후 하한율 ${lwltEl.value}`);
  const resultHtml = document.getElementById('calc-result').innerHTML;
  const bss = 100000000, aval = 0;
  const expected = api.calcPrice(bss, aval, preset.value, 100.05);
  assert.ok(resultHtml.includes(expected.toLocaleString('en-US')), `${preset.id} 재계산 미반영`);
  api.syncLwltPreset(lwltEl.value);
  assert.strictEqual(document.getElementById('c-lwlt-preset').value, preset.id, '프리셋 역동기화 실패');
}
api.syncLwltPreset('88.123');
assert.strictEqual(document.getElementById('c-lwlt-preset').value, 'custom', '임의 값은 직접 입력으로 전환되어야 함');
console.log('[ok] 프리셋 선택·역동기화·즉시 재계산 7건');

// 추정가격 안내 문구와 표기 형식
assert.ok(api.lwltHintText(100000000).includes('90,909,091원'), '추정가격 안내 실패');
assert.ok(api.lwltHintText(100000000).includes('10억 미만'), '10억 미만 안내 실패');
assert.ok(api.lwltHintText(2000000000).includes('10~50억'), '10~50억 안내 실패');
assert.ok(api.lwltHintText(6600000000).includes('50~100억'), '50~100억 안내 실패');
assert.ok(api.lwltHintText(12000000000).includes('100억 이상'), '100억 이상 안내 실패');
assert.strictEqual(api.formatLwlt(90), '90.0');
assert.strictEqual(api.formatLwlt(89.745), '89.745');
console.log('[ok] 추정가격 구간 안내 4구간 · 표기 형식');

// 8) 순공사원가 98% 안전선: 기초금액 기준 환산·절상·역산
assert.strictEqual(api.sunganLine(100000000, 100, 'base'), 98000000, '기초 1억·100% → 9,800만원');
assert.strictEqual(api.sunganLine(100000007, 100, 'base'), 98000007, '원미만 절상');
assert.strictEqual(api.sunganLine(100000000, 100, 'presumed'), 98000000, '예정가격 기준');
const safeRate = api.minSafeRate(100000000, 2500000, 89.745, 90200000);
assert.ok(safeRate !== null && api.calcPrice(100000000, 2500000, 89.745, safeRate) >= 90200000, '최저 안전 사정률 역산');
assert.ok(api.calcPrice(100000000, 2500000, 89.745, Number((safeRate - 0.001).toFixed(3))) < 90200000, '한 칸 아래는 미달');
console.log(`[ok] 순공사원가 98% 안전선 · 최저 안전 사정률 ${safeRate}%`);

// 9) 공고 카드·투찰함 진입점이 렌더되는지
assert.ok(out.includes('순공사원가 98% 방어선'), '카드 방어선 블록 없음');
assert.ok(out.includes('data-save-bid-key='), '카드 투찰함 버튼 없음');
api.renderBids();
assert.ok(document.getElementById('bids-list').innerHTML.includes('아직 저장한 투찰이 없습니다'), '빈 투찰함 안내 없음');
assert.strictEqual(api.loadMyBids().length, 0, '초기 투찰함은 비어 있어야 함');
assert.ok(html.includes('href="./v2.html"'), 'v1 헤더에 v2 전환 링크 없음');
console.log('[ok] v1(index.html) 공고 카드 방어선 · 내 투찰함 진입점 · v2 링크');

// 10) v2(docs/v2.html) 인포21C 벤치마킹 별도 페이지 렌더링 검증
const htmlV2 = fs.readFileSync(path.join(REPO, 'docs/v2.html'), 'utf8');
assert.ok(htmlV2.includes('href="./index.html"'), 'v2 헤더에 v1 복귀 링크 없음');
const scriptV2 = htmlV2.match(/<script>([\s\S]*?)<\/script>/g).pop().replace(/^<script>|<\/script>$/g, '');
const elementsV2 = new Map();
function makeElV2(id) {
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
  elementsV2.set(id, el);
  return el;
}
const docV2 = {
  getElementById(id) { return elementsV2.get(id) || makeElV2(id); },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement() { return { style: {}, select() {}, appendChild() {}, removeChild() {}, click() {} }; },
  body: { appendChild() {}, removeChild() {} },
  execCommand() { return true; },
};
const bundleV2 = scriptV2.replace(/\ninit\(\);\s*$/, '\n') + `
;module.exports = { renderList, setAgencyStats: (s) => { agencyStats = s; }, buildAgencyIndex,
  setServerData: (d) => { serverData = d; }, setListMode: (m) => { listMode = m; },
  getFilteredCount: () => lastFilteredItems.length, saveFolderKeys, renderFolderView };
`;
const modV2 = { exports: {} };
new Function('module', 'exports', 'window', 'document', 'localStorage', 'navigator', 'fetch', 'setTimeout',
  `with (window) { ${bundleV2} }`)(modV2, modV2.exports, window, docV2, global.localStorage, global.navigator, global.fetch, global.setTimeout);
const apiV2 = modV2.exports;
apiV2.setAgencyStats(window.__AGENCY_STATS__);
apiV2.buildAgencyIndex();
apiV2.setServerData(window.__GOE_BID_DATA__);
apiV2.renderList();
const outV2 = docV2.getElementById('list').innerHTML;
assert.ok(outV2.includes('공고명 / 공고번호'), 'v2 테이블 헤더 누락');
assert.ok(outV2.includes('개찰일') && outV2.includes('투찰마감') && outV2.includes('입력일'), 'v2 날짜 컬럼 누락');
assert.ok(outV2.includes('ibadge-bss') && outV2.includes('ibadge-aval') && outV2.includes('ibadge-sungan'), 'v2 마이크로 배지 누락');

docV2.getElementById('q').value = '화장실';
apiV2.renderList();
const cntPrimary = apiV2.getFilteredCount();
docV2.getElementById('q-sub').value = '초';
apiV2.renderList();
const cntSub = apiV2.getFilteredCount();
assert.ok(cntPrimary > 0 && cntSub <= cntPrimary, `v2 결과내 재검색 오류: ${cntPrimary} -> ${cntSub}`);

apiV2.setListMode('card');
apiV2.renderList();
assert.ok(docV2.getElementById('list').innerHTML.includes('<article'), 'v2 카드 뷰 전환 실패');

apiV2.saveFolderKeys([data.items[0].bid_key]);
apiV2.renderFolderView();
assert.ok(docV2.getElementById('folder-list').innerHTML.includes(data.items[0].title), 'v2 서류함 렌더 실패');
apiV2.saveFolderKeys([]);
console.log(`[ok] v2(v2.html) 인포21C 테이블뷰 · 마이크로배지 · 결과내재검색(${cntPrimary}→${cntSub}건) · 서류함 검증`);

console.log('ALL PASS');
