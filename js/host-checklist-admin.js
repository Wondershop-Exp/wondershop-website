/* Host checklist on the booking page — 2026-12-05, per Shruti.
 * Pre-filled from the booking (activities + who's on them, decor job card,
 * spy stations); ops edit stations / who / items, save, and send the host
 * the link (host-checklist.html?t=…). Shows how much the host has ticked.
 * ADMIN ONLY. Backend: backend/routers/host_checklists.py.
 * Uses admin.html globals: apiCall, esc, getName, showToast, ROLE, CURRENT_LEAD_ID.
 */
(function(){
let HC = null, HC_LEAD = null;

window.renderHostChecklist = async function(d){
  const sec = document.getElementById('hcSection'), block = document.getElementById('hcBlock');
  if(!sec || !block) return;
  sec.style.display = 'none'; block.innerHTML = '';
  if(!d || !d.is_booking || ROLE === 'sales') return;
  HC_LEAD = d.lead_id;
  try{ HC = await apiCall('/api/admin/host-checklist/'+d.lead_id); }catch(e){ return; }
  if(String(CURRENT_LEAD_ID) !== String(HC_LEAD)) return;
  sec.style.display = 'block';
  draw();
};
function v(x){ return esc(x == null ? '' : String(x)); }
function draw(){
  const block = document.getElementById('hcBlock'); if(!block) return;
  const p = HC.progress || {done:0,total:0};
  const rows = (HC.stations||[]).map((s,i)=>{
    const n = s.items.length, dn = s.items.filter((_,j)=>((HC.ticks||{})[s.key+'|'+j]||{}).done).length;
    return '<div class="hc-st" data-i="'+i+'" style="border:1px solid var(--li2);border-radius:10px;padding:8px 10px;margin-bottom:8px">'
      + '<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">'
        + '<input type="text" class="hc-name" value="'+v(s.name)+'" placeholder="Station" style="flex:1;min-width:160px;font-weight:700" aria-label="Station">'
        + '<input type="text" class="hc-who" value="'+v(s.who)+'" placeholder="Who is on it" list="vendorNamesList" style="flex:1;min-width:140px" aria-label="Who">'
        + (HC.saved ? '<span style="font-size:12px;font-weight:700;color:'+(n&&dn===n?'#2F855A':'var(--gy)')+'">'+dn+'/'+n+' ticked</span>' : '')
        + '<button type="button" class="icon-btn" title="Remove station" onclick="hcRemove('+i+')">✕</button></div>'
      + '<textarea class="hc-items" rows="'+Math.max(2, Math.min(8, n))+'" style="width:100%;margin-top:6px;font-size:13px" placeholder="One item per line" aria-label="Items">'+v(s.items.join('\n'))+'</textarea></div>';
  }).join('');
  block.innerHTML =
    '<div class="fb-btns" style="margin-bottom:8px;align-items:center">'
      + (HC.saved ? '<span class="dj-chip'+(p.total && p.done===p.total?' ok':p.done?' warn':'')+'">Host ticked '+p.done+' of '+p.total+(HC.opened_at?'':' · link not opened yet')+'</span>' : '<span class="dj-chip">Not saved yet — built from the booking</span>')
      + '<button class="fb-btn pk" onclick="hcSave(this)">'+(HC.saved?'Save':'Create checklist')+'</button>'
      + (HC.saved ? '<button class="fb-btn gh" onclick="hcCopy(this)">📋 Copy link for the host</button><a class="fb-btn gh" href="'+v(HC.link)+'" target="_blank">Open ↗</a>' : '')
      + '<button class="fb-btn gh" onclick="hcRebuild(this)" title="Re-read activities, team, decor card and spy stations from the booking">↻ Rebuild from booking</button></div>'
    + '<div class="dj-muted" style="margin-bottom:8px">Every activity station starts with its easel / standee. Edit items one per line; the host ticks them on the phone.</div>'
    + '<div id="hcList">'+rows+'</div>'
    + '<div class="fb-btns"><button class="fb-btn gh" onclick="hcAdd()">+ Add station</button></div>'
    + (HC.updated_at ? '<div class="fb-meta">Saved '+v(HC.updated_at)+(HC.updated_by?' by '+v(HC.updated_by):'')+'</div>' : '');
}
function read(){
  HC.stations = Array.from(document.querySelectorAll('#hcList .hc-st')).map(el=>{
    const old = HC.stations[+el.dataset.i] || {};
    return {key: old.key||'', name: el.querySelector('.hc-name').value.trim(), who: el.querySelector('.hc-who').value.trim(),
            items: el.querySelector('.hc-items').value.split('\n').map(x=>x.trim()).filter(Boolean)};
  });
}
window.hcAdd = function(){ read(); HC.stations.push({key:'', name:'', who:'', items:['Station easel / standee in place']}); draw(); };
window.hcRemove = function(i){ read(); HC.stations.splice(i,1); draw(); };
window.hcRebuild = async function(btn){
  btn.disabled = true;
  try{ const r = await apiCall('/api/admin/host-checklist/'+HC_LEAD+'/rebuild'); HC.stations = r.stations; draw(); showToast('Rebuilt from the booking — Save to keep it'); }
  catch(e){ if(e.message!=='unauthorized') showToast(e.message); }
  finally{ btn.disabled = false; }
};
async function save(){
  const who = getName();
  if(!who){ showToast('⚠ Set "Editing as" name at the top first.'); return false; }
  read();
  HC = await apiCall('/api/admin/host-checklist/'+HC_LEAD, {method:'POST', body: JSON.stringify({stations: HC.stations, changed_by: who})});
  draw(); return true;
}
window.hcSave = async function(btn){
  btn.disabled = true;
  try{ if(await save()) showToast('✓ Host checklist saved'); }
  catch(e){ if(e.message!=='unauthorized') showToast(e.message); }
  finally{ btn.disabled = false; }
};
window.hcCopy = async function(btn){
  btn.disabled = true;
  try{
    if(!(await save())) return;
    const txt = 'Host checklist for the party — please tick every station before guests arrive:\n'+HC.link;
    try{ await navigator.clipboard.writeText(txt); }
    catch(e){ const t = document.createElement('textarea'); t.value = txt; document.body.appendChild(t); t.select(); document.execCommand('copy'); t.remove(); }
    showToast('✓ Link copied — send it to the host');
  }catch(e){ if(e.message!=='unauthorized') showToast(e.message); }
  finally{ btn.disabled = false; }
};
})();
