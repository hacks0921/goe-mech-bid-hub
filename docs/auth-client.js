/**
 * 경기도교육청 기계설비 입찰 비서 — 공통 인증 · 접속이력 · 상단 회원바 클라이언트 모듈.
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
        .select('id, email, full_name, company, phone, role, status, created_at, last_login_at')
        .eq('id', user.id)
        .maybeSingle();

      const fallbackProfile = {
        id: user.id,
        email: user.email || '',
        full_name: (user.user_metadata && user.user_metadata.full_name) || '',
        company: (user.user_metadata && user.user_metadata.company) || '',
        phone: (user.user_metadata && user.user_metadata.phone) || '',
        role: 'member',
        status: 'active',
      };
      return { configured: true, session: sessData.session, profile: prof || fallbackProfile };
    } catch (err) {
      console.warn('인증 세션 조회 실패:', err);
      return { configured: true, session: null, profile: null };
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

  function renderHeaderAuthControls(state) {
    const nav = document.querySelector('.site-nav');
    if (!nav) return;

    // 기존에 주입된 동적 회원 요소 제거 후 재렌더링
    nav.querySelectorAll('[data-auth-injected="1"]').forEach((el) => el.remove());

    if (!state.configured) {
      const loginLink = document.createElement('a');
      loginLink.href = './auth.html';
      loginLink.setAttribute('data-auth-injected', '1');
      if (currentPageFile() === 'auth.html') loginLink.classList.add('is-active');
      loginLink.textContent = '🔐 로그인';
      nav.appendChild(loginLink);
      return;
    }

    if (!state.session || !state.profile) {
      const loginLink = document.createElement('a');
      loginLink.href = './auth.html';
      loginLink.setAttribute('data-auth-injected', '1');
      if (currentPageFile() === 'auth.html') loginLink.classList.add('is-active');
      loginLink.textContent = '🔐 로그인 · 가입';
      nav.appendChild(loginLink);
      return;
    }

    if (state.profile.role === 'admin') {
      const adminLink = document.createElement('a');
      adminLink.href = './admin.html';
      adminLink.setAttribute('data-auth-injected', '1');
      if (currentPageFile() === 'admin.html') adminLink.classList.add('is-active');
      adminLink.textContent = '⚙️ 회원관리';
      nav.appendChild(adminLink);
    }

    const userPill = document.createElement('span');
    userPill.setAttribute('data-auth-injected', '1');
    userPill.className = 'site-user-pill';
    const displayName = escapeAuthHtml(state.profile.full_name || state.profile.email.split('@')[0]);
    const roleTag = state.profile.role === 'admin' ? ' (관리자)' : '';
    userPill.innerHTML = `<span>👤 ${displayName}${roleTag}</span><button type="button" id="btn-site-logout" class="site-logout-btn">로그아웃</button>`;
    nav.appendChild(userPill);

    const logoutBtn = document.getElementById('btn-site-logout');
    if (logoutBtn) {
      logoutBtn.addEventListener('click', async () => {
        try {
          await client.auth.signOut();
        } catch {}
        window.location.href = './auth.html';
      });
    }
  }

  async function guardAndInit(options) {
    const opts = options || {};
    const state = await fetchCurrentSessionAndProfile();
    renderHeaderAuthControls(state);

    if (!state.configured) {
      return state;
    }

    const isAuthPage = currentPageFile() === 'auth.html';
    if (state.profile && state.profile.status === 'suspended') {
      try { await client.auth.signOut(); } catch {}
      if (!isAuthPage) {
        window.location.href = './auth.html?reason=suspended';
      }
      return { ...state, session: null, profile: null, blocked: 'suspended' };
    }

    const shouldRequireLogin = opts.requireAuth !== undefined ? opts.requireAuth : Boolean(cfg.requireAuth);
    if (shouldRequireLogin && !state.session && !isAuthPage) {
      const nextParam = encodeURIComponent(currentPageFile() + (window.location.search || ''));
      window.location.href = `./auth.html?next=${nextParam}`;
      return state;
    }

    if (opts.requireAdmin && (!state.profile || state.profile.role !== 'admin')) {
      return { ...state, forbidden: true };
    }

    if (state.session && state.profile && !isAuthPage) {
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
    escapeHtml: escapeAuthHtml,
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
