'use strict';
// Always-visible status strip and light/dark switch, shared by every Field Extension page.
// Put <div id="fe-strip"></div> on the page; a <span id="fe-theme"></span> gets the theme button.
(function(){
const THEME_KEY='fe.theme';
function applyTheme(t){if(t==='light'||t==='dark')document.documentElement.dataset.theme=t;else delete document.documentElement.dataset.theme;}
function savedTheme(){try{return localStorage.getItem(THEME_KEY);}catch{return null;}}
applyTheme(savedTheme());
function mk(tag,text,cls){const n=document.createElement(tag);if(text!=null)n.textContent=text;if(cls)n.className=cls;return n;}
function themeButton(){
 const slot=document.getElementById('fe-theme');if(!slot)return;
 const b=mk('button','','ghost');b.type='button';
 const isLight=()=>document.documentElement.dataset.theme==='light';   // dark unless switched
 const label=()=>{b.textContent=isLight()?'Dark':'Light';b.setAttribute('aria-label','Switch to '+(isLight()?'dark':'light')+' theme');};
 b.addEventListener('click',()=>{const t=isLight()?'dark':'light';applyTheme(t);try{localStorage.setItem(THEME_KEY,t);}catch{}label();});
 label();slot.replaceChildren(b);
}
let last=null,lastAt=0;
function cell(box,label,value,tone,title){
 const c=mk('div',undefined,'fs-cell'+(tone?' '+tone:''));if(title)c.title=title;
 c.append(mk('span',label,'fs-label'),mk('span',value==null||value===''?'--':value,'fs-value'));box.append(c);
}
function render(s){
 const box=document.getElementById('fe-strip');if(!box)return;
 if(s){last=s;lastAt=Date.now();}s=last;box.replaceChildren();
 if(!s){cell(box,'Status','Reading…','muted');return;}
 const has=v=>v!==null&&v!==undefined;
 cell(box,'Peers',has(s.peers)?String(s.peers):null,s.peers===0?'warn':has(s.peers)?'ok':'muted','Other mesh nodes heard in the last 10 s');
 cell(box,'Phones',has(s.phones)?String(s.phones):null,'plain','Phones on this node\'s Wi-Fi');
 cell(box,'Airtime',has(s.airtime_percent)?s.airtime_percent+'%':'n/a',s.airtime_percent>=80?'bad':s.airtime_percent>=60?'warn':has(s.airtime_percent)?'ok':'muted','HaLow channel busy time; n/a if the radio driver does not report it');
 cell(box,'GPS',s.gps==='FIX'?'Fix'+(has(s.gps_sats)?' · '+s.gps_sats+' sats':''):s.gps==='NO FIX'?'No fix':s.gps?'None':null,s.gps==='FIX'?'ok':s.gps==='NO FIX'?'warn':'muted');
 const bat=has(s.battery_percent)?s.battery_percent+'%'+(has(s.battery_voltage)?' · '+s.battery_voltage.toFixed(2)+' V':'')+(s.charging?' ⚡':s.external_power?' ⏚':''):null;
 cell(box,'Battery',bat,!has(s.battery_percent)?'muted':s.battery_percent<20?'bad':s.battery_percent<40?'warn':'ok',s.charging?'Charging':s.external_power?'On external power':'On battery');
 cell(box,'CPU',has(s.temp_c)?Math.round(s.temp_c)+' °C':null,!has(s.temp_c)?'muted':s.temp_c>=80?'bad':s.temp_c>=70?'warn':'ok','The Pi throttles at 80 to 85 °C');
 cell(box,'Internet',s.internet==='own uplink'?'Own'+(s.uplink?' ('+s.uplink+')':''):s.internet==='via mesh'?'Via mesh':'None',s.internet==='none'?'muted':'ok');
 cell(box,'LoRa',s.lora==='ready'?'Ready':s.lora==='LoRa only'?'LoRa only':'None',s.lora==='ready'?'ok':s.lora==='LoRa only'?'warn':'muted');
 const age=mk('span','','fs-age');age.id='fs-age';box.append(age);tick();
}
function tick(){const a=document.getElementById('fs-age');if(!a||!last)return;
 const s=Math.max(0,Math.round((Date.now()-lastAt)/1000));a.textContent='sample '+s+' s ago';a.className='fs-age'+(s>60?' warn':'');}
async function refresh(){
 try{const r=await fetch('/api/field/strip',{signal:AbortSignal.timeout(15000)});if(r.ok)render(await r.json());else render(null);}catch{render(null);}
}
function start(selfFeed){
 themeButton();render(null);
 if(!selfFeed){refresh();setInterval(()=>{if(!document.hidden)refresh();},15000);}
 setInterval(tick,1000);
}
window.FEStrip={render,start,refresh,applyTheme};
})();
