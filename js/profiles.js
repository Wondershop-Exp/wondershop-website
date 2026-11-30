/* Host & activity profiles the team can share with a client (2026-11-30, per
   Shruti — "give an option in the sales and booking pages to share host
   profiles with the customer ... a new tab to add activities profiles as
   well - like the science show or bubble show or magic show or any other
   future activities").

   Used by decor-options.html (Hosts / Activities tabs) and the share box on
   sales-leads.html and admin.html. To add a new host or show: make its page
   (e.g. host-<name>.html, <show>-show.html) and add one line below. */
window.WS_PROFILES = {
  hosts: [
    {id:'ritika',            name:'Ritika Karia',          tag:'Party host',            page:'host-ritika.html',             img:'img/Host/ritika-nobg-dark.png',                  quote:'I love how I need to be on my toes and so present with children.'},
    {id:'nimesh',            name:'Nimesh Shinde (MC Nimz)', tag:'Party host & MC',     page:'host-nimesh.html',             img:'img/Host/nemish-nobg-dark.png',                  quote:'Making my audience smile & happy.'},
    {id:'sunny',             name:'Sunny Rangparia',       tag:'Party host',            page:'host-sunny.html',              img:'img/Host/sunny.png',                             quote:'Seeing smiles, hearing laughter, and watching families celebrate together.'},
    {id:'ventriloquist-sunny', name:'Ventriloquist Sunny', tag:'Ventriloquist & host',  page:'host-ventriloquist-sunny.html', img:'img/Host/ventriloquist-sunny-caricature.png',   quote:'Two voices, one mic — and a room full of giggling kids.'}
  ],
  activities: [
    {id:'magic-show',      name:'Magic Show',              tag:'30-minute live magic performance',         page:'magic-show.html',      img:'img/MagicShow/magic-show-main.png'},
    {id:'science-show',    name:'Science Show',            tag:'30-minute interactive science performance', page:'science-show.html',    img:'img/ScienceShow/science-show-main.png'},
    {id:'bubble-show',     name:'Bubble Show',             tag:'30-minute giant bubble performance',        page:'bubble-show.html',     img:'img/BubbleShow/bubble-show-main.png'},
    {id:'chitrakathi-show', name:'Chitrakathi Shadow Puppet Show', tag:'Traditional shadow-puppet stories from the Panchatantra', page:'chitrakathi-show.html', img:'img/Chitrakathi/chitrakathi-show-main.jpg'}
  ]
};

/* Share box (sales + booking pages). WSShare.html(decorIds) → markup;
   the link is decor-options.html?o=<decor>&h=<hosts>&a=<activities>. */
window.WSShare = (function(){
  var SITE = 'https://www.wondershopexperiences.com/';
  function esc(s){ return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
  function html(opts){
    opts = opts || {};
    var P = window.WS_PROFILES, id = 'wsh' + Math.random().toString(36).slice(2, 7);
    var chk = function(kind, x){ return '<label style="display:inline-flex;align-items:center;gap:6px;margin:3px 12px 3px 0;font-size:13px;cursor:pointer"><input type="checkbox" data-k="' + kind + '" value="' + x.id + '" style="width:auto;min-height:0" onchange="WSShare.update(\'' + id + '\')"> ' + esc(x.name) + '</label>'; };
    return '<div id="' + id + '" data-o="' + esc(opts.decor || '') + '" data-phone="' + esc(opts.phone || '') + '" data-name="' + esc(opts.name || '') + '" style="border:1px dashed #C9B8EA;border-radius:12px;padding:12px 14px;background:#FBF9FF">'
      + '<div style="font-weight:700;color:#6C4AB6;font-size:13px;letter-spacing:.03em;text-transform:uppercase;margin-bottom:4px">📤 Share profiles with the client</div>'
      + '<div style="font-size:12.5px;color:#6B6280;margin-bottom:6px">Pick hosts and shows — the client gets one page with tabs' + (opts.decor ? ' (plus the decor options already picked)' : '') + '.</div>'
      + '<div style="font-size:12px;font-weight:700;color:#6B6280;margin-top:4px">Hosts</div><div>' + P.hosts.map(function(x){ return chk('h', x); }).join('') + '</div>'
      + '<div style="font-size:12px;font-weight:700;color:#6B6280;margin-top:6px">Activities &amp; shows</div><div>' + P.activities.map(function(x){ return chk('a', x); }).join('') + '</div>'
      + '<div class="wsh-out" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px"></div></div>';
  }
  function link(box){
    var h = [], a = [];
    box.querySelectorAll('input[data-k]:checked').forEach(function(c){ (c.dataset.k === 'h' ? h : a).push(c.value); });
    var q = [];
    if(box.dataset.o) q.push('o=' + encodeURIComponent(box.dataset.o));
    if(h.length) q.push('h=' + h.join(','));
    if(a.length) q.push('a=' + a.join(','));
    return (h.length || a.length) ? SITE + 'decor-options.html?' + q.join('&') : '';
  }
  function update(id){
    var box = document.getElementById(id), out = box.querySelector('.wsh-out'), url = link(box);
    if(!url){ out.innerHTML = ''; return; }
    var first = (box.dataset.name || '').trim().split(/\s+/)[0];
    var msg = 'Hi' + (first ? ' ' + first : '') + '! Here are the profiles of the hosts and shows we recommend for your party 🎉\n' + url;
    var ph = (box.dataset.phone || '').replace(/\D/g, ''); if(ph.length === 10) ph = '91' + ph;
    var btn = 'border:none;border-radius:99px;padding:7px 13px;font:inherit;font-size:12.5px;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block';
    out.innerHTML = '<a href="' + esc(url) + '" target="_blank" rel="noopener" style="' + btn + ';background:#F3EDFD;color:#6C4AB6">Preview ↗</a>'
      + '<button type="button" style="' + btn + ';background:#EDE6FA;color:#2D2140" onclick="navigator.clipboard.writeText(' + esc(JSON.stringify(url)) + ');this.textContent=\'Copied ✓\'">Copy link</button>'
      + '<a href="https://wa.me/' + ph + '?text=' + encodeURIComponent(msg) + '" target="_blank" rel="noopener" style="' + btn + ';background:#25D366;color:#fff">WhatsApp</a>';
  }
  return {html: html, update: update};
})();
