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
  addEventListener() {},
  createElement() { return { style: {}, select() {}, appendChild() {}, removeChild() {} }; },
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

const window = { location: { protocol: 'file:', origin: 'null' }, isSecureContext: false };
global.window = window;
global.navigator = { clipboard: null };

const bundle = script.replace(/\ninit\(\);\s*$/, '\n') + `
;module.exports = { renderList, renderCalc, agencyBadgeHtml, resolveAgencyKey, agencyStatsFor,
  makeJitter, calcPrice, buildAgencyIndex, getAgencyStats: () => agencyStats, setAgencyStats: (s) => { agencyStats = s; },
  setServerData: (d) => { serverData = d; } };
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
console.log('ALL PASS');
