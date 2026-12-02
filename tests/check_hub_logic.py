#!/usr/bin/env python3
"""docs/index.html 의 렌더·계산 로직을 DOM 스텁 + QuickJS 로 검증한다.

Node.js 없이도 돌 수 있게 quickjs 파이썬 패키지를 쓴다.
  python tests/check_hub_logic.py

검증 범위
  - 순공사원가 98% 안전선 산정(기초금액 기준 환산·절상, 예정가격 기준)
  - 안전 최저 사정률(minSafeRate) 역산
  - 즉석 계산기의 98% 미만 경고·실질 최저선 안내
  - 공고 카드의 순공사원가 방어선 블록
  - 내 투찰함 저장·복기 카드(무효/차순위/1순위 후보 판정, 예시 모드)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import quickjs

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "docs" / "index.html"

STUBS = r"""
const __out = [];
const ok = (cond, msg) => { if (!cond) throw new Error('FAIL: ' + msg); __out.push('ok ' + msg); };
const near = (a, b, tol, msg) => {
  if (Math.abs(Number(a) - Number(b)) > tol) throw new Error(`FAIL: ${msg} (${a} vs ${b})`);
  __out.push('ok ' + msg);
};
const elements = new Map();
function makeEl(id) {
  const el = {
    id, value: '', checked: id === 'hide-closed', textContent: '', innerHTML: '', dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, appendChild() {}, focus() {}, click() {},
  };
  elements.set(id, el);
  return el;
}
document = {
  getElementById(id) { return elements.get(id) || makeEl(id); },
  querySelectorAll() { return []; },
  addEventListener() {},
  createElement() { return { style: {}, select() {}, appendChild() {}, removeChild() {}, click() {}, setAttribute() {} }; },
  body: { appendChild() {}, removeChild() {} },
  execCommand() { return true; },
};
localStorage = {
  getItem: (k) => (storage.has(k) ? storage.get(k) : null),
  setItem: (k, v) => storage.set(k, String(v)),
  removeItem: (k) => storage.delete(k),
};
navigator = { clipboard: null };
URL = function (u, b) { this.protocol = 'https:'; this.href = String(u); };
URL.createObjectURL = () => 'blob:test';
URL.revokeObjectURL = () => {};
Blob = function () {};
window = {
  location: { protocol: 'file:', origin: 'null', hash: '' },
  isSecureContext: false,
  addEventListener() {},
  scrollTo() {},
  __GOE_BID_DATA__: null,
  __AGENCY_STATS__: null,
  __BID_AWARDS__: null,
};
fetch = async () => { throw new Error('no network in test'); };
setTimeout = () => 0;
confirm = () => true;
console = { log() {}, warn() {}, error() {} };
"""

TESTS = r"""
// ---------- 1. 순공사원가 98% 안전선 ----------
near(sunganLine(100000000, 100, 'base'), 98000000, 0.5, '기초 1억·사정률 100% → 9,800만원');
near(sunganLine(92000000, 100.05, 'base'), Math.ceil(Math.ceil(92000000 * 100.05 / 100) * 0.98), 0.5, '기초 순공사원가에 사정률 환산 후 절상');
near(sunganLine(100000007, 100, 'base'), 98000007, 0.5, '원미만 절상(98,000,006.86 → 98,000,007)');
near(sunganLine(100000000, 99.5, 'presumed'), 98000000, 0.5, '예정가격 기준이면 98% 그대로');
near(sunganLine(0, 100, 'base'), 0, 0.5, '미입력이면 0');

// ---------- 2. 안전 최저 사정률 역산 ----------
const bss = 100000000, av = 2500000, lw = 89.745;
const target = 90200000; // 낙찰하한가보다 높은 선
const mr = minSafeRate(bss, av, lw, target);
ok(mr !== null && calcPrice(bss, av, lw, mr) >= target, `최저 안전 사정률 ${mr}% → ${calcPrice(bss, av, lw, mr)}원 (기준 이상)`);
ok(calcPrice(bss, av, lw, Number((mr - 0.001).toFixed(3))) < target, '한 칸 아래 사정률은 기준 미달(경계 정확)');
near(minSafeRate(bss, av, lw, 0), null, 0, '기준 0이면 null');

// ---------- 3. 즉석 계산기: 98% 미만 경고·실질 최저선 ----------
document.getElementById('c-bssamt').value = '100000000';
document.getElementById('c-aval').value = '2500000';
document.getElementById('c-lwlt').value = '89.745';
document.getElementById('c-rate').value = '100.05';
document.getElementById('c-sungan').value = '92000000';
document.getElementById('c-sungan-basis').value = 'base';
renderCalc();
const calcHtml = document.getElementById('calc-result').innerHTML;
const sunganHtml = document.getElementById('sungan-result').innerHTML;
ok(calcHtml.includes('표준안'), '계산기 3안 렌더');
ok(calcHtml.includes('98% 미만'), '안전선 미달 투찰가에 붉은 경고');
ok(sunganHtml.includes('순공사원가 98% 안전선'), '안전선 카드 표기');
ok(sunganHtml.includes('실질 최저선'), '실질 최저선 비교 카드');
ok(sunganHtml.includes('낙찰 배제 대상'), '미달 시 자동 보정 안내');
const lineVal = sunganLine(92000000, 100.05, 'base');
ok(sunganHtml.includes(formatWon(lineVal)), '안전선 금액 표기 일치');

// 안전선을 아주 낮게 잡으면 경고가 사라져야 한다
document.getElementById('c-sungan').value = '10000000';
renderCalc();
ok(!document.getElementById('calc-result').innerHTML.includes('98% 미만'), '안전선이 낮으면 경고 없음');
ok(document.getElementById('sungan-result').innerHTML.includes('실질 하한입니다'), '안전 시 낙찰하한가가 실질 하한이라는 안내');

// ---------- 4. 공고 카드: 순공사원가 방어선 + 투찰함 버튼 ----------
buildAgencyIndex();
buildAwardIndex();
serverData = window.__GOE_BID_DATA__;
agencyStats = window.__AGENCY_STATS__;
awardsState = window.__BID_AWARDS__;
buildAwardIndex();
const firstItem = serverData.items.find((it) => Number(it.bssamt) > 0 && !isClosedByNow(it.close_dt));
const st0 = JSON.parse(localStorage.getItem('goe_bid_state_v1') || '{}');
st0[firstItem.bid_key] = { status: 'TODO', memo: '', sungan: { cost: Math.round(firstItem.bssamt * 0.93), basis: 'base' } };
localStorage.setItem('goe_bid_state_v1', JSON.stringify(st0));
renderList();
const listHtml = document.getElementById('list').innerHTML;
ok(listHtml.includes('순공사원가 98% 방어선'), '공고 카드에 방어선 블록');
ok(listHtml.includes('data-save-bid-key='), '공고 카드에 투찰함 저장 버튼');
ok(listHtml.includes('🔥 98% 미만') || listHtml.includes('세 안 모두 안전'), '순공사원가 입력 시 상태 배지');
ok(listHtml.includes('최저 안전 사정률'), '패널에 최저 안전 사정률 안내');
console.log('공고 카드 렌더', listHtml.length, '자');

// ---------- 5. 내 투찰함: 빈 상태 ----------
renderBids();
ok(document.getElementById('bids-list').innerHTML.includes('아직 저장한 투찰이 없습니다'), '빈 투찰함 안내');
ok(document.getElementById('bids-summary').innerHTML.includes('저장한 투찰'), '요약 카드 렌더');

// ---------- 6. 저장 → 목록 반영 ----------
openBidModal(bidBaseFromItem(firstItem), { price: firstItem.options[1].price, rate: 100.05 });
document.getElementById('b-memo').value = '테스트 저장';
saveBidEntry();
const saved = loadMyBids();
ok(saved.length === 1, `투찰함 저장 1건 (${saved.length})`);
ok(saved[0].my_price === firstItem.options[1].price, '저장 금액 일치');
ok(saved[0].my_rate === 100.05, '저장 사정률 일치');
ok(JSON.parse(localStorage.getItem('goe_bid_state_v1'))[firstItem.bid_key].status === 'BIDDED', '공고 상태도 투찰완료로 동기화');
renderBids();
ok(document.getElementById('bids-list').innerHTML.includes('테스트 저장'), '투찰함 카드에 메모 표시');
ok(document.getElementById('tab-bids-count').textContent === '1', '탭 배지 1건');

// ---------- 7. 개찰 복기 판정(실제 개찰 결과 사용) ----------
const award = (window.__BID_AWARDS__.items || []).find((a) => a.sector === '기계설비' && a.floor > 0 && a.first > 0 && a.bss > 100000000);
ok(!!award, '기계설비 개찰 표본 확보: ' + (award ? award.no : '-'));
const mkEntry = (price) => ({
  id: 'test_' + price, bid_key: 'G2B-' + award.no, title: award.title, agency: award.org,
  bssamt: award.bss, a_value: 0, lwlt_rate: award.lwlt, sungan_cost: 0, sungan_basis: 'base',
  my_price: price, my_rate: Number((price / award.bss * 100).toFixed(3)), status: 'BIDDED', memo: '', result: null,
});
const belowFloor = reviewFor(mkEntry(award.floor - 1000), award);
ok(belowFloor.verdict.tone === 'rose' && belowFloor.verdict.label.includes('낙찰하한가 미달'), '하한 미달 판정');
ok(belowFloor.floorGapP < 0, '하한 대비 %p 음수');
const aboveFirst = reviewFor(mkEntry(award.first + 1000), award);
ok(aboveFirst.verdict.tone === 'amber' && aboveFirst.verdict.label.includes('1순위보다 높음'), '1순위보다 높은 금액 판정');
ok(aboveFirst.firstGap === 1000, '1순위 대비 금액 차이');
const underFirst = reviewFor(mkEntry(award.floor + Math.round(award.bss * 0.0001)), award);
ok(underFirst.verdict.tone === 'emerald', '1순위보다 낮고 하한 이상이면 1순위 후보 판정');
const overEst = reviewFor(mkEntry(award.est + 1000), award);
ok(overEst.verdict.tone === 'rose' && overEst.verdict.label.includes('예정가격 초과'), '예정가격 초과 판정');
const reviewHtmlOut = reviewHtml(mkEntry(award.floor + 1000), award);
ok(reviewHtmlOut.includes('실제 예정가격') && reviewHtmlOut.includes('낙찰하한가') && reviewHtmlOut.includes('1순위'), '복기 카드 구성');
ok(window.__BID_AWARDS__.items.length >= 500, '개찰 결과 데이터 로드 ' + window.__BID_AWARDS__.items.length + '건');

// 순공사원가 실격 판정
const sunganEntry = { ...mkEntry(award.floor + Math.round(award.bss * 0.0001)), sungan_cost: Math.round(award.bss * 0.95), sungan_basis: 'base' };
const sgReview = reviewFor(sunganEntry, award);
ok(sgReview.line > award.floor, '순공사원가 98%선이 하한가보다 높은 표본');
ok(sgReview.verdict.label.includes('순공사원가 98% 미만'), '순공사원가 실격 판정');

// ---------- 8. 사정률 역산 · 예시 모드 ----------
const backRate = impliedRate(calcPrice(100000000, 2500000, 89.745, 100.05), 100000000, 2500000, 89.745);
near(backRate, 100.05, 0.001, `투찰가 → 사정률 역산 ${backRate.toFixed(4)}%`);
const noRateEntry = mkEntry(award.first + 1000);
delete noRateEntry.my_rate;
const noRateReview = reviewFor(noRateEntry, award);
ok(noRateReview.rateDiff !== null && Math.abs(noRateReview.myRate - 100) < 3, '가정 사정률이 없으면 금액에서 역산');

demoMode = true;
renderBids();
const demoHtml = document.getElementById('bids-list').innerHTML;
const demos = demoEntries();
ok(demoHtml.includes('예시'), '예시 모드 표기');
ok((demoHtml.match(/<article/g) || []).length === demos.length, '예시 카드 개수 일치');
const demoVerdicts = demos.map((e) => reviewFor(e, findAwardFor(e)).verdict.label);
ok(demoVerdicts[0].includes('1순위보다 높음'), '예시 ① 1순위보다 높음: ' + demoVerdicts[0]);
ok(demoVerdicts[1].includes('1순위 후보'), '예시 ② 1순위 후보: ' + demoVerdicts[1]);
ok(demoVerdicts[2].includes('낙찰하한가 미달'), '예시 ③ 하한 미달: ' + demoVerdicts[2]);
ok(demoHtml.includes('낙찰하한가 미달'), '예시 HTML에 무효 사례 포함');
demoMode = false;
renderBids();

// ---------- 9. 결과 직접 입력 ----------
const manual = loadMyBids()[0];
manual.id = 'manual_test';
manual.result = null;
saveMyBids([manual]);
renderBids();
ok(document.getElementById('bids-list').innerHTML.includes('개찰 결과가 아직 없습니다'), '결과 없음 안내');
document.getElementById('res-est-manual_test').value = '100000000';
document.getElementById('res-first-manual_test').value = '91000000';
document.getElementById('res-floor-manual_test').value = '90500000';
document.getElementById('res-winner-manual_test').value = '테스트업체';
saveResultEntry('manual_test');
const afterResult = loadMyBids()[0];
ok(afterResult.result && afterResult.result.est === 100000000, '직접 입력 결과 저장');
const manualReview = findAwardFor(afterResult);
ok(manualReview && manualReview.custom === true && manualReview.floor === 90500000, '직접 입력 결과 매칭');
ok(document.getElementById('bids-list').innerHTML.includes('테스트업체'), '복기 카드에 직접 입력 1순위 업체');

JSON.stringify(__out);
"""


def main() -> int:
    html = INDEX.read_text(encoding="utf-8")
    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    if not scripts:
        print("index.html 에서 인라인 스크립트를 찾지 못했습니다.", file=sys.stderr)
        return 2
    page_script = scripts[-1].replace("\ninit();", "\n").rstrip()
    if "init();" in page_script.splitlines()[-1]:
        page_script = "\n".join(page_script.splitlines()[:-1])

    bundle = "\n".join([
        "var storage = new Map();",
        STUBS,
        (ROOT / "docs" / "agency_stats.js").read_text(encoding="utf-8"),
        (ROOT / "docs" / "data.js").read_text(encoding="utf-8"),
        (ROOT / "docs" / "awards.js").read_text(encoding="utf-8"),
        page_script,
        TESTS,
    ])

    ctx = quickjs.Context()
    ctx.set_memory_limit(256 * 1024 * 1024)
    try:
        result = ctx.eval(bundle)
    except Exception as exc:  # quickjs.JSException
        print("검증 실패:\n", exc, file=sys.stderr)
        return 1

    checks = json.loads(str(result))
    print(f"[ok] {len(checks)}개 항목 통과")
    for line in checks:
        print("  -", line.replace("ok ", "", 1))
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
