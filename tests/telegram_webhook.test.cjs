/**
 * 텔레그램 웹훅(api/telegram.js) 핸들러 로직 단위 테스트.
 * 실행: node --test tests/telegram_webhook.test.cjs
 */

'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');

const bot = require('../api/telegram.js');
const { buildReply, extractKeywords, formatWon, searchItems } = bot;

const NOW = new Date('2026-12-01T10:58:00+09:00');

function item(overrides) {
  return {
    source_system: 'G2B',
    bid_key: overrides.bid_key,
    title: overrides.title,
    agency: overrides.agency || '경기도파주교육지원청',
    region: overrides.region || '경기도',
    close_dt: overrides.close_dt || '2026-12-05 10:00:00',
    bssamt: overrides.bssamt || 27184000,
    detail_url: overrides.detail_url || 'https://www.g2b.go.kr/link/PNPE027_01/single/?bidPbancNo=R26BK01855688&bidPbancOrd=000',
    is_closed: overrides.is_closed == null ? 0 : overrides.is_closed,
  };
}

const DATA = {
  updated_at: '2026-11-30 21:56 KST',
  my_city: '파주시',
  neighbor_cities: ['고양시', '김포시'],
  total: 4,
  items: [
    item({
      bid_key: 'A',
      title: '문산초 급식실 환기설비 개선 기계설비공사',
      agency: '경기도파주교육지원청',
      close_dt: '2026-12-01 14:00:00',
      bssamt: 27184000,
    }),
    item({
      bid_key: 'B',
      title: '(긴급)신둔초 공간재구조화 기계설비공사',
      agency: '경기도이천교육지원청',
      close_dt: '2026-12-02 10:00:00',
      bssamt: 162838000,
    }),
    item({
      bid_key: 'C',
      title: '파주고 냉난방기 교체 전기공사',
      agency: '경기도파주교육지원청',
      close_dt: '2026-12-10 10:00:00',
      bssamt: 88000000,
    }),
    item({
      bid_key: 'D',
      title: '고양중 가스설비 보수공사',
      agency: '경기도고양교육지원청',
      close_dt: '2026-11-28 10:00:00',
      is_closed: 1,
    }),
  ],
};

test('금액 표기', () => {
  assert.equal(formatWon(27184000), '2,718만원');
  assert.equal(formatWon(162838000), '1억 6,284만원');
  assert.equal(formatWon(100000000), '1억원');
  assert.equal(formatWon(0), '미정');
});

test('/start 와 도움말은 봇 소개·예시·버튼을 준다', () => {
  for (const q of ['/start', '/start@goe_mech_bid_bot', '/help', '도움말', '사용법']) {
    const r = buildReply(q, DATA, NOW);
    assert.equal(r.command, 'help', q);
    assert.match(r.text, /오늘 공고/);
    assert.match(r.text, /파주 공고/);
    assert.equal(r.buttons[0][0].url, bot.__constants.WEB_APP_URL);
    assert.equal(r.buttons[0][1].url, bot.__constants.CHANNEL_URL);
  }
});

test('오늘/최근 공고는 마감 전 공고를 마감 순으로 최대 5건 보여준다', () => {
  const r = buildReply('오늘 공고', DATA, NOW);
  assert.equal(r.command, 'today');
  assert.match(r.text, /문산초/);
  assert.match(r.text, /12\/01\(화\) 14:00 · 오늘 마감/);
  assert.match(r.text, /진행 중 3건/);
  // 마감된 D가 진행 중 공고보다 먼저 나오면 안 된다
  assert.ok(r.text.indexOf('문산초') < r.text.indexOf('고양중'));

  const cmd = buildReply('/today', DATA, NOW);
  assert.equal(cmd.command, 'today');
});

test('지역 키워드 검색: 파주 공고', () => {
  const r = buildReply('파주 공고', DATA, NOW);
  assert.equal(r.command, 'search');
  assert.deepEqual(extractKeywords('파주 공고'), ['파주']);
  assert.match(r.text, /검색 결과 2건/);
  assert.match(r.text, /문산초/);
  assert.match(r.text, /파주고/);
  assert.doesNotMatch(r.text, /신둔초/);
});

test('공사 종류 키워드 검색: 냉난방 / 급식실', () => {
  assert.match(buildReply('냉난방', DATA, NOW).text, /파주고/);
  assert.match(buildReply('급식실 알려줘', DATA, NOW).text, /문산초/);
});

test('검색 결과가 없으면 친절히 안내한다', () => {
  const r = buildReply('부산 공고', DATA, NOW);
  assert.equal(r.command, 'search');
  assert.match(r.text, /검색 결과가 없습니다/);
  assert.match(r.text, /\/today/);
});

test('마감 임박은 진행 중 공고를 마감 오름차순으로', () => {
  const r = buildReply('마감 임박', DATA, NOW);
  assert.equal(r.command, 'closing');
  assert.ok(r.text.indexOf('문산초') < r.text.indexOf('신둔초'));
  assert.doesNotMatch(r.text, /고양중/);
  assert.equal(buildReply('/closing', DATA, NOW).command, 'closing');
});

test('통계는 전체·진행 중·기준 도시·업데이트 시각을 보여준다', () => {
  const r = buildReply('통계', DATA, NOW);
  assert.equal(r.command, 'stats');
  assert.match(r.text, /전체 공고: <b>4건<\/b>/);
  assert.match(r.text, /진행 중\(마감 전\): <b>3건<\/b>/);
  assert.match(r.text, /파주시/);
  assert.match(r.text, /2026-11-30 21:56 KST/);
  assert.equal(buildReply('/stats', DATA, NOW).command, 'stats');
});

test('인사와 잡담은 지원 기능을 안내한다', () => {
  const hello = buildReply('안녕', DATA, NOW);
  assert.equal(hello.command, 'help');
  assert.match(hello.text, /오늘 공고/);
  assert.equal(hello.buttons[0][0].url, bot.__constants.WEB_APP_URL);

  // 검색어를 뽑을 수 없는 메시지(이모지·기호)는 fallback
  const r = buildReply('?', DATA, NOW);
  assert.equal(r.command, 'fallback');
  assert.match(r.text, /오늘 공고/);
});

test('검색은 제목·발주처·지역을 대상으로 한다', () => {
  assert.equal(searchItems(DATA, ['경기도이천'], false).length, 1);
  assert.equal(searchItems(DATA, ['경기도'], false).length, 4);
  const html = buildReply('가스', DATA, NOW).text;
  assert.match(html, /고양중/);
  assert.match(html, /마감되었습니다/);
});

test('제목의 HTML 특수문자는 이스케이프한다', () => {
  const data = { ...DATA, items: [item({ bid_key: 'X', title: 'A&B <테스트> 공사' })] };
  const r = buildReply('오늘 공고', data, NOW);
  assert.match(r.text, /A&amp;B &lt;테스트&gt; 공사/);
});

test('HTTP 핸들러: 시크릿 불일치 403, 시크릿 일치 시 200', async () => {
  process.env.TELEGRAM_WEBHOOK_SECRET = 'test-secret';
  process.env.TELEGRAM_BOT_TOKEN = '123:abc';

  const makeRes = () => {
    const res = {
      statusCode: null,
      body: null,
      status(code) { this.statusCode = code; return this; },
      json(payload) { this.body = payload; return this; },
    };
    return res;
  };

  const denied = makeRes();
  await bot.handler({ method: 'POST', headers: { 'x-telegram-bot-api-secret-token': 'wrong' }, body: {} }, denied);
  assert.equal(denied.statusCode, 403);

  // 채팅 메시지가 아닌 update는 네트워크 없이 200 + skipped
  const skipped = makeRes();
  await bot.handler({
    method: 'POST',
    headers: { 'x-telegram-bot-api-secret-token': 'test-secret' },
    body: { update_id: 1, callback_query: { id: '1', data: 'x' } },
  }, skipped);
  assert.equal(skipped.statusCode, 200);
  assert.equal(skipped.body.skipped, 'no message');

  // 글 없는 채널 게시물(채널 개설 알림·사진)은 채널에 잔소리하지 않고 건너뛴다
  const channelPhoto = makeRes();
  await bot.handler({
    method: 'POST',
    headers: { 'x-telegram-bot-api-secret-token': 'test-secret' },
    body: { update_id: 2, channel_post: { message_id: 5, chat: { id: -1006065738798, type: 'channel' }, new_chat_photo: [] } },
  }, channelPhoto);
  assert.equal(channelPhoto.statusCode, 200);
  assert.equal(channelPhoto.body.skipped, 'channel post without text');

  const health = makeRes();
  await bot.handler({ method: 'GET', headers: {} }, health);
  assert.equal(health.statusCode, 200);
  assert.equal(health.body.ok, true);
});
