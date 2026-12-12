#!/usr/bin/env python3
"""docs/index.html 홈 화면(전 공종·전 기관 현황 요약) 렌더 로직을 DOM 스텁 + QuickJS 로 검증한다.

Node.js 없이도 돌 수 있게 quickjs 파이썬 패키지를 쓴다.
  python tests/check_hub_logic.py

검증 범위
  - 진행 중 공고·관내 1순위·개찰 건수 KPI
  - 공사·물품·용역 구분별 진행 건수
  - 업종별·기관별 요약 칩(서버 필드 우선, 구 데이터는 추론)
  - 마감 임박 미리보기 목록과 표준안 추천가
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
const elements = new Map();
function makeEl(id) {
  const el = {
    id, value: '', checked: false, textContent: '', innerHTML: '', dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, appendChild() {}, focus() {}, click() {},
  };
  elements.set(id, el);
  return el;
}
const sumTypeEls = ['공사', '물품', '용역'].map((name) => ({
  textContent: '',
  getAttribute(attr) { return attr === 'data-sum-type' ? name : null; },
}));
document = {
  getElementById(id) { return elements.get(id) || makeEl(id); },
  querySelectorAll(selector) { return selector === '[data-sum-type]' ? sumTypeEls : []; },
  addEventListener() {},
  createElement() { return { style: {}, select() {}, appendChild() {}, removeChild() {}, click() {}, setAttribute() {} }; },
  body: { appendChild() {}, removeChild() {} },
};
localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
window = { location: { protocol: 'file:', origin: 'null', hash: '' }, addEventListener() {}, scrollTo() {}, __BID_AWARDS__: { source: { rows: 546 } } };
fetch = async () => { throw new Error('no network in test'); };
setTimeout = () => 0;
console = { log() {}, warn() {}, error() {} };
"""

TESTS = r"""
const sample = {
  updated_at: '2026-12-12 10:00 KST',
  my_city: '파주시',
  neighbor_cities: ['고양시', '김포시'],
  scope: 'gyeonggi',
  items: [
    { bid_key: 'G2B-1', title: '급식실 환기설비 기계설비공사', agency: '경기도교육청 경기도파주교육지원청', region: '경기도', bid_type: '공사', main_category: '기계설비', agency_group: '경기도교육청', close_dt: '2099-12-31 10:00:00', bssamt: 90000000, priority: 1, options: [{ label: '표준안', rate: 100.05, price: 81000000 }] },
    { bid_key: 'G2B-2', title: '매탄고 냉난방 전기공사', agency: '경기도 수원시청', region: '경기도', bid_type: '공사', main_category: '전기', agency_group: '경기도·지자체', close_dt: '2099-12-31 10:00:00', bssamt: 120000000, priority: 3, options: [{ label: '표준안', rate: 100.05, price: 108000000 }] },
    { bid_key: 'G2B-3', title: '노트북 30대 구입', agency: '경기주택도시공사', region: '전국', bid_type: '물품', main_category: '물품', agency_group: '기타 경기도 기관', close_dt: '2099-12-31 10:00:00', bssamt: 60000000, priority: 3, options: [] },
    { bid_key: 'G2B-4', title: '청사 청소 용역', agency: '경기도청', region: '경기도', bid_type: '용역', main_category: '용역', agency_group: '경기도·지자체', close_dt: '2099-12-31 10:00:00', bssamt: 40000000, priority: 3, options: [] },
    { bid_key: 'G2B-5', title: '지난 공고', agency: '경기도 파주시청', region: '경기도', close_dt: '2000-01-01 10:00:00', bssamt: 30000000, priority: 3, options: [] }
  ]
};

renderHome(sample);
ok(document.getElementById('kpi-open').textContent === '4건', `KPI 진행 4건 (${document.getElementById('kpi-open').textContent})`);
ok(document.getElementById('kpi-p1').textContent === '1건', 'KPI 관내 1순위 1건');
ok(document.getElementById('kpi-awards').textContent === '546건', 'KPI 개찰 546건');
ok(document.getElementById('kpi-updated').textContent.includes('2026-12-12'), '최근 갱신 표기');
const typeCounts = Object.fromEntries(sumTypeEls.map((el) => [el.getAttribute('data-sum-type'), el.textContent]));
ok(typeCounts['공사'] === '2' && typeCounts['물품'] === '1' && typeCounts['용역'] === '1', '구분별 진행 건수 ' + JSON.stringify(typeCounts));

const catHtml = document.getElementById('sum-categories').innerHTML;
ok(catHtml.includes('기계설비') && catHtml.includes('>1<'), '업종별 기계설비 1건');
ok(catHtml.includes('전기') && catHtml.includes('물품') && catHtml.includes('용역'), '업종별 전기·물품·용역 표기');
const groupHtml = document.getElementById('sum-groups').innerHTML;
ok(groupHtml.includes('경기도교육청') && groupHtml.includes('경기도·지자체') && groupHtml.includes('기타 경기도 기관'), '기관별 3구분 표기');
ok(groupHtml.includes('>2<'), '기관별 지자체 2건');

const preview = document.getElementById('preview-list').innerHTML;
ok(preview.includes('표준 추천'), '미리보기 표준 추천가');
ok(preview.includes('sim.html?bid='), '미리보기 시뮬레이션 링크');
ok(preview.includes('환기설비'), '미리보기 공고 제목');

// 마감된 공고만 있는 경우 빈 상태 안내
renderHome({ items: [sample.items[4]] });
ok(document.getElementById('preview-list').innerHTML.includes('진행 중 공고가 없습니다'), '빈 상태 안내');
ok(document.getElementById('sum-categories').innerHTML.includes('진행 중인 공고가 없습니다'), '업종별 빈 상태 안내');

JSON.stringify(__out);
"""


def main() -> int:
    html = INDEX.read_text(encoding="utf-8")
    scripts = re.findall(r"<script>([\s\S]*?)</script>", html)
    if not scripts:
        print("index.html 에서 인라인 스크립트를 찾지 못했습니다.", file=sys.stderr)
        return 2
    page_script = scripts[-1]
    page_script = re.sub(r"\ninitHome\(\);\s*$", "\n", page_script)

    bundle = "\n".join([STUBS, page_script, TESTS])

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
