/* Team app (2026-12-21): when a page is opened from the home-screen app
   (standalone, no browser bar), show a small 🏠 button back to hub.html. */
(function(){
  var sa = (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) || window.navigator.standalone;
  if(!sa || /hub\.html/.test(location.pathname)) return;
  function add(){
    var a = document.createElement('a');
    a.href = 'hub.html'; a.setAttribute('aria-label', 'Home'); a.textContent = '🏠';
    a.style.cssText = 'position:fixed;left:12px;bottom:calc(14px + env(safe-area-inset-bottom));z-index:9999;width:46px;height:46px;border-radius:50%;background:#6C4AB6;color:#fff;display:flex;align-items:center;justify-content:center;font-size:22px;box-shadow:0 4px 14px rgba(0,0,0,.25);text-decoration:none';
    document.body.appendChild(a);
  }
  if(document.body) add(); else document.addEventListener('DOMContentLoaded', add);
})();
