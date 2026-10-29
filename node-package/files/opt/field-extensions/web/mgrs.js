'use strict';
// Position formats for the Radio Overview: MGRS (default), UTM, decimal degrees, DMS.
// WGS84 transverse Mercator (Krüger series to 6th order), no external library.
(function(){
const A=6378137,F=1/298.257223563,E2=F*(2-F),EP2=E2/(1-E2),K0=0.9996;
function zoneOf(lat,lon){
 let z=Math.floor((lon+180)/6)+1;
 if(lat>=56&&lat<64&&lon>=3&&lon<12)z=32;            // Norway
 if(lat>=72&&lat<84){if(lon>=0&&lon<9)z=31;else if(lon>=9&&lon<21)z=33;else if(lon>=21&&lon<33)z=35;else if(lon>=33&&lon<42)z=37;}
 return Math.min(60,Math.max(1,z));
}
function utm(lat,lon){
 if(!Number.isFinite(lat)||!Number.isFinite(lon)||lat<-80||lat>84)return null;
 const zone=zoneOf(lat,lon),lon0=((zone-1)*6-180+3)*Math.PI/180;
 const p=lat*Math.PI/180,l=lon*Math.PI/180,s=Math.sin(p),c=Math.cos(p),t=Math.tan(p);
 const N=A/Math.sqrt(1-E2*s*s),T=t*t,C=EP2*c*c,Aa=c*(l-lon0),e4=E2*E2,e6=e4*E2;
 const M=A*((1-E2/4-3*e4/64-5*e6/256)*p-(3*E2/8+3*e4/32+45*e6/1024)*Math.sin(2*p)+(15*e4/256+45*e6/1024)*Math.sin(4*p)-(35*e6/3072)*Math.sin(6*p));
 const x=K0*N*(Aa+(1-T+C)*Aa**3/6+(5-18*T+T*T+72*C-58*EP2)*Aa**5/120)+500000;
 let y=K0*(M+N*t*(Aa*Aa/2+(5-T+9*C+4*C*C)*Aa**4/24+(61-58*T+T*T+600*C-330*EP2)*Aa**6/720));
 if(lat<0)y+=10000000;
 return {zone,band:'CDEFGHJKLMNPQRSTUVWXX'[Math.floor((lat+80)/8)],easting:x,northing:y,south:lat<0};
}
function mgrs(lat,lon,digits=5){
 const u=utm(lat,lon);if(!u)return null;
 const col=Math.floor(u.easting/100000),row=Math.floor(u.northing/100000)%20;
 const colL=['ABCDEFGH','JKLMNPQR','STUVWXYZ'][(u.zone-1)%3][col-1];
 const rowL='ABCDEFGHJKLMNPQRSTUV'[(row+(u.zone%2===0?5:0))%20];
 const d=Math.max(1,Math.min(5,digits)),div=10**(5-d);
 const e=String(Math.floor((u.easting%100000)/div)).padStart(d,'0'),n=String(Math.floor((u.northing%100000)/div)).padStart(d,'0');
 return `${u.zone}${u.band} ${colL}${rowL} ${e} ${n}`;
}
function utmText(lat,lon){const u=utm(lat,lon);return u?`${u.zone}${u.band} ${Math.round(u.easting)}E ${Math.round(u.northing)}N`:null;}
function dd(lat,lon){return `${lat.toFixed(5)}, ${lon.toFixed(5)}`;}
function dmsOne(v,pos,neg){const a=Math.abs(v),d=Math.floor(a),mf=(a-d)*60,m=Math.floor(mf),s=(mf-m)*60;return `${d}°${String(m).padStart(2,'0')}'${s.toFixed(1).padStart(4,'0')}"${v<0?neg:pos}`;}
function dms(lat,lon){return dmsOne(lat,'N','S')+' '+dmsOne(lon,'E','W');}
const FORMATS={mgrs:{label:'MGRS',fn:(a,b)=>mgrs(a,b)},utm:{label:'UTM',fn:utmText},dd:{label:'Lat/Lon',fn:dd},dms:{label:'DMS',fn:dms}};
const api={utm,mgrs,utmText,dd,dms,FORMATS};
if(typeof module!=='undefined')module.exports=api;else window.FEGeo=api;
})();
