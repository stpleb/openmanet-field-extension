'use strict';
// Radio Overview: mesh map, neighbor and path tables, phones and position, from /api/field/radio.
const $=id=>document.getElementById(id);
function el(tag,text,cls){const n=document.createElement(tag);if(text!==undefined&&text!==null)n.textContent=text;if(cls)n.className=cls;return n;}
const SVG='http://www.w3.org/2000/svg';
function sv(tag,attrs,text){const n=document.createElementNS(SVG,tag);for(const k in attrs||{})n.setAttribute(k,attrs[k]);if(text!=null)n.textContent=text;return n;}
const has=v=>v!==null&&v!==undefined;
const dbm=v=>has(v)?v+' dBm':'--';
const kbps=v=>!has(v)?'--':v>=1000?(v/1000).toFixed(1)+' Mb/s':Math.round(v)+' kb/s';
const secs=s=>!has(s)?'--':s<1?'<1 s':s<90?Math.round(s)+' s':s<5400?Math.round(s/60)+' min':Math.round(s/3600)+' h';
const POS_KEY='fe.posformat2';
let data=null,selected=null,busy=false;

// ---- Summary cards
function card(label,value,sub,tone){const c=el('div',undefined,'card');const t=el('div',undefined,'card-text');
 t.append(el('div',label,'label'),el('div',value,'value '+(tone||'plain')));if(sub)t.append(el('div',sub,'subvalue'));c.append(t);return c;}
function renderCards(d){
 const box=$('cards');box.replaceChildren();const c=d.counts,h=d.halow||{};
 const traffic=d.links.reduce((a,l)=>l.traffic?a+(l.traffic.rx_kbps+l.traffic.tx_kbps):a,0);
 const sampled=d.links.some(l=>l.traffic);
 box.append(
  card('Links up',String(c.links_up),c.links_weak?c.links_weak+' weak link'+(c.links_weak>1?'s':'')+' to inspect':'No weak links',c.links_up===0?'warn':c.links_weak?'warn':'ok'),
  card('Mesh nodes',String(c.peers),c.direct+' direct · '+(c.peers-c.direct)+' through another node',c.peers===0?'warn':'mesh'),
  card('Observed traffic',sampled?kbps(traffic):'--',sampled?'All mesh links, in + out. Observed, not capacity.':'Needs a second sample, refresh in a moment','radio'),
  card('Phones',String(c.phones),'On this node\'s Wi-Fi','phones'),
  card('HaLow',h.available&&has(h.frequency_mhz)?h.frequency_mhz.toFixed(1)+' MHz':h.available?'No reading':'Not fitted',h.available?[has(h.bandwidth_mhz)?h.bandwidth_mhz+' MHz wide':null,d.airtime?'airtime '+d.airtime.percent+'%':'airtime not reported'].filter(Boolean).join(' · '):null,h.state==='ONLINE'?'ok':'muted'),
  card('Position',d.gps?.state==='FIX'?'GPS fix':d.position?'Set: '+d.position.source:'None',d.gps?.state==='FIX'?(has(d.gps.sats_used)?d.gps.sats_used+' satellites':''):d.gps?.message||'',d.gps?.state==='FIX'?'ok':'muted'));
}

// ---- Mesh map: this node on the left, direct peers in the middle column, nodes reached
// through another node on the right next to their relay. Stays readable on a phone.
function gradeOf(n){return n.direct?(n.grade||'unknown'):'hop';}
function renderMap(d){
 const svg=$('map');svg.replaceChildren();
 const direct=d.nodes.filter(n=>n.direct),hop=d.nodes.filter(n=>!n.direct),pos={};
 const rows=Math.max(1,direct.length,hop.length),W=440,H=Math.max(220,rows*78+50);
 svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
 const X=[70,220,370],col=(list,x)=>list.forEach((n,i)=>{pos[n.id]={x,y:(H-20)*(i+1)/(list.length+1)};});
 const me={x:X[0],y:(H-20)/2};
 col(direct,hop.length?X[1]:X[1]+60);
 hop.sort((a,b)=>(pos[a.via]?.y??0)-(pos[b.via]?.y??0));col(hop,X[2]);
 const lines=sv('g'),dots=sv('g');svg.append(lines,dots);
 const label=(x,y,t,cls)=>sv('text',{x,y,'text-anchor':'middle',class:'ro-lbl '+(cls||'')},t);
 for(const n of d.nodes){
  const p=pos[n.id];const from=n.direct?me:(pos[n.via]||me);
  lines.append(sv('line',{x1:from.x,y1:from.y,x2:p.x,y2:p.y,class:'ro-link g-'+gradeOf(n)+(n.direct?'':' dashed')}));
  const t=n.direct?(has(n.signal_dbm)?n.signal_dbm+' dBm':'no signal reading'):(has(n.throughput_mbps)?n.throughput_mbps+' Mb/s':'');
  if(t)lines.append(label((from.x+p.x)/2,(from.y+p.y)/2-6,t,'ro-lbl-link g-'+gradeOf(n)));
 }
 const node=(x,y,name,cls,id,sub)=>{
  const big=id==='self',g=sv('g',{class:'ro-node '+cls+(selected===id?' sel':''),tabindex:'0',role:'button','aria-label':name});
  g.append(sv('circle',{cx:x,cy:y,r:big?14:10}),label(x,y+(big?30:26),name,'ro-lbl-node'));
  if(sub)g.append(label(x,y+(big?42:38),sub,'ro-lbl-sub'));
  const pick=()=>{selected=id;renderMap(data);renderDetail(data);};
  g.addEventListener('click',pick);g.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();pick();}});
  dots.append(g);};
 node(me.x,me.y,d.self?.name||'This node','self','self','this node');
 for(const n of d.nodes){const p=pos[n.id];node(p.x,p.y,n.name,'g-'+gradeOf(n),n.id,n.direct?(n.best_transport||''):'via '+(n.via_name||'?'));}
 if(!d.nodes.length)svg.append(label(270,me.y+4,'No other node heard in the last 10 s','ro-lbl-sub'));
}
function kv(box,k,v){const r=el('div',undefined,'ro-kv');r.append(el('span',k,'k'),el('span',v==null||v===''?'--':v,'v mono'));box.append(r);}
function renderDetail(d){
 const box=$('map-detail');box.replaceChildren();
 if(!selected){box.append(el('p','Tap a node for details.','note'));return;}
 if(selected==='self'){
  box.append(el('h3',d.self?.name||'This node'));kv(box,'Mesh IP',d.self?.ip);
  for(const i of d.interfaces)kv(box,i.transport+' radio',i.interface+' '+(i.mac||''));return;}
 const n=d.nodes.find(x=>x.id===selected);if(!n){selected=null;renderDetail(d);return;}
 box.append(el('h3',n.name));kv(box,'Mesh IP',n.ip);kv(box,'Version',n.version?String(n.version).replace(/^\d+:/,''):null);
 if(n.direct){
  for(const l of d.links.filter(l=>l.node===n.id)){
   kv(box,l.transport,`${dbm(l.signal_avg_dbm??l.signal_dbm)} · ${has(l.throughput_mbps)?l.throughput_mbps+' Mb/s est.':'--'} · heard ${secs(l.last_heard_s)} ago`);}
 }else{kv(box,'Reached via',n.via_name);kv(box,'Path estimate',has(n.throughput_mbps)?n.throughput_mbps+' Mb/s':null);kv(box,'Last heard',secs(n.last_seen_s)+' ago');}
 if(n.ip){const a=el('a','Open its Field Extension','linkbtn');a.href='http://'+n.ip+':8787/radio';box.append(a);}
}

// ---- Tables
function table(box,cols,rows,empty){
 box.replaceChildren();if(!rows.length){box.append(el('p',empty,'empty'));return;}
 const t=el('table','','ro-table'),hr=el('tr');for(const c of cols)hr.append(el('th',c[0]));t.append(el('thead'));t.tHead.append(hr);
 const tb=el('tbody');for(const r of rows){const tr=el('tr');cols.forEach((c,i)=>{const td=el('td');const v=c[1](r);if(v instanceof Node)td.append(v);else td.textContent=v==null||v===''?'--':v;if(i===0)td.className='name';td.dataset.col=c[0];tr.append(td);});tb.append(tr);}
 t.append(tb);box.append(t);
}
function bars(dbmv,grade){const s=el('span',undefined,'ro-bars g-'+(grade||'unknown'));
 const lvl=!has(dbmv)?0:dbmv>=-55?4:dbmv>=-65?3:dbmv>=-78?2:1;for(let i=1;i<=4;i++){const b=el('i');if(i<=lvl)b.className='on';b.style.height=(i*3+2)+'px';s.append(b);}
 s.append(el('span',' '+dbm(dbmv)));s.title=grade?grade+' signal':'no signal reading';return s;}
function traffic(t){return t?`↓${kbps(t.rx_kbps)} ↑${kbps(t.tx_kbps)}`:'--';}
function renderTables(d){
 table($('neighbors'),[
  ['Node',l=>l.name],['Radio',l=>l.transport+' ('+l.interface+')'],
  ['Signal',l=>bars(l.signal_dbm,l.grade)],['Average',l=>dbm(l.signal_avg_dbm)],
  ['State',l=>l.state],['Observed traffic',l=>traffic(l.traffic)],
  ['PHY rate',l=>has(l.tx_bitrate_mbps)?l.tx_bitrate_mbps+' Mb/s':'--'],
  ['batman est.',l=>has(l.throughput_mbps)?l.throughput_mbps+' Mb/s':'--'],
  ['Last heard',l=>secs(l.last_heard_s)+' ago']],
  d.links,'No direct radio links right now.');
 $('neigh-note').textContent=d.notes.traffic+' PHY rate is the radio\'s current send rate. '+d.notes.throughput;
 table($('paths'),[['Node',p=>p.name],['Via',p=>p.via_name],['First hop radio',p=>p.transport+' ('+p.interface+')'],
  ['Path estimate',p=>has(p.throughput_mbps)?p.throughput_mbps+' Mb/s':'--'],['Last heard',p=>secs(p.last_seen_s)+' ago']],
  d.paths,'Every node is a direct neighbor; nothing is relayed.');
 table($('phones'),[['Phone',p=>p.name||p.ip||p.mac],['Address',p=>p.ip],['Signal',p=>bars(p.signal_dbm,p.grade)],
  ['Observed traffic',p=>traffic(p.traffic)],['Connected',p=>secs(p.connected_s)],['Last heard',p=>secs(p.last_heard_s)+' ago']],
  d.phones,'No phones on this node\'s Wi-Fi.');
}

// ---- Position: MGRS first, then a second format the user picks.
function renderPosition(d){
 const box=$('position');box.replaceChildren();const g=d.gps||{},p=d.position;
 const lat=g.state==='FIX'?g.lat:p?.lat,lon=g.state==='FIX'?g.lon:p?.lon;
 const row=(k,v,tone)=>{const r=el('div',undefined,'trow');r.append(el('div',k,'tname'));const s=el('div',undefined,'tstate mono'+(tone?' '+tone:''));s.append(v instanceof Node?v:document.createTextNode(v==null||v===''?'--':v));r.append(s);box.append(r);return r;};
 if(!has(lat)||!has(lon)){row('Position',g.message||'No GPS fix and no position set','muted');return;}
 const G=window.FEGeo;row('MGRS',G.mgrs(lat,lon)||'Outside MGRS (polar)','info');
 let fmt='dd';try{fmt=localStorage.getItem(POS_KEY)||'dd';}catch{}
 if(!G.FORMATS[fmt]||fmt==='mgrs')fmt='dd';
 const sel=el('select');sel.setAttribute('aria-label','Second position format');
 for(const k of ['dd','dms','utm']){const o=el('option',G.FORMATS[k].label);o.value=k;sel.append(o);}sel.value=fmt;
 const second=el('span',G.FORMATS[fmt].fn(lat,lon));
 sel.addEventListener('change',()=>{try{localStorage.setItem(POS_KEY,sel.value);}catch{}second.textContent=G.FORMATS[sel.value].fn(lat,lon);});
 const w=el('span',undefined,'ro-second');w.append(second,sel);row('Also as',w);
 const alt=g.state==='FIX'?g.alt:p?.alt;row('Altitude',has(alt)?Math.round(alt)+' m MSL':null);
 if(g.state==='FIX'){
  row('Speed / heading',has(g.speed_mps)?(g.speed_mps*3.6).toFixed(1)+' km/h'+(has(g.track_deg)&&g.speed_mps>0.5?' · '+Math.round(g.track_deg)+'°':''):null);
  row('Satellites',has(g.sats_used)?g.sats_used+' used of '+(g.sats_seen??'?')+' seen':null);
  row('Accuracy',has(g.eph_m)?'±'+Math.round(g.eph_m)+' m':null);
  row('Fix age',has(g.fix_age_s)?secs(g.fix_age_s):null,g.fix_age_s>10?'warn':'ok');
  row('Source','GPS ('+(g.mode===3?'3D':'2D')+' fix)');
 }else row('Source',p.source==='set'||p.source==='node'?'Set by hand (no GPS fix)':p.source==='eud'||p.source==='phone'?'From a phone (no GPS fix)':p.source,'warn');
}

// ---- Refresh
async function refresh(){
 if(busy)return;busy=true;$('refresh').disabled=true;
 try{const r=await fetch('/api/field/radio',{signal:AbortSignal.timeout(25000)});if(!r.ok)throw Error(r.status);data=await r.json();
  $('node').textContent=data.self?.name||'Node';document.title=(data.self?.name||'Node')+' · Radio Overview';
  window.FEStrip.render(data.strip);renderCards(data);renderMap(data);renderDetail(data);renderTables(data);renderPosition(data);
  $('updated').textContent='Sampled '+new Date().toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
 }catch{$('updated').textContent='Could not read the radios'+(data?' · showing the last sample':'');}
 $('refresh').disabled=false;busy=false;
}
window.FEStrip.start(true);
$('refresh').addEventListener('click',refresh);
refresh();
setInterval(()=>{if(!document.hidden)refresh();},10000);
