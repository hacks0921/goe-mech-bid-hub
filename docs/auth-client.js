/**
 * 경기도 입찰 허브 — 공통 인증 · 접속이력 · 상단 회원바 클라이언트 모듈.
 *
 * 기능:
 * - Supabase Auth 세션 확인 및 토큰 자동 갱신(supabase-js 내장)
 * - 미로그인 시 로그인 페이지(auth.html) 유도 (requireAuth && Supabase 설정 완료 시)
 * - 정지(suspended) 계정 즉시 차단 및 로그아웃 안내
 * - 페이지 진입 시 access_logs 테이블에 접속 이력 자동 기록 (동일 페이지 3분 쿨다운)
 * - 상단 네비게이션 바에 로그인 회원명·관리자 메뉴(⚙️ 회원관리)·로그아웃 버튼 자동 렌더링
 */
(function initGoeAuthModule() {
  const ACCESS_LOG_COOLDOWN_MS = 3 * 60 * 1000;
  const LOG_CACHE_PREFIX = 'goe_last_access_log_';
  const LS_MY_CITY = 'goe_my_city_v1';
  const GYEONGGI_CITIES = [
    '가평군', '고양시', '과천시', '광명시', '광주시', '구리시', '군포시', '김포시',
    '남양주시', '동두천시', '부천시', '성남시', '수원시', '시흥시', '안산시', '안성시',
    '안양시', '양주시', '양평군', '여주시', '연천군', '오산시', '용인시', '의왕시',
    '의정부시', '이천시', '파주시', '평택시', '포천시', '하남시', '화성시',
  ];
  let currentState = { configured: false, session: null, profile: null };
  let syncSaveTimer = null;
  let pendingSyncPatch = {};

  const cfg = (window.__SUPABASE_CONFIG__ && typeof window.__SUPABASE_CONFIG__ === 'object')
    ? window.__SUPABASE_CONFIG__
    : { url: '', anonKey: '', requireAuth: false };

  const isConfigured = Boolean(
    String(cfg.url || '').trim().startsWith('https://')
    && String(cfg.anonKey || '').trim().length > 20
  );

  function currentPageFile() {
    const seg = (window.location.pathname || '').split('/').pop();
    return seg || 'index.html';
  }

  // 비밀번호 재설정 링크가 기본 Site URL(index.html 등)로 진입한 경우 새 비밀번호 설정 화면으로 자동 이동
  if (currentPageFile() !== 'auth.html' && (window.location.hash || '').includes('type=recovery')) {
    window.location.replace(`./auth.html?mode=recovery${window.location.hash}`);
    return;
  }

  let client = null;
  if (isConfigured && window.supabase && typeof window.supabase.createClient === 'function') {
    client = window.supabase.createClient(cfg.url.trim(), cfg.anonKey.trim(), {
      auth: {
        persistSession: true,
        autoRefreshToken: true,
        detectSessionInUrl: true,
      },
    });
    if (currentPageFile() !== 'auth.html' && client.auth && typeof client.auth.onAuthStateChange === 'function') {
      client.auth.onAuthStateChange((event) => {
        if (event === 'PASSWORD_RECOVERY') {
          window.location.replace('./auth.html?mode=recovery');
        }
      });
    }
  }

  function escapeAuthHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function summarizeUserAgent() {
    const ua = navigator.userAgent || '';
    const os = /Windows/i.test(ua) ? 'Windows'
      : (/Macintosh|Mac OS/i.test(ua) ? 'macOS'
        : (/Android/i.test(ua) ? 'Android'
          : (/iPhone|iPad/i.test(ua) ? 'iOS' : 'Other')));
    const br = /Edg\//i.test(ua) ? 'Edge'
      : (/Chrome\//i.test(ua) ? 'Chrome'
        : (/Safari\//i.test(ua) ? 'Safari'
          : (/Firefox\//i.test(ua) ? 'Firefox' : 'Browser')));
    return `${os} · ${br}`;
  }

  async function fetchCurrentSessionAndProfile() {
    if (!client) return { configured: false, session: null, profile: null };
    try {
      const { data: sessData, error: sessErr } = await client.auth.getSession();
      if (sessErr || !sessData || !sessData.session) {
        return { configured: true, session: null, profile: null };
      }
      const user = sessData.session.user;
      const { data: prof } = await client
        .from('goe_profiles')
        .select('id, email, full_name, company, phone, my_city, user_sync, role, status, plan, created_at, last_login_at')
        .eq('id', user.id)
        .maybeSingle();

      const metaCity = (user.user_metadata && user.user_metadata.my_city) || '';
      const fallbackProfile = {
        id: user.id,
        email: user.email || '',
        full_name: (user.user_metadata && user.user_metadata.full_name) || '',
        company: (user.user_metadata && user.user_metadata.company) || '',
        phone: (user.user_metadata && user.user_metadata.phone) || '',
        my_city: metaCity,
        user_sync: {},
        role: 'member',
        status: 'active',
        plan: 'free',
      };
      const resolvedProfile = prof || fallbackProfile;
      if (resolvedProfile.my_city) {
        try { localStorage.setItem(LS_MY_CITY, resolvedProfile.my_city); } catch {}
      }
      currentState = { configured: true, session: sessData.session, profile: resolvedProfile };
      return currentState;
    } catch (err) {
      console.warn('인증 세션 조회 실패:', err);
      currentState = { configured: true, session: null, profile: null };
      return currentState;
    }
  }

  async function recordPageAccess(profile) {
    if (!client || !profile || !profile.id) return;
    const pageFile = currentPageFile();
    const cacheKey = `${LOG_CACHE_PREFIX}${profile.id}_${pageFile}`;
    try {
      const lastTs = Number(sessionStorage.getItem(cacheKey) || '0');
      if (Date.now() - lastTs < ACCESS_LOG_COOLDOWN_MS) return;
      sessionStorage.setItem(cacheKey, String(Date.now()));
    } catch {}

    try {
      await client.from('goe_access_logs').insert({
        user_id: profile.id,
        email: profile.email || '',
        full_name: profile.full_name || '',
        company: profile.company || '',
        page_path: pageFile,
        page_title: document.title || pageFile,
        user_agent: summarizeUserAgent(),
      });
      await client
        .from('goe_profiles')
        .update({ last_login_at: new Date().toISOString() })
        .eq('id', profile.id);
    } catch (err) {
      console.warn('접속 이력 기록 실패:', err);
    }
  }

  function getMyCity() {
    if (currentState && currentState.profile && currentState.profile.my_city) {
      return String(currentState.profile.my_city).trim();
    }
    try {
      return String(localStorage.getItem(LS_MY_CITY) || '').trim();
    } catch {
      return '';
    }
  }

  async function updateMyCity(cityName) {
    const cleanCity = String(cityName || '').trim();
    try { localStorage.setItem(LS_MY_CITY, cleanCity); } catch {}
    if (currentState && currentState.profile) {
      currentState.profile.my_city = cleanCity;
    }
    if (client && currentState && currentState.profile && currentState.profile.id) {
      try {
        const { error } = await client
          .from('goe_profiles')
          .update({ my_city: cleanCity })
          .eq('id', currentState.profile.id);
        if (error) throw error;
      } catch (err) {
        console.warn('내 지역 DB 저장 실패 (로컬은 반영됨):', err);
      }
    }
    renderHeaderAuthControls(currentState);
    if (typeof window.dispatchEvent === 'function' && typeof CustomEvent === 'function') {
      window.dispatchEvent(new CustomEvent('goe-profile-updated', { detail: { my_city: cleanCity } }));
    }
    return cleanCity;
  }

  async function loadUserSync() {
    if (!client || !currentState || !currentState.profile || !currentState.profile.id) return null;
    try {
      const { data, error } = await client
        .from('goe_profiles')
        .select('user_sync')
        .eq('id', currentState.profile.id)
        .maybeSingle();
      if (error || !data || !data.user_sync || typeof data.user_sync !== 'object') return null;
      return data.user_sync;
    } catch (err) {
      console.warn('클라우드 동기화 조회 실패:', err);
      return null;
    }
  }

  function saveUserSync(patch) {
    if (!client || !currentState || !currentState.profile || !currentState.profile.id) return;
    pendingSyncPatch = { ...pendingSyncPatch, ...(patch || {}) };
    if (syncSaveTimer) clearTimeout(syncSaveTimer);
    syncSaveTimer = setTimeout(async () => {
      const uid = currentState && currentState.profile && currentState.profile.id;
      if (!client || !uid) return;
      const merged = {
        ...((currentState.profile && currentState.profile.user_sync) || {}),
        ...pendingSyncPatch,
        updated_at: new Date().toISOString(),
      };
      pendingSyncPatch = {};
      if (currentState.profile) currentState.profile.user_sync = merged;
      try {
        await client.from('goe_profiles').update({ user_sync: merged }).eq('id', uid);
      } catch (err) {
        console.warn('클라우드 동기화 저장 실패:', err);
      }
    }, 500);
  }

  function openCityPickerModal() {
    if (!document || !document.body) return;
    let backdrop = document.getElementById('goe-city-modal-backdrop');
    if (!backdrop) {
      backdrop = document.createElement('div');
      backdrop.id = 'goe-city-modal-backdrop';
      backdrop.className = 'goe-city-modal-backdrop';
      const optionsHtml = '<option value="">경기도 전체 (기본 파주시 우선)</option>'
        + GYEONGGI_CITIES.map((c) => `<option value="${escapeAuthHtml(c)}">${escapeAuthHtml(c)}</option>`).join('');
      backdrop.innerHTML = `
        <div class="goe-city-modal" role="dialog" aria-modal="true" aria-label="내 주력 지역 설정">
          <h3>📍 내 주력 지역(시·군) 설정</h3>
          <p>소재 시·군을 지정하면 공고 리스트에서 해당 지역 공고가 <strong>관내 1순위</strong>로 자동 분류·우선 정렬됩니다.</p>
          <select id="goe-city-select">${optionsHtml}</select>
          <div class="goe-city-modal-actions">
            <button type="button" id="goe-city-cancel" class="goe-city-btn-cancel">취소</button>
            <button type="button" id="goe-city-save" class="goe-city-btn-save">저장 적용</button>
          </div>
        </div>`;
      document.body.appendChild(backdrop);
      backdrop.addEventListener('click', (e) => {
        if (e.target === backdrop) backdrop.classList.remove('open');
      });
      document.getElementById('goe-city-cancel').addEventListener('click', () => {
        backdrop.classList.remove('open');
      });
      document.getElementById('goe-city-save').addEventListener('click', async () => {
        const val = document.getElementById('goe-city-select').value;
        await updateMyCity(val);
        backdrop.classList.remove('open');
      });
    }
    const sel = document.getElementById('goe-city-select');
    if (sel) sel.value = getMyCity();
    backdrop.classList.add('open');
  }

  function renderMobileBottomNav(state) {
    if (!document || !document.body || currentPageFile() === 'auth.html') return;
    const existing = document.getElementById('goe-mobile-bottom-nav');
    if (existing) existing.remove();
    const cur = currentPageFile();
    const isAdmin = Boolean(state && state.profile && state.profile.role === 'admin');
    const items = [
      { href: './index.html', file: 'index.html', ico: '🏠', label: '홈' },
      { href: './v2.html', file: 'v2.html', ico: '📋', label: '공고' },
      { href: './sim.html', file: 'sim.html', ico: '🎯', label: '시뮬' },
      { href: './feedback.html', file: 'feedback.html', ico: '💬', label: '요청' },
      isAdmin
        ? { href: './admin.html', file: 'admin.html', ico: '⚙️', label: '관리' }
        : { href: './guide.html', file: 'guide.html', ico: '📖', label: '용어집' },
    ];
    const bar = document.createElement('nav');
    bar.id = 'goe-mobile-bottom-nav';
    bar.className = 'mobile-bottom-nav';
    bar.setAttribute('aria-label', '모바일 하단 메뉴');
    bar.innerHTML = items.map((it) => `
      <a href="${it.href}" class="${cur === it.file ? 'is-active' : ''}">
        <span class="mnav-ico">${it.ico}</span>
        <span>${it.label}</span>
      </a>`).join('');
    document.body.appendChild(bar);
  }

  function renderHeaderAuthControls(state) {
    renderMobileBottomNav(state);
    const nav = document.querySelector('.site-nav');
    if (!nav) return;

    // 기존에 주입된 동적 회원 요소 제거 후 재렌더링
    nav.querySelectorAll('[data-auth-injected="1"]').forEach((el) => el.remove());

    if (!state.configured || !state.session || !state.profile) {
      const loginLink = document.createElement('a');
      loginLink.href = './auth.html';
      loginLink.setAttribute('data-auth-injected', '1');
      if (currentPageFile() === 'auth.html') loginLink.classList.add('is-active');
      loginLink.textContent = !state.configured ? '🔐 로그인' : '🔐 로그인 · 가입';
      nav.appendChild(loginLink);
      return;
    }

    const displayName = escapeAuthHtml(state.profile.full_name || state.profile.email.split('@')[0]);
    const isAdmin = state.profile.role === 'admin';
    const isVip = isVipOrAdmin(state.profile);
    const roleTag = isAdmin ? ' · 관리자' : (state.profile.plan === 'vip' ? ' · VIP' : '');
    const cityLabel = escapeAuthHtml(getMyCity() || '경기도 전체');
    const activeMenuPage = currentPageFile() === 'admin.html' || currentPageFile() === 'intel.html';

    const wrap = document.createElement('div');
    wrap.setAttribute('data-auth-injected', '1');
    wrap.className = 'site-user-menu';
    wrap.innerHTML = `
      <button type="button" id="btn-site-user-trigger" class="site-user-trigger ${activeMenuPage ? 'is-active' : ''}">
        <span>👤 ${displayName}${roleTag}</span>
        <span style="font-size:10px;opacity:.85">▾</span>
      </button>
      <div id="site-user-dropdown" class="site-user-dropdown">
        <div class="site-user-dropdown-head">
          <strong>${displayName}${roleTag}</strong>
          <span>${escapeAuthHtml(state.profile.company || state.profile.email)}</span>
        </div>
        <button type="button" id="btn-menu-mycity"><span>📍 내 지역 설정</span><span style="font-size:11px;color:#2b5fa8">${cityLabel}</span></button>
        <a href="./auth.html?mode=profile"><span>👤 내 정보 · 탈퇴</span></a>
        <a href="./v2.html#bids"><span>🎯 내 투찰함 · 복기</span></a>
        <a href="./v2.html#folder"><span>📁 내 서류함</span></a>
        ${isVip ? '<a href="./intel.html"><span>🔒 Pro 분석실 (시크릿)</span></a>' : ''}
        ${isAdmin ? '<a href="./admin.html"><span>⚙️ 회원관리 · 이력</span></a>' : ''}
        <button type="button" id="btn-site-logout" class="is-danger"><span>🚪 로그아웃</span></button>
      </div>`;
    nav.appendChild(wrap);

    const trigger = document.getElementById('btn-site-user-trigger');
    const dropdown = document.getElementById('site-user-dropdown');
    if (trigger && dropdown) {
      trigger.addEventListener('click', (e) => {
        e.stopPropagation();
        dropdown.classList.toggle('open');
      });
      document.addEventListener('click', (e) => {
        if (!wrap.contains(e.target)) dropdown.classList.remove('open');
      });
    }

    const cityBtn = document.getElementById('btn-menu-mycity');
    if (cityBtn) {
      cityBtn.addEventListener('click', () => {
        if (dropdown) dropdown.classList.remove('open');
        openCityPickerModal();
      });
    }

    const logoutBtn = document.getElementById('btn-site-logout');
    if (logoutBtn) {
      logoutBtn.addEventListener('click', async () => {
        try { await client.auth.signOut(); } catch {}
        window.location.href = './auth.html';
      });
    }
  }

  /** 활성 상태인 관리자 또는 VIP(Pro) 등급 여부를 판별한다. */
  function isVipOrAdmin(profile) {
    if (!profile || profile.status !== 'active') return false;
    return profile.role === 'admin' || profile.plan === 'vip';
  }

  async function guardAndInit(options) {
    const opts = options || {};
    const state = await fetchCurrentSessionAndProfile();
    renderHeaderAuthControls(state);

    if (!state.configured) {
      return state;
    }

    // 로그인 없이 누구나 열 수 있어야 하는 페이지 (Google Play 심사용 개인정보처리방침·이용약관 포함)
    const PUBLIC_PAGES = ['auth.html', 'privacy.html', 'terms.html'];
    const isPublicPage = PUBLIC_PAGES.includes(currentPageFile());
    if (state.profile && state.profile.status === 'suspended') {
      try { await client.auth.signOut(); } catch {}
      if (!isPublicPage) {
        window.location.href = './auth.html?reason=suspended';
      }
      return { ...state, session: null, profile: null, blocked: 'suspended' };
    }

    const shouldRequireLogin = opts.requireAuth !== undefined ? opts.requireAuth : Boolean(cfg.requireAuth);
    if (shouldRequireLogin && !state.session && !isPublicPage) {
      const nextParam = encodeURIComponent(currentPageFile() + (window.location.search || ''));
      window.location.href = `./auth.html?next=${nextParam}`;
      return state;
    }

    if (opts.requireAdmin && (!state.profile || state.profile.role !== 'admin')) {
      return { ...state, forbidden: true };
    }
    if (opts.requireVip && !isVipOrAdmin(state.profile)) {
      return { ...state, forbidden: true };
    }

    if (state.session && state.profile && !isPublicPage) {
      recordPageAccess(state.profile);
    }

    return state;
  }

  window.GoeAuth = {
    isConfigured,
    getClient: () => client,
    getConfig: () => cfg,
    getState: fetchCurrentSessionAndProfile,
    guardAndInit,
    isVipOrAdmin,
    escapeHtml: escapeAuthHtml,
    GYEONGGI_CITIES,
    getMyCity,
    updateMyCity,
    openCityModal: openCityPickerModal,
    loadUserSync,
    saveUserSync,
  };

  // 페이지에서 수동 호출하지 않아도 일반 페이지(index/v2/sim/guide)는 자동 인증 체크 및 접속 이력 기록 수행
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      if (!window.__GOE_AUTH_MANUAL_INIT__) {
        guardAndInit();
      }
    });
  } else if (!window.__GOE_AUTH_MANUAL_INIT__) {
    guardAndInit();
  }
})();
