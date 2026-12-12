/**
 * 텔레그램 봇(@goe_mech_bid_bot) 웹훅 엔드포인트 — Vercel Serverless Function (Node.js, 의존성 없음)
 *
 * 동작:
 * - 텔레그램이 보내는 update(JSON)를 받아 질문에 맞는 답장을 sendMessage로 전송
 *   (1:1 채팅과 봇과 함께 쓰는 채널 @goe_mech_bid 의 글 모두 처리, 글 없는 채널 게시물은 무시)
 * - 공고 데이터는 GitHub Pages의 docs/data.json을 실시간 fetch (인스턴스별 60초 캐시, CDN 캐시 우회용 쿼리 파라미터)
 * - 봇 토큰은 process.env.TELEGRAM_BOT_TOKEN, 웹훅 시크릿은 process.env.TELEGRAM_WEBHOOK_SECRET 에서만 읽는다.
 * - TELEGRAM_WEBHOOK_SECRET이 설정돼 있으면 x-telegram-bot-api-secret-token 헤더가 일치해야 처리한다.
 *
 * 지원 질문:
 * - /start, /help, 도움말, 사용법 : 봇 소개 + 예시 + 웹/채널 버튼
 * - /today, 오늘 공고, 신규 공고, 최근 공고 : 마감 전 공고 최대 5건
 * - /closing, 마감 임박 : 마감이 가까운 순 최대 5건
 * - /stats, 통계, 요약 : 전체·진행 중·마감 건수, 기준 도시, 마지막 업데이트
 * - 그 외 : 지역/키워드 검색 (예: 파주 공고, 고양, 냉난방, 급식실)
 * 로컬 검증: node --test tests/telegram_webhook.test.cjs
 */

'use strict';

const WEB_APP_URL = 'https://hacks0921.github.io/goe-mech-bid-hub/';
const CHANNEL_URL = 'https://t.me/goe_mech_bid';

// 공고 데이터 소스 (앞에서부터 시도)
const DATA_URLS = [
  'https://hacks0921.github.io/goe-mech-bid-hub/data.json',
  'https://raw.githubusercontent.com/hacks0921/goe-mech-bid-hub/main/docs/data.json',
];

const DATA_TIMEOUT_MS = 7000;
const DATA_CACHE_TTL_MS = 60 * 1000;
const TELEGRAM_TIMEOUT_MS = 8000;
const MAX_ITEMS = 5;
const KST_OFFSET_MS = 9 * 60 * 60 * 1000;
const WEEKDAY_NAMES = ['일', '월', '화', '수', '목', '금', '토'];

// 검색어에서 걷어낼 불용어/조사
const STOPWORDS = new Set([
  '공고', '공고문', '입찰', '입찰공고', '찾아줘', '찾아', '알려줘', '검색', '검색해줘', '보여줘',
  '리스트', '목록', '좀', '해줘', '있어', '있나', '있어?', '뭐', '뭐야', '관련', '대한', '건',
  '개', '은', '는', '이', '가', '을', '를', '의', '에', '에서', '으로', '로', '와', '과', '도',
  'and', 'the', 'for', 'in', 'of',
]);
const STOPWORD_SUFFIXES = ['공고', '찾아줘', '알려줘', '검색해줘', '보여줘', '검색', '목록', '리스트'];

// ────────────────────────────── 포맷 도우미 ──────────────────────────────

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/** 금액을 '2,718만원' / '1억 6,284만원' 형태로 */
function formatWon(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return '미정';
  const eok = Math.floor(n / 100000000);
  const man = Math.round((n % 100000000) / 10000);
  if (eok > 0) {
    return man > 0 ? `${eok}억 ${man.toLocaleString('ko-KR')}만원` : `${eok}억원`;
  }
  if (man > 0) return `${man.toLocaleString('ko-KR')}만원`;
  return `${n.toLocaleString('ko-KR')}원`;
}

/** 'YYYY-MM-DD HH:MM:SS' (KST) → Date */
function parseKstDate(text) {
  const m = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?/.exec(String(text || '').trim());
  if (!m) return null;
  const [, y, mo, d, h = '00', mi = '00', s = '00'] = m;
  return new Date(Date.UTC(+y, +mo - 1, +d, +h, +mi, +s) - KST_OFFSET_MS);
}

/** 현재 시각(주입 없으면 실제 시각) */
function currentTime(now) {
  return now instanceof Date && !Number.isNaN(now.getTime()) ? now : new Date();
}

/** KST 기준 날짜만 남긴 일수 차이 */
function kstDayDiff(from, to) {
  const a = new Date(from.getTime() + KST_OFFSET_MS);
  const b = new Date(to.getTime() + KST_OFFSET_MS);
  const dayA = Date.UTC(a.getUTCFullYear(), a.getUTCMonth(), a.getUTCDate());
  const dayB = Date.UTC(b.getUTCFullYear(), b.getUTCMonth(), b.getUTCDate());
  return Math.round((dayB - dayA) / 86400000);
}

/** 마감일시 → '12/02(수) 10:00' + '· D-1' 같은 배지 */
function formatClose(closeDt, now) {
  const at = parseKstDate(closeDt);
  if (!at) return '마감일 미정';
  const d = new Date(at.getTime() + KST_OFFSET_MS);
  const base = `${String(d.getUTCMonth() + 1).padStart(2, '0')}/${String(d.getUTCDate()).padStart(2, '0')}`
    + `(${WEEKDAY_NAMES[d.getUTCDay()]}) ${String(d.getUTCHours()).padStart(2, '0')}:${String(d.getUTCMinutes()).padStart(2, '0')}`;
  const diff = kstDayDiff(currentTime(now), at);
  if (diff < 0) return `${base} · 마감`;
  if (diff === 0) return `${base} · 오늘 마감`;
  if (diff === 1) return `${base} · 내일 마감`;
  return `${base} · D-${diff}`;
}

function formatUpdatedAt(value) {
  const at = parseKstDate(value);
  if (!at) return String(value || '알 수 없음');
  const d = new Date(at.getTime() + KST_OFFSET_MS);
  const pad = (v) => String(v).padStart(2, '0');
  return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())} KST`;
}

// ────────────────────────────── 공고 선택/요약 ──────────────────────────────

function isOpen(item) {
  return item && Number(item.is_closed) === 0;
}

function sortByClose(a, b) {
  const ta = parseKstDate(a && a.close_dt);
  const tb = parseKstDate(b && b.close_dt);
  return (ta ? ta.getTime() : Number.MAX_SAFE_INTEGER) - (tb ? tb.getTime() : Number.MAX_SAFE_INTEGER);
}

/** 마감 전 우선 정렬: 진행 중 → 마감 순, 그다음 마감이 가까운 순 */
function sortPreferOpen(items) {
  return [...items].sort((a, b) => {
    const oa = isOpen(a) ? 0 : 1;
    const ob = isOpen(b) ? 0 : 1;
    if (oa !== ob) return oa - ob;
    return sortByClose(a, b);
  });
}

function openItems(data) {
  return ((data && data.items) || []).filter(isOpen);
}

function itemBlock(item, index, now) {
  const title = escapeHtml(item.title || '(제목 없음)');
  const url = typeof item.detail_url === 'string' && /^https?:\/\//.test(item.detail_url) ? item.detail_url : '';
  const head = url ? `<a href="${escapeHtml(url)}">${title}</a>` : title;
  const kind = [item.bid_type, item.main_category].filter(Boolean).join(' · ');
  const agency = item.agency ? `🏛 ${escapeHtml(item.agency)}` : '';
  const price = `💰 ${formatWon(item.bssamt)}`;
  const close = `⏰ ${formatClose(item.close_dt, now)}`;
  const lines = [`<b>${index + 1}.</b> ${head}`];
  if (kind) lines.push(`📦 ${escapeHtml(kind)}`);
  if (agency) lines.push(agency);
  lines.push(`${price} · ${close}`);
  return lines.join('\n');
}

function itemListMessage(items, header, now, footer) {
  const body = items.slice(0, MAX_ITEMS).map((item, i) => itemBlock(item, i, now)).join('\n\n');
  const parts = [header];
  if (body) parts.push(body);
  if (footer) parts.push(footer);
  return parts.join('\n\n');
}

// ────────────────────────────── 질의 해석 ──────────────────────────────

function normalizeText(raw) {
  return String(raw == null ? '' : raw)
    .replace(/^\s*\/\s*/, '/')
    .replace(/\u00a0/g, ' ')
    .trim();
}

/** '/today@goe_mech_bid_bot' → 'today' */
function commandName(text) {
  const m = /^\/([A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?\b/.exec(normalizeText(text));
  return m ? m[1].toLowerCase() : null;
}

/** 검색어 추출: 불용어·조사 제거 후 토큰 배열 */
function extractKeywords(raw) {
  let text = normalizeText(raw).toLowerCase();
  text = text.replace(/\/[A-Za-z0-9_]+(@[A-Za-z0-9_]+)?/g, ' ');
  text = text.replace(/[?!.,"'“”‘’()\[\]{}<>~·…]/g, ' ');
  const tokens = text.split(/\s+/).filter(Boolean);
  const out = [];
  for (const token of tokens) {
    let word = token;
    for (const suffix of STOPWORD_SUFFIXES) {
      if (word.length > suffix.length && word.endsWith(suffix)) {
        word = word.slice(0, -suffix.length);
        break;
      }
    }
    if (!word || STOPWORDS.has(word)) continue;
    if (/^[0-9]+$/.test(word)) continue;
    if (!out.includes(word)) out.push(word);
  }
  return out;
}

function haystack(item) {
  return `${item.title || ''} ${item.agency || ''} ${item.region || ''}`.toLowerCase();
}

/** 모든 키워드가 포함되는 공고 (anyKeyword=true면 하나라도) */
function searchItems(data, keywords, anyKeyword) {
  const pool = ((data && data.items) || []).filter((item) => item && typeof item === 'object');
  const matcher = anyKeyword
    ? (item) => keywords.some((k) => haystack(item).includes(k))
    : (item) => keywords.every((k) => haystack(item).includes(k));
  return sortPreferOpen(pool.filter(matcher));
}

/**
 * 질문 → 답장 페이로드
 * @returns {{command: string, text: string, buttons: Array<Array<{text: string, url: string}>>}}
 */
function buildReply(rawText, data, now) {
  const text = normalizeText(rawText);
  const cmd = commandName(text);
  const lower = text.toLowerCase();
  const items = (data && data.items) || [];
  const buttons = defaultButtons();

  const helpPayload = () => ({
    command: 'help',
    text: [
      '🤖 <b>경기도 입찰 허브 알림 봇</b>',
      '경기도 전 기관(교육청·지자체·공공기관)의 공사·물품·용역 공고를 실시간으로 알려드립니다.',
      '',
      '<b>이렇게 물어보세요</b>',
      '• <code>/today</code> 또는 <b>오늘 공고</b> — 마감 전 공고 5건',
      '• <b>파주 공고</b>, <b>수원</b>, <b>냉난방</b>, <b>급식실</b> — 지역·키워드 검색',
      '• <code>/closing</code> 또는 <b>마감 임박</b> — 마감이 가까운 순',
      '• <code>/stats</code> 또는 <b>통계</b> — 전체 현황',
      '',
      '새 공고는 수집될 때마다 채널에 자동으로 올라갑니다.',
    ].join('\n'),
    buttons,
  });

  // 1) 시작/도움말
  if (cmd === 'start' || cmd === 'help' || ['도움말', '사용법', '시작', 'help', 'start', '명령어'].includes(lower)) {
    return helpPayload();
  }

  // 1-1) 인사·감사 → 도움말
  if (/^(안녕|하이|헬로|hello|hi|반가|고맙|감사|땡큐|thank|ㅎㅇ|ㅋㅋ|ㅎㅎ)/.test(lower)) {
    return helpPayload();
  }

  // 2) 통계
  if (cmd === 'stats' || /(통계|현황|요약|몇\s*건)/.test(lower)) {
    const total = Number.isFinite(Number(data && data.total)) ? Number(data.total) : items.length;
    const open = openItems(data).length;
    const closed = Math.max(total - open, 0);
    const lines = [
      '📊 <b>입찰 공고 현황</b>',
      `• 전체 공고: <b>${total}건</b>`,
      `• 진행 중(마감 전): <b>${open}건</b>`,
      `• 마감: ${closed}건`,
      `• 기준 지역: ${escapeHtml((data && data.my_city) || '파주시')}`,
    ];
    const typeStats = data && data.stats && data.stats.by_type ? data.stats.by_type : null;
    if (typeStats) {
      const typeText = Object.entries(typeStats).map(([name, count]) => `${name} ${count}`).join(' · ');
      if (typeText) lines.push(`• 구분별: ${escapeHtml(typeText)}`);
    }
    const neighbors = data && Array.isArray(data.neighbor_cities) ? data.neighbor_cities.filter(Boolean) : [];
    if (neighbors.length) lines.push(`• 인접 지역: ${escapeHtml(neighbors.join(', '))}`);
    lines.push(`• 마지막 수집: ${escapeHtml(formatUpdatedAt(data && data.updated_at))}`);
    return { command: 'stats', text: lines.join('\n'), buttons };
  }

  // 3) 마감 임박
  if (cmd === 'closing' || /(마감\s*임박|마감임박|곧\s*마감)/.test(lower)) {
    const list = openItems(data).sort(sortByClose).slice(0, MAX_ITEMS);
    if (list.length === 0) {
      return {
        command: 'closing',
        text: '✅ 지금은 마감이 임박한 공고가 없습니다.\n새 공고가 올라오면 채널로 알려드릴게요.',
        buttons,
      };
    }
    return {
      command: 'closing',
      text: itemListMessage(list, `⏰ <b>마감 임박 공고 ${list.length}건</b>`, now, `전체 ${openItems(data).length}건 진행 중`),
      buttons,
    };
  }

  // 4) 오늘/신규/최근 공고
  if (
    cmd === 'today'
    || cmd === 'new'
    || /(오늘|신규|최근|새로\s*올라온|새\s*공고)/.test(lower)
  ) {
    const list = sortPreferOpen(items).slice(0, MAX_ITEMS);
    if (list.length === 0) {
      return { command: 'today', text: '📭 아직 수집된 공고가 없습니다.\n잠시 후 다시 확인해 주세요.', buttons };
    }
    const openCount = openItems(data).length;
    return {
      command: 'today',
      text: itemListMessage(
        list,
        `📢 <b>최신 공고 ${list.length}건</b>`,
        now,
        `진행 중 ${openCount}건 · 전체 ${items.length}건`,
      ),
      buttons,
    };
  }

  // 5) 지역/키워드 검색
  const keywords = extractKeywords(text);
  if (keywords.length > 0) {
    let found = searchItems(data, keywords, false);
    let note = '';
    if (found.length === 0) {
      found = searchItems(data, keywords, true);
      if (found.length > 0) note = '정확히 맞는 공고가 없어 관련 공고를 보여드립니다.';
    }
    if (found.length === 0) {
      return {
        command: 'search',
        text: [
          `🔍 <b>${escapeHtml(keywords.join(' '))}</b> 검색 결과가 없습니다.`,
          '',
          '다른 지역명이나 공사 종류로 다시 물어보세요. (예: 파주 공고, 냉난방, 급식실)',
          '또는 <code>/today</code>로 마감 전 공고를 볼 수 있어요.',
        ].join('\n'),
        buttons,
      };
    }
    const shown = found.slice(0, MAX_ITEMS);
    const header = `🔍 <b>${escapeHtml(keywords.join(' '))}</b> 검색 결과 ${found.length}건`;
    const footer = [note, shown.some(isOpen) ? '' : '표시된 공고는 모두 마감되었습니다.'].filter(Boolean).join(' ') || undefined;
    return {
      command: 'search',
      text: itemListMessage(shown, header, now, footer),
      buttons,
    };
  }

  // 6) 그 외 (검색어를 뽑지 못한 경우)
  return {
    command: 'fallback',
    text: [
      '무엇을 찾으시는지 조금만 더 알려주세요 🙂',
      '',
      '• <b>오늘 공고</b> — 마감 전 공고 보기',
      '• <b>파주 공고</b>, <b>냉난방</b>, <b>급식실</b> — 지역·키워드 검색',
      '• <code>/stats</code> — 전체 현황',
    ].join('\n'),
    buttons,
  };
}

function defaultButtons() {
  return [[
    { text: '🔍 입찰 비서 열기', url: WEB_APP_URL },
    { text: '📢 알림 채널', url: CHANNEL_URL },
  ]];
}

// ────────────────────────────── 데이터/전송 ──────────────────────────────

let cache = { at: 0, data: null };

async function fetchJson(url) {
  const sep = url.includes('?') ? '&' : '?';
  // GitHub Pages CDN 캐시를 1분 단위로만 재사용
  const bust = Math.floor(Date.now() / DATA_CACHE_TTL_MS);
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), DATA_TIMEOUT_MS);
  try {
    const res = await fetch(`${url}${sep}v=${bust}`, {
      headers: { accept: 'application/json', 'user-agent': 'goe-mech-bid-bot/1.0 (+vercel)' },
      signal: controller.signal,
      cache: 'no-store',
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const json = await res.json();
    if (!json || typeof json !== 'object' || !Array.isArray(json.items)) throw new Error('형식 오류');
    return json;
  } finally {
    clearTimeout(timer);
  }
}

async function loadData(forceRefresh) {
  const fresh = !forceRefresh && cache.data && Date.now() - cache.at < DATA_CACHE_TTL_MS;
  if (fresh) return cache.data;
  const errors = [];
  for (const url of DATA_URLS) {
    try {
      const data = await fetchJson(url);
      cache = { at: Date.now(), data };
      return data;
    } catch (err) {
      errors.push(`${new URL(url).host}: ${err && err.message ? err.message : err}`);
    }
  }
  console.error('[telegram] 공고 데이터 로드 실패', errors.join(' | '));
  if (cache.data) return cache.data; // 만료됐더라도 마지막 데이터로 응답
  return null;
}

async function sendTelegramMessage(token, chatId, payload) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TELEGRAM_TIMEOUT_MS);
  try {
    const res = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      signal: controller.signal,
      body: JSON.stringify({
        chat_id: chatId,
        parse_mode: 'HTML',
        disable_web_page_preview: true,
        ...payload,
      }),
    });
    const json = await res.json().catch(() => ({}));
    return { ok: !!(json && json.ok), status: res.status, error: json && json.description ? json.description : null };
  } catch (err) {
    return { ok: false, status: 0, error: err && err.message ? err.message : String(err) };
  } finally {
    clearTimeout(timer);
  }
}

function parseBody(body) {
  if (body == null) return null;
  if (typeof body === 'object') return body;
  try {
    return JSON.parse(String(body));
  } catch {
    return null;
  }
}

// ────────────────────────────── 핸들러 ──────────────────────────────

async function handler(req, res) {
  if (req.method === 'GET' || req.method === 'HEAD') {
    return res.status(200).json({
      ok: true,
      service: 'goe-mech-bid-bot',
      endpoint: '/api/telegram',
      commands: ['/start', '/today', '/closing', '/stats', '지역·키워드 검색'],
    });
  }
  if (req.method !== 'POST') {
    return res.status(405).json({ ok: false, error: 'method not allowed' });
  }

  const secret = process.env.TELEGRAM_WEBHOOK_SECRET;
  if (secret) {
    const got = req.headers['x-telegram-bot-api-secret-token'];
    if (got !== secret) {
      return res.status(403).json({ ok: false, error: 'invalid webhook secret' });
    }
  }

  const update = parseBody(req.body);
  if (!update || typeof update !== 'object') {
    return res.status(200).json({ ok: true, skipped: 'invalid body' });
  }

  const message = update.message || update.edited_message || update.channel_post;
  if (!message || !message.chat || message.chat.id == null) {
    // 콜백쿼리 등 답장이 필요 없는 update
    return res.status(200).json({ ok: true, skipped: 'no message' });
  }
  if (message.from && message.from.is_bot) {
    return res.status(200).json({ ok: true, skipped: 'from bot' });
  }
  // 알림 채널(@goe_mech_bid)에 올라온 글: 글이 있는 경우에만 채널에서 답한다.
  // (봇이 직접 올린 공고 알림은 텔레그램이 자기 자신에게 update로 보내지 않으므로 되풀이되지 않는다.)
  const isChannel = message.chat.type === 'channel';
  if (isChannel && !String(message.text || '').trim()) {
    return res.status(200).json({ ok: true, skipped: 'channel post without text' });
  }

  const token = process.env.TELEGRAM_BOT_TOKEN;
  if (!token) {
    console.error('[telegram] TELEGRAM_BOT_TOKEN 환경변수가 없습니다.');
    return res.status(200).json({ ok: false, error: 'TELEGRAM_BOT_TOKEN missing' });
  }

  const data = await loadData(false);
  if (!data) {
    await sendTelegramMessage(token, message.chat.id, {
      text: '⚠️ 공고 데이터를 불러오지 못했어요. 잠시 후 다시 시도해 주세요.\n웹에서 바로 확인하실 수 있습니다.',
      reply_markup: { inline_keyboard: defaultButtons() },
    });
    return res.status(200).json({ ok: true, command: 'data-error' });
  }

  const reply = buildReply(message.text || '', data, new Date());
  const sent = await sendTelegramMessage(token, message.chat.id, {
    text: reply.text,
    reply_markup: { inline_keyboard: reply.buttons },
    ...(message.message_id ? { reply_parameters: { message_id: message.message_id, allow_sending_without_reply: true } } : {}),
  });

  if (!sent.ok) console.error('[telegram] 전송 실패', sent.error);
  return res.status(200).json({ ok: sent.ok, command: reply.command, error: sent.error });
}

module.exports = handler;
module.exports.buildReply = buildReply;
module.exports.extractKeywords = extractKeywords;
module.exports.formatWon = formatWon;
module.exports.formatClose = formatClose;
module.exports.parseKstDate = parseKstDate;
module.exports.searchItems = searchItems;
module.exports.handler = handler;
module.exports.__constants = { WEB_APP_URL, CHANNEL_URL, MAX_ITEMS, DATA_URLS };
