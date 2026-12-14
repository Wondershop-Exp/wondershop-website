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
    {id:'ventriloquist-show', name:'Ventriloquist Show', tag:'30-minute ventriloquist & puppet show by Ventriloquist Sunny', page:'host-ventriloquist-sunny.html', img:'img/Host/ventriloquist-sunny-carousel-1.jpg'},
    {id:'chitrakathi-show', name:'Chitrakathi Shadow Puppet Show', tag:'Traditional shadow-puppet stories from the Panchatantra', page:'chitrakathi-show.html', img:'img/Chitrakathi/chitrakathi-show-main.jpg'}
  ]
};

/* Digital party page helpers (2026-11-30, per Shruti — "for host, this
   option should come in the host section ... when we choose bubble show,
   show the bubble show page to the customer directly ... so now we are
   building a digital party quote"). The client page is
   decor-options.html?o=<decor>&h=<hosts>&a=<shows>. */
window.WSShare = (function(){
  var SITE = 'https://www.wondershopexperiences.com/';
  var P = window.WS_PROFILES;
  function esc(s){ return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
  // An activity on the quote that has its own show page ("Magic Show", "Bubble Show (30 min)").
  function actFor(name){
    var n = String(name || '').toLowerCase();
    return P.activities.find(function(x){ var k = x.name.toLowerCase().replace(/ show$/, ''); return n.indexOf(x.name.toLowerCase()) >= 0 || (k.length > 4 && n.indexOf(k) >= 0); }) || null;
  }
  // Activities without a show page (2026-12-14)
  function otherActs(list){ return (list || []).filter(function(a){ return a && a.n && !actFor(a.n); }); }
  function actIds(names){ var out = []; (names || []).forEach(function(n){ var a = actFor(n); if(a && out.indexOf(a.id) < 0) out.push(a.id); }); return out; }
  // Host profile chips for the Host section; onToggle is a global function name called with (id, checked).
  function hostChips(selected, onToggle, locked){
    selected = selected || [];
    return '<div style="margin-top:8px;font-size:12px;color:#6B6280;font-weight:700">Host profile to show the client</div><div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:4px">'
      + P.hosts.map(function(h){
          var on = selected.indexOf(h.id) >= 0;
          return '<span style="display:inline-flex;align-items:center;gap:6px;border:1.5px solid ' + (on ? '#E65A96;background:#FDEBF3' : '#EDE6FA;background:#fff') + ';border-radius:99px;padding:4px 10px;font-size:12.5px">'
            + '<label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;margin:0;font-weight:600;text-transform:none;letter-spacing:0;color:#2D2140"><input type="checkbox" style="width:auto;min-height:0;margin:0"' + (on ? ' checked' : '') + (locked ? ' disabled' : '') + ' onchange="' + onToggle + '(\'' + h.id + '\', this.checked)"> ' + esc(h.name) + '</label>'
            + '<a href="' + esc(h.page) + '" target="_blank" rel="noopener" style="color:#6C4AB6;font-weight:700;text-decoration:none" title="Open profile">↗</a></span>';
        }).join('') + '</div>';
  }
  // "Show page" links under the activities that have one.
  function actLinks(names){
    var ids = actIds(names); if(!ids.length) return '';
    return '<div style="margin-top:8px;font-size:12.5px;color:#6B6280">Show pages for the client: ' + ids.map(function(id){ var a = P.activities.find(function(x){ return x.id === id; });
      return '<a href="' + esc(a.page) + '" target="_blank" rel="noopener" style="color:#6C4AB6;font-weight:700;margin-right:10px">' + esc(a.name) + ' ↗</a>'; }).join('') + '<span>— included on the digital party page automatically.</span></div>';
  }
  function partyLink(o){
    var q = [];
    if(o.plan) q.push('p=' + o.plan);   // the whole party plan (2026-12-14)
    if(o.decor) q.push('o=' + encodeURIComponent(o.decor));
    if((o.hosts || []).length) q.push('h=' + o.hosts.join(','));
    if((o.acts || []).length) q.push('a=' + o.acts.join(','));
    // every other activity (2026-12-14): "name~total price" joined by |
    var x = (o.others || []).filter(function(a){ return a && a.n; }).map(function(a){ return a.n + (a.p != null ? '~' + Math.round(a.p) : ''); });
    if(x.length) q.push('x=' + encodeURIComponent(x.join('|')));
    // return gifts: "name~qty~unit price" joined by | (2026-11-30)
    var g = (o.gifts || []).filter(function(x){ return x && x.n; }).map(function(x){ return [x.n, x.q || '', x.p == null ? '' : Math.round(x.p)].join('~'); });
    if(g.length) q.push('g=' + encodeURIComponent(g.join('|')));
    return q.length ? SITE + 'decor-options.html?' + q.join('&') : '';
  }
  // The share bar: Preview / Copy / WhatsApp for the digital party page.
  function bar(o){
    var url = partyLink(o);
    var head = '<div style="font-weight:700;color:#6C4AB6;font-size:13px;letter-spacing:.03em;text-transform:uppercase">📱 Digital party page for the client</div>';
    if(!url) return '<div style="border:1px dashed #C9B8EA;border-radius:12px;padding:12px 14px;background:#FBF9FF">' + head
      + '<div style="font-size:12.5px;color:#6B6280;margin-top:4px">Pick decor options, a host profile (in the Host section), a show (Magic, Science, Bubble, Chitrakathi, Ventriloquist) or return gifts and the client page builds itself.</div></div>';
    var first = String(o.name || '').trim().split(/\s+/)[0];
    var msg = 'Hi' + (first ? ' ' + first : '') + '! Here’s your party plan — decor, host, shows and return gifts, with photos and videos 🎉\n' + url;
    var ph = String(o.phone || '').replace(/\D/g, ''); if(ph.length === 10) ph = '91' + ph;
    var btn = 'border:none;border-radius:99px;padding:7px 13px;font:inherit;font-size:12.5px;font-weight:700;cursor:pointer;text-decoration:none;display:inline-block';
    var bits = o.plan ? ['the full party plan (decor, activities, host, music, gifts…)'] : [];
    if(o.decor) bits.push(o.decor.split(',').length + ' decor option' + (o.decor.split(',').length > 1 ? 's' : ''));
    if((o.hosts || []).length) bits.push(o.hosts.length + ' host');
    if((o.acts || []).length) bits.push(o.acts.length + ' show' + (o.acts.length > 1 ? 's' : ''));
    if((o.others || []).length) bits.push(o.others.length + ' activit' + (o.others.length > 1 ? 'ies' : 'y'));
    if((o.gifts || []).length) bits.push(o.gifts.length + ' return gift' + (o.gifts.length > 1 ? 's' : ''));
    return '<div style="border:1px dashed #C9B8EA;border-radius:12px;padding:12px 14px;background:#FBF9FF">' + head
      + '<div style="font-size:12.5px;color:#6B6280;margin:4px 0 8px">Includes ' + bits.join(' · ') + '.</div>'
      + '<div style="display:flex;gap:8px;flex-wrap:wrap"><a href="' + esc(url) + '" target="_blank" rel="noopener" style="' + btn + ';background:#F3EDFD;color:#6C4AB6">Preview ↗</a>'
      + '<button type="button" style="' + btn + ';background:#EDE6FA;color:#2D2140" onclick="navigator.clipboard.writeText(' + esc(JSON.stringify(url)) + ');this.textContent=\'Copied ✓\'">Copy link</button>'
      + '<a href="https://wa.me/' + ph + '?text=' + encodeURIComponent(msg) + '" target="_blank" rel="noopener" style="' + btn + ';background:#25D366;color:#fff">WhatsApp</a></div></div>';
  }
  return {actFor: actFor, actIds: actIds, otherActs: otherActs, hostChips: hostChips, actLinks: actLinks, partyLink: partyLink, bar: bar};
})();
