/* 🗺️ 입찰 허브 한눈에 보기 — 홈 상단 배너 + 모달(YouTube 일부 공개 영상 임베드 · 한 장 지도 포스터)
 *  - 영상 iframe 은 모달을 열 때만 로드하고, 닫으면 about:blank 로 되돌려 재생을 멈춘다.
 *  - ESC · 배경 클릭 · ✕ · 닫기 버튼으로 닫히며, 닫으면 배너 버튼으로 포커스를 돌려 준다.
 */
(function () {
  'use strict';

  var modal = document.getElementById('oneview-modal');
  var openBtn = document.getElementById('oneview-open');
  if (!modal || !openBtn) return;

  var iframe = document.getElementById('oneview-video');
  var lastFocus = null;

  function focusables() {
    var nodes = modal.querySelectorAll('a[href], button, iframe, [tabindex]:not([tabindex="-1"])');
    return Array.prototype.filter.call(nodes, function (el) {
      return !el.disabled && el.getClientRects().length > 0;
    });
  }

  function openModal() {
    lastFocus = document.activeElement;
    modal.hidden = false;
    document.body.classList.add('oneview-lock');
    if (iframe) {
      var src = iframe.getAttribute('data-src');
      if (src && iframe.getAttribute('src') !== src) iframe.setAttribute('src', src);
    }
    var closeBtn = modal.querySelector('.oneview-close-x');
    if (closeBtn) closeBtn.focus();
  }

  function closeModal() {
    modal.hidden = true;
    document.body.classList.remove('oneview-lock');
    if (iframe) iframe.setAttribute('src', 'about:blank');
    var back = lastFocus && typeof lastFocus.focus === 'function' ? lastFocus : openBtn;
    try { back.focus(); } catch (e) {}
  }

  openBtn.addEventListener('click', openModal);

  modal.addEventListener('click', function (e) {
    var closer = e.target.closest ? e.target.closest('[data-oneview-close]') : null;
    if (closer) closeModal();
  });

  document.addEventListener('keydown', function (e) {
    if (modal.hidden) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      closeModal();
      return;
    }
    if (e.key === 'Tab') {
      var list = focusables();
      if (!list.length) return;
      var first = list[0];
      var last = list[list.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  });
})();
