/* 경기도 입찰 허브 — PWA 등록 + 「앱으로 설치」 안내
 * - 모든 페이지: 서비스 워커 등록(오프라인/빠른 재방문)
 * - 홈·공고 리스트: 스마트폰 브라우저에서만 설치 배너 표시
 *   · Android/Chrome: beforeinstallprompt 를 잡아 두었다가 바로 설치 창을 띄운다
 *   · iOS Safari: 공유 → 홈 화면에 추가 안내 모달을 띄운다
 */
(function () {
  'use strict';

  var DISMISS_KEY = 'bidhub_install_dismissed_at';
  var DISMISS_DAYS = 14;
  var deferredPrompt = null;
  var barEl = null;

  /* ---------- 1. 서비스 워커 등록 ---------- */
  if ('serviceWorker' in navigator && (location.protocol === 'https:' || location.hostname === 'localhost' || location.hostname === '127.0.0.1')) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register('./sw.js', { scope: './' }).catch(function (err) {
        // 등록 실패는 앱 사용을 막지 않는다(개발 모드·사생활 보호 모드 등)
        console.warn('[입찰 허브] 서비스 워커 등록 실패:', err && err.message);
      });
    });
  }

  /* ---------- 2. 설치 배너 ---------- */
  function isStandalone() {
    return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
      (window.matchMedia && window.matchMedia('(display-mode: fullscreen)').matches) ||
      window.navigator.standalone === true ||
      Boolean(document.referrer && document.referrer.indexOf('android-app://') === 0);
  }

  function isMobileBrowser() {
    var ua = navigator.userAgent || '';
    if (/Android|iPhone|iPad|iPod|Mobile|SamsungBrowser/i.test(ua)) return true;
    // iPadOS 13+ 는 Macintosh UA 로 오지만 터치가 있다
    return navigator.maxTouchPoints > 1 && window.innerWidth <= 1024;
  }

  function isIos() {
    var ua = navigator.userAgent || '';
    if (/iPhone|iPad|iPod/i.test(ua)) return true;
    return /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;
  }

  function isDismissed() {
    try {
      var at = Number(localStorage.getItem(DISMISS_KEY) || 0);
      if (!at) return false;
      return (Date.now() - at) < DISMISS_DAYS * 24 * 60 * 60 * 1000;
    } catch (err) { return false; }
  }

  function dismiss() {
    try { localStorage.setItem(DISMISS_KEY, String(Date.now())); } catch (err) {}
    hideBar();
    hideIosModal();
  }

  function currentPage() {
    var seg = location.pathname.split('/').pop() || '';
    return seg.toLowerCase();
  }

  function shouldShowBanner() {
    var page = currentPage();
    // 홈·공고 리스트, 그리고 로그인 화면(비로그인 첫 방문자가 머무는 곳)
    if (!(page === '' || page === 'index.html' || page === 'v2.html' || page === 'auth.html')) return false;
    if (isStandalone() || isDismissed() || !isMobileBrowser()) return false;
    return true;
  }

  var STYLE = [
    '#pwaInstallBar{position:fixed;left:10px;right:10px;bottom:calc(10px + env(safe-area-inset-bottom));z-index:2147483000;',
    'display:flex;align-items:center;gap:10px;padding:10px 12px;border-radius:14px;',
    'background:linear-gradient(135deg,#12305c 0%,#1e4680 60%,#2b5fa8 100%);color:#fff;',
    'box-shadow:0 12px 26px -10px rgba(18,48,92,.55);border:1px solid rgba(255,255,255,.18);',
    'font-family:"Pretendard Variable",Pretendard,-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;',
    'transform:translateY(140%);opacity:0;transition:transform .28s ease,opacity .28s ease;}',
    '#pwaInstallBar.is-on{transform:translateY(0);opacity:1;}',
    '#pwaInstallBar .pwa-ico{width:38px;height:38px;border-radius:9px;flex:0 0 auto;display:block;}',
    '#pwaInstallBar .pwa-txt{flex:1 1 auto;min-width:0;line-height:1.3;}',
    '#pwaInstallBar .pwa-txt strong{display:block;font-size:13px;font-weight:800;letter-spacing:-.01em;}',
    '#pwaInstallBar .pwa-txt span{display:block;font-size:11px;color:#c7dbf5;margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
    '#pwaInstallBar .pwa-go{flex:0 0 auto;border:0;cursor:pointer;border-radius:10px;background:#fbbf24;color:#12305c;',
    'font-size:12.5px;font-weight:800;padding:9px 13px;font-family:inherit;}',
    '#pwaInstallBar .pwa-go:active{transform:scale(.97);}',
    '#pwaInstallBar .pwa-x{flex:0 0 auto;border:0;background:transparent;color:#9fbbe0;font-size:16px;line-height:1;padding:6px;cursor:pointer;}',
    '#pwaIosModal{position:fixed;inset:0;z-index:2147483001;background:rgba(9,20,38,.55);display:none;align-items:flex-end;justify-content:center;',
    'padding:0 10px calc(10px + env(safe-area-inset-bottom));font-family:"Pretendard Variable",Pretendard,-apple-system,BlinkMacSystemFont,"Apple SD Gothic Neo","Malgun Gothic",sans-serif;}',
    '#pwaIosModal.is-on{display:flex;}',
    '#pwaIosModal .pwa-sheet{width:100%;max-width:460px;background:#fff;border-radius:16px;padding:18px 18px 14px;box-shadow:0 -8px 30px rgba(9,20,38,.3);}',
    '#pwaIosModal h3{margin:0 0 4px;font-size:16px;font-weight:800;color:#12305c;}',
    '#pwaIosModal p{margin:0 0 12px;font-size:12.5px;color:#475569;line-height:1.6;}',
    '#pwaIosModal ol{margin:0 0 14px;padding-left:20px;font-size:13px;color:#0f172a;line-height:1.85;}',
    '#pwaIosModal li strong{color:#1e4680;}',
    '#pwaIosModal .pwa-share{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:5px;',
    'background:#eaf1fa;color:#2b5fa8;font-size:11px;vertical-align:-4px;}',
    '#pwaIosModal .pwa-ok{width:100%;border:0;border-radius:11px;background:#12305c;color:#fff;font-size:13.5px;font-weight:800;padding:12px;cursor:pointer;font-family:inherit;}',
    '@media (prefers-reduced-motion: reduce){#pwaInstallBar{transition:none;}}'
  ].join('');

  function ensureStyles() {
    if (document.getElementById('pwaInstallStyle')) return;
    var st = document.createElement('style');
    st.id = 'pwaInstallStyle';
    st.textContent = STYLE;
    document.head.appendChild(st);
  }

  function buildBar() {
    if (barEl) return barEl;
    ensureStyles();
    barEl = document.createElement('div');
    barEl.id = 'pwaInstallBar';
    barEl.setAttribute('role', 'dialog');
    barEl.setAttribute('aria-label', '앱으로 설치 안내');
    barEl.innerHTML = [
      '<img class="pwa-ico" src="./assets/icon-192.png" alt="" width="38" height="38">',
      '<div class="pwa-txt"><strong>입찰 허브 앱으로 설치</strong><span>홈 화면에 추가하면 앱처럼 바로 열려요</span></div>',
      '<button type="button" class="pwa-go" id="pwaInstallGo">설치</button>',
      '<button type="button" class="pwa-x" id="pwaInstallClose" aria-label="닫기">✕</button>'
    ].join('');
    document.body.appendChild(barEl);
    barEl.querySelector('#pwaInstallClose').addEventListener('click', dismiss);
    barEl.querySelector('#pwaInstallGo').addEventListener('click', onInstallClick);
    return barEl;
  }

  function showBar() {
    if (!document.body) return;
    var bar = buildBar();
    requestAnimationFrame(function () { bar.classList.add('is-on'); });
  }

  function hideBar() {
    if (barEl) barEl.classList.remove('is-on');
  }

  function guideSteps() {
    if (isIos()) {
      return [
        '<h3>📲 홈 화면에 앱으로 추가</h3>',
        '<p>입찰 허브를 아이폰·아이패드 홈 화면에 추가하면 주소창 없이 앱처럼 열립니다.</p>',
        '<ol>',
        '<li>사파리 하단의 <strong>공유</strong> 버튼 <span class="pwa-share">↑</span> 을 누릅니다.</li>',
        '<li>목록을 내려 <strong>「홈 화면에 추가」</strong>를 선택합니다.</li>',
        '<li>오른쪽 위 <strong>「추가」</strong>를 누르면 완료됩니다.</li>',
        '</ol>'
      ].join('');
    }
    return [
      '<h3>📲 앱으로 설치</h3>',
      '<p>브라우저 메뉴에서 앱으로 설치하거나 홈 화면에 추가할 수 있습니다.</p>',
      '<ol>',
      '<li>브라우저 오른쪽 위 <strong>메뉴(⋮)</strong> 를 누릅니다.</li>',
      '<li><strong>「앱 설치」</strong> 또는 <strong>「홈 화면에 추가」</strong>를 선택합니다.</li>',
      '<li>설치를 누르면 홈 화면에 입찰 허브 아이콘이 생깁니다.</li>',
      '</ol>'
    ].join('');
  }

  function showIosModal() {
    ensureStyles();
    var modal = document.getElementById('pwaIosModal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'pwaIosModal';
      modal.innerHTML = [
        '<div class="pwa-sheet" role="dialog" aria-modal="true" aria-label="홈 화면에 추가하는 방법">',
        '<div class="pwa-steps"></div>',
        '<button type="button" class="pwa-ok" id="pwaIosOk">확인</button>',
        '</div>'
      ].join('');
      document.body.appendChild(modal);
      modal.addEventListener('click', function (e) {
        if (e.target === modal) hideIosModal();
      });
      modal.querySelector('#pwaIosOk').addEventListener('click', function () {
        hideIosModal();
        dismiss();
      });
    }
    // iOS / Android 안내 문구를 매번 현재 기기에 맞춰 채운다
    modal.querySelector('.pwa-steps').innerHTML = guideSteps();
    modal.classList.add('is-on');
  }

  function hideIosModal() {
    var modal = document.getElementById('pwaIosModal');
    if (modal) modal.classList.remove('is-on');
  }

  function onInstallClick() {
    if (deferredPrompt) {
      var p = deferredPrompt;
      deferredPrompt = null;
      p.prompt();
      var done = function () {
        hideBar();
        try { localStorage.setItem(DISMISS_KEY, String(Date.now())); } catch (err) {}
      };
      if (p.userChoice && p.userChoice.then) p.userChoice.then(done, done);
      else done();
      return;
    }
    // 프롬프트를 지원하지 않는 브라우저(iOS Safari 등) → 수동 설치 안내
    showIosModal();
  }

  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault();
    deferredPrompt = e;
    if (shouldShowBanner()) showBar();
  });

  window.addEventListener('appinstalled', function () {
    deferredPrompt = null;
    try { localStorage.setItem(DISMISS_KEY, String(Date.now())); } catch (err) {}
    hideBar();
    hideIosModal();
  });

  // standalone 으로 이미 설치된 상태에서 실행되면 배너를 띄우지 않는다
  if (window.matchMedia) {
    var mq = window.matchMedia('(display-mode: standalone)');
    if (mq.addEventListener) {
      mq.addEventListener('change', function (ev) { if (ev.matches) hideBar(); });
    }
  }

  function boot() {
    if (shouldShowBanner()) showBar();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
