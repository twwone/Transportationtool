// AA STAFF App 動畫：換頁轉場方向、按鈕 :active 啟用（放在 <head> 同步載入，pagereveal 要在首次繪製前掛好）
(function () {
  var inApp = /AirAsiaOps/.test(navigator.userAgent);
  if (!inApp) return; // 一般瀏覽器完全不受影響
  var root = document.documentElement, KEY = 'aa-vt';
  root.classList.add('aa-app');

  // App 內返回鍵一律回 App 首頁（.back-btn：航班／W&B，.back-link：班表）
  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('.back-btn, .back-link').forEach(function (a) {
      a.setAttribute('href', '/airasia-app');
      a.removeAttribute('onclick'); // 班表原本用 history.back()，App 裡交給原生返回
      if (a.classList.contains('back-link')) a.textContent = '‹ Home';
    });
  });

  // iOS 要有 touchstart 監聽 :active 才會觸發
  document.addEventListener('touchstart', function () {}, { passive: true });

  // 新版 App 由原生接手換頁（預載＋原生推入動畫），網頁不再播自己的轉場
  if (window.__AA_NATIVE_NAV) return;

  // 只有「點連結」換頁才播轉場；左邊緣滑動返回已有系統動畫，不重播
  document.addEventListener('click', function (e) {
    var a = e.target.closest && e.target.closest('a[href]');
    if (!a || e.defaultPrevented || a.target === '_blank' || a.hasAttribute('download')) return;
    var u = new URL(a.href, location.href);
    if (u.origin !== location.origin || (u.pathname === location.pathname && u.hash)) return;
    var back = u.pathname === '/airasia-app';
    sessionStorage.setItem(KEY, back ? 'back' : 'forward');
  });

  var dir = sessionStorage.getItem(KEY);

  if ('onpagereveal' in window) {
    window.addEventListener('pageswap', function (e) {
      if (e.viewTransition && !sessionStorage.getItem(KEY)) e.viewTransition.skipTransition();
    });
    window.addEventListener('pagereveal', function (e) {
      var d = sessionStorage.getItem(KEY);
      sessionStorage.removeItem(KEY);
      if (!e.viewTransition) return;
      if (!d) { e.viewTransition.skipTransition(); return; }
      root.dataset.vt = d;
      root.classList.add('vt-run');
      e.viewTransition.finished.finally(function () {
        delete root.dataset.vt; // vt-run 保留：拿掉會讓頁面原本的 pageIn 重播一次（閃一下）
      });
    });
  } else if (dir) {
    // 舊系統：只做新頁進場
    sessionStorage.removeItem(KEY);
    root.classList.add('aa-enter-' + dir);
    setTimeout(function () { root.classList.remove('aa-enter-' + dir); }, 500);
  }

  // 從 bfcache 回來時清掉殘留狀態
  window.addEventListener('pageshow', function (e) {
    if (e.persisted) delete root.dataset.vt;
  });
})();
