/* Party app (2027-01-01, per Shruti): a 🏠 button back to the host's party
   list on every page they open from it (checklist, training guide, prints). */
(function(){
  var onApp = /host-app\.html/.test(location.pathname);
  var fromApp = false;
  try { fromApp = !!localStorage.getItem('ws_train_code') || sessionStorage.getItem('ws_from_host_app') === '1'; } catch(e){}
  if(!onApp && !fromApp) return;
  function add(){
    if(document.getElementById('hostHome')) return;
    var a = document.createElement('a');
    a.id = 'hostHome'; a.href = 'host-app.html'; a.setAttribute('aria-label', 'My parties'); a.textContent = '🏠';
    a.style.cssText = 'position:fixed;left:12px;bottom:calc(14px + env(safe-area-inset-bottom));z-index:9999;width:48px;height:48px;border-radius:50%;background:#1F9D74;color:#fff;display:flex;align-items:center;justify-content:center;font-size:22px;box-shadow:0 4px 14px rgba(0,0,0,.25);text-decoration:none';
    if(onApp) a.onclick = function(e){ e.preventDefault(); if(window.list) window.list(); window.scrollTo(0,0); };
    document.body.appendChild(a);
  }
  if(document.body) add(); else document.addEventListener('DOMContentLoaded', add);
})();
