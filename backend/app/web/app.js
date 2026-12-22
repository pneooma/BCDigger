'use strict';
const $=id=>document.getElementById(id), el=(t,c)=>{const e=document.createElement(t);if(c)e.className=c;return e;};
// Escape for both text and (double/single-quoted) attribute contexts. ALL server-provided
// strings (Bandcamp titles, names, tags, URLs…) are untrusted and must pass through this
// before landing in innerHTML.
const esc=s=>(s??'').toString().replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtTime=s=>{if(!isFinite(s)||s==null)return'0:00';s=Math.floor(s);return Math.floor(s/60)+':'+String(s%60).padStart(2,'0');};
const PHONE=window.matchMedia('(max-width:760px)');   // phone layout breakpoint (mirrors styles.css)
const NPUI={full:false};                              // full-screen Now Playing sheet state (phones)
const isAbort=e=>!!e&&e.name==='AbortError';
const errMsg=(e,fallback)=>(e&&e.message)||(typeof e==='string'&&e)||fallback||'Something went wrong';
// fetch → JSON. Throws on network failure, non-2xx status, or a non-JSON body, so a
// failure can never be mistaken for an empty result. AbortErrors propagate untouched.
// Every /api call carries the app's per-launch secret as an HttpOnly cookie. A sign-out
// that wipes the WebView's cookies drops it too: on 401 {reauth} load / once (which
// hands it back in the app's own WebView) and retry the call.
let _reauthP=null;
const reauth=()=>_reauthP||(_reauthP=fetch('/',{cache:'no-store',credentials:'same-origin'})
  .then(r=>r.ok).catch(()=>false).finally(()=>setTimeout(()=>{ _reauthP=null; },0)));
async function jfetch(u,opts,_again){
  let res;
  try{ res=await fetch(u,opts); }
  catch(e){ if(isAbort(e))throw e; throw new Error('Network error — is the app still running?'); }
  let data=null; try{ data=await res.json(); }catch{}
  if(res.status===401&&data&&data.reauth&&!_again&&await reauth())return jfetch(u,opts,true);
  if(!res.ok){ const err=new Error((data&&data.error)||`Server error (${res.status})`); err.status=res.status; err.data=data; throw err; }
  if(data==null)throw new Error('Unexpected response from the app server');
  return data;
}
const jget=(u,opts)=>jfetch(u,opts).then(d=>exclGate(u,d));
/* ---------- "Not for me" = never show that artist again ----------
   One gate, where discovery data comes in: every list a discovery endpoint returns
   (feeds, Free Finds, stations/search, fan pages, supporters…) loses releases by an
   excluded artist (or an excluded release) before any view sees it — so it covers
   every screen, Load more, auto-fill and queue extension alike. Your own lists (liked,
   playlists, cart, history, tags), artist/album pages and explicit text search are
   left alone. */
const EXCL_GATED=/^\/api\/(myfeed|smartfeed|fanfeed|freefinds|search|supporters|supporter_radio|fan)(?=[?/]|$)/;
const VA_NAMES=new Set(['various artists','various','va','v/a','v.a.','compilation','unknown artist']);
const normArtist=s=>String(s||'').normalize('NFKC').toLowerCase().replace(/\s+/g,' ').trim();
// "A & B", "A, B", "A feat. B", "A vs B", "A / B": each name counts on its own.
function artistTokens(name){
  const n=normArtist(name); if(!n)return [];
  const out=new Set([n]); n.split(/\s*(?:,|&|\+|\/|\bfeat\.?|\bft\.?|\bvs\.?)\s*/).forEach(p=>{ if(p)out.add(p); });
  return [...out].filter(x=>!VA_NAMES.has(x));
}
const urlHost=u=>{ try{ return new URL(u).host.toLowerCase(); }catch{ return ''; } };
let _exclIdx=null;
function exclIndex(){
  if(_exclIdx&&_exclIdx.src===EXCL)return _exclIdx;
  const rel=new Set(), names=new Set(), hosts=new Set();
  (EXCL||[]).forEach(e=>{ const m=String(e&&e.match||''); if(!m)return;
    if(e.kind==='release')rel.add(m);
    else if(/^https?:\/\//i.test(m)){ const h=urlHost(m); if(h)hosts.add(h); }   // an artist page URL
    else names.add(normArtist(m)); });
  return _exclIdx={src:EXCL,rel,names,hosts};
}
function isExcludedT(t){
  if(!t||!EXCL||!EXCL.length)return false;
  const x=exclIndex(), ru=t.releaseUrl||t.url||t.item_url||'';
  if(ru&&x.rel.has(ru))return true;
  if(x.hosts.size){ const h=urlHost(t.artistUrl||t.band_url||''); if(h&&x.hosts.has(h))return true; }
  return !!x.names.size&&artistTokens(t.artist||t.band_name||'').some(a=>x.names.has(a));
}
function exclGate(u,d){
  if(!d||typeof d!=='object'||!EXCL||!EXCL.length||!EXCL_GATED.test(String(u)))return d;
  const isRel=o=>o&&typeof o==='object'&&!Array.isArray(o)&&(o.releaseUrl||o.url||o.item_url)&&('artist' in o||'band_name' in o);
  for(const k of Object.keys(d)){ const v=d[k]; if(Array.isArray(v)&&v.length&&isRel(v[0]))d[k]=v.filter(o=>!isExcludedT(o)); }
  return d;
}
// The play queue can hold rows fetched before a "Not for me": skip those when they come up.
const EXCL_OWN_Q=new Set(['liked','playlist','cart','history','listened','tagged','artist','album','following','textsearch','interrupt']);
// localStorage that never throws (private mode / blocked storage): null / no-op instead.
const lsGet=k=>{ try{ return localStorage.getItem(k); }catch{ return null; } };
const lsSet=(k,v)=>{ try{ localStorage.setItem(k,v); }catch{} };
const jpost=(u,b,opts)=>jfetch(u,{...(opts||{}),method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});
// Toasts float just above the player bar, whatever its height (it grows with the waveform).
// An optional action ({label,fn}) renders a button (e.g. Retry) inside the toast.
function _showToast(t,err,action){ const pl=document.querySelector('.player'), dp=$('dlPanel'), open=dp&&dp.classList.contains('show');
  // Phones: the full-screen Now Playing covers the viewport (its height would push the toast
  // off the top), and a slid-away mini player takes no space — sit at the bottom edge then.
  const plH=!pl||pl.classList.contains('full')||(PHONE.matches&&document.querySelector('.app.mini-off'))?0:pl.offsetHeight;
  t.style.bottom=(plH+14)+'px'; t.style.right=open?(dp.offsetWidth+30)+'px':''; t.style.left=open?'auto':'';
  if(action&&action.fn){ const b=el('button','toast-act'); b.type='button'; b.textContent=action.label||'Retry';
    b.onclick=()=>{ t.className='toast'; action.fn(); }; t.append(' ',b); }
  t.className='toast show'+(err?' err':'')+(action?' has-act':''); clearTimeout(t._h); t._h=setTimeout(()=>t.className='toast',action?8000:4000); }
function toast(m,err,action){const t=$('toast');t.textContent=m;_showToast(t,err,action);}
function toastHTML(m,err){const t=$('toast');t.innerHTML=m;_showToast(t,err);}   // trusted, constant markup only
const failToast=(what,e,retry)=>{ if(isAbort(e))return; toast(what+': '+errMsg(e),true,retry?{label:'Retry',fn:retry}:null); };
// Render a loading / empty / error state into a container. `html` must already be safe;
// `retry` (optional) adds a Retry button so a failed fetch is never a dead end.
function stateBox(box,html,retry,ic,label){
  if(!box)return; box.innerHTML=`<div class="empty">${ic===false?'':`<div class="empty-art${ic==='alert'?' err':''}">${icon(ic||'disc')}</div>`}${html}</div>`;
  const sr=$('srStatus'); if(sr)sr.textContent=box.firstChild.textContent.trim();   // announce to screen readers
  if(retry){ const b=el('button','btn retry'); b.type='button'; b.textContent=label||'Retry'; b.onclick=retry; box.firstChild.append(document.createElement('br'),b); }
}
// Loading: skeleton rows in the main list (a live message + shimmer), a spinner elsewhere.
function loadingBox(box,msg){
  if(!box)return;
  const list=box.id==='rows'||box.classList.contains('rows')||box.classList.contains('fanrows');
  if(!list){ stateBox(box,`<span class="spin" aria-hidden="true"></span> ${esc(msg)}`,null,false); return; }
  const row='<div class="skel-row" aria-hidden="true"><span class="skel s-ix"></span><span class="skel s-art"></span><span class="s-lines"><span class="skel s-l1"></span><span class="skel s-l2"></span></span><span class="skel s-r"></span></div>';
  box.innerHTML=`<div class="skel-wrap"><div class="skel-msg" role="status"><span class="spin" aria-hidden="true"></span> ${esc(msg)}</div>${row.repeat(box.id==='rows'?8:4)}</div>`;
  const sr=$('srStatus'); if(sr)sr.textContent=msg;
}
const errorBox=(box,msg,retry)=>stateBox(box,esc(msg),retry,'alert');
// Bandcamp art ids are numeric; strip anything else so a hostile id can't break out of src="".
const artUrl=(id,sz=7)=>{ const n=String(id??'').replace(/\D/g,''); return n?`https://f4.bcbits.com/img/a${n}_${sz}.jpg`:'/logo.svg'; };
// open in default browser/profile — http(s) only
const openExt=u=>{ if(u&&/^https?:\/\//i.test(u)) fetch('/api/open?url='+encodeURIComponent(u)).catch(()=>toast('Couldn’t open the link',true)); };
// Last-resort net: any promise rejection we didn't handle explicitly still surfaces.
window.addEventListener('unhandledrejection',e=>{ if(isAbort(e.reason))return; toast('Action failed: '+errMsg(e.reason),true); });

/* ---------- app lifecycle + every timer that repeats ----------
   One small scheduler owns all periodic / polling work (Fan Feed check, My Feed badge,
   download polling…). While the app is in the background (Android onStop via
   window.__bcdLifecycle, or document.visibilitychange in a browser) tasks are parked
   instead of firing; on foreground every overdue task runs once as a catch-up
   (staggered a little), the rest resume with the time they had left. Tasks marked
   {bg:true} keep running while hidden. Audio is never touched. */
const LIFE={hidden:document.visibilityState==='hidden', tasks:new Map(), onFg:[]};
function _armTask(name,t){
  clearTimeout(t.timer); t.timer=0;
  if(LIFE.hidden&&!t.bg)return;   // parked until foreground
  t.timer=setTimeout(()=>{ if(LIFE.tasks.get(name)!==t)return; LIFE.tasks.delete(name);
    try{ t.fn(); }catch(e){ console.warn('task '+name,e); } },Math.max(0,t.due-Date.now()));
}
// One-shot task by name; scheduling the same name again replaces it.
function later(name,ms,fn,opts){ cancelTask(name); const t={fn,due:Date.now()+ms,bg:!!(opts&&opts.bg),timer:0}; LIFE.tasks.set(name,t); _armTask(name,t); }
function cancelTask(name){ const t=LIFE.tasks.get(name); if(t){ clearTimeout(t.timer); LIFE.tasks.delete(name); } }
// Periodic task: first run after `first` ms (default `ms`), then every `ms` after each run settles.
function every(name,ms,fn,first){ const tick=()=>{ Promise.resolve().then(fn).catch(()=>{}).finally(()=>later(name,ms,tick)); }; later(name,first==null?ms:first,tick); }
function setLifecycle(state){
  const hidden=state==='background'; if(hidden===LIFE.hidden)return;   // idempotent (native + visibilitychange both report)
  LIFE.hidden=hidden;
  if(hidden){ LIFE.tasks.forEach(t=>{ if(!t.bg){ clearTimeout(t.timer); t.timer=0; } }); return; }
  let k=0; const now=Date.now();
  LIFE.tasks.forEach((t,name)=>{ if(t.timer)return; if(t.due<=now)t.due=now+400+(k++)*5000; _armTask(name,t); });   // catch-up, staggered (no burst on return)
  LIFE.onFg.forEach(f=>{ try{ f(); }catch{} });
}
window.__bcdLifecycle=s=>{ if(s==='background'||s==='foreground')setLifecycle(s); };
document.addEventListener('visibilitychange',()=>setLifecycle(document.hidden?'background':'foreground'));
// Small bounded caches: drop the oldest keys of a plain-object cache (checked every 64 writes).
const _capN=new WeakMap();
function capObj(o,max){ const n=(_capN.get(o)||0)+1; _capN.set(o,n); if(n%64)return; const ks=Object.keys(o); for(let i=0;i<ks.length-max;i++)delete o[ks[i]]; }

/* ---------- icons: Lucide (ISC), vendored in /icons (see icons/icons.js + DESIGN.md) ---------- */
const ICONS=Object.assign({},window.LUCIDE||{});
const FILLED=new Set(['play','pause','prev','next']);   // transport glyphs read better solid
const icon=(n,sw)=>`<svg class="ic" viewBox="0 0 24 24" fill="${FILLED.has(n)?'currentColor':'none'}" stroke="currentColor" stroke-width="${sw||1.75}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[n]||''}</svg>`;
/* ---------- generated cover art: deterministic gradient from a hash of the title ----------
   Used when a release has no art id, and as the fallback when an image fails to load
   (e.g. offline). Only numbers + XML-escaped initials go into the SVG. */
const hash32=s=>{ let h=2166136261; s=String(s||''); for(let i=0;i<s.length;i++){ h^=s.charCodeAt(i); h=Math.imul(h,16777619); } return h>>>0; };
const _PH={};
function phURL(seed){
  seed=String(seed||'?'); if(_PH[seed])return _PH[seed];
  const h=hash32(seed), h1=h%360, h2=(h1+40+((h>>>9)%80))%360, ang=(h>>>17)%360;
  const words=seed.replace(/[^\p{L}\p{N} ]+/gu,' ').trim().split(/\s+/).filter(Boolean);
  const ini=esc(((words[0]||'?')[0]+((words[1]||'')[0]||'')).toUpperCase());
  const svg=`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><defs><linearGradient id="g" gradientTransform="rotate(${ang} .5 .5)"><stop offset="0" stop-color="hsl(${h1},55%,42%)"/><stop offset="1" stop-color="hsl(${h2},60%,22%)"/></linearGradient></defs><rect width="64" height="64" fill="url(#g)"/><circle cx="${18+(h%28)}" cy="${18+((h>>>5)%28)}" r="${14+((h>>>11)%14)}" fill="#fff" fill-opacity=".07"/><text x="32" y="39" text-anchor="middle" font-family="-apple-system,Helvetica,Arial,sans-serif" font-size="20" font-weight="700" fill="#fff" fill-opacity=".82">${ini}</text></svg>`;
  capObj(_PH,600);   // generated covers are cheap to rebuild — keep the cache bounded
  return (_PH[seed]='data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg));
}
// Art for a track/release-like object: the Bandcamp image, else a generated cover.
const artSeed=t=>(t&&((t.album||t.title||'')+' '+(t.artist||'')).trim())||'?';
const artFor=(t,sz=7)=>{ const n=String((t&&t.art_id)??'').replace(/\D/g,''); return n?artUrl(n,sz):phURL(artSeed(t)); };
// Any <img data-ph="seed"> that fails to load swaps to its generated cover (once).
document.addEventListener('error',e=>{ const im=e.target; if(!im||im.tagName!=='IMG'||im.dataset.phd||im.dataset.ph==null)return;
  im.dataset.phd='1'; im.classList.add('ph'); im.src=phURL(im.dataset.ph||'?'); },true);
const randArt=items=>{const w=(items||[]).filter(x=>x&&x.art_id);return w.length?w[Math.floor(Math.random()*w.length)].art_id:null;};
const PLAYED=new Set();   // tracks already heard this session (shuffle skips them)
const pkey=t=>t&&(t.stream||t.releaseUrl);   // dedup key: unresolved tracks have no stream yet

const STATIONS=[
  {name:'Deep House',tags:['deep-house'],slice:'new'},
  {name:'Minimal / Micro',tags:['minimal-house'],slice:'new'},
  {name:'Tech House',tags:['tech-house'],slice:'new'},
  {name:'Techno',tags:['techno'],slice:'new'},
  {name:'Dub Techno',tags:['dub-techno'],slice:'new'},
  {name:'Melodic Techno',tags:['melodic-techno'],slice:'new'},
  {name:'Afro House',tags:['afro-house'],slice:'new'},
  {name:'Disco / Nu-Disco',tags:['nu-disco'],slice:'new'},
  {name:'Electro',tags:['electro'],slice:'new'},
  {name:'Breaks',tags:['breakbeat'],slice:'new'},
  {name:'UK Garage',tags:['uk-garage'],slice:'new'},
  {name:'Acid',tags:['acid'],slice:'new'},
  {name:'Drum & Bass',tags:['drum-and-bass'],slice:'new'},
  {name:'Ambient',tags:['ambient'],slice:'new'},
  {name:'Downtempo',tags:['downtempo'],slice:'top'},
  {name:'Lo-fi House',tags:['lo-fi-house'],slice:'new'},
];
const SURPRISE=['deep-house','minimal','techno','dub-techno','electro','breakbeat','uk-garage','afro-house','nu-disco','acid','idm','ambient','downtempo','house','tech-house','progressive-house','balearic','italo-disco','jungle','footwork','leftfield','microhouse','minimal-techno','dub'];
const FEED_TAXONOMY=[
['electronic','Electronic',['house','techno','tech-house','deep-house','minimal','minimal-house','progressive-house','afro-house','melodic-house','melodic-techno','acid-house','disco-house','soulful-house','organic-house','electro','dance','dubstep','garage','breaks','drum-bass','trance','idm','downtempo','beats','electronica','dub','edm','glitch','chiptune','chillwave','witch-house','juke','footwork','vaporwave','synthwave']],
['acoustic','Acoustic',['folk','singer-songwriter','rock','pop','guitar','americana','electro-acoustic','instrumental','piano','bluegrass','roots']],
['alternative','Alternative',['indie-rock','industrial','shoegaze','grunge','goth','dream-pop','emo','math-rock','britpop','jangle-pop']],
['ambient','Ambient',['chill-out','drone','dark-ambient','soundscapes','field-recordings','atmospheric','meditation','noise','new-age','idm','industrial']],
['blues','Blues',['rhythm-blues','blues-rock','country-blues','boogie-woogie','delta-blues','americana','electric-blues','gospel','bluegrass']],
['classical','Classical',['orchestral','neo-classical','chamber-music','classical-piano','contemporary-classical','baroque','opera','choral','modern-classical','avant-garde']],
['country','Country',['bluegrass','country-rock','americana','country-folk','alt-country','country-blues','western','singer-songwriter','outlaw','honky-tonk','roots','hillbilly']],
['devotional','Devotional',['christian','gospel','meditation','spiritual','worship','inspirational']],
['experimental','Experimental',['noise','drone','avant-garde','experimental-rock','improvisation','sound-art','musique-concrete']],
['folk','Folk',['singer-songwriter','folk-rock','indie-folk','pop-folk','traditional','experimental-folk','roots']],
['funk','Funk',['funk-jam','deep-funk','funk-rock','jazz-funk','boogie','g-funk','rare-groove','electro','go-go']],
['hip-hop-rap','Hip-Hop / Rap',['rap','underground-hip-hop','instrumental-hip-hop','trap','conscious-hip-hop','boom-bap','beat-tape','hardcore','grime']],
['jazz','Jazz',['fusion','big-band','nu-jazz','modern-jazz','swing','free-jazz','soul-jazz','latin-jazz','vocal-jazz','bebop','spiritual-jazz']],
['latin','Latin',['brazilian','cumbia','tango','latin-rock','flamenco','salsa','reggaeton','merengue','bolero','bachata']],
['metal','Metal',['hardcore','black-metal','death-metal','thrash-metal','grindcore','doom','post-hardcore','progressive-metal','metalcore','sludge-metal','heavy-metal','deathcore','noise']],
['pop','Pop',['indie-pop','synth-pop','power-pop','new-wave','dream-pop','noise-pop','experimental-pop','electro-pop','adult-contemporary','jangle-pop','j-pop']],
['punk','Punk',['hardcore-punk','garage','pop-punk','punk-rock','post-punk','post-hardcore','thrash','crust-punk','folk-punk','emo','ska','no-wave']],
['r-b-soul','R&B / Soul',['soul','r-b','neo-soul','gospel','contemporary-r-b','motown','urban']],
['reggae','Reggae',['dub','ska','roots','dancehall','rocksteady','ragga','lovers-rock']],
['rock','Rock',['indie','prog-rock','post-rock','rock-roll','psychedelic-rock','hard-rock','garage-rock','surf-rock','instrumental','math-rock','rockabilly']],
['soundtrack','Soundtrack',['film-music','video-game-music','video-game','ost']],
['world','World',['latin','roots','african','tropical','tribal','brazilian','celtic','world-fusion','cumbia','gypsy','new-age','balkan','reggaeton']],
];
const STATION_TAGS=[...new Set(FEED_TAXONOMY.flatMap(([g,,subs])=>[g,...(subs||[])]))].sort();

/* ---------- scope: All releases vs only free / name-your-price ---------- */
let SCOPE=lsGet('scope')||'all';
const freeOnly=()=>SCOPE==='free';
function renderScope(){ document.querySelectorAll('#scope button').forEach(b=>{ const on=b.dataset.v===SCOPE; b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); }); }

/* ---------- account ---------- */
let ACCOUNT={logged_in:false};
async function loadAccount(){
  try{ ACCOUNT=await jget('/api/account')||{logged_in:false}; }catch(e){ ACCOUNT={logged_in:false}; failToast('Couldn’t check your Bandcamp sign-in',e,loadAccount); }
  renderAccount();
  renderMyBandcamp();
}
function renderMyBandcamp(){
  const nav=$('myBandcampNav');
  if(!nav)return; nav.innerHTML='';
  if(!(ACCOUNT&&ACCOUNT.logged_in))return;
  const add=(k,iconName,label,fn)=>{
    const it=el('div','navitem'); it.dataset.k=k;
    it.innerHTML=`${icon(iconName)} ${label}`;
    it.onclick=fn; nav.appendChild(it);
  };
  add('navCollection','disc','My collection',()=>navTo(()=>openMine('collection')));
  add('navWishlist','star','My wishlist',()=>navTo(()=>openMine('wishlist')));
}
function renderAccount(){
  const box=$('account'); if(!box)return; box.innerHTML='';
  if(ACCOUNT&&ACCOUNT.logged_in){
    const name=ACCOUNT.name||ACCOUNT.username||'Bandcamp';
    const un=ACCOUNT.username?('@'+ACCOUNT.username):'';
    const wrap=el('div','acct-in');
    const ava=ACCOUNT.image_url
      ? `<div class="ava"><img src="${esc(ACCOUNT.image_url)}" alt="" style="width:100%;height:100%;object-fit:cover;border-radius:inherit"></div>`
      : `<div class="ava">${esc((name[0]||'?').toUpperCase())}</div>`;
    wrap.innerHTML=`${ava}
      <div class="who"><div class="nm">${ACCOUNT.url?`<a href="#" data-ext="${esc(ACCOUNT.url)}">${esc(name)}</a>`:esc(name)}</div><div class="un">${esc(un)}</div></div>
      <button class="out" title="Sign out">Sign out</button>`;
    const a=wrap.querySelector('.nm a'); if(a)a.onclick=e=>{e.preventDefault();openExt(a.dataset.ext);};
    wrap.querySelector('.out').onclick=signOut;
    box.appendChild(wrap);
  } else {
    const btn=el('button','acct-signin');
    btn.innerHTML=icon('external')+' Sign in to Bandcamp';
    btn.onclick=signIn;
    box.appendChild(btn);
  }
  renderMyBandcamp();
}
async function signIn(){
  if(window.pywebview&&window.pywebview.api&&window.pywebview.api.login){
    try{
      const id=await window.pywebview.api.login();
      await loadAccount();
      if(id&&id.logged_in)toast('Signed in as @'+(id.username||ACCOUNT.username||''));
    }catch(e){ toast('Sign in failed: '+errMsg(e),true); }
  } else {
    toast('Open the app to sign in',true);
  }
}
async function signOut(){
  try{ if(window.pywebview&&window.pywebview.api&&window.pywebview.api.logout) await window.pywebview.api.logout(); }catch{}
  try{ await jpost('/api/logout',{}); }catch(e){ failToast('Sign out failed',e,signOut); return; }
  await loadAccount();
  toast('Signed out.');
}

/* ---------- state ---------- */
let EXCL=[],LIKED=[],PLAYLISTS=[],TAGS=[],FOLLOWS=[];
let MYSTATIONS=[];
let editingStationId=null;
/* ---------- in-app dialogs (instead of the browser's prompt/confirm, which on
   macOS show a system sheet with the Python launcher's icon) ----------
   askText({title,label,value,placeholder,ok,icon,hint,suggestions}) → Promise<string|null>
   askConfirm({title,body,ok,danger,icon}) → Promise<boolean> */
function _dlg({title,body='',icon:ic='pencil',ok='OK',danger=false,input=null}){
  return new Promise(resolve=>{
    const prev=document.activeElement;
    const wrap=el('div','dlg-wrap'); wrap.setAttribute('role','presentation');
    const box=el('div','dlg'+(danger?' danger':'')); box.setAttribute('role','dialog'); box.setAttribute('aria-modal','true'); box.setAttribute('aria-labelledby','dlgT');
    box.innerHTML=`<div class="dlg-ic">${icon(ic)}</div><div class="dlg-main"><h3 id="dlgT">${esc(title)}</h3>${body?`<p>${body}</p>`:''}
      ${input?`<div class="dlg-field"><input type="text" autocomplete="off" spellcheck="false" maxlength="${input.max||80}" placeholder="${esc(input.placeholder||'')}" aria-label="${esc(input.label||title)}"><span class="dlg-err" aria-live="polite"></span></div>
        ${input.suggestions&&input.suggestions.length?`<div class="dlg-sugg">${input.suggestions.map(x=>`<button type="button" class="tchip">${esc(x)}</button>`).join('')}</div>`:''}`:''}
      <div class="dlg-acts"><button type="button" class="ghost dlg-no">Cancel</button><button type="button" class="${danger?'dangerbtn':'go'} dlg-ok">${esc(ok)}</button></div></div>`;
    wrap.appendChild(box); document.body.appendChild(wrap);
    const inp=box.querySelector('input'), okb=box.querySelector('.dlg-ok'), err=box.querySelector('.dlg-err');
    const check=()=>{ if(!inp)return true; const v=inp.value.trim(); const msg=!v?'':(input.validate?input.validate(v):''); if(err)err.textContent=msg||''; okb.disabled=!v||!!msg; return !!v&&!msg; };
    if(inp){ inp.value=input.value||''; inp.oninput=check; check();
      box.querySelectorAll('.dlg-sugg .tchip').forEach(b=>b.onclick=()=>{ inp.value=b.textContent; check(); inp.focus(); }); }
    let done=false;
    const close=v=>{ if(done)return; done=true; wrap.classList.add('out'); setTimeout(()=>wrap.remove(),180); if(prev&&prev.isConnected)prev.focus(); resolve(v); };
    okb.onclick=()=>{ if(inp){ if(check())close(inp.value.trim()); } else close(true); };
    box.querySelector('.dlg-no').onclick=()=>close(inp?null:false);
    wrap.addEventListener('mousedown',e=>{ if(e.target===wrap)close(inp?null:false); });
    box.addEventListener('keydown',e=>{
      if(e.key==='Escape'){ e.preventDefault(); e.stopPropagation(); close(inp?null:false); }
      else if(e.key==='Enter'&&!(e.target&&e.target.tagName==='BUTTON'&&e.target!==okb)){ e.preventDefault(); okb.click(); }
      else if(e.key==='Tab'){ const f=[...box.querySelectorAll('input,button')].filter(x=>!x.disabled); const i=f.indexOf(document.activeElement);
        if(e.shiftKey&&i<=0){ e.preventDefault(); f[f.length-1].focus(); } else if(!e.shiftKey&&i===f.length-1){ e.preventDefault(); f[0].focus(); } }
      e.stopPropagation();   // keep global shortcuts (Space, S, B…) out while typing
    });
    setTimeout(()=>{ if(inp){ inp.focus(); inp.select(); } else (danger?box.querySelector('.dlg-no'):okb).focus(); },30);
  });
}
const askText=o=>_dlg({title:o.title,body:o.body,icon:o.icon||'pencil',ok:o.ok||'Save',input:{value:o.value,placeholder:o.placeholder,label:o.label,validate:o.validate,suggestions:o.suggestions,max:o.max}});
const askConfirm=o=>_dlg({title:o.title,body:o.body,icon:o.icon||(o.danger?'alert':'info'),ok:o.ok||'OK',danger:!!o.danger});
const folderNameTaken=(v,except)=>FOL.folders.some(f=>f.id!==except&&f.name.trim().toLowerCase()===v.toLowerCase())?'You already have a folder with this name':'';

async function loadStations(){ try{const d=await jget('/api/stations'); MYSTATIONS=d.stations||[]; renderMyStations();}catch(e){ failToast('Couldn’t load your stations',e,loadStations); } }
async function deleteStation(st){
  if(!(await askConfirm({title:`Delete the station “${st.name}”?`,body:'Its filters are removed. This can’t be undone.',ok:'Delete station',danger:true})))return;
  jpost('/api/stations',{action:'delete',id:st.id}).then(d=>{MYSTATIONS=d.stations||[];renderMyStations();}).catch(e=>failToast('Couldn’t delete station',e));
}
function renderMyStations(){
  const box=$('myStationNav'); if(!box)return; box.innerHTML='';
  MYSTATIONS.forEach(st=>{
    const it=el('div','navitem small'); it.dataset.k='myst-'+st.id; it.draggable=true;
    it.innerHTML=`${icon('radio')} <span class="grow">${esc(st.name)}</span>`;
    const ed=el('button','stx sti'); ed.innerHTML=icon('pencil'); ed.title='Edit station '+st.name; ed.onclick=e=>{ e.stopPropagation(); openStationModal(st); }; it.appendChild(ed);
    const x=el('button','stx'); x.innerHTML=icon('x'); x.title='Delete station '+st.name;
    x.onclick=e=>{ e.stopPropagation(); deleteStation(st); };
    it.appendChild(x);
    it.onclick=()=>navTo(()=>playCustomStation(st));
    it.oncontextmenu=e=>{ e.preventDefault(); deleteStation(st); };
    it.addEventListener('dragstart',e=>{ it.classList.add('dragging'); e.dataTransfer.effectAllowed='move'; e.dataTransfer.setData('text/plain',String(st.id)); });
    it.addEventListener('dragend',()=>{ it.classList.remove('dragging'); box.querySelectorAll('.dragover').forEach(x=>x.classList.remove('dragover')); });
    it.addEventListener('dragover',e=>{ e.preventDefault(); e.dataTransfer.dropEffect='move'; it.classList.add('dragover'); });
    it.addEventListener('dragleave',()=>it.classList.remove('dragover'));
    it.addEventListener('drop',e=>{ e.preventDefault(); it.classList.remove('dragover'); reorderStation(+e.dataTransfer.getData('text/plain'), st.id); });
    box.appendChild(it);
  });
}
async function reorderStation(dragId, targetId){
  if(dragId===targetId)return;
  const ids=MYSTATIONS.map(s=>s.id);
  const from=ids.indexOf(dragId), to=ids.indexOf(targetId);
  if(from<0||to<0)return;
  ids.splice(to,0,ids.splice(from,1)[0]);
  try{ const d=await jpost('/api/stations',{action:'reorder',order:ids}); MYSTATIONS=d.stations||MYSTATIONS; }
  catch(e){ failToast('Couldn’t reorder stations',e); }
  renderMyStations();
}
// Shared loader for station-like views: fetch, guard against a newer view, render
// loading / error (with Retry) / empty states, then play.
async function loadStationInto(cfg,_seq,emptyMsg,retry){
  loadingBox($('rows'),'Tuning in…');
  const _sk=_stationKey(cfg); if(STATION_CURSORS[_sk])cfg.cursor=STATION_CURSORS[_sk];
  let tracks;
  try{ tracks=await fetchTracks(cfg,true); }
  catch(e){ if(_seq===NAV_SEQ&&!isAbort(e))errorBox($('rows'),'Couldn’t load this station: '+errMsg(e),retry); return; }
  if(cfg.cursor)STATION_CURSORS[_sk]=cfg.cursor; else delete STATION_CURSORS[_sk];
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(!tracks.length&&cfg.retryErr){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Couldn’t load this station: '+cfg.retryErr,retry); return; }
  if(!tracks.length){ Q.list=[]; stateBox($('rows'),esc(emptyMsg)); $('playAll').style.display='none'; return; }
  Q.list=tracks;renderRows();
  play(0);
}
async function playCustomStation(st){
  view.type='station';const _seq=++NAV_SEQ;
  view.cfg={tags:st.tags||[],slice:st.slice||'new',loc:st.loc||[],years:parseYears(st.years||''),minT:(st.minT!=null&&st.minT!=='')?parseInt(st.minT):NaN,hasPrev:true,max:'60',page:0,preferFresh:true};
  const bits=[]; if((st.tags||[]).length)bits.push(st.tags.join(', ')); if((st.loc||[]).length)bits.push(st.loc.join('/')); if(st.years)bits.push(st.years);
  setHero('radio',st.name,bits.join(' · ')||'All genres',null,{kicker:'My station'});
  activeNav('myst-'+st.id); $('filters').classList.remove('show');
  await loadStationInto(view.cfg,_seq,'Nothing matched this station’s filters. Loosen them and edit/recreate.',()=>playCustomStation(st));
}
function openStationModal(st){
  let title='New station', save='Create & play';
  if(st){
    $('stName').value=st.name||''; $('stTags').value=(st.tags||[]).join(', '); if($('stSlice'))$('stSlice').value=st.slice||'new'; $('stLoc').value=(st.loc||[]).join(', '); $('stYears').value=st.years||''; $('stMinT').value=(st.minT!=null?st.minT:'');
    if(st.id!=null){ editingStationId=st.id; title='Edit station'; save='Save'; }
    else { editingStationId=null; title='New station'; save='Create & play'; }
  } else {
    ['stName','stTags','stLoc','stYears','stMinT'].forEach(id=>{const e=$(id);if(e)e.value='';}); if($('stSlice'))$('stSlice').value='new'; editingStationId=null;
  }
  if($('stTitle'))$('stTitle').textContent=title; if($('stSave'))$('stSave').textContent=save;
  openModal('stationModal');
}
if($('navCreateStation'))$('navCreateStation').onclick=()=>openStationModal();
if($('stClose'))$('stClose').onclick=()=>closeModal('stationModal');
if($('stSave'))$('stSave').onclick=async()=>{
  const name=$('stName').value.trim(); if(!name){toast('Name your station',true);return;}
  const tags=$('stTags').value.split(',').map(s=>s.trim()).filter(Boolean);
  const loc=$('stLoc').value.split(',').map(s=>s.trim().toLowerCase()).filter(Boolean);
  const slice=$('stSlice').value, years=$('stYears').value.trim(), minT=$('stMinT').value.trim();
  const btn=$('stSave'); if(btn.disabled)return; btn.disabled=true;   // guard against double-submit
  try{
    if(editingStationId!=null){
      const d=await jpost('/api/stations',{action:'update',id:editingStationId,name,tags,slice,loc,years,minT}); MYSTATIONS=d.stations||MYSTATIONS; renderMyStations(); closeModal('stationModal'); toast('Station updated.'); editingStationId=null;
      return;
    }
    const st={action:'create',name,tags,slice,loc,years,minT};
    const d=await jpost('/api/stations',st); MYSTATIONS=d.stations||[]; renderMyStations(); closeModal('stationModal'); toast('Station created.');
    const made=MYSTATIONS[MYSTATIONS.length-1]; if(made)navTo(()=>playCustomStation(made));
  }catch(e){ failToast('Couldn’t save the station',e); }
  finally{ btn.disabled=false; }
};
function attachTagAutocomplete(input){
  if(!input||input._ac)return; input._ac=true;
  const wrap=input.parentNode; if(wrap)wrap.style.position='relative';
  const dd=el('div','tagac'); dd.style.display='none'; (wrap||document.body).appendChild(dd);
  let items=[], hi=-1;
  const tokens=()=>input.value.split(',').map(s=>s.trim().toLowerCase());
  const activeTok=()=>{ const p=input.value.split(','); return p[p.length-1].trim().toLowerCase(); };
  const hide=()=>{ dd.style.display='none'; items=[]; hi=-1; };
  const complete=slug=>{ const p=input.value.split(','); p[p.length-1]=' '+slug; input.value=p.join(',').replace(/^\s+/,'')+', '; hide(); input.focus(); };
  const render=()=>{ const tok=activeTok(); const have=new Set(tokens().slice(0,-1));
    if(!tok){ hide(); return; }
    items=STATION_TAGS.filter(t=>t.includes(tok)&&!have.has(t)).sort((a,b)=>(a.startsWith(tok)?0:1)-(b.startsWith(tok)?0:1)).slice(0,12);
    if(!items.length){ hide(); return; }
    hi=0; dd.innerHTML=''; items.forEach((t,i)=>{ const d=el('div','tagac-item'+(i===0?' on':'')); d.textContent=t; d.onmousedown=e=>{ e.preventDefault(); complete(t); }; dd.appendChild(d); }); dd.style.display='block';
  };
  const move=n=>{ if(!items.length)return; hi=(hi+n+items.length)%items.length; [...dd.children].forEach((c,i)=>c.classList.toggle('on',i===hi)); };
  input.addEventListener('input',render);
  input.addEventListener('keydown',e=>{ if(dd.style.display==='none')return; if(e.key==='ArrowDown'){e.preventDefault();move(1);} else if(e.key==='ArrowUp'){e.preventDefault();move(-1);} else if(e.key==='Enter'){ if(hi>=0&&items[hi]){e.preventDefault();complete(items[hi]);} } else if(e.key==='Escape'){ hide(); } });
  input.addEventListener('blur',()=>setTimeout(hide,150));
}
if($('stTags'))attachTagAutocomplete($('stTags'));
const view={type:null,cfg:null,title:''};
const Q={list:[],shuffle:false,repeat:false};
const PQ={list:[],i:-1,type:null,cfg:null};   // ACTIVE PLAY QUEUE — independent of the browse view
let RESUME=null;   // main-queue snapshot to restore after an interrupt (album/one-off) finishes
let _extending=false;
const audio=$('audio'); audio.volume=.85;

/* ---------- waveform (optional, toggleable; falls back to thin seek line) ---------- */
const WAVE={on:(()=>{try{const w=lsGet('wave'); return w==null?document.documentElement.classList.contains('is-android'):w==='1';}catch{return false;}})(), cache:{}, token:0, peaks:null, ctx:null};
function waveFade(){ if(!WAVE.on)return; const cv=$('wave'); if(cv){ cv.classList.remove('wavefade'); void cv.offsetWidth; cv.classList.add('wavefade'); } }   // restart 1s fade-in on each track's waveform
// Per-track decision: waveform for tracks up to 30 min (peaks are computed from a
// low-rate decode, so even long organic-house cuts are cheap); longer ones, and
// tracks whose audio couldn't be fetched, fall back to the thin seek line
// instead of an empty canvas.
const WAVE_MAX_S=1800;
function setWaveBar(on){ const pbar=document.querySelector('.pbar'); if(pbar)pbar.classList.toggle('wave-on',on); }
function applyWaveMode(){
  const cur=curTrack();
  const dur=(cur&&cur.duration)||(isFinite(audio.duration)?audio.duration:0);
  const useWave=WAVE.on&&dur<=WAVE_MAX_S&&!!(cur&&cur.stream)&&(!PHONE.matches||NPUI.full);   // phones: only decode peaks while the full player is open
  setWaveBar(useWave);
  if(useWave)renderWave(cur.stream,cur);
}
/* Bandcamp preview URLs are SIGNED and EXPIRE (…/mp3-128/<track id>?p=0&ts=…&token=…).
   A list loaded hours ago holds dead URLs: after a long idle every waveform fetch
   failed (the proxy got 403/410) and the failure stuck. So: peaks are cached by the
   stream's stable identity (its track id, not the token), a stale URL is re-resolved
   from the release page and retried, and a failure only backs off for a while
   (15 s, doubling to 5 min; cleared when the app comes back to the foreground). */
function streamTid(u){ const s=String(u||''); const m=s.match(/\/mp3-(?:128|v0)\/(\d+)/)||s.match(/[?&]track_id=(\d+)/); return m?m[1]:''; }
const streamKey=u=>{ const id=streamTid(u); return id?'tid:'+id:String(u||'').split('?')[0]; };
// Same track object, or the same stream (by track id: list rows and the queue may hold copies).
const sameStream=(a,b)=>a===b||!!(a&&b&&a.stream&&b.stream&&streamKey(a.stream)===streamKey(b.stream));
// Peaks also persist across launches (localStorage, by track id, 1 byte per bar): a
// replay, the notification and the row strip never download a known track's mp3 again
// through /api/stream_proxy (the <audio> element already streams it once).
const PEAKS_LS='wavepk:', PEAKS_IDX='wavepk_idx', PEAKS_MAX=300;
function peaksLoad(k){
  if(!k||!k.startsWith('tid:'))return null;
  const v=lsGet(PEAKS_LS+k); if(!v)return null;
  try{ const b=atob(v), a=new Float32Array(b.length); for(let i=0;i<b.length;i++)a[i]=b.charCodeAt(i)/255; return a.length?a:null; }catch{ return null; }
}
function peaksSave(k,p){
  if(!k||!k.startsWith('tid:')||!p)return;
  try{ let s=''; for(let i=0;i<p.length;i++)s+=String.fromCharCode(Math.round(Math.max(0,Math.min(1,p[i]||0))*255));
    lsSet(PEAKS_LS+k,btoa(s));
    let idx=[]; try{ idx=JSON.parse(lsGet(PEAKS_IDX)||'[]'); }catch{} if(!Array.isArray(idx))idx=[];
    idx=idx.filter(x=>x!==k); idx.push(k);
    while(idx.length>PEAKS_MAX){ const o=idx.shift(); try{ localStorage.removeItem(PEAKS_LS+o); }catch{} }
    lsSet(PEAKS_IDX,JSON.stringify(idx)); }catch{}
}
const cachedPeaks=u=>{ if(!u)return null; const k=streamKey(u); if(WAVE.cache[k])return WAVE.cache[k]; const p=peaksLoad(k); if(p)WAVE.cache[k]=p; return p; };
WAVE.fail={};   // streamKey -> {n, at}
const waveBackoff=u=>{ const f=WAVE.fail[streamKey(u)]; return !!f&&Date.now()-f.at<Math.min(300000,15000*2**(f.n-1)); };
// Fresh preview URL for a track whose signed stream URL went stale: re-read its release
// (bypassing the session's tracklist cache) and pick the same track. Updates t.stream.
const _restream={};   // releaseUrl -> in-flight /api/tracks
function refreshStream(t){
  const u=t&&t.releaseUrl; if(!u)return Promise.resolve(null);
  if(!_restream[u]){ delete ALBUM_TRACKS[u]; delete ALBUM_DONE[u];
    _restream[u]=albumTracks(u,true).finally(()=>{ delete _restream[u]; }); }
  return _restream[u].then(d=>{
    const tr=(d&&d.tracks||[]).filter(x=>x.stream); if(!tr.length)return null;
    const id=trackIdOf(t);
    const m=(id&&tr.find(x=>String(x.track_id||streamTid(x.stream))===id))||tr.find(x=>normT(x.title)===normT(t.title))||tr[0];
    t.stream=m.stream; if(!t.track_id&&(m.track_id||streamTid(m.stream)))t.track_id=String(m.track_id||streamTid(m.stream));
    t._restreamAt=Date.now(); return m.stream;
  }).catch(()=>null);
}
// One peaks computation per stream, shared by every caller (applyWaveMode runs
// on track change AND on loadedmetadata — they used to race and cancel).
// `t` (optional): the track the URL belongs to, so a stale URL can be refreshed.
WAVE.inflight={};
function wavePeaks(streamUrl,t){
  const k=streamKey(streamUrl);
  const known=cachedPeaks(streamUrl); if(known)return Promise.resolve(known);
  if(WAVE.inflight[k])return WAVE.inflight[k];
  const once=async(url)=>{
    const ctrl=new AbortController(), timer=setTimeout(()=>ctrl.abort(),30000);
    try{
      const res=await fetch('/api/stream_proxy?url='+encodeURIComponent(url),{signal:ctrl.signal});
      if(!res.ok){ const e=new Error('HTTP '+res.status); e.expired=res.status===410; throw e; }
      const buf=await res.arrayBuffer();
      // decode straight to 8 kHz mono: ~10x less work/memory than the device rate
      let ab;
      try{ const oc=new (window.OfflineAudioContext||window.webkitOfflineAudioContext)(1,1,8000); ab=await oc.decodeAudioData(buf.slice(0)); }
      catch{ if(!WAVE.ctx||WAVE.ctx.state==='closed')WAVE.ctx=new (window.AudioContext||window.webkitAudioContext)();   // a closed context can't decode: make a new one
             ab=await WAVE.ctx.decodeAudioData(buf); }
      const data=ab.getChannelData(0), N=600, step=Math.max(1,Math.floor(data.length/N)), peaks=new Float32Array(N);
      let mx=0;
      for(let i=0;i<N;i++){ let m=0; const s=i*step, e=Math.min(data.length,s+step); for(let j=s;j<e;j++){ const a=Math.abs(data[j]); if(a>m)m=a; } peaks[i]=m; if(m>mx)mx=m; }
      if(mx>0)for(let i=0;i<N;i++)peaks[i]/=mx;
      return peaks;
    }finally{ clearTimeout(timer); }
  };
  const p=(async()=>{
    try{ return await once(streamUrl); }
    catch(e){
      // stale signed URL: get a fresh one from the release page and retry with it
      if(e.expired&&t&&t.releaseUrl){ const fresh=t.stream&&t.stream!==streamUrl?t.stream:await refreshStream(t); if(fresh&&fresh!==streamUrl)return await once(fresh); }
      await new Promise(r=>setTimeout(r,1500)); return await once(t&&t.stream&&streamKey(t.stream)===k?t.stream:streamUrl);   // one plain retry
    }
  })()
    .then(peaks=>{ WAVE.cache[k]=peaks; peaksSave(k,peaks); delete WAVE.fail[k]; const ks=Object.keys(WAVE.cache); if(ks.length>200)delete WAVE.cache[ks[0]]; return peaks; },
          err=>{ const f=WAVE.fail[k]; WAVE.fail[k]={n:(f?f.n:0)+1,at:Date.now()}; throw err; })   // back off, never give up for good
    .finally(()=>{ delete WAVE.inflight[k]; });
  WAVE.inflight[k]=p;
  return p;
}
async function renderWave(streamUrl,t){
  if(!WAVE.on||!streamUrl)return;
  const myTok=++WAVE.token;
  const hit=cachedPeaks(streamUrl);
  if(hit){ WAVE.peaks=hit; waveFade(); drawWave(); return; }
  WAVE.peaks=null; drawWave();   // clear stale waveform immediately
  try{
    const peaks=await wavePeaks(streamUrl,t);
    if(myTok!==WAVE.token)return;
    WAVE.peaks=peaks; waveFade(); drawWave();
  }catch(err){
    if(myTok===WAVE.token){ WAVE.peaks=null; setWaveBar(false); }   // show the plain seek line, never a blank bar
    console.warn('waveform',err);
  }
}
// Theme colours read by the canvas painters: getComputedStyle forces a style recalc, so
// read once per theme (applyTheme clears it) instead of on every frame.
const _cssVarCache={};
const cssVar=(name,fb)=>_cssVarCache[name]||(_cssVarCache[name]=(getComputedStyle(document.documentElement).getPropertyValue(name)||'').trim()||fb);
function drawWave(){
  if(LIFE.hidden)return;   // nobody is looking: the foreground hook redraws
  const cv=$('wave'); if(!cv)return;
  const dpr=window.devicePixelRatio||1, w=cv.clientWidth||cv.offsetWidth, h=cv.clientHeight||cv.offsetHeight;
  if(!w||!h)return;
  if(cv.width!==Math.round(w*dpr))cv.width=Math.round(w*dpr);
  if(cv.height!==Math.round(h*dpr))cv.height=Math.round(h*dpr);
  const g=cv.getContext('2d'); if(!g)return;
  g.clearRect(0,0,cv.width,cv.height);
  if(!WAVE.peaks)return;   // cleared — blank canvas rather than a stale waveform
  const prog=audio.duration?audio.currentTime/audio.duration:0;
  const acc=cssVar('--accent','#2bd4a3'), mut='#3a4150';
  const P=WAVE.peaks, n=P.length, bw=cv.width/n, mid=cv.height/2;
  const R=bufRanges(), inBuf=f=>R.some(([a,b])=>f>=a&&f<=b), unb='#262a33';
  for(let i=0;i<n;i++){
    const bh=Math.max(1,P[i]*cv.height*0.92), x=i*bw, f=i/n;
    g.fillStyle=f<=prog?acc:(inBuf(f)?mut:unb);
    g.fillRect(x,mid-bh/2,Math.max(1,bw-1),bh);
  }
}
const waveToggle=$('waveToggle');
if(waveToggle){
  waveToggle.innerHTML=icon('wave');
  const pbar=waveToggle.closest('.pbar')||document.querySelector('.pbar');
  const apply=()=>{ if(pbar)pbar.classList.toggle('wave-on',WAVE.on); waveToggle.classList.toggle('on',WAVE.on); waveToggle.setAttribute('aria-pressed',String(WAVE.on)); };
  apply();
  waveToggle.onclick=()=>{ WAVE.on=!WAVE.on; lsSet('wave',WAVE.on?'1':'0'); waveToggle.classList.toggle('on',WAVE.on); waveToggle.setAttribute('aria-pressed',String(WAVE.on)); applyWaveMode(); };
}
audio.addEventListener('loadedmetadata',applyWaveMode);
// The bar changes width (sidebar toggle, window resize): redraw, even while paused.
try{ const cv=$('wave'); if(cv&&window.ResizeObserver)new ResizeObserver(()=>{ if(WAVE.on)drawWave(); }).observe(cv); }catch{}

/* ---------- buffering indicator: buffered ranges on the seek bar / waveform,
   a "Buffered 62%" label while loading, and "Buffering…" when playback stalls ---------- */
let BUF_WAIT=false;
function bufRanges(){
  const d=audio.duration; if(!d||!isFinite(d))return [];
  const b=audio.buffered,out=[];
  try{ for(let i=0;i<b.length;i++)out.push([b.start(i)/d,Math.min(1,b.end(i)/d)]); }catch{}
  return out;
}
function updateBuffer(){
  const R=bufRanges(), bar=$('buf'), lbl=$('bufLbl'), pbar=document.querySelector('.pbar');
  if(bar){ const c='var(--c-border-strong)';
    bar.style.background=R.length?'linear-gradient(90deg,'+R.map(([a,b])=>`transparent ${(a*100).toFixed(2)}%,${c} ${(a*100).toFixed(2)}%,${c} ${(b*100).toFixed(2)}%,transparent ${(b*100).toFixed(2)}%`).join(',')+')':'transparent'; }
  const pct=Math.round(R.reduce((s,[a,b])=>s+(b-a),0)*100);
  if(pbar)pbar.classList.toggle('buffering',BUF_WAIT&&!!audio.src);
  if(lbl){
    let txt='';
    if(BUF_WAIT&&audio.src) txt='Buffering…'+(pct?` ${pct}%`:'');
    else if(audio.src&&R.length&&pct<99) txt=`Buffered ${pct}%`;
    lbl.textContent=txt; lbl.classList.toggle('show',!!txt); lbl.classList.toggle('wait',BUF_WAIT&&!!txt);
  }
  const sk=$('seek'); if(sk)sk.title=audio.src?`Buffered ${pct}%`:'';
}
const setBufWait=v=>{ BUF_WAIT=v; updateBuffer(); };
audio.addEventListener('loadstart',()=>setBufWait(true));
audio.addEventListener('waiting',()=>setBufWait(true));
['playing','canplay','canplaythrough','emptied','error','pause'].forEach(ev=>audio.addEventListener(ev,()=>setBufWait(false)));
audio.addEventListener('progress',()=>{ updateBuffer(); if(WAVE.on)drawWave(); });
audio.addEventListener('durationchange',updateBuffer);   // real duration known: redraw the buffered ranges

/* ---------- player ----------
   PQ = the ACTIVE play queue. It's independent of the browse view (Q.list): once you
   hit play, Next/Prev/auto-extend operate on PQ, so navigating elsewhere never hijacks
   what's playing. play(i) snapshots the CURRENT view into PQ; _spin/_go drive PQ. */
function curTrack(){return PQ.list[PQ.i];}
function syncLikeBtn(){ const b=$('npLike'); if(!b)return; const on=isLiked(curTrack()); b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); reportNowPlaying(); }
function play(i){
  if(i<0||i>=Q.list.length)return;
  RESUME=null;   // a normal play() picks a new context — drop any pending interrupt-resume
  PQ.list=Q.list; PQ.type=view.type; PQ.cfg=view.cfg; PQ.i=i;   // adopt the displayed list as the active queue
  _spin();
}
function _go(i){ PQ.i=i; _spin(); }
/* Interrupt playback: play `list` (a single track, or a whole album) as a
   temporary queue, then resume the main play queue where it left off — so
   auditing an album from the tracklist popup never hijacks the main playlist. */
function playInterrupt(list, startIndex){
  if(!list||!list.length)return;
  if(PQ.type!=='interrupt') RESUME={list:PQ.list,i:PQ.i,type:PQ.type,cfg:PQ.cfg};
  PQ.list=list.slice(); PQ.type='interrupt'; PQ.cfg=null; PQ.i=startIndex||0;
  _spin();
}
function resumeMain(){
  const r=RESUME; RESUME=null;
  if(!r||!r.list||!r.list.length){ PQ.type=null; return; }
  PQ.list=r.list; PQ.type=r.type; PQ.cfg=r.cfg; PQ.i=r.i;
  _relThru=false;   // the release just played through — move on to the NEXT row
  try{ next(); } finally{ _relThru=true; }   // continue the main playlist (respects shuffle/extend/repeat)
}
/* ---------- play downloaded HQ files instead of the 128 kbps stream ---------- */
const HQ_CACHE={};   // track key -> {at, v}
async function localHQ(t){
  if(!t||!t.releaseUrl)return null;
  const k=t.releaseUrl+'|'+(t.track_num||'')+'|'+(t.title||'');
  const c=HQ_CACHE[k]; if(c&&(c.v||Date.now()-c.at<30000))return c.v;
  let v=null;
  try{ const ctl=new AbortController(), tm=setTimeout(()=>ctl.abort(),1500);
    const d=await jget('/api/local_hq?'+new URLSearchParams({url:t.releaseUrl,num:t.track_num||'',title:t.title||''}),{signal:ctl.signal}); clearTimeout(tm);
    if(d&&d.ok&&d.id)v={id:d.id,format:(d.format||'').toUpperCase(),name:d.name}; }catch{}
  HQ_CACHE[k]={at:Date.now(),v}; capObj(HQ_CACHE,500); return v;
}
function syncHQBadge(t){
  let b=$('npHQ'); const m=document.querySelector('.np .m'); if(!m)return;
  if(!b){ b=el('span','hqbadge'); b.id='npHQ'; const ti=$('npTitle'); ti.after(b); }
  const hq=t&&t._hq; b.style.display=hq?'':'none';
  if(hq){ b.textContent='HQ · '+(hq.format||'file'); b.title='Playing your downloaded file: '+(hq.name||''); }
}
async function _spin(){
  const t=curTrack();
  if(!t)return;
  // Queued before a "Not for me" on this artist: skip it (your own lists excepted).
  if(!EXCL_OWN_Q.has(PQ.type)&&isExcludedT(t)){ t._dead=true; if(_skipGuard++>=40)return; next(); return; }
  if(!t.stream){
    if(t._dead){ next(); return; }
    if(t.releaseUrl){
      $('npTitle').textContent=t.title||'—';   // show title while resolving
      let d; try{ d=await jget('/api/tracks?url='+encodeURIComponent(t.releaseUrl)); }catch{ d=null; }
      if(curTrack()!==t)return;   // user changed track while we were resolving
      const st=d&&d.ok&&(d.tracks||[]).find(x=>x.stream);
      if(st){ t.stream=st.stream; if(st.duration)t.duration=st.duration; _skipGuard=0; }
      else { t._dead=true; if(_skipGuard++>=8)return; next(); return; }
    } else { t._dead=true; if(_skipGuard++>=8)return; next(); return; }
  }
  PLAYED.add(pkey(t));
  flushPlay();          // log how far the outgoing track got before we switch
  recordPlay(t);
  beacon('play',t);
  NP_PLAYING=t;
  // Downloaded in full quality? Play that file instead of the 128 kbps stream.
  const hq=await localHQ(t); if(curTrack()!==t)return;
  t._hq=hq; audio.src=hq?'/api/local_file?id='+encodeURIComponent(hq.id):t.stream; audio.play().catch(()=>{});
  syncHQBadge(t);
  { const na=$('npArt'); delete na.dataset.phd; na.classList.remove('ph'); na.dataset.ph=artSeed(t); na.src=artFor(t,7); if(MOTION.ok)motionImg(na); }
  replay(document.querySelector('.np .m'),'npswap');
  $('npTitle').textContent=t.title||'—';
  { const al=$('npAlbum'); if(al)al.textContent=(t.album&&t.album!==t.title)?t.album:''; }
  const npa=$('npArtist'); npa.innerHTML='';
  if(t.releaseUrl){ const a=document.createElement('a'); a.href='#'; a.textContent=t.artist||''; a.title='Browse '+(t.artist||'this artist')+' in the app';
    a.addEventListener('click',e=>{e.preventDefault(); e.stopPropagation(); closeNowPlaying?.(); openArtistOf(t);}); npa.appendChild(a);
    const x=document.createElement('a'); x.href='#'; x.className='npext'; x.title='Open the release on Bandcamp'; x.setAttribute('aria-label',x.title); x.innerHTML=icon('external');
    x.addEventListener('click',e=>{e.preventDefault(); e.stopPropagation(); openExt(t.releaseUrl);}); npa.appendChild(x); }
  else { npa.textContent=t.artist||''; }
  highlightPlaying();
  if('mediaSession' in navigator){ try{ navigator.mediaSession.metadata = new MediaMetadata({ title: t.title||'', artist: t.artist||'', album: t.album||'', artwork: t.art_id ? [{src: artUrl(t.art_id,16), sizes:'700x700', type:'image/jpeg'}] : [] }); }catch{} }
  applyWaveMode();
  syncLikeBtn(); syncCartBtn($('npBuy'));
  npPrice(t);   // now-playing price (fire-and-forget)
}
// set the now-playing price label (uses cache, else fetches; never blocks playback)
async function npPrice(t){
  const np=$('npPrice'); if(!np)return;
  const url=t&&t.releaseUrl;
  if(!url){ np.textContent=''; return; }
  if(PRICES[url]){ np.textContent=''; setPriceEl(np,PRICES[url]); return; }
  np.textContent='';
  let s; try{ s=await jget('/api/free_check?url='+encodeURIComponent(url)); }catch{ s=null; }
  const info=(s&&s.ok)?{free:s.free,nyp:s.nyp,price:s.price,currency:s.currency}:{};
  PRICES[url]=info; capObj(PRICES,PRICES_CAP);
  if(curTrack()===t){ np.textContent=''; setPriceEl(np,info); }
}
// Highlight the displayed row whose stream matches the playing track (by stream, not index).
// When browsing away from the playing context, no row matches — that's expected.
// The list row that "owns" what's playing. While a track picked from that row's
// album dropdown plays (an interrupt), the originating row stays the anchor.
function anchorTrack(){
  const cur=curTrack();
  if(PQ.type==='interrupt'&&RESUME&&RESUME.list){ const a=RESUME.list[RESUME.i];
    if(a&&cur&&a.releaseUrl&&a.releaseUrl===cur.releaseUrl) return a; }
  return cur;
}
let _hlRow=null;
function highlightPlaying(){
  const was=[...document.querySelectorAll('.trow.playing')], t0=anchorTrack();
  // The playing row grows (waveform, actions) and the previous one shrinks back: measure
  // both before the change and tween their heights after it, instead of snapping.
  let hs=null;
  if(MOTION.ok&&t0){ const nr=Q.list.find(r=>r&&(r._row||r._frow)&&sameStream(r,t0));
    const now=nr&&(nr._row||nr._frow); if(now!==_hlRow||!was.includes(now))hs=heightsOf(now?was.concat(now):was); }
  was.forEach(e=>{ e.classList.remove('playing'); e.querySelectorAll('.artwrap > .eq').forEach(x=>x.remove()); });
  const t=t0; if(!t){ syncAlbumDrop(); reportNowPlaying(); tweenHeights(hs); return; }
  for(let i=0;i<Q.list.length;i++){ const r=Q.list[i]; const rr=r&&(r._row||r._frow); if(rr&&sameStream(r,t)){ const row=rr; row.classList.add('playing');   // _frow: Following's release row
    const aw=row.querySelector('.artwrap'); if(aw&&!aw.querySelector(':scope > .eq'))aw.insertAdjacentHTML('beforeend',EQ_HTML);
    if(_hlRow!==row){ _hlRow=row; row.scrollIntoView({block:'nearest',behavior:MOTION.ok?'smooth':'auto'}); replay(row,'nowpulse'); }   // scroll + pulse only when the playing row changes
    break; } }
  syncAlbumDrop();
  tweenHeights(hs);
  requestAnimationFrame(fitPlayingRow);   // title / artist of the playing row: at most 2 lines
  reportNowPlaying();
  refreshHeardNote();
}

// Android vs Mac wording (where secrets and files live).
const ON_ANDROID=()=>document.documentElement.classList.contains('is-android')||!!window.BcdNative;
const PW_SAVED=()=>ON_ANDROID()?'Saved on this phone — leave blank to keep':'Saved in your Keychain — leave blank to keep';
const FILES_APP=()=>ON_ANDROID()?'Files':'Finder';

/* ---------- carts: collect releases / single tracks to buy (contract C7) ----------
   Bandcamp's own cart lives in the browser you shop in, so the app keeps its own carts
   (several, named): prices per item (single tracks are priced from their own page),
   totals per currency, and "Buy on Bandcamp" that fills Bandcamp's real cart (C8).
   Every cart button is a toggle: tap adds (one cart) or removes (already in a cart,
   toast with Undo); hold / right-click — or a tap with several carts — opens the picker. */
var CARTS=[];  // [{id,name,items,created}] from /api/cart
var CART=[];   // var: every item of every cart, read by actionsOf() from early renders
let CART_KEYS=new Map();   // item key -> Set of cart ids holding it
let CART_ACTIVE=lsGet('cartActive')||'';
const cartKeyOf=it=>(it&&it.url||'')+'#'+String(it&&it.track||'').trim().toLowerCase();   // = server's _cart_key
const cartById=id=>CARTS.find(c=>c.id===id);
const activeCart=()=>cartById(CART_ACTIVE)||CARTS[0]||{id:'default',name:'Cart',items:[]};
function setCarts(list){
  if(!Array.isArray(list)||!list.length)return;
  const before=new Set(CART.map(it=>it.url));
  CARTS=list; CART=[]; CART_KEYS=new Map();
  CARTS.forEach(c=>(c.items||[]).forEach(it=>{ const k=it.key||cartKeyOf(it); let s=CART_KEYS.get(k); if(!s){ s=new Set(); CART_KEYS.set(k,s); CART.push(it); } s.add(c.id); }));
  const after=new Set(CART.map(it=>it.url));
  if(typeof refreshKeptRows==='function')[...before,...after].forEach(u=>{ if(before.has(u)!==after.has(u))refreshKeptRows(u); });   // kept badges follow the carts
  syncCartCnt(); syncCartUI();
}
async function loadCart(){ try{ const d=await jget('/api/cart'); setCarts(d.carts||[{id:'default',name:'Cart',items:d.cart||[]}]); }catch{} syncCartCnt(); }
// Sidebar: every distinct item across all carts (one item in two carts counts once).
function syncCartCnt(){ const c=$('cartCnt'); if(c){ c.textContent=String(CART.length); c.style.display=CART.length?'':'none'; }
  const l=document.querySelector('#navCart .navlbl'); if(l)l.textContent=CARTS.length>1?'Carts':'Cart'; }
async function cartCall(body){ const d=await jpost('/api/cart',body); if(!d||d.ok===false)throw new Error((d&&d.error)||'cart failed'); setCarts(d.carts); return d; }
function cartItemOf(t,whole){
  const rel=t.album||(t.rel&&t.rel.title)||t.title||'';
  const it={url:t.releaseUrl||t.url,title:rel,release:rel,artist:t.artist||'',art_id:t.art_id,item_id:t.item_id,item_type:t.item_type,band_id:t.band_id};
  const n=t.n_tracks||t.track_count||0;
  if(!whole&&n!==1&&t.title){ it.track=t.title; if(t.trackUrl)it.track_url=t.trackUrl; }
  else { const P=PRICES[it.url]||t.price_info; if(P&&P.price!=null){ it.price=+P.price; it.currency=P.currency||''; it.nyp=!!P.nyp; } }
  return it;
}
// Keys a track / row can be in a cart under: its whole release, and (multi-track) the track itself.
function cartKeysOf(t){ const u=t&&(t.releaseUrl||t.url); if(!u)return [];
  const ks=[u+'#'], n=t.n_tracks||t.track_count||0;
  if(n!==1&&t.title&&!(t._cart&&!t._cart.track))ks.push(cartKeyOf({url:u,track:t.title}));
  return ks; }
const cartNames=ids=>{ const n=[...ids].map(id=>(cartById(id)||{}).name).filter(Boolean); return n.length>2?`${n.length} carts`:n.map(x=>`“${x}”`).join(' & ')||'your cart'; };
// What a cart button stands for. `o`: {get:()=>track, whole, exact} or {list:()=>[tracks]}.
function cartSubject(o){
  if(o.list){ const items=o.list().map(t=>cartItemOf(t,false)).filter(it=>it&&it.url); const keys=items.map(cartKeyOf);
    return {items,keys,on:!!keys.length&&keys.every(k=>CART_KEYS.has(k)),hit:keys.filter(k=>CART_KEYS.has(k))}; }
  const t=o.get(); if(!t||!(t.releaseUrl||t.url))return {items:[],keys:[],on:false,hit:[]};
  const item=cartItemOf(t,o.whole!==false), keys=o.exact?[cartKeyOf(item)]:cartKeysOf(t);
  const hit=keys.filter(k=>CART_KEYS.has(k));
  return {t,item,items:[item],keys,on:!!hit.length,hit};
}
// Apply cart ops in order; resolves to the ops that undo them.
async function cartOps(ops){
  const undo=[];
  for(const op of ops){
    if(op.action==='add'){ op.carts.forEach(id=>{ const c=cartById(id), have=new Set((c&&c.items||[]).map(it=>it.key));
        const ks=op.items.map(cartKeyOf).filter(k=>!have.has(k)); if(ks.length)undo.unshift({action:'remove',cart:id,keys:ks}); }); }
    else if(op.action==='remove'){ const c=cartById(op.cart), ks=new Set(op.keys);
      const back=(c&&c.items||[]).filter(it=>ks.has(it.key)); if(back.length)undo.unshift({action:'add',carts:[op.cart],items:back}); }
    await cartCall(op);
  }
  return undo;
}
function cartUndoToast(msg,undo,extra){
  toast(msg,false,undo.length?{label:'Undo',fn:async()=>{ try{ await cartOps(undo); toast('Undone'); }catch(e){ failToast('Couldn’t undo',e); } }}:extra||null);
}
// One tap on a cart button: remove when it's in a cart, else add (one cart) or pick (several).
async function cartTap(o,anchor){
  const s=cartSubject(o);
  if(!s.items.length){ toast('Nothing to add'); return; }
  try{
    if(s.on&&(!o.list||s.hit.length===s.keys.length)){
      const ops=[], ids=new Set();
      CARTS.forEach(c=>{ const ks=s.hit.filter(k=>CART_KEYS.get(k).has(c.id)); if(ks.length){ ops.push({action:'remove',cart:c.id,keys:ks}); ids.add(c.id); } });
      const undo=await cartOps(ops);
      cartUndoToast(o.list?`Removed ${s.hit.length} item${s.hit.length!==1?'s':''} from ${cartNames(ids)}`:`Removed from ${cartNames(ids)}`,undo);
      return;
    }
    if(CARTS.length>1){ cartPicker(anchor,o); return; }
    const c=CARTS[0]||{id:'default'};
    const undo=await cartOps([{action:'add',carts:[c.id],items:s.items}]);
    s.items.forEach(it=>beacon('cart',{releaseUrl:it.url,title:it.track||it.title,artist:it.artist}));
    const n=undo.reduce((a,u)=>a+u.keys.length,0);
    cartUndoToast(n?`Added ${n>1?n+' items ':''}to ${cartNames([c.id])}${o.label?' from '+o.label:''}`:'Already in your cart',undo,{label:'Open cart',fn:()=>navTo(openCart)});
  }catch(e){ failToast('Couldn’t update the cart',e); }
}
/* ---------- pickers (carts, like chooser, folders): shared bits ---------- */
// Capped-height popover next to `anchor` (centred without one): above it by default (the
// player is at the bottom), else below; `below` (header buttons): below it, right-aligned.
function placePicker(m,anchor,below){
  m.style.maxHeight='min(480px,84vh)'; m.style.overflow='auto';
  const r=anchor&&anchor.isConnected&&anchor.offsetParent?anchor.getBoundingClientRect():null, h=m.offsetHeight, W=window.innerWidth, H=window.innerHeight;
  const top=!r?(H-h)/2:below?(r.bottom+8+h<=H-8?r.bottom+8:Math.max(8,r.top-h-8)):(r.top-h-8>=8?r.top-h-8:Math.min(r.bottom+8,H-h-8));
  m.style.top=Math.max(8,top)+'px'; m.style.left=Math.max(8,Math.min(r?(below?r.right-m.offsetWidth:r.left):(W-m.offsetWidth)/2,W-m.offsetWidth-8))+'px';
}
// One checkbox line of a picker. state: 'on' | 'some' (a list partly in it) | 'off'. Markup must be safe.
function pickerCheck(state,nameHTML,metaHTML,extraCls){
  const b=el('button','cp-cart '+state+(extraCls||'')); b.type='button'; b.setAttribute('role','menuitemcheckbox'); b.setAttribute('aria-checked',state==='on'?'true':state==='some'?'mixed':'false');
  b.innerHTML=`<span class="cp-box">${state==='off'?'':icon(state==='on'?'check':'minus',2.5)}</span><span class="cp-name">${nameHTML}</span><span class="cp-meta">${metaHTML}</span>`;
  return b;
}
/* The picker: a checkbox per cart (pre-checked where the item already is; a partial
   list shows a dash), a "this track / whole release" switch, and an inline New cart.
   Changes are staged and applied together with Done (one Undo for all of them). */
function cartPicker(anchor,o){
  closeMenu(); const m=el('div','menu cartpick'); _menu=m; m.setAttribute('role','dialog'); m.setAttribute('aria-label','Choose carts');
  const t=o.list?null:o.get(); if(!o.list&&!t)return;
  let whole=o.whole!==false;
  const n=t?(t.n_tracks||t.track_count||0):0, canScope=!!t&&!o.exact&&n!==1&&!!t.title&&!(t._cart);
  if(t&&!o.exact){ const tk=cartKeyOf(cartItemOf(t,false)); if(CART_KEYS.has(tk)&&!CART_KEYS.has(cartKeyOf(cartItemOf(t,true))))whole=false; }   // open on what's already carted
  const staged=new Map();   // cart id -> true / false (absent: unchanged)
  const subj=()=>o.list?cartSubject(o):cartSubject({get:()=>t,whole,exact:true});
  const stateIn=(c,s)=>{ const have=new Set((c.items||[]).map(it=>it.key)); const k=s.keys.filter(x=>have.has(x)).length; return k&&k===s.keys.length?'on':k?'some':'off'; };
  const hdr=el('div','menuhdr'); hdr.textContent=o.withBuy?'Buy':'Add to cart'; m.appendChild(hdr);
  const who=el('div','cp-who'); who.innerHTML=t?`<b>${esc(whole||!canScope?(t.album||(t.rel&&t.rel.title)||t.title||''):t.title||'')}</b><span>${esc(t.artist||'')}</span>`:`<b>${esc(o.list().length+' tracks')}</b><span>${esc(o.label||'')}</span>`; m.appendChild(who);
  if(canScope){ const seg=el('div','seg cp-scope'); seg.setAttribute('role','group'); seg.setAttribute('aria-label','What to add');
    [[false,'This track'],[true,'Whole release']].forEach(([w,l])=>{ const b=el('button'); b.type='button'; b.textContent=l; b.onclick=e=>{ e.stopPropagation(); if(whole===w)return; whole=w; staged.clear(); draw(); }; b._w=w; seg.appendChild(b); });
    m.appendChild(seg); }
  const list=el('div','cp-list'); list.setAttribute('role','group'); m.appendChild(list);
  const nw=el('div','cp-new'); nw.innerHTML=`<input type="text" maxlength="80" placeholder="New cart…" aria-label="New cart name"><button type="button" class="cp-create">${icon('plus')}Create</button>`; m.appendChild(nw);
  const foot=el('div','cp-foot'); m.appendChild(foot);
  const inp=nw.querySelector('input'), cb=nw.querySelector('.cp-create');
  const create=async()=>{ const name=inp.value.trim(); if(!name){ inp.focus(); return; } cb.disabled=true;
    try{ const s=subj(); const d=await cartCall({action:'create',name,items:s.items}); inp.value='';
      s.items.forEach(it=>beacon('cart',{releaseUrl:it.url,title:it.track||it.title,artist:it.artist}));
      draw(d.id); toast(`Created “${name}”`); }
    catch(e){ failToast('Couldn’t create the cart',e); } finally{ cb.disabled=false; } };
  cb.onclick=e=>{ e.stopPropagation(); create(); };
  inp.onkeydown=e=>{ e.stopPropagation(); if(e.key==='Enter'){ e.preventDefault(); create(); } else if(e.key==='Escape')closeMenu(); };
  const apply=async()=>{
    const s=subj(), adds=[], ops=[];
    staged.forEach((v,id)=>{ const c=cartById(id); if(!c)return; const st=stateIn(c,s);
      if(v&&st!=='on')adds.push(id); else if(!v&&st!=='off')ops.push({action:'remove',cart:id,keys:s.keys}); });
    closeMenu();
    if(!adds.length&&!ops.length)return;
    if(adds.length)ops.unshift({action:'add',carts:adds,items:s.items});
    try{ const undo=await cartOps(ops);
      if(adds.length)s.items.forEach(it=>beacon('cart',{releaseUrl:it.url,title:it.track||it.title,artist:it.artist}));
      const rm=ops.filter(x=>x.action==='remove').map(x=>x.cart);
      cartUndoToast(adds.length&&rm.length?`Added to ${cartNames(adds)} · removed from ${cartNames(rm)}`:adds.length?`Added to ${cartNames(adds)}`:`Removed from ${cartNames(rm)}`,undo);
    }catch(e){ failToast('Couldn’t update the carts',e); }
  };
  function draw(fresh){
    const s=subj();
    m.querySelectorAll('.cp-scope button').forEach(b=>{ const on=b._w===whole; b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); });
    if(t&&canScope)who.querySelector('b').textContent=whole?(t.album||(t.rel&&t.rel.title)||t.title||''):(t.title||'');
    list.innerHTML='';
    CARTS.forEach(c=>{ const st=stateIn(c,s), want=staged.has(c.id)?(staged.get(c.id)?'on':'off'):st;
      const tot=cartTotalStr(c.items||[]);
      const b=pickerCheck(want,esc(c.name),`${(c.items||[]).length}${tot?' · '+esc(tot):''}`,c.id===fresh?' fresh':'');
      b.onclick=e=>{ e.stopPropagation(); const next=want!=='on'; if((next?'on':'off')===st&&st!=='some')staged.delete(c.id); else staged.set(c.id,next); draw(); };
      list.appendChild(b); });
    foot.innerHTML='';
    const changed=[...staged.keys()].length;
    if(o.withBuy&&t){ const bb=el('button','cp-link'); bb.type='button'; bb.innerHTML=icon('external')+'Buy now on Bandcamp'; bb.onclick=e=>{ e.stopPropagation(); closeMenu(); openExt(t.trackUrl&&!whole?t.trackUrl:(t.releaseUrl||t.url)); }; foot.appendChild(bb); }
    else { const ob=el('button','cp-link'); ob.type='button'; ob.innerHTML=icon('cart')+'Open carts'; ob.onclick=e=>{ e.stopPropagation(); closeMenu(); navTo(openCart); }; foot.appendChild(ob); }
    const done=el('button','cp-done'); done.type='button'; done.textContent=changed?'Done':'Close'; done.onclick=e=>{ e.stopPropagation(); apply(); }; foot.appendChild(done);
  }
  draw();
  document.body.appendChild(m); placePicker(m,anchor,false);
  const f=m.querySelector('.cp-cart'); if(f&&!PHONE.matches)f.focus();
  return m;
}
// Wire a cart button: tap = cartTap, hold / right-click = picker; its look follows the carts.
const CART_HOLD_MS=480;
function bindCartBtn(b,o){
  if(!b)return b; b._cartO=o; b.dataset.cartbtn='1';
  let tm=0, held=false;
  const pick=()=>{ held=true; haptic(); const m=cartPicker(b,o); if(m)m._hold=b; };   // the click that ends a hold must not close it
  b.addEventListener('pointerdown',e=>{ held=false; if(e.button)return; clearTimeout(tm); tm=setTimeout(pick,CART_HOLD_MS); });
  ['pointerup','pointerleave','pointercancel'].forEach(ev=>b.addEventListener(ev,()=>clearTimeout(tm)));
  b.addEventListener('contextmenu',e=>{ e.preventDefault(); e.stopPropagation(); clearTimeout(tm); if(!held)pick(); });
  b.onclick=e=>{ e.stopPropagation(); if(held){ held=false; return; } cartTap(o,b); };
  syncCartBtn(b); return b;
}
function syncCartBtn(b){
  if(!b||!b._cartO)return; const s=cartSubject(b._cartO), on=s.on;
  if(b.classList.contains('on')===on&&b.dataset.cs)return; b.dataset.cs='1';
  b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on));
  const sv=b.querySelector('svg.ic'); if(sv)sv.outerHTML=icon(on?'cartOn':'cart');
  const lb=b.querySelector('.lbl,.albl,.cblbl'); const L=b._cartO.labels; if(lb&&L)lb.textContent=on?L[1]:L[0];
  const tip=b._cartO.tips; if(tip){ b.title=on?tip[1]:tip[0]; b.setAttribute('aria-label',b.title); }
}
function syncCartUI(){ document.querySelectorAll('[data-cartbtn]').forEach(syncCartBtn); if(view.type==='cart'&&CARTVIEW.draw)CARTVIEW.draw(); }
const CART_TIPS=['Add to cart — hold or right-click to choose carts','In your cart — tap to remove, hold to choose carts'];
// Fill in missing prices: whole releases from their page, single tracks from the track's own page.
async function cartResolve(it){
  try{
    if(it.track&&!it.track_url){
      const d=await jget('/api/tracks?url='+encodeURIComponent(it.url));
      const hit=(d.tracks||[]).find(x=>normT(x.title)===normT(it.track))||(d.tracks||[]).find(x=>normT(x.title).includes(normT(it.track)));
      if(hit&&hit.url)it.track_url=hit.url;
    }
    const P=await jget('/api/free_check?url='+encodeURIComponent(it.track_url||it.url));
    if(P&&P.ok!==false&&P.price!=null){ it.price=+P.price; it.currency=P.currency||it.currency||''; it.nyp=!!P.nyp; }
    CARTS.forEach(c=>(c.items||[]).forEach(x=>{ if(x!==it&&x.key===it.key)Object.assign(x,{price:it.price,currency:it.currency,nyp:it.nyp,track_url:it.track_url}); }));   // the server updates every copy too
    await jpost('/api/cart',{action:'update',cart:CART_ACTIVE,key:it.key,price:it.price,currency:it.currency,nyp:it.nyp,track_url:it.track_url});
  }catch{}
  return it;
}
function cartTotals(list){ const T={}; list.forEach(it=>{ if(it.price>0){ const c=it.currency||'?'; T[c]=(T[c]||0)+(+it.price); } }); return T; }
const cartTotalStr=list=>Object.entries(cartTotals(list)).map(([c,v])=>fmtMoney(v,c)).join(' + ');
const CARTVIEW={draw:null};
// Cart switcher: tabs + New cart. Lives in the list (not #toolbar): it's navigation, not a filter.
function cartBar(){
  const bar=el('div','cartbar');
  if(CARTS.length>1){ const seg=el('div','seg cartseg'); seg.setAttribute('role','tablist'); seg.setAttribute('aria-label','Carts');
    CARTS.forEach(c=>{ const b=el('button'); b.type='button'; b.setAttribute('role','tab'); const on=c.id===activeCart().id;
      b.innerHTML=`${esc(c.name)} <span class="n">${(c.items||[]).length}</span>`; b.classList.toggle('on',on); b.setAttribute('aria-selected',String(on));
      const tot=cartTotalStr(c.items||[]); if(tot)b.title=tot;
      b.onclick=()=>{ if(on)return; CART_ACTIVE=c.id; lsSet('cartActive',c.id); openCart(); }; seg.appendChild(b); });
    bar.appendChild(seg); }
  const nb=el('button','tchip'); nb.type='button'; nb.innerHTML=icon('plus')+'New cart'; nb.title='Start another cart (e.g. one per label, gig or payday)';
  nb.onclick=async()=>{ const name=await askText({title:'New cart',icon:'cart',ok:'Create cart',placeholder:'e.g. Payday, Label orders, Gig prep',max:80}); if(!name||!name.trim())return;
    try{ const d=await cartCall({action:'create',name:name.trim()}); CART_ACTIVE=d.id; lsSet('cartActive',d.id); openCart(); }catch(e){ failToast('Couldn’t create the cart',e); } };
  bar.appendChild(nb);
  return bar;
}
async function openCart(){
  view.type='cart';view.cfg=null;view.reopen=()=>openCart();view.refresh=()=>openCart();
  activeNav('navCart');$('filters').classList.remove('show');
  // Title at once (the previous page's header must not linger while the carts load).
  { const c=activeCart(), n=(c.items||[]).length; setHero('cart',CARTS.length>1?c.name:'Cart',n?`${n} item${n!==1?'s':''}`:'',null); }
  await loadCart();
  if(view.type!=='cart')return;
  let sig='';
  const draw=()=>{
    if(view.type!=='cart'){ CARTVIEW.draw=null; return; }
    const cart=activeCart(), L=cart.items||[]; CART_ACTIVE=cart.id;
    const s=JSON.stringify([CARTS.map(c=>[c.id,c.name,(c.items||[]).length]),cart.id,L.map(it=>[it.key,it.price])]);
    if(s===sig)return; sig=s;   // syncCartUI() calls this after every change: redraw only when it matters
    const tot=cartTotalStr(L), need=L.filter(it=>it.price==null).length, multi=CARTS.length>1;
    setHero('cart',multi?cart.name:'Cart',L.length?`${L.length} item${L.length!==1?'s':''}${tot?' · '+tot:''}${need?` · pricing ${need}…`:''}`:'Empty — add tracks or releases from any list, the player or a playlist',null,{kicker:multi?`Cart · ${CARTS.length} carts`:'To buy'});
    Q.list=L.map(it=>({title:it.track||it.title,album:it.release||it.title,artist:it.artist,releaseUrl:it.url,trackUrl:it.track_url,art_id:it.art_id,item_id:it.item_id,item_type:it.item_type,band_id:it.band_id,_cart:it,n_tracks:it.track?0:1,
      price_info:it.price!=null?{free:+it.price===0,nyp:!!it.nyp,price:it.price,currency:it.currency}:null}));
    const box=$('rows'); box.innerHTML=''; $('playAll').style.display='none'; box.appendChild(cartBar());
    if(L.length){ const bb=heroBtn(icon('cart')+' Buy on Bandcamp',()=>buyCartOnBandcamp(activeCart()),'cartbuy'); bb.title='Put everything in this cart into your Bandcamp cart, then check out there';
      heroBtn(icon('download')+' Download all as [LQ]',()=>downloadTracks(Q.list.map(t=>({...t,n_tracks:t._cart.track?0:1})),cart.name)); }
    heroBtn(icon('pencil')+' Rename',async()=>{ const n=await askText({title:'Rename cart',icon:'cart',ok:'Rename',value:cart.name,max:80}); if(n&&n.trim()&&n.trim()!==cart.name){ try{ await cartCall({action:'rename',cart:cart.id,name:n.trim()}); }catch(e){ failToast('Couldn’t rename',e); } } });
    if(L.length)heroBtn(icon('x')+' Clear',async()=>{ if(await askConfirm({title:`Clear “${cart.name}”?`,icon:'cart',ok:'Clear',danger:true,body:`Removes all ${L.length} items from this cart. Nothing on Bandcamp changes.`})){
      try{ const undo=await cartOps([{action:'remove',cart:cart.id,keys:L.map(it=>it.key)}]); cartUndoToast(`Cleared “${cart.name}”`,undo); }catch(e){ failToast('Couldn’t clear the cart',e); } } });
    if(multi||L.length)heroBtn(icon('trash')+' Delete',async()=>{ if(await askConfirm({title:`Delete the cart “${cart.name}”?`,icon:'cart',ok:'Delete cart',danger:true,body:L.length?`Its ${L.length} item${L.length!==1?'s are':' is'} removed with it. Nothing on Bandcamp changes.`:'It’s empty.'})){
      try{ const back={name:cart.name,items:L.slice()}; await cartCall({action:'delete',cart:cart.id}); CART_ACTIVE=(CARTS[0]||{}).id||'';
        toast(`Deleted “${back.name}”`,false,{label:'Undo',fn:async()=>{ try{ const d=await cartCall({action:'create',name:back.name,items:back.items}); CART_ACTIVE=d.id; if(view.type==='cart')openCart(); }catch(e){ failToast('Couldn’t undo',e); } }}); openCart(); }
      catch(e){ failToast('Couldn’t delete the cart',e); } } });
    if(!L.length){ const sb=el('div'); box.appendChild(sb); stateBox(sb,`${multi?`“${esc(cart.name)}” is empty.`:'Your cart is empty.'} Tap the cart button on a track, <b>Buy</b> in the player, or <b>Add all to cart</b> on a playlist. Hold it to pick a cart.`,null,'cart'); return; }
    const sum=el('div','cartsum'), nt=L.filter(i=>i.track).length, nr=L.length-nt;
    sum.innerHTML=`<div><b>${L.length}</b> item${L.length!==1?'s':''} · <b>${nt}</b> single track${nt!==1?'s':''} · <b>${nr}</b> release${nr!==1?'s':''}</div><div class="carttot">${esc(tot)||'—'}</div>`+
      `<div class="cartnote">Buy on Bandcamp fills your Bandcamp cart with these items; you pay there (name-your-price items let you choose). Mark items bought to clear them from every cart.</div>`;
    box.appendChild(sum);
    Q.list.forEach((t,i)=>{ const it=t._cart; const r=rowEl(t,i);
      const m=r.querySelector('.meta'); if(m)m.insertAdjacentHTML('afterbegin',`<span class="hbadge ${it.track?'':'kept'}">${it.track?'single track':'whole release'}</span>`+
        (multi?[...(CART_KEYS.get(it.key)||[])].filter(id=>id!==cart.id).map(id=>`<span class="hbadge" title="Also in this cart">${icon('cart')} ${esc((cartById(id)||{}).name||'')}</span>`).join(''):''));
      const pc=r.querySelector('.price');   // the item's own price (a single track is priced from its page, not the release)
      if(pc){ pc.textContent=it.price!=null?(+it.price===0?'free':fmtMoney(it.price,it.currency)+(it.nyp?'+':'')):'…'; pc.classList.toggle('free',+it.price===0); pc.dataset.fixed='1'; }
      const acts=r.querySelector('.acts');
      const mk=(ic,tip,fn,cls)=>{ const b=el('button','iconbtn '+(cls||'')); b.innerHTML=icon(ic); b.title=tip; b.setAttribute('aria-label',tip); b.onclick=e=>{ e.stopPropagation(); fn(); }; acts.prepend(b); };
      mk('x',multi?`Remove from “${cart.name}”`:'Remove from cart',async()=>{ try{ const undo=await cartOps([{action:'remove',cart:cart.id,keys:[it.key]}]); cartUndoToast(`Removed from “${cart.name}”`,undo); }catch(e){ failToast('Couldn’t remove',e); } },'crm');
      mk('check','Mark as bought (clears it from every cart)',async()=>{ try{ await cartCall({action:'bought',cart:cart.id,key:it.key}); beacon('bought',{releaseUrl:it.url,title:it.track||it.title,artist:it.artist}); toast('Marked as bought'); }catch(e){ failToast('Couldn’t mark as bought',e); } },'cbought');
      mk('external','Buy this item on Bandcamp',()=>openExt(it.track_url||it.url),'cbuy');
      box.appendChild(r); });
  };
  CARTVIEW.draw=draw; draw();
  const todo=activeCart().items.filter(it=>it.price==null||(it.track&&!it.track_url));
  for(let i=0;i<todo.length;i+=3){ await Promise.all(todo.slice(i,i+3).map(cartResolve)); if(view.type!=='cart')return; draw(); }
}
// Fallback: open each item's own page (the user pays item by item).
async function cartCheckout(items){
  items=(items||[]).slice(); if(!items.length)return;
  if(!(await askConfirm({title:`Open ${items.length} item${items.length!==1?'s':''} on Bandcamp?`,icon:'cart',ok:'Open them',body:'Each item opens on its own Bandcamp page, where you pay. Come back and mark them bought to clear the cart.'})))return;
  for(let i=0;i<items.length;i++){ openExt(items[i].track_url||items[i].url); await new Promise(r=>setTimeout(r,450)); }
}
// Contract C8: put a whole cart into the user's real Bandcamp cart.
async function buyCartOnBandcamp(cart){
  if(!cart||!(cart.items||[]).length){ toast('This cart is empty'); return; }
  if(window.BcdNative&&typeof window.BcdNative.buyOnBandcamp==='function'){
    try{ window.BcdNative.buyOnBandcamp(JSON.stringify({name:cart.name,items:cart.items})); toast('Opening your Bandcamp cart…'); }
    catch(e){ failToast('Couldn’t open Bandcamp',e); }
    return;
  }
  toast('Filling your Bandcamp cart…');
  let d;
  try{ d=await jpost('/api/cart/bandcamp',{cart:cart.id}); if(!d||d.ok===false)throw new Error((d&&d.error)||'Bandcamp said no'); }
  catch(e){ toast('Couldn’t fill your Bandcamp cart: '+errMsg(e),true,{label:'Open items',fn:()=>cartCheckout(cart.items)}); return; }
  if(d.url)openExt(d.url);
  // manual (desktop): `url` is a local helper page with one "Add on Bandcamp" link per item — count `ready`, not `added`
  const failed=Array.isArray(d.failed)?d.failed:[], manual=!!d.manual, added=manual?(+d.ready||0):(+d.added||0);
  const okMsg=manual?(d.note?String(d.note):`${added} item${added!==1?'s':''} ready — add each to your Bandcamp cart from the page that opened`)
    :`Added ${added} item${added!==1?'s':''} to your Bandcamp cart${d.url?' — check out in your browser':''}`;
  if(!failed.length){ toast(okMsg); return; }
  const norm=x=>String(x||'').toLowerCase().trim();
  const left=cart.items.filter(it=>failed.some(f=>{ const ft=norm(f.title); return ft&&(ft===norm(it.track)||ft===norm(it.title)||ft===norm(it.release)); }));
  const lines=failed.slice(0,8).map(f=>`<span><b>${esc(f.title||'Item')}</b>${f.error?` — ${esc(f.error)}`:''}</span>`).join('')+(failed.length>8?`<span>…and ${failed.length-8} more</span>`:'');
  const go=await askConfirm({title:added?`${added} ${manual?'ready':'added'}, ${failed.length} couldn’t be ${manual?'prepared':'added'}`:`None of the ${failed.length} items could be ${manual?'prepared':'added'}`,icon:'alert',
    ok:left.length?`Open ${left.length===1?'it':'them'} on Bandcamp`:'OK',
    body:`${manual&&d.note?esc(d.note)+' ':''}<span class="cartfail">${lines}</span>${left.length?'Open the missing ones on their own pages to buy them there.':''}`});
  if(go&&left.length)cartCheckout(left);
}
// Download a list of tracks (each track on its own; paid ones become [LQ] previews).
async function downloadTracks(list,label){
  const seen=new Set(), rels=[];
  (list||[]).forEach(t=>{ const r=relForDl({...t,_one:true}); if(!r.url)return; const k=r.url+'#'+((r.track&&r.track.title)||''); if(seen.has(k))return; seen.add(k); rels.push(r); DL_REL[r.url]=t; });
  if(!rels.length){ toast('Nothing to download here'); return; }
  if(!(await askConfirm({title:`Download ${rels.length} track${rels.length!==1?'s':''}?`,icon:'download',ok:'Download',body:`From ${esc(label||'this list')}. Free and name-your-price tracks download in your format; paid ones are saved as [LQ] 128 kbps previews to try before buying.`})))return;
  if(!(await ensureDlSetup()))return;
  await queueDownloads(rels,()=>rels.forEach(r=>beacon('download',{releaseUrl:r.url,title:r.title,artist:r.artist})));
}

/* ---------- track names: up to 2 lines; longer ones shrink to fit 2 lines ---------- */
// Measured lazily: a title is fitted when it comes near the screen (an IntersectionObserver
// on the scroller), in one batch per frame — reset all, read all, then shrink the few that
// overflow. Long lists (History: 1500 rows) no longer force a layout per row on render.
function fitBatch(els){
  els=els.filter(e=>e.isConnected&&e.offsetParent);   // hidden rows: nothing to measure
  els.forEach(e=>{ if(e.style.fontSize)e.style.fontSize=''; });
  const over=els.filter(e=>e.scrollHeight>e.clientHeight+1);
  over.forEach(e=>{ let px=parseFloat(getComputedStyle(e).fontSize)||15;
    while(px>11&&e.scrollHeight>e.clientHeight+1){ px-=0.5; e.style.fontSize=px+'px'; } });
}
const _fitIO=window.IntersectionObserver?new IntersectionObserver(es=>{
  const vis=[]; es.forEach(x=>{ if(x.isIntersecting){ vis.push(x.target); _fitIO.unobserve(x.target); } });
  if(vis.length)fitBatch(vis);
},{root:document.querySelector('.main'),rootMargin:'400px 0px'}):null;
function fitTitle(e){ if(!e)return; if(_fitIO)_fitIO.observe(e); else fitBatch([e]); }
function fitAllTitles(){ document.querySelectorAll('.trow .tt, .albdrop-tr .tn').forEach(fitTitle); }
// The playing row shows its title and artist line in full (they wrap). A line that would
// take more than two lines gets a slightly smaller font, just enough to fit in two.
function fitTwoLines(e,min=10.5){
  if(!e||!e.isConnected||!e.offsetParent)return;
  e.style.removeProperty('font-size');
  let px=parseFloat(getComputedStyle(e).fontSize)||15;
  const lines=()=>{ const lh=parseFloat(getComputedStyle(e).lineHeight)||px*1.25; return e.getBoundingClientRect().height/lh; };
  for(let i=0;i<24&&px>min&&lines()>2.05;i++){ px-=0.5; e.style.setProperty('font-size',px+'px','important'); }
}
function fitPlayingRow(){
  // rows that stopped playing go back to their usual (single-line) sizing
  document.querySelectorAll('.trow:not(.playing) > .ti > .ar[style*="font-size"]').forEach(e=>e.style.removeProperty('font-size'));
  const r=document.querySelector('.rows .trow.playing'); if(!r)return;
  fitTwoLines(r.querySelector(':scope > .ti > .tt')); fitTwoLines(r.querySelector(':scope > .ti > .ar'));
}
{ let _fp=0; window.addEventListener('resize',()=>{ clearTimeout(_fp); _fp=setTimeout(fitPlayingRow,160); }); }
{ let _ft=0; window.addEventListener('resize',()=>{ clearTimeout(_ft); _ft=setTimeout(fitAllTitles,150); }); }

/* ---------- share: tracks, releases, artists & labels ----------
   Android: the native share sheet (BcdNative.share). Elsewhere navigator.share,
   else the text + link go to the clipboard. */
const bandRoot=u=>{ try{ const x=new URL(u); return /bandcamp\.com$/.test(x.hostname)&&x.hostname!=='bandcamp.com'?x.origin+'/':''; }catch{ return ''; } };
async function shareLink(title,text,url){
  if(!url){ toast('Nothing to share'); return; }
  try{ if(window.BcdNative&&typeof window.BcdNative.share==='function'){ window.BcdNative.share(title||'',text||'',url); return; } }catch{}
  if(navigator.share){ try{ await navigator.share({title,text,url}); return; }catch(e){ if(e&&e.name==='AbortError')return; } }
  const ok=await copyText(text?`${text}\n${url}`:url);
  toast(ok?'Link copied — paste it anywhere':'Couldn’t share this');
}
function shareTrack(t){
  if(!t)return;
  const rel=t.album&&t.album!==t.title?` (${t.album})`:'';
  shareLink(t.title||'',`${t.artist?t.artist+' – ':''}${t.title||''}${rel} on Bandcamp`,t.trackUrl||t.releaseUrl||t.url);
}
function shareRelease(t){
  if(!t)return;
  const rel=t.album||(t.rel&&t.rel.title)||t.title||'';
  shareLink(rel,`${t.artist?t.artist+' – ':''}${rel} on Bandcamp`,t.releaseUrl||t.url);
}
function shareArtist(name,url){ shareLink(name||'',`${name||'This artist'} on Bandcamp`,url); }

/* ---------- copy the release's full name ("Artist - Release") ---------- */
function releaseName(t){
  if(!t)return '';
  const rel=t.album||(t.rel&&t.rel.title)||t.title||'';
  return [t.artist,rel].filter(Boolean).join(' - ');
}
async function copyText(text){
  if(!text)return false;
  // WKWebView's async clipboard can refuse; try the classic copy, then macOS pbcopy via the backend.
  try{ const ta=el('textarea'); ta.value=text; ta.style.cssText='position:fixed;opacity:0;top:0'; document.body.appendChild(ta); ta.select();
    const ok=document.execCommand('copy'); ta.remove(); if(ok)return true; }catch{}
  try{ await navigator.clipboard.writeText(text); return true; }catch{}
  try{ const d=await jpost('/api/copy',{text}); return !!(d&&d.ok); }catch{ return false; }
}
async function copyRelease(t){
  const name=releaseName(t); if(!name){ toast('Nothing to copy',true); return; }
  toast((await copyText(name))?'Copied: '+name:'Couldn’t copy to clipboard',!name);
}

/* ---------- release rows: ONE drop-down tracklist component for every list ----------
   Any release row (search, stations, feeds, Free Finds, Liked, playlists, cart, crates,
   history, DJ sets…) carries a chevron that drops the row down to the release's tracks
   — no need to play it first. Each track line plays from there to the end of the
   release, then the list continues with the NEXT row (playRelTracks). The playing row's
   drop-down is "auto": while ALBUM_DROP_OPEN it follows playback to the next row, and a
   release that starts playing plays through in full. Opening: skeleton lines (sized to
   the known track count) → real lines with a staggered fade/slide; height is animated
   from the measured before/after sizes (FLIP), and closing collapses the same way. */
let ALBUM_DROP_OPEN=false;
let _dropTok=0;                     // bails stale async track-count lookups
const ALBUM_TRACKS={};              // releaseUrl -> Promise<api/tracks result>
let _relThru=true;    // false while handing back from a played-through release
const ALBUM_DONE={};   // resolved track lists (sync lookups from next())
const ALBUM_TTL=30*60e3;   // tracklists carry signed stream URLs that expire: re-read after a while
const ALBUM_CACHE_CAP=150;   // release tracklists kept in memory
const albumTracks=(url,fresh)=>{ const c=ALBUM_DONE[url]; if(c&&Date.now()-(c._at||0)>ALBUM_TTL){ delete ALBUM_DONE[url]; delete ALBUM_TRACKS[url]; } return _albumTracks(url,fresh); };
// The server caches tracklists while their signed stream URLs last; `fresh` (a URL went
// stale) makes it re-read the release page.
const _albumTracks=(url,fresh)=>(ALBUM_TRACKS[url]||=jget('/api/tracks?url='+encodeURIComponent(url)+(fresh?'&fresh=1':'')).then(d=>{ if(!d||!d.ok){ delete ALBUM_TRACKS[url]; return null; } d._at=Date.now(); ALBUM_DONE[url]=d; capObj(ALBUM_DONE,ALBUM_CACHE_CAP); capObj(ALBUM_TRACKS,ALBUM_CACHE_CAP); return d; }).catch(()=>{ delete ALBUM_TRACKS[url]; return null; }));
const relTrackCount=t=>(t&&(t.n_tracks||(PRICES[t.releaseUrl]&&PRICES[t.releaseUrl].n_tracks)))||0;
const NODROP_VIEWS=new Set(['album','artist']);   // these already list every track of each release (Following uses release rows + drop-down)
const canDrop=t=>!!(t&&t.releaseUrl)&&!NODROP_VIEWS.has(view.type);
const EQ_HTML='<span class="eq" aria-hidden="true"><i></i><i></i><i></i></span>';   // now-playing equalizer (paused = frozen)
function playFromRow(i){ ALBUM_DROP_OPEN=false; play(i); }   // one track; the release's tracklist stays hidden until its arrow is tapped
// The chevron every release row carries (rowEl). Hidden once the release turns out to be a single.
function dropBtnHTML(t){ return canDrop(t)?`<button type="button" class="iconbtn albdrop-btn${relTrackCount(t)===1?' one':''}" title="Show this release’s tracks" aria-label="Show this release’s tracks" aria-expanded="false">${icon('chevron',3)}</button>`:''; }
function setChev(b,open){ if(!b)return; b.classList.toggle('open',open); b.setAttribute('aria-expanded',String(open)); b.title=open?'Hide this release’s tracks':'Show this release’s tracks'; b.setAttribute('aria-label',b.title); }
function toggleRowDrop(row,t){
  const own=row.classList.contains('playing')&&!BIGROW_VIEWS.has(view.type);   // the playing row's drop-down follows playback
  if(row._drop){ if(own)ALBUM_DROP_OPEN=false; closeRelDrop(row); if(own)queueMicrotask(syncAlbumDrop); return; }
  if(own)ALBUM_DROP_OPEN=true;   // the on-row player stays; the tracks open below it
  openRelDrop(row,t,own);
  if(own)queueMicrotask(syncRowWave);
}
function openRelDrop(row,t,auto){
  if(row._drop){ row._drop.classList.toggle('auto',!!auto); return row._drop; }
  const panel=el('div','albdrop'+(auto?' auto':'')); panel.dataset.rel=t.releaseUrl; panel._row=row; row._drop=panel;
  row.after(panel); setChev(row.querySelector(':scope > .albdrop-btn'),true);
  renderRelDrop(panel,row,t);
  return panel;
}
// Height tween for one panel (FLIP: measured from → to). Only this panel animates its
// height; its contents use transform/opacity.
function tweenHeight(p,from,to,dur,ease,done){
  if(!MOTION.ok||!p.animate||Math.abs(from-to)<2){ if(done)done(); return null; }
  p.classList.add('anim');
  const a=p.animate([{height:from+'px'},{height:to+'px'}],{duration:dur,easing:ease});
  const end=()=>{ p.classList.remove('anim'); if(done)done(); };
  a.onfinish=end; a.oncancel=end; return a;
}
function closeRelDrop(row,instant){
  const p=row&&row._drop; if(!p)return;
  row._drop=null; p._row=null; p.classList.add('closing'); p.classList.remove('auto');
  setChev(row.querySelector(':scope > .albdrop-btn'),false);
  if(p._anim)try{ p._anim.cancel(); }catch{}
  const h=p.isConnected?p.offsetHeight:0;
  if(instant||!MOTION.ok||!h||!p.animate){ p.remove(); syncRowWave(); return; }
  const cs=getComputedStyle(p);
  p.classList.add('anim');
  const a=p.animate([{height:h+'px',opacity:1,marginTop:cs.marginTop,marginBottom:cs.marginBottom,paddingTop:cs.paddingTop,paddingBottom:cs.paddingBottom},
                     {height:'0px',opacity:0,marginTop:'0px',marginBottom:'0px',paddingTop:'0px',paddingBottom:'0px'}],
                    {duration:Math.round(Math.min(300,170+h/10)),easing:MOTION.easeIn,fill:'forwards'});
  a.onfinish=a.oncancel=()=>p.remove();
  syncRowWave();   // the waveform moves back onto the row
}
const DROP_SKEL='<div class="albdrop-sk" aria-hidden="true"><span class="skel sk-n"></span><span class="skel sk-t"></span><span class="skel sk-d"></span></div>';
async function renderRelDrop(panel,row,t){
  const cached=ALBUM_DONE[t.releaseUrl];
  if(!cached){   // skeleton while the tracklist loads
    const n=Math.max(2,Math.min(relTrackCount(t)||4,6));
    panel.innerHTML=`<div class="albdrop-skel" role="status"><span class="sr-only">Loading tracks…</span><div class="albdrop-skh"><span class="skel"></span></div>${DROP_SKEL.repeat(n)}</div>`;
    if(MOTION.ok)panel._anim=tweenHeight(panel,0,panel.offsetHeight,MOTION.dur3,MOTION.easeOut);
  }
  const d=cached||await albumTracks(t.releaseUrl);
  if(panel._row!==row)return;   // closed (or the list re-rendered) meanwhile
  const h0=panel.isConnected?panel.offsetHeight:0;
  if(!d){ panel.innerHTML='<div class="albdrop-msg" role="status">Couldn’t load this release’s tracks. <button type="button" class="btn retry">Retry</button></div>';
    panel.querySelector('.retry').onclick=e=>{ e.stopPropagation(); renderRelDrop(panel,row,t); };
    tweenHeight(panel,h0,panel.offsetHeight,MOTION.dur2,MOTION.easeOut); return; }
  const all=relTrackObjs(d,t), playable=all.filter(x=>x.stream);
  if(all.length)fillTrackCount(t,all.length);
  fillRelInfo(t,d);   // the tracklist page carries the release's tags + year
  if(!all.length){ panel.innerHTML='<div class="albdrop-msg">No tracks listed for this release.</div>'; tweenHeight(panel,h0,panel.offsetHeight,MOTION.dur2,MOTION.easeOut); return; }
  const cur=curTrack(), secs=all.reduce((a,x)=>a+(+x.duration||0),0);
  const rt={...t,album:d.title||t.album,artist:d.artist||t.artist};
  const frag=document.createDocumentFragment();
  // header: the release name on its own line, then every release action as an icon
  const head=el('div','albdrop-head');
  head.innerHTML=`<div class="albdrop-acts"></div>`;
  // the release's length goes on the row, after the track count
  if(secs&&!t.rel_secs){ t.rel_secs=secs; const nt=row.querySelector('.ar .ntr'); if(nt)nt.textContent='· '+ntrLabel(all.length)+' · '+fmtTime(secs); if(row.classList.contains('playing'))requestAnimationFrame(fitPlayingRow); }
  releaseActIcons(head.querySelector('.albdrop-acts'),row,t,rt,cur&&cur.releaseUrl===t.releaseUrl?cur:(playable[0]||t),false);
  frag.appendChild(head);
  all.forEach((tr,i)=>{ const ok=!!tr.stream, on=ok&&sameTrk(tr,cur);
    const li=el('div','albdrop-tr'+(on?' on':'')+(ok?'':' off')); li._tr=tr;
    li.innerHTML=`<span class="n">${on?EQ_HTML:(i+1)}</span><span class="tn">${esc(tr.title||'—')}</span><span class="tdx"><span class="td">${ok?(tr.duration?fmtTime(tr.duration):''):'not streamable'}</span><span class="trbs"><button type="button" class="iconbtn trlk likebtn" title="Like this track (wishlist and/or playlists)" aria-label="Like ${esc(tr.title||'this track')}">${icon('heart')}</button><button type="button" class="iconbtn trdl" title="Buy or download this track" aria-label="Buy or download ${esc(tr.title||'this track')}">${icon('download')}</button></span></span>`;
    li.querySelector('.trdl').onclick=e=>{ e.stopPropagation(); relTrackDlMenu(e.currentTarget,tr); };
    { const lb=li.querySelector('.trlk'), on=isLiked(tr,'track'); lb._like={t:tr,scope:'track'}; lb.classList.toggle('on',on); lb.setAttribute('aria-pressed',String(on));
      lb.onclick=e=>{ e.stopPropagation(); toggleLike(tr,e.currentTarget,'track'); }; }
    if(ok){ li.setAttribute('role','button'); li.tabIndex=0; li.title=on?'Now playing':'Play from this track to the end of the release, then continue the list';
      li.onclick=e=>{ e.stopPropagation(); if(!sameTrk(tr,curTrack())&&!folDropPlay(tr))playRelTracks(t,playable,playable.indexOf(tr)); }; }
    else { li.setAttribute('role','button'); li.setAttribute('aria-disabled','true'); li.tabIndex=-1; li.title='Bandcamp doesn’t offer a stream for this track'; }
    frag.appendChild(li); });
  if(panel._anim)try{ panel._anim.cancel(); }catch{}
  panel.replaceChildren(frag);
  panel.querySelectorAll('.albdrop-tr .tn').forEach(fitTitle);
  if(MOTION.ok&&panel.isConnected){
    panel._anim=tweenHeight(panel,h0,panel.offsetHeight,Math.min(420,MOTION.dur3+all.length*12),MOTION.easeOut);
    // staggered reveal: header + the first lines (transform/opacity only), capped total
    [...panel.children].slice(0,16).forEach((c,i)=>{ try{ c.animate([{opacity:0,transform:'translateY(6px)'},{opacity:1,transform:'none'}],
      {duration:MOTION.dur3,delay:Math.min(i*MOTION.stagger,320),easing:MOTION.easeOut,fill:'backwards'}); }catch{} });
  }
  syncRowWave();   // the playing track's line now exists — move the waveform onto it
}
// Play a release's tracks from a drop-down line. The row becomes the main queue's
// position: when the release ends, the list carries on from the NEXT row.
function playRelTracks(t,list,idx){
  if(!list||!list.length||idx<0)return;
  ALBUM_DROP_OPEN=true;
  const k=Q.list.indexOf(t);
  if(k>=0&&!(PQ.type==='interrupt'&&RESUME&&RESUME.list===Q.list&&RESUME.i===k)){
    RESUME={list:Q.list,i:k,type:view.type,cfg:view.cfg};
    PQ.list=list.slice(); PQ.type='interrupt'; PQ.cfg=null; PQ.i=idx; _spin(); return; }
  playInterrupt(list,idx);
}
// Keep drop-downs in step with playback: refresh the playing marks everywhere, move the
// "auto" drop-down to the playing row, and grow a single-track playing row into a big row.
function syncAlbumDrop(){
  const tok=++_dropTok;
  const row=document.querySelector('.rows .trow.playing'), t=anchorTrack();
  document.querySelectorAll('.trow.bigrow').forEach(r=>{ if(r!==row||!t||r.dataset.big!==t.releaseUrl)unmountBigRow(r); });
  document.querySelectorAll('.albdrop.auto').forEach(p=>{ if(p._row&&p._row!==row)closeRelDrop(p._row); });
  document.querySelectorAll('.albdrop:not(.closing)').forEach(refreshAlbumDropMarks);
  if(!row||!t){ syncRowWave(); return; }
  const big=BIGROW_VIEWS.has(view.type);
  if(row._drop){ if(!big&&ALBUM_DROP_OPEN)row._drop.classList.add('auto'); if(!row.classList.contains('bigrow')&&t.releaseUrl)mountBigRow(row,t); syncRowWave(); return; }
  if(big){ if(!row.classList.contains('bigrow'))mountBigRow(row,t); syncRowWave(); return; }
  // Album / artist pages already list every track: the playing row gets the same
  // player as Free Finds' singles — action icons + waveform on the row itself.
  if(NODROP_VIEWS.has(view.type)){ if(t.releaseUrl&&!row.classList.contains('bigrow'))mountBigRow(row,t); syncRowWave(); return; }
  if(!t.releaseUrl){ syncRowWave(); return; }
  const n=relTrackCount(t);
  if(n===1){ if(!row.classList.contains('bigrow'))mountBigRow(row,t); syncRowWave(); return; }   // single: actions + waveform on the row itself
  if(!ALBUM_DROP_OPEN){ if(!row.classList.contains('bigrow'))mountBigRow(row,t); syncRowWave(); return; }   // tracklist hidden: the player sits on the row
  if(n>1){ openRelDrop(row,t,true); syncRowWave(); return; }
  syncRowWave();
  // unknown count: look it up (cached), then drop down only for a multi-track release
  albumTracks(t.releaseUrl).then(d=>{
    if(tok!==_dropTok||!row.isConnected||!row.classList.contains('playing')||row._drop)return;
    const c=d?(d.tracks||[]).length:0;
    if(c)fillTrackCount(t,c);
    if(d)fillRelInfo(t,d);
    if(c>1||!d)openRelDrop(row,t,true);                        // on a failed lookup keep it open so Retry is reachable
    else if(c===1){ mountBigRow(row,t); syncRowWave(); }
  });
}
function refreshAlbumDropMarks(panel){
  const cur=curTrack();
  panel.querySelectorAll('.albdrop-tr').forEach((li,i)=>{ const tr=li._tr; if(!tr)return;
    const on=!!tr.stream&&sameTrk(tr,cur); if(li.classList.contains('on')===on)return;
    li.classList.toggle('on',on); const n=li.querySelector('.n'); if(n)n.innerHTML=on?EQ_HTML:String(i+1);
    li.title=on?'Now playing':'Play from this track to the end of the release, then continue the list'; });
}
const normT=x=>String(x||'').toLowerCase().replace(/\s+/g,' ').trim();
const prettySlug=g=>String(g).split('-').map(w=>w?w[0].toUpperCase()+w.slice(1):w).join(' ');   // "deep-house" -> "Deep House"
function sameTrk(a,b){ if(!a||!b)return false;
  if(a.stream&&b.stream&&streamKey(a.stream)===streamKey(b.stream))return true;
  return a.releaseUrl===b.releaseUrl&&!!b.title&&(normT(a.title)===normT(b.title)||normT(a.title).replace(/^.+? [-–—] /,'')===normT(b.title)); }
// A release's tracks as playable track objects (shared by the drop-down and next()).
function relTrackObjs(d,t){
  const n=(d.tracks||[]).length;
  return (d.tracks||[]).map((x,i)=>({title:x.title,album:d.title,artist:d.artist||t.artist,stream:x.stream,duration:x.duration,n_tracks:n,track_num:x.num||i+1,trackUrl:x.url||null,track_id:x.track_id||streamTid(x.stream)||null,
    releaseUrl:t.releaseUrl,artistUrl:t.artistUrl,art_id:t.art_id||d.art_id,item_id:d.item_id||t.item_id,item_type:d.item_type||t.item_type,band_id:d.band_id||t.band_id,genre_id:t.genre_id,tags:(d.tags&&d.tags.length)?d.tags:t.tags,year:d.year||t.year,rel:t.rel}));
}
// Buy / download one track of a release (drop-down line).
function relTrackDlMenu(anchor,tr){
  const m=newMenu(tr.title||'Track'), add=(ic,label,fn)=>menuItem(m,ic,label,fn);
  const P=PRICES[tr.releaseUrl]||(tr.rel&&tr.rel.price_info);
  add('external','Buy this track on Bandcamp',()=>openExt(tr.trackUrl||tr.releaseUrl));
  { const o={get:()=>tr,whole:false,exact:true}, inC=cartSubject(o).on;
    add(inC?'cartOn':'cart',inC?'Remove this track from the cart':'Add this track to cart',()=>cartTap(o,anchor));
    if(CARTS.length>1||inC)add('cart','Choose carts for this track…',()=>cartPicker(anchor,o)); }
  const lbl=P&&P.free===false&&!P.nyp?'Download an [LQ] copy (128 kbps preview)':P&&(P.free||P.nyp)?'Download this track (free / name your price)':'Download this track (paid ones save an [LQ] copy)';
  add('download',lbl,()=>download({...tr,_one:true}));
  document.body.appendChild(m); placeMenu(m,anchor);
}
// Every release action as one row of icons (drop-down header, big playlist row).
// `trk` is the playing track; in a playlist (`own`) cart / download act on that track.
function releaseActIcons(acts,row,t,rt,trk,own){
  const ab=(ic,lbl,tip,fn,on)=>{ const b=el('button','iconbtn'+(on?' on':'')); b.type='button'; b.innerHTML=icon(ic)+`<span class="albl">${esc(lbl)}</span>`; b.title=tip; b.setAttribute('aria-label',tip); b.onclick=e=>{ e.stopPropagation(); fn(e); }; acts.appendChild(b); return b; };
  // Like / Not for me live on the row itself (its button grid) — not repeated here.
  { const sk=ab('next','Skim','Skim on/off — play a slice of each track, then move on (S)',()=>toggleSkim(),SKIM.on);
    sk.classList.add('skimbtn'); sk.setAttribute('aria-pressed',String(SKIM.on)); }
  if(own){ bindCartBtn(ab('cart','Cart',CART_TIPS[0],()=>{}),{get:()=>trk,whole:false,tips:CART_TIPS,labels:['Cart','In cart']});
           ab('download','Download','Download — this track or the whole release',e=>dlChoiceMenu(e.currentTarget,trk)); }
  else { bindCartBtn(ab('cart','Cart release','',()=>{}),{get:()=>rt,whole:true,exact:true,labels:['Cart release','In cart'],
           tips:['Add the whole release to cart — hold to choose carts','The whole release is in your cart — tap to remove, hold to choose carts']});
         ab('download','Get release','Download the whole release (paid saves [LQ] previews)',()=>download({...rt,_full:true})); }
  ab('plus','Playlist','Add to playlist',e=>addToPlaylistMenu(e.currentTarget,trk));
  ab('user','Artist','Artist page — browse their releases in the app',()=>openArtistOf(t));
  ab('users','Supporters','Supporters — who bought this',()=>navTo(()=>openSupporters(t)));
  ab('tag','Tag','Tag',e=>tagMenu(e.currentTarget,t));
  ab('share','Share',own?'Share this track':'Share this release',()=>own?shareTrack(trk):shareRelease(rt));
  ab('copy','Copy name','Copy release name (Artist - Release)',()=>copyRelease(rt));
  ab('external','Bandcamp','Open on Bandcamp (buy / support)',()=>openExt(own&&trk.trackUrl||t.releaseUrl));
  // the small "?" that shows / hides a label under every icon (remembered)
  const q=el('button','iconbtn albl-toggle'); q.type='button'; q.innerHTML=icon('info')+'<span class="albl">Hide labels</span>';
  const sync=()=>{ const on=document.documentElement.classList.contains('act-labels'); q.title=on?'Hide the button labels':'What do these buttons do? Show labels'; q.setAttribute('aria-label',q.title); q.setAttribute('aria-pressed',String(on)); q.classList.toggle('on',on); };
  q.onclick=e=>{ e.stopPropagation(); const on=!document.documentElement.classList.contains('act-labels'); document.documentElement.classList.toggle('act-labels',on); lsSet('actLabels',on?'1':'0'); document.querySelectorAll('.albl-toggle').forEach(x=>x.dispatchEvent(new Event('bcd-sync'))); };
  q.addEventListener('bcd-sync',sync); sync(); acts.appendChild(q);
}
try{ if(lsGet('actLabels')==='1')document.documentElement.classList.add('act-labels'); }catch{}
// Playlists (incl. Downloaded) show only the tracks you added: the playing row grows
// into one big row — its header, the action icons and the waveform — no auto drop-down
// (the chevron still opens the release's full tracklist on demand).
const BIGROW_VIEWS=new Set(['playlist']);
function mountBigRow(row,t){
  const a=el('div','rowacts albdrop-acts'); a.setAttribute('role','toolbar'); a.setAttribute('aria-label','Actions for this track');
  releaseActIcons(a,row,t,t,t,true);
  const w=row.querySelector(':scope > .rowave'); row.insertBefore(a,w||null);
  row.classList.add('bigrow'); row.dataset.big=t.releaseUrl;
}
function unmountBigRow(row){ row.querySelectorAll(':scope > .rowacts').forEach(x=>x.remove()); row.classList.remove('bigrow'); delete row.dataset.big; }
function canExtend(){ return PQ.type==='station'||PQ.type==='search'||PQ.type==='surprise'||(PQ.type==='freefinds'&&PQ.cfg&&!PQ.cfg.exhausted)||(PQ.type==='artist'&&PQ.cfg&&!PQ.cfg.exhausted); }
async function extendQueue(autoplay){
  if(_extending||!canExtend())return;
  _extending=true;
  const at=PQ.list.length;
  try{
    if(PQ.type==='artist'){
      await artistLoadInto(PQ.cfg, PQ.list, PQ.list.length+10);
    } else if(PQ.type==='freefinds'){
      const fresh=await ffFill(PQ.cfg,PQ.list,4,null,null,1); if(fresh.length)PQ.list.push(...fresh);   // digs back in time if need be
    } else {
      for(let tries=0; tries<8; tries++){
        if(PQ.cfg.cursor===null){ if(!advanceFallback(PQ.cfg)){ PQ.cfg.exhausted=true; break; } }
        const more=await fetchTracks(PQ.cfg, PQ.cfg.shuffle!==false);
        const seen=new Set(PQ.list.map(t=>t.stream));
        const fresh=more.filter(t=>!seen.has(t.stream));
        if(fresh.length){ PQ.list.push(...fresh); break; }
        if(PQ.cfg.retryErr){ const cfg=PQ.cfg; toast('Couldn’t load more tracks',true,{label:'Retry',fn:()=>{ if(PQ.cfg===cfg)extendQueue(autoplay); }}); break; }   // interrupted: offer Retry, don't spin
      }
    }
  }catch(e){ failToast('Couldn’t load more tracks',e,()=>extendQueue(autoplay)); }
  finally{ _extending=false; }
  if(PQ.list===Q.list && PQ.list.length>at){   // queue == visible view: reveal just the new rows
    appendRows(Q.list.slice(at), at);
    moreBtn();
  }
  if(autoplay && PQ.list.length>at){ let j=at; while(j<PQ.list.length&&skipHeard(PQ.list[j]))j++; _go(j<PQ.list.length?j:at); }
}
function next(){
  if(!PQ.list.length)return;
  // Interruption (one-off track or "play this album"): play it through in order,
  // then hand back to the main playlist where it left off.
  if(PQ.type==='interrupt'){
    let n=PQ.i+1; while(n<PQ.list.length && PQ.list[n]._dead) n++;
    if(n<PQ.list.length){ _go(n); return; }
    return resumeMain();
  }
  // Drop-down open: a release that starts playing plays through in full, then the
  // list moves on to the next row (resumeMain after the interrupt).
  if(_relThru&&ALBUM_DROP_OPEN&&!['album','artist','following','djset','playlist'].includes(PQ.type)){
    const c=curTrack(), d=c&&ALBUM_DONE[c.releaseUrl];
    if(d){ const L=relTrackObjs(d,c).filter(x=>x.stream), k=L.findIndex(x=>sameTrk(x,c));
      if(L.length>1&&k>=0&&k<L.length-1){ playInterrupt(L,k+1); return; } }
  }
  if(PQ.type==='following'&&PQ.cfg&&PQ.cfg.rel&&!Q.shuffle){ folStep(1,false); return; }
  if(Q.shuffle){
    // skip tracks already heard this session (and known-dead); reset only when all are played
    let pool=[];
    for(let idx=0;idx<PQ.list.length;idx++){ const r=PQ.list[idx]; if(idx!==PQ.i && !r._dead && !PLAYED.has(pkey(r)) && !skipHeard(r)) pool.push(idx); }
    if(!pool.length){
      // everything heard — for radio queues pull fresh tracks, else recycle
      if(canExtend()){ extendQueue(true); return; }
      PLAYED.clear(); if(PQ.list[PQ.i]) PLAYED.add(pkey(PQ.list[PQ.i]));
      for(let idx=0;idx<PQ.list.length;idx++){ if(idx!==PQ.i && !PQ.list[idx]._dead) pool.push(idx); }
    }
    if(!pool.length){ _go(PQ.i); return; }
    _go(pool[Math.floor(Math.random()*pool.length)]); return;
  }
  let n=PQ.i+1; while(n<PQ.list.length && (PQ.list[n]._dead||skipHeard(PQ.list[n]))) n++;
  if(n<PQ.list.length) _go(n);
  else { if(canExtend()){ extendQueue(true); return; } else if(Q.repeat){
    let z=0; while(z<PQ.list.length && (PQ.list[z]._dead||skipHeard(PQ.list[z]))) z++;
    if(z>=PQ.list.length){ z=0; while(z<PQ.list.length && PQ.list[z]._dead) z++; }   // everything listened — recycle
    if(z<PQ.list.length)_go(z); } }
}
// In views that hide listened releases, Next skips them too (the one playing is fine).
function skipHeard(r){ const c=curTrack(); return r!==c&&((hidesHeard(PQ.type)&&isPassed(r))||(hidesKept(PQ.type)&&hasAction(r))); }
function prev(){ if(audio.currentTime>3){audio.currentTime=0;return;}
  if(PQ.type==='following'&&PQ.cfg&&PQ.cfg.rel){ folStep(-1,false); return; }
  let p=PQ.i-1; while(p>=0 && PQ.list[p]._dead) p--; if(p>=0)_go(p); }
function setPlayBtn(playing){ const b=$('bPlay');
  document.querySelectorAll('.trow .rpause').forEach(x=>{ if(x.dataset.st!==(playing?'1':'0')){ x.dataset.st=playing?'1':'0'; x.innerHTML=icon(playing?'pause':'play'); x.setAttribute('aria-label',playing?'Pause':'Play'); } });
  if(b.dataset.st===(playing?'1':'0'))return; const first=!b.dataset.st; b.dataset.st=playing?'1':'0';
  b.innerHTML=icon(playing?'pause':'play'); b.title=playing?'Pause (Space)':'Play (Space)'; b.setAttribute('aria-label',playing?'Pause':'Play');
  if(!first)replay(b,'morph');   // play ⇄ pause: the new glyph turns + scales in
  document.documentElement.classList.toggle('is-paused',!playing); }
audio.onplay=()=>{_skipGuard=0;setPlayBtn(true);if('mediaSession' in navigator)navigator.mediaSession.playbackState='playing';};
audio.onpause=()=>{setPlayBtn(false);if('mediaSession' in navigator)navigator.mediaSession.playbackState='paused';};
audio.onended=()=>{flushPlay();next();};
// If a stream fails (e.g. an expired token), skip to the next track instead of
// stalling — guarded so a run of dead streams can't loop forever.
let _skipGuard=0;
// Saved streams (playlists, liked, history) carry signed URLs that expire: on
// error, re-resolve the track from its release page once before skipping.
audio.onerror=async()=>{ if(PQ.i<0||!PQ.list.length)return;
  const t=curTrack();
  if(t&&t._hq&&t.stream){ t._hq=null; syncHQBadge(t); audio.src=t.stream; audio.play().catch(()=>{}); return; }   // local file unplayable: stream it
  // Re-resolve at most every 30 s per track (not just once ever: the fresh URL expires
  // too after the next long idle). Resume where it stopped, and redo the waveforms.
  if(t&&t.releaseUrl&&!(t._errAt&&Date.now()-t._errAt<30000)){ t._errAt=Date.now();
    const pos=audio.currentTime||0, bad=audio.currentSrc||audio.src;
    const fresh=t.stream&&t.stream!==bad?t.stream:await refreshStream(t);   // the waveform may have refreshed it already
    if(fresh&&fresh!==bad&&curTrack()===t){ audio.src=fresh;
      if(pos>1)audio.addEventListener('loadedmetadata',()=>{ try{ audio.currentTime=pos; }catch{} },{once:true});
      audio.play().catch(()=>{}); applyWaveMode(); if(typeof syncRowWave==='function')syncRowWave(); return; }
  }
  if(_skipGuard++>=5)return; next(); };
audio.ontimeupdate=()=>{ if(LIFE.hidden){ syncPosState(); return; }   // in the background only the lock-screen position matters
  const d=audio.duration||0,p=d?audio.currentTime/d*100:0;$('fill').style.width=p+'%';$('knob').style.left=p+'%';$('tCur').textContent=fmtTime(audio.currentTime);$('tDur').textContent=fmtTime(d);
  const sk=$('seek'); sk.setAttribute('aria-valuenow',String(Math.round(p))); sk.setAttribute('aria-valuetext',fmtTime(audio.currentTime)+' of '+fmtTime(d));
  if(!audio._bufT||Date.now()-audio._bufT>500){ audio._bufT=Date.now(); updateBuffer(); }
  if(WAVE.on && (!WAVE._lastDraw || Date.now()-WAVE._lastDraw>66)){ WAVE._lastDraw=Date.now(); drawWave(); }
  syncPosState(); };
function syncPosState(){ try{ if(navigator.mediaSession && navigator.mediaSession.setPositionState && isFinite(audio.duration)) navigator.mediaSession.setPositionState({duration:audio.duration, position:audio.currentTime, playbackRate:audio.playbackRate||1}); }catch{} }
LIFE.onFg.push(()=>{ if(audio.src)audio.ontimeupdate(); });   // refresh the seek bar / times right away

/* ---------- playback state -> Android shell (BcdNative.setPlaying, deduped) ----------
   'playing' reports true at once. Stops report false after a grace period: a short one
   for a real pause, a longer one when a track ends / fails / is swapped (src change
   fires 'emptied') so auto-advance to the next track doesn't flap the native state. */
let _nativePlaying=null, _nativeOffT=0;
function reportPlaying(on){
  if(on===_nativePlaying)return; _nativePlaying=on;
  try{ const N=window.BcdNative; if(N&&typeof N.setPlaying==='function')N.setPlaying(on); }catch{}
}
audio.addEventListener('playing',()=>{ clearTimeout(_nativeOffT); reportPlaying(true); });
['pause','ended','error','emptied'].forEach(ev=>audio.addEventListener(ev,()=>{
  clearTimeout(_nativeOffT);
  const grace=ev==='pause'&&!audio.ended?400:8000;
  _nativeOffT=setTimeout(()=>{ if(audio.paused||audio.ended||!audio.src)reportPlaying(false); },grace);
}));

/* ---------- media notification (C6): now-playing state -> Android shell ----------
   BcdNative.setNowPlaying(json) on track change, play/pause, seek, like change and when
   the duration becomes known — deduped on everything but the position, never periodic
   (the shell extrapolates the position while playing). A seek always reports. */
let _npKey='';
const absArt=t=>{ const n=String((t&&t.art_id)??'').replace(/\D/g,''); return n?artUrl(n,16):''; };   // https only, never a data: cover
function canGoNext(){ return PQ.list.length>0&&(PQ.i<PQ.list.length-1||PQ.type==='interrupt'||Q.shuffle||Q.repeat||canExtend()); }
function reportNowPlaying(force){
  const N=window.BcdNative; if(!N||typeof N.setNowPlaying!=='function')return;
  const t=curTrack(), d=isFinite(audio.duration)&&audio.duration>0?audio.duration:(t&&+t.duration)||0;
  const o={title:t?String(t.title||''):'',artist:t?String(t.artist||''):'',album:t?String(t.album||''):'',artUrl:absArt(t),
    durationMs:Math.round(d*1000),positionMs:0,playing:!!(t&&audio.src&&!audio.paused&&!audio.ended),liked:!!(t&&isLiked(t)),canNext:!!t&&canGoNext(),canPrev:!!t};
  // Waveform for the notification's cover (drawn under the system seek bar, like
  // Mobile Digger): 150 bars, 0..100, once this track's peaks are known.
  const pk=t&&t.stream?cachedPeaks(t.stream):null;
  o.wave=pk?npWave(pk):'';
  if(t&&t.stream&&!pk&&!waveBackoff(t.stream)){   // a failure backs off (wavePeaks), it isn't final
    wavePeaks(t.stream,t).then(()=>{ if(curTrack()===t)reportNowPlaying(); }).catch(()=>{});
  }
  const key=JSON.stringify(o); if(key===_npKey&&!force)return; _npKey=key;
  o.positionMs=Math.round((audio.currentTime||0)*1000);
  try{ N.setNowPlaying(JSON.stringify(o)); }catch{}
}
const _npWaveMemo=new WeakMap();
function npWave(peaks){
  let s=_npWaveMemo.get(peaks); if(s)return s;
  const B=150, n=peaks.length, out=new Array(B);
  for(let i=0;i<B;i++){ let m=0; const a=Math.floor(i*n/B), b=Math.max(a+1,Math.floor((i+1)*n/B)); for(let j=a;j<b&&j<n;j++)if(peaks[j]>m)m=peaks[j]; out[i]=Math.round(m*100); }
  s=out.join(','); _npWaveMemo.set(peaks,s); return s;
}
['playing','pause','ended','durationchange','loadedmetadata','emptied'].forEach(ev=>audio.addEventListener(ev,()=>reportNowPlaying(ev==='playing')));   // 'playing' re-syncs the position after buffering
audio.addEventListener('seeked',()=>reportNowPlaying(true));
// Native -> JS: notification / lock screen / headset buttons. Safe with nothing loaded.
window.__bcdMedia=function(action,arg){
  try{
    const t=curTrack();
    switch(String(action||'')){
      case 'play': if(audio.src&&audio.paused)audio.play().catch(()=>{}); else if(!audio.src&&t)_spin(); else if(!t&&Q.list.length)play(0); break;
      case 'pause': case 'stop': if(!audio.paused)audio.pause(); break;
      case 'toggle': if(t||Q.list.length)togglePlay(); break;
      case 'next': if(PQ.list.length)next(); break;
      case 'prev': if(PQ.list.length)prev(); break;
      case 'seek': { const ms=+arg, d=audio.duration; if(isFinite(ms)&&isFinite(d)&&d>0){ audio.currentTime=Math.max(0,Math.min(d-.25,ms/1000)); SKIM.from=audio.currentTime; } break; }
      case 'like': if(t)Promise.resolve(toggleLike(t,$('npLike'),null,{silent:true})).finally(syncLikeBtn); break;   // no UI on the lock screen: the remembered like choice
      case 'dislike': if(t)notForMeCurrent(); break;
    }
  }catch(e){ console.warn('media',e); }
  return true;
};

/* ---------- engagement beacon (personalizes My Feed; see store.record_event) ----------
   Fire-and-forget POST /api/event. play fires on each track start; complete/skip
   fire when leaving a track (>=80% = complete, <25% = skip). Never blocks. */
function beacon(kind,t,completion){
  if(!t)return;
  if(['download','playlist','tag','cart','bought'].includes(kind))markActed({releaseUrl:t.releaseUrl||t.url||(t.rel&&t.rel.url)},kind);
  const track={ title:t.title, artist:t.artist, artistUrl:t.artistUrl||t.artist_url,
    releaseUrl:t.releaseUrl||t.url||(t.rel&&t.rel.url), art_id:t.art_id,
    genre_id:t.genre_id, band_id:t.band_id, label_url:t.label_url,
    item_id:t.item_id, item_type:t.item_type, tags:t.tags };
  try{ fetch('/api/event',{method:'POST',keepalive:true,
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({kind,track,completion})}).catch(()=>{}); }catch(e){}
}
let NP_PLAYING=null;   // the track currently accruing listen time
function flushPlay(){
  const t=NP_PLAYING; NP_PLAYING=null;
  if(!t)return;
  let frac=0; try{ if(audio.duration>0) frac=audio.currentTime/audio.duration; }catch(e){}
  if(frac>=0.8) beacon('complete',t,1);
  else if(frac>0 && frac<0.25) beacon('skip',t,frac);
}
if('mediaSession' in navigator){
  const ms=navigator.mediaSession;
  const setH=(a,fn)=>{try{ms.setActionHandler(a,fn);}catch{}};
  setH('play',()=>audio.play());
  setH('pause',()=>audio.pause());
  setH('nexttrack',()=>next());
  setH('previoustrack',()=>prev());
  setH('seekforward',(d)=>{ audio.currentTime = Math.min(audio.duration||0, audio.currentTime + ((d&&d.seekOffset)||10)); });
  setH('seekbackward',(d)=>{ audio.currentTime = Math.max(0, audio.currentTime - ((d&&d.seekOffset)||10)); });
  setH('seekto',(d)=>{ if(d && d.fastSeek && 'fastSeek' in audio){ audio.fastSeek(d.seekTime); return; } audio.currentTime = (d&&d.seekTime)||0; });
}
$('bNext').onclick=next;$('bPrev').onclick=prev;
const togglePlay=()=>{ if(PQ.i<0&&Q.list.length)return play(0); audio.paused?audio.play().catch(()=>{}):audio.pause(); };
$('bPlay').onclick=togglePlay;
$('bShuffle').onclick=()=>{Q.shuffle=!Q.shuffle;$('bShuffle').classList.toggle('on',Q.shuffle);$('bShuffle').setAttribute('aria-pressed',String(Q.shuffle));reportNowPlaying();};   // canNext may change
$('bRepeat').onclick=()=>{Q.repeat=!Q.repeat;$('bRepeat').classList.toggle('on',Q.repeat);$('bRepeat').setAttribute('aria-pressed',String(Q.repeat));reportNowPlaying();};
// shuffle & repeat both OFF by default (no highlight)
const seekBy=s=>{ if(audio.duration)audio.currentTime=Math.min(audio.duration,Math.max(0,audio.currentTime+s)); };
(function(){const s=$('seek');let d=false;const go=e=>{const r=s.getBoundingClientRect();const x=Math.min(1,Math.max(0,(e.clientX-r.left)/r.width));if(audio.duration)audio.currentTime=x*audio.duration;};
 // pointer events cover mouse, touch and pen (pointer capture keeps the drag alive off the bar)
 s.addEventListener('pointerdown',e=>{ if(e.button>0)return; d=true; try{s.setPointerCapture(e.pointerId);}catch{} go(e); });
 s.addEventListener('pointermove',e=>{ if(d)go(e); });
 ['pointerup','pointercancel','lostpointercapture'].forEach(ev=>s.addEventListener(ev,()=>{ d=false; }));
 // keyboard: the seek bar is a focusable slider
 s.addEventListener('keydown',e=>{ const k=e.key;
   if(k==='ArrowLeft'||k==='ArrowDown'){ seekBy(-5); } else if(k==='ArrowRight'||k==='ArrowUp'){ seekBy(5); }
   else if(k==='Home'){ if(audio.duration)audio.currentTime=0; } else if(k==='End'){ if(audio.duration)audio.currentTime=audio.duration-1; }
   else return;
   e.preventDefault(); e.stopPropagation(); });})();
/* ---------- global keyboard shortcuts ----------
   Space play/pause · J/← previous · K/→ next · Shift+←/→ seek 5s · M mute · / search · ? help · Esc close */
const SHORTCUTS=[   // [alternative key combos, description]
  [['Space'],'Play / pause'],
  [['J','←'],'Previous track'],
  [['K','→'],'Next track'],
  [['Shift ←','Shift →'],'Seek back / forward 5 s'],
  [['M'],'Mute / unmute'],
  [['L'],'Like the playing track'],
  [['1','9'],'Jump to 10 % … 90 % of the track (0 = start)'],
  [['[',']'],'Previous / next release'],
  [['S'],'Skim mode: play a slice of each track, then move on'],
  [['B'],'Hide / show the sidebar'],
  [['Shift ↓','Shift ↑'],'Following: next / previous artist (plays)'],
  [['/'],'Focus the search box'],
  [['?'],'Show this help'],
  [['Esc'],'Close dialogs & menus'],
];
function openHelp(){
  const list=$('helpList');
  if(list&&!list.childElementCount) list.innerHTML=SHORTCUTS.map(([keys,d])=>
    `<div class="row"><span class="grow">${esc(d)}</span><span>${keys.map(k=>k.split(' ').map(p=>`<kbd>${esc(p)}</kbd>`).join(' + ')).join(' <span class="kor">or</span> ')}</span></div>`).join('');
  openModal('helpModal');
}
// keyboard (not mouse) focus. :focus-visible isn't reliable here: Chrome flips it on as soon as ANY key is
// pressed, so a title you just clicked would swallow Space (restarting the track) instead of pausing.
let _kbNav=false;
document.addEventListener('keydown',e=>{ if(e.key==='Tab')_kbNav=true; },true);
document.addEventListener('mousedown',()=>{ _kbNav=false; },true);
const kbFocused=()=>_kbNav;
const isTyping=tg=>{ const tn=tg&&tg.tagName; return tn==='INPUT'||tn==='TEXTAREA'||tn==='SELECT'||!!(tg&&tg.isContentEditable); };
// Activate role=button elements (nav items, cards, titles) with Enter / Space like real buttons.
document.addEventListener('keydown',e=>{
  const tg=e.target;
  if((e.key==='Enter'||e.key===' ')&&tg&&tg.getAttribute&&tg.getAttribute('role')==='button'&&tg.tagName!=='BUTTON'&&kbFocused(tg)){ e.preventDefault(); e.stopImmediatePropagation(); tg.click(); }
});
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){ if(_menu){ closeMenu(); return; } const m=document.querySelector('.modal.show'); if(m){ closeModal(m.id); return; } if(isTyping(e.target)){ e.target.blur(); return; }
    const dp=$('dlPanel'); if(dp&&dp.classList.contains('show')){ toggleDlPanel(false); return; } return; }
  const tg=e.target;
  if(isTyping(tg))return;   // don't hijack typing
  if(e.metaKey||e.ctrlKey||e.altKey)return;
  if(document.querySelector('.modal.show'))return;   // shortcuts are off while a dialog is open
  const k=e.key;
  if(k==='?'){ e.preventDefault(); openHelp(); return; }
  if(k==='/'){ e.preventDefault(); const q=$('q'); q.focus(); q.select(); return; }
  if(e.code==='Space'||k===' '){
    if(tg&&(tg.tagName==='BUTTON'||tg.tagName==='A'||tg.tagName==='SUMMARY')&&kbFocused(tg))return;   // let Space press a keyboard-focused control
    e.preventDefault(); togglePlay(); return; }
  if(k==='ArrowLeft'){ e.preventDefault(); if(e.shiftKey)seekBy(-5); else prev(); return; }
  if(k==='ArrowRight'){ e.preventDefault(); if(e.shiftKey)seekBy(5); else next(); return; }
  if(e.shiftKey&&(k==='ArrowDown'||k==='ArrowUp')&&view.type==='following'){ e.preventDefault(); folStepArtist(k==='ArrowDown'?1:-1,true); return; }
  if(k==='['){ e.preventDefault(); stepRelease(-1); return; }
  if(k===']'){ e.preventDefault(); stepRelease(1); return; }
  if(e.shiftKey)return;
  if(/^[0-9]$/.test(k)){ if(isFinite(audio.duration)&&audio.duration){ e.preventDefault(); audio.currentTime=audio.duration*(+k)/10; } return; }
  const lk=k.toLowerCase();
  if(lk==='s'){ toggleSkim(); return; }
  if(lk==='b'){ toggleSidebar(); return; }
  if(lk==='f'){ toggleFilters(); return; }
  if(lk==='j'){ prev(); return; }
  if(lk==='k'){ next(); return; }
  if(lk==='m'){ $('muteBtn').click(); return; }
  if(lk==='l'){ $('npLike').click(); return; }
});
(function(){const v=$('vol');let drag=false;let last=audio.volume;
 const go=e=>{const r=v.getBoundingClientRect();const x=Math.min(1,Math.max(0,(e.clientX-r.left)/r.width));audio.volume=x;};
 v.addEventListener('pointerdown',e=>{ if(e.button>0)return; drag=true; try{v.setPointerCapture(e.pointerId);}catch{} go(e); });
 v.addEventListener('pointermove',e=>{ if(drag)go(e); });
 ['pointerup','pointercancel','lostpointercapture'].forEach(ev=>v.addEventListener(ev,()=>{ drag=false; }));
 v.addEventListener('keydown',e=>{ const k=e.key; let nv=audio.volume;
   if(k==='ArrowLeft'||k==='ArrowDown')nv-=.05; else if(k==='ArrowRight'||k==='ArrowUp')nv+=.05; else if(k==='Home')nv=0; else if(k==='End')nv=1; else return;
   e.preventDefault(); e.stopPropagation(); audio.muted=false; audio.volume=Math.min(1,Math.max(0,nv)); });
 audio.onvolumechange=()=>{ const pct=Math.round(audio.muted?0:audio.volume*100); $('vf').style.width=pct+'%'; v.setAttribute('aria-valuenow',String(pct)); v.setAttribute('aria-valuetext',audio.muted?'muted':pct+'%');
   const mb=$('muteBtn'), off=audio.muted||audio.volume===0; mb.innerHTML=icon(off?'muted':'volume'); mb.setAttribute('aria-pressed',String(off)); };
 $('muteBtn').onclick=()=>{ if(audio.muted||audio.volume===0){ audio.muted=false; if(audio.volume===0)audio.volume=last||.85; } else { last=audio.volume; audio.muted=true; } };
 $('muteBtn').innerHTML=icon('volume');})();
$('npDl').onclick=()=>{const t=curTrack();if(t)downloadTrack(t);else toast('Nothing playing');};
$('npDlRel').onclick=()=>{const t=curTrack();if(t)download({...t,_full:true});else toast('Nothing playing');};
bindCartBtn($('npBuy'),{get:()=>{ const t=curTrack(); return t&&t.releaseUrl?t:null; },get whole(){ return PQ.type!=='playlist'; },withBuy:true,labels:['Buy','In cart'],
  tips:['Buy — add to cart (hold for carts & Buy now on Bandcamp)','In your cart — tap to remove, hold for carts & Buy now on Bandcamp']});
$('npLike').onclick=async()=>{ const t=curTrack(); if(!t){toast('Nothing playing to like');return;} await toggleLike(t,$('npLike')); syncLikeBtn(); };
$('npTracks').onclick=(e)=>albumMenu(e.currentTarget);
$('npCopy').onclick=()=>{ const t=curTrack(); if(t)copyRelease(t); else toast('Nothing playing'); };
$('npShare').onclick=()=>{ const t=curTrack(); if(t)shareTrack(t); else toast('Nothing playing'); };
$('npSup').onclick=()=>{ const t=curTrack(); if(t)navTo(()=>openSupporters(t)); else toast('Play something first'); };

/* ---------- price labels ---------- */
const PRICES={};   // releaseUrl -> {free,nyp,price,currency}
const PRICES_CAP=4000;   // cached price checks kept (oldest dropped)
// "5.00 EUR", "1,500 JPY" — the amount with its currency code next to it (locale-aware digits).
const _moneyFmt={};   // currency -> Intl.NumberFormat (building one costs ~1 ms; a list renders dozens of prices)
function fmtMoney(amount,currency){
  const c=String(currency||'').toUpperCase();
  if(/^[A-Z]{3}$/.test(c)){ try{ const f=(_moneyFmt[c]||=new Intl.NumberFormat(undefined,{style:'currency',currency:c,currencyDisplay:'code'})).formatToParts(+amount);
    const num=f.filter(p=>p.type!=='currency'&&p.type!=='literal').map(p=>p.value).join(''); return `${num} ${c}`; }catch{} }
  return (+amount).toFixed(2)+(c?' '+c:'');
}
function priceLabel(info){
  if(!info)return '';
  const{free,nyp,price,currency}=info;
  if(free&&(price===0||price==null)&&nyp)return 'name your price';
  if(free&&(price===0||price==null))return 'free';
  if(price>0)return fmtMoney(price,currency);
  return '';
}

/* ---------- track building ---------- */
function trackFromRelease(r){return{title:r.feat_title||r.title,album:r.title,artist:r.artist,stream:r.preview_stream,releaseUrl:r.url,artistUrl:r.label_url,
  art_id:r.art_id,track_count:r.track_count,n_tracks:r.track_count,duration:r.duration,item_id:r.item_id,item_type:r.item_type,band_id:r.band_id,genre_id:r.genre_id,location:r.location,
  year:r.year||yearOf(r.release_date)||undefined,
  price_info:(r.min_price!=null&&r.min_price===r.min_price)?{free:r.min_price===0,nyp:r.min_price===0,price:r.min_price,currency:r.currency}:null,rel:r,
  ...(r.free_kind?ffMeta(r):{})};}
// Free Finds / smart-search extras (see app/freefinds.py parse/classify).
function ffMeta(r){
  const gt=Array.isArray(r.genre_tags)?r.genre_tags.filter(x=>typeof x==='string').slice(0,6):[];
  return {free_kind:r.free_kind, requires_email:r.requires_email===true, preorder:!!r.preorder, rkind:r.kind||'release',
    tags:gt, bucket:r.bucket||'curated', bucket_reasons:Array.isArray(r.bucket_reasons)?r.bucket_reasons.slice(0,6):[],
    price_info:{free:true,nyp:r.free_kind==='nyp',price:0,currency:r.currency}, ff_age:ffAge(r.release_date)};
}
// Release age for free finds ("3d" / "5mo" / "4y"), so digging back in time shows how far back.
function ffAge(ds){
  const ts=Date.parse(String(ds||'').slice(0,10)); if(isNaN(ts))return null;
  const days=(Date.now()-ts)/86400000; if(days<-1)return null;   // pre-orders carry their own badge
  const txt=days<1?'today':days<30?Math.floor(days)+'d':days<365?Math.floor(days/30.4)+'mo':Math.floor(days/365.25)+'y';
  return {txt, title:'Released '+new Date(ts).toLocaleDateString(undefined,{day:'numeric',month:'short',year:'numeric'})};
}
// Release-format labels: Single / EP / Album from the track count, + Edit / Remix from the title.
function fmtKinds(t){
  if(t.rkind==='sample_pack')return ['Sample pack']; if(t.rkind==='dj_mix')return ['DJ mix'];
  const n=t.n_tracks||0, title=(t.album||'')+' '+(t.title||'');
  return [n===1?'Single':n>1&&n<=6?'EP':n>6?'Album':'', /\b(re-?edits?|edits?)\b/i.test(title)?'Edit':/\bremix(es)?\b|\brework\b/i.test(title)?'Remix':''].filter(Boolean);
}
// A release year from whatever date a view carries: year, release_date (epoch / "08 Feb 2019 …" /
// "2019-02-08"), else a My Feed / Following story date. 0 when unknown.
function yearOf(v){
  if(v==null||v==='')return 0;
  let y;
  if(typeof v==='number'||/^\d{9,}$/.test(String(v)))y=new Date(+v*1000).getUTCFullYear();
  else { const m=String(v).match(/\b(19|20)\d{2}\b/); y=m?+m[0]:0; }
  return y>=1900&&y<=2100?y:0;
}
const relYear=t=>t?(+t.year||yearOf(t.release_date)||((view.type==='myfeed'||view.type==='following')?yearOf(t.date):0)):0;
const yearHTML=t=>{ const y=relYear(t); return y?`<span class="ryear" title="Released in ${y}">${y}</span>`:''; };
// Release-kind badges (Single / EP / Album / Remix…) + the year chip. Not on the album page,
// where every row is a track of the same release.
const kindsHTML=t=>(view.type==='album'?[]:fmtKinds(t)).map(k=>`<span class="bdg kind">${esc(k)}</span>`).join('')+yearHTML(t);
// Badges for a row's meta line: pre-order / email gate, release kind, year, mass-upload reasons.
// Same template in every list (Free Finds, Following, For You, feeds, search…). Constant markup + esc().
function badgesHTML(t){
  if(!t)return '';
  const b=[];
  if(t.preorder)b.push(`<span class="bdg warn" title="Pre-order: ${t.free_kind?'$0 now, but downloadable':'downloadable'} only after the release date">${icon('preorder')}Pre-order</span>`);
  if(t.requires_email)b.push(`<span class="bdg info" title="Bandcamp asks for an email address before the free download">${icon('mail')}Email</span>`);
  b.push(kindsHTML(t));
  if(t.ff_age)b.push(`<span class="bdg age" title="${esc(t.ff_age.title)}">${icon('clock')}${esc(t.ff_age.txt)}</span>`);
  if(t.bucket==='mass_upload'){ const why=(t.bucket_reasons||[]).join(' · ')||'mass-upload signals';
    b.push(`<span class="reason mass" title="${esc('Suspected mass-upload account: '+why)}">${icon('layers')}${esc(why)}</span>`); }
  return b.join('');
}
// Fill a row's price cell unless something already did (a price can land twice).
function fillPrice(row,info){ const pc=row&&row.querySelector('.price'); if(pc&&!pc.textContent)setPriceEl(pc,info); }
// A row's price cell: free / name-your-price as the same compact badge Free Finds uses
// (the long "name your price" text broke the row layout), paid as the amount.
function setPriceEl(pc,info){
  if(!pc||!info)return;
  const z=info.price===0||info.price==null;
  if(info.free&&z)pc.innerHTML=freeKindHTML(info.nyp?'nyp':'free'); else pc.textContent=priceLabel(info);
  pc.classList.toggle('free',!!info.free);
}
const freeKindHTML=k=>k==='nyp'?`<span class="pbadge nyp" title="Name your price — $0 or more">${icon('coins')}NYP</span>`
  :`<span class="pbadge" title="${k==='free_download'?'Free download':'Free ($0)'}">${icon('gift')}Free</span>`;
// The persisted shape of a track (playlists / liked / tags): keep ids so supporters, wishlist sync and recommendations keep working.
const KEEP=['title','album','artist','stream','releaseUrl','artistUrl','art_id','item_id','item_type','band_id','genre_id','duration','tags','n_tracks','track_id','trackUrl','year'];
// "· 6 tracks" / "· single" next to the release name (null when unknown).
const ntrLabel=n=>n>1?n+' tracks':n===1?'single':'';
function plTrack(t){const o={};KEEP.forEach(k=>{if(t[k]!=null)o[k]=t[k];});return o;}


/* ---------- motion: everything that lands on the page eases in ----------
   One observer instead of per-view code: new rows, release cards, fan cards,
   day headers, chips… rise in with a short stagger (on-screen ones only), and
   images fade in once they've actually loaded. Nothing animates twice, and the
   keyframes have no end state, so classes like .played keep their opacity. */
const _rmq=window.matchMedia?matchMedia('(prefers-reduced-motion: reduce)'):null;
// Motion tokens mirrored from styles.css (:root --dur-* / --ease-*) for Web Animations.
const MOTION={ok:!(_rmq&&_rmq.matches),seen:new WeakSet(),q:[],raf:0,
  dur1:120,dur2:200,dur3:320,dur4:480,stagger:26,maxStagger:15,
  easeOut:'cubic-bezier(.22,1,.36,1)',easeIn:'cubic-bezier(.4,0,1,1)',easeInOut:'cubic-bezier(.4,0,.2,1)',spring:'cubic-bezier(.34,1.56,.64,1)'};
try{ _rmq&&_rmq.addEventListener('change',e=>{ MOTION.ok=!e.matches; }); }catch{}
const ANIM_SEL='.trow,.frel,.fcard,.dgroup,.section,.fol-side,.fol-head,.heardnote,.empty,.tchip,.tchips,.seg,.more,.fol-more,.skel-wrap,.frel-wait,.heroacts .btn';
function motionQueue(n){ MOTION.q.push(n); if(!MOTION.raf)MOTION.raf=requestAnimationFrame(motionFlush); }
function motionFlush(){
  MOTION.raf=0; const q=MOTION.q; MOTION.q=[];
  const vh=window.innerHeight; let k=0;
  // Two passes: measure everything first, then write. Interleaving getBoundingClientRect
  // with class / style writes forced a fresh layout for every queued node.
  const go=[];
  for(const n of q){
    if(!n.isConnected||MOTION.seen.has(n))continue;
    MOTION.seen.add(n);
    if(n.classList.contains('reveal'))continue;             // appendRows staggers these itself
    if(_vtBusy)continue;                                     // the whole pane is already sliding in (view transition)
    const r=n.getBoundingClientRect();
    if(r.top>vh+40||r.bottom<-40||!r.height)continue;       // off-screen / hidden: just show it
    go.push(n);
  }
  for(const n of go){
    if(k>=MOTION.maxStagger)break;                          // only the first ~15 visible items stagger in
    n.style.setProperty('--d',(k++*MOTION.stagger)+'ms');
    n.classList.add('rise');
    n.addEventListener('animationend',function done(e){ if(e.target!==n)return; n.removeEventListener('animationend',done); n.classList.remove('rise'); n.style.removeProperty('--d'); });
  }
}
// Images: hide until loaded, then fade (set synchronously, before the first paint).
function motionImg(img){
  if(img.complete&&img.naturalWidth)return;
  img.classList.add('imgwait');
  setTimeout(()=>img.classList.remove('imgwait'),5000);   // never leave one invisible
}
['load','error'].forEach(ev=>document.addEventListener(ev,e=>{ const t=e.target; if(t&&t.tagName==='IMG')t.classList.remove('imgwait'); },true));
if(MOTION.ok&&window.MutationObserver){
  const mo=new MutationObserver(ms=>{
    for(const m of ms)for(const n of m.addedNodes){
      if(n.nodeType!==1)continue;
      if(n.tagName==='IMG')motionImg(n); else n.querySelectorAll('img').forEach(motionImg);
      if(n.matches(ANIM_SEL)){ motionQueue(n); continue; }
      let c=0; n.querySelectorAll(ANIM_SEL).forEach(x=>{ if(c<80&&!(x.parentElement&&x.parentElement.closest(ANIM_SEL)&&n.contains(x.parentElement.closest(ANIM_SEL)))){ c++; motionQueue(x); } });
    }
  });
  ['rows','toolbar','heroActs','chips','heroIcon'].forEach(id=>{ const e=$(id); if(e)mo.observe(e,{childList:true,subtree:true}); });
}
// Restart a one-shot CSS animation class on an element.
function replay(elm,cls){ if(!elm||!MOTION.ok)return; elm.classList.remove(cls); void elm.offsetWidth; elm.classList.add(cls); }

/* ---- list motion: rows leaving / moving (FLIP) and rows changing height ----
   A removed row fades and shrinks out of flow (absolute "ghost", transform/opacity) while
   the rows below glide up from where they were (FLIP: one read before, one after, then
   transform-only animations, interruptible: a glide already running continues from its
   current visual position). Only on-screen elements animate; off-screen ones just go. */
function flipCapture(box){
  if(!MOTION.ok||!box)return null;
  const vh=window.innerHeight, m=new Map();
  for(const c of box.children){ if(c.classList.contains('leaving'))continue;
    const r=c.getBoundingClientRect(); if(!r.height||r.bottom<-120)continue; if(r.top>vh+600)break; m.set(c,r.top); }
  return m;
}
function flipPlay(m,dur){
  if(!m||!m.size)return;
  const vh=window.innerHeight, go=[];
  m.forEach((t0,c)=>{ if(c._flip){ try{ c._flip.cancel(); }catch{} c._flip=null; } });   // layout positions, not mid-glide ones
  m.forEach((t0,c)=>{ if(!c.isConnected||c.classList.contains('leaving'))return; const r=c.getBoundingClientRect(); const dy=t0-r.top;
    if(Math.abs(dy)>1&&r.top<vh+40&&r.bottom+dy>-40)go.push([c,dy]); });
  go.forEach(([c,dy])=>{ try{ const a=c._flip=c.animate([{transform:`translateY(${dy}px)`},{transform:'none'}],{duration:dur||MOTION.dur3,easing:MOTION.easeOut});
    a.onfinish=a.oncancel=()=>{ if(c._flip===a)c._flip=null; }; }catch{} });
}
// Take elements out of `box` with a short collapse; the rest of the list FLIPs into place.
function leaveEls(box,els){
  els=els.filter(e=>e&&e.isConnected);
  if(!els.length)return;
  if(!MOTION.ok||!box||!box.animate){ els.forEach(e=>e.remove()); return; }
  const m=flipCapture(box), vh=window.innerHeight, br=box.getBoundingClientRect(), ghosts=[];
  els.forEach(e=>{ const r=e.getBoundingClientRect();
    if(!r.height||r.bottom<0||r.top>vh)e.remove(); else ghosts.push([e,r]); });   // off-screen: nothing to see
  if(ghosts.length&&getComputedStyle(box).position==='static'){ box.style.position='relative'; box._ghostPos=true; }
  // A leaving playing row keeps its look but stops being "the playing row" for every lookup.
  const bgs=ghosts.map(([e])=>e.classList.contains('playing')?getComputedStyle(e).backgroundColor:'');
  ghosts.forEach(([e,r],k)=>{ e.classList.add('leaving'); [e._flip,e._htw].forEach(a=>{ if(a)try{ a.cancel(); }catch{} });   // r is already the visual spot
    if(bgs[k]){ e.style.background=bgs[k]; e.classList.remove('playing'); }
    Object.assign(e.style,{position:'absolute',top:(r.top-br.top-box.clientTop)+'px',left:(r.left-br.left-box.clientLeft)+'px',width:r.width+'px',height:r.height+'px',margin:'0',pointerEvents:'none'});
    const a=e.animate([{opacity:1,transform:'none'},{opacity:0,transform:'scale(.96)'}],{duration:MOTION.dur2,easing:MOTION.easeIn,fill:'forwards'});
    a.onfinish=a.oncancel=()=>{ e.remove(); if(box._ghostPos&&!box.querySelector(':scope > .leaving')){ box.style.position=''; box._ghostPos=false; } }; });
  flipPlay(m,MOTION.dur3);
}
// Rows whose height changes (the playing row grows its waveform / big-row actions, the
// previous one shrinks back): tween from the measured old height to the new one, like
// the drop-down panel. heightsOf() before the change, tweenHeights() after it.
function heightsOf(els){ if(!MOTION.ok)return null; const vh=window.innerHeight, m=new Map();
  els.forEach(e=>{ if(!e||!e.isConnected)return; const r=e.getBoundingClientRect(); if(r.height&&r.bottom>-40&&r.top<vh+40)m.set(e,r.height); }); return m; }
function tweenHeights(m){
  if(!m||!m.size)return;
  const go=[]; m.forEach((h0,e)=>{ if(!e.isConnected)return; if(e._htw){ try{ e._htw.cancel(); }catch{} } const h1=e.getBoundingClientRect().height; if(Math.abs(h1-h0)>2)go.push([e,h0,h1]); });
  go.forEach(([e,h0,h1])=>{ e.classList.add('htween');
    const a=e._htw=e.animate([{height:h0+'px'},{height:h1+'px'}],{duration:MOTION.dur3,easing:MOTION.easeOut});
    a.onfinish=a.oncancel=()=>{ if(e._htw===a){ e._htw=null; e.classList.remove('htween'); } }; });
}

/* ---------- hide / show filters everywhere ----------
   One switch (hero "Filters" button, or F) collapses every filter bar: the shared
   #toolbar/#chips slots (My Feed tabs + genre cloud, For You, Free Finds, artist…),
   the search filters panel, Following's sort/folder controls and the DJ Sets
   options. Remembered separately for phone and desktop; phones start collapsed. */
const FILT_AREAS='#toolbar > *, #chips > *, #filters.show, .fol-ctl, .fol-folders, .djb .djrow';
const filtKey=()=>PHONE.matches?'filtersHidden_m':'filtersHidden_d';
function filtersHidden(){ let v=null; try{ v=lsGet(filtKey()); }catch{} return v==null?PHONE.matches:v==='1'; }
function applyFilters(){ document.documentElement.classList.toggle('filters-hidden',filtersHidden()); syncFiltBtn(); }
function toggleFilters(){ const h=!filtersHidden(); lsSet(filtKey(),h?'1':'0'); applyFilters(); toast(h?'Filters hidden — tap the sliders icon to show them':'Filters shown'); }
function syncFiltBtn(){
  const b=$('fltBtn'); if(!b)return;
  const has=!!document.querySelector(FILT_AREAS); b.style.display=has?'':'none'; if(!has)return;
  const h=filtersHidden();
  // how many filters are switched on (so a hidden filter never silently narrows the list)
  let n=0; document.querySelectorAll('#toolbar .tchip.on, #chips .tchip.on, .fol-ctl .tchip.on, .fol-folders .tchip.on').forEach(x=>{ if(!/^all\b/i.test((x.textContent||'').trim()))n++; });
  // icon-only: the count rides on the icon as a badge; the words live in the title,
  // the aria-label, the long-press tip and the header's ⓘ legend (data-tip / data-state)
  const state=(h?'Hidden':'Shown')+(n?` — ${n} on`:''), title=(h?'Show':'Hide')+' filters (F)'+(n?` — ${n} on`:'');
  setIfChanged(b,icon('sliders')+(h&&n?`<i class="fltn">${n}</i>`:''),
    {'aria-pressed':!h,title,'aria-label':title,'data-tip':'Filters (F)','data-state':state});
  if(b.classList.contains('on')!==!h)b.classList.toggle('on',!h);
}
// "Listened" switch next to Play all on every discovery list: hides (or shows, grayed)
// tracks you already heard and took no action on — same setting as everywhere else.
function setHideKept(on){
  HIDE_KEPT=on; lsSet('hideKept',on?'1':'0');
  if(view.type==='myfeed'){ renderMyFeedRows(); syncHeardBtn(); return; }
  (Q.list||[]).forEach(t=>{ if(t._row&&t._row.isConnected)applyHeardMark(t,t._row); });
  refreshHeardNote(); syncHeardBtn();
}
function heardMenu(anchor){
  const m=newMenu('Hide from feeds & stations');
  const add=(on,label,sub,fn)=>{ const x=el('button'); x.type='button'; x.innerHTML=`${icon(on?'check':'eye')} <span><b>${label}</b><br><small>${sub}</small></span>`; x.classList.toggle('on',on); x.onclick=e=>{ e.stopPropagation(); closeMenu(); fn(); }; m.appendChild(x); };
  add(HIDE_HEARD,'Listened','Heard, no action taken',()=>{ setHideHeard(!HIDE_HEARD); syncHeardBtn(); toast(HIDE_HEARD?'Listened releases hidden':'Listened releases shown (grayed)'); });
  add(HIDE_KEPT,'Kept','Liked, in a playlist, downloaded, in cart or bought',()=>{ setHideKept(!HIDE_KEPT); toast(HIDE_KEPT?'Kept releases hidden — only new stuff left':'Kept releases shown'); });
  document.body.appendChild(m); placeMenu(m,anchor);
}
function syncHeardBtn(){
  const b=$('heardBtn'); if(!b)return;
  const show=!!view.type&&!KEEP_HEARD.has(view.type)&&!['cart','dig'].includes(view.type)&&!!document.querySelector('#rows .trow');
  b.style.display=show?'':'none'; if(!show)return;
  const hidden=document.querySelectorAll('#rows .trow.gone:not(.playing)').length+(view.type==='myfeed'?(MYFEED._hidden||0):0);
  const what=HIDE_HEARD&&HIDE_KEPT?'Hiding listened & kept releases':HIDE_HEARD?'Hiding listened releases':HIDE_KEPT?'Hiding kept releases':'Showing listened & kept releases';
  const on=HIDE_HEARD||HIDE_KEPT, state=what+(hidden?` (${hidden} hidden)`:''), title=state+' — tap to choose what to hide';
  setIfChanged(b,icon(on?'eyeOff':'eye')+(hidden?`<i class="fltn">${hidden}</i>`:''),
    {title,'aria-pressed':on,'aria-label':'Listened & kept: '+state,'data-tip':'Listened & kept','data-state':state});
  if(b.classList.contains('on')!==on)b.classList.toggle('on',on);
}
// Set a button's markup / attributes only when they differ: rewriting them
// unconditionally is a DOM mutation, which the header watcher reacts to.
function setIfChanged(b,html,attrs){
  if(b._html!==html){ b._html=html; b.innerHTML=html; }
  for(const k in attrs){ const v=String(attrs[k]); if(b.getAttribute(k)!==v)b.setAttribute(k,v); }
}
let _filtRaf=0;
function watchFilters(){
  const b=$('fltBtn'); if(b)b.onclick=toggleFilters;
  const kick=()=>{ if(_filtRaf)return; _filtRaf=requestAnimationFrame(()=>{ _filtRaf=0; syncFiltBtn(); syncHeardBtn(); syncHbar(); hsSyncAll(); }); };
  const hb=$('heardBtn'); if(hb)hb.onclick=e=>{ e.stopPropagation(); heardMenu(e.currentTarget); };
  const hi=$('hdrInfo'); if(hi)bindInfo(hi,'Icons on this page',()=>[
    ['Page actions',[$('playAll'),...document.querySelectorAll('#heroActs > button'),$('heroMore')]],
    ['List controls',[$('fltBtn'),$('heardBtn'),...document.querySelectorAll('#toolbar button')]],
    ['Top bar',document.querySelectorAll('.topbar button')]]);
  // The list (#rows) changes every frame during row animations, waveform paints and
  // chunked rendering; syncing the header on each of those forced a full layout per
  // frame (measured ~170 ms per reject on the phone). List-only changes just settle
  // the counts once things are quiet; header / filter changes still sync at once.
  let _slowT=0;
  const slowKick=()=>{ clearTimeout(_slowT); _slowT=setTimeout(kick,400); };
  const mo=new MutationObserver(ms=>{
    let list=false;
    for(const m of ms){ const t=m.target.nodeType===1?m.target:m.target.parentElement; if(!t)continue;
      if(t.closest('#fltBtn, #heardBtn, #hdrInfo'))continue;            // our own button updates: never re-trigger
      if(t.id==='rows'||t.closest('#rows')){ list=true; continue; }
      kick(); return; }
    if(list)slowKick();
  });
  const c=document.querySelector('.content'); if(c)mo.observe(c,{childList:true,subtree:true});
  const f=$('filters'); if(f)mo.observe(f,{attributes:true,attributeFilter:['class']});
  document.addEventListener('click',e=>{ if(e.target.closest&&e.target.closest('.tchip'))setTimeout(kick,0); },true);
  try{ PHONE.addEventListener('change',()=>{ applyFilters(); layoutHeroActs(); kick(); }); }catch{}
  window.addEventListener('resize',kick,{passive:true});
  // hero actions: lay out synchronously (before paint) whenever a view adds/removes them
  const ha=$('heroActs'), pa=$('playAll');
  const amo=new MutationObserver(layoutHeroActs);
  if(ha)amo.observe(ha,{childList:true}); if(pa)amo.observe(pa,{attributes:true,attributeFilter:['style']});
  const hm=$('heroMore'); if(hm){ hm.innerHTML=icon('ellipsis'); let wasOpen=false;
    hm.addEventListener('pointerdown',()=>{ wasOpen=!!(_menu&&_menu._heroMore); });
    hm.onclick=e=>{ e.stopPropagation(); if(wasOpen){ wasOpen=false; closeMenu(); return; } heroMoreMenu(hm); }; }
  // the subtitle is one line; tap it to read the rest
  const hs=$('heroSub'); if(hs)hs.onclick=()=>{ if(hs.scrollWidth>hs.clientWidth+1||hs.scrollHeight>hs.clientHeight+1||hs.classList.contains('open'))hs.classList.toggle('open'); };
  // edge fades on the horizontal chip scrollers
  document.addEventListener('scroll',e=>{ const t=e.target; if(t&&t.nodeType===1&&t.matches(HS_SEL))hsSync(t); },true);
  applyFilters(); layoutHeroActs();
}
/* ---------- page header: compact action layout ----------
   One slim row: art/icon · title + one-line subtitle · Play all · action icons · ⋯ overflow.
   Views keep calling heroBtn(); its buttons are icon-only (.ico: the label stays in the DOM
   at font-size 0, and becomes aria-label / title / long-press tip / ⓘ legend entry). Only
   a primary text CTA (.cartbuy) keeps its words. Buttons that don't fit get .ovf (hidden)
   and are reached from ⋯, which forwards the tap to the real button (labels shown there).
   Budget in slots (an icon = 1, a text button = 3 on phones / 2 on desktop): phone 4,
   desktop 8, Play all included; when something overflows, ⋯ takes one slot. */
function layoutHeroActs(){
  const ha=$('heroActs'), hm=$('heroMore'), pa=$('playAll'); if(!ha||!hm)return;
  const btns=[...ha.children].filter(b=>b.tagName==='BUTTON'), phone=PHONE.matches;
  btns.forEach(b=>{ b.classList.remove('ovf','icononly'); if(b.classList.contains('ico'))icoLabel(b); });
  const play=pa&&pa.style.display!=='none';
  const cap=(phone?4:8)-(play?1:0), cost=b=>b.classList.contains('ico')?1:(phone?3:2);
  const pri=btns.filter(b=>b.classList.contains('cartbuy')||b.classList.contains('pri'));
  const order=[...pri,...btns.filter(b=>!pri.includes(b))];
  const over=[];
  if(order.reduce((n,b)=>n+cost(b),0)>cap){ let room=cap-1; order.forEach(b=>{ if(!over.length&&cost(b)<=room)room-=cost(b); else over.push(b); }); }
  over.forEach(b=>b.classList.add('ovf'));
  hm.hidden=!over.length;
}
function heroMoreMenu(anchor){
  closeMenu(); const phone=PHONE.matches, m=el('div','menu'+(phone?' sheet':'')+' heromenu'); _menu=m; m._heroMore=true;
  if(phone){ const h=el('div','sheet-h'); h.textContent=($('heroTitle').textContent||'More').trim(); m.appendChild(h); }
  $('heroActs').querySelectorAll(':scope > button.ovf').forEach(b=>{
    const it=el('button'); it.type='button'; it.innerHTML=b.innerHTML; if(b.classList.contains('on'))it.classList.add('on');
    it.disabled=!!b.disabled; it.onclick=e=>{ e.stopPropagation(); closeMenu(); b.click(); }; m.appendChild(it);
    if(b._cartO&&typeof cartPicker==='function'){ const cp=el('button'); cp.type='button'; cp.innerHTML=icon('layers')+' Choose carts…'; cp.onclick=e=>{ e.stopPropagation(); closeMenu(); cartPicker(b,b._cartO); }; m.appendChild(cp); }
  });
  document.body.appendChild(m);
  if(!phone){ const r=anchor.getBoundingClientRect(); m.style.top=Math.round(r.bottom+6)+'px'; m.style.left=Math.round(Math.max(8,Math.min(r.right-m.offsetWidth,window.innerWidth-m.offsetWidth-8)))+'px'; }
}
// The chip row hides itself when it has nothing to show (no filters, no listened switch).
// The header's ⓘ (#hdrInfo) sits at the end of this row; when the row is empty it moves
// to the end of the hero actions instead (if those have icons), else it hides.
function syncHbar(){
  const h=$('hbar'); if(!h)return;
  const vis=id=>{ const x=$(id); return !!x&&x.style.display!=='none'; };
  const has=vis('fltBtn')||vis('heardBtn')||!!(($('toolbar')||{}).children||[]).length;
  const inf=$('hdrInfo'), ha=document.querySelector('.heroacts');
  if(inf){
    const heroIco=!!ha&&([...ha.querySelectorAll('#heroActs > .ico:not(.ovf)')].length>0||vis('playAll'));
    const host=has?h:heroIco?ha:null;
    if(host&&(inf.parentElement!==host||host.lastElementChild!==inf))host.appendChild(inf);
    if(inf.hidden!==!host)inf.hidden=!host;
  }
  if(h.hidden!==!has)h.hidden=!has;
}
/* ---------- icon-only controls: labels on demand ----------
   Icon-only buttons carry their words in aria-label + title (desktop hover). On touch,
   a long-press (~450 ms) shows a small tip with the label instead of acting, and every
   group of icons has an ⓘ (infoBtn / bindInfo) that opens a legend: each visible icon
   with its label and current state (data-tip / data-state); tapping an entry acts. */
function icoLabel(b){ const t=(b.textContent||'').trim().replace(/\s+/g,' '); if(!t)return; if(!b.getAttribute('aria-label'))b.setAttribute('aria-label',t); if(!b.title)b.title=t; }
function icoText(b){ return (b.dataset.tip||b.getAttribute('aria-label')||b.title||b.textContent||'').trim().replace(/\s+/g,' '); }
function isIcoOnly(b){ if(!b||b.tagName!=='BUTTON'||b.classList.contains('infobtn'))return false; if(b.classList.contains('ico'))return true;
  return !!b.querySelector('svg.ic')&&!/[^\d\s]/.test(b.innerText||''); }   // an icon, at most a count badge
function isShown(b){ return !!b&&!b.hidden&&b.getClientRects().length>0&&getComputedStyle(b).visibility!=='hidden'; }
// groups: [[heading, [buttons…]], …] — only the visible icon-only ones are listed
function icoLegend(anchor,title,groups){
  closeMenu(); const phone=PHONE.matches, m=el('div','menu legend'+(phone?' sheet':'')); _menu=m; m._legend=anchor;
  m.setAttribute('role','dialog'); m.setAttribute('aria-label',title);
  const h=el('div','legend-h'); h.textContent=title; m.appendChild(h);
  const seen=new Set(); let n=0;
  const live=groups.map(([hd,list])=>[hd,[...list].filter(b=>b&&!seen.has(b)&&b!==anchor&&isIcoOnly(b)&&isShown(b)&&(seen.add(b),true))]).filter(g=>g[1].length);
  live.forEach(([hd,items])=>{
    if(hd&&live.length>1){ const s=el('div','menuhdr'); s.textContent=hd; m.appendChild(s); }
    items.forEach(b=>{ const on=b.classList.contains('on')||b.getAttribute('aria-pressed')==='true';
      const it=el('button','lg-it'+(on?' on':'')); it.type='button'; it.disabled=!!b.disabled;
      const ic=b.querySelector('svg.ic'), st=b.dataset.state||(on?'On':b.classList.contains('ico')&&b.hasAttribute('aria-pressed')?'Off':'');
      it.innerHTML=`<span class="lg-ic${b.classList.contains('play-all')?' acc':''}">${ic?ic.outerHTML:''}</span><span class="lg-t"><b>${esc(icoText(b))}</b>${st?`<small>${esc(st)}</small>`:''}</span>`;
      it.onclick=e=>{ e.stopPropagation(); closeMenu(); b.click(); }; m.appendChild(it); n++; }); });
  if(!n){ const e=el('div','legend-empty'); e.textContent='Nothing here right now.'; m.appendChild(e); }
  document.body.appendChild(m);
  if(!phone){ const r=anchor.getBoundingClientRect(), H=m.offsetHeight, W=m.offsetWidth;
    m.style.top=Math.round(r.bottom+6+H>window.innerHeight-8?Math.max(8,r.top-H-6):r.bottom+6)+'px';
    m.style.left=Math.round(Math.max(8,Math.min(r.right-W,window.innerWidth-W-8)))+'px'; }
  return m;
}
function bindInfo(b,title,groupsFn){
  b.classList.add('infobtn'); if(!b.innerHTML)b.innerHTML=icon('info');
  const t=b.getAttribute('aria-label')||'What do these icons mean?'; b.setAttribute('aria-label',t); if(!b.title)b.title=t; b.setAttribute('aria-haspopup','dialog');
  let was=false;
  b.addEventListener('pointerdown',()=>{ was=!!(_menu&&_menu._legend===b); });
  b.onclick=e=>{ e.stopPropagation(); if(was||(_menu&&_menu._legend===b)){ was=false; closeMenu(); return; } icoLegend(b,title,groupsFn()); };
  return b;
}
function infoBtn(title,groupsFn,cls){ const b=el('button','iconbtn'+(cls?' '+cls:'')); b.type='button'; return bindInfo(b,title,groupsFn); }
(function longPressTips(){
  const LONG_PRESS_MS=450;   // hold this long (moving < 10px) to see an icon's label
  let tm=0, tgt=null, x0=0, y0=0, shownFor=null, eatUntil=0, hideT=0, tip=null;
  const skip=b=>!!b._cartO||b.hasAttribute('data-nolp')||!!b.closest('.menu');
  const hide=()=>{ clearTimeout(hideT); if(tip)tip.classList.remove('on'); };
  const show=b=>{ const t=icoText(b); if(!t||!b.isConnected)return;
    if(!tip){ tip=el('div','lptip'); tip.setAttribute('role','tooltip'); document.body.appendChild(tip); }
    const st=b.dataset.state; tip.innerHTML=esc(t)+(st?`<small>${esc(st)}</small>`:'');
    tip.style.left='0px'; tip.style.top='0px'; tip.classList.add('on');
    const r=b.getBoundingClientRect(), W=tip.offsetWidth, H=tip.offsetHeight;
    const top=r.top-H-10>=8?r.top-H-10:r.bottom+10;
    tip.style.left=Math.round(Math.max(8,Math.min(r.left+r.width/2-W/2,window.innerWidth-W-8)))+'px'; tip.style.top=Math.round(top)+'px';
    shownFor=b; try{ haptic(); }catch{} };
  const cancel=()=>{ clearTimeout(tm); tgt=null; };
  document.addEventListener('pointerdown',e=>{ hide(); if(e.pointerType==='mouse')return;
    const b=e.target.closest&&e.target.closest('button'); if(!b||skip(b)||!isIcoOnly(b))return;
    tgt=b; x0=e.clientX; y0=e.clientY; shownFor=null; clearTimeout(tm); tm=setTimeout(()=>{ if(tgt===b)show(b); },LONG_PRESS_MS); },{capture:true,passive:true});
  document.addEventListener('pointermove',e=>{ if(tgt&&Math.hypot(e.clientX-x0,e.clientY-y0)>10)cancel(); },{capture:true,passive:true});
  document.addEventListener('pointerup',()=>{ cancel(); if(shownFor){ eatUntil=Date.now()+450; shownFor=null; clearTimeout(hideT); hideT=setTimeout(hide,1600); } },{capture:true,passive:true});
  document.addEventListener('pointercancel',()=>{ cancel(); if(shownFor){ shownFor=null; clearTimeout(hideT); hideT=setTimeout(hide,1600); } },true);
  document.addEventListener('scroll',()=>{ cancel(); hide(); },{capture:true,passive:true});
  // the long-press showed the tip: the release must not also press the button
  window.addEventListener('click',e=>{ if(eatUntil&&Date.now()<eatUntil){ eatUntil=0; e.preventDefault(); e.stopImmediatePropagation(); } },true);
  document.addEventListener('contextmenu',e=>{ if(tgt||shownFor){ e.preventDefault(); } },true);
})();
const HS_SEL='.hbar, .chips > .tchips, .chips > .ffpacks, #genPick';
function hsSync(x){ const max=x.scrollWidth-x.clientWidth; x.classList.toggle('fl',max>1&&x.scrollLeft>2); x.classList.toggle('fr',max>1&&x.scrollLeft<max-2); }
function hsSyncAll(){ document.querySelectorAll(HS_SEL).forEach(hsSync); }
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',watchFilters); else watchFilters();
setTimeout(()=>{ try{ setupMiniPlayer(); }catch(e){ console.warn('mini player',e); } },0);

/* ---------- views ---------- */
let _heroLast='';
function setHero(iconName,title,sub,art,opts){
  opts=opts||{};
  view.title=title;
  const big=$('heroIcon');
  if(art){ big.innerHTML=`<img class="bigart" src="${esc(art)}" data-ph="${esc(title||'?')}" alt="">`; big.classList.add('art'); }
  else { big.innerHTML=icon(iconName); big.classList.remove('art'); }
  big.classList.toggle('round',!!opts.round);
  $('heroKicker').textContent=opts.kicker||'';
  if(title!==_heroLast){ _heroLast=title; replay(document.querySelector('.herotxt'),'heroin'); replay(big,'heroin'); }   // new view: hero slides in
  else if(($('heroSub').textContent||'')!==(sub||'')) replay($('heroSub'),'fadein');   // same view, new numbers
  $('heroTitle').textContent=title;$('heroTitle').title=title||'';$('heroSub').textContent=sub||'';$('heroSub').classList.remove('open');$('chips').innerHTML='';
  $('toolbar').innerHTML=''; $('heroActs').innerHTML='';
}
// Small helpers for hero action buttons and the toolbar.
// Hero actions are icon-only (.ico) except a primary text CTA (cls 'cartbuy' or 'txt').
function heroBtn(html,fn,cls){ const b=el('button','btn'+(cls?' '+cls:'')); b.type='button'; b.innerHTML=html; b.onclick=fn;
  if(!/\b(cartbuy|txt)\b/.test(cls||''))b.classList.add('ico');
  $('heroActs').appendChild(b); if(b.classList.contains('ico'))icoLabel(b); return b; }
function activeNav(id){document.querySelectorAll('.navitem').forEach(n=>{ const on=n.id===id||n.dataset.k===id; n.classList.toggle('active',on); if(on)n.setAttribute('aria-current','page'); else n.removeAttribute('aria-current'); });}

const HIST=[];
function snapshot(){
  const big=$('heroIcon');
  const an=document.querySelector('.navitem.active');
  const s={type:view.type,cfg:view.cfg,reopen:view.reopen,refresh:view.refresh,html:big.innerHTML,cls:big.className,title:$('heroTitle').textContent,sub:$('heroSub').textContent,kicker:$('heroKicker').textContent,
    nav:an?(an.id||an.dataset.k||''):'',filt:$('filters').classList.contains('show'),list:view.reopen?null:Q.list.slice(),scroll:mainEl().scrollTop};   // reopen views rebuild their own list
  const restoreScroll=()=>{ const m=mainEl(); if(!m)return; if(s.scroll&&m.scrollHeight-m.clientHeight<s.scroll)flushRowStream(); m.scrollTop=s.scroll; };   // rows still streaming in: render them first so the position exists
  const restore=()=>{ NAV_SEQ++; view.type=s.type; view.cfg=s.cfg; view.reopen=s.reopen; view.refresh=s.refresh; const b=$('heroIcon'); b.innerHTML=s.html; b.className=s.cls; $('heroTitle').textContent=s.title; $('heroSub').textContent=s.sub; $('chips').innerHTML='';
    // Views that render custom layouts (not plain rows from Q.list) rebuild themselves.
    // Restore the scroll position once they've rendered (synchronously for cached data,
    // else when their load settles — unless another view took over meanwhile).
    if(s.reopen){ const p=s.reopen(), seq=NAV_SEQ; requestAnimationFrame(restoreScroll);
      Promise.resolve(p).then(()=>{ if(seq===NAV_SEQ&&view.type===s.type)requestAnimationFrame(restoreScroll); },()=>{}); return; }
    // Plain row views: drop the newer view's toolbar / hero buttons and restore the rest.
    $('toolbar').innerHTML=''; $('heroActs').innerHTML=''; $('heroKicker').textContent=s.kicker||'';
    $('filters').classList.toggle('show',!!s.filt); activeNav(s.nav);
    Q.list=s.list; renderRows({scroll:s.scroll});
    requestAnimationFrame(restoreScroll); };
  restore.list=s.list;
  return restore;
}
// Tracks remember their rendered row (t._row). Lists kept for Back would otherwise pin
// every detached row — and its whole DOM subtree — of up to 30 earlier views.
function dropDetachedRows(list){ if(list)for(const t of list){ if(t&&t._row&&!t._row.isConnected)t._row=null; } }
const mainEl=()=>document.querySelector('.main');
// Re-opening the view you're already on (tapping its nav item again) refreshes it
// without stacking a Back entry that would just return to the same screen.
const SINGLE_VIEWS=new Set(['myfeed','smartfeed','liked','history','listened','cart','following','fanfeed','djset','freefinds','dig','search']);
/* View transitions: the main pane cross-fades and slides (forward: up, Back: down) with
   the View Transitions API where the WebView has it; elsewhere the new content rises in
   (.viewin). The update callback is synchronous — views paint their skeleton at once and
   load in the background, so a transition never waits on the network. */
let _vtBusy=null;
function viewSwap(update,dir){
  if(!MOTION.ok||LIFE.hidden){ update(); return; }
  const root=document.documentElement;
  if(document.startViewTransition){
    root.dataset.navdir=dir||'fwd';
    try{ if(_vtBusy)_vtBusy.skipTransition(); }catch{}
    let ran=false; const run=()=>{ if(ran)return; ran=true; update(); };
    try{ const vt=_vtBusy=document.startViewTransition(run);
      vt.finished.finally(()=>{ if(_vtBusy===vt)_vtBusy=null; delete root.dataset.navdir; });
      vt.updateCallbackDone.catch(()=>{}); vt.ready.catch(()=>{}); return; }
    catch{ run(); return; }
  }
  update(); const c=document.querySelector('.content'); if(c){ c.dataset.navdir=dir||'fwd'; replay(c,'viewin'); }
}
function navTo(fn){ viewSwap(()=>{ NAV_SEQ++; const from=view.type; let pushed=false;
  HIST.forEach(r=>dropDetachedRows(r.list)); dropDetachedRows(PQ.list);
  if(view.type){ HIST.push(snapshot()); pushed=true; if(HIST.length>30)HIST.shift(); }
  view.reopen=null; view.refresh=null;
  { const m=mainEl(); if(m)m.scrollTop=0; }   // a new view starts at the top, not where the last one was scrolled to
  fn();
  if(pushed&&from===view.type&&SINGLE_VIEWS.has(from))HIST.pop();
  updateBack(); },'fwd'); }
function back(){ if(!HIST.length)return; viewSwap(()=>{ const r=HIST.pop(); if(r)r(); updateBack(); },'back'); }
// Hide / show the left panel (B). Remembered across launches.
function toggleSidebar(hide,quiet){
  const app=document.querySelector('.app'); if(!app)return;
  if(PHONE.matches){ setDrawer(hide==null?!app.classList.contains('side-open'):(quiet?false:!hide)); return; }   // phones: slide-in drawer, desktop preference untouched
  hide=hide==null?!app.classList.contains('side-hidden'):!!hide;
  app.classList.toggle('side-hidden',hide);
  const side=$('sidePanel'); if(side){ side.inert=hide; side.setAttribute('aria-hidden',String(hide)); }
  const b=$('sideBtn'); if(b){ b.setAttribute('aria-pressed',String(hide)); b.title=(hide?'Show':'Hide')+' sidebar (B)'; b.setAttribute('aria-label',(hide?'Show':'Hide')+' sidebar'); }
  lsSet('sideHidden',hide?'1':'0');
  if(!quiet)setTimeout(()=>{ if(WAVE.on)drawWave(); },400);   // the seek bar width changed
}
function updateBack(){ const b=$('backBtn'); if(b) b.style.display=HIST.length?'':'none'; }

async function playStation(st){
  view.type='station';const _seq=++NAV_SEQ;view.cfg={tags:st.tags,slice:st.slice,page:0,preferFresh:true};
  setHero('radio',st.name,(freeOnly()?'Free & name-your-price':'All releases')+' · #'+(st.tags||[]).join(' + #'),null,{kicker:'Station'});
  activeNav('st-'+st.name); $('filters').classList.remove('show');
  await loadStationInto(view.cfg,_seq,'Nothing found. Try another station.',()=>playStation(st));
}
async function surprise(){
  const tags=[SURPRISE[Math.floor(Math.random()*SURPRISE.length)]];
  view.type='surprise';const _seq=++NAV_SEQ;view.cfg={tags,slice:Math.random()<.5?'new':'top',page:0};
  setHero('dice','Surprise me',`#${tags[0]} · ${freeOnly()?'free only':'all releases'}`,null,{kicker:'Discover'});
  activeNav('navSurprise');$('filters').classList.remove('show');
  loadingBox($('rows'),'Digging…');
  let tracks;
  try{ tracks=await fetchTracks(view.cfg,true); }
  catch(e){ if(_seq===NAV_SEQ)errorBox($('rows'),'Couldn’t dig anything up: '+errMsg(e),surprise); return; }
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(!tracks.length&&view.cfg.retryErr){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Couldn’t dig anything up: '+view.cfg.retryErr,surprise); return; }
  Q.list=tracks;renderRows();
  if(tracks.length)play(0); else stateBox($('rows'),`Nothing turned up for #${esc(tags[0])}. `+'Try again for another genre.',surprise);
}
/* ---------- Free Finds: free / name-your-price dance music (app/freefinds.py) ----------
   UI state persists per viewer; each load snapshots it into view.cfg so "Load more"
   and queue auto-extension keep paging the SAME pool even if the controls change. */
const FF_SLICES=[['top','Top'],['new','New'],['rand','Random']];
const FF={packs:null, pack:lsGet('ff_pack')||'dance-all', slice:lsGet('ff_slice')||'top',
  deep:lsGet('ff_deep')==='1', bucket:'curated', surprise:false, last:null};
if(!FF_SLICES.some(([k])=>k===FF.slice))FF.slice='top';
function ffUrl(cfg){
  const p=new URLSearchParams({pack:cfg.pack,slice:cfg.slice,bucket:cfg.bucket,max:String(cfg.max||FF_PAGE),cursor:String(cfg.cursor||0)});
  if(cfg.deep)p.set('deep','1'); if(cfg.surprise)p.set('mode','surprise');
  if(cfg.sess)p.set('sess',cfg.sess);   // one visit: a new one skips what you've already seen
  if(cfg.opening)p.set('open','1');     // opening a visit: these calls share one request allowance
  p.set('hide_heard','1');   // Free Finds never offers a release you've already listened to
  return '/api/freefinds?'+p;
}
const ffTracks=d=>((d&&d.results)||[]).map(trackFromRelease).filter(t=>t.stream);
async function ffLoadPacks(){
  if(FF.packs)return FF.packs;
  try{ const d=await jget('/api/freefinds?packs=1'); FF.packs=Array.isArray(d.packs)?d.packs:[]; }
  catch{ FF.packs=null; return []; }   // retried on the next open
  ffSetSel(ffSel());   // drop ids the server no longer knows, canonical order
  return FF.packs;
}
// Free Finds genre packs are multi-select: FF.pack is 'dance-all' or a comma list of
// pack ids (the server serves the union of their lanes from one pool).
function ffSel(){ return FF.pack==='dance-all'?[]:String(FF.pack||'').split(',').filter(x=>x&&x!=='dance-all'); }
function ffSetSel(ids){
  const all=(FF.packs||[]).map(p=>p&&p.id).filter(x=>x&&x!=='dance-all');
  if(all.length)ids=all.filter(x=>ids.includes(x));   // same order as the server's pool key
  FF.pack=!ids.length||(all.length&&ids.length===all.length)?'dance-all':ids.join(',');
  lsSet('ff_pack',FF.pack);
}
const ffPackLabel=()=>{ const ids=ffSel(); if(!ids.length)return 'All dance';
  const lab=id=>{ const p=(FF.packs||[]).find(x=>x&&x.id===id); return p?p.label:id; };
  return ids.length<=2?ids.map(lab).join(' + '):`${lab(ids[0])} + ${ids.length-1} more`; };
let _ffPackT=0;
// Fetch the next page for a Free Finds cfg; returns the tracks not already in `have`.
// One request per page: a second caller (scroll auto-load, the play queue extending)
// while a page is in flight waits for that same request instead of firing a duplicate
// — duplicates queue up behind each other on the server and double the wait.
async function ffMore(cfg,have){
  const u=ffUrl(cfg);
  if(cfg._inflight&&cfg._inflightUrl===u){ await cfg._inflight.catch(()=>{}); const seen=new Set((have||[]).map(t=>t.releaseUrl)); return ffTracks(FF.last).filter(t=>!seen.has(t.releaseUrl)); }
  cfg._inflightUrl=u; cfg._inflight=jget(u);
  let d; try{ d=await cfg._inflight; } finally{ if(cfg._inflightUrl===u){ cfg._inflight=null; cfg._inflightUrl=null; } }
  if(cfg.max&&cfg.max<FF_PAGE)cfg.max=FF_PAGE;   // a small first page (fast first rows), then full pages
  // The cursor points right after what was served: a short (even empty) page keeps it
  // in place and the next call digs further back in time. Only `exhausted` ends it.
  const c=parseInt(d&&d.cursor); cfg.cursor=Number.isFinite(c)?c:((cfg.cursor||0)+60);
  if(d&&(d.exhausted||d.more===false))cfg.exhausted=true;
  cfg.back=!!(d&&d.back_in_time);
  cfg.limited=!!(d&&(d.limited||d.throttled));   // a request cap stopped the dig: the user digs on
  FF.last=d;
  const seen=new Set((have||[]).map(t=>t.releaseUrl));
  return ffTracks(d).filter(t=>!seen.has(t.releaseUrl));
}
// Rows the list will actually show (listened / kept / excluded ones are hidden client-side).
const ffVisible=ts=>ts.filter(t=>!isExcludedT(t)&&!(hidesHeard('freefinds')&&isPassed(t))&&!(hidesKept('freefinds')&&hasAction(t))).length;
// Fetch (bounded) until there are `want` visible new rows, the pool is exhausted, or
// the server says a request cap cut the dig short (`limited`) — then the list shows
// what's there plus a "Dig deeper" button instead of auto-looping. Each server call
// makes at most ~12 (first page of a visit) / ~6 (later) discover requests, so
// opening Free Finds costs <= 2 calls (was up to 10 x ~20 requests).
// onDig(cfg) runs before each extra fetch.
const FF_FILL_TRIES=2;   // opening: the small first page, then one full page
const FF_PAGE=20;   // small pages: each one comes back quickly and is shown as it lands
async function ffFill(cfg,have,want,onDig,onPage,tries){
  const out=[];
  for(let i=0;i<(tries||FF_FILL_TRIES);i++){
    if(i&&onDig&&onDig(cfg)===false)break;   // the view changed meanwhile
    const fresh=await ffMore(cfg,[...(have||[]),...out]);
    out.push(...fresh);
    if(onPage&&fresh.length&&onPage(fresh)===false)break;   // show each page as it arrives
    if(cfg.exhausted||cfg.limited||ffVisible(out)>=want)break;
  }
  return out;
}
// Subtle trailing hint while extra pages are fetched for a list that already has rows.
function ffDigHint(cfg){
  const box=$('rows'); if(!box||view.type!=='freefinds')return;
  let n=box.querySelector('.ffdig'); if(!cfg){ if(n)n.remove(); return; }
  if(!n){ n=el('div','endnote ffdig'); n.setAttribute('role','status'); box.insertBefore(n,box.querySelector('.more')); }
  n.textContent=cfg.back?'Going further back in time…':'Digging deeper…';
}
function ffStatsHTML(d){
  if(!d)return '';
  const st=d.stats||{}, rate=typeof st.free_rate==='number'?Math.round(st.free_rate*100)+'%':'—';
  const tip=`${st.requests||0} discover requests (${st.requests_this_call||0} for this page) · ${st.results||0} results scanned · ${st.free_hits||0} free · ${st.ms||0} ms`;
  return `<span class="ffstats" title="${esc(tip)}">pool <b>${esc(d.pool_size||0)}</b> · <b>${esc(rate)}</b> free hit rate${d.exhausted?' · exhausted':d.back_in_time?' · digging back in time':''}</span>`;
}
function ffToolbar(){
  const tb=$('toolbar'); tb.innerHTML='';
  const bar=el('div','ffbar'), r1=el('div','ffrow'), r2=el('div','ffpacks');
  // curated vs mass uploads
  const d=FF.last, seg=el('div','seg'); seg.setAttribute('role','group'); seg.setAttribute('aria-label','Which releases');
  [['curated','Curated',d&&d.curated_count],['mass_upload','Mass uploads',d&&d.mass_upload_count]].forEach(([k,l,n])=>{
    const b=el('button'); b.type='button'; b.innerHTML=(k==='mass_upload'?icon('layers'):icon('check'))+esc(l)+(n!=null?` <span class="n">${esc(n)}</span>`:'');
    b.title=k==='mass_upload'?'Releases from accounts that look like spam / mass uploaders (many releases a month, generic titles, sample packs…)':'Hand-ranked free releases, mass uploads filtered out';
    b.classList.toggle('on',FF.bucket===k); b.setAttribute('aria-pressed',String(FF.bucket===k));
    b.onclick=()=>{ if(FF.bucket===k)return; FF.bucket=k; openFreeFinds(); }; seg.appendChild(b); });
  r1.appendChild(seg);
  // sort
  const so=el('div','seg'); so.setAttribute('role','group'); so.setAttribute('aria-label','Sort');
  const SLICE_IC={top:'star',new:'clock',rand:'shuffle'};
  FF_SLICES.forEach(([k,l])=>{ const b=el('button','ico'); b.type='button'; const on=!FF.surprise&&FF.slice===k;
    b.innerHTML=icon(SLICE_IC[k]||'sliders'); b.setAttribute('aria-label','Sort: '+l); b.title='Sort: '+l; b.dataset.tip='Sort: '+l; b.dataset.state=on?'Current sort':'Tap to sort this way';
    b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on));
    b.onclick=()=>{ FF.slice=k; FF.surprise=false; lsSet('ff_slice',k); openFreeFinds(); }; so.appendChild(b); });
  r1.appendChild(so);
  // icon-only chips: the name is the aria-label / tip / ⓘ legend entry, the title adds the detail
  const mk=(ic,lbl,on,title,fn)=>{ const b=el('button','tchip ico'+(on?' on':'')); b.type='button'; b.innerHTML=icon(ic); b.title=lbl+' — '+title; b.setAttribute('aria-label',lbl); b.dataset.tip=lbl; b.setAttribute('aria-pressed',String(!!on)); b.onclick=fn; r1.appendChild(b); return b; };
  mk('dice','Surprise me',FF.surprise,'a fresh random pool from shuffled genre lanes',()=>{ FF.surprise=true; openFreeFinds(); });
  mk('radio','Deep scan',FF.deep,'also scan plain genre tags (no free co-tag) to catch name-your-price releases nobody tagged as free. Slower.',
    ()=>{ FF.deep=!FF.deep; lsSet('ff_deep',FF.deep?'1':'0'); openFreeFinds(); });
  r1.insertAdjacentHTML('beforeend',ffStatsHTML(d));
  bar.appendChild(r1);
  // genre packs
  // multi-select: tap toggles a pack, "All dance" clears; the list reloads once the taps settle
  const packs=FF.packs||[{id:'dance-all',label:'All dance',tags:[]}];
  const syncPacks=()=>{ const sel=ffSel(); r2.querySelectorAll('.tchip').forEach(b=>{ const on=b.dataset.p==='dance-all'?!sel.length:sel.includes(b.dataset.p); b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); }); };
  packs.forEach(p=>{ if(!p||typeof p.id!=='string')return;
    const b=el('button','tchip'); b.type='button'; b.dataset.p=p.id; b.textContent=p.label||p.id;
    if(Array.isArray(p.tags)&&p.tags.length)b.title='#'+p.tags.slice(0,14).join(' #')+(p.tags.length>14?' …':'');
    b.onclick=()=>{ const sel=ffSel(), was=FF.pack;
      if(p.id==='dance-all'){ if(!sel.length)return; ffSetSel([]); }
      else ffSetSel(sel.includes(p.id)?sel.filter(x=>x!==p.id):[...sel,p.id]);
      if(FF.pack===was)return;
      syncPacks(); const hs=$('heroSub'); if(hs&&view.type==='freefinds')hs.textContent=hs.textContent.replace(/^[^·]*·/,ffPackLabel()+' ·');
      clearTimeout(_ffPackT); _ffPackT=setTimeout(()=>{ if(view.type==='freefinds')openFreeFinds(); },650); };
    r2.appendChild(b); });
  syncPacks();
  r2.setAttribute('role','group'); r2.setAttribute('aria-label','Genre packs (pick any)');
  // genre packs get their own line under the header's chip row (#chips)
  const gl=$('chips'); gl.innerHTML=''; gl.appendChild(r2);
  if(FF.bucket==='mass_upload'){ const n=el('div','ffnote'); n.innerHTML=icon('info')+'Suspected mass uploads: kept out of the main list, not deleted. Hover a row’s reason to see why it was flagged.'; gl.appendChild(n); }
  tb.appendChild(bar);
}
async function openFreeFinds(keepVisit){
  view.type='freefinds'; const _seq=++NAV_SEQ;
  // A visit = one fresh look at Free Finds (launch, nav, refresh, new pack): the server
  // then serves releases you haven't seen yet. Back keeps the visit (same list again).
  const sess=keepVisit&&FF.sess?FF.sess:(FF.sess=Date.now().toString(36)+Math.random().toString(36).slice(2,8));
  view.cfg={pack:FF.pack,slice:FF.slice,deep:FF.deep,bucket:FF.bucket,surprise:FF.surprise,cursor:0,exhausted:false,sess,max:8,opening:true};
  view.reopen=()=>openFreeFinds(true); view.refresh=()=>openFreeFinds();
  activeNav('navFreeFinds'); $('filters').classList.remove('show');
  const sub=()=>`${ffPackLabel()} · ${FF.surprise?'surprise pool':FF_SLICES.find(([k])=>k===FF.slice)[1].toLowerCase()} · free downloads & name-your-price`;
  setHero('gift','Free Finds',sub(),null,{kicker:'Discover'});
  heroBtn(icon('download')+' Download all',()=>downloadAll(Q.list));
  FF.last=FF.last&&FF.last.pack===FF.pack?FF.last:null;
  ffToolbar();
  if(!FF.packs)ffLoadPacks().then(()=>{ if(_seq===NAV_SEQ){ ffToolbar(); $('heroSub').textContent=sub(); } });
  Q.list=[]; $('playAll').style.display='none';
  loadingBox($('rows'),FF.surprise?'Shuffling the crates…':'Digging up free music… (the first scan of a pack takes a few seconds)');
  let tracks;
  // A page whose rows are mostly listened / kept: fetch more (bounded) before showing it.
  const dig=c=>{ if(_seq!==NAV_SEQ)return false; loadingBox($('rows'),c.back?'Going further back in time…':'Digging deeper for releases you haven’t heard…'); };
  let shown=false;
  const onPage=fresh=>{ if(_seq!==NAV_SEQ)return false;
    if(!shown){ if(!ffVisible(fresh))return; shown=true; Q.list=[...fresh]; renderRows(); ffToolbar(); return; }
    const at=Q.list.length; Q.list.push(...fresh); appendRows(fresh,at); };   // later pages slide in under the first
  const cfg0=view.cfg;
  try{ tracks=await ffFill(cfg0,[],12,c=>{ if(_seq!==NAV_SEQ)return false; if(shown)ffDigHint(c); else dig(c); },onPage); }
  catch(e){ cfg0.opening=false; if(_seq===NAV_SEQ){ errorBox($('rows'),'Couldn’t dig up free music: '+errMsg(e),openFreeFinds); } return; }
  cfg0.opening=false;   // later pages: Load more / Dig deeper (each its own small allowance)
  if(_seq!==NAV_SEQ)return;
  ffDigHint(null); ffToolbar();
  if(!shown){ Q.list=tracks; renderRows(); }
  if(!tracks.length&&!view.cfg.exhausted){   // nothing yet, but older releases exist: keep digging
    const cfg=view.cfg, more=async()=>{ if(view.cfg!==cfg)return; loadingBox($('rows'),'Going further back in time…');
      try{ const t=await ffFill(cfg,[],12,()=>view.cfg===cfg?void loadingBox($('rows'),'Going further back in time…'):false,null,1); if(view.cfg!==cfg)return;
        Q.list=t; renderRows(); if(!t.length&&!cfg.exhausted)stateBox($('rows'),'Nothing new yet — older releases you haven’t heard may be further back in time.',more,'clock','Dig deeper'); }
      catch(e){ if(view.cfg===cfg)errorBox($('rows'),'Couldn’t dig up free music: '+errMsg(e),more); } };
    stateBox($('rows'),'Nothing new yet — older releases you haven’t heard may be further back in time.',more,'clock','Dig deeper');
  } else if(!tracks.length){
    const mass=FF.bucket==='mass_upload';
    const heardAll=!mass&&FF.last&&(FF.last.pool_size||0)>0;   // the pool has releases — you've heard them all
    stateBox($('rows'),mass?'No suspected mass uploads in this pool.'
      :heardAll?`You’ve heard everything free in <b>${esc(ffPackLabel())}</b> for now.${FF.deep?' Try another pack.':' Try <b>Deep scan</b> or another pack.'}`
      :`No free releases turned up for <b>${esc(ffPackLabel())}</b> yet.${FF.deep?'':' Try <b>Deep scan</b> or another pack.'}`,mass?null:openFreeFinds,mass?'layers':'gift');
  }
}
async function runSearch(){
  const cfg={tags:$('fTags').value.split(',').map(s=>s.trim()).filter(Boolean),slice:$('fSlice').value,
    loc:$('fLoc').value.split(',').map(s=>s.trim().toLowerCase()).filter(Boolean),
    years:parseYears(FYEARS.join(',')),minT:parseInt($('fMinT').value),
    max:$('fMax').value,hasPrev:$('fPrev').checked,shuffle:$('fShuffle').checked,
    geoname:parseInt($('fGeo')&&$('fGeo').value)||0,
    freeOnly:freeOnly(),page:0,anyTags:true};   // several genres = any of them (union)
  cfg.smart=cfg.freeOnly;
  view.type='search';const _seq=++NAV_SEQ;view.cfg=cfg;
  const scope=cfg.freeOnly?'free only · smart co-tag search':'all releases';
  setHero('search',cfg.tags.length?cfg.tags.map(t=>'#'+t).join(' + '):'Search',`${cfg.tags.length>1?'Any of these genres':'Filtered'} · ${scope}`);
  syncGenPick();
  activeNav('navSearch');
  loadingBox($('rows'),'Searching…');
  let tracks;
  try{ tracks=await fetchTracks(cfg,cfg.shuffle); }
  catch(e){ if(_seq===NAV_SEQ){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Search failed: '+errMsg(e),runSearch); } return; }
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(!tracks.length&&cfg.retryErr){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Search was interrupted: '+cfg.retryErr,()=>retrySearch(cfg)); return; }
  Q.list=tracks;renderRows();
  if(!tracks.length)stateBox($('rows'),'No tracks match. Loosen filters.');
}
// Retry an interrupted search from the cursor the server handed back (same filters).
async function retrySearch(cfg){
  if(view.cfg!==cfg)return; const _seq=++NAV_SEQ;
  loadingBox($('rows'),'Searching…');
  let tracks; try{ tracks=await fetchTracks(cfg,cfg.shuffle); }
  catch(e){ if(_seq===NAV_SEQ)errorBox($('rows'),'Search failed: '+errMsg(e),()=>retrySearch(cfg)); return; }
  if(_seq!==NAV_SEQ)return;
  if(!tracks.length&&cfg.retryErr){ errorBox($('rows'),'Search was interrupted: '+cfg.retryErr,()=>retrySearch(cfg)); return; }
  Q.list=tracks; renderRows();
  if(!tracks.length)stateBox($('rows'),'No tracks match. Loosen filters.');
}
function parseYears(s){return (s||'').split(',').map(t=>t.trim()).filter(Boolean).map(t=>{const m=t.match(/^(\d{4})-(\d{4})$/);if(m)return[+m[1],+m[2]];const y=+t;return isNaN(y)?null:[y,y];}).filter(Boolean);}
/* ---------- year filter (default: any year; add one or more) ---------- */
let FYEARS=[];
const STATION_CURSORS={};   // station signature -> last cursor, so revisits dig deeper
const _stationKey=cfg=>JSON.stringify([cfg.tags||[],cfg.slice||'new',cfg.loc||[],cfg.geoname||0]);
let NAV_SEQ=0;   // monotonic token: bail stale async loads that land after a newer view
function addYear(v){ v=(v||'').trim(); if(!v)return;
  const rm=v.match(/^(\d{4})-(\d{4})$/); if(rm && +rm[2]<+rm[1]){ toast('Year range end must be ≥ start',true); return; }
  if(!/^\d{4}(-\d{4})?$/.test(v)){ toast('Use a year (2024) or a range (2020-2022)',true); return; }
  if(!FYEARS.includes(v))FYEARS.push(v);
  renderYearChips(); if(view.type==='search')runSearch();
}
function removeYear(v){ FYEARS=FYEARS.filter(x=>x!==v); renderYearChips(); if(view.type==='search')runSearch(); }
function renderYearChips(){ const box=$('yearChips'); if(!box)return; box.innerHTML='';
  FYEARS.forEach(v=>{ const c=el('span','ychip'); c.innerHTML=esc(v)+` <b role="button" tabindex="0" aria-label="Remove year ${esc(v)}">${icon('x')}</b>`; c.querySelector('b').onclick=()=>removeYear(v); box.appendChild(c); });
}

async function mapLimit(items,n,fn){
  let i=0;
  const work=async()=>{ while(i<items.length){ const idx=i++; await fn(items[idx],idx); } };
  await Promise.all(Array.from({length:Math.min(n,items.length)},work));
}
let _searchCtl=null;   // AbortController of the in-flight text search (stale ones are cancelled)
// In the Free scope a short query is also tried as a genre tag ("deep house" -> deep-house).
function filteringSlug(q){
  if(!freeOnly())return '';
  q=(q||'').trim().toLowerCase(); if(!q||/[\/:.@]/.test(q)||q.split(/\s+/).length>3)return '';
  return q.replace(/[^a-z0-9&\s-]+/g,'').trim().replace(/\s+/g,'-').slice(0,40);
}
// Free & NYP releases tagged with the query, via /api/search smart=1 (free co-tag fan-out).
async function smartFreeSection(box,slug,_seq,ctl){
  const wrap=el('div'); box.prepend(wrap);
  wrap.innerHTML=`<div class="section">${icon('gift')} Free &amp; name-your-price tagged #${esc(slug)} <span class="muted">· smart co-tag search</span></div>`;
  const list=el('div','rows'); wrap.appendChild(list); loadingBox(list,'Fanning out across free co-tags…');
  let d; try{ d=await jget('/api/search?'+new URLSearchParams({tags:slug,free_only:'1',smart:'1',slice:'top',max:'30'}),{signal:ctl.signal}); }
  catch(e){ if(isAbort(e)||_seq!==NAV_SEQ)return; errorBox(list,'Smart free search failed: '+errMsg(e),()=>{ wrap.remove(); smartFreeSection(box,slug,_seq,new AbortController()); }); return; }
  if(_seq!==NAV_SEQ||!wrap.isConnected)return;
  const tracks=((d&&d.results)||[]).filter(r=>r&&r.min_price===0).map(trackFromRelease).filter(t=>t.stream);
  if(!tracks.length&&d&&d.retry){ errorBox(list,'Smart free search was interrupted: '+(d.error||'network error'),()=>{ wrap.remove(); smartFreeSection(box,slug,_seq,new AbortController()); }); return; }
  if(!tracks.length){ stateBox(list,`No free releases tagged #${esc(slug)}.`,null,'gift'); return; }
  Q.list=tracks.concat(Q.list.filter(x=>!tracks.includes(x))); list.innerHTML=''; tracks.forEach((t,i)=>list.appendChild(rowEl(t,i))); $('playAll').style.display='';
}
async function doTextSearch(q){
  view.type='textsearch';const _seq=++NAV_SEQ;view.cfg={q};view.reopen=()=>doTextSearch(q);
  setHero('search','Search','“'+q+'”');
  activeNav('navSearch');$('filters').classList.remove('show');
  Q.list=[];
  const box=$('rows');$('playAll').style.display='none';
  loadingBox(box,'Searching Bandcamp…');
  if(_searchCtl)_searchCtl.abort();
  const ctl=_searchCtl=new AbortController();
  let d,err;
  try{ d=await jget('/api/textsearch?q='+encodeURIComponent(q)+'&type=all',{signal:ctl.signal}); }catch(e){ err=e; }
  if(_searchCtl===ctl)_searchCtl=null;
  if(isAbort(err)||_seq!==NAV_SEQ)return;   // superseded by a newer search / view
  if(!d||!d.ok){ errorBox(box,'Search failed: '+errMsg(err||(d&&d.error)),()=>doTextSearch(q)); return; }
  const results=d.results||[];
  const slug=filteringSlug(q);
  if(!results.length&&!slug&&!(d.tags||[]).length){ stateBox(box,`No results for “${esc(q)}”.`,null,'search'); return; }
  box.innerHTML='';
  if(slug)smartFreeSection(box,slug,_seq,ctl);
  // tags matching the query: chips that open the tag station
  const tags=(Array.isArray(d.tags)?d.tags:[]).filter(x=>x&&x.tag);
  if(tags.length){ const tc=el('div','chips tsch'); tc.setAttribute('role','group'); tc.setAttribute('aria-label','Matching tags');
    tags.slice(0,16).forEach(x=>{ const b=el('button','tchip'); b.type='button'; b.textContent='#'+(x.name||x.tag);
      b.title=`Play the #${x.tag} station`+(x.count?` · ${x.count} matches`:'');
      b.onclick=()=>navTo(()=>playStation({name:'#'+x.tag,tags:[x.tag],slice:'new'})); tc.appendChild(b); });
    box.prepend(tc); }   // above the smart free section too
  if(results.length&&slug){ const h=el('div','section'); h.innerHTML='Bandcamp search <span class="muted">· releases are price-checked, only free ones stay</span>'; box.appendChild(h); }
  const kindLabel={b:'Label / Artist',a:'Album',t:'Track',f:'Fan'};
  // active free/paid filter from the toggles next to the search box
  const filtering=freeOnly();
  const priceRows=[];   // releases to price-check lazily
  const byKind={b:[],t:[],a:[],f:[]};
  results.forEach(r=>{ if(byKind[r.kind])byKind[r.kind].push(r); });
  // album / track results: the shared release row (play, drop-down, actions); Q.list = tracks, then albums
  const relOf=r=>({title:r.name||'—',album:r.kind==='a'?(r.name||''):(r.album||''),artist:r.band||'',releaseUrl:r.url,art_id:r.art_id,band_id:r.band_id||undefined,
    item_id:r.item_id||undefined,item_type:r.kind,stream:r.stream||undefined,tags:Array.isArray(r.tags)&&r.tags.length?r.tags:undefined});
  const tr=byKind.t.filter(r=>r.url).map(relOf), al=byKind.a.filter(r=>r.url).map(relOf), rels=tr.concat(al);
  // Section heads are built now; rows are factories so the first screen renders at once and
  // the rest streams in (streamNodes) — a search with 50 results is no longer one long frame.
  const frag=[];
  const head=(label,n,ic)=>{ const h=el('div','section ssec'); h.innerHTML=`${icon(ic)}${esc(label)} <span class="muted">${n}</span>`; frag.push(h); return h; };
  if(byKind.b.length)head('Artists & labels',byKind.b.length,'user');
  const linkRow=r=>{
    const row=el('div','trow');
    const sub=[kindLabel[r.kind]||'',r.kind==='f'?'':r.band||''].filter(Boolean).join(' · ');
    const isArtist=(r.kind==='b');
    const overlay=`<div class="ov">${icon(r.kind==='f'?'users':'disc')}</div>`;
    const _ra={art_id:r.art_id,title:r.name,artist:r.band};
    row.innerHTML=`<div class="artwrap"><img class="art" src="${esc(artFor(_ra))}" data-ph="${esc(artSeed(_ra))}" loading="lazy" decoding="async" alt="">${overlay}</div>
      <div class="ti"><div class="tt">${esc(r.name||'—')}</div><div class="ar">${esc(sub)}</div></div>
      <div class="acts"><button class="iconbtn bc" title="Open on Bandcamp">${icon('external')}</button></div>`;
    const open=()=>{ if(r.url)openExt(r.url); };
    row.querySelector('.bc').onclick=open;
    let go=open;
    if(r.kind==='f')go=()=>navTo(()=>openFan({fan_id:r.item_id,name:r.name,url:r.url}));
    else if(isArtist)go=()=>navTo(()=>openArtist(r.band_id||r.item_id,r.name));
    row.querySelector('.artwrap').onclick=go; row.querySelector('.tt').onclick=go;
    return row;
  };
  byKind.b.forEach(r=>frag.push(()=>linkRow(r)));
  // A price can land before its (streamed) row exists: whichever comes second applies it.
  const applyPrice=pr=>{ const info=pr.info, row=pr.row; if(!info||!row)return;
    fillPrice(row,info);
    if(filtering){ row.style.display=info.free===true?'':'none'; if(info.free===true)pr.h.style.display=''; } };   // free-only: hide anything not confirmed free
  [[tr,'Tracks','music'],[al,'Albums','disc']].forEach(([L,label,ic])=>{
    if(!L.length)return;
    const h=head(label,L.length,ic); if(filtering)h.style.display='none';   // shown once a free one turns up
    L.forEach(t=>{ const pr={row:null,t,h,info:null}; priceRows.push(pr);
      frag.push(()=>{ const row=rowEl(t,rels.indexOf(t));
        if(filtering)row.style.display='none';   // reveal after the price is known
        pr.row=row; applyPrice(pr); return row; }); });
  });
  if(byKind.f.length){ head('Fans',byKind.f.length,'users'); byKind.f.forEach(r=>frag.push(()=>linkRow(r))); }
  // the release rows are this view's list (Play all, Next, the drop-down queue); the smart
  // free section, when it lands, puts its tracks in front of them
  Q.list=Q.list.length?Q.list.concat(rels.filter(t=>!Q.list.includes(t))):rels;
  streamNodes(box,frag).first(ROWS_FIRST);
  if(rels.length)$('playAll').style.display='';
  // lazily price-check releases (shared with the price chips): apply the free-only filter
  if(priceRows.length){
    mapLimit(priceRows,4,async pr=>{
      if(_seq!==NAV_SEQ)return;   // results were replaced — don't keep price-checking stale rows
      const info=await priceOf(pr.t.releaseUrl); if(_seq!==NAV_SEQ)return;
      if(info.n_tracks)fillTrackCount(pr.t,info.n_tracks);
      fillRelInfo(pr.t,info);
      pr.info=info; applyPrice(pr);
    });
  }
}

// Several genres with cfg.anyTags (the search filters) = releases matching ANY of them:
// one tag search per genre, each with its own cursor (cfg._tc), interleaved + de-duplicated.
// cfg.cursor stays the paging contract: null = every genre exhausted, '*' = start over.
async function fetchTracksAny(cfg,shuffle){
  const tags=cfg.tags;
  if(!cfg._tc||cfg.cursor==='*'){ cfg._tc=Object.fromEntries(tags.map(t=>[t,'*'])); cfg._tcSeen=new Set(); }
  const live=tags.filter(t=>cfg._tc[t]!==null);
  const per=String(Math.max(20,Math.ceil((parseInt(cfg.max)||60)/Math.max(1,live.length))));
  let errs=[], thrown=null;
  const lists=await Promise.all(live.map(async t=>{
    const sub={...cfg,tags:[t],cursor:cfg._tc[t],max:per,anyTags:false,preferFresh:false};
    try{ const r=await fetchTracks(sub,false); cfg._tc[t]=sub.cursor; if(sub.retryErr)errs.push(sub.retryErr); return r; }
    catch(e){ thrown=thrown||e; errs.push(errMsg(e)); return []; } }));
  if(thrown&&lists.every(l=>!l.length)&&errs.length===live.length)throw thrown;
  let out=[]; const seen=cfg._tcSeen||(cfg._tcSeen=new Set());
  for(let i=0;lists.some(l=>i<l.length);i++)for(const l of lists){ const t=l[i]; if(!t)continue; const k=t.releaseUrl||t.stream; if(k&&seen.has(k))continue; if(k)seen.add(k); out.push(t); }
  cfg.cursor=tags.every(t=>cfg._tc[t]===null)?null:'any';
  cfg.retryErr=errs.length?errs[0]:null;
  if(shuffle){for(let i=out.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[out[i],out[j]]=[out[j],out[i]];}}
  if(cfg.preferFresh){ const fresh=[],heard=[]; for(const t of out)(t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl)?heard:fresh).push(t); out=fresh.concat(heard); }
  return out;
}
async function fetchTracks(cfg,shuffle){
  if(cfg.anyTags&&(cfg.tags||[]).length>1)return fetchTracksAny(cfg,shuffle);
  // Scope: an explicit cfg.freeOnly (search) wins, else the global All/Free switch.
  const fo = cfg.freeOnly!=null ? cfg.freeOnly : freeOnly();
  const freeParam = fo ? '1' : '0';
  const p=new URLSearchParams({tags:(cfg.tags||[]).join(','),slice:cfg.slice||'new',max:cfg.max||'60',free_only:freeParam,cursor:cfg.cursor||'*'});
  if(cfg.geoname>0)p.append('geoname',cfg.geoname);
  // Free scope + explicit search: fan the tags out across free co-tags server-side (~10x hit rate).
  if(fo&&cfg.smart&&(cfg.tags||[]).length)p.set('smart','1');
  const d=await jget('/api/search?'+p);
  cfg.cursor = (d && 'cursor' in d) ? d.cursor : null;
  // Interrupted scan (network / HTTP error server-side): d.cursor is where to RETRY from.
  // Not exhausted — callers stop auto-filling and offer a Retry instead.
  cfg.retryErr = (d && d.retry) ? (d.error||'Couldn’t load more') : null;
  let rels=(d.results||[]);
  // client filters
  rels=rels.filter(r=>{
    if(cfg.hasPrev!==false && !r.preview_stream)return false;
    if(fo && !(r.min_price===0))return false;
    if(cfg.loc&&cfg.loc.length){const L=(r.location||'').toLowerCase();if(!cfg.loc.some(t=>L.includes(t)))return false;}
    if(cfg.years&&cfg.years.length){const y=(typeof r.year==='number'&&r.year)?r.year:parseInt((r.release_date||'').slice(0,4));if(isNaN(y)||!cfg.years.some(([a,b])=>y>=a&&y<=b))return false;}
    if(!isNaN(cfg.minT)&&(r.track_count||0)<cfg.minT)return false;
    return true;
  });
  let tracks=rels.map(trackFromRelease).filter(t=>t.stream);
  // discover results carry no tags of their own, but every one matched the searched tag(s)
  const qtags=(cfg.tags||[]).map(normTag).filter(Boolean);
  if(qtags.length&&!cfg.anyTags)tracks.forEach(t=>{ if(!(t.tags&&t.tags.length))t.tags=qtags.slice(0,4); });
  else if(qtags.length===1)tracks.forEach(t=>{ if(!(t.tags&&t.tags.length))t.tags=qtags.slice(); });
  if(shuffle){for(let i=tracks.length-1;i>0;i--){const j=Math.floor(Math.random()*(i+1));[tracks[i],tracks[j]]=[tracks[j],tracks[i]];}}
  // Stations PREFER unheard tracks (fresh first) but never drop heard ones — the
  // station stays endless; heard tracks (shown grayed) just sink to the bottom
  // and are only reached once everything fresh is exhausted. Search is exempt.
  if(cfg.preferFresh){
    const fresh=[],heard=[];
    for(const t of tracks)(t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl)?heard:fresh).push(t);
    tracks=fresh.concat(heard);
  }
  return tracks;
}
function advanceFallback(cfg){
  if(!cfg._tried) cfg._tried=new Set([cfg.slice]);
  if(cfg.years&&cfg.years.length){ cfg.years=cfg.years.map(([lo,hi])=>[lo-5,hi]); } // pull older years
  const order=['top','rec','new'];
  const nxt=order.find(s=>!cfg._tried.has(s));
  if(nxt){ cfg._tried.add(nxt); cfg.slice=nxt; cfg.cursor='*'; return true; }
  return false;
}
let loadingMore=false;
// Add/refresh the single trailing "Load more" button for paged views (no row rebuild).
function moreBtn(){
  const box=$('rows'); if(!box)return;
  box.querySelectorAll('.more').forEach(b=>{ if(b._io)b._io.disconnect(); b.remove(); });
  const ty=view.type, c=view.cfg;
  const paged=(ty==='collection'||ty==='wishlist'||ty==='fan') ? !!(c&&c.more)
    : (ty==='station'||ty==='search'||ty==='surprise'||ty==='artist'||ty==='freefinds') ? !(c&&c.exhausted) : false;
  if(!paged){ if(ty==='freefinds'&&Q.list.length){ const n=el('div','endnote'); n.textContent='That’s everything free in this pack, all the way back in time — try another pack or Deep scan.'; box.appendChild(n); } return; }
  const retry=!!(c&&c.retryErr), label=retry?'Couldn’t load more — Retry':(ty==='freefinds'&&c&&c.limited?'Dig deeper':'Load more');
  const b=el('button','more'+(retry?' retry':''));b.textContent=label; if(retry)b.title=c.retryErr;
  b.onclick=async()=>{ b.disabled=true; b.textContent='Loading…';
    try{ await loadMore(false); }catch(e){ failToast('Couldn’t load more',e,()=>b.click()); }
    finally{ b.disabled=false; b.textContent=label; } };
  box.appendChild(b);
  // Free Finds scrolls on forever: load the next page as the button nears the viewport
  // (paused after two fetches in a row that turned up nothing — then it's a tap).
  if(ty==='freefinds'&&!retry&&!((c&&c._miss)>=2)&&typeof IntersectionObserver==='function'){
    b._io=new IntersectionObserver(es=>{ if(es.some(e=>e.isIntersecting)&&b.isConnected&&!b.disabled&&!loadingMore){ b._io.disconnect(); b.click(); } },{rootMargin:'600px 0px'});
    b._io.observe(b);
  }
}
async function loadMore(autoplay){
  if(loadingMore||!view.cfg||view.cfg.exhausted)return;
  if(view.type==='artist'){ await loadArtistNext(false); return; }
  if(view.type==='freefinds'){
    loadingMore=true;
    try{
      const cfg=view.cfg;
      // one server call per Load more / scroll (the server caps its discover requests)
      const fresh=await ffFill(cfg,Q.list,12,c=>view.cfg===cfg?void ffDigHint(c):false,null,1);
      if(view.cfg!==cfg)return;   // the view changed meanwhile
      ffDigHint(null);
      cfg._miss=ffVisible(fresh)?0:(cfg._miss||0)+1;   // pauses auto-loading after two misses
      if(fresh.length){ const at=Q.list.length; Q.list.push(...fresh); appendRows(fresh,at); if(autoplay)play(at); }
      else if(!cfg.exhausted)toast('Nothing new on this page — tap Dig deeper to go further back in time.');
      ffToolbar(); moreBtn();
    }finally{ loadingMore=false; if(view.type==='freefinds')ffDigHint(null); }
    return;
  }
  if(view.type==='collection'||view.type==='wishlist'||view.type==='fan'){
    if(!view.cfg.more)return;
    loadingMore=true;
    try{
      const cfg=view.cfg, p=new URLSearchParams({count:'40'}); if(cfg.token)p.set('token',cfg.token);
      if(view.type==='fan'){ p.set('fan_id',cfg.fan.fan_id); p.set('kind',cfg.kind); }
      const d=await jget(view.type==='fan'?('/api/fan?'+p):('/api/me/'+cfg.kind+'?'+p));
      if(view.cfg!==cfg)return;   // the view changed meanwhile — don't append into the new one
      if(d&&d.ok){
        const seen=new Set(Q.list.map(t=>t.stream||t.releaseUrl));
        const fresh=(d.items||[]).filter(t=>(t.stream||t.releaseUrl)&&!seen.has(t.stream||t.releaseUrl));
        const at=Q.list.length; if(fresh.length)Q.list.push(...fresh);
        view.cfg.token=d.next_token||null; view.cfg.more=!!d.more;
        if(fresh.length)appendRows(fresh,at);   // reveal only the new rows
        moreBtn(); if(autoplay&&fresh.length)play(at);
      } else throw new Error((d&&d.error)||'Couldn’t load more items');
    }finally{ loadingMore=false; }
    return;
  }
  loadingMore=true;
  let added=0; const cfg=view.cfg;
  try{
    for(let tries=0; tries<8 && added===0; tries++){
      if(cfg.cursor===null){ if(!advanceFallback(cfg)){ cfg.exhausted=true; break; } }
      const more=await fetchTracks(cfg, cfg.shuffle!==false);
      if(view.cfg!==cfg)return;   // the view changed meanwhile
      const seen=new Set(Q.list.map(t=>t.stream));
      const fresh=more.filter(t=>!seen.has(t.stream));
      if(fresh.length){ const at=Q.list.length; Q.list.push(...fresh); added=fresh.length; appendRows(fresh,at); moreBtn(); if(autoplay)play(at); }
      if(cfg.retryErr)break;   // interrupted: the trailing row offers Retry — don't spin
    }
  }finally{ loadingMore=false; }
  if(!added&&view.cfg===cfg)moreBtn();   // exhausted → drop the button
}

/* ---------- For You (collaborative filtering, server-built) ----------
   Seeded by everything (default), only your likes, or one playlist (/api/smartfeed
   seed=all|likes|playlist&playlist=<id>). Each pick may carry a `why`. */
const FY=(()=>{ try{ return {seed:lsGet('fy_seed')||'all',pl:lsGet('fy_pl')||''}; }catch{ return {seed:'all',pl:''}; } })();
function fySeed(){   // the effective seed: a playlist that no longer exists falls back to all
  if(FY.seed==='playlist'&&!(PLAYLISTS||[]).some(p=>String(p.id)===String(FY.pl)))return {seed:'all'};
  return FY.seed==='likes'?{seed:'likes'}:FY.seed==='playlist'?{seed:'playlist',pl:FY.pl,name:((PLAYLISTS||[]).find(p=>String(p.id)===String(FY.pl))||{}).name||'playlist'}:{seed:'all'};
}
function setFySeed(seed,pl){ FY.seed=seed; if(pl!=null)FY.pl=String(pl); lsSet('fy_seed',FY.seed); lsSet('fy_pl',FY.pl||''); }
function fyPlaylistMenu(anchor){
  const m=newMenu('Seed from a playlist');
  (PLAYLISTS||[]).forEach(p=>{ const b=el('button'); b.type='button'; const on=FY.seed==='playlist'&&String(FY.pl)===String(p.id);
    b.innerHTML=icon(on?'check':'music')+' '+esc(p.name)+` <small>· ${(p.items||[]).length}</small>`; b.classList.toggle('on',on);
    b.onclick=e=>{ e.stopPropagation(); closeMenu(); setFySeed('playlist',p.id); openForYou(false); }; m.appendChild(b); });
  if(!(PLAYLISTS||[]).length){ const x=el('div','menuhdr'); x.textContent='No playlists yet'; m.appendChild(x); }
  document.body.appendChild(m); placeMenu(m,anchor);
}
async function openForYou(refresh,autoplay,seedOpt){
  if(seedOpt&&seedOpt.seed)setFySeed(seedOpt.seed,seedOpt.playlist);
  view.type='smartfeed';const _seq=++NAV_SEQ;view.cfg={};view.refresh=()=>openForYou(true);
  activeNav('navForYou');$('filters').classList.remove('show');
  const sd=fySeed();
  const seedTxt=sd.seed==='likes'?'Seeded by your likes':sd.seed==='playlist'?`Seeded by “${sd.name}”`:'From collectors who share your taste';
  setHero('sparkle','For You',refresh?'Rebuilding from kindred collectors…':seedTxt,null,{kicker:'Recommendations'});
  if(!(ACCOUNT&&ACCOUNT.logged_in)){ Q.list=[]; $('playAll').style.display='none'; stateBox($('rows'),`Sign in to Bandcamp to get recommendations from collectors with your taste.<br>Until then, try a station or <b>Free Finds</b>.`,null,'sparkle'); return; }
  loadingBox($('rows'),'Mining kindred collectors… (the first build takes ~30–45s, then it’s cached)');
  const NODJ=lsGet('feed_nodj')!=='0';
  const FOCUS=lsGet('feed_focus')||'auto';
  const fo=freeOnly();
  const qs=new URLSearchParams({nodj:NODJ?'1':'0',free:fo?'1':'0',focus:FOCUS,seed:sd.seed}); if(sd.seed==='playlist')qs.set('playlist',String(sd.pl)); if(refresh)qs.set('refresh','1');
  const fg=(lsGet('feed_genres')||'').trim(); if(fg&&fo)qs.set('genres',fg);
  const bar=()=>{ const tb=$('toolbar'); tb.innerHTML='';
    // seed selector: All · Likes · Playlist ▾
    const seg=el('div','seg fyseed'); seg.setAttribute('role','group'); seg.setAttribute('aria-label','Recommend from');
    const sb=(html,on,fn,title)=>{ const b=el('button'); b.type='button'; b.innerHTML=html; b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); if(title)b.title=title; b.onclick=fn; seg.appendChild(b); return b; };
    sb('All',sd.seed==='all',()=>{ if(sd.seed!=='all'){ setFySeed('all'); openForYou(false); } },'Everything: your Bandcamp collection, likes and playlists');
    sb(icon('heart')+'Likes',sd.seed==='likes',()=>{ if(sd.seed!=='likes'){ setFySeed('likes'); openForYou(false); } },'Only what you liked in the app');
    const pb=sb(icon('music')+esc(sd.seed==='playlist'?sd.name:'Playlist')+' '+icon('chevron'),sd.seed==='playlist',e=>{ e.stopPropagation(); fyPlaylistMenu(e.currentTarget); },'Recommend from one of your playlists');
    pb.classList.add('fypl'); pb.setAttribute('aria-haspopup','menu');
    tb.appendChild(seg);
    const mk=(html,on,fn,title)=>{ const b=el('button','tchip'+(on?' on':'')); b.innerHTML=html; if(title)b.title=title; b.onclick=fn; tb.appendChild(b); };
    mk('Stay in my genre',FOCUS==='auto',()=>{ lsSet('feed_focus',FOCUS==='auto'?'off':'auto'); openForYou(false); },'Demote picks outside your main genre (e.g. electronic)');
    mk('Hide DJ mixes & VA',NODJ,()=>{ lsSet('feed_nodj',NODJ?'0':'1'); openForYou(false); });
    if(fo) mk(icon('sliders')+' Free genres'+(fg?` (${fg.split(',').filter(Boolean).length})`:''),!!fg,e=>openFeedGenreMenu(e.currentTarget),'Genres used to top up free picks');
    $('heroActs').innerHTML=''; heroBtn(icon('repeat')+' Rebuild',()=>openForYou(true)); };
  let d,err; try{ d=await jget('/api/smartfeed?'+qs.toString()); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;
  bar();
  if(!d||!d.ok){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),(d&&d.error)||errMsg(err,'Couldn’t build your recommendations.'),()=>openForYou(refresh,autoplay)); return; }
  Q.list=(d.tracks||[]).filter(t=>!likedRelease(t)).map(t=>{ if(!t.rel)t.rel={url:t.releaseUrl,title:t.album||t.title};
    if(t.why){ t.reason=t.why; delete t.why; }   // one reason per pick: the seed's `why`, else the feed's `reason`
    return t; });
  if(!Q.list.length){ $('playAll').style.display='none';
    const why=d.empty_reason?esc(d.empty_reason):fo?'No free picks right now — switch the scope to <b>All</b>.':'Nothing new to recommend yet — like or download a few tracks and rebuild.';
    stateBox($('rows'),why,null,'sparkle');
    if(sd.seed!=='all'){ const b=el('button','btn retry'); b.type='button'; b.textContent='Use all my signals'; b.onclick=()=>{ setFySeed('all'); openForYou(false); }; const e=$('rows').querySelector('.empty'); if(e)e.append(document.createElement('br'),b); }
    return; }
  const st=d.stats||{};
  setHero('sparkle','For You',`${Q.list.length} picks · ${sd.seed==='all'?`${st.neighbors||0} kindred collectors${st.followed_fans?` (incl. ${st.followed_fans} you follow)`:''}`:seedTxt}${d.cached?' · cached':''}`,null,{kicker:'Recommendations'});
  bar();
  renderRows();
  if(autoplay&&Q.list.length) play(0);
}
function openFeedGenreMenu(anchor){
  closeMenu();
  const cur=(lsGet('feed_genres')||'').split(',').map(s=>s.trim().toLowerCase()).filter(Boolean);
  const sel=new Set(cur);
  // every slug known to the taxonomy (genre slugs + all subgenre slugs)
  const known=new Set();
  FEED_TAXONOMY.forEach(([gslug,,subs])=>{ known.add(gslug); (subs||[]).forEach(s=>known.add(s)); });
  const custom=cur.filter(s=>!known.has(s));
  const m=el('div','menu'); _menu=m;
  const hdr=el('div'); hdr.style.cssText='padding:6px 12px;color:var(--muted);font-size:11px;border-bottom:1px solid var(--line);margin-bottom:3px'; hdr.textContent='Pick genres & subgenres for your feed'; m.appendChild(hdr);
  const inp=el('input'); inp.type='text'; inp.placeholder='More tags: progressive-house, lo-fi…'; inp.value=custom.join(', '); inp.style.cssText='width:100%;background:transparent;border:1px solid var(--line);color:inherit;border-radius:8px;padding:6px 10px;margin:4px 0'; inp.onclick=ev=>ev.stopPropagation(); m.appendChild(inp);
  const note=el('div'); note.style.cssText='padding:0 12px 4px;color:var(--muted);font-size:11px'; note.textContent='Type any Bandcamp tag.'; m.appendChild(note);
  const list=el('div'); list.style.cssText='max-height:300px;overflow:auto';
  const expanded=new Set();
  const renderRow=(slug,label,indent)=>{
    const b=el('button');
    if(indent)b.style.paddingLeft='28px';
    const draw=()=>{ b.innerHTML=(sel.has(slug)?icon('check'):'<span style="display:inline-block;width:24px"></span>')+esc(label); b.style.color=sel.has(slug)?'var(--accent)':''; };
    draw();
    b.onclick=ev=>{ ev.stopPropagation(); if(sel.has(slug))sel.delete(slug); else sel.add(slug); draw(); renderList(); };
    return b;
  };
  function renderList(){
    list.innerHTML='';
    FEED_TAXONOMY.forEach(([gslug,glabel,subs])=>{
      const grp=el('div');
      const open=expanded.has(gslug);
      let count=0; if(sel.has(gslug))count++; (subs||[]).forEach(s=>{ if(sel.has(s))count++; });
      const head=el('button');
      head.innerHTML=icon(open?'chevron':'chevronRight')+esc(glabel)+(count>0?' <span style="color:var(--accent)">('+count+')</span>':'');
      head.onclick=ev=>{ ev.stopPropagation(); if(open)expanded.delete(gslug); else expanded.add(gslug); renderList(); };
      grp.appendChild(head);
      if(open){
        grp.appendChild(renderRow(gslug,'All '+glabel,true));
        (subs||[]).forEach(s=>grp.appendChild(renderRow(s,prettySlug(s),true)));
      }
      list.appendChild(grp);
    });
  }
  renderList();
  m.appendChild(list);
  const ft=el('div'); ft.style.cssText='display:flex;gap:6px;padding:6px 8px;border-top:1px solid var(--line);margin-top:3px';
  const ap=el('button'); ap.textContent='Apply'; ap.style.cssText='flex:1;color:var(--accent)'; ap.onclick=()=>{ const typed=inp.value.split(',').map(s=>s.trim().toLowerCase()).filter(Boolean); const all=[...new Set([...sel,...typed])]; lsSet('feed_genres',all.join(',')); closeMenu(); openForYou(true); };
  const au=el('button'); au.textContent='Auto'; au.style.cssText='flex:1'; au.onclick=()=>{ localStorage.removeItem('feed_genres'); closeMenu(); openForYou(true); };
  ft.appendChild(ap); ft.appendChild(au); m.appendChild(ft);
  document.body.appendChild(m); placeMenu(m,anchor);
}

/* ---------- listening history ---------- */
let HISTORY=[];
const HISTORY_MAX=1500;   // plays kept in History (localStorage)
const PLAYED_URLS=new Set();   // releases heard this session/recently — mark rows, avoid replay
// Listened releases are HIDDEN from discovery lists (feeds, stations, search, …) and
// collected in the Listened section instead. These views always show everything:
const KEEP_HEARD=new Set(['textsearch','djset','following','artist','history','listened','liked','playlist','collection','wishlist','album','tagged','interrupt']);
let HIDE_HEARD=lsGet('hideHeard')!=='0';
const isHeard=t=>!!(t&&t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl));
/* Kept vs passed: a heard release you acted on (liked, playlisted, downloaded, tagged,
   put in the cart or bought) is KEPT and stays visible everywhere with a "kept" badge;
   a heard release with no action is PASSED: hidden from discovery lists (or tagged
   "heard" when shown) and collected under Listened → Passed. */
const ACTED=(()=>{ try{ return new Map(JSON.parse(lsGet('acted')||'[]')); }catch{ return new Map(); } })();   // releaseUrl -> [kinds]
function markActed(t,kind){
  const u=t&&(t.releaseUrl||t.url); if(!u)return;
  const ks=new Set(ACTED.get(u)||[]); ks.add(kind); ACTED.delete(u); ACTED.set(u,[...ks]);   // re-insert: most recent last
  for(const k of ACTED.keys()){ if(ACTED.size<=5000)break; ACTED.delete(k); }                 // same cap in memory as on disk
  lsSet('acted',JSON.stringify([...ACTED]));
  refreshKeptRows(u);
}
function actionsOf(t){
  const u=t&&t.releaseUrl; if(!u)return [];
  const ks=new Set(ACTED.get(u)||[]);
  if(likedRelease(t))ks.add('like');   // this release, or one of its tracks, is liked
  if((PLAYLISTS||[]).some(p=>(p.items||[]).some(it=>it.releaseUrl===u)))ks.add('playlist');
  if(CART.some(it=>it.url===u))ks.add('cart');   // any cart
  return [...ks];
}
const hasAction=t=>actionsOf(t).length>0;
const isPassed=t=>isHeard(t)&&!hasAction(t);
const KEPT_IC={like:['heart','Liked'],playlist:['music','In a playlist'],download:['download','Downloaded'],cart:['cart','In your cart'],bought:['check','Bought'],tag:['tag','Tagged']};
function keptBadgeHTML(t){ const a=actionsOf(t); if(!a.length)return '';
  return `<span class="hbadge kept" title="Kept — ${esc(a.map(k=>(KEPT_IC[k]||[0,k])[1]).join(', '))}">${a.filter(k=>KEPT_IC[k]).slice(0,3).map(k=>icon(KEPT_IC[k][0])).join('')} kept</span>`; }
// Re-mark every rendered row of this release after an action (un-gray, badge).
function refreshKeptRows(u){
  (Q.list||[]).forEach(t=>{ if(t.releaseUrl!==u||!t._row||!t._row.isConnected)return; applyHeardMark(t,t._row); });
  syncListenedCnt();
}
function applyHeardMark(t,row){
  // Following marks single tracks itself; Listened / History / Cart draw their own tags.
  if(!row||['following','listened','history','cart','playlist','liked'].includes(view.type))return;   // your own lists: no heard / kept tags
  row.querySelectorAll('.meta .hbadge').forEach(x=>x.remove());
  row.classList.remove('played','gone','kept');
  if(!isHeard(t)&&!hasAction(t))return;
  const m=row.querySelector('.meta');
  if(hasAction(t)){ row.classList.add('kept'); row.classList.toggle('gone',hidesKept(view.type)); if(m)m.insertAdjacentHTML('afterbegin',keptBadgeHTML(t)); return; }
  markHeardRow(row);
  if(m)m.insertAdjacentHTML('afterbegin','<span class="hbadge" title="You heard this and took no action">heard</span>');
}
const hidesHeard=type=>HIDE_HEARD&&!KEEP_HEARD.has(type);
// Optionally hide KEPT releases too (liked, playlisted, downloaded, carted, bought):
// feeds then show only what you haven't dealt with yet.
let HIDE_KEPT=lsGet('hideKept')==='1';
const hidesKept=type=>HIDE_KEPT&&!KEEP_HEARD.has(type)&&type!=='cart';
// Mark a rendered row as listened: grayed where listened rows are kept, hidden
// (once it stops playing) where they aren't. History/Listened rows stay normal.
const HEARD_TRACKS=new Set();   // "releaseUrl|title" of every track played (Following marks tracks, not releases)
const heardTrackKey=t=>(t&&t.releaseUrl?t.releaseUrl+'|'+(t.title||''):'');
function markHeardRow(row){
  if(!row||view.type==='listened'||view.type==='history'||view.type==='following')return;
  row.classList.add('played'); row.classList.toggle('gone',hidesHeard(view.type));
}
function setHideHeard(on){
  HIDE_HEARD=on; lsSet('hideHeard',on?'1':'0');
  if(view.type==='myfeed'){ renderMyFeedRows(); return; }
  if(view.type==='listened'){ openListened(); return; }
  if(view.type==='fanfeed'||view.type==='supporters'){ document.querySelectorAll('#rows .trow.played').forEach(r=>r.classList.toggle('gone',hidesHeard(view.type))); refreshHeardNote(); syncHeardBtn(); return; }
  document.querySelectorAll('#rows .trow.played').forEach(r=>r.classList.toggle('gone',hidesHeard(view.type)));
  refreshHeardNote();
}
// "N listened hidden · Show" line at the end of a list (or "Hide" when they're shown).
function refreshHeardNote(){
  const box=$('rows'); if(!box)return;
  let note=box.querySelector('.heardnote');
  if(KEEP_HEARD.has(view.type)){ if(note)note.remove(); return; }
  const hidden=box.querySelectorAll('.trow.gone:not(.playing)').length+(view.type==='myfeed'?(MYFEED._hidden||0):0);
  const shown=HIDE_HEARD?0:box.querySelectorAll('.trow.played').length+(view.type==='myfeed'?(MYFEED._shownHeard||0):0);
  if(!hidden&&!shown){ if(note)note.remove(); return; }
  if(!note)note=el('div','heardnote');
  note.innerHTML=hidden?`${icon('check')} ${hidden} listened release${hidden>1?'s':''} hidden <button type="button" data-a="t">Show</button> <button type="button" data-a="l">Open Listened</button>`
                       :`${icon('check')} Showing listened releases <button type="button" data-a="t">Hide them</button>`;
  note.querySelector('[data-a="t"]').onclick=()=>setHideHeard(!HIDE_HEARD);
  const ol=note.querySelector('[data-a="l"]'); if(ol)ol.onclick=()=>navTo(openListened);
  box.insertBefore(note,box.querySelector('.more'));
}
function loadHistory(){ try{HISTORY=JSON.parse(lsGet('bcHistory')||'[]');}catch{HISTORY=[];}
  HISTORY.forEach(h=>{ if(h.releaseUrl){ PLAYED_URLS.add(h.releaseUrl); HEARD_TRACKS.add(heardTrackKey(h)); } }); }
function recordPlay(t){
  if(!t||!t.stream)return;
  if(t._fk!=null&&t.item_id)folMarkRelPlayed(t);   // Following: playing a new release clears its New label
  if(t.releaseUrl){ PLAYED_URLS.add(t.releaseUrl); HEARD_TRACKS.add(heardTrackKey(t)); if(t._row&&t._row.isConnected){ applyHeardMark(t,t._row); if(view.type==='following')t._row.classList.add('played'); } }
  const last=HISTORY[HISTORY.length-1];
  if(last&&last.stream===t.stream&&(Date.now()-last.ts)<60000)return; // ignore quick re-fires of same track
  HISTORY.push({...plTrack(t),ts:Date.now()});
  if(HISTORY.length>HISTORY_MAX)HISTORY=HISTORY.slice(-HISTORY_MAX);
  lsSet('bcHistory',JSON.stringify(HISTORY));
  syncListenedCnt();
}
/* ---------- Listened: every release you've heard, newest first (one row per release) ---------- */
function listenedItems(){
  const seen=new Set(), out=[];
  for(let i=HISTORY.length-1;i>=0;i--){ const h=HISTORY[i]; const k=h.releaseUrl||h.stream; if(!k||seen.has(k))continue; seen.add(k); out.push(h); }
  return out;
}
function syncListenedCnt(){ const c=$('listenedCnt'); if(c){ const L=listenedItems(); c.textContent=String(L.filter(h=>!hasAction(h)).length); c.title='Passed (heard, no action)'; } }
let LISTEN_TAB=lsGet('listenTab')||'passed';
function openListened(){
  loadHistory();
  const ALL=listenedItems().map(h=>{ const t=plTrack(h); delete t.tags; t._ts=h.ts; return t; });
  const passed=ALL.filter(t=>!hasAction(t)), kept=ALL.filter(t=>hasAction(t));
  const L=LISTEN_TAB==='kept'?kept:LISTEN_TAB==='all'?ALL:passed, aid=randArt(L);
  view.type='listened';view.cfg=null;view.reopen=openListened;
  setHero('check','Listened',`${passed.length} passed · ${kept.length} kept`+(HIDE_HEARD?' — passed releases are hidden from your feeds, stations & search':''),aid?artUrl(aid,16):null);
  activeNav('navListened');$('filters').classList.remove('show');
  const tb=$('toolbar'); const seg=el('div','seg');
  [['passed','Passed',passed.length,'Heard, no action taken'],['kept','Kept',kept.length,'Liked, playlisted, downloaded, in cart or bought'],['all','All',ALL.length,'']].forEach(([k,l,n,tip])=>{
    const x=el('button'); x.type='button'; x.innerHTML=`${l} <span class="n">${n}</span>`; if(tip)x.title=tip; x.classList.toggle('on',LISTEN_TAB===k);
    x.onclick=()=>{ LISTEN_TAB=k; lsSet('listenTab',k); openListened(); }; seg.appendChild(x); });
  tb.appendChild(seg);
  Q.list=L;
  const box=$('rows'); box.innerHTML=''; $('playAll').style.display=Q.list.length?'':'none';
  const top=el('div','heardnote'); top.style.marginTop='0';
  top.innerHTML=HIDE_HEARD?`${icon('check')} Passed releases are hidden from other lists; kept ones stay. <button type="button">Show passed everywhere</button>`
                          :`${icon('check')} Passed releases are shown (grayed, tagged “heard”) in other lists. <button type="button">Hide them</button>`;
  top.querySelector('button').onclick=()=>setHideHeard(!HIDE_HEARD);
  box.appendChild(top);
  if(!L.length){ stateBox(box,LISTEN_TAB==='kept'?'Nothing kept yet — like, playlist, download or cart something you heard.':'Nothing here yet — tracks you play without acting on them land in Passed.',null,'check'); return; }
  let last=null; const frag=document.createDocumentFragment();
  L.forEach((t,i)=>{ const b=dayLabel(new Date(t._ts)); if(b!==last){ const g=el('div','dgroup'); g.textContent=b; frag.appendChild(g); last=b; }
    const r=rowEl(t,i); if(hasAction(t)){ const m=r.querySelector('.meta'); if(m)m.insertAdjacentHTML('afterbegin',keptBadgeHTML(t)); } frag.appendChild(r); });
  box.appendChild(frag);
  enrichPrices();
}
function dayLabel(d){
  const t=new Date(),y=new Date(Date.now()-86400000);
  if(d.toDateString()===t.toDateString())return 'Today';
  if(d.toDateString()===y.toDateString())return 'Yesterday';
  return d.toLocaleDateString(undefined,{weekday:'short',month:'short',day:'numeric'});
}
function openHistory(){
  loadHistory();
  const aid=randArt(HISTORY);
  view.type='history';view.cfg=null;view.reopen=openHistory;
  setHero('clock','History',`${HISTORY.length} play${HISTORY.length!==1?'s':''}`,aid?artUrl(aid,16):null);
  activeNav('navHistory');$('filters').classList.remove('show');
  const R=HISTORY.slice().reverse();
  Q.list=R.map(h=>{const t=plTrack(h); delete t.tags; return t;});
  renderHistory(R);
}
function renderHistory(R){
  R=R||HISTORY.slice().reverse();
  const box=$('rows');box.innerHTML='';$('playAll').style.display=Q.list.length?'':'none';
  if(!R.length){stateBox(box,`No listening history yet — play something and it'll show up here, grouped by day.`,null,'clock');return;}
  const items=R.map((h,p)=>({d:new Date(h.ts),p}));
  const years=new Set(items.map(x=>x.d.getFullYear()));
  const yms=new Set(items.map(x=>x.d.getFullYear()+'-'+x.d.getMonth()));
  const levels = years.size>1?['year','month','day'] : (yms.size>1?['month','day'] : ['day']);
  const labelFor=(lv,d)=> lv==='year'?String(d.getFullYear()) : lv==='month'?d.toLocaleDateString(undefined,{month:'long'}) : dayLabel(d);
  function renderLevel(container,arr,lvs){
    const lv=lvs[0],map=new Map();
    arr.forEach(x=>{const k=labelFor(lv,x.d); if(!map.has(k))map.set(k,[]); map.get(k).push(x);});
    for(const [label,grp] of map){
      const det=el('details','hnode'); det.open = (lv!=='year');
      const sum=document.createElement('summary');
      sum.innerHTML=`<span class="tw">${icon('chevronRight')}</span><b>${esc(label)}</b><span class="cnt2">${grp.length} play${grp.length>1?'s':''}</span>`;
      det.appendChild(sum);
      const body=el('div','hbody'); det.appendChild(body);
      if(lvs.length===1){ grp.forEach(x=>body.appendChild(rowEl(Q.list[x.p],x.p))); }
      else { renderLevel(body,grp,lvs.slice(1)); }
      container.appendChild(det);
    }
  }
  const frag=document.createDocumentFragment(); renderLevel(frag,items,levels); box.appendChild(frag);
}

/* ---------- liked / playlists views ---------- */
function openLiked(){
  const aid=randArt(LIKED);
  view.type='liked';view.cfg=null;view.reopen=openLiked;setHero('heart','Liked',`${LIKED.length} track${LIKED.length!==1?'s':''}`,aid?artUrl(aid,16):null);
  activeNav('navLiked');$('filters').classList.remove('show');
  // "More like this": what the fans who bought this release also bought (row menu / action sheet).
  // Added per row as it renders (long lists stream in after the first screen).
  const mlt=(t,row)=>{ const a=row.querySelector('.acts'); if(!a||!(t.item_id||t.releaseUrl))return;
    const b=el('button','iconbtn mlt'); b.type='button'; b.innerHTML=icon('sparkle'); b.title='More like this — what its fans also bought'; b.setAttribute('aria-label',b.title);
    b.onclick=e=>{ e.stopPropagation(); navTo(()=>playSupporterRadio(t)); }; a.prepend(b); };
  Q.list=LIKED.map(l=>({...plTrack(l),releaseUrl:l.url||l.releaseUrl,_likeKind:likeKind(l)})).filter(t=>t.stream||t.releaseUrl);renderRows({decorate:mlt});
  if(LIKED.length)heroBtn(icon('sparkle')+' Discover from likes',()=>navTo(()=>openForYou(false,false,{seed:'likes'})));
}
/* ---------- My Feed: new releases from the artists & labels you follow ---------- */
const MYFEED={data:null,tags:[],tab:'new',_hidden:0,_shownHeard:0};
async function openMyFeed(refresh,autoplay){
  view.type='myfeed';const _seq=++NAV_SEQ;view.cfg={};
  view.reopen=()=>openMyFeed(false,false); view.refresh=()=>openMyFeed(true,false);
  activeNav('navMyFeed');$('filters').classList.remove('show');
  setHero('rss','My Feed','New releases from the artists & labels you follow',null,{kicker:'Following'});
  if(!MYFEED.data||refresh) loadingBox($('rows'),'Checking your follows for new releases…');
  let d=MYFEED.data, err;
  if(!d||refresh){ try{ d=await jget('/api/myfeed'+(refresh?'?refresh=1':'')); }catch(e){ d=null; err=e; } }
  if(_seq!==NAV_SEQ)return;
  if(!d||!d.ok){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),(d&&d.error)||errMsg(err,'Couldn’t load your feed.'),()=>openMyFeed(true,autoplay)); return; }
  MYFEED.data=d; if(d&&d.ok)folComputeNew(d);
  const st=d.stats||{};
  const nNew=(d.tracks||[]).filter(t=>!(t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl))).length;
  setHero('rss','My Feed',`${(d.tracks||[]).length} releases in the last ${st.days||45} days · ${nNew} unheard · ${st.following||0} followed on Bandcamp${st.local?` + ${(FOLLOWS||[]).length} in-app`:''}`,null,{kicker:'Following'});
  heroBtn(icon('repeat')+' Refresh',()=>openMyFeed(true,false));
  heroBtn(icon('star')+' Following',()=>navTo(openFollowing));
  renderMyFeedRows();
  if(!d.signed_in && !(d.tracks||[]).length){ stateBox($('rows'),`Sign in to Bandcamp to see new releases from everyone you follow there.<br>Artists you download from in the app are followed here automatically.`,null,'rss'); return; }
  if(autoplay){ const first=Q.list.findIndex(t=>!(t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl))); if(first>=0)play(first); }
}
function renderMyFeedRows(){
  const d=MYFEED.data||{}; const tb=$('toolbar'); tb.innerHTML='';
  // tabs: new releases vs. what the fans you follow bought
  const tabs=el('div','seg');
  [['new','New releases'],['picks',`Fans you follow bought (${(d.fan_picks||[]).length})`]].forEach(([k,l])=>{ const b=el('button'); b.textContent=l; b.classList.toggle('on',MYFEED.tab===k); b.onclick=()=>{MYFEED.tab=k;MYFEED.tags=[];renderMyFeedRows();}; tabs.appendChild(b); });
  tb.appendChild(tabs); $('chips').innerHTML='';
  // (no separate "Hide listened" chip: the header's listened & kept icon is the same setting)
  let list=(MYFEED.tab==='picks'?d.fan_picks:d.tracks)||[];
  if(MYFEED.tab==='new'&&(d.tags||[]).length){
    // genres are multi-select: tap toggles one, "All genres" clears; a release shows if it has ANY picked genre
    const chips=el('div','tchips'); chips.setAttribute('role','group'); chips.setAttribute('aria-label','Genres (pick any)');
    const sel=MYFEED.tags=(MYFEED.tags||[]).filter(Boolean);
    const all=el('button','tchip'+(sel.length?'':' on')); all.textContent='All genres'; all.setAttribute('aria-pressed',String(!sel.length)); all.onclick=()=>{MYFEED.tags=[];renderMyFeedRows();}; chips.appendChild(all);
    const top=d.tags.slice(0,18), shown=new Set(top.map(([tg])=>tg));
    sel.filter(tg=>!shown.has(tg)).forEach(tg=>top.push([tg,(d.tags.find(([x])=>x===tg)||[])[1]||0]));   // a picked genre never drops out of view
    top.forEach(([tg,n])=>{ const on=sel.includes(tg); const c=el('button','tchip'+(on?' on':'')); c.innerHTML=`${esc(tg)}<i>${esc(n)}</i>`; c.setAttribute('aria-pressed',String(on)); c.onclick=()=>{ const cur=MYFEED.tags||[]; MYFEED.tags=cur.includes(tg)?cur.filter(x=>x!==tg):[...cur,tg]; renderMyFeedRows(); }; chips.appendChild(c); });
    $('chips').appendChild(chips);   // own line under the header chip row
    if(sel.length) list=list.filter(t=>(t.tags||[]).some(x=>sel.includes(x)));
  }
  list=list.filter(t=>!isExcludedT(t));
  { const a=anchorTrack(), n0=list.length;   // listened releases drop out (the one playing stays until it ends)
    list=list.filter(t=>(a&&t.stream&&t.stream===a.stream)||!((HIDE_HEARD&&isPassed(t))||(HIDE_KEPT&&hasAction(t))));
    MYFEED._hidden=n0-list.length; MYFEED._shownHeard=0; }
  Q.list=list;
  const box=$('rows'); box.innerHTML=''; $('playAll').style.display=list.length?'':'none';
  if(!list.length){ const tg=MYFEED.tab==='new'?(MYFEED.tags||[]):[]; stateBox(box,`Nothing here${tg.length?' for #'+tg.map(esc).join(', #'):''}.`,null,'rss'); return; }
  // group by day: Today / Yesterday / This week / Earlier this month / Older
  const now=Date.now()/1000, day=86400, today0=new Date(); today0.setHours(0,0,0,0); const t0=today0.getTime()/1000;
  const bucket=ts=>!ts?'Earlier':ts>=t0?'Today':ts>=t0-day?'Yesterday':ts>=now-7*day?'This week':ts>=now-30*day?'This month':'Earlier';
  let last=null; const frag=document.createDocumentFragment();
  list.forEach((t,i)=>{ const b=MYFEED.tab==='picks'?null:bucket(t.date); if(b&&b!==last){ const h=el('div','dgroup'); h.textContent=b; frag.appendChild(h); last=b; } frag.appendChild(rowEl(t,i)); });
  box.appendChild(frag);
  refreshHeardNote();
  enrichPrices();
}

/* ---------- Following: browse the artists & labels you follow and listen fast ----------
   Bandcamp follows + in-app follows. Left: searchable list of follows (phones: one
   accordion). Right: the selected artist's releases, newest first; their tracks load as
   you scroll. Skim mode (S) plays a slice of each track and moves on; 1–9 jump to
   10–90 %, [ ] change release. */
/* New releases per follow, from My Feed's data (band_id + release date, last ~45 days).
   "Unseen" = released after you last opened that artist in Following. */
const FOLNEW={map:null};
// Parsed once and kept in memory: folNewInfo() reads it for every follow on every list render.
let _folSeen=null;
const folSeenMap=()=>_folSeen||(_folSeen=(()=>{ try{return JSON.parse(lsGet('folSeen')||'{}')||{};}catch{return {};} })());
function folMarkSeen(f){ if(!f||!f.band_id)return; let m=folSeenMap(); m[String(f.band_id)]=Date.now();
  const ks=Object.keys(m); if(ks.length>2000)m=Object.fromEntries(Object.entries(m).sort((a,b)=>b[1]-a[1]).slice(0,1500));   // keep the most recently opened
  _folSeen=m;
  lsSet('folSeen',JSON.stringify(m)); syncFolBadge(); }
function folComputeNew(d){
  const m=new Map();
  for(const t of (d&&d.tracks)||[]){ const b=String(t.band_id||''); if(!b||!t.releaseUrl)continue;
    let e=m.get(b); if(!e){ e={rel:new Map(),latest:0}; m.set(b,e); }
    e.rel.set(t.releaseUrl,Math.max(e.rel.get(t.releaseUrl)||0,t.date||0)); e.latest=Math.max(e.latest,t.date||0); }
  FOLNEW.map=m; syncFolBadge();
}
function folNewInfo(f){
  const e=FOLNEW.map&&f&&FOLNEW.map.get(String(f.band_id||'')); if(!e||!e.rel.size)return null;
  const seen=(folSeenMap()[String(f.band_id)]||0)/1000; let unseen=0; e.rel.forEach(d=>{ if(d>seen)unseen++; });
  return {n:e.rel.size,latest:e.latest,unseen};
}
// Sidebar: how many follows have releases you haven't looked at yet.
function syncFolBadge(){
  const b=$('folBadge'); if(!b||!FOLNEW.map)return;
  const n=folUnseenCount();
  b.textContent=n; b.style.display=n?'':'none'; b.title=`${n} artist${n!==1?'s':''} / label${n!==1?'s':''} with new releases you haven't opened`;
}
// How many follows still show a highlighted "N new" mark.
function folUnseenCount(){
  if(!FOLNEW.map)return 0; const seen=folSeenMap(); let n=0;
  FOLNEW.map.forEach((e,bid)=>{ const s=(seen[bid]||0)/1000; for(const d of e.rel.values()){ if(d>s){ n++; break; } } });
  return n;
}
// Clear every "new releases" mark at once (as if you'd opened each artist now), with Undo.
function folMarkAllSeen(){
  if(!FOLNEW.map)return 0;
  const m=folSeenMap(), before={...m}, now=Date.now(); let n=0;
  FOLNEW.map.forEach((e,bid)=>{ const s=(m[bid]||0)/1000; let hot=false; for(const d of e.rel.values()){ if(d>s){ hot=true; break; } } if(hot){ m[bid]=Math.max(now,e.latest*1000+1000); n++; } });   // pre-orders carry a future date: cover it too
  if(!n)return 0;
  const save=x=>{ _folSeen=x; lsSet('folSeen',JSON.stringify(x)); syncFolBadge(); FOL.ui&&FOL.ui.syncCtl&&FOL.ui.syncCtl(); FOL.ui&&FOL.ui.renderList&&FOL.ui.renderList(); };
  save(m);
  toast(`Cleared ${n} new-release mark${n!==1?'s':''}`,false,{label:'Undo',fn:()=>save(before)});
  return n;
}
function folNewBadge(f){
  const i=folNewInfo(f); if(!i)return '';
  const when=new Date(i.latest*1000).toLocaleDateString(undefined,{day:'numeric',month:'short'});
  return i.unseen?`<span class="fnewb hot" title="${i.unseen} new release${i.unseen>1?'s':''} since you last looked · latest ${esc(when)}">${i.unseen} new</span>`
                 :`<span class="fnewb" title="${i.n} release${i.n>1?'s':''} in the last weeks · latest ${esc(when)}">${i.n}</span>`;
}
const FOL={data:null,q:'',src:'all',sort:lsGet('folSort')||'fresh',onlyNew:false,kind:'all',cfg:null,sel:lsGet('folSel')||''};
const folKey=f=>String(f.band_id||f.artistUrl||f.artist||'');
const bigImg=u=>u?u.replace(/_\d+\.jpg$/,'_16.jpg'):'';
function folAll(){ const d=FOL.data||{}; return [...(d.bands||[]),...(d.local||[])]; }
function folVisible(){
  const fd=curFolder();
  let L=fd?folderMembers(fd):folAll();
  if(FOL.src!=='all')L=L.filter(f=>f.source===FOL.src);
  const q=FOL.q.trim().toLowerCase();
  if(q)L=L.filter(f=>((f.artist||'')+' '+(f.location||'')).toLowerCase().includes(q));
  if(FOL.onlyNew)L=L.filter(f=>folNewInfo(f));
  if(FOL.sort==='az')L=L.slice().sort((a,b)=>(a.artist||'').localeCompare(b.artist||'',undefined,{sensitivity:'base'}));
  else if(FOL.sort==='fresh'){   // unseen new first, then any new (newest first), then the rest as followed
    const sc=f=>{ const i=folNewInfo(f); return i?(i.unseen?2e10:1e10)+i.latest:0; };
    L=L.map((f,i)=>[f,i,sc(f)]).sort((a,b)=>(b[2]-a[2])||(a[1]-b[1])).map(x=>x[0]);
  }
  return L;
}
function folHeroSub(){
  const all=folAll(), nb=((FOL.data||{}).bands||[]).length, nl=((FOL.data||{}).local||[]).length;
  let withNew=0, unseen=0; all.forEach(f=>{ const i=folNewInfo(f); if(i){ withNew++; if(i.unseen)unseen++; } });
  return `${all.length} artists & labels · ${nb} on Bandcamp${nl?` · ${nl} in-app`:''}`+(FOLNEW.map?` · ${withNew} with new releases${unseen?` (${unseen} unseen)`:''}`:' · checking for new releases…');
}
async function openFollowing(refresh){
  view.type='following';const _seq=++NAV_SEQ; view.reopen=()=>openFollowing(false); view.refresh=()=>openFollowing(true);
  setHero('star','Following','Your artists & labels — browse their releases and skim through them fast',null,{kicker:'Library'});
  activeNav('navFollowing');$('filters').classList.remove('show');$('playAll').style.display='none';
  const box=$('rows');
  const _fl=loadFolders();
  if(!FOL.data||refresh){
    loadingBox(box,'Loading who you follow…');
    let d; try{ d=await jget('/api/following'+(refresh?'?refresh=1':'')); }
    catch(e){ if(_seq===NAV_SEQ){ Q.list=[]; errorBox(box,'Couldn’t load who you follow: '+errMsg(e),()=>openFollowing(true)); } return; }
    if(_seq!==NAV_SEQ)return;
    FOL.data=d||{};
  }
  await _fl; if(_seq!==NAV_SEQ)return;
  const all=folAll(), nb=(FOL.data.bands||[]).length, nl=(FOL.data.local||[]).length;
  setHero('star','Following',folHeroSub(),null,{kicker:'Library'});
  if(!MYFEED.data){   // new-release marks come from My Feed's data — fetch it in the background
    jget('/api/myfeed?stale_ok=1').then(d=>{ if(!d||!d.ok)return; MYFEED.data=d; folComputeNew(d);
      if(view.type==='following'&&FOL.ui){ FOL.ui.renderList(); FOL.ui.syncCtl&&FOL.ui.syncCtl(); $('heroSub').textContent=folHeroSub(); } }).catch(()=>{});
  } else if(!FOLNEW.map) folComputeNew(MYFEED.data);
  heroBtn(icon('plus')+' Add in bulk',()=>openBulkAdd(FOL.folder||''),'');
  heroBtn(icon('refresh')+' Refresh',()=>openFollowing(true));
  heroBtn(icon('rss')+' My Feed',()=>navTo(()=>openMyFeed(false,false)));
  box.innerHTML=''; Q.list=[];
  if(!all.length){ stateBox(box,`You don’t follow anyone yet. Follow artists on Bandcamp, or download a release here — its artist gets followed automatically.`,null,'star'); return; }
  const wrap=el('div','fol'); box.appendChild(wrap);
  const showMain=()=>{ wrap.classList.add('show-main'); const m=document.querySelector('.main'); if(m)m.scrollTop=0; };
  // ----- side: search, source, sort, list
  const side=el('div','fol-side'); wrap.appendChild(side);
  const sb=el('div','fol-search'); sb.innerHTML=icon('search'); const inp=el('input'); inp.type='search'; inp.placeholder=`Filter ${all.length} artists & labels`; inp.value=FOL.q; inp.setAttribute('aria-label','Filter followed artists and labels'); sb.appendChild(inp); side.appendChild(sb);
  const fbar=el('div','fol-folders'); side.appendChild(fbar);
  function renderFolders(){
    fbar.innerHTML='';
    const chip=(label,n,on,fn,title)=>{ const b=el('button','tchip'+(on?' on':'')); b.type='button'; b.innerHTML=label+(n!=null?` <i>${n}</i>`:''); b.setAttribute('aria-pressed',String(!!on)); if(title)b.title=title; b.onclick=fn; fbar.appendChild(b); return b; };
    const allChip=chip(icon('star')+' All',folAll().length,!FOL.folder,()=>setFolder(''),'Everything you follow');
    folDropTarget(allChip,null);
    FOL.folders.forEach(fd=>{ const on=FOL.folder===fd.id; let nn=0; if(FOLNEW.map)(fd.members||[]).forEach(m=>{ const i=folNewInfo(m); if(i&&i.unseen)nn++; });
      const b=chip(icon('folder')+' '+esc(fd.name),(fd.members||[]).length,on,()=>{ if(on)folderActionsMenu(b,fd); else setFolder(fd.id); },on?'Folder options':'Show this folder');
      if(nn){ const d=el('span','fdot'); d.title=`${nn} with new releases`; b.appendChild(d); }
      folDropTarget(b,fd); });
    chip(icon('plus')+' Folder',null,false,()=>newFolder(),'Create a folder').classList.add('ghostchip');
    const fd=curFolder(); if(fd){ const a=chip(icon('plus')+' Add in bulk',null,false,()=>openBulkAdd(fd.id),'Paste a list of names into “'+fd.name+'”'); a.classList.add('accentchip'); }
  }
  renderFolders();
  const ctl=el('div','fol-ctl');
  const seg=el('div','seg');
  [['all','All',all.length],['bandcamp','Bandcamp',nb],['local','In-app',nl]].forEach(([k,l,n])=>{ if(k==='local'&&!nl)return; const b=el('button'); b.type='button'; b.innerHTML=`${l} <span class="n">${n}</span>`; b.classList.toggle('on',FOL.src===k); b.onclick=()=>{FOL.src=k; seg.querySelectorAll('button').forEach(x=>x.classList.toggle('on',x===b)); renderList();}; seg.appendChild(b); });
  ctl.appendChild(seg);
  const SORTS={fresh:['New releases','New releases first (click: recently followed)'],recent:['Recent','Recently followed first (click: A–Z)'],az:['A–Z','Sorted A–Z (click: new releases first)']};
  const so=el('button','tchip'); const soLbl=()=>{ const [l,t]=SORTS[FOL.sort]||SORTS.fresh; so.innerHTML=icon('sliders')+' '+l; so.title=t; };
  soLbl(); so.onclick=()=>{ FOL.sort={fresh:'recent',recent:'az',az:'fresh'}[FOL.sort]||'fresh'; lsSet('folSort',FOL.sort); soLbl(); renderList(); }; ctl.appendChild(so);
  const nw=el('button','tchip'); let nwLbl=()=>{ let c=0; folAll().forEach(f=>{ if(folNewInfo(f))c++; }); nw.innerHTML=`${icon('sparkle')} New <i>${FOLNEW.map?c:'…'}</i>`; nw.classList.toggle('on',FOL.onlyNew); nw.setAttribute('aria-pressed',String(FOL.onlyNew)); nw.title='Only artists & labels with new releases'; };
  nwLbl(); nw.onclick=()=>{ FOL.onlyNew=!FOL.onlyNew; nwLbl(); renderList(); }; ctl.appendChild(nw);
  // "Mark all seen": clears every highlighted "N new" badge (and the sidebar count) at once.
  const clr=el('button','tchip folclr');
  const clrLbl=()=>{ const u=folUnseenCount(); clr.innerHTML=`${icon('check')} Mark all seen <i>${u}</i>`; clr.style.display=u?'':'none'; clr.title=`Clear the “new” mark on ${u} artist${u!==1?'s':''} / label${u!==1?'s':''}`; };
  clrLbl(); clr.onclick=()=>{ folMarkAllSeen(); clrLbl(); }; ctl.appendChild(clr);
  const _nwLbl=nwLbl; nwLbl=()=>{ _nwLbl(); clrLbl(); };
  side.appendChild(ctl);
  const list=el('div','fol-list'); list.setAttribute('role','listbox'); list.setAttribute('aria-label','Followed artists and labels'); side.appendChild(list);
  const hint=el('div','fol-hint'); hint.innerHTML='<kbd>Shift</kbd> <kbd>↓</kbd> next artist · <kbd>S</kbd> skim · <kbd>1</kbd>–<kbd>9</kbd> jump · <kbd>[</kbd> <kbd>]</kbd> release'; side.appendChild(hint);
  // ----- main: the selected artist
  const fback=el('button','btn fol-back'); fback.type='button'; fback.innerHTML=icon('back')+' All artists'; fback.onclick=()=>{ wrap.classList.remove('show-main'); const m=document.querySelector('.main'); if(m)m.scrollTop=0; }; wrap.appendChild(fback);
  const main=el('div','fol-main'); wrap.appendChild(main);
  function renderList(){
    if(PHONE.matches)return renderListPhone();
    const L=folVisible(); list.innerHTML='';
    if(!L.length){ const fd=curFolder();
      if(fd&&!(fd.members||[]).length){ list.innerHTML=`<div class="fol-none">“${esc(fd.name)}” is empty.<br><button type="button" class="btn" style="margin-top:8px">${icon('plus')} Add in bulk</button></div>`; list.querySelector('button').onclick=()=>openBulkAdd(fd.id); }
      else list.innerHTML='<div class="fol-none">No matches.</div>';
      return; }
    L.forEach(f=>list.appendChild(mkItem(f)));
  }
  function mkItem(f){
      const it=el('div','fol-item'); it.setAttribute('role','option'); it.tabIndex=-1; it.dataset.k=folKey(f);
      const img=f.image||artFor({art_id:f.art_id,title:f.artist});
      const ni=folNewInfo(f); it.classList.toggle('hasnew',!!ni); it.classList.toggle('nf',!!f.notFollowed); it.classList.toggle('unseen',!!(ni&&ni.unseen));
      it.innerHTML=`<span class="fav"><img src="${esc(img)}" data-ph="${esc(f.artist||'?')}" loading="lazy" decoding="async" alt=""></span><div class="fi"><div class="fn">${esc(f.artist||'—')}</div><div class="fs">${esc(f.notFollowed?'Not followed':(f.location||(f.source==='local'?'Followed in the app':'')))}</div></div>${folNewBadge(f)}<button type="button" class="iconbtn ffold" title="Folders" aria-label="Put ${esc(f.artist||'')} in a folder">${icon('folder')}</button><button type="button" class="iconbtn funf" title="Unfollow" aria-label="Unfollow ${esc(f.artist||'')}">${icon('x')}</button><button type="button" class="iconbtn fplay" title="Play latest releases" aria-label="Play ${esc(f.artist||'')}">${icon('play')}</button>`;
      const on=folKey(f)===FOL.sel; it.classList.toggle('on',on); it.setAttribute('aria-selected',String(on));
      it.onclick=()=>{ if(PHONE.matches){ folToggleInline(f,it,false); return; } folSelect(f,false); showMain(); };
      if(f.band_id){ it.draggable=true;
        it.addEventListener('dragstart',e=>{ FOL.drag={f,from:FOL.folder||''}; it.classList.add('dragging'); document.body.classList.add('fol-dragging');
          e.dataTransfer.effectAllowed='copyMove'; try{ e.dataTransfer.setData('text/plain',f.artist||''); }catch{} });
        it.addEventListener('dragend',()=>{ it.classList.remove('dragging'); document.body.classList.remove('fol-dragging'); document.querySelectorAll('.fol-folders .dropover').forEach(x=>x.classList.remove('dropover')); FOL.drag=null; }); }
      it.querySelector('.fplay').onclick=e=>{ e.stopPropagation(); if(PHONE.matches){ folToggleInline(f,it,true); return; } folSelect(f,true); showMain(); };
      it.querySelector('.funf').onclick=e=>{ e.stopPropagation(); if(f.notFollowed){ const fd=curFolder(); if(fd)folderCall({action:'remove',id:fd.id,band_id:f.band_id}).then(()=>{ renderList(); renderFolders(); toast('Removed from '+fd.name); }).catch(er=>failToast('Couldn’t remove',er)); } else unfollow(f); };
      if(f.notFollowed)it.querySelector('.funf').title='Remove from this folder';
      it.querySelector('.ffold').onclick=e=>{ e.stopPropagation(); folderMenu(e.currentTarget,f); };
      return it;
  }
  /* Phone: one accordion, like Supporters — All + every folder as groups; open a
     group to see its artists & labels; open one of those to get its releases right
     under it (the same release rows: tracks, waveform, skim, play). */
  function renderListPhone(){
    list.innerHTML=''; list.classList.add('fol-acc');
    const groups=[{id:'',name:'All you follow',ic:'star',n:folAll().length},...FOL.folders.map(fd=>({id:fd.id,name:fd.name,ic:'folder',n:(fd.members||[]).length,fd}))];
    const openId=FOL.grpOpen===false?null:(FOL.folder||'');
    groups.forEach(g=>{
      const open=openId===g.id;
      let nn=0; if(FOLNEW.map)(g.fd?(g.fd.members||[]):folAll()).forEach(m=>{ const i=folNewInfo(m); if(i&&i.unseen)nn++; });
      const gh=el('div','fol-grp'+(open?' open':'')); gh.setAttribute('role','button'); gh.tabIndex=0; gh.setAttribute('aria-expanded',String(open));
      gh.innerHTML=`<span class="fg-ic">${icon(g.ic)}</span><span class="fg-n">${esc(g.name)}</span><i class="fg-c">${g.n}</i>${nn?`<span class="fnewb" title="${nn} with new releases">${nn} new</span>`:''}${g.fd?`<button type="button" class="iconbtn fg-more" title="Folder options" aria-label="Options for ${esc(g.name)}">${icon('ellipsis')}</button>`:''}<span class="fanchev">${icon('chevron')}</span>`;
      gh.onclick=()=>{ if(open){ FOL.grpOpen=false; FOL.inline=null; renderList(); } else { FOL.grpOpen=true; FOL.inline=null; setFolder(g.id); } };
      const fm=gh.querySelector('.fg-more'); if(fm)fm.onclick=e=>{ e.stopPropagation(); folderActionsMenu(e.currentTarget,g.fd); };
      list.appendChild(gh);
      if(!open)return;
      const L=folVisible();
      if(!L.length){ const n=el('div','fol-none'); if(g.fd&&!(g.fd.members||[]).length){ n.innerHTML=`“${esc(g.name)}” is empty. <button type="button" class="btn">${icon('plus')} Add in bulk</button>`; n.querySelector('button').onclick=()=>openBulkAdd(g.fd.id); } else n.textContent='No matches.'; list.appendChild(n); return; }
      L.forEach(f=>{ const it=mkItem(f); it.classList.add('in-grp'); list.appendChild(it);
        if(FOL.inline===folKey(f)){ it.classList.add('inline-open'); it.after(main); main.classList.add('inline'); } });
    });
    const nf=el('button','btn fol-newfolder'); nf.type='button'; nf.innerHTML=icon('plus')+' New folder'; nf.onclick=()=>newFolder(); list.appendChild(nf);
  }
  function folToggleInline(f,it,play){
    const k=folKey(f);
    if(FOL.inline===k&&!play){ FOL.inline=null; it.classList.remove('inline-open'); main.classList.remove('inline'); main.remove(); return; }
    list.querySelectorAll('.fol-item.inline-open').forEach(x=>x.classList.remove('inline-open'));
    FOL.inline=k; it.classList.add('inline-open'); it.after(main); main.classList.add('inline');
    folSelect(f,play);
    setTimeout(()=>it.scrollIntoView({block:'start',behavior:MOTION.ok?'smooth':'auto'}),60);
  }
  { let qt=0; inp.oninput=()=>{ FOL.q=inp.value; clearTimeout(qt); qt=setTimeout(renderList,120); }; }   // debounced: hundreds of follows with images per keystroke
  inp.onkeydown=e=>{ if(e.key==='ArrowDown'){ e.preventDefault(); folStepArtist(1,false); } else if(e.key==='Enter'){ const L=folVisible(); if(L.length)folSelect(L[0],true); } };
  list.onkeydown=e=>{ if(e.key==='ArrowDown'||e.key==='ArrowUp'){ e.preventDefault(); e.stopPropagation(); folStepArtist(e.key==='ArrowDown'?1:-1,false); } else if(e.key==='Enter'){ e.preventDefault(); folStepArtist(0,true); } };
  FOL.ui={list,main,renderList,renderFolders,syncCtl:()=>{ nwLbl(); renderFolders(); }};
  renderList();
  if(PHONE.matches){ const k=FOL.inline; const L=folVisible(); const cur=k&&L.find(f=>folKey(f)===k); if(cur)folSelect(cur,false,true); return; }
  const L=folVisible(); const cur=L.find(f=>folKey(f)===FOL.sel)||L[0];
  if(cur)folSelect(cur,false,true);
}
// Select an artist (Shift+↑/↓, list arrows): dir -1/+1, or 0 = current.
function folStepArtist(dir,play){
  const L=folVisible(); if(!L.length)return;
  let i=L.findIndex(f=>folKey(f)===FOL.sel); i=i<0?0:Math.max(0,Math.min(L.length-1,i+dir));
  folSelect(L[i],play);
}
async function folSelect(f,autoplay,restore){
  const ui=FOL.ui; if(!ui||view.type!=='following')return;
  const key=folKey(f); FOL.sel=key; lsSet('folSel',key);
  if(f.band_id){ const prev=(folSeenMap()[String(f.band_id)]||0)/1000; if(!FOL.prevSeen||FOL.prevSeenKey!==key){ FOL.prevSeen=prev; FOL.prevSeenKey=key; }
    if(!restore||folNewInfo(f)){ folMarkSeen(f);
      const it=ui.list.querySelector(`.fol-item[data-k="${CSS.escape(key)}"]`);
      if(it){ it.classList.remove('unseen'); const b=it.querySelector('.fnewb'); if(b)b.outerHTML=folNewBadge(f)||''; }
      if(FOLNEW.map)$('heroSub').textContent=folHeroSub(); } }
  ui.list.querySelectorAll('.fol-item').forEach(x=>{ const on=x.dataset.k===key; x.classList.toggle('on',on); x.setAttribute('aria-selected',String(on)); if(on){ x.scrollIntoView({block:'nearest'}); if(!restore&&document.activeElement&&ui.list.contains(document.activeElement))x.focus({preventScroll:true}); } });
  // Coming back to the same artist (Back, re-open): keep what's loaded + what's playing.
  if(FOL.cfg&&FOL.cfg.key===key&&FOL.cfg.kind===FOL.kind){ Q.list=FOL.cfg.list; view.cfg=FOL.cfg; folRender(FOL.cfg); if(autoplay)folPlayRelease(FOL.cfg,0); return; }
  const main=ui.main; main.innerHTML=''; main.appendChild(folHead(f,null));
  const rels=el('div','fol-rels'); main.appendChild(rels); loadingBox(rels,'Loading releases…');
  if(!f.band_id){ stateBox(rels,'No Bandcamp page id for this follow.',null,'alert'); return; }
  const tok=FOL.tok=(FOL.tok||0)+1;
  let d,err; try{ d=await jget('/api/band?band_id='+encodeURIComponent(f.band_id)); }catch(e){ err=e; }
  if(tok!==FOL.tok||view.type!=='following')return;
  if(err||!d||d.ok===false){ errorBox(rels,'Couldn’t load releases: '+((d&&d.error)||errMsg(err)),()=>folSelect(f,autoplay)); return; }
  FOL.items=d.items||[]; FOL.itemsKey=key;
  folBuild(f,autoplay);
}
function folBuild(f,autoplay){
  const items=(FOL.items||[]).filter(it=>FOL.kind==='all'||(FOL.kind==='album'?it.item_type!=='track':it.item_type==='track'));
  const cfg={key:folKey(f),f,kind:FOL.kind,bandId:f.band_id,name:f.artist,discog:items,total:(FOL.items||[]).length,list:[],rel:items.map(()=>({state:'idle',idx:[]})),shown:30,els:[]};
  FOL.cfg=cfg; Q.list=cfg.list; view.cfg=cfg;
  folRender(cfg);
  folLoadFirst(cfg,autoplay);
}
async function folLoadFirst(cfg,autoplay){
  const first=[0,1,2].filter(k=>k<cfg.discog.length).map(k=>folLoadRel(cfg,k));   // in parallel — each is a Bandcamp round-trip
  if(autoplay&&first.length){ await first[0]; folPlayRelease(cfg,0); }
  await Promise.all(first);
  if(autoplay&&!cfg.rel.some(r=>r.idx.length))toast('Nothing streamable here',true);
  folPump();
}
function folHead(f,cfg){
  const h=el('div','fol-head'); const img=bigImg(f.image)||artFor({art_id:f.art_id,title:f.artist},16);
  h.style.setProperty('--fol-bg',`url("${img.replace(/["\\\n\r]/g,'')}")`);   // server URL inside url("…"): strip quote / backslash / newlines
  const n=cfg?cfg.total:null, recent=cfg?cfg.discog.filter(it=>folAge(it)<=30).length:0;
  h.innerHTML=`<img class="fh-img" src="${esc(img)}" data-ph="${esc(f.artist||'?')}" alt="">
    <div class="fh-txt"><div class="kicker">${f.notFollowed?'In your folders · not followed':f.source==='local'?'Followed in the app':'Following on Bandcamp'}</div><h2>${esc(f.artist||'—')}</h2>
      <div class="fh-sub">${esc([f.location,n!=null?`${n} release${n!==1?'s':''}`:'loading…',recent?`${recent} in the last 30 days`:''].filter(Boolean).join(' · '))}</div>
      <div class="fh-acts"></div></div>`;
  const acts=h.querySelector('.fh-acts');
  const b=(html,cls,fn,title)=>{ const x=el('button',cls); x.type='button'; x.innerHTML=html; if(title)x.title=title; x.onclick=fn; acts.appendChild(x); return x; };
  // icon-only action (label → aria-label / tip / ⓘ legend; title keeps the detail)
  const bi=(ic,lbl,cls,fn,title)=>{ const x=b(icon(ic),cls+' ico',fn,title||lbl); x.setAttribute('aria-label',lbl); x.dataset.tip=lbl; return x; };
  if(cfg){
    bi('play','Play latest','play-all',()=>folPlayRelease(cfg,0),'Play from the newest release');
    const sk=bi('next','Skim','btn skimbtn'+(SKIM.on?' on':''),()=>{ toggleSkim(); },'Skim: play a slice of every track, then move on (S)');
    sk.setAttribute('aria-pressed',String(SKIM.on));
    const lenSel=el('select','skimlen'); lenSel.title='Skim slice length'; [15,30,45,60].forEach(s=>{ const o=document.createElement('option'); o.value=s; o.textContent=s+' s'; o.selected=SKIM.len===s; lenSel.appendChild(o); });
    lenSel.onchange=()=>{ SKIM.len=+lenSel.value; saveSkim(); }; acts.appendChild(lenSel);
    const kinds=el('div','seg'); const na=cfg.total, nt=(FOL.items||[]).filter(it=>it.item_type==='track').length;
    [['all','All',na],['album','Releases',na-nt],['track','Tracks',nt]].forEach(([k,l,c])=>{ if(k!=='all'&&!c)return; const x=el('button'); x.type='button'; x.innerHTML=`${l} <span class="n">${c}</span>`; x.classList.toggle('on',FOL.kind===k); x.onclick=()=>{ if(FOL.kind===k)return; FOL.kind=k; folBuild(cfg.f,false); }; kinds.appendChild(x); });
    if(nt&&nt<na)acts.appendChild(kinds);
  }
  if(f.artistUrl)b(icon('external'),'iconbtn',()=>openExt(f.artistUrl),'Open on Bandcamp');
  if(f.artistUrl)b(icon('share'),'iconbtn',()=>shareArtist(f.artist,f.artistUrl),'Share this '+(f.is_label||/label|records|rec\b|music\b/i.test(f.artist||'')?'label':'artist / label'));
  if(f.band_id)bi('folder','Folders','btn',e=>folderMenu(e.currentTarget,f),'Put this artist/label in folders');
  const info=()=>acts.appendChild(infoBtn('Artist actions',()=>[['',acts.querySelectorAll('button')]]));
  // Follow ⇄ Following toggle (text CTA here): following opens the folder picker; unfollowing offers Undo.
  followBtn(b('','btn',null),f,true);
  info();
  return h;
}
const folAge=it=>{ const t=Date.parse(it.release_date||''); return isNaN(t)?1e9:(Date.now()-t)/86400000; };
const folDate=it=>{ const t=Date.parse(it.release_date||''); return isNaN(t)?'':new Date(t).toLocaleDateString(undefined,{day:'numeric',month:'short',year:'numeric'}); };
function folRender(cfg){
  const main=FOL.ui&&FOL.ui.main; if(!main)return;
  main.innerHTML=''; main.appendChild(folHead(cfg.f,cfg));
  const rels=el('div','fol-rels'); main.appendChild(rels); cfg.box=rels; cfg.els=[];
  if(!cfg.discog.length){ stateBox(rels,'No releases found.',null,'disc'); return; }
  for(let k=0;k<Math.min(cfg.shown,cfg.discog.length);k++)rels.appendChild(folRelEl(cfg,k));
  folMoreBtn(cfg);
  highlightPlaying();
}
function folMoreBtn(cfg){
  const old=cfg.box.querySelector('.fol-more'); if(old)old.remove();
  const left=cfg.discog.length-cfg.shown; if(left<=0)return;
  const m=el('button','btn fol-more'); m.type='button'; m.textContent=`Show ${Math.min(30,left)} more releases (${left} left)`;
  m.onclick=()=>{ const from=cfg.shown; cfg.shown+=30; for(let k=from;k<Math.min(cfg.shown,cfg.discog.length);k++)cfg.box.insertBefore(folRelEl(cfg,k),m); folMoreBtn(cfg); folPump(); };
  cfg.box.appendChild(m);
}
// Following releases you've played lose their "New" label (remembered across launches).
const FOL_PLAYED=(()=>{ try{ return new Set(JSON.parse(lsGet('folPlayed')||'[]')); }catch{ return new Set(); } })();
const folRelKey=(bandId,itemId)=>itemId?`${bandId||''}:${itemId}`:'';
function folMarkRelPlayed(t){
  const k=folRelKey(t&&t.band_id,t&&t.item_id); if(!k||FOL_PLAYED.has(k))return;
  FOL_PLAYED.add(k);
  lsSet('folPlayed',JSON.stringify([...FOL_PLAYED].slice(-3000)));
  const cfg=FOL.cfg, sec=cfg&&t._fk!=null&&cfg.els&&cfg.els[t._fk];
  if(sec&&sec.isConnected){ sec.classList.remove('fresh'); sec.querySelectorAll('.fnew').forEach(x=>x.remove()); }
}
/* One release = one row, the same template as Free Finds (rowEl: art, title, artist ·
   N tracks, badges · year · #tags, price, length, drop-down chevron for the tracklist,
   heart + ⋯). The Following extras ride along on the meta line: New / New-since-you-
   looked and the release date. The queue stays cfg.list (every loaded track, release
   order on screen: folStep); each track points at its release row (_frow) so the
   playing release is highlighted and its drop-down follows playback. */
const folDateShort=it=>{ const t=Date.parse(it.release_date||''); return isNaN(t)?'':new Date(t).toLocaleDateString(undefined,{day:'numeric',month:'short'}); };
// rowEl's data for release k (kept per release, so late info like tags sticks across redraws).
function folRelT(cfg,k){
  const it=cfg.discog[k], r=cfg.rel[k], d=r.d||{}, o=r.t||(r.t={});
  const one=it.item_type==='track';
  Object.assign(o,{title:d.title||it.title||'—', album:d.title||it.title||'', artist:d.artist||it.artist_name||cfg.name||'', artistUrl:cfg.f.artistUrl||'',
    releaseUrl:d.url||undefined, rel:d.url?{url:d.url,title:d.title||it.title}:undefined, art_id:it.art_id||d.art_id, item_id:it.item_id, item_type:one?'t':'a',
    band_id:cfg.bandId, n_tracks:one?1:(d.n_tracks||r.idx.length||undefined), year:o.year||d.year||it.year||yearOf(it.release_date)||undefined,
    _fk:k, _likeKind:'release', _dur:r.state==='ok'?(r.secs||0):null});
  if(!(o.tags&&o.tags.length))o.tags=Array.isArray(d.tags)?d.tags.slice(0,8):[];
  return o;
}
function folRelEl(cfg,k){
  const sec=el('section','frel'); cfg.els[k]=sec;
  folFillRel(cfg,k);
  return sec;
}
// (Re)draw release k's row from its load state.
function folFillRel(cfg,k){
  const sec=cfg.els[k]; if(!sec)return;
  const it=cfg.discog[k], r=cfg.rel[k], t=folRelT(cfg,k);
  const isNew=folAge(it)<=30&&!FOL_PLAYED.has(folRelKey(cfg.bandId,it.item_id));
  const relTs=Date.parse(it.release_date||'')/1000, fresh=isNew&&cfg.key===FOL.prevSeenKey&&relTs>(FOL.prevSeen||0);
  sec.classList.toggle('fresh',fresh); sec.classList.toggle('loaded',r.state==='ok'); sec.classList.toggle('dead',r.state==='empty');
  const old=sec.querySelector(':scope > .trow'), hadDrop=!!(old&&old._drop&&!old._drop.classList.contains('auto'));
  if(old&&old._drop)closeRelDrop(old,true);
  const row=rowEl(t,k); row.classList.add('folrow');
  // the release's price (one cached check per release, once its page URL is known)
  if(t.releaseUrl){ const put=info=>{ if(info&&('free' in info))fillPrice(t._row,info); };
    const P=PRICES[t.releaseUrl]; if(P&&'n_tracks' in P)queueMicrotask(()=>put(P)); else priceOf(t.releaseUrl).then(put); }
  const m=row.querySelector(':scope > .ti > .meta');
  const lead=(fresh?'<span class="fnew hot" title="New since you last looked">New</span>':isNew?'<span class="fnew" title="Out in the last 30 days">New</span>':'')
    +(folDateShort(it)?`<span class="rdate" title="Released ${esc(folDate(it))}">${esc(folDateShort(it))}</span>`:'')
    +(r.state==='empty'?'<span class="reason">Not streamable here — open it on Bandcamp</span>':r.state==='loading'?'<span class="rwait">Loading…</span>':'')
    +(it.artist_name&&it.artist_name!==cfg.name?`<span class="rby">${esc(it.artist_name)}</span>`:'');
  if(m&&lead)m.insertAdjacentHTML('afterbegin',lead);
  const first=()=>{ const i=r.idx[0]; return i!=null?cfg.list[i]:null; };
  row.querySelector('.artwrap').onclick=()=>folPlayRelease(cfg,k);
  row.querySelector('.tt').onclick=()=>folPlayRelease(cfg,k);
  // track-level actions act on the release's first track; download = the whole release
  const via=(cls,fn)=>{ const b=row.querySelector('.acts > .'+cls); if(b)b.onclick=e=>{ e.stopPropagation(); const f=first(); if(f)fn(f,e.currentTarget); else toast('Not streamable — open it on Bandcamp',true); }; };
  via('lk',(f,b)=>toggleLike(f,b,'release'));   // the heart likes the release (wishlist), as before
  via('dl',f=>download({...f,_full:true}));
  via('addpl',(f,b)=>addToPlaylistMenu(b,f));
  via('tagbtn',(f,b)=>tagMenu(b,f));
  via('shr',f=>shareRelease(f));
  // Before its tracks are loaded a release has no URL yet: load it, then run the action on the redrawn row.
  row.querySelector('.acts').addEventListener('click',async e=>{
    const b=e.target.closest('button'); if(!b||r.state==='ok'||b.matches('.morebtn,.rpause,.rskim'))return;
    e.stopPropagation(); e.preventDefault();
    await folLoadRel(cfg,k);
    if(r.state!=='ok'){ toast('Not streamable — open it on Bandcamp',true); return; }
    const cls=[...b.classList].find(c=>c!=='iconbtn'&&c!=='on'), nb=cls&&t._row&&t._row.querySelector('.acts > .'+cls);
    if(nb&&nb!==b)nb.click();
  },true);
  r.idx.forEach(i=>{ const x=cfg.list[i]; if(x)x._frow=row; });
  if(old)old.replaceWith(row); else sec.prepend(row);
  // the playing release (re-drawn after a load) keeps its highlight + equalizer
  const cur=curTrack();
  if(cur&&PQ.cfg===cfg&&cur._fk===k){ row.classList.add('playing'); const aw=row.querySelector('.artwrap'); if(aw)aw.insertAdjacentHTML('beforeend',EQ_HTML); queueMicrotask(syncAlbumDrop); }
  else if(hadDrop&&r.state==='ok')openRelDrop(row,t,false);
  // price chip + any tags / year the tralbum data lacked: one cached release-page check
  if(r.state==='ok'&&t.releaseUrl)priceOf(t.releaseUrl).then(info=>{ if(t._row!==row||!info)return;
    if(!t.free_kind)fillPrice(row,info);
    fillTrackCount(t,info.n_tracks); fillRelInfo(t,info); });
}
async function folLoadRel(cfg,k){
  const r=cfg.rel[k]; if(!r)return;
  if(r.state==='ok'||r.state==='empty')return;
  if(r.p)return r.p;
  r.state='loading'; folFillRel(cfg,k);
  r.p=(async()=>{
    const it=cfg.discog[k];
    let d; try{ d=await jget('/api/tralbum?band_id='+cfg.bandId+'&id='+it.item_id+'&type='+(it.item_type==='track'?'t':'a')); }catch{ d=null; }
    if(!d||!d.ok){ r.state='empty'; folFillRel(cfg,k); return; }
    r.d=d;
    const seen=new Set(cfg.list.map(t=>t.stream)); let secs=0;
    const nt=d.n_tracks||(d.tracks||[]).length, year=d.year||it.year||yearOf(it.release_date)||undefined;
    for(const tr of (d.tracks||[])){
      if(!tr.stream||seen.has(tr.stream))continue; seen.add(tr.stream);
      const t={title:tr.title, artist:(d.artist||it.artist_name||cfg.name), album:d.title||it.title, stream:tr.stream, duration:tr.duration, track_num:tr.track_num,
        releaseUrl:d.url, artistUrl:cfg.f.artistUrl||'', art_id:(it.art_id||d.art_id), rel:{url:d.url,title:d.title}, item_id:it.item_id,
        item_type:(it.item_type==='track'?'t':'a'), band_id:cfg.bandId, _fk:k, n_tracks:nt, track_id:tr.track_id||undefined, tags:d.tags||[], year};
      secs+=tr.duration||0; r.idx.push(cfg.list.length); cfg.list.push(t);
    }
    // the drop-down reads this tracklist instead of fetching the release page again
    if(d.url&&r.idx.length&&!ALBUM_DONE[d.url]){
      const done={ok:true,_at:Date.now(),title:d.title||it.title,artist:d.artist||cfg.name,item_id:it.item_id,item_type:(it.item_type==='track'?'t':'a'),band_id:cfg.bandId,
        art_id:d.art_id,tags:d.tags||[],year,tracks:r.idx.map(i=>{ const x=cfg.list[i]; return {num:x.track_num,title:x.title,duration:x.duration,stream:x.stream,track_id:x.track_id}; })};
      ALBUM_DONE[d.url]=done; ALBUM_TRACKS[d.url]=Promise.resolve(done); capObj(ALBUM_DONE,ALBUM_CACHE_CAP); capObj(ALBUM_TRACKS,ALBUM_CACHE_CAP);
    }
    r.secs=secs; r.state=r.idx.length?'ok':'empty';
    if(cfg===FOL.cfg&&view.type==='following')folFillRel(cfg,k);
  })();
  try{ await r.p; } finally{ r.p=null; }
}
// A drop-down track line in Following plays inside the Following queue (release order, folStep).
function folDropPlay(tr){
  const cfg=FOL.cfg; if(view.type!=='following'||!cfg||!tr)return false;
  const i=cfg.list.findIndex(x=>sameTrk(x,tr)); if(i<0)return false;
  ALBUM_DROP_OPEN=true; Q.list=cfg.list; view.cfg=cfg; play(i); return true;
}
// Keep loading tracks for releases that are (nearly) on screen.
let _folPumping=false;
async function folPump(){
  if(_folPumping)return; _folPumping=true;
  try{
    const sc=document.querySelector('.main');
    for(let guard=0;guard<40;guard++){
      const cfg=FOL.cfg; if(!cfg||view.type!=='following'||!sc)break;
      const lim=Math.min(cfg.shown,cfg.discog.length); let k=cfg.rel.findIndex((r,j)=>j<lim&&r.state==='idle'); if(k<0)break;
      const sec=cfg.els[k]; if(!sec||!sec.isConnected)break;
      if(sec.getBoundingClientRect().top>sc.getBoundingClientRect().bottom+700)break;
      await folLoadRel(cfg,k);
    }
  } finally{ _folPumping=false; }
}
{ const sc=document.querySelector('.main'); let tm=null; if(sc)sc.addEventListener('scroll',()=>{ if(view.type!=='following'||tm)return; tm=setTimeout(()=>{ tm=null; folPump(); },150); },{passive:true}); }
async function folPlayRelease(cfg,k){
  ALBUM_DROP_OPEN=false;  // play one track; the tracklist opens only when its arrow is tapped
  if(cfg.rel[k]&&cfg.rel[k].state!=='ok')await folLoadRel(cfg,k);
  for(let j=k;j<cfg.discog.length;j++){ const r=cfg.rel[j]; if(r.state!=='ok'&&r.state!=='empty')await folLoadRel(cfg,j); if(r.idx.length){ if(view.cfg===cfg){ Q.list=cfg.list; play(r.idx[0]); } else { PQ.list=cfg.list; PQ.type='following'; PQ.cfg=cfg; _go(r.idx[0]); } return; } }
}
// Queue order for Following = release order on screen (releases may load out of order).
// dir +1/-1; byRelease jumps to the first track of the next/previous release.
async function folStep(dir,byRelease){
  const cfg=PQ.cfg, t=curTrack(); if(!cfg||!cfg.rel||!t)return false;
  const k=t._fk, r=cfg.rel[k]; if(!r)return false;
  const j=r.idx.indexOf(PQ.i);
  if(!byRelease){ const nj=j+dir; if(nj>=0&&nj<r.idx.length){ _go(r.idx[nj]); return true; } }
  if(byRelease&&dir<0&&j>0&&audio.currentTime>3){ _go(r.idx[0]); return true; }   // [ restarts the release first
  for(let k2=k+dir;k2>=0&&k2<cfg.discog.length;k2+=dir){
    const r2=cfg.rel[k2];
    if(r2.state!=='ok'&&r2.state!=='empty')await folLoadRel(cfg,k2);   // off-screen releases load too
    if(curTrack()!==t)return true;   // user moved on while we were loading
    if(r2.idx.length){ _go(dir>0||byRelease?r2.idx[0]:r2.idx[r2.idx.length-1]); return true; }
  }
  if(dir>0&&Q.repeat){ const r0=cfg.rel.find(x=>x.idx.length); if(r0){ _go(r0.idx[0]); return true; } }
  return true;
}
// Generic release jump for other queues: first track of the next / previous release.
function stepRelease(dir){
  if(!PQ.list.length||PQ.i<0)return;
  if(PQ.type==='following'&&PQ.cfg&&PQ.cfg.rel){ folStep(dir,true); return; }
  const u=(PQ.list[PQ.i]||{}).releaseUrl; let i=PQ.i;
  if(dir>0){ while(i<PQ.list.length&&PQ.list[i].releaseUrl===u)i++; while(i<PQ.list.length&&PQ.list[i]._dead)i++; if(i<PQ.list.length)_go(i); else next(); }
  else { while(i>0&&PQ.list[i-1].releaseUrl===u)i--; if(i===PQ.i||audio.currentTime<=3){ i--; if(i<0)return; const u2=PQ.list[i].releaseUrl; while(i>0&&PQ.list[i-1].releaseUrl===u2)i--; } _go(i); }
}
function folHideRelease(u){
  const cfg=FOL.cfg; if(!cfg)return;
  cfg.rel.forEach((r,k)=>{ if(r.idx.some(i=>cfg.list[i].releaseUrl===u)){ r.idx=[]; r.state='empty'; const s=cfg.els[k]; if(s)s.remove(); } });
}

/* ---------- Following folders: your own groups of artists & labels ---------- */
FOL.folders=[]; FOL.folder=lsGet('folFolder')||'';
const curFolder=()=>FOL.folders.find(x=>x.id===FOL.folder)||null;
async function loadFolders(){ try{ const d=await jget('/api/folders'); FOL.folders=(d&&d.folders)||[]; }catch{ FOL.folders=FOL.folders||[]; } if(FOL.folder&&!curFolder())FOL.folder=''; }
async function folderCall(body){
  const d=await jpost('/api/folders',body); if(!d||d.ok===false)throw new Error((d&&d.error)||'not saved');
  FOL.folders=d.folders||FOL.folders; if(FOL.folder&&!curFolder())setFolder('',true); return d;
}
function setFolder(id,quiet){ FOL.folder=id||''; lsSet('folFolder',FOL.folder); if(!quiet&&view.type==='following'&&FOL.ui){ FOL.ui.renderFolders(); FOL.ui.renderList(); } }
// Folder members, shown with the live follow data when you follow them (else as stored).
function folderMembers(fd){
  const by=new Map(folAll().map(f=>[String(f.band_id||''),f]));
  return (fd.members||[]).map(m=>by.get(String(m.band_id))||{...m,source:'folder',notFollowed:true});
}
async function newFolder(thenAdd){
  const n=await askText({title:'New folder',body:thenAdd?`Create a folder and put <b>${esc(thenAdd.artist||'')}</b> in it.`:'Group artists &amp; labels you follow — by sound, by DJ, by mood.',
    icon:'folder',ok:'Create folder',placeholder:'e.g. Organic house, Late-night, Adrian CT picks',validate:v=>folderNameTaken(v)}); if(!n)return null;
  try{ const d=await folderCall({action:'create',name:n.trim()}); toast(`Folder “${n.trim()}” ready`);
    if(thenAdd)await folderCall({action:'add',id:d.id,members:[thenAdd].map(folMember)});
    setFolder(d.id); return d.id; }
  catch(e){ failToast('Couldn’t create the folder',e); return null; }
}
/* Drag an artist from the list onto a folder chip: from a folder it MOVES there
   (hold ⌥ Option to copy instead); from All it's added. Dropping on "All" takes
   it out of the folder you dragged it from. */
function folDropTarget(chipEl,fd){
  const ok=()=>{ const d=FOL.drag; if(!d)return false; if(fd)return d.from!==fd.id; return !!d.from; };
  chipEl.addEventListener('dragenter',e=>{ if(!ok())return; e.preventDefault(); chipEl.classList.add('dropover'); });
  chipEl.addEventListener('dragover',e=>{ if(!ok())return; e.preventDefault(); const copy=e.altKey||!FOL.drag.from; e.dataTransfer.dropEffect=fd?(copy?'copy':'move'):'move';
    chipEl.dataset.dropHint=fd?(copy?'Add here':'Move here'):'Remove from folder'; });
  chipEl.addEventListener('dragleave',e=>{ if(!chipEl.contains(e.relatedTarget))chipEl.classList.remove('dropover'); });
  chipEl.addEventListener('drop',async e=>{
    e.preventDefault(); chipEl.classList.remove('dropover'); const d=FOL.drag; if(!d||!ok())return;
    const f=d.f, src=FOL.folders.find(x=>x.id===d.from), copy=e.altKey;
    try{
      if(fd){
        const already=(fd.members||[]).some(m=>String(m.band_id)===String(f.band_id));
        if(!already)await folderCall({action:'add',id:fd.id,members:[folMember(f)]});
        if(src&&!copy)await folderCall({action:'remove',id:src.id,band_id:f.band_id});
        toast(src&&!copy?`Moved ${f.artist} to ${fd.name}`:(already?`${f.artist} is already in ${fd.name}`:`Added ${f.artist} to ${fd.name}`),false,
          {label:'Undo',fn:async()=>{ try{ if(!already)await folderCall({action:'remove',id:fd.id,band_id:f.band_id}); if(src&&!copy)await folderCall({action:'add',id:src.id,members:[folMember(f)]}); FOL.ui&&(FOL.ui.renderFolders(),FOL.ui.renderList()); }catch(er){ failToast('Couldn’t undo',er); } }});
      } else if(src){
        await folderCall({action:'remove',id:src.id,band_id:f.band_id});
        toast(`Removed ${f.artist} from ${src.name}`,false,{label:'Undo',fn:async()=>{ try{ await folderCall({action:'add',id:src.id,members:[folMember(f)]}); FOL.ui&&(FOL.ui.renderFolders(),FOL.ui.renderList()); }catch(er){ failToast('Couldn’t undo',er); } }});
      }
      if(FOL.ui){ FOL.ui.renderFolders(); FOL.ui.renderList(); }
    }catch(er){ failToast('Couldn’t update the folder',er); }
  });
}
const folMember=f=>({band_id:f.band_id,artist:f.artist,artistUrl:f.artistUrl||'',image:f.image||null});
// Menu: put one artist/label in (or out of) folders.
function folderMenu(anchor,f){
  const m=newMenu();
  if(!f.band_id){ m.innerHTML='<div style="padding:8px 12px;color:var(--c-text-2);font-size:12px">No Bandcamp id for this one.</div>'; }
  FOL.folders.forEach(fd=>{ const inIt=(fd.members||[]).some(x=>String(x.band_id)===String(f.band_id));
    const b=el('button'); b.innerHTML=`${icon(inIt?'check':'folder')} ${esc(fd.name)} <span style="margin-left:auto;color:var(--c-text-3)">${(fd.members||[]).length}</span>`;
    b.onclick=async()=>{ closeMenu(); try{ await folderCall(inIt?{action:'remove',id:fd.id,band_id:f.band_id}:{action:'add',id:fd.id,members:[folMember(f)]});
      toast(inIt?`Removed from ${fd.name}`:`Added to ${fd.name}`); if(FOL.ui){ FOL.ui.renderFolders(); if(FOL.folder===fd.id)FOL.ui.renderList(); } }catch(e){ failToast('Couldn’t update the folder',e); } };
    m.appendChild(b); });
  const nb=el('button'); nb.innerHTML=icon('plus')+' New folder…'; nb.style.color='var(--c-accent)'; nb.onclick=()=>{ closeMenu(); newFolder(f.band_id?f:null); }; m.appendChild(nb);
  document.body.appendChild(m); placeMenu(m,anchor); const first=m.querySelector('button'); if(first)first.focus();
}
function folderActionsMenu(anchor,fd){
  const m=newMenu();
  const add=(ic,label,fn,danger)=>{ const b=el('button'); b.innerHTML=icon(ic)+' '+label; if(danger)b.style.color='var(--c-danger)'; b.onclick=()=>{ closeMenu(); fn(); }; m.appendChild(b); };
  add('plus','Add artists & labels in bulk…',()=>openBulkAdd(fd.id));
  add('pencil','Rename…',async()=>{ const n=await askText({title:'Rename folder',icon:'folder',ok:'Rename',value:fd.name,validate:v=>folderNameTaken(v,fd.id)}); if(!n||n===fd.name)return; try{ await folderCall({action:'rename',id:fd.id,name:n.trim()}); FOL.ui&&FOL.ui.renderFolders(); }catch(e){ failToast('Couldn’t rename',e); } });
  add('x','Delete folder (keeps your follows)',async()=>{ if(!(await askConfirm({title:`Delete the folder “${fd.name}”?`,body:`Its ${(fd.members||[]).length} artists &amp; labels stay followed — only the folder goes.`,ok:'Delete folder',danger:true})))return; try{ await folderCall({action:'delete',id:fd.id}); setFolder(''); toast('Folder deleted'); }catch(e){ failToast('Couldn’t delete',e); } },true);
  document.body.appendChild(m); placeMenu(m,anchor);
}

/* ---------- Follow toggle on discography pages + folder picker ----------
   The artist / label page, a release page and the Following detail carry one Follow ⇄
   Following toggle (user-plus / user-check). Signed in it's a Bandcamp follow
   (/api/bc_follow), else an in-app follow (/api/follows): the same split the Following
   page lists (bands / local) and unfollow() / refollow() use. Following opens folderPick():
   a checkbox per folder (an artist can sit in several), "No folder", an inline New folder,
   applied together with Done via /api/folders. Every toast offers Undo (a fresh follow's
   Undo unfollows and takes it back out of the folders it was just put in). */
const FOLLOW_BTNS=new Set();
const followOnBc=s=>!!(s&&s.band_id)&&!!((ACCOUNT&&ACCOUNT.logged_in)||(FOL.data&&FOL.data.signed_in));
let _folDataP=null;
function ensureFollowData(){   // who you follow (the Following page's data, cached server-side)
  if(FOL.data)return Promise.resolve(FOL.data);
  return _folDataP||(_folDataP=jget('/api/following').then(d=>{ if(!FOL.data&&d&&d.ok!==false)FOL.data=d; return FOL.data; }).catch(()=>null).finally(()=>{ _folDataP=null; }));
}
function followOf(s){   // the follow entry for an artist/label, or null
  if(!s)return null;
  const bid=String(s.band_id||''), u=s.artistUrl?bandRoot(s.artistUrl):'';
  const hit=x=>!!x&&((!!bid&&String(x.band_id||'')===bid)||(!!u&&!!x.artistUrl&&bandRoot(x.artistUrl)===u));
  const f=folAll().find(hit); if(f)return f;
  const l=(FOLLOWS||[]).find(hit); return l?{...l,source:'local'}:null;
}
const followSubjOf=s=>({band_id:s.band_id||null,artist:s.artist||s.name||'',artistUrl:s.artistUrl||'',image:s.image||null,art_id:s.art_id||null});
function syncFollowBtn(b){
  const s=b._fs, f=followOf(s), on=!!f, name=s.artist||'this artist', lbl=on?'Following':'Follow';
  b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on));
  b.innerHTML=icon(on?'userCheck':'userPlus')+(b._txt||b.classList.contains('ico')?' '+lbl:'');   // hero .ico keeps its words in the DOM at font-size 0
  b.setAttribute('aria-label',on?`Following ${name} — tap to unfollow`:`Follow ${name}`);
  b.title=on?`Following ${f.source==='local'?'in the app':'on Bandcamp'} — tap to unfollow`:`Follow ${followOnBc(s)?'on Bandcamp':'in the app'}, then pick folders`;
  b.dataset.tip=lbl; b.dataset.state=on?(f.source==='local'?'Following in the app':'Following on Bandcamp'):'Not followed';
}
function syncFollowBtns(){ FOLLOW_BTNS.forEach(b=>{ if(!b.isConnected){ FOLLOW_BTNS.delete(b); return; } syncFollowBtn(b); }); }
// Turn a button into the Follow toggle for artist/label `s` ({band_id, artist, artistUrl, image?, art_id?}).
function followBtn(b,s,withText){
  b._fs=followSubjOf(s); b._txt=!!withText; b.classList.add('followbtn');
  b.onclick=e=>{ e.stopPropagation(); followToggle(b); };
  FOLLOW_BTNS.add(b); syncFollowBtn(b);
  if(!FOL.data)ensureFollowData().then(()=>{ if(b.isConnected)syncFollowBtn(b); });
  return b;
}
async function followToggle(b){
  if(b._busy)return; b._busy=true; b.classList.add('busy');
  try{
    await ensureFollowData();
    const s=b._fs, f=followOf(s);
    if(f){ await unfollow(f); return; }   // toast with Undo (refollow)
    const nf=await followSubj(s); if(!nf)return;
    toast(`Following ${nf.artist||'it'}`,false,{label:'Undo',fn:()=>undoFollow(nf,[],[])});
    if(view.type==='following'&&FOL.ui&&FOL.cfg&&FOL.cfg.key===folKey(nf)){ FOL.cfg.f=followOf(nf)||nf; folSelect(FOL.cfg.f,false); }   // Following detail: redraw its header
    const a=b.isConnected?b:document.querySelector('.fol-head .followbtn');
    folderPick(a,nf,{fresh:true});
  }finally{ b._busy=false; b.classList.remove('busy'); syncFollowBtns(); }
}
async function followSubj(s){
  const onBc=followOnBc(s), name=s.artist||'this artist';
  try{
    const d=onBc?await jpost('/api/bc_follow',{action:'follow',band_id:s.band_id,artistUrl:s.artistUrl||''})
               :await jpost('/api/follows',{action:'add',track:{artist:name,artistUrl:s.artistUrl||'',art_id:s.art_id,band_id:s.band_id,source:'local'}});
    if(!d||d.ok===false)throw new Error((d&&d.error)||'not acknowledged');
    if(d.follows){ FOLLOWS=d.follows; syncFollowNav(); }
    MYFEED.data=null; FOLNEW.map=null;
    const f={...s,artist:name,source:onBc?'bandcamp':'local'};
    if(FOL.data){ const k=onBc?'bands':'local', L=FOL.data[k]||(FOL.data[k]=[]); if(!L.some(x=>folKey(x)===folKey(f)))L.unshift(f); }
    if(view.type==='following'&&FOL.ui){ FOL.ui.renderList(); $('heroSub').textContent=folHeroSub(); }
    syncFollowBtns(); return f;
  }catch(e){ failToast('Couldn’t follow '+name,e); return null; }
}
// Undo for the follow toggle / picker: unfollow (when `unfollowToo`), take it out of `added`, put it back in `removed`.
async function undoFollow(f,added,removed,keepFollow){
  const name=f.artist||'this artist';
  try{
    if(!keepFollow){
      const onBc=f.source!=='local'&&!!f.band_id;
      const d=onBc?await jpost('/api/bc_follow',{action:'unfollow',band_id:f.band_id,artistUrl:f.artistUrl||''})
                 :await jpost('/api/follows',{action:'remove',key:(f.artistUrl||f.artist)});
      if(!d||d.ok===false)throw new Error((d&&d.error)||'not acknowledged');
      if(d.follows){ FOLLOWS=d.follows; syncFollowNav(); }
      MYFEED.data=null; folDrop(f);
    }
    for(const id of added||[])await folderCall({action:'remove',id,band_id:f.band_id});
    for(const id of removed||[])await folderCall({action:'add',id,members:[folMember(f)]});
    if(view.type==='following'&&FOL.ui){ FOL.ui.renderFolders(); FOL.ui.renderList(); }
    syncFollowBtns();
    toast(keepFollow?'Folders restored':`Not following ${name}`+((added||[]).length?' · taken out of the folders':''));
  }catch(e){ failToast('Couldn’t undo',e); }
}
/* The folder picker: compact popover (a bottom sheet on phones, via the .menu sheet CSS).
   One checkbox per folder, pre-checked where the artist already is; "No folder" clears
   them; New folder creates one and ticks it. Nothing changes until Done (one Undo). */
async function folderPick(anchor,f,o){
  o=o||{};
  if(!f||!f.band_id)return;   // folders hold Bandcamp ids
  await loadFolders();
  closeMenu(); const m=el('div','menu cartpick folpick'); _menu=m; m.setAttribute('role','dialog'); m.setAttribute('aria-label','Choose folders');
  const name=f.artist||'this artist', bid=String(f.band_id);
  const isIn=fd=>(fd.members||[]).some(x=>String(x.band_id)===bid);
  const staged=new Map();   // folder id -> wanted (absent: as it is)
  const want=fd=>staged.has(fd.id)?staged.get(fd.id):isIn(fd);
  const hdr=el('div','menuhdr'); hdr.textContent=o.fresh?'Followed · add to folders?':'Folders'; m.appendChild(hdr);
  const who=el('div','cp-who'); who.innerHTML=`<b>${esc(name)}</b><span>${esc(o.fresh?(f.source==='local'?'Following in the app':'Following on Bandcamp'):'Pick one or more folders')}</span>`; m.appendChild(who);
  const list=el('div','cp-list'); list.setAttribute('role','group'); list.setAttribute('aria-label','Folders'); m.appendChild(list);
  const nw=el('div','cp-new'); nw.innerHTML=`<input type="text" maxlength="80" placeholder="New folder…" aria-label="New folder name"><button type="button" class="cp-create">${icon('plus')}Create</button>`; m.appendChild(nw);
  const foot=el('div','cp-foot'); m.appendChild(foot);
  const inp=nw.querySelector('input'), cb=nw.querySelector('.cp-create');
  const create=async()=>{ const nm=inp.value.trim(); if(!nm){ inp.focus(); return; }
    const have=FOL.folders.find(x=>x.name.trim().toLowerCase()===nm.toLowerCase());
    if(have){ staged.set(have.id,true); inp.value=''; draw(have.id); return; }
    cb.disabled=true;
    try{ const d=await folderCall({action:'create',name:nm}); inp.value=''; staged.set(d.id,true); draw(d.id); }
    catch(e){ failToast('Couldn’t create the folder',e); } finally{ cb.disabled=false; } };
  cb.onclick=e=>{ e.stopPropagation(); create(); };
  inp.onkeydown=e=>{ e.stopPropagation(); if(e.key==='Enter'){ e.preventDefault(); create(); } else if(e.key==='Escape')closeMenu(); };
  const fname=id=>{ const x=FOL.folders.find(fd=>fd.id===id); return x?x.name:''; };
  const names=ids=>ids.map(fname).filter(Boolean).join(', ');
  const apply=async()=>{
    const adds=[], rems=[];
    FOL.folders.forEach(fd=>{ if(!staged.has(fd.id))return; const w=staged.get(fd.id), was=isIn(fd); if(w&&!was)adds.push(fd.id); else if(!w&&was)rems.push(fd.id); });
    closeMenu();
    if(!adds.length&&!rems.length)return;
    try{
      for(const id of adds)await folderCall({action:'add',id,members:[folMember(f)]});
      for(const id of rems)await folderCall({action:'remove',id,band_id:f.band_id});
      if(view.type==='following'&&FOL.ui){ FOL.ui.renderFolders(); FOL.ui.renderList(); }
      const what=[adds.length?(o.fresh?'in ':'added to ')+names(adds):'',rems.length?'removed from '+names(rems):''].filter(Boolean).join(' · ');
      toast(o.fresh?`Following ${name} · ${what}`:`${name}: ${what}`,false,{label:'Undo',fn:()=>undoFollow(f,adds,rems,!o.fresh)});
    }catch(e){ failToast('Couldn’t update the folders',e); }
  };
  function draw(fresh){
    list.innerHTML='';
    const none=!FOL.folders.some(want);
    const nb=el('button','cp-cart cp-none '+(none?'on':'off')); nb.type='button'; nb.setAttribute('role','menuitemradio'); nb.setAttribute('aria-checked',String(none));
    nb.innerHTML=`<span class="cp-box">${none?icon('check',2.5):''}</span><span class="cp-name">No folder</span><span class="cp-meta">${o.fresh?'just follow':''}</span>`;
    nb.onclick=e=>{ e.stopPropagation(); FOL.folders.forEach(fd=>staged.set(fd.id,false)); draw(); };
    list.appendChild(nb);
    FOL.folders.forEach(fd=>{ const on=want(fd);
      const b=pickerCheck(on?'on':'off',icon('folder')+esc(fd.name),(fd.members||[]).length,fd.id===fresh?' fresh':'');
      b.onclick=e=>{ e.stopPropagation(); staged.set(fd.id,!on); draw(); };
      list.appendChild(b); });
    if(!FOL.folders.length){ const e=el('div','fp-empty'); e.textContent='No folders yet — name one below.'; list.appendChild(e); }
    foot.innerHTML='';
    const changed=FOL.folders.some(fd=>staged.has(fd.id)&&staged.get(fd.id)!==isIn(fd));
    const ob=el('button','cp-link'); ob.type='button'; ob.innerHTML=icon('star')+'Open Following'; ob.onclick=e=>{ e.stopPropagation(); closeMenu(); navTo(()=>openFollowing(false)); };
    if(view.type!=='following')foot.appendChild(ob); else foot.appendChild(el('span','cp-link'));
    const done=el('button','cp-done'); done.type='button'; done.textContent=changed?'Done':(o.fresh?'Skip':'Close'); done.onclick=e=>{ e.stopPropagation(); apply(); }; foot.appendChild(done);
  }
  draw();
  document.body.appendChild(m); placePicker(m,anchor,true);
  if(!PHONE.matches){ const x=m.querySelector('.cp-cart:not(.cp-none)')||m.querySelector('.cp-cart'); if(x)x.focus(); }
  return m;
}

/* ---------- bulk add: paste names → review matches → follow + file into a folder ---------- */
const BULK={rows:[],busy:false};
function bulkModal(){
  let m=$('bulkModal'); if(m)return m;
  m=el('div','modal'); m.id='bulkModal';
  m.innerHTML=`<div class="box bulkbox" role="dialog" aria-modal="true" aria-labelledby="bulkTitle">
    <h2 id="bulkTitle">Add artists &amp; labels</h2>
    <p>Paste names separated by commas or new lines. You'll see the Bandcamp page each one matches before anything is followed.</p>
    <div class="bulkgrid">
      <div><label for="bulkFolder">Folder</label><select id="bulkFolder"></select></div>
      <div id="bulkNewWrap"><label for="bulkNewName">New folder name</label><input id="bulkNewName" placeholder="e.g. Organic house labels"></div>
    </div>
    <div style="margin-top:10px"><label for="bulkNames">Names</label><textarea id="bulkNames" rows="6" placeholder="Heimlich Musik, Global Hybrid Records&#10;Cosmovision Records"></textarea></div>
    <label class="bulkchk"><input type="checkbox" id="bulkFollow" checked> Also follow them on Bandcamp (so their releases reach My Feed)</label>
    <div id="bulkList" class="bulklist"></div>
    <div class="bulkfoot"><span id="bulkStatus" class="bulkstatus" role="status"></span>
      <button type="button" class="ghost" id="bulkClose">Close</button>
      <button type="button" class="ghost" id="bulkFind">${icon('search')} Find matches</button>
      <button type="button" class="go" id="bulkAdd" disabled>Add</button></div>
  </div>`;
  document.body.appendChild(m);
  m.addEventListener('mousedown',e=>{ if(e.target===m&&!BULK.busy)closeModal('bulkModal'); });
  $('bulkClose').onclick=()=>{ if(!BULK.busy)closeModal('bulkModal'); };
  $('bulkFolder').onchange=()=>{ $('bulkNewWrap').style.display=$('bulkFolder').value==='__new'?'':'none'; };
  $('bulkFind').onclick=bulkFind;
  $('bulkAdd').onclick=bulkApply;
  $('bulkNames').addEventListener('keydown',e=>{ if(e.key==='Enter'&&(e.metaKey||e.ctrlKey)){ e.preventDefault(); bulkFind(); } });
  return m;
}
function openBulkAdd(folderId){
  bulkModal();
  const sel=$('bulkFolder'); sel.innerHTML='';
  const o0=document.createElement('option'); o0.value=''; o0.textContent='No folder — just follow'; sel.appendChild(o0);
  FOL.folders.forEach(fd=>{ const o=document.createElement('option'); o.value=fd.id; o.textContent=`${fd.name} (${(fd.members||[]).length})`; sel.appendChild(o); });
  const on=document.createElement('option'); on.value='__new'; on.textContent='New folder…'; sel.appendChild(on);
  sel.value=folderId||(FOL.folder||'__new'); $('bulkNewWrap').style.display=sel.value==='__new'?'':'none';
  BULK.rows=[]; $('bulkList').innerHTML=''; $('bulkStatus').textContent=''; $('bulkAdd').disabled=true; $('bulkAdd').textContent='Add';
  openModal('bulkModal'); setTimeout(()=>$('bulkNames').focus(),0);
}
const bulkNames=txt=>{ const seen=new Set(); return String(txt||'').split(/[,\n;]+/).map(s=>s.replace(/\s+/g,' ').trim()).filter(s=>s&&!seen.has(s.toLowerCase())&&seen.add(s.toLowerCase())); };
async function bulkFind(){
  const names=bulkNames($('bulkNames').value); if(!names.length){ toast('Paste some names first',true); return; }
  const st=$('bulkStatus'), list=$('bulkList'); st.innerHTML=`<span class="spin" aria-hidden="true"></span> Matching ${names.length} name${names.length>1?'s':''} on Bandcamp…`;
  $('bulkFind').disabled=true; $('bulkAdd').disabled=true; list.innerHTML='';
  let d; try{ d=await jpost('/api/resolve_bands',{names}); }catch(e){ st.textContent='Couldn’t search Bandcamp: '+errMsg(e); $('bulkFind').disabled=false; return; }
  $('bulkFind').disabled=false;
  const followed=new Set(folAll().map(f=>String(f.band_id||'')));
  BULK.rows=(d.results||[]).map(r=>({...r,pick:(r.confidence==='exact'||r.confidence==='close')?r.match:null,followed:false,state:''}));
  BULK.rows.forEach(r=>{ if(r.pick)r.followed=followed.has(String(r.pick.band_id)); });
  bulkRender();
}
function bulkRender(){
  const list=$('bulkList'); list.innerHTML='';
  const followed=new Set(folAll().map(f=>String(f.band_id||'')));
  const CONF={exact:['ok','Exact match'],close:['ok','Close match'],ambiguous:['warn','Several pages have this name — check it'],weak:['warn','Not sure — check it'],none:['bad','Not found'],error:['bad','Search failed']};
  BULK.rows.forEach(r=>{
    const row=el('div','bulkrow'+(r.pick?'':' off')); const [cls,tip]=CONF[r.confidence]||CONF.none;
    const p=r.pick; if(p)r.followed=followed.has(String(p.band_id));
    row.innerHTML=`<span class="bconf ${cls}" title="${esc(tip)}"></span>
      <div class="bq"><div class="bn">${esc(r.name)}</div><div class="bt">${esc(tip)}</div></div>
      ${p?`<img src="${esc(p.image||artFor({title:p.artist}))}" data-ph="${esc(p.artist)}" alt="">`:'<span class="bimg"></span>'}
      <div class="bm"><select aria-label="Bandcamp page for ${esc(r.name)}"></select>${p&&p.artistUrl?`<a href="#" class="bu" title="Open on Bandcamp">${esc(p.artistUrl.replace(/^https?:\/\//,''))}</a>`:''}</div>
      <span class="bstate">${r.state||(p&&r.followed?'<span class="muted">already following</span>':'')}</span>`;
    const sel=row.querySelector('select');
    const add=(v,t)=>{ const o=document.createElement('option'); o.value=v; o.textContent=t; sel.appendChild(o); };
    add('','— skip —');
    (r.candidates||[]).forEach((c,j)=>add(String(j),`${c.artist} · ${(c.artistUrl||'').replace(/^https?:\/\//,'').replace(/\.bandcamp\.com$/,'')}`));
    sel.value=p?String((r.candidates||[]).findIndex(c=>c.band_id===p.band_id)):'';
    sel.onchange=()=>{ r.pick=sel.value===''?null:r.candidates[+sel.value]; bulkRender(); };
    const bu=row.querySelector('.bu'); if(bu)bu.onclick=e=>{ e.preventDefault(); openExt(p.artistUrl); };
    list.appendChild(row);
  });
  const n=BULK.rows.filter(r=>r.pick).length, unsure=BULK.rows.filter(r=>r.pick&&!['exact','close'].includes(r.confidence)).length, skipped=BULK.rows.length-n;
  $('bulkStatus').textContent=BULK.rows.length?`${n} to add${skipped?` · ${skipped} skipped`:''}${unsure?` · ${unsure} unsure`:''}`:'';
  const b=$('bulkAdd'); b.disabled=!n||BULK.busy; b.textContent=n?`Add ${n}`:'Add';
}
async function bulkApply(){
  const picks=BULK.rows.filter(r=>r.pick); if(!picks.length||BULK.busy)return;
  const doFollow=$('bulkFollow').checked; let fid=$('bulkFolder').value;
  BULK.busy=true; $('bulkAdd').disabled=true; $('bulkFind').disabled=true; const st=$('bulkStatus');
  try{
    if(fid==='__new'){ const nm=($('bulkNewName').value||'').trim(); if(!nm){ toast('Give the new folder a name',true); return; }
      fid=(await folderCall({action:'create',name:nm})).id; }
    let ok=0, fail=0;
    for(const [k,r] of picks.entries()){
      st.innerHTML=`<span class="spin" aria-hidden="true"></span> ${doFollow?'Following':'Adding'} ${k+1} / ${picks.length}…`;
      if(doFollow&&!r.followed){
        try{ const d=await jpost('/api/bc_follow',{action:'follow',band_id:r.pick.band_id,artistUrl:r.pick.artistUrl||''}); if(!d||d.ok===false)throw new Error((d&&d.error)||'not acknowledged');
          r.state='<span class="okc">followed</span>'; r.followed=true; ok++; }
        catch(e){ r.state=`<span class="badc" title="${esc(errMsg(e))}">follow failed</span>`; fail++; }
      } else r.state='<span class="okc">added</span>';
      bulkRender();
    }
    if(fid) await folderCall({action:'add',id:fid,members:picks.map(r=>folMember(r.pick))});
    const fd=FOL.folders.find(x=>x.id===fid);
    st.textContent=`Done — ${picks.length} added${fd?` to “${fd.name}”`:''}${doFollow?` · ${ok} newly followed`:''}${fail?` · ${fail} failed`:''}.`;
    toast(`Added ${picks.length}${fd?` to ${fd.name}`:''}`);
    FOL.data=null; MYFEED.data=null; FOLNEW.map=null;
    if(fid)setFolder(fid,true);
    if(view.type==='following')openFollowing(true); else navTo(()=>openFollowing(true));
  }catch(e){ failToast('Bulk add stopped',e); st.textContent='Stopped: '+errMsg(e); }
  finally{ BULK.busy=false; bulkRender(); $('bulkFind').disabled=false; }
}

/* ---------- playing-row waveform: scrub through the current track in the list ----------
   (Mobile Digger style) The playing .trow grows a waveform strip under it: played /
   buffered / unplayed bars, tap or drag along it to scrub (time bubble while dragging,
   seeks on release). touch-action:pan-y keeps vertical list scrolling working. */
const RW={row:null,cv:null,peaks:null,stream:'',drag:null,last:0};   // row strip + shared peaks
const MW={cv:null,drag:null};                                          // mini-player strip (phone)
// Peaks of the track that is ACTUALLY playing, shared by the row and mini strips.
// Same track again (e.g. its stale URL was just refreshed): retry unless loaded,
// loading, or backing off after a failure — a failure is never final.
function ensureCurPeaks(){
  const t=curTrack(); const k=t&&t.stream?streamKey(t.stream):'';   // keyed by track id: stream URLs carry expiring tokens
  if(RW.stream===k&&(!k||RW.peaks||RW.busy||waveBackoff(t.stream)))return;
  RW.stream=k; RW.peaks=k?cachedPeaks(t.stream):null;   // new track: never show the previous shape
  if(k&&!RW.peaks){ RW.busy=true; wavePeaks(t.stream,t).then(p=>{ if(RW.stream===k){ RW.peaks=p; drawAllWaves(); } }).catch(()=>{}).finally(()=>{ if(RW.stream===k)RW.busy=false; }); }
  else RW.busy=false;
}
function syncRowWave(){
  // The strip sits on the playing track's own entry: inside an open album /
  // compilation drop-down that's the highlighted track line, else the playing row.
  ensureCurPeaks();
  const t=curTrack();
  // tracklist open: the waveform sits on the playing track's line in it; else on the row
  const host=document.querySelector('.albdrop:not(.closing) .albdrop-tr.on')||document.querySelector('.trow.playing');
  document.querySelectorAll('.rowave').forEach(x=>{ if(x.parentElement!==host)x.remove(); });
  if(!host||!t||!t.stream){ RW.row=null; RW.cv=null; drawMiniWave(); watchPlayingRow(null); return; }
  let w=host.querySelector(':scope > .rowave');
  if(!w){ w=waveStrip('rowave'); host.appendChild(w); waveInput(w,RW,drawRowWave); }
  RW.row=host; RW.cv=w.querySelector('canvas');
  drawAllWaves(); watchPlayingRow(host);
}
function waveStrip(cls){
  const w=el('div',cls); w.innerHTML='<canvas aria-hidden="true"></canvas><span class="rwtip"></span><span class="rwt rwt0"></span><span class="rwt rwt1"></span>';
  w.title='Tap or drag to scrub through this track'; w.setAttribute('role','slider'); w.setAttribute('aria-label','Scrub through the playing track');
  return w;
}
function paintWave(cv,prog,dragging){
  if(!cv||!cv.isConnected)return false;
  const dpr=window.devicePixelRatio||1, w=cv.clientWidth, h=cv.clientHeight; if(!w||!h)return false;
  if(cv.width!==Math.round(w*dpr))cv.width=Math.round(w*dpr);
  if(cv.height!==Math.round(h*dpr))cv.height=Math.round(h*dpr);
  const g=cv.getContext('2d'); g.clearRect(0,0,cv.width,cv.height);
  const acc=cssVar('--c-accent','#2bd4a3');
  const R=bufRanges(), inBuf=f=>R.some(([a,b])=>f>=a&&f<=b);
  const P=RW.peaks, n=P?Math.min(P.length,Math.max(60,Math.floor(w/3))):Math.max(60,Math.floor(w/3)), bw=cv.width/n, mid=cv.height/2;
  for(let i=0;i<n;i++){
    const f=i/n, p=P?P[Math.floor(f*P.length)]:0.18, bh=Math.max(2*dpr,p*cv.height*.9);
    g.fillStyle=f<=prog?acc:(inBuf(f)?'rgba(160,170,190,.45)':'rgba(160,170,190,.18)');
    g.fillRect(i*bw,mid-bh/2,Math.max(1,bw-1.5*dpr),bh);
  }
  if(dragging){ g.fillStyle='#fff'; g.fillRect(prog*cv.width-dpr,0,2*dpr,cv.height); }
  return true;
}
function stripDraw(st,cv){
  const d=audio.duration, prog=st.drag?st.drag.f:(d?audio.currentTime/d:0);
  if(!paintWave(cv,prog,!!st.drag))return;
  const box=cv.parentElement, w0=box.querySelector('.rwt0'), w1=box.querySelector('.rwt1');
  if(w0)w0.textContent=fmtTime(st.drag?st.drag.f*(d||0):audio.currentTime); if(w1)w1.textContent=d?fmtTime(d):'';
}
function drawRowWave(){ if(RW.cv)stripDraw(RW,RW.cv); }
function drawMiniWave(){ if(!MW.cv)return; const on=!!(curTrack()&&curTrack().stream); MW.cv.parentElement.style.visibility=on?'':'hidden'; if(on)stripDraw(MW,MW.cv); }
function drawAllWaves(){ if(LIFE.hidden)return; drawRowWave(); drawMiniWave(); }
LIFE.onFg.push(()=>{ if(WAVE.on)drawWave(); drawAllWaves(); });   // canvases skipped drawing while hidden
// Back in front after a while: forget waveform back-offs and fetch what's missing now
// (a stale stream URL gets re-resolved inside wavePeaks).
LIFE.onFg.push(()=>{ WAVE.fail={}; const t=curTrack(); if(!t||!t.stream||cachedPeaks(t.stream))return;
  applyWaveMode(); syncRowWave(); reportNowPlaying(); });
// Tap / drag to scrub; seeks on release (st = RW or MW, which holds the drag state).
function waveInput(w,st,redraw){
  const frac=e=>{ const r=w.getBoundingClientRect(); return Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)); };
  const tip=w.querySelector('.rwtip');
  const show=f=>{ const d=audio.duration; tip.style.left=(f*100)+'%'; tip.textContent=d?fmtTime(f*d):''; };
  w.addEventListener('pointerdown',e=>{ e.stopPropagation(); st.drag={f:frac(e),x:e.clientX}; try{w.setPointerCapture(e.pointerId);}catch{} w.classList.add('dragging'); show(st.drag.f); redraw(); });
  w.addEventListener('pointermove',e=>{ if(!st.drag){ if(e.pointerType==='mouse')show(frac(e)); return; } st.drag.f=frac(e); show(st.drag.f); redraw(); });
  const end=e=>{ if(!st.drag)return; const f=st.drag.f; st.drag=null; w.classList.remove('dragging');
    const d=audio.duration; if(e.type!=='pointercancel'&&isFinite(d)&&d){ audio.currentTime=f*d; SKIM.from=audio.currentTime; if(audio.paused)audio.play().catch(()=>{}); navigator.vibrate?.(8); }
    drawAllWaves(); };
  w.addEventListener('pointerup',end); w.addEventListener('pointercancel',end);
  w.addEventListener('click',e=>e.stopPropagation());
}
audio.addEventListener('timeupdate',()=>{ if(!RW.drag&&!MW.drag&&Date.now()-RW.last>200){ RW.last=Date.now(); drawAllWaves(); } });
audio.addEventListener('progress',()=>{ if(!RW.drag&&!MW.drag)drawAllWaves(); });
audio.addEventListener('loadedmetadata',()=>syncRowWave());

/* ---------- phone mini player: waveform strip, download menu, auto-hide ----------
   The mini player hides while the playing track's row (or drop-down line) is on
   screen — that row already shows the waveform — and slides back when it scrolls away. */
function setupMiniPlayer(){
  const pl=document.querySelector('.player'); if(!pl||MW.cv)return;
  const w=waveStrip('miniwave'); pl.appendChild(w); MW.cv=w.querySelector('canvas'); waveInput(w,MW,drawMiniWave);
  const b=el('button','iconbtn minidl'); b.type='button'; b.innerHTML=icon('download'); b.title='Download…'; b.setAttribute('aria-label','Download this track or the whole release');
  b.onclick=e=>{ e.stopPropagation(); dlChoiceMenu(e.currentTarget,curTrack()); };
  pl.appendChild(b);
  const ap=el('button','iconbtn miniaddpl'); ap.type='button'; ap.innerHTML=icon('plus'); ap.title='Add to playlist'; ap.setAttribute('aria-label','Add this track to a playlist');
  ap.onclick=e=>{ e.stopPropagation(); const t=curTrack(); if(t)addToPlaylistMenu(e.currentTarget,t); else toast('Nothing playing'); };
  pl.appendChild(ap);
  drawMiniWave();
}
let _rowIO=null, _rowSeen=false;
function watchPlayingRow(host){
  if(_rowIO){ _rowIO.disconnect(); _rowIO=null; }
  _rowSeen=false; syncMiniVisible();
  if(!host||!window.IntersectionObserver)return;
  _rowIO=new IntersectionObserver(es=>{ const e=es[es.length-1]; _rowSeen=e.isIntersecting&&e.intersectionRatio>=.6; syncMiniVisible(); },
    {root:document.querySelector('.main')||null,threshold:[0,.6,1]});
  _rowIO.observe(host);
}
function syncMiniVisible(){
  const app=document.querySelector('.app'); if(!app)return;
  const off=PHONE.matches&&_rowSeen&&!document.querySelector('.player.full');
  if(app.classList.contains('mini-off')!==off){ app.classList.toggle('mini-off',off); if(!off)setTimeout(drawMiniWave,260); }
}
try{ PHONE.addEventListener('change',syncMiniVisible); }catch{}
// "This track" / "Whole release" download choice (mini player, full player, desktop bar).
function dlChoiceMenu(anchor,t){
  if(!t){ toast('Nothing playing'); return; }
  const m=newMenu('Download'), add=(ic,label,fn)=>menuItem(m,ic,label,fn);
  add('download','This track — '+esc(t.title||'track'),()=>downloadTrack(t));
  add('disc','Whole release — '+esc(t.album||(t.rel&&t.rel.title)||'release'),()=>download({...t,_full:true}));
  document.body.appendChild(m); placeMenu(m,anchor);
}
function downloadTrack(t){ download({...t,_one:true}); }

try{ new ResizeObserver(()=>drawRowWave()).observe(document.querySelector('.content')||document.body); }catch{}

/* ---------- skim mode: play a slice of each track, then move on ---------- */
const SKIM=(()=>{ let o={}; try{o=JSON.parse(lsGet('skim')||'{}');}catch{} return {on:!!o.on,len:o.len||30,at:.3,from:0}; })();
function saveSkim(){ lsSet('skim',JSON.stringify({on:SKIM.on,len:SKIM.len})); syncSkimUI(); }
function toggleSkim(on){ SKIM.on=on==null?!SKIM.on:on; SKIM.from=audio.currentTime||0; saveSkim(); toast(SKIM.on?`Skim on — ${SKIM.len}s of each track, starting ${Math.round(SKIM.at*100)}% in`:'Skim off'); }
function syncSkimUI(){
  document.querySelectorAll('.skimbtn').forEach(b=>{ b.classList.toggle('on',SKIM.on); b.setAttribute('aria-pressed',String(SKIM.on)); });
  const bd=$('skimBadge'); if(bd){ bd.textContent=SKIM.on?`Skim ${SKIM.len}s`:''; bd.classList.toggle('show',SKIM.on); }
}
audio.addEventListener('loadedmetadata',()=>{
  const d=audio.duration;
  if(SKIM.on&&isFinite(d)&&d>SKIM.len*1.6)audio.currentTime=d*SKIM.at;
  SKIM.from=audio.currentTime||0;
});
audio.addEventListener('seeked',()=>{ SKIM.from=audio.currentTime; });
audio.addEventListener('timeupdate',()=>{
  if(SKIM.on&&!audio.paused&&audio.currentTime-SKIM.from>=SKIM.len){ SKIM.from=Infinity; next(); }
});

// Unfollow an artist/label — on Bandcamp when it's a Bandcamp follow, else the
// in-app follow. No confirm dialog: the toast offers Undo instead.
async function unfollow(f){
  if(!f)return;
  const onBc=f.source!=='local'&&!!f.band_id, name=f.artist||'this artist';
  try{
    const d=onBc?await jpost('/api/bc_follow',{action:'unfollow',band_id:f.band_id,artistUrl:f.artistUrl||''})
                :await jpost('/api/follows',{action:'remove',key:(f.artistUrl||f.artist)});
    if(!d||d.ok===false)throw new Error((d&&d.error)||'not acknowledged');
    if(d.follows){ FOLLOWS=d.follows; syncFollowNav(); }
    MYFEED.data=null;
    const pos=folDrop(f); syncFollowBtns();
    toast(`Unfollowed ${name}${onBc?' on Bandcamp':''}`,false,{label:'Undo',fn:()=>refollow(f,pos)});
  }catch(e){ failToast('Couldn’t unfollow '+name,e,()=>unfollow(f)); }
}
async function refollow(f,pos){
  const onBc=f.source!=='local'&&!!f.band_id;
  try{
    const d=onBc?await jpost('/api/bc_follow',{action:'follow',band_id:f.band_id,artistUrl:f.artistUrl||''})
                :await jpost('/api/follows',{action:'add',track:{artist:f.artist,artistUrl:f.artistUrl,art_id:f.art_id,band_id:f.band_id,source:'local'}});
    if(!d||d.ok===false)throw new Error((d&&d.error)||'not acknowledged');
    if(d.follows){ FOLLOWS=d.follows; syncFollowNav(); }
    MYFEED.data=null;
    if(FOL.data&&pos){ const arr=FOL.data[pos.list]||(FOL.data[pos.list]=[]); if(!arr.some(x=>folKey(x)===folKey(f)))arr.splice(Math.min(pos.i,arr.length),0,f); }
    if(view.type==='following'&&FOL.ui){ FOL.ui.renderList(); folSelect(f,false); }
    syncFollowBtns(); toast('Following '+(f.artist||'again'));
  }catch(e){ failToast('Couldn’t follow '+(f.artist||'it')+' again',e,()=>refollow(f,pos)); }
}
// Remove a follow from the Following browser without reloading it; select the next one.
function folDrop(f){
  if(!FOL.data)return null;
  const k=folKey(f); let pos=null;
  const vis=folVisible(), vi=vis.findIndex(x=>folKey(x)===k);
  ['bands','local'].forEach(list=>{ const arr=FOL.data[list]||[]; const i=arr.findIndex(x=>folKey(x)===k); if(i>=0){ arr.splice(i,1); pos={list,i}; } });
  if(FOL.cfg&&FOL.cfg.key===k)FOL.cfg=null;
  if(view.type==='following'&&FOL.ui){
    FOL.ui.renderList();
    if(FOL.sel===k){ const L=folVisible(); const nx=L[Math.min(Math.max(vi,0),L.length-1)]; if(nx)folSelect(nx,false); else FOL.ui.main.innerHTML=''; }
    const all=folAll(), nb=(FOL.data.bands||[]).length, nl=(FOL.data.local||[]).length;
    $('heroSub').textContent=`${all.length} artists & labels · ${nb} on Bandcamp${nl?` · ${nl} followed in-app`:''}`;
  }
  return pos;
}

/* ---------- Supporters: who bought a release → their crates → supporter radio ---------- */
async function openSupporters(t){
  if(!t||(!t.item_id&&!t.releaseUrl)){ toast('No release to explore',true); return; }
  view.type='supporters';const _seq=++NAV_SEQ;view.cfg={t}; view.reopen=()=>openSupporters(t);
  activeNav('navDig');$('filters').classList.remove('show');$('playAll').style.display='none';
  setHero('users',t.album||t.title||'Release',`${t.artist||''} · loading supporters…`,t.art_id?artUrl(t.art_id,16):null,{kicker:'Supporters'});
  const box=$('rows'); loadingBox(box,'Finding the fans who bought this…');
  const qs=t.item_id?`type=${encodeURIComponent(t.item_type||'a')}&id=${encodeURIComponent(t.item_id)}`:`url=${encodeURIComponent(t.releaseUrl)}`;
  let d; try{ d=await jget('/api/supporters?'+qs); }
  catch(e){ if(_seq===NAV_SEQ){ Q.list=[]; errorBox(box,'Couldn’t load supporters: '+errMsg(e),()=>openSupporters(t)); } return; }
  if(_seq!==NAV_SEQ)return;
  const fans=(d&&d.fans)||[];
  Q.list=[]; box.innerHTML='';
  setHero('users',t.album||t.title||'Release',`${t.artist||''} · ${fans.length} supporter${fans.length!==1?'s':''}`,t.art_id?artUrl(t.art_id,16):null,{kicker:'Supporters'});
  const ref={...t,item_id:t.item_id||(d&&d.item_id),item_type:t.item_type||(d&&d.item_type)};
  if(fans.length) heroBtn(icon('radio')+' Supporter radio',()=>navTo(()=>playSupporterRadio(ref)),'on');
  heroBtn(icon('external')+' Open release',()=>openExt(t.releaseUrl));
  if(!fans.length){ stateBox(box,`No public supporters yet — brand-new releases often have none. Try an older release by this artist.`,null,'users'); return; }
  const h=el('div','section'); h.innerHTML='Fans who bought this <span class="muted">· open one to play through their collection, then drop a release down to its tracks</span>'; box.appendChild(h);
  const list=el('div','fanlist'); box.appendChild(list);
  fans.forEach(f=>{
    const _fs=f.name||f.username||'?';
    const fr=el('div','fanrow'); fr.innerHTML=`<div class="fanhead" role="button" tabindex="0" aria-expanded="false">
      <img src="${esc(f.image||phURL(_fs))}" data-ph="${esc(_fs)}" loading="lazy" decoding="async" alt="">
      <div class="fanmeta"><div class="fn">${esc(f.name||f.username)}</div><div class="fs">${f.fav_track?(icon('heart')+' '+esc(f.fav_track)):'@'+esc(f.username||'')}${f.why?` · <span class="fq">“${esc(f.why)}”</span>`:''}</div></div>
      <button type="button" class="iconbtn favfan" aria-pressed="false"></button><span class="fanchev">${icon('chevron')}</span></div><div class="fanbody"></div>`;
    const hd=fr.querySelector('.fanhead');
    favFanBtn(fr.querySelector('.favfan'),f);
    hd.onclick=()=>toggleFanCrate(f,fr);
    hd.onkeydown=e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); toggleFanCrate(f,fr); } };
    list.appendChild(fr); });
}
/* ---------- favourite supporters + Fan Feed ----------
   Star a fan (Supporters list or their crate page) to follow what they buy and
   wishlist. The Fan Feed merges their newest items; anything added since you last
   opened it is marked "new", counted on the sidebar badge, and — when the app
   finds new items on its 20-minute check — announced (Android: a notification). */
let FAVFANS=[];
const isFavFan=f=>!!f&&FAVFANS.some(x=>String(x.fan_id)===String(f.fan_id));
async function loadFavFans(){ try{ const d=await jget('/api/fav_fans'); FAVFANS=d.fans||[]; }catch{ FAVFANS=[]; } syncFanFeedNav(); }
function favFanBtn(b,f,big){
  const draw=()=>{ const on=isFavFan(f); b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on));
    b.title=on?'Favourite — remove from your Fan Feed':'Add to favourites — follow what this fan buys in your Fan Feed';
    b.setAttribute('aria-label',b.title); b.innerHTML=icon('star')+(big?` ${on?'Favourite':'Add to favourites'}`:''); };
  b.onclick=async e=>{ e.stopPropagation(); const on=isFavFan(f);
    try{ const d=await jpost('/api/fav_fans',on?{action:'remove',fan_id:f.fan_id}:{action:'add',fan:{fan_id:f.fan_id,name:f.name,username:f.username,url:f.url,image:f.image}});
      if(!on&&!fanSeen()){ lsSet('fanFeedSeen',String(Math.floor(Date.now()/1000))); }   // baseline: from now on, new buys are flagged
      FAVFANS=d.fans||FAVFANS; document.querySelectorAll('.favfan').forEach(x=>x.dispatchEvent(new Event('bcd-fav'))); draw(); syncFanFeedNav();
      toast(on?`Removed ${f.name||f.username} from favourites`:`${f.name||f.username} is a favourite — their new buys show in Fan Feed`,false,on?null:{label:'Open',fn:()=>navTo(()=>openFanFeed(true))});
      FANFEED.data=null; }catch(err){ failToast('Couldn’t update favourites',err); } };
  b.addEventListener('bcd-fav',draw); b.classList.add('favfan'); draw();
}
const FANFEED={data:null,act:'all',fan:null,newCount:0,notified:0};
const fanSeen=()=>{ try{ return +lsGet('fanFeedSeen')||0; }catch{ return 0; } };
function syncFanFeedNav(){
  const b=$('fanFeedBadge'); if(!b)return;
  const n=FANFEED.newCount; b.textContent=n>99?'99+':String(n); b.style.display=n?'':'none'; b.title=n?`${n} new from your favourite fans`:'';
  const nav=$('navFanFeed'); if(nav)nav.style.display=FAVFANS.length?'':'none';
}
async function checkFanFeed(refresh,periodic){
  if(!FAVFANS.length){ FANFEED.newCount=0; syncFanFeedNav(); return null; }
  // periodic: the server re-reads only a few of the stalest fans per check
  let d; try{ d=await jget('/api/fanfeed'+(refresh?'?refresh=1':periodic?'?bg=1':'')); }catch{ return null; }
  if(!d||!d.ok)return null;
  FANFEED.data=d;
  const seen=fanSeen(), fresh=(d.items||[]).filter(t=>(t.added||0)>seen);
  const prev=FANFEED.newCount; FANFEED.newCount=seen?fresh.length:0; syncFanFeedNav();
  if(seen&&FANFEED.newCount>prev&&FANFEED.newCount>FANFEED.notified&&view.type!=='fanfeed'){
    FANFEED.notified=FANFEED.newCount;
    const who=[...new Set(fresh.map(t=>t.fan_name).filter(Boolean))].slice(0,3).join(', ');
    const msg=`${FANFEED.newCount} new from ${who||'your favourite fans'}`;
    toast(msg,false,{label:'Open',fn:()=>navTo(()=>openFanFeed())});
    try{ if(window.BcdNative&&typeof window.BcdNative.notify==='function')window.BcdNative.notify('Fan Feed',msg+' — tap to dig in'); }catch{}
  }
  return d;
}
// Called by the Android shell (notification tap) ~600 ms after page load. Before init()
// has opened its first view (and loaded the favourite fans) the request is parked, so the
// boot view can't overwrite it and Fan Feed doesn't render as "no favourite fans yet".
let _bootDone=false, _bootOpen=null;
window.__bcdOpen=what=>{ if(!_bootDone){ _bootOpen=what; return; } if(what==='fanfeed')navTo(()=>openFanFeed()); };
const agoTxt=ts=>{ if(!ts)return ''; const d=(Date.now()/1000-ts)/86400; return d<1/24?'just now':d<1?Math.round(d*24)+'h ago':d<30?Math.round(d)+'d ago':new Date(ts*1000).toLocaleDateString(undefined,{month:'short',day:'numeric'}); };
async function openFanFeed(refresh){
  view.type='fanfeed';const _seq=++NAV_SEQ;view.cfg=null;view.reopen=()=>openFanFeed();view.refresh=()=>openFanFeed(true);
  activeNav('navFanFeed');$('filters').classList.remove('show');
  setHero('star','Fan Feed','What your favourite supporters bought and wishlisted',null,{kicker:'Favourite fans'});
  if(!FAVFANS.length){ Q.list=[]; $('playAll').style.display='none';
    stateBox($('rows'),'No favourite fans yet. Open <b>Supporters</b> on any release and tap the ☆ next to a fan whose taste you trust.',null,'star'); return; }
  const seen=fanSeen();
  if(!FANFEED.data||refresh){ loadingBox($('rows'),`Checking ${FAVFANS.length} favourite fan${FAVFANS.length!==1?'s':''}…`); await checkFanFeed(!!refresh); }
  if(_seq!==NAV_SEQ)return;
  const d=FANFEED.data; if(!d){ errorBox($('rows'),'Couldn’t load the Fan Feed.',()=>openFanFeed(true)); return; }
  const render=()=>{
    let L=(d.items||[]).filter(t=>t.stream||t.releaseUrl);
    if(FANFEED.act!=='all')L=L.filter(t=>t.fan_act===FANFEED.act);
    if(FANFEED.fan)L=L.filter(t=>String(t.fan_id)===String(FANFEED.fan));
    const seenK=new Set(); L=L.filter(t=>{ const k=(t.releaseUrl||t.stream)+'|'+t.fan_id+'|'+t.fan_act; if(seenK.has(k))return false; seenK.add(k); return true; });
    L.forEach(t=>{ t.reason=`★ ${t.fan_name} ${t.fan_act} · ${agoTxt(t.added)}`; t._fresh=!!(seen&&(t.added||0)>seen); });
    const nNew=L.filter(t=>t._fresh).length;
    setHero('star','Fan Feed',`${L.length} from ${FAVFANS.length} favourite fan${FAVFANS.length!==1?'s':''}${nNew?` · ${nNew} new`:''}${d.cached?' · updated '+agoTxt(d.ts):''}`,null,{kicker:'Favourite fans'});
    heroBtn(icon('refresh')+' Refresh',()=>openFanFeed(true));
    const tb=$('toolbar'); tb.innerHTML='';
    const seg=el('div','seg'); [['all','All'],['bought','Bought'],['wishlisted','Wishlisted']].forEach(([k,l])=>{ const b=el('button'); b.type='button'; b.textContent=l; b.classList.toggle('on',FANFEED.act===k); b.onclick=()=>{ FANFEED.act=k; render(); }; seg.appendChild(b); }); tb.appendChild(seg);
    const chips=el('div','tchips');
    const all=el('button','tchip'+(FANFEED.fan?'':' on')); all.textContent='All fans'; all.onclick=()=>{ FANFEED.fan=null; render(); }; chips.appendChild(all);
    FAVFANS.forEach(f=>{ const c=el('button','tchip'+(String(FANFEED.fan)===String(f.fan_id)?' on':'')); const n=(d.items||[]).filter(t=>String(t.fan_id)===String(f.fan_id)&&seen&&(t.added||0)>seen).length;
      c.innerHTML=`${esc(f.name||f.username)}${n?`<i class="fnew">${n} new</i>`:''}`; c.title='Show only '+(f.name||f.username)+' — long-press / right-click for their crate';
      c.onclick=()=>{ FANFEED.fan=String(FANFEED.fan)===String(f.fan_id)?null:f.fan_id; render(); };
      c.oncontextmenu=e=>{ e.preventDefault(); navTo(()=>openFan(f)); }; chips.appendChild(c); });
    { const gl=$('chips'); gl.innerHTML=''; gl.appendChild(chips); }   // own line under the header chip row
    Q.list=L; const box=$('rows'); box.innerHTML=''; $('playAll').style.display=L.length?'':'none';
    if(!L.length){ stateBox(box,FANFEED.fan||FANFEED.act!=='all'?'Nothing here for this filter.':'Your favourite fans haven’t bought or wishlisted anything public lately.',null,'star'); return; }
    let last=null; const frag=document.createDocumentFragment();
    L.forEach((t,i)=>{ const b=t._fresh?'New since you last looked':dayLabel(new Date((t.added||0)*1000)); if(b!==last){ const g=el('div','dgroup'); g.textContent=b; frag.appendChild(g); last=b; }
      const r=rowEl(t,i); if(t._fresh){ r.classList.add('fanfresh'); const m=r.querySelector('.meta'); if(m)m.insertAdjacentHTML('afterbegin','<span class="nbadge">new</span>'); }
      frag.appendChild(r); });
    box.appendChild(frag);
    refreshHeardNote(); enrichPrices();
  };
  render();
  // opening the feed marks everything up to now as seen (the "new" marks stay until you leave)
  lsSet('fanFeedSeen',String(Math.floor(Date.now()/1000)));
  FANFEED.newCount=0; FANFEED.notified=0; syncFanFeedNav();
}

/* Supporters → a fan's crate inline (accordion: one fan open at a time). The open
   fan's collection becomes the list you play from; a release row drops down to its
   tracks with the usual album drop-down while it plays. */
const SUPX={open:null,seq:0};
function closeFanCrate(fr){ if(!fr)return; fr.classList.remove('open'); fr.querySelector('.fanhead').setAttribute('aria-expanded','false'); fr.querySelector('.fanbody').innerHTML=''; if(SUPX.open===fr)SUPX.open=null; }
async function toggleFanCrate(f,fr,kind,keep){
  if(!keep&&SUPX.open===fr){ closeFanCrate(fr); return; }
  if(SUPX.open&&SUPX.open!==fr)closeFanCrate(SUPX.open);
  kind=kind||'collection'; const seq=++SUPX.seq;
  SUPX.open=fr; fr.classList.add('open'); fr.querySelector('.fanhead').setAttribute('aria-expanded','true');
  const body=fr.querySelector('.fanbody'); body.innerHTML='';
  const bar=el('div','fanbar');
  const seg=el('div','seg'); [['collection','Collection'],['wishlist','Wishlist']].forEach(([k,l])=>{ const b=el('button'); b.type='button'; b.textContent=l; b.classList.toggle('on',k===kind); b.onclick=e=>{ e.stopPropagation(); if(k!==kind)toggleFanCrate(f,fr,k,true); }; seg.appendChild(b); });
  bar.appendChild(seg);
  const mk=(html,tip,fn,lbl)=>{ const b=el('button','btn'+(lbl?' ico':'')); b.type='button'; b.innerHTML=html; b.title=tip; if(lbl){ b.setAttribute('aria-label',lbl); b.dataset.tip=lbl; } b.onclick=e=>{ e.stopPropagation(); fn(); }; bar.appendChild(b); return b; };
  const playBtn=mk(icon('play'),'Play this crate from the top',()=>{ if(!Q.list.length)return; const k=Q.list.findIndex(t=>!isPassed(t)); play(k>=0?k:0); },'Play crate');
  mk(icon('users'),'Open this fan’s crate as its own page',()=>navTo(()=>openFan(f,kind)),'Open crate');
  if(f.url)mk(icon('external'),'Their Bandcamp profile',()=>openExt(f.url),'Bandcamp profile');
  bar.appendChild(infoBtn('Crate actions',()=>[['',bar.querySelectorAll('button')]]));
  body.appendChild(bar);
  const rows=el('div','fanrows'); body.appendChild(rows);
  loadingBox(rows,'Opening the crate…');
  fr.scrollIntoView({block:'nearest',behavior:MOTION.ok?'smooth':'auto'});
  const items=[]; let token=null;
  const load=async()=>{
    let d; try{ d=await jget(`/api/fan?fan_id=${encodeURIComponent(f.fan_id)}&kind=${kind}&count=40${token?'&token='+encodeURIComponent(token):''}`); }catch(e){ d={ok:false,error:errMsg(e)}; }
    if(seq!==SUPX.seq||SUPX.open!==fr)return;
    if(!items.length)rows.innerHTML='';
    if(!d||!d.ok){ if(!items.length)stateBox(rows,d&&d.error?`Couldn’t open this ${kind}: ${esc(d.error)}`:`This ${kind} is private or empty.`); return; }
    const fresh=(d.items||[]).filter(t=>t.stream||t.releaseUrl);
    const at=items.length; items.push(...fresh); Q.list=items;
    rows.querySelector('.fanmore')?.remove();
    fresh.forEach((t,k)=>rows.appendChild(rowEl(t,at+k)));
    token=d.next_token||null;
    if(d.more&&token){ const m=el('button','btn fanmore'); m.type='button'; m.innerHTML=icon('plus')+' More from this crate'; m.onclick=e=>{ e.stopPropagation(); m.disabled=true; m.textContent='Loading…'; load(); }; rows.appendChild(m); }
    if(!items.length)stateBox(rows,`Nothing public in this ${kind}.`);
    const hidden=rows.querySelectorAll('.trow.gone').length;
    playBtn.title=hidden?`Play this crate (${hidden} you already heard are skipped)`:'Play this crate from the top';
    $('playAll').style.display=items.length?'':'none';
    enrichPrices(); highlightPlaying();
  };
  await load();
}
async function openFan(f,kind){
  kind=kind||'collection';
  view.type='fan';const _seq=++NAV_SEQ;view.cfg={fan:f,kind,token:null,more:true};
  view.reopen=()=>openFan(f,kind);
  activeNav('navDig');$('filters').classList.remove('show');
  setHero('users',f.name||f.username||'Fan',kind==='wishlist'?'Wishlist':'Collection',f.image||null,{kicker:'Fan crate',round:true});
  const tb=$('toolbar'); const tabs=el('div','seg');
  [['collection','Collection'],['wishlist','Wishlist']].forEach(([k,l])=>{ const b=el('button'); b.textContent=l; b.classList.toggle('on',k===kind); b.onclick=()=>{ view.reopen=null; openFan(f,k); }; tabs.appendChild(b); });
  tb.appendChild(tabs);
  { const b=heroBtn('',()=>{}); favFanBtn(b,f,true); }
  if(f.url) heroBtn(icon('external')+' Profile',()=>openExt(f.url));
  loadingBox($('rows'),'Opening the crate…');
  let d,err; try{ d=await jget(`/api/fan?fan_id=${encodeURIComponent(f.fan_id)}&kind=${kind}&count=40`); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;
  if(err){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),`Couldn’t open this ${kind}: `+errMsg(err),()=>openFan(f,kind)); return; }
  if(!d||!d.ok){ Q.list=[]; $('playAll').style.display='none'; stateBox($('rows'),`This ${kind} is private or empty.`); return; }
  Q.list=(d.items||[]).filter(t=>t.stream||t.releaseUrl);
  view.cfg.token=d.next_token||null; view.cfg.more=!!d.more;
  renderRows();
  if(!Q.list.length)stateBox($('rows'),`Nothing public in this ${kind}.`);
}
async function playSupporterRadio(t){
  view.type='supradio';const _seq=++NAV_SEQ;view.cfg={t};
  activeNav('navDig');$('filters').classList.remove('show');
  setHero('radio','Supporter radio',`Fans of “${t.album||t.title}” also bought…`,t.art_id?artUrl(t.art_id,16):null,{kicker:'Supporters'});
  loadingBox($('rows'),'Reading supporters’ collections… (~10s)');
  const qs=t.item_id?`type=${encodeURIComponent(t.item_type||'a')}&id=${encodeURIComponent(t.item_id)}`:`url=${encodeURIComponent(t.releaseUrl)}`;
  let d,err; try{ d=await jget('/api/supporter_radio?'+qs); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;
  if(err){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Couldn’t build the radio: '+errMsg(err),()=>playSupporterRadio(t)); return; }
  if(!d||!d.ok||!(d.tracks||[]).length){ Q.list=[]; $('playAll').style.display='none'; stateBox($('rows'),esc((d&&d.error)||'Not enough supporters to build a radio for this one.')); return; }
  const fo=freeOnly();
  Q.list=d.tracks.filter(x=>!likedRelease(x));
  const st=d.stats||{};
  setHero('radio','Supporter radio',`Fans of “${t.album||t.title}” also bought · from ${st.mined||0} supporters’ crates`,t.art_id?artUrl(t.art_id,16):null,{kicker:'Supporters'});
  heroBtn(icon('users')+' Supporters',()=>navTo(()=>openSupporters(t)));
  renderRows();
  if(fo) toast('Supporter radio shows paid releases too — collectors mostly buy.');
  play(0);
}
/* Dig hub: explore supporters of what's playing, or of something you recently loved. */
function openDig(){
  const cur=curTrack();
  if(cur&&(cur.item_id||cur.releaseUrl)){ openSupporters(cur); return; }
  view.type='dig';view.cfg=null; view.reopen=openDig;
  activeNav('navDig');$('filters').classList.remove('show');$('playAll').style.display='none';
  setHero('compass','Dig','Follow the people behind the music',null,{kicker:'Supporters'});
  const box=$('rows'); box.innerHTML='';
  const intro=el('div','empty'); intro.style.cssText='text-align:left;padding:4px 4px 16px';
  intro.innerHTML=`Pick a release you love → see <b>who bought it</b> → open their crates → or play a <b>Supporter radio</b> of what those fans also bought. Every row has a ${icon('users')} button to start from any track.`;
  box.appendChild(intro);
  const seen=new Set(), picks=[];
  [...LIKED.map(l=>({...l,releaseUrl:l.url||l.releaseUrl})), ...HISTORY.slice().reverse()].forEach(t=>{ if(t.releaseUrl&&!seen.has(t.releaseUrl)&&picks.length<24){ seen.add(t.releaseUrl); picks.push(t); } });
  if(!picks.length){ box.appendChild(Object.assign(el('div','empty'),{textContent:'Play or like something first, then come back here.'})); return; }
  const h=el('div','section'); h.innerHTML='Start from something you liked or played'; box.appendChild(h);
  const g=el('div','cards');
  picks.forEach(t=>{ const c=el('div','fcard sq'); c.innerHTML=`<div class="fhead"><img src="${esc(artFor(t))}" data-ph="${esc(artSeed(t))}" loading="lazy" decoding="async" alt=""><div style="min-width:0"><div class="fn">${esc(t.album||t.title)}</div><div class="fs">${esc(t.artist||'')}</div></div></div>`;
    c.onclick=()=>navTo(()=>openSupporters(t)); g.appendChild(c); });
  box.appendChild(g);
}
function openPlaylist(p){
  const aid=randArt(p.items);
  view.type='playlist';view.cfg={id:p.id};view.reopen=()=>openPlaylist(PLAYLISTS.find(x=>x.id===p.id)||p);setHero('music',p.name,`${p.items.length} track${p.items.length!==1?'s':''}`,aid?artUrl(aid,16):null);
  activeNav('pl-'+p.id);$('filters').classList.remove('show');
  Q.list=p.items.map(plTrack).filter(t=>t.stream||t.releaseUrl);renderRows();
  if(Q.list.length){
    { const list=Q.list; bindCartBtn(heroBtn(icon('cart')+' <span class="cblbl">Add all to cart</span>',()=>{}),{list:()=>list,label:`“${p.name}”`,labels:['Add all to cart','All in cart'],
        tips:['Add every track to a cart — hold to choose carts','Every track is in a cart — tap to remove them, hold to choose carts']}); }
    heroBtn(icon('download')+' Download all',()=>downloadTracks(Q.list,p.name));
    heroBtn(icon('sparkle')+' Discover similar',()=>navTo(()=>openForYou(false,false,{seed:'playlist',playlist:p.id})),'on');
    heroBtn(icon('share')+' Share',()=>shareLink(p.name,`${p.name} — ${Q.list.length} tracks:\n`+Q.list.slice(0,40).map(t=>`${t.artist} – ${t.title}`).join('\n'),Q.list[0].releaseUrl));
  }
}
async function openMine(kind){
  const meta=kind==='wishlist'?{ic:'heart',title:'My Wishlist'}:{ic:'disc',title:'My Collection'};
  view.type=kind;const _seq=++NAV_SEQ;view.cfg={token:null,more:true,kind};
  setHero(meta.ic,meta.title,'Loading…');
  activeNav(kind==='wishlist'?'navWishlist':'navCollection');$('filters').classList.remove('show');
  loadingBox($('rows'),'Loading…');
  let d,err;
  try{ d=await jget('/api/me/'+kind+'?count=40'); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(!d||!d.ok){ Q.list=[]; $('playAll').style.display='none'; setHero(meta.ic,meta.title,'');
    errorBox($('rows'),`Couldn’t load your ${kind}: `+((d&&d.error)||errMsg(err)),()=>openMine(kind)); return; }
  Q.list=(d.items||[]).filter(t=>t.stream||t.releaseUrl);
  view.cfg.token=d.next_token||null; view.cfg.more=!!d.more;
  setHero(meta.ic,meta.title,`${Q.list.length} item${Q.list.length!==1?'s':''}`);
  renderRows();
}
/* ---------- DJ Sets: a playlist that fills a set length you pick ----------
   Pulls tracks from Bandcamp tag search for the chosen genres (one pool per
   genre, interleaved so the genres mix), keeps club-length cuts, skips heard
   tracks / repeat artists, then fills the target length as closely as it can
   (swapping one of the last tracks to close the gap). Each row shows when it
   starts in the set; Swap replaces a track with one of similar length. */
const DJ_GENRES=['organic-house','afro-house','deep-house','melodic-house','melodic-techno','progressive-house','downtempo','indie-dance','tech-house','minimal','minimal-house','house','techno','dub-techno','electronica','nu-disco','disco','breaks','electro','ambient'];
const DJ_LEN={club:[240,720,'Club cuts 4–12 min'],ext:[360,1200,'Extended 6+ min'],any:[90,1800,'Any length']};
const DJ_SLICES=[['new','New releases'],['top','Best-selling'],['mix','Both']];
const DJ={cfg:Object.assign({mins:60,genres:['organic-house'],slice:'new',len:'club',skipHeard:true,oneArtist:true},
  (()=>{ try{ return JSON.parse(lsGet('djset')||'{}'); }catch{ return {}; } })()),
  set:null, pool:{}, cur:{}, key:'', busy:false};
function djSave(){ lsSet('djset',JSON.stringify(DJ.cfg)); }
const djClock=s=>{ s=Math.round(s||0); const h=Math.floor(s/3600), m=Math.floor(s%3600/60), x=s%60; return h?`${h}:${String(m).padStart(2,'0')}:${String(x).padStart(2,'0')}`:`${m}:${String(x).padStart(2,'0')}`; };
const djSum=L=>L.reduce((a,t)=>a+(+t.duration||0),0);
function djOk(t){
  const [lo,hi]=DJ_LEN[DJ.cfg.len]||DJ_LEN.club, d=+t.duration||0;
  if(!t.stream||d<lo||d>hi)return false;
  if(DJ.cfg.skipHeard&&isHeard(t))return false;
  return true;
}
// Fetch (more of) one genre's pool. Returns how many usable tracks it added.
async function djFetch(g,slice){
  const k=g+'|'+slice; const cfg=DJ.cur[k]||(DJ.cur[k]={tags:[g],slice,max:'60',cursor:'*'});
  if(cfg.cursor===null)return 0;
  const got=await fetchTracks(cfg,false);
  const P=DJ.pool[g]||(DJ.pool[g]=[]); const seen=new Set(P.map(t=>t.releaseUrl));
  let n=0; got.forEach(t=>{ if(!seen.has(t.releaseUrl)){ seen.add(t.releaseUrl); t._g=g; P.push(t); if(djOk(t))n++; } });
  return n;
}
function djCandidates(exclude){
  const ex=exclude||new Set(), lists=DJ.cfg.genres.map(g=>(DJ.pool[g]||[]).filter(t=>djOk(t)&&!ex.has(t.releaseUrl)));
  lists.forEach(L=>{ for(let i=L.length-1;i>0;i--){ const j=Math.floor(Math.random()*(i+1)); [L[i],L[j]]=[L[j],L[i]]; } });
  const out=[], seen=new Set(), artists=new Set();
  for(let i=0;lists.some(L=>i<L.length);i++) lists.forEach(L=>{ const t=L[i]; if(!t||seen.has(t.releaseUrl))return;
    const a=(t.artist||'').toLowerCase(); if(DJ.cfg.oneArtist&&a&&artists.has(a))return;
    seen.add(t.releaseUrl); artists.add(a); out.push(t); });
  return out;
}
function djFill(pool,target){
  const tol=Math.max(45,target*.015); let sum=0; const out=[];
  for(const t of pool){ if(sum>=target-tol)break; if(sum+t.duration<=target+tol){ out.push(t); sum+=t.duration; } }
  if(Math.abs(target-sum)>tol){   // close the gap: add one more, or swap one of the last tracks
    const used=new Set(out); let best={d:Math.abs(target-sum)};
    for(const c of pool){ if(used.has(c))continue;
      const d=Math.abs(target-(sum+c.duration)); if(d<best.d)best={d,add:c};
      for(let i=out.length-1;i>=Math.max(0,out.length-5);i--){ const d2=Math.abs(target-(sum-out[i].duration+c.duration)); if(d2<best.d)best={d:d2,i,c}; } }
    if(best.add)out.push(best.add); else if(best.c)out[best.i]=best.c;
  }
  return out;
}
async function djBuild(){
  if(DJ.busy)return; const c=DJ.cfg;
  if(!c.genres.length){ toast('Pick at least one genre'); return; }
  const target=Math.max(5,+c.mins||60)*60, slices=c.slice==='mix'?['new','top']:[c.slice];
  const key=[c.genres.join(','),c.slice,freeOnly()?'free':'all'].join('|');
  if(key!==DJ.key){ DJ.pool={}; DJ.cur={}; DJ.key=key; }
  DJ.busy=true; const _seq=NAV_SEQ; let interrupted=false; djRender(true);
  try{
    // Grow the pool until it holds ~2x the set length of usable tracks (variety for rebuilds/swaps).
    for(let round=0;round<6;round++){
      const have=djSum(djCandidates());
      if(have>=target*2)break;
      const n=(await Promise.all(c.genres.flatMap(g=>slices.map(sl=>djFetch(g,sl).catch(()=>0))))).reduce((a,b)=>a+b,0);
      if(_seq!==NAV_SEQ)return;
      if(Object.values(DJ.cur).some(x=>x.retryErr)){ interrupted=true; break; }   // network trouble: build from what we have
      if(!n&&round>0&&Object.values(DJ.cur).every(x=>x.cursor===null))break;
    }
    const set=djFill(djCandidates(),target);
    DJ.set=set; Q.list=set;
  }catch(e){ if(_seq===NAV_SEQ)failToast('Couldn’t build the set',e); }
  finally{ DJ.busy=false; }
  if(_seq===NAV_SEQ){ djRender(); if(interrupted)toast('Couldn’t reach Bandcamp for every genre — the set may be short',true,{label:'Retry',fn:()=>djBuild()}); }
}
function djSwap(i){
  const old=Q.list[i]; if(!old)return;
  const inSet=new Set(Q.list.map(t=>t.releaseUrl));
  const sameArt=new Set(Q.list.map(t=>(t.artist||'').toLowerCase()));
  const c=djCandidates(inSet).filter(t=>!DJ.cfg.oneArtist||!sameArt.has((t.artist||'').toLowerCase()));
  if(!c.length){ toast('No more tracks in the pool — rebuild to fetch more'); return; }
  c.sort((a,b)=>(a._g===old._g?0:60)+Math.abs(a.duration-old.duration)-((b._g===old._g?0:60)+Math.abs(b.duration-old.duration)));
  const pick=c[Math.floor(Math.random()*Math.min(3,c.length))];
  Q.list.splice(i,1,pick);   // in place: the play queue shares this array
  djRender(); const r=pick._row; if(r)r.classList.add('djnew');
}
function djDrop(url){
  const i=Q.list.findIndex(t=>t.releaseUrl===url); if(i<0)return;
  Object.values(DJ.pool).forEach(P=>{ const k=P.findIndex(t=>t.releaseUrl===url); if(k>=0)P.splice(k,1); });
  djSwap(i);
}
async function djSaveSet(){
  if(!Q.list.length)return;
  const c=DJ.cfg, d=new Date().toLocaleDateString(undefined,{month:'short',day:'numeric'});
  const name=await askText({title:'Save set as playlist',icon:'headphones',ok:'Save',value:`Set · ${c.genres.map(prettySlug).join(' + ')} · ${c.mins} min · ${d}`});
  if(!name||!name.trim())return;
  try{
    let r=await jpost('/api/playlists',{action:'create',name:name.trim()}); const id=r.id;
    for(const t of Q.list) r=await jpost('/api/playlists',{action:'add_track',id,track:plTrack(t)});
    PLAYLISTS=r.playlists||PLAYLISTS; renderPlaylistNav(); toast('Saved “'+name.trim()+'”'); djRender();
  }catch(e){ failToast('Couldn’t save the set',e); }
}
async function djDownload(){
  const rels=Q.list.map(t=>{ const r=relForDl(t,true); if((t.n_tracks||t.track_count||1)>1)r.track={num:t.track_num||null,title:t.title||''}; DL_REL[r.url]=t; return r; });
  if(!rels.length)return;
  if(!(await askConfirm({title:`Download all ${rels.length} tracks?`,icon:'download',ok:'Download',body:'Free and name-your-price tracks download in your chosen format. Paid ones are saved as [LQ] 128 kbps previews so you can test the set before buying.'})))return;
  const allPaid=Q.list.every(t=>{ const P=PRICES[t.releaseUrl]||t.price_info; return P&&P.free===false&&+P.price>0; });
  if(!allPaid&&!(await ensureDlSetup()))return;
  await queueDownloads(rels);
}
function openSets(){
  view.type='djset'; view.cfg=null; view.reopen=()=>openSets();
  activeNav('navSets'); $('filters').classList.remove('show');
  if(DJ.set)Q.list=DJ.set; else Q.list=[];
  djRender();
}
function djRender(loading){
  if(view.type!=='djset')return;
  const c=DJ.cfg, L=Q.list, sum=djSum(L), target=(+c.mins||60)*60;
  setHero('headphones','DJ Sets',L.length&&!loading?`${L.length} tracks · ${djClock(sum)} of ${c.mins} min · ${c.genres.map(g=>'#'+g).join(' + ')}`:'Pick a length and genres — get a set that fills it',null,{kicker:freeOnly()?'Free & name-your-price':'All releases'});
  const box=$('rows'); box.innerHTML='';
  $('playAll').style.display=L.length&&!loading?'':'none';
  const b=el('div','djb');
  const mins=[30,45,60,90,120,180];
  b.innerHTML=`<div class="djrow"><span class="djlbl">Set length</span><div class="tchips">${mins.map(m=>`<button class="tchip${+c.mins===m?' on':''}" data-min="${m}">${m>=60&&m%60===0?(m/60)+' h':m+' min'}</button>`).join('')}
      <label class="djcustom${mins.includes(+c.mins)?'':' on'}"><input type="number" min="5" max="600" step="5" value="${esc(String(c.mins))}" aria-label="Set length in minutes"> min</label></div></div>
    <div class="djrow"><span class="djlbl">Genres</span><div class="tchips djg">${[...new Set([...c.genres,...DJ_GENRES])].map(g=>`<button class="tchip${c.genres.includes(g)?' on':''}" data-g="${esc(g)}">${esc(prettySlug(g))}</button>`).join('')}
      <input class="djtag" placeholder="+ any Bandcamp tag" aria-label="Add a genre tag"></div></div>
    <div class="djrow"><span class="djlbl">Pick from</span><div class="tchips">${DJ_SLICES.map(([k,l])=>`<button class="tchip${c.slice===k?' on':''}" data-sl="${k}">${l}</button>`).join('')}</div></div>
    <div class="djrow"><span class="djlbl">Tracks</span><div class="tchips">${Object.entries(DJ_LEN).map(([k,v])=>`<button class="tchip${c.len===k?' on':''}" data-len="${k}">${v[2]}</button>`).join('')}
      <span class="djsep"></span><button class="tchip${c.skipHeard?' on':''}" data-t="skipHeard">${icon('check')} Skip heard</button><button class="tchip${c.oneArtist?' on':''}" data-t="oneArtist">${icon('users')} One per artist</button></div></div>
    <div class="djgo"><button class="play-all djbuild"${loading?' disabled':''}>${loading?'Building…':(L.length?icon('refresh')+' Rebuild set':icon('headphones')+' Build set')}</button>
      ${L.length&&!loading?`<button class="btn djsave">${icon('plus')} Save as playlist</button><button class="btn djdl">${icon('download')} Download set</button>`:''}
      ${L.length&&!loading?`<span class="djmeter" title="Set length vs target"><i style="width:${Math.min(100,sum/target*100).toFixed(1)}%"></i></span><span class="djtot">${djClock(sum)} / ${djClock(target)}</span>`:''}</div>`;
  const upd=fn=>{ fn(); djSave(); djRender(); };
  b.querySelectorAll('[data-min]').forEach(x=>x.onclick=()=>upd(()=>{ c.mins=+x.dataset.min; }));
  const mi=b.querySelector('.djcustom input'); mi.onchange=()=>{ const v=Math.round(+mi.value); if(v>=5&&v<=600)upd(()=>{ c.mins=v; }); };
  b.querySelectorAll('[data-g]').forEach(x=>x.onclick=()=>upd(()=>{ const g=x.dataset.g; c.genres=c.genres.includes(g)?c.genres.filter(y=>y!==g):[...c.genres,g]; }));
  const ti=b.querySelector('.djtag'); ti.onkeydown=e=>{ if(e.key!=='Enter')return; const g=ti.value.trim().toLowerCase().replace(/^#/,'').replace(/\s+/g,'-'); if(g)upd(()=>{ if(!c.genres.includes(g))c.genres.push(g); }); };
  b.querySelectorAll('[data-sl]').forEach(x=>x.onclick=()=>upd(()=>{ c.slice=x.dataset.sl; }));
  b.querySelectorAll('[data-len]').forEach(x=>x.onclick=()=>upd(()=>{ c.len=x.dataset.len; }));
  b.querySelectorAll('[data-t]').forEach(x=>x.onclick=()=>upd(()=>{ c[x.dataset.t]=!c[x.dataset.t]; }));
  b.querySelector('.djbuild').onclick=()=>djBuild();
  const sv=b.querySelector('.djsave'); if(sv)sv.onclick=djSaveSet;
  const dl=b.querySelector('.djdl'); if(dl)dl.onclick=djDownload;
  box.appendChild(b);
  if(loading){ const w=el('div'); box.appendChild(w); loadingBox(w,`Digging ${c.genres.map(g=>'#'+g).join(', ')} for a ${c.mins}-minute set…`); return; }
  if(!L.length){
    const saved=(PLAYLISTS||[]).filter(p=>/^Set · /.test(p.name));
    if(saved.length){ const h=el('div','section'); h.textContent='Your saved sets'; box.appendChild(h);
      const g=el('div','tchips djsaved'); saved.forEach(p=>{ const x=el('button','tchip'); x.innerHTML=icon('headphones')+' '+esc(p.name.replace(/^Set · /,''))+` <i>${djClock(djSum(p.items))}</i>`; x.onclick=()=>navTo(()=>openPlaylist(p)); g.appendChild(x); }); box.appendChild(g); }
    if(DJ.set&&!DJ.set.length)stateBox(box,'Not enough tracks matched — add genres, allow any length, or turn off “Skip heard”.',null,'headphones');
    return;
  }
  let at=0;
  L.forEach((t,i)=>{ const r=rowEl(t,i);
    const m=r.querySelector('.meta'); if(m)m.insertAdjacentHTML('afterbegin',`<span class="djat" title="Starts at this point in the set">${icon('clock')} ${djClock(at)}</span>${t._g?`<span class="rtag djg1">${esc(t._g)}</span>`:''}`);
    at+=+t.duration||0;
    const sw=el('button','iconbtn djswap'); sw.title='Swap for another track of similar length'; sw.setAttribute('aria-label',sw.title); sw.innerHTML=icon('shuffle');
    sw.onclick=e=>{ e.stopPropagation(); djSwap(i); };
    r.querySelector('.acts').prepend(sw);
    box.appendChild(r); });
  enrichPrices();
}
$('playAll').onclick=()=>{ if(!Q.list.length)return; let i=(hidesHeard(view.type)||hidesKept(view.type))?Q.list.findIndex(t=>!skipHeard(t)):0; play(i<0?0:i); };

/* ---------- render rows ---------- */
// Friendly per-view empty states (instead of a bare "Empty.").
const EMPTY_MSG={
  liked:'No liked tracks yet — tap the heart on any track to keep it here.',
  playlist:'This playlist is empty — add tracks with the + button on any row.',
  collection:'Your collection is empty.', wishlist:'Your wishlist is empty.',
  tagged:'No tracks with this tag yet.', smartfeed:'Nothing to recommend yet.',
};
/* Free Finds "seen" memory: a release whose row stays on screen ~1 s is reported
   (batched) to /api/ff_seen, so the next visit serves releases you haven't seen. */
const FFSEEN={pending:new Set(), sent:new Set(), timers:new WeakMap(), io:null, flushT:0};
function ffSeenFlush(){
  clearTimeout(FFSEEN.flushT); FFSEEN.flushT=0;
  if(!FFSEEN.pending.size)return;
  const urls=[...FFSEEN.pending]; FFSEEN.pending.clear(); urls.forEach(u=>FFSEEN.sent.add(u));
  if(FFSEEN.sent.size>5000)FFSEEN.sent.clear();
  jpost('/api/ff_seen',{urls}).catch(()=>urls.forEach(u=>{ FFSEEN.sent.delete(u); FFSEEN.pending.add(u); }));
}
function ffSeenObserve(row,t){
  const u=t&&t.releaseUrl; if(!u||FFSEEN.sent.has(u)||typeof IntersectionObserver!=='function')return;
  row.dataset.ffu=u;
  FFSEEN.io||=new IntersectionObserver(es=>es.forEach(e=>{
    const r=e.target, url=r.dataset.ffu;
    if(e.isIntersecting&&e.intersectionRatio>=.6){
      if(!FFSEEN.timers.has(r))FFSEEN.timers.set(r,setTimeout(()=>{ FFSEEN.timers.delete(r); FFSEEN.io.unobserve(r);
        if(!r.isConnected||FFSEEN.sent.has(url)||document.hidden)return;
        FFSEEN.pending.add(url); if(!FFSEEN.flushT)FFSEEN.flushT=setTimeout(ffSeenFlush,4000); },1000));
    } else { clearTimeout(FFSEEN.timers.get(r)); FFSEEN.timers.delete(r); }
  }),{threshold:[0,.6]});
  FFSEEN.io.observe(row);
}
document.addEventListener('visibilitychange',()=>{ if(document.hidden)ffSeenFlush(); });
/* Long lists render in two steps so a view change never blocks on one long frame: the
   first screen of rows (ROWS_FIRST, more when a scroll position must be restored) goes
   in synchronously, the rest streams in small batches on idle time (requestIdleCallback,
   bounded by its deadline; rAF/setTimeout fallback). Each batch goes right after the
   last streamed row, so trailing .heardnote / .more / .endnote stay last. Rows removed
   from Q.list meanwhile (Not for me) are skipped. A new renderRows / appendRows, or the
   list being cleared, cancels or flushes the stream (flushRowStream). */
const ROWS_FIRST=14;
const _ric=window.requestIdleCallback?(f=>requestIdleCallback(f,{timeout:250})):(f=>setTimeout(()=>f({timeRemaining:()=>6,didTimeout:false}),16));
function cancelRowStream(box){ if(box&&box._rowJob)box._rowJob=null; }
function flushRowStream(box){ box=box||$('rows'); const j=box&&box._rowJob; if(j)j.step(null,true); }
// items: nodes or node factories (a factory may return null to skip). `first` of them go in
// now; the rest follow in idle-time batches. Only .trow nodes count toward a batch's size.
function streamNodes(box,items,done){
  cancelRowStream(box);
  const job={i:0,started:false,step:null,made:[]}; box._rowJob=job;
  // Insert after the last node of THIS stream still in the box (after a row's open drop-down).
  const anchor=()=>{ for(let k=job.made.length-1;k>=0;k--){ const r=job.made[k]; if(r.isConnected&&r.parentNode===box)return (r._drop&&r._drop.isConnected&&r._drop.parentNode===box)?r._drop:r; } return null; };
  const put=(limit,deadline)=>{
    const at=job.started?anchor():null;
    if(job.started&&!at){ box._rowJob=null; return; }   // list cleared meanwhile (new view / loading box)
    const frag=document.createDocumentFragment(); let n=0;
    while(job.i<items.length&&(limit==null||n<limit)){
      if(deadline&&n>=2&&deadline.timeRemaining()<3)break;   // keep idle batches inside the frame budget
      const it=items[job.i++], nd=typeof it==='function'?it():it; if(!nd)continue;
      job.made.push(nd); frag.appendChild(nd); if(nd.classList&&nd.classList.contains('trow'))n++;
    }
    if(at)at.after(frag); else box.appendChild(frag);
    job.started=true;
  };
  job.step=(deadline,all)=>{
    if(box._rowJob!==job)return;
    put(all?null:(deadline?24:8),all?null:deadline);
    if(box._rowJob!==job)return;
    if(job.i<items.length){ if(!all)_ric(d=>job.step(d)); return; }
    box._rowJob=null; if(done)done();
  };
  return {first:n=>{ put(n,null); if(box._rowJob!==job)return; if(job.i<items.length)_ric(d=>job.step(d)); else { box._rowJob=null; if(done)done(); } }};
}
// Track rows: skips tracks taken out of Q.list meanwhile (Not for me) and numbers by position.
function streamRows(box,items,mk,done){ return streamNodes(box,items.map(t=>()=>Q.list.indexOf(t)>=0?mk(t):null),done); }
/* Back to top: a small floating button once the list is scrolled ~3 screens down. */
(function backToTop(){
  const sc=()=>document.querySelector('.main');
  const b=el('button','iconbtn totop'); b.type='button'; b.innerHTML=icon('chevron'); b.title='Back to top'; b.setAttribute('aria-label','Back to top');
  b.onclick=()=>{ const m=sc(); if(m)m.scrollTo({top:0,behavior:MOTION.ok?'smooth':'auto'}); };
  if(document.readyState!=='loading')document.body.appendChild(b); else document.addEventListener('DOMContentLoaded',()=>document.body.appendChild(b));
  let raf=0;
  document.addEventListener('scroll',e=>{ const m=sc(); if(e.target!==m||raf)return; raf=requestAnimationFrame(()=>{ raf=0;
    b.classList.toggle('on',m.scrollTop>m.clientHeight*3); }); },{capture:true,passive:true});
})();
function renderRows(opt){
  const box=$('rows'); cancelRowStream(box); box.innerHTML='';
  $('playAll').style.display=Q.list.length?'':'none';
  if(!Q.list.length){ stateBox(box,esc(EMPTY_MSG[view.type]||'Nothing here yet.')); return; }
  // Enough rows to cover the viewport, or the restored scroll position on Back.
  const first=ROWS_FIRST+Math.ceil(((opt&&opt.scroll)||0)/50);
  const deco=opt&&opt.decorate;
  streamRows(box,Q.list,t=>{ const r=rowEl(t,Q.list.indexOf(t)); if(deco)deco(t,r); return r; },()=>{ refreshHeardNote(); enrichPrices(); }).first(first);
  moreBtn();
  refreshHeardNote();
  enrichPrices();
}
// Stream new rows into #rows WITHOUT clearing it; each gets .reveal + a small stagger
// and is inserted before any trailing .more button so "Load more" stays last.
function appendRows(tracks,startIndex){
  const box=$('rows'); if(!box)return;
  flushRowStream(box);   // earlier rows still streaming in go first
  const more=box.querySelector('.more'), frag=document.createDocumentFragment();
  (tracks||[]).forEach((t,k)=>{
    const row=rowEl(t,startIndex+k);
    if(k<MOTION.maxStagger){ row.classList.add('reveal'); row.style.animationDelay=(k*MOTION.stagger)+'ms'; }
    frag.appendChild(row);
  });
  box.insertBefore(frag,more);   // before .more (or null = append)
  if(Q.list.length)$('playAll').style.display='';
  refreshHeardNote();
}
const fmtDate=ts=>{ if(!ts)return''; const d=new Date(ts*1000); return d.toLocaleDateString(undefined,{month:'short',day:'numeric'}); };
/* #genre chips on a row's meta line: the release's own tags (Free Finds, My Feed, tralbum /
   release-page data, the station tag it was found by…); with none known yet, its Bandcamp
   top-level genre (genre_id) as a stand-in (.gen) until real tags arrive (fillTags). */
const GENRE_TAG={1:'acoustic',2:'alternative',3:'ambient',4:'blues',5:'classical',6:'comedy',7:'country',9:'devotional',10:'electronic',11:'experimental',12:'folk',13:'funk',
  14:'hip-hop-rap',15:'jazz',16:'kids',17:'latin',18:'metal',19:'pop',20:'punk',21:'r-b-soul',22:'reggae',23:'rock',24:'soundtrack',25:'spoken-word',26:'world'};
const normTag=x=>String(x||'').trim().toLowerCase().replace(/\s+/g,'-');
function tagChipsHTML(t){
  const own=(Array.isArray(t.tags)?t.tags:[]).filter(x=>typeof x==='string'&&x).slice(0,4);
  const g=!own.length&&GENRE_TAG[t.genre_id];
  return (own.length?own:g?[g]:[]).map(tg=>`<span class="rtag${own.length?'':' gen'}" role="button" tabindex="0" title="Play the #${esc(tg)} station" data-tag="${esc(tg)}">${esc(tg)}</span>`).join('');
}
function bindTagChips(row){
  row.querySelectorAll('.meta .rtag').forEach(x=>{ x.onclick=e=>{ e.stopPropagation(); navTo(()=>playStation({name:'#'+x.dataset.tag,tags:[x.dataset.tag],slice:'new'})); };
    x.onkeydown=e=>{ if(e.key==='Enter'||e.key===' '){ e.preventDefault(); x.click(); } }; });
}
// Late release data (price check, drop-down tracklist, tralbum) for a row already on screen:
// fill the tags / year it lacked, and redraw the meta chips in place. No request of its own.
function fillRelInfo(t,info){
  if(!t||!info)return;
  let dirty=false;
  const tags=(Array.isArray(info.tags)?info.tags:[]).filter(x=>typeof x==='string'&&x).map(normTag);
  if(tags.length&&!(Array.isArray(t.tags)&&t.tags.length)){ t.tags=tags.slice(0,8); dirty=true; }
  const y=+info.year||yearOf(info.release_date); if(y&&!relYear(t)){ t.year=y; dirty=true; }
  if(dirty)redrawMeta(t);
}
// Re-render a row's badges / year / tags (keeps the rest of the row, and the reason line).
function redrawMeta(t){
  const row=t&&t._row; if(!row||!row.isConnected||row._t!==t)return;
  const m=row.querySelector(':scope > .ti > .meta'); if(!m)return;
  const keep=[...m.children].filter(x=>!x.matches('.bdg,.ryear,.rtag:not(.djg1),.reason.mass'));   // e.g. kept / heard / new badges added by views
  m.innerHTML=badgesHTML(t)+tagChipsHTML(t); m.prepend(...keep);
  bindTagChips(row);
}
function rowEl(t,i){
  const row=el('div','trow');t._row=row; row._t=t;
  const _a=anchorTrack(); if(_a&&sameStream(_a,t)){ row.classList.add('playing'); queueMicrotask(syncAlbumDrop); }
  queueMicrotask(()=>applyHeardMark(t,row));   // heard: kept (badge) or passed (hidden / grayed + 'heard')
  queueMicrotask(()=>fitTitle(row.querySelector('.tt')));
  const liked=isLiked(t);
  const album=(t.album&&t.album!==t.title)?` <span class="alb">· ${esc(t.album)}</span>`:'';
  const ntr=`<span class="ntr" title="Tracks on this release">${t.n_tracks?'· '+esc(ntrLabel(t.n_tracks))+(t.rel_secs?' · '+fmtTime(t.rel_secs):''):''}</span>`;
  // meta line (one template for every list): badges · year · #tags; the reason / why gets its own line
  const meta=[];
  const bdg=badgesHTML(t); if(bdg)meta.push(bdg);
  meta.push(tagChipsHTML(t));
  const why=[];
  if(t.reason)why.push(`<span class="reason">${esc(t.reason)}</span>`);
  if(t.why)why.push(`<span class="why">“${esc(t.why)}”</span>`);
  const right=t._dur!=null?(t._dur?fmtTime(t._dur):''):t.date?fmtDate(t.date):(t.duration?fmtTime(t.duration):'');
  row.innerHTML=`<div class="ix">${i+1}</div>
    <div class="artwrap"><img class="art" src="${esc(artFor(t))}" data-ph="${esc(artSeed(t))}" loading="lazy" decoding="async" width="44" height="44" alt=""><div class="ov">${icon('play')}</div></div>
    <div class="ti"><div class="tt" role="button" tabindex="0">${esc(t.title||'—')}</div>
      <div class="ar">${t.artistUrl||t.releaseUrl?`<a href="#" data-ext="${esc(t.artistUrl||t.releaseUrl)}">${esc(t.artist||'')}</a>`:esc(t.artist||'')}${album}${ntr}</div>
      <div class="meta">${meta.join('')}</div>${why.length?`<div class="mwhy">${why.join('')}</div>`:''}</div>
    <div class="acts">
      <button class="iconbtn lk ${liked?'on':''}" aria-pressed="${liked}" title="Like (also adds to your Bandcamp wishlist)">${icon('heart')}</button>
      <button class="iconbtn dislk" title="Not for me — never show this artist again">${icon('heartOff')}</button>
      <button class="iconbtn rpause" title="Pause / play (Space)" aria-label="${audio.paused?'Play':'Pause'}">${icon(audio.paused?'play':'pause')}</button>
      <button class="iconbtn skimbtn rskim${SKIM.on?' on':''}" aria-pressed="${SKIM.on}" title="Skim on/off — play a slice of each track, then move on (S)" aria-label="Skim">${icon('next')}</button>
      <button class="iconbtn artp" title="Artist page — browse their releases in the app">${icon('user')}</button>
      <button class="iconbtn sup" title="Supporters — who bought this, and what else they bought">${icon('users')}</button>
      <button class="iconbtn alb" title="Play full release">${icon('disc')}</button>
      <button class="iconbtn addpl" title="Add to playlist">${icon('plus')}</button>
      <button class="iconbtn tagbtn" title="Tag">${icon('tag')}</button>
      <button class="iconbtn cp" title="Copy release name (Artist - Release)">${icon('copy')}</button>
      <button class="iconbtn shr" title="Share this track">${icon('share')}</button>
      <button class="iconbtn crt" title="${esc(CART_TIPS[0])}">${icon('cart')}</button>
      <button class="iconbtn bc" title="Open on Bandcamp (buy / support)">${icon('external')}</button>
      <button class="iconbtn dl" title="Download (free / name-your-price) — paid releases save an [LQ] preview">${icon('download')}</button>
      <button class="iconbtn morebtn" title="More actions" aria-label="More actions" aria-haspopup="menu">${icon('ellipsis')}</button>
    </div>
    ${dropBtnHTML(t)}<div class="side2"><span class="price"></span><span class="dur">${esc(right)}</span></div>`;
  if(row.classList.contains('playing')){ const aw=row.querySelector('.artwrap'); if(aw)aw.insertAdjacentHTML('beforeend',EQ_HTML); }   // re-rendered playing row keeps its equalizer
  // The row's position is looked up at tap time, so a row can be removed in place
  // (Not for me, a like in For You) without rebuilding the whole list.
  if(view.type==='freefinds')ffSeenObserve(row,t);
  const at=()=>{ const k=Q.list.indexOf(t); return k>=0?k:i; };
  row.querySelector('.artwrap').onclick=()=>playFromRow(at());
  row.querySelector('.tt').onclick=()=>playFromRow(at());
  const al=row.querySelector('.ar a'); if(al)al.onclick=e=>{e.preventDefault(); e.stopPropagation(); openArtistOf(t);};
  bindTagChips(row);
  row.querySelector('.tagbtn').onclick=e=>tagMenu(e.currentTarget,t);
  row.querySelector('.lk').onclick=e=>toggleLike(t,e.currentTarget);
  row.querySelector('.dislk').onclick=e=>{ e.stopPropagation(); dislikeTrack(t); };
  row.querySelector('.rskim').onclick=e=>{ e.stopPropagation(); toggleSkim(); };
  row.querySelector('.rpause').onclick=e=>{ e.stopPropagation(); togglePlay(); };
  row.querySelector('.sup').onclick=()=>navTo(()=>openSupporters(t));
  row.querySelector('.artp').onclick=e=>{ e.stopPropagation(); openArtistOf(t); };
  row.querySelector('.addpl').onclick=e=>addToPlaylistMenu(e.currentTarget,t);
  row.querySelector('.alb').onclick=()=>navTo(()=>playAlbum(t));
  row.querySelector('.bc').onclick=()=>openExt(t.releaseUrl);
  row.querySelector('.cp').onclick=e=>{ e.stopPropagation(); copyRelease(t); };
  row.querySelector('.shr').onclick=e=>{ e.stopPropagation(); shareTrack(t); };
  bindCartBtn(row.querySelector('.crt'),{get:()=>t,whole:!(view.type==='playlist'||t._cart&&t._cart.track),tips:CART_TIPS});
  row.querySelector('.dl').onclick=()=>download(t);
  row.querySelector('.morebtn').onclick=e=>{ e.stopPropagation(); openRowSheet(row,t); };
  const chev=row.querySelector(':scope > .albdrop-btn'); if(chev)chev.onclick=e=>{ e.stopPropagation(); toggleRowDrop(row,t); };
  // price chip: known now (discover / feed carry it), else filled lazily by enrichPrices
  const pc=row.querySelector('.price');
  let pinfo=PRICES[t.releaseUrl]||t.price_info;
  if(pinfo&&t.releaseUrl&&PRICES[t.releaseUrl]!==pinfo){ PRICES[t.releaseUrl]=pinfo; capObj(PRICES,PRICES_CAP); }
  if(pc&&t.free_kind){ pc.innerHTML=freeKindHTML(t.free_kind); }
  else if(pc&&pinfo){ setPriceEl(pc,pinfo); }
  return row;
}
// After a "Not for me": if what's playing is the disliked track / release / artist,
// move straight on to the next track (from anywhere: row, player, notification, swipe).
function skipIfDisliked(t,u){
  const c=curTrack(); if(!c||!audio.src)return;
  if(c===t||c.releaseUrl===u||(!EXCL_OWN_Q.has(PQ.type)&&isExcludedT(c))){ next(); revealPlaying(); }
}
// Bring the playing row into view once removed rows (and their open tracklists) have
// finished collapsing — measuring earlier lands it off screen after a long release goes.
function revealPlaying(){
  const wait=MOTION.ok?(MOTION.dur3||320)+240:0;
  setTimeout(()=>requestAnimationFrame(()=>{
    const r=document.querySelector('.rows .trow.playing'), m=document.querySelector('.main'); if(!r||!m)return;
    const rr=r.getBoundingClientRect(), mr=m.getBoundingClientRect(), pl=document.querySelector('.player'), ph=pl?pl.offsetHeight:0;
    if(rr.top<mr.top+56||rr.bottom>mr.bottom-ph-16){
      const top=m.scrollTop+rr.top-mr.top-Math.max(56,(mr.height-ph-rr.height)/3);
      m.scrollTo({top:Math.max(0,top),behavior:MOTION.ok?'smooth':'auto'});
    }
    replay(r,'nowpulse');   // a short pulse marks the track that took over
  }),wait);
}
// Hide a release everywhere (and teach the recommender) — shared by rows + player.
async function dislikeTrack(t){
  const u=t&&t.releaseUrl; if(!u){toast('Nothing to hide');return false;}
  // "Not for me" = this ARTIST, everywhere from now on (feeds, Free Finds, stations,
  // fan pages…), plus this release. A compilation's "Various Artists" can't be banned
  // as an artist, so there it's just the release.
  const name=String(t.artist||'').trim(), artistOk=artistTokens(name).length>0;
  try{ beacon('dislike',t);
    let d=await jpost('/api/exclusions',{action:'add',kind:'release',value:u,label:(name+' – '+(t.album||t.title||'')).trim()||u});
    if(artistOk) d=await jpost('/api/exclusions',{action:'add',kind:'artist',value:name,label:name});
    setExcl(d.exclusions);
    const msg=artistOk?`Hidden ${name} — you won’t see their releases again`:'Hidden — you won’t see this release again';
    const undo={label:'Undo',fn:async()=>{
      const ok=await exclAction({action:'remove',value:u},'Couldn’t undo')&&(!artistOk||await exclAction({action:'remove',value:name},'Couldn’t undo'));
      if(ok)toast(artistOk?`${name} is back — they’ll show up again`:'Release restored');
    }};
    if(view.type==='following'){ folHideRelease(u); toast(msg,false,undo); skipIfDisliked(t,u); return true; }
    if(view.type==='djset'){ djDrop(u); toast('Hidden — swapped in another track',false,undo); return true; }   // swaps in place (the play queue shares the array)
    // Take every row by that artist (or of that release) out of the list in place —
    // except in your own lists, where only an explicit release hide applies.
    const own=EXCL_OWN_Q.has(view.type);
    const hit=x=>x.releaseUrl===u||(!own&&isExcludedT(x));
    const gone=(Q.list||[]).filter(hit);
    Q.list=(Q.list||[]).filter(x=>!hit(x));
    if(view.type==='myfeed'){ if(MYFEED.data)['tracks','fan_picks'].forEach(k=>{ if(Array.isArray(MYFEED.data[k]))MYFEED.data[k]=MYFEED.data[k].filter(x=>!hit(x)); }); renderMyFeedRows(); }
    else if(gone.length)removeRows(gone);
    toast(msg,false,undo);
    skipIfDisliked(t,u);
    return true;
  }catch(err){ failToast('Couldn’t hide',err); return false; }
}
// Take rows out of the rendered list in place (no full re-render): their drop-down goes
// too, a day header left with no rows is dropped, and the visible numbers are re-counted.
// On screen, the rows collapse out and the ones below glide up (leaveEls); the re-count
// and the heard note wait for idle time instead of re-laying out the list in the same frame.
function removeRows(gone){
  const box=$('rows'), out=[];
  gone.forEach(t=>{ const r=t._row; t._row=null; if(!r||!r.isConnected)return;
    const p=r._drop; if(p){ r._drop=null; p._row=null; p.classList.add('closing'); p.classList.remove('auto'); if(p._anim)try{ p._anim.cancel(); }catch{} out.push(p); }   // the drop-down leaves with its row
    out.push(r); });
  const outSet=new Set(out), stays=x=>!outSet.has(x)&&!x.classList.contains('leaving');
  if(!Q.list.length&&![...box.querySelectorAll('.trow,.fanrow')].some(stays)){ out.forEach(x=>x.remove()); renderRows(); return; }   // last one gone: show the empty state
  box.querySelectorAll('.dgroup').forEach(g=>{ let nx=g.nextElementSibling; while(nx&&!stays(nx))nx=nx.nextElementSibling; if(!nx||!nx.classList.contains('trow'))out.push(g); });
  const byParent=new Map(); out.forEach(x=>{ const p=x.parentElement; if(!byParent.has(p))byParent.set(p,[]); byParent.get(p).push(x); });
  byParent.forEach((els,p)=>leaveEls(p,els));
  syncRowWave();
  _ric(()=>{ Q.list.forEach((t,k)=>{ const x=t._row&&t._row.isConnected&&t._row.querySelector(':scope > .ix'); if(x&&x.textContent!==String(k+1))x.textContent=String(k+1); });
    refreshHeardNote(); });
}
function fillTrackCount(t,n){ if(!n||t.n_tracks)return; t.n_tracks=n; const x=t._row&&t._row.querySelector('.ntr'); if(x)x.textContent='· '+ntrLabel(n);
  redrawMeta(t);   // the Single / EP / Album badge follows the count
  if(n===1&&t._row&&!t._row._drop){ const b=t._row.querySelector(':scope > .albdrop-btn'); if(b)b.classList.add('one'); } }   // a single: nothing to drop down
// lazy price enrichment for rows lacking a price (skips local library & already-priced rows)
async function enrichPrices(){
  const todo=[];
  Q.list.forEach(t=>{
    if(!t||!t.releaseUrl||t._local)return;
    const row=t._row, pc=row&&row.querySelector('.price'); if(!pc||pc.dataset.fixed)return;
    const P=PRICES[t.releaseUrl];
    if(P&&P.n_tracks)fillTrackCount(t,P.n_tracks);
    if(P)fillRelInfo(t,P);   // tags / year from a check already made (no new request for them)
    if(pc.textContent&&(t.n_tracks||(P&&'n_tracks' in P)))return;   // price + count known (or count unknowable)
    if(P&&'n_tracks' in P){ setPriceEl(pc,P); return; }
    if(!_priceWatch(t))todo.push(t);   // checked once its row comes on screen
  });
  if(todo.length)await _priceRun(todo);
}
// Price checks (one release-page fetch each on the server, cached there for days) only
// for rows that actually come on screen — a long My Feed / Following list used to
// price-check every row it rendered.
const _PRICE_Q=new Map();   // row element -> track, waiting for the next batch
let _priceIO=null, _priceFlushT=0;
function _priceWatch(t){
  const r=t&&t._row; if(!r||typeof IntersectionObserver!=='function')return false;
  _priceIO||=new IntersectionObserver(es=>{
    es.forEach(e=>{ if(!e.isIntersecting)return; _priceIO.unobserve(e.target); const x=e.target._priceT; if(x&&x._row===e.target)_PRICE_Q.set(e.target,x); });
    if(_PRICE_Q.size&&!_priceFlushT)_priceFlushT=setTimeout(()=>{ _priceFlushT=0; const ts=[..._PRICE_Q.values()]; _PRICE_Q.clear(); _priceRun(ts); },120);
  });
  if(r._priceT!==t){ r._priceT=t; _priceIO.observe(r); }
  return true;
}
async function _priceRun(todo){
  // One check per release (a release's tracks share it), and never two in flight for the same URL.
  const byUrl=new Map(); todo.forEach(t=>{ if(!byUrl.has(t.releaseUrl))byUrl.set(t.releaseUrl,[]); byUrl.get(t.releaseUrl).push(t); });
  await mapLimit([...byUrl.keys()],4,async url=>{
    const info=await priceOf(url);
    byUrl.get(url).forEach(t=>{ fillTrackCount(t,info.n_tracks); fillRelInfo(t,info);
      fillPrice(t._row,info); });
  });
}
const PRICE_INFLIGHT=new Map();
// One price check per release URL (cached in PRICES, never two in flight).
function priceOf(url){
  if(PRICES[url]&&'n_tracks' in PRICES[url])return Promise.resolve(PRICES[url]);
  let p=PRICE_INFLIGHT.get(url);
  if(!p){ p=jget('/api/free_check?url='+encodeURIComponent(url)).catch(()=>null)
            .then(s=>{ const info=(s&&s.ok)?{free:s.free,nyp:s.nyp,price:s.price,currency:s.currency,n_tracks:s.n_tracks,tags:s.tags,year:s.year}:{};
              if(!(s&&s.retry)){ PRICES[url]=info; capObj(PRICES,PRICES_CAP); }   // server paused background checks: ask again later
              return info; })
            .finally(()=>PRICE_INFLIGHT.delete(url));
          PRICE_INFLIGHT.set(url,p); }
  return p;
}

async function playAlbum(t){
  const url=t.releaseUrl;if(!url)return;
  const _seq=++NAV_SEQ;
  toastHTML('<span class="spin" aria-hidden="true"></span> Loading album…');
  let d,err; try{ d=await jget('/api/tracks?url='+encodeURIComponent(url)); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(err){ failToast('Couldn’t load the album',err,()=>playAlbum(t)); return; }
  if(!d||!d.ok||!(d.tracks||[]).length){toast('No playable tracks on this release',true);return;}
  const tracks=d.tracks.filter(x=>x.stream).map(x=>({title:x.title,track_num:x.num,album:d.title,artist:d.artist,stream:x.stream,duration:x.duration,releaseUrl:url,artistUrl:t.artistUrl,n_tracks:d.tracks.length,
    art_id:t.art_id||d.art_id,rel:t.rel,item_id:d.item_id||t.item_id,item_type:d.item_type||t.item_type,band_id:d.band_id||t.band_id,genre_id:t.genre_id,tags:d.tags,year:d.year||t.year}));
  setHero('disc',d.title||t.title,`${d.artist} · ${tracks.length} tracks`,(t.art_id||d.art_id)?artUrl(t.art_id||d.art_id,16):null,{kicker:'Release'});view.type='album';view.cfg=null;
  { const bid=d.band_id||t.band_id; if(bid)followBtn(heroBtn(icon('userPlus')+' Follow',null),{band_id:bid,artist:d.artist||t.artist||'',artistUrl:t.artistUrl||bandRoot(url),art_id:t.art_id||d.art_id}); }   // follow the release's artist/label (+ folders)
  heroBtn(icon('users')+' Supporters',()=>navTo(()=>openSupporters(tracks[0]||t)));
  heroBtn(icon('external')+' Open on Bandcamp',()=>openExt(url));
  heroBtn(icon('share')+' Share',()=>shareRelease({...t,releaseUrl:url,album:d.title||t.album,artist:d.artist||t.artist}));
  Q.list=tracks;$('rows').innerHTML='';appendRows(tracks,0);play(0);   // reveal album rows with a stagger
}

/* ---------- artist / label discography (latest first, continuous) ----------
   artistLoadInto walks the discography, fetching whole releases and appending every
   playable track (deduped by stream) into `list` until it holds at least `want` tracks
   or the discography is exhausted. The play queue can keep pulling from this even when
   the user browses away — so an artist/label radio plays the WHOLE discography. */
async function artistLoadInto(cfg, list, want, onBatch){
  if(!cfg)return;
  while(!cfg.exhausted && list.length<want){
    if(cfg.di>=cfg.discog.length){ cfg.exhausted=true; break; }
    const it=cfg.discog[cfg.di++];
    let d; try{ d=await jget('/api/tralbum?band_id='+cfg.bandId+'&id='+it.item_id+'&type='+it.item_type); }catch{ d=null; }
    if(!d||!d.ok)continue;
    const seen=new Set(list.map(t=>t.stream));
    const added=[];
    for(const tr of (d.tracks||[])){
      if(!tr.stream||seen.has(tr.stream))continue;
      seen.add(tr.stream);
      const row={title:tr.title, track_num:tr.track_num, n_tracks:(d.tracks||[]).length, album:d.title, artist:(d.artist||cfg.name), stream:tr.stream, releaseUrl:d.url, artistUrl:'',
        art_id:(it.art_id||d.art_id), rel:{url:d.url,title:d.title}, item_id:it.item_id,
        item_type:(it.item_type==='track'?'t':'a'), band_id:cfg.bandId, tags:d.tags||[], year:d.year||it.year||yearOf(it.release_date)||undefined};
      if(d.n_tracks)row.n_tracks=d.n_tracks;
      list.push(row); added.push(row);
    }
    if(added.length && onBatch) onBatch(added);   // stream this album's tracks in
  }
}
// Browse an artist / label inside the app (never the Bandcamp site): by band id,
// else look it up from the release page; Bandcamp only if that fails.
async function openArtistOf(t){
  if(!t)return;
  if(t.band_id){ navTo(()=>openArtist(t.band_id,t.artist)); return; }
  const url=t.releaseUrl||t.url;
  if(url){ try{ const d=await albumTracks(url); if(d&&d.band_id){ t.band_id=d.band_id; navTo(()=>openArtist(d.band_id,t.artist||d.artist)); return; } }catch{} }
  toast('Couldn’t find this artist’s page in the app — opening Bandcamp'); openExt(t.artistUrl||url);
}
async function openArtist(bandId,name){
  view.type='artist';const _seq=++NAV_SEQ;view.cfg={bandId,name,discog:[],di:0,exhausted:false};
  setHero('disc',name||'Artist','Whole discography · latest first',null,{kicker:'Artist / label'});
  const fb=followBtn(heroBtn(icon('userPlus')+' Follow',null),{band_id:bandId,artist:name||''});   // Follow ⇄ Following (+ folder picker)
  activeNav('navSearch');$('filters').classList.remove('show');
  loadingBox($('rows'),'Loading discography…');
  let d,err; try{ d=await jget('/api/band?band_id='+encodeURIComponent(bandId)); }catch(e){ err=e; }
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(err||(d&&d.ok===false)){ Q.list=[]; view.cfg.exhausted=true; $('playAll').style.display='none';
    errorBox($('rows'),'Couldn’t load the discography: '+((d&&d.error)||errMsg(err)),()=>openArtist(bandId,name)); return; }
  if(!d||!(d.items||[]).length){ Q.list=[]; view.cfg.exhausted=true; $('playAll').style.display='none'; stateBox($('rows'),'No releases found.'); return; }
  view.cfg.discog=d.items; view.cfg.name=d.name||name;
  { const u=d.url||bandRoot((d.items[0]||{}).url||(d.items[0]||{}).item_url||''); if(u)heroBtn(icon('share')+' Share',()=>shareArtist(view.cfg.name,u));
    fb._fs.artist=view.cfg.name||fb._fs.artist; if(u)fb._fs.artistUrl=u; if(!fb._fs.art_id&&d.items[0])fb._fs.art_id=d.items[0].art_id||null; if(fb.isConnected)syncFollowBtn(fb); }
  Q.list=[]; $('playAll').style.display='none';
  loadingBox($('rows'),'Loading tracks…');   // keep the skeleton until the first release lands (was a blank list)
  let started=false, first=true;
  await artistLoadInto(view.cfg, Q.list, 50, (added)=>{   // stream each album's tracks in as they load
    if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
    if(first){ first=false; $('rows').innerHTML=''; }
    const at=Q.list.length-added.length;
    appendRows(added, at);
    if(!started && PQ.i<0 && audio.paused){ started=true; play(0); }   // nothing playing: start the discography; else just browse
  });
  if(_seq!==NAV_SEQ)return;   // a newer view superseded this one
  if(first)$('rows').innerHTML='';
  moreBtn();   // trailing "Load more" once the discography stops streaming
  if(!Q.list.length)stateBox($('rows'),'No playable tracks found in this discography.');
}
async function loadArtistNext(autoplay){
  const cfg=view.cfg, list=Q.list, at=list.length;
  await artistLoadInto(cfg, list, list.length+20, (added)=>{
    if(view.cfg!==cfg||Q.list!==list)return;   // browsed away: keep loading the list, don't touch the new view
    appendRows(added, list.length-added.length);
  });
  if(view.cfg!==cfg||Q.list!==list)return;
  moreBtn();
  if(autoplay&&list.length>at)play(at);
}

/* ---------- like ---------- */
/* Likes are exact: a TRACK like (row / drop-down track line / player / notification
   heart) wishlists just that track on Bandcamp (item_type 't', the track's own id);
   a RELEASE like (drop-down header / release card heart) wishlists the release.
   LIKED entries carry kind:'track'|'release' (+ track_id); entries saved before
   that are release likes. Unliking removes exactly the stored entry and its wishlist item. */
// A track's own Bandcamp id: known, a single-track release's id, or read off its preview URL.
function trackIdOf(t){ if(!t)return ''; if(t.track_id)return String(t.track_id);
  if(String(t.item_type||'').startsWith('t')&&t.item_id)return String(t.item_id); return streamTid(t.stream); }
const likeKind=l=>l&&l.kind==='track'?'track':'release';
const likeScopeOf=t=>t&&t._likeKind==='release'?'release':'track';   // Liked-view rows of release likes act on the release
function likedEntry(t,scope){
  if(!t)return null;
  scope=scope||likeScopeOf(t);
  const u=t.releaseUrl||t.url;
  const relHit=l=>likeKind(l)==='release'&&(l.url?l.url===u:!!(l.stream&&t.stream&&streamKey(l.stream)===streamKey(t.stream)));
  if(scope==='release')return LIKED.find(relHit)||null;
  const id=trackIdOf(t);
  return LIKED.find(l=>{ if(likeKind(l)!=='track')return false;
      const lid=l.track_id?String(l.track_id):''; if(lid&&id)return lid===id;
      return !!u&&l.url===u&&normT(l.title)===normT(t.title); })
    ||(String(t.item_type||'').startsWith('t')?LIKED.find(relHit):null)||null;   // a single-track release IS the track
}
function isLiked(t,scope){ return !!likedEntry(t,scope); }
const likedRelease=t=>!!(t&&t.releaseUrl&&LIKED.some(l=>l&&l.url===t.releaseUrl));   // anything on this release liked
// The track's id when only its release is known (no stream yet): from the tracklist.
async function resolveTrackId(t){
  if(!t||!t.releaseUrl)return '';
  const d=await albumTracks(t.releaseUrl); if(!d)return '';
  const tr=d.tracks||[];
  const m=(t.stream&&tr.find(x=>x.stream&&streamKey(x.stream)===streamKey(t.stream)))||tr.find(x=>normT(x.title)===normT(t.title))||(tr.length===1?tr[0]:null);
  return m?String(m.track_id||streamTid(m.stream)||''):'';
}
// Heart pop: a springy scale + ring burst on the tapped heart (and the player's).
function popLike(btn){ if(!MOTION.ok)return; [btn,$('npLike')].forEach(b=>{ if(b&&b.isConnected){ replay(b,'pop'); clearTimeout(b._popT); b._popT=setTimeout(()=>b.classList.remove('pop'),MOTION.dur4+80); } }); }   // drop the class once played: it must not linger
// Every visible heart follows LIKED (a like from the player lights the row too).
function syncLikeHearts(){
  (Q.list||[]).forEach(x=>{ const b=x&&x._row&&x._row.isConnected&&x._row.querySelector(':scope > .acts .lk'); if(b){ const on=isLiked(x); b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); } });
  document.querySelectorAll('.likebtn').forEach(b=>{ if(!b._like)return; const on=isLiked(b._like.t,b._like.scope); b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); });
}
/* Heart tap. Already liked: unlike right away. A track not liked yet: ask what to do —
   Wishlist (the like) · Playlist… · Both (remembered for next time). opts.silent (the
   lock-screen / notification heart, nothing on screen) applies the remembered choice. */
async function toggleLike(t,btn,scope,opts){
  if(!t)return;
  scope=scope||likeScopeOf(t);
  if(scope==='track'&&!likedEntry(t,'track')){
    if(opts&&opts.silent)return likeApply(t,btn,likePrefs().mode,likePrefs().pls,'');
    return likeChooser(btn,t);
  }
  return setLike(t,btn,scope);
}
const likePrefs=()=>{ try{ const p=JSON.parse(lsGet('likePrefs')||'{}'); return {mode:['wish','pl','both'].includes(p.mode)?p.mode:'wish',pls:Array.isArray(p.pls)?p.pls:[]}; }catch{ return {mode:'wish',pls:[]}; } };
function likeApply(t,btn,mode,pls,newName){
  const ids=(pls||[]).filter(id=>PLAYLISTS.some(p=>String(p.id)===String(id)));
  if(mode!=='wish'&&!ids.length&&!newName)mode='wish';   // nothing to add to: just like it
  const jobs=[];
  if(mode!=='wish')jobs.push(addToPlaylists(t,ids,newName));
  if(mode!=='pl')jobs.push(setLike(t,btn,'track'));
  return Promise.all(jobs);
}
async function addToPlaylists(t,ids,newName){
  const names=[];
  try{
    if(newName){ const d=await jpost('/api/playlists',{action:'create',name:newName}); PLAYLISTS=d.playlists||PLAYLISTS;
      const nid=(d&&d.id!=null)?d.id:(PLAYLISTS[0]&&PLAYLISTS[0].id); if(nid!=null)ids=[...ids,nid]; }
    for(const id of ids){ const p=PLAYLISTS.find(x=>String(x.id)===String(id)); if(!p)continue;
      const d=await jpost('/api/playlists',{action:'add_track',id:p.id,track:plTrack(t)}); PLAYLISTS=d.playlists||PLAYLISTS; names.push(p.name); }
    if(names.length){ beacon('playlist',t); renderPlaylistNav(); toast('Added to '+names.join(', ')); }
  }catch(e){ failToast('Couldn’t add to the playlist',e); }
}
// The "what does this like do?" chooser (popover; a bottom sheet on phones via .menu).
function likeChooser(anchor,t){
  closeMenu(); const m=el('div','menu cartpick likepick'); _menu=m; m.setAttribute('role','dialog'); m.setAttribute('aria-label','Like this track');
  const pref=likePrefs(); let mode=pref.mode; const picked=new Set(pref.pls.map(String).filter(id=>PLAYLISTS.some(p=>String(p.id)===id)));
  const hdr=el('div','menuhdr'); hdr.textContent='Like this track'; m.appendChild(hdr);
  const who=el('div','cp-who'); who.innerHTML=`<b>${esc(t.title||'—')}</b><span>${esc(t.artist||'')}</span>`; m.appendChild(who);
  const seg=el('div','seg cp-scope'); seg.setAttribute('role','group'); seg.setAttribute('aria-label','Add it to');
  [['wish','Wishlist'],['pl','Playlist…'],['both','Both']].forEach(([k,l])=>{ const b=el('button'); b.type='button'; b.textContent=l; b._k=k;
    b.onclick=e=>{ e.stopPropagation(); mode=k; draw(); }; seg.appendChild(b); });
  m.appendChild(seg);
  const list=el('div','cp-list'); list.setAttribute('role','group'); list.setAttribute('aria-label','Playlists'); m.appendChild(list);
  const nw=el('div','cp-new'); nw.innerHTML=`<input type="text" maxlength="80" placeholder="New playlist…" aria-label="New playlist name">`; m.appendChild(nw);
  const inp=nw.querySelector('input');
  // also, right here: download it (full quality or a 128 kbps [LQ] copy) or put it in a cart
  const also=el('div','cp-also'); also.setAttribute('role','group'); also.setAttribute('aria-label','Also');
  const P=PRICES[t.releaseUrl]||t.price_info, paid=!!(P&&P.free===false&&!P.nyp);
  [['download','HQ',paid?'Download — this release is paid, so it saves an [LQ] preview':'Download this track in your format (free / name your price)',()=>download({...t,_one:true})],
   ['download','LQ','Download a 128 kbps [LQ] copy of this track',()=>download({...t,_one:true,lq:true})],
   ['cart','Cart','Add this track to a cart',b=>cartTap({get:()=>t,whole:false,exact:true},b)]].forEach(([ic,l,tip,fn])=>{
    const b=el('button','cp-act'); b.type='button'; b.innerHTML=icon(ic)+`<span>${l}</span>`; b.title=tip; b.setAttribute('aria-label',tip);
    b.onclick=e=>{ e.stopPropagation(); fn(b); b.classList.add('done'); };
    also.appendChild(b); });
  m.appendChild(also);
  const foot=el('div','cp-foot'); m.appendChild(foot);
  const done=()=>{ const nn=mode==='wish'?'':inp.value.trim(), pls=[...picked];
    if(mode!=='wish'&&!pls.length&&!nn){ inp.focus(); toast('Pick a playlist (or type a new one)',true); return; }
    lsSet('likePrefs',JSON.stringify({mode,pls}));
    closeMenu(); likeApply(t,anchor,mode,pls,nn); };
  inp.onkeydown=e=>{ e.stopPropagation(); if(e.key==='Enter'){ e.preventDefault(); done(); } else if(e.key==='Escape')closeMenu(); };
  function draw(){
    seg.querySelectorAll('button').forEach(b=>{ const on=b._k===mode; b.classList.toggle('on',on); b.setAttribute('aria-pressed',String(on)); });
    const pl=mode!=='wish'; list.style.display=nw.style.display=pl?'':'none';
    list.innerHTML='';
    if(pl)PLAYLISTS.forEach(p=>{ const id=String(p.id), on=picked.has(id);
      const b=pickerCheck(on?'on':'off',esc(p.name),(p.items||[]).length);
      b.onclick=e=>{ e.stopPropagation(); if(on)picked.delete(id); else picked.add(id); draw(); };
      list.appendChild(b); });
    foot.innerHTML='';
    const note=el('span','cp-link'); note.textContent=mode==='wish'?(ACCOUNT&&ACCOUNT.logged_in?'Adds this track to Liked + your Bandcamp wishlist':'Adds this track to Liked'):mode==='both'?'Liked + wishlist, and the playlists':'Only the playlists (not liked)'; foot.appendChild(note);
    const ok=el('button','cp-done'); ok.type='button'; ok.textContent='Done'; ok.onclick=e=>{ e.stopPropagation(); done(); }; foot.appendChild(ok);
  }
  draw();
  document.body.appendChild(m); placePicker(m,anchor,false);
  const first=seg.querySelector('button.on')||seg.querySelector('button'); if(first)first.focus();
}
// Like / unlike exactly one thing (scope 'track' | 'release') and mirror it to the wishlist.
async function setLike(t,btn,scope){
  scope=scope||likeScopeOf(t);
  const had=likedEntry(t,scope);
  if(!had&&btn)popLike(btn);
  const kind=had?likeKind(had):scope;
  let tid=had?(had.track_id?String(had.track_id):''):'';
  if(!had&&kind==='track'){ tid=trackIdOf(t)||await resolveTrackId(t).catch(()=>''); if(tid&&!t.track_id)t.track_id=tid; }
  const body=had?{...had,action:'remove'}:{action:'add',kind,url:t.releaseUrl,title:t.title,album:t.album,artist:t.artist,
    stream:t.stream,artistUrl:t.artistUrl,art_id:t.art_id,item_id:t.item_id,item_type:t.item_type,band_id:t.band_id,genre_id:t.genre_id,
    track_id:tid||null,trackUrl:t.trackUrl||null};
  let d;
  try{ d=await jpost('/api/like',body); }
  catch(e){ failToast(had?'Couldn’t remove the like':'Couldn’t like this',e,()=>setLike(t,btn,scope)); return; }
  if(d && d.collection) LIKED=d.collection; $('likedCnt').textContent=LIKED.length;
  const now=isLiked(t,scope);
  beacon(now?'like':'unlike',t); refreshKeptRows(t.releaseUrl);
  if(btn){ btn.classList.toggle('on',now); btn.setAttribute('aria-pressed',String(now)); }
  syncLikeHearts(); syncLikeBtn();
  if(now&&view.type==='smartfeed'){ const gone=Q.list.filter(x=>x.releaseUrl===t.releaseUrl); Q.list=Q.list.filter(x=>x.releaseUrl!==t.releaseUrl); removeRows(gone); }
  // What was added is exactly what gets removed: the stored entry's own ids.
  const src=had||body, trackLike=kind==='track';
  const wid=trackLike?(src.track_id||tid):src.item_id, band=src.band_id||t.band_id;
  const what=trackLike?'track':'release';
  if(ACCOUNT&&ACCOUNT.logged_in&&wid&&band){
    try{
      const w=await jpost('/api/wishlist',{action:had?'remove':'add',item_id:wid,item_type:trackLike?'t':(src.item_type||'a'),band_id:band});
      if(w&&w.ok) toast(now?`Liked · ${what} added to your Bandcamp wishlist`:'Removed from Liked & wishlist');
      else if(w&&w.error) toast('Liked locally · wishlist sync failed: '+w.error,true);
    }catch(e){ toast('Wishlist sync failed: '+errMsg(e),true); }
  } else if(now) toast(ACCOUNT&&ACCOUNT.logged_in&&trackLike&&!wid?'Liked · couldn’t find this track on Bandcamp, so it isn’t on your wishlist':'Liked');
  if(view.type==='liked')openLiked();
}

/* ---------- playlists ---------- */
function renderPlaylistNav(){
  const box=$('playlistNav'); if(!box)return; box.innerHTML='';
  PLAYLISTS.forEach(p=>{
    const it=el('div','navitem small'); it.dataset.k='pl-'+p.id; it.dataset.pid=p.id; it.draggable=true;
    const aid=randArt(p.items);
    const thumb=aid?`<img class="plthumb" src="${artUrl(aid,7)}" data-ph="${esc(p.name)}" loading="lazy" decoding="async" alt="">`:icon('music');
    it.innerHTML=`${thumb} <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${esc(p.name)}</span><span class="cnt">${p.items.length}</span>`;
    it.onclick=()=>navTo(()=>openPlaylist(p));
    it.oncontextmenu=e=>playlistMenu(e,p);
    it.addEventListener('dragstart',e=>{ it.classList.add('dragging'); e.dataTransfer.effectAllowed='move'; e.dataTransfer.setData('text/plain',String(p.id)); });
    it.addEventListener('dragend',()=>{ it.classList.remove('dragging'); box.querySelectorAll('.dragover').forEach(x=>x.classList.remove('dragover')); });
    it.addEventListener('dragover',e=>{ e.preventDefault(); e.dataTransfer.dropEffect='move'; it.classList.add('dragover'); });
    it.addEventListener('dragleave',()=>it.classList.remove('dragover'));
    it.addEventListener('drop',e=>{ e.preventDefault(); it.classList.remove('dragover'); reorderPlaylist(+e.dataTransfer.getData('text/plain'), p.id); });
    box.appendChild(it);
  });
}
function playlistMenu(e,p){
  e.preventDefault(); closeMenu();
  const m=el('div','menu'); _menu=m;
  const rn=el('button'); rn.innerHTML=icon('pencil')+' Rename'; rn.onclick=async()=>{ closeMenu(); const n=await askText({title:'Rename playlist',icon:'music',ok:'Rename',value:p.name}); if(n&&n.trim()){
    try{ const d=await jpost('/api/playlists',{action:'rename',id:p.id,name:n.trim()}); PLAYLISTS=d.playlists||PLAYLISTS; renderPlaylistNav(); }catch(err){ failToast('Couldn’t rename',err); } } };
  const del=el('button'); del.innerHTML=icon('x')+' Delete'; del.style.color='var(--danger)'; del.onclick=async()=>{ closeMenu(); if(await askConfirm({title:`Delete the playlist “${p.name}”?`,body:`Its ${(p.items||[]).length} tracks are removed from the playlist. This can’t be undone.`,ok:'Delete playlist',danger:true})){
    try{ const d=await jpost('/api/playlists',{action:'delete',id:p.id}); PLAYLISTS=d.playlists||PLAYLISTS; renderPlaylistNav(); }catch(err){ failToast('Couldn’t delete',err); } } };
  m.appendChild(rn); m.appendChild(del);
  document.body.appendChild(m);
  m.style.top=(e.clientY+2)+'px'; m.style.left=Math.min(e.clientX, window.innerWidth-m.offsetWidth-8)+'px';
  rn.focus();
}
async function reorderPlaylist(dragId, targetId){
  if(dragId===targetId)return;
  const ids=PLAYLISTS.map(p=>p.id);
  const from=ids.indexOf(dragId), to=ids.indexOf(targetId);
  if(from<0||to<0)return;
  ids.splice(to,0,ids.splice(from,1)[0]);
  try{ const d=await jpost('/api/playlists',{action:'reorder',order:ids}); PLAYLISTS=d.playlists||PLAYLISTS; }
  catch(e){ failToast('Couldn’t reorder playlists',e); }
  renderPlaylistNav();
}
$('newPlBtn').onclick=async()=>{const n=$('newPlName').value.trim();if(!n)return;const btn=$('newPlBtn');if(btn.disabled)return;btn.disabled=true;
  try{const d=await jpost('/api/playlists',{action:'create',name:n});PLAYLISTS=d.playlists||PLAYLISTS;$('newPlName').value='';renderPlaylistNav();toast('Playlist created.');}
  catch(e){ failToast('Couldn’t create the playlist',e); }
  finally{btn.disabled=false;}};
$('newPlName').addEventListener('keydown',e=>{if(e.key==='Enter')$('newPlBtn').click();});

let _menu=null;
function closeMenu(){if(_menu){_menu.remove();_menu=null;}}
// A fresh popup menu (replaces any open one), with an optional header line. The caller
// appends it to the body and positions it (placeMenu).
function newMenu(title){
  closeMenu(); const m=el('div','menu'); _menu=m;
  if(title){ const hdr=el('div','menuhdr'); hdr.textContent=title; m.appendChild(hdr); }
  return m;
}
// A menu entry: icon + label (`label` must be safe HTML); closes the menu, then runs fn.
function menuItem(m,ic,label,fn){ const x=el('button'); x.type='button'; x.innerHTML=icon(ic)+' '+label; x.onclick=e=>{ e.stopPropagation(); closeMenu(); fn(); }; m.appendChild(x); return x; }
window.addEventListener('click',e=>{ if(!_menu||_menu.contains(e.target))return; if(_menu._hold&&_menu._hold.contains(e.target)){ delete _menu._hold; return; } closeMenu(); },true);
function addToPlaylistMenu(anchor,t){
  closeMenu();const m=el('div','menu');_menu=m;
  PLAYLISTS.forEach(p=>{const b=el('button');b.innerHTML=icon('music')+' '+esc(p.name);b.onclick=async()=>{closeMenu();
    try{const d=await jpost('/api/playlists',{action:'add_track',id:p.id,track:plTrack(t)});beacon('playlist',t);PLAYLISTS=d.playlists||PLAYLISTS;renderPlaylistNav();toast(`Added to ${p.name}.`);}
    catch(e){ failToast('Couldn’t add to '+p.name,e); }};m.appendChild(b);});
  const nb=el('button');nb.innerHTML=icon('plus')+' New playlist…';nb.style.color='var(--accent)';
  nb.onclick=async()=>{closeMenu();const n=await askText({title:'New playlist',icon:'music',ok:'Create playlist',placeholder:'e.g. Warm-up, Sunday digging'});if(!n)return;
    try{let d=await jpost('/api/playlists',{action:'create',name:n.trim()});PLAYLISTS=d.playlists||PLAYLISTS;const newId=(d&&d.id!=null)?d.id:(PLAYLISTS[0]&&PLAYLISTS[0].id);const p=PLAYLISTS.find(x=>x.id===newId)||PLAYLISTS[0];if(!p){renderPlaylistNav();return;}d=await jpost('/api/playlists',{action:'add_track',id:p.id,track:plTrack(t)});beacon('playlist',t);PLAYLISTS=d.playlists||PLAYLISTS;renderPlaylistNav();toast('Created & added.');}
    catch(e){ failToast('Couldn’t create the playlist',e); }};
  m.appendChild(nb);
  document.body.appendChild(m);const r=anchor.getBoundingClientRect();
  m.style.top=(r.bottom+4)+'px';m.style.left=Math.max(8,Math.min(r.left-120,window.innerWidth-m.offsetWidth-8))+'px';
  const first=m.querySelector('button'); if(first)first.focus();
}
async function tagMenu(anchor,t){
  closeMenu();const m=el('div','menu');_menu=m;
  m.innerHTML='<div role="status" style="padding:8px 12px;color:var(--muted);font-size:12px"><span class="spin" aria-hidden="true"></span> loading tags…</div>';
  document.body.appendChild(m);placeMenu(m,anchor);
  const act=async(body,okMsg)=>{ try{ const r=await jpost('/api/tag',body); if(body.action==='add')beacon('tag',t);
      if(r&&Array.isArray(r.tags)){ TAGS=r.tags; renderTags(); } await build(); if(okMsg)toast(okMsg); }catch(e){ failToast('Couldn’t update tags',e); } };
  async function build(){
    let d;
    try{ d=await jpost('/api/tag',{action:'list',track:t}); }
    catch(e){ if(_menu!==m)return; m.innerHTML=`<div role="status" style="padding:8px 12px;color:var(--muted);font-size:12px">${esc('Couldn’t load tags: '+errMsg(e))}</div>`;
      const rb=el('button'); rb.textContent='Retry'; rb.style.color='var(--accent)'; rb.onclick=ev=>{ ev.stopPropagation(); build(); }; m.appendChild(rb); placeMenu(m,anchor); return; }
    if(_menu!==m)return;   // menu was closed meanwhile
    const tags=(d&&d.tags)||[],tt=(d&&d.trackTags)||[];
    m.innerHTML='';
    const top=el('div');top.style.cssText='display:flex;gap:4px;padding:6px 8px;border-bottom:1px solid var(--line);margin-bottom:3px';
    const inp=el('input');inp.type='text';inp.placeholder='New tag…';inp.setAttribute('aria-label','New tag');inp.style.cssText='flex:1;min-width:90px;background:var(--bg);border:1px solid var(--line);border-radius:6px;color:var(--text);padding:4px 7px;font-size:12px';
    const ab=el('button');ab.textContent='Add';ab.style.cssText='color:var(--accent);padding:4px 8px';
    const apply=()=>{const v=inp.value.trim();if(!v)return;act({action:'add',tag:v,track:t},'Tagged.');};
    ab.onclick=apply;inp.addEventListener('keydown',e=>{if(e.key==='Enter')apply();});
    top.appendChild(inp);top.appendChild(ab);m.appendChild(top);
    tags.forEach(tg=>{const has=tt.includes(tg.name);const b=el('button');b.innerHTML=(has?icon('check'):icon('tag'))+' '+esc(tg.name);b.setAttribute('aria-pressed',String(has));if(has)b.style.color='var(--accent)';b.onclick=()=>act({action:has?'remove':'add',tag:tg.name,track:t});m.appendChild(b);});
    placeMenu(m,anchor);inp.focus();
  }
  await build();
}
async function loadTags(){ try{ const d=await jget('/api/tags'); TAGS=d.tags||[]; renderTags(); }catch(e){ failToast('Couldn’t load your tags',e,loadTags); } }
function renderTags(){ const box=$('tagNav'); if(!box)return; box.innerHTML=''; TAGS.forEach(tg=>{ const it=el('div','navitem small'); it.dataset.k='tag-'+tg.name; it.innerHTML=`${icon('tag')} <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${esc(tg.name)}</span><span class="cnt">${esc(tg.count)}</span>`; it.onclick=()=>navTo(()=>openTag(tg.name)); box.appendChild(it); }); }
async function openTag(name){
  view.type='tagged'; const _seq=++NAV_SEQ; view.cfg={tag:name}; view.reopen=()=>openTag(name); setHero('tag','#'+name,'Tagged tracks'); activeNav('tag-'+name); $('filters').classList.remove('show');
  loadingBox($('rows'),'Loading…');
  let d; try{ d=await jget('/api/tagged?tag='+encodeURIComponent(name)); }
  catch(e){ if(_seq===NAV_SEQ){ Q.list=[]; $('playAll').style.display='none'; errorBox($('rows'),'Couldn’t load tagged tracks: '+errMsg(e),()=>openTag(name)); } return; }
  if(_seq!==NAV_SEQ)return;
  Q.list=(d&&d.items)||[]; renderRows();
  if(!Q.list.length)stateBox($('rows'),'No tracks tagged #'+esc(name)+' yet.');
}
async function albumMenu(anchor){
  const t=curTrack(); if(!t||!t.releaseUrl){toast('No album for this track');return;}
  const m=newMenu();
  m.innerHTML='<div role="status" style="padding:8px 12px;color:var(--muted);font-size:12px"><span class="spin" aria-hidden="true"></span> loading album…</div>';
  document.body.appendChild(m); placeMenu(m,anchor);
  let d,err; const ctrl=new AbortController(); const timer=setTimeout(()=>ctrl.abort(),8000);
  try{ d=await jget('/api/tracks?url='+encodeURIComponent(t.releaseUrl),{signal:ctrl.signal}); }catch(e){ err=isAbort(e)?new Error('timed out'):e; }
  clearTimeout(timer);
  if(_menu!==m)return;   // closed meanwhile
  if(err){ m.innerHTML=`<div role="status" style="padding:8px 12px;color:var(--muted)">${esc('Couldn’t load the album: '+errMsg(err))}</div>`;
    const rb=el('button'); rb.textContent='Retry'; rb.style.color='var(--accent)'; rb.onclick=ev=>{ ev.stopPropagation(); albumMenu(anchor); }; m.appendChild(rb); placeMenu(m,anchor); return; }
  if(!d||!d.ok||!(d.tracks||[]).length){ m.innerHTML='<div role="status" style="padding:8px 12px;color:var(--muted)">No tracks found</div>'; placeMenu(m,anchor); return; }
  const tracks=d.tracks.filter(x=>x.stream).map(x=>({title:x.title,track_num:x.num,album:d.title,artist:d.artist,stream:x.stream,duration:x.duration,releaseUrl:t.releaseUrl,artistUrl:t.artistUrl,art_id:t.art_id,
    item_id:d.item_id,item_type:d.item_type,band_id:d.band_id,tags:d.tags,year:d.year}));
  if(!tracks.length){ m.innerHTML='<div style="padding:8px 12px;color:var(--muted)">No playable tracks</div>'; placeMenu(m,anchor); return; }
  m.innerHTML='';
  const hdr=el('div'); hdr.style.cssText='padding:6px 12px;color:var(--muted);font-size:11px;border-bottom:1px solid var(--line);margin-bottom:3px'; hdr.textContent=(d.title||'Album')+' · '+tracks.length+' tracks'; m.appendChild(hdr);
  // Play the whole album as an interruption, then resume the main playlist.
  const pa=el('button'); pa.innerHTML=icon('disc')+' <b>Play this album</b>'; pa.style.borderBottom='1px solid var(--line)';
  pa.onclick=()=>{ closeMenu(); playInterrupt(tracks, 0); }; m.appendChild(pa);
  const cur=curTrack();
  tracks.forEach((tr,i)=>{ const b=el('button');
    const isCur=(cur && tr.stream && cur.stream) ? (tr.stream===cur.stream) : (!!cur && tr.title===cur.title);
    b.innerHTML=(isCur?icon('wave'):icon('play'))+' '+(i+1)+'. '+esc(tr.title);
    if(isCur){ b.classList.add('playing'); b.style.color='var(--accent)'; }
    // Play just this one track as an interruption, then resume the main playlist
    // (don't navigate away or hijack the queue).
    b.onclick=()=>{ closeMenu(); playInterrupt([tr], 0); }; m.appendChild(b); });
  placeMenu(m,anchor);
}
function placeMenu(m,anchor){
  const r=anchor.getBoundingClientRect();
  m.style.maxHeight='320px';m.style.overflow='auto';
  // player bar is at the bottom, so open the menu UPWARD
  const top=Math.max(8, r.top - Math.min(320, m.offsetHeight) - 8);
  m.style.top=top+'px';
  m.style.left=Math.max(8, Math.min(r.left, window.innerWidth - m.offsetWidth - 8))+'px';
}

/* ---------- automatic downloads (free / $0 name-your-price) ----------
   The server's download manager resolves each release: free downloads stream
   straight into the download folder, $0 name-your-price / email-gated ones are
   requested with the saved email (and picked up from the inbox when it is
   connected, else pasted), releases you own come from your collection. Paid
   releases get their 128 kbps preview stream saved as "[LQ] …" (fully tagged)
   to try out before buying; buying later still downloads the real files. */
let DLJOBS=[], DLSET=null, _dlSetupWait=null;
const DL_ACTIVE=new Set(['queued','resolving','downloading','unzipping']);
const DL_OPEN_PAID=new Set();   // jobs from a single click: open Bandcamp if it turns out paid
const DL_SEEN={};               // job id -> last state (for "finished" toasts)
const DL_REL={};                // release url -> track/release object (for follow + Downloaded playlist)
async function loadDlSettings(){ try{ DLSET=await jget('/api/dl/settings'); }catch{ DLSET=null; } return DLSET; }
function dlStateText(j){
  const pct=j.total?` ${j.progress}%`:(j.received?` ${(j.received/1048576).toFixed(1)} MB`:'');
  return ({queued:'Waiting…',resolving:'Checking the release…',downloading:'Downloading'+(j.format?' '+j.format.toUpperCase():'')+'…'+pct,
    unzipping:'Unzipping…',done:j.note==='already downloaded'?'Already downloaded':(j.lq?'Saved as [LQ] preview':'Downloaded'),emailed:'Waiting for Bandcamp’s email',
    email_timeout:'No email yet',needs_setup:'Needs your email',paid:'Not free',error:'Failed',canceled:'Canceled'})[j.state]||j.state;
}
function renderDlBadge(){
  const n=DLJOBS.filter(j=>DL_ACTIVE.has(j.state)||j.state==='emailed').length;
  const b=$('dlN'); if(b){ b.textContent=n?String(n):''; b.style.display=n?'':'none'; }
  const btn=$('dlBtn'); if(btn)btn.classList.toggle('busy',DLJOBS.some(j=>DL_ACTIVE.has(j.state)));
}
function renderDlPanel(){
  renderDlBadge();
  const p=$('dlPanel'); if(!p||!p.classList.contains('show'))return;
  const keep=document.activeElement&&p.contains(document.activeElement)&&document.activeElement.tagName==='INPUT'?document.activeElement:null;
  if(keep)return;   // don't wipe a link the user is pasting
  // Polled every second while downloading: skip the rebuild (and its image reloads) when nothing changed.
  const sig=JSON.stringify([DLJOBS,DLSET&&DLSET.folder_abs,DLSET&&DLSET.format]); if(p._sig===sig&&p.firstChild)return; p._sig=sig;
  const oldList=p.querySelector('.dllist'), listScroll=oldList?oldList.scrollTop:0;   // re-rendered every poll: keep the list where the user scrolled it
  const focusA=document.activeElement&&p.contains(document.activeElement)?document.activeElement.dataset.a:null;
  const folder=DLSET&&DLSET.folder_abs?DLSET.folder_abs.replace(/^\/Users\/[^/]+/,'~'):'';
  p.innerHTML=`<div class="dlhead"><b>Downloads</b><span class="dlfolder" title="${esc(DLSET&&DLSET.folder_abs||'')}">${esc(folder)}${DLSET?' · '+esc((DLSET.format||'').toUpperCase()):''}</span>
    <span class="dlacts"><button class="iconbtn" data-a="folder" title="Open the download folder">${icon('folder')}</button><button class="iconbtn" data-a="settings" title="Download settings">${icon('sliders')}</button><button class="iconbtn" data-a="close" title="Close">${icon('x')}</button></span></div>
    <div class="dllist"></div>
    <div class="dlfoot"><input class="dllink" placeholder="Paste a Bandcamp download link from your email…" aria-label="Paste a Bandcamp download link"><button class="btn" data-a="clear">Clear finished</button></div>`;
  const list=p.querySelector('.dllist');
  if(!DLJOBS.length)list.innerHTML=`<div class="dlempty">${icon('download')}<div>Nothing yet. Hit <b>Download</b> on a free or name-your-price release and the app does the rest.</div></div>`;
  DLJOBS.forEach(j=>{
    const r=el('div','dljob st-'+j.state);
    const title=(j.lq?'[LQ] ':'')+(j.title||j.url.replace(/^https?:\/\//,''));
    const bar=DL_ACTIVE.has(j.state)?`<div class="dlbar"><i style="width:${j.state==='downloading'&&j.total?j.progress:(j.state==='unzipping'?100:8)}%"></i></div>`:'';
    const msg=j.error||j.note||'';
    r.innerHTML=`<img class="dlart" src="${esc(j.art_id?artUrl(j.art_id,3):phURL(title))}" decoding="async" alt="" data-ph="${esc(title)}">
      <div class="dlinfo"><div class="dlt" title="${esc(title)}">${esc(title)}</div><div class="dla">${esc(j.artist||'')}${j.track&&j.release?` · <span title="One track from this release">track from ${esc(j.release)}</span>`:''}</div>
        <div class="dls">${esc(dlStateText(j))}${msg&&msg!=='already downloaded'?` · <span class="dlmsg">${esc(msg)}</span>`:''}</div>${bar}</div>
      <div class="dljacts"></div>`;
    const acts=r.querySelector('.dljacts');
    const add=(ic,tip,fn)=>{ const b=el('button','iconbtn'); b.innerHTML=icon(ic); b.title=tip; b.setAttribute('aria-label',tip); b.onclick=e=>{e.stopPropagation();fn();}; acts.appendChild(b); };
    if(j.state==='done'&&j.file)add('folder','Show in '+FILES_APP(),()=>dlAction('reveal',j.id));
    if(j.state==='paid'||j.lq)add('cart','Open on Bandcamp to buy',()=>openExt(j.url));
    if(j.state==='needs_setup')add('sliders','Add your email',()=>openDlSettings().then(ok=>ok&&dlAction('retry',j.id)));
    if(['error','canceled','email_timeout','needs_setup'].includes(j.state))add('refresh','Try again',()=>dlAction('retry',j.id));
    if((j.state==='emailed'||j.state==='email_timeout')&&/inbox|password|paste/i.test(j.note||''))add('mail','Download these automatically: connect your inbox',()=>openDlSettings(null,true));
    if(DL_ACTIVE.has(j.state)||j.state==='emailed')add('x','Cancel',()=>dlAction('cancel',j.id));
    else add('x','Remove from the list',()=>dlAction('remove',j.id));
    p.querySelector('.dllist').appendChild(r);
  });
  p.querySelector('[data-a="close"]').onclick=()=>toggleDlPanel(false);
  p.querySelector('[data-a="folder"]').onclick=()=>jpost('/api/dl/open_folder',{}).catch(e=>failToast('Couldn’t open the folder',e));
  p.querySelector('[data-a="settings"]').onclick=()=>openDlSettings();
  p.querySelector('[data-a="clear"]').onclick=()=>dlAction('clear','');
  list.scrollTop=listScroll;
  if(focusA){ const f=p.querySelector(`[data-a="${focusA}"]`); if(f)f.focus({preventScroll:true}); }
  const li=p.querySelector('.dllink');
  li.onkeydown=async e=>{ if(e.key!=='Enter')return; const v=li.value.trim(); if(!v)return;
    try{ const d=await jpost('/api/dl/link',{url:v}); if(!d.ok)throw new Error(d.error||'Not a download link'); li.value=''; li.blur(); toast('Got it — downloading'); pollDl(); }
    catch(err){ failToast('Couldn’t use that link',err); } };
}
function toggleDlPanel(show){
  const p=$('dlPanel'); if(!p)return;
  const on=show==null?!p.classList.contains('show'):show;
  p.classList.toggle('show',on); $('dlBtn').setAttribute('aria-expanded',String(on));
  if(on){ p.style.bottom=((document.querySelector('.player')||{}).offsetHeight||0)+10+'px'; if(!DLSET)loadDlSettings().then(renderDlPanel); renderDlPanel(); }
}
async function dlAction(action,id){
  try{ const d=await jpost('/api/dl/action',{action,id}); if(d&&d.ok===false)throw new Error(d.error); }catch(e){ failToast('Couldn’t do that',e); }
  pollDl();
}
function dlNotify(){
  DLJOBS.forEach(j=>{ const was=DL_SEEN[j.id]; DL_SEEN[j.id]=j.state; if(!was||was===j.state)return;
    if((j.state==='done'&&j.note!=='already downloaded')||j.state==='emailed'){ const r=DL_REL[j.url];
      if(r){ delete DL_REL[j.url]; followArtist(r); addToDownloaded(r); } }   // a download follows the artist + lands in "Downloaded"
    if(j.state==='done'&&j.note!=='already downloaded')toast((j.lq?'Not free — saved the [LQ] 128 kbps preview: ':'Downloaded: ')+(j.title||'release'),false,j.file?{label:'Show',fn:()=>dlAction('reveal',j.id)}:null);
    else if(j.state==='emailed')toast('Bandcamp is emailing the link for '+(j.title||'this release'));
    else if(j.state==='error')toast('Download failed: '+(j.error||j.title||''),true,{label:'Retry',fn:()=>dlAction('retry',j.id)});
    else if(j.state==='needs_setup')openDlSettings('Bandcamp asks for your email to send “'+(j.title||'this release')+'”.').then(ok=>ok&&dlAction('retry',j.id));
    if(j.state==='paid'&&DL_OPEN_PAID.has(j.id)){ DL_OPEN_PAID.delete(j.id); openExt(j.url); toast('Not free — opening it on Bandcamp'); }
  });
}
// Overlapping calls (enqueue + action + timer) used to each arm their own timer, so the
// polling chains multiplied and a slow, older response could overwrite a newer one. Only
// the latest call applies its result and re-arms the single timer.
let _dlPollSeq=0;
// Timer: the scheduler's 'dl' task. Active downloads keep polling in the background
// (every 5 s instead of 1 s); only waiting for an email parks while the app is hidden.
LIFE.onFg.push(()=>{ if(LIFE.tasks.has('dl'))pollDl(); });   // back in front: refresh the downloads list now
async function pollDl(){
  cancelTask('dl'); const my=++_dlPollSeq;
  let ok=false; try{ const d=await jget('/api/dl/jobs'); if(my!==_dlPollSeq)return; DLJOBS=d.jobs||[]; ok=true; }catch{}
  if(my!==_dlPollSeq)return;
  if(ok){ dlNotify(); renderDlPanel();
    const live=new Set(DLJOBS.map(j=>String(j.id))); for(const id in DL_SEEN)if(!live.has(id))delete DL_SEEN[id]; }   // forget cleared jobs
  const busy=DLJOBS.some(j=>DL_ACTIVE.has(j.state)), waiting=DLJOBS.some(j=>j.state==='emailed');
  if(busy)later('dl',!ok||LIFE.hidden?5000:1000,pollDl,{bg:true});
  else if(waiting)later('dl',5000,pollDl);
}
// First download: ask for the details Bandcamp may need, once. Resolves true when saved.
async function ensureDlSetup(){
  if(!DLSET)await loadDlSettings();
  if(DLSET&&DLSET.configured)return true;
  return openDlSettings('Set this up once — the app remembers it and handles every free / name-your-price download after that.');
}

/* Provider-specific, step-by-step help for the inbox "app password". */
const HOWTO={
  gmail:{name:'Gmail',steps:[
    ['Turn on <b>2-Step Verification</b> for this Google account. Skip this if it’s already on.','Open 2-Step Verification','https://myaccount.google.com/signinoptions/twosv'],
    ['Open <b>App passwords</b>. Type <b>Bandcamp Digger</b> as the name and click <b>Create</b>.','Open App passwords','https://myaccount.google.com/apppasswords'],
    ['Google shows a <b>16-letter password</b>, like <code>abcd efgh ijkl mnop</code>. Copy it and paste it into <b>App password</b> above. The spaces are fine.'],
    ['Click <b>Test connection</b>. When it says <b>Connected</b>, click <b>Save</b>.']],
    tips:['Check you’re signed in to the <b>same Google account</b> as the inbox address (the picture in the top-right corner of Google’s page).',
      'If App passwords says the setting isn’t available, 2-Step Verification isn’t on yet, or a work or school admin has turned it off.',
      'Google shows the password only once. If you lose it, delete it on that page and create a new one.']},
  icloud:{name:'iCloud Mail',steps:[
    ['Sign in to your <b>Apple Account</b> page and open <b>Sign-In and Security</b> → <b>App-Specific Passwords</b>.','Open Apple Account','https://account.apple.com/account/manage'],
    ['Click <b>+</b>, name it <b>Bandcamp Digger</b> and confirm with your Apple Account password.'],
    ['Apple shows a password like <code>abcd-efgh-ijkl-mnop</code>. Copy it and paste it into <b>App password</b> above.'],
    ['Click <b>Test connection</b>. When it says <b>Connected</b>, click <b>Save</b>.']],
    tips:['The inbox address must be your <b>@icloud.com</b> (or @me.com) address.']},
  yahoo:{name:'Yahoo Mail',steps:[
    ['Open Yahoo’s <b>Account security</b> page.','Open Account security','https://login.yahoo.com/account/security'],
    ['Click <b>Generate app password</b>, name it <b>Bandcamp Digger</b> and click <b>Generate password</b>.'],
    ['Copy the password and paste it into <b>App password</b> above.'],
    ['Click <b>Test connection</b>. When it says <b>Connected</b>, click <b>Save</b>.']]},
  outlook:{name:'Outlook / Hotmail',steps:[
    ['Microsoft no longer lets most Outlook.com and Hotmail accounts sign in with a password like this, so automatic pick-up may not connect.'],
    ['If <b>Test connection</b> fails, skip this section: when Bandcamp’s email arrives, copy its download link and paste it into the box at the bottom of the <b>Downloads</b> panel.']]},
  other:{name:'your email provider',steps:[
    ['In your email provider’s <b>security settings</b>, look for <b>app passwords</b> (sometimes called “IMAP access” or “third-party apps”) and create one named <b>Bandcamp Digger</b>.'],
    ['Paste it into <b>App password</b> above. Under <b>Advanced</b>, check the IMAP server; your provider’s help pages list it.'],
    ['Click <b>Test connection</b>. When it says <b>Connected</b>, click <b>Save</b>.']],
    tips:['If your provider doesn’t offer this, skip it: paste the link from Bandcamp’s email into the <b>Downloads</b> panel instead.']}};
function howtoKey(addr){
  const d=String(addr||'').split('@')[1]||''; if(!d)return '';
  if(/^(gmail|googlemail)\.com$/i.test(d))return 'gmail';
  if(/^(icloud|me|mac)\.com$/i.test(d))return 'icloud';
  if(/^(yahoo|ymail)\.|^rocketmail\.com$/i.test(d))return 'yahoo';
  if(/^(outlook|hotmail|live|msn)\./i.test(d))return 'outlook';
  return 'other';
}
function renderHowto(){
  const box=$('dlHowto'); if(!box)return;
  const addr=$('dlImapUser').value.trim()||$('dlEmail').value.trim();
  const k=howtoKey(addr);
  if(!k){ box.innerHTML='<div class="howto-empty">Enter the inbox address and this shows exactly how to get its app password.</div>'; return; }
  const g=HOWTO[k];
  box.innerHTML=`<div class="howto-h">${icon('info')} What’s an app password?</div>
    <p class="howto-p">It’s <b>not</b> your normal email password. It’s a separate password your email provider creates just for one app, so Bandcamp Digger can read Bandcamp’s emails without ever knowing your real password. You can delete it any time.</p>
    <div class="howto-h">How to get one for ${esc(g.name)}</div>
    <ol class="howto-steps">${g.steps.map(([t,btn,url])=>`<li><div>${t}</div>${btn?`<button type="button" class="ghost howto-btn" data-url="${esc(url)}">${icon('external')} ${esc(btn)}</button>`:''}</li>`).join('')}</ol>
    ${(g.tips||[]).length?`<ul class="howto-tips">${g.tips.map(x=>`<li>${x}</li>`).join('')}</ul>`:''}
    <p class="howto-p small">${ON_ANDROID()?'It’s saved in the app’s private storage on this phone, never shared.':'It’s saved in your Mac’s Keychain, never in the app’s files.'}</p>`;
  box.querySelectorAll('.howto-btn').forEach(b=>b.onclick=()=>openExt(b.dataset.url));
}
async function openDlSettings(intro,inbox){
  if(!DLSET)await loadDlSettings();
  const s=DLSET||{};
  $('dlIntro').textContent=intro||'Where and how downloads are saved, and the details Bandcamp asks for on name-your-price releases.';
  $('dlEmail').value=s.email||''; $('dlCountry').value=s.country||''; $('dlZip').value=s.postcode||'';
  $('dlFolder').value=s.folder||'~/Music/Bandcamp Digger'; $('dlUnzip').checked=s.unzip!==false;
  const f=$('dlFormat'); f.innerHTML=(s.formats||[{id:'wav',label:'WAV'}]).map(o=>`<option value="${esc(o.id)}">${esc(o.label)}</option>`).join(''); f.value=s.format||'wav';
  $('dlImapUser').value=s.imap_user||''; $('dlImapHost').value=s.imap_host||''; $('dlImapPw').value='';
  $('dlImapPw').placeholder=s.has_inbox_password?PW_SAVED():'App password (not your normal password)';
  { const ob=$('dlOpenFolder'); if(ob)ob.title='Open it in '+FILES_APP(); }
  $('dlInboxStatus').textContent=s.has_inbox_password?'A password is saved — click Test connection to check it.':''; $('dlInboxStatus').classList.remove('bad');
  $('dlInbox').open=!!(s.imap_user||inbox);
  renderHowto();
  if(inbox)setTimeout(()=>{ $('dlInbox').scrollIntoView({block:'start'}); (s.imap_user?$('dlImapPw'):$('dlImapUser')).focus(); },50);
  openModal('dlModal');
  return new Promise(res=>{ if(_dlSetupWait)_dlSetupWait(false); _dlSetupWait=res; });
}
function _dlSetupDone(ok){ const r=_dlSetupWait; _dlSetupWait=null; if(r)r(ok); }
async function saveDlSettings(){
  const body={email:$('dlEmail').value.trim(),country:$('dlCountry').value.trim(),postcode:$('dlZip').value.trim(),
    folder:$('dlFolder').value.trim(),format:$('dlFormat').value,unzip:$('dlUnzip').checked,
    imap_user:$('dlImapUser').value.trim()||'',imap_host:$('dlImapHost').value.trim()};
  if(body.imap_user&&!body.imap_host)body.imap_host='';
  const pw=$('dlImapPw').value; if(pw)body.imap_password=pw;
  try{ const d=await jpost('/api/dl/settings',body); if(d&&d.ok===false)throw new Error(d.error); DLSET=d; $('dlImapPw').value='';
    _dlSetupDone(true); closeModal('dlModal'); toast('Download settings saved'); renderDlPanel(); return true; }
  catch(e){ failToast('Couldn’t save',e); return false; }
}
async function testDlInbox(){
  const st=$('dlInboxStatus'); st.textContent='Checking…';
  if(!(await saveDlSettingsQuiet()))return;
  try{ const d=await jpost('/api/dl/test_inbox',{}); st.textContent=d.ok?'Connected — emailed links download automatically.':(d.error||'Couldn’t connect'); st.classList.toggle('bad',!d.ok); }
  catch(e){ st.textContent=errMsg(e); st.classList.add('bad'); }
}
async function saveDlSettingsQuiet(){
  const body={imap_user:$('dlImapUser').value.trim(),imap_host:$('dlImapHost').value.trim(),email:$('dlEmail').value.trim()};
  const pw=$('dlImapPw').value; if(pw)body.imap_password=pw;
  try{ const d=await jpost('/api/dl/settings',body); if(d&&d.ok===false)throw new Error(d.error); DLSET=d; $('dlImapPw').value=''; $('dlImapPw').placeholder=PW_SAVED(); $('dlImapHost').value=d.imap_host||''; return true; }
  catch(e){ $('dlInboxStatus').textContent=errMsg(e); return false; }
}
// A row that is one specific track of a multi-track release downloads just that track
// (the app fetches the release, keeps that track and caches the rest for later picks).
// _one = "this track" picked explicitly (player): works without a track number by
// matching the title, so a station's featured track downloads just that track.
const dlTrackOf=t=>{ if(!t||t._full||t.n_tracks===1)return null;
  if(t.track_num&&!t.free_kind)return {num:t.track_num,title:t.title||''};
  if(t._one&&t.title)return {num:t.track_num||null,title:t.title};
  return null; };
const relForDl=(t,full)=>{ const r={url:t.url||t.releaseUrl,title:t.album||(t.rel&&t.rel.title)||t.title||'',artist:t.artist||'',art_id:t.art_id||null};
  const tr=full?null:dlTrackOf(t); if(tr)r.track=tr; if(t.lq)r.lq=true; return r; };   // lq: the 128 kbps preview, by choice
async function download(rel){
  if(!rel)return;
  const url=rel.url||rel.releaseUrl; if(!url)return;
  beacon('download',rel);   // strongest positive signal for My Feed
  DL_REL[url]=rel; capObj(DL_REL,300);   // follow + "Downloaded" playlist happen once it really downloads
  // A release already known to be paid needs no setup: the server re-downloads it
  // if you own it, else the UI opens it on Bandcamp.
  const P=PRICES[url]||rel.price_info, knownPaid=!!(P&&P.free===false&&!P.nyp&&+P.price>0&&!rel.free_kind);
  if(!knownPaid&&!rel.lq&&!(await ensureDlSetup()))return;   // an [LQ] preview needs no email / format setup
  try{
    const d=await jpost('/api/dl/enqueue',{releases:[relForDl(rel)]});
    if(d&&d.ok===false)throw new Error(d.error);
    (d.ids||[]).forEach(id=>DL_OPEN_PAID.add(id));
    DLJOBS=d.jobs||DLJOBS; DLJOBS.forEach(j=>{ if(!(j.id in DL_SEEN))DL_SEEN[j.id]=(d.ids||[]).includes(j.id)?'new':j.state; });
    toggleDlPanel(true); pollDl();
  }catch(e){
    // downloader unavailable: fall back to the Bandcamp download page
    try{ const res=await jget('/api/download?'+new URLSearchParams({url})); openExt((res&&(res.download_page||res.release_url))||url); }
    catch{ openExt(url); }
    toast('Opening the download page on Bandcamp…');
  }
}
// Queue several releases / tracks at once; the downloads panel opens and follows them.
async function queueDownloads(rels,onQueued){
  try{ const d=await jpost('/api/dl/enqueue',{releases:rels}); DLJOBS=d.jobs||DLJOBS; DLJOBS.forEach(j=>{ if(!(j.id in DL_SEEN))DL_SEEN[j.id]='new'; });
    if(onQueued)onQueued();
    toggleDlPanel(true); pollDl(); toast(`Queued ${rels.length} downloads`); }
  catch(e){ failToast('Couldn’t queue the downloads',e); }
}
async function downloadAll(list){
  const seen=new Set(), rels=[];
  (list||[]).forEach(t=>{ const r=relForDl(t,true); if(r.url&&!seen.has(r.url)){ seen.add(r.url); rels.push(r); DL_REL[r.url]=t; } });
  if(!rels.length){ toast('Nothing to download here'); return; }
  if(!(await askConfirm({title:`Download ${rels.length} release${rels.length!==1?'s':''}?`,icon:'download',ok:`Queue ${rels.length}`,body:'Free ones download right away; name-your-price ones are requested with your email. Paid ones are saved as [LQ] 128 kbps previews to try before you buy.'})))return;
  if(!(await ensureDlSetup()))return;
  await queueDownloads(rels);
}
// A download is a strong "more of this" signal → follow the artist for future
// reference (dedup + persistence handled server-side).
async function followArtist(rel){
  const artist=rel&&rel.artist; if(!artist)return;
  try{
    const d=await jpost('/api/follows',{action:'add',track:{artist,
      artistUrl:rel.artistUrl||rel.artist_url||'',art_id:rel.art_id,band_id:rel.band_id}});
    if(d&&d.follows){ FOLLOWS=d.follows; syncFollowNav();
      if(view.type==='following')openFollowing();
      if(d.added){ toast('Following '+artist+' — new releases will show in My Feed'); MYFEED.data=null; } }
  }catch(e){}
}
function syncFollowNav(){ const c=$('followCnt'); if(c)c.textContent=FOLLOWS.length; }
// A downloaded release is auto-added to the "Downloaded" playlist (find-or-create).
async function addToDownloaded(rel){
  const tr=plTrack(rel); if(!tr.releaseUrl&&!tr.stream)return;
  try{ const d=await jpost('/api/playlists',{action:'add_to_named',name:'Downloaded',track:tr});
    if(d&&d.playlists){ PLAYLISTS=d.playlists; renderPlaylistNav(); } }catch(e){}
}

/* ---------- excluded ---------- */
const setExcl=list=>{ if(Array.isArray(list))EXCL=list; const n=$('exclN'); if(n)n.textContent=EXCL.length; };
async function loadExcl(){ try{ const d=await jget('/api/exclusions'); setExcl(d.exclusions||[]); }catch(e){ failToast('Couldn’t load hidden artists',e,loadExcl); } }
async function exclAction(body,what){ try{ const d=await jpost('/api/exclusions',body); setExcl(d.exclusions); drawExcl(); return true; }catch(e){ failToast(what,e); return false; } }
$('exclBtn').onclick=()=>{drawExcl();openModal('exclModal');};
$('exclClose').onclick=()=>closeModal('exclModal');
$('exclClear').onclick=async()=>{ if(EXCL.length&&await askConfirm({title:`Un-hide all ${EXCL.length} artists & releases?`,body:'They can show up in your feeds and stations again.',ok:'Un-hide all'}))exclAction({action:'clear'},'Couldn’t clear'); };
$('exclAdd').onclick=async()=>{const v=$('exclInput').value.trim();if(!v)return;const btn=$('exclAdd');if(btn.disabled)return;btn.disabled=true;
  try{const kind=/^https?:\/\//.test(v)?'release':'artist'; if(await exclAction({action:'add',kind,value:v,label:v},'Couldn’t hide that'))$('exclInput').value='';}finally{btn.disabled=false;}};
$('exclInput').addEventListener('keydown',e=>{ if(e.key==='Enter')$('exclAdd').click(); });
async function notForMeCurrent(){ const t=curTrack(); if(!t){toast('Nothing playing');return;} await dislikeTrack(t); }   // dislikeTrack moves on
$('npDislike').onclick=notForMeCurrent;
function drawExcl(){const b=$('exclList');if(!EXCL.length){b.innerHTML='<div class="empty" style="padding:24px">Nothing hidden.</div>';return;}b.innerHTML='';
  EXCL.forEach(e=>{const r=el('div','row');r.innerHTML=`<span class="grow">${esc(e.label)} <span style="color:var(--muted);font-size:11px">${esc(e.kind)}</span></span>`;
    const x=el('button','ghost');x.innerHTML=icon('x');x.title='Un-hide '+(e.label||'');x.onclick=()=>exclAction({action:'remove',value:e.match},'Couldn’t un-hide');r.appendChild(x);b.appendChild(r);});}

/* ---------- nav + chips ---------- */
function visibleStations(){
  let hidden=[], order=[];
  try{ hidden=JSON.parse(lsGet('st_hidden')||'[]'); }catch{}
  try{ order=JSON.parse(lsGet('st_order')||'[]'); }catch{}
  const byName={}; STATIONS.forEach(s=>byName[s.name]=s);
  const names=[...order.filter(n=>byName[n]), ...STATIONS.map(s=>s.name).filter(n=>!order.includes(n))];
  return names.filter(n=>!hidden.includes(n)).map(n=>byName[n]);
}
function reorderBuiltinStation(dragName,targetName){ if(dragName===targetName)return; const names=visibleStations().map(s=>s.name); const from=names.indexOf(dragName), to=names.indexOf(targetName); if(from<0||to<0)return; names.splice(to,0,names.splice(from,1)[0]); lsSet('st_order',JSON.stringify(names)); buildStations(); }
function buildStations(){
  const nav=$('stationNav'),chips=$('chips');nav.innerHTML='';chips.innerHTML='';
  visibleStations().forEach(st=>{
    const it=el('div','navitem small'); it.dataset.k='st-'+st.name; it.draggable=true;
    it.innerHTML=`${icon('radio')} <span style="flex:1;overflow:hidden;text-overflow:ellipsis">${esc(st.name)}</span>`;
    const ed=el('button','stx sti'); ed.innerHTML=icon('pencil'); ed.title='Edit station '+st.name; ed.onclick=e=>{ e.stopPropagation(); openStationModal(st); }; it.appendChild(ed);
    const x=el('button','stx'); x.innerHTML=icon('x'); x.title='Hide station '+st.name;
    x.onclick=e=>{ e.stopPropagation(); let h=[]; try{ h=JSON.parse(lsGet('st_hidden')||'[]'); }catch{} if(!h.includes(st.name))h.push(st.name); lsSet('st_hidden',JSON.stringify(h)); buildStations(); };
    it.appendChild(x);
    it.onclick=()=>navTo(()=>playStation(st));
    it.addEventListener('dragstart',e=>{ it.classList.add('dragging'); e.dataTransfer.effectAllowed='move'; e.dataTransfer.setData('text/plain',st.name); });
    it.addEventListener('dragend',()=>{ it.classList.remove('dragging'); nav.querySelectorAll('.dragover').forEach(x=>x.classList.remove('dragover')); });
    it.addEventListener('dragover',e=>{ e.preventDefault(); e.dataTransfer.dropEffect='move'; it.classList.add('dragover'); });
    it.addEventListener('dragleave',()=>it.classList.remove('dragover'));
    it.addEventListener('drop',e=>{ e.preventDefault(); it.classList.remove('dragover'); reorderBuiltinStation(e.dataTransfer.getData('text/plain'), st.name); });
    nav.appendChild(it);
  });
  let hidden=[], order=[];
  try{ hidden=JSON.parse(lsGet('st_hidden')||'[]'); }catch{}
  try{ order=JSON.parse(lsGet('st_order')||'[]'); }catch{}
  if(hidden.length||order.length){
    const r=el('div','navitem small subtle'); r.innerHTML=icon('reset')+' Reset stations';
    r.onclick=()=>{ localStorage.removeItem('st_order'); localStorage.removeItem('st_hidden'); buildStations(); };
    nav.appendChild(r);
  }
}
$('backBtn').onclick=back;
$('navMyFeed').onclick=()=>navTo(()=>openMyFeed(false,false));
$('navForYou').onclick=()=>navTo(()=>openForYou(false));
$('navDig').onclick=()=>navTo(openDig);
$('navSearch').onclick=()=>navTo(()=>{view.type='search';setHero('search','Search & filters','Type genres (e.g. deep-house, minimal) or use the filter panel, then press Enter',null,{kicker:'Discover'});activeNav('navSearch');$('filters').classList.add('show');Q.list=[];$('playAll').style.display='none';stateBox($('rows'),`Enter genres / filters and press Enter.`,null,'search');});
$('navSurprise').onclick=()=>navTo(surprise);
if($('navSets'))$('navSets').onclick=()=>navTo(()=>openSets());
if($('navFreeFinds'))$('navFreeFinds').onclick=()=>navTo(()=>openFreeFinds());
$('navLiked').onclick=()=>navTo(openLiked);
$('navFollowing').onclick=()=>navTo(openFollowing);
if($('navHistory'))$('navHistory').onclick=()=>navTo(openHistory);
if($('navListened'))$('navListened').onclick=()=>navTo(openListened);
if($('navCart'))$('navCart').onclick=()=>navTo(openCart);
if($('navFanFeed'))$('navFanFeed').onclick=()=>navTo(()=>openFanFeed());
$('filtToggle').onclick=()=>{$('filters').classList.toggle('show');};
// keep the Filters toggle's aria-expanded in sync however the panel is shown/hidden
new MutationObserver(()=>$('filtToggle').setAttribute('aria-expanded',String($('filters').classList.contains('show')))).observe($('filters'),{attributes:true,attributeFilter:['class']});
document.querySelectorAll('#scope button').forEach(b=>b.onclick=()=>{
  if(SCOPE===b.dataset.v)return; SCOPE=b.dataset.v; lsSet('scope',SCOPE); renderScope();
  toast(SCOPE==='free'?'Showing only free / name-your-price releases':'Showing all releases');
  if(view.type==='search')runSearch();
  else if(view.type==='textsearch'&&view.cfg&&view.cfg.q)doTextSearch(view.cfg.q);
  else if(view.type==='smartfeed')openForYou(false,false);
  else if(view.type==='station'&&view.cfg){ const st={name:view.title,tags:view.cfg.tags,slice:view.cfg.slice}; playStation(st); }
  else if(view.type==='surprise')surprise(); });
/* text search: Enter searches now; typing searches after a short pause (debounced).
   Each new search aborts the in-flight one (see doTextSearch), so results never arrive out of order. */
let _qTimer=0, _qLast='';
function runTextSearch(q){
  clearTimeout(_qTimer); q=(q||'').trim(); if(!q||q===_qLast&&view.type==='textsearch')return; _qLast=q;
  if(view.type==='textsearch')doTextSearch(q);   // refine in place — don't stack a history entry per keystroke
  else navTo(()=>doTextSearch(q));
}
$('q').addEventListener('keydown',e=>{ if(e.key==='Enter'){ _qLast=''; runTextSearch($('q').value); if(PHONE.matches)$('q').blur(); } });   // phones: Enter/Go dismisses the keyboard so the results are visible
$('q').addEventListener('input',()=>{ clearTimeout(_qTimer); const q=$('q').value.trim(); if(q.length<2)return; _qTimer=setTimeout(()=>runTextSearch(q),450); });
['fTags','fSlice','fLoc','fMinT','fMax','fShuffle','fPrev','fGeo'].forEach(id=>{const x=$(id);if(x)x.addEventListener('keydown',e=>{if(e.key==='Enter')runSearch();});});
if($('fYearAdd'))$('fYearAdd').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();addYear($('fYearAdd').value);$('fYearAdd').value='';}});
$('fSlice').addEventListener('change',()=>{if(view.type==='search')runSearch();});
/* Search filters: genre quick-picks. Multi-select chips mirror the Genres field (tap toggles
   one in/out, "Any genre" clears); several genres = releases matching ANY of them. */
const GEN_PICK=['house','deep-house','tech-house','minimal','techno','dub-techno','electro','breaks','disco','nu-disco','afro-house','melodic-techno','progressive-house','uk-garage','drum-and-bass','jungle','downtempo','ambient','electronica','experimental','hip-hop','jazz'];
function fTagList(){ return $('fTags').value.split(',').map(s=>s.trim().toLowerCase().replace(/^#/,'').replace(/\s+/g,'-')).filter(Boolean); }
let _genT=0;
function syncGenPick(){
  let box=$('genPick'); const inp=$('fTags'); if(!inp)return;
  if(!box){ box=el('div','tchips genpick'); box.id='genPick'; box.setAttribute('role','group'); box.setAttribute('aria-label','Genres (pick any)');
    const lb=el('label'); lb.textContent='Quick genres — tap any'; lb.setAttribute('aria-hidden','true');
    const cell=el('div','genpickcell'); cell.append(lb,box); $('filters').appendChild(cell);
    inp.addEventListener('input',()=>syncGenPick()); }
  const sel=fTagList(), list=[...new Set([...sel,...GEN_PICK])];
  box.innerHTML='';
  const mk=(label,on,fn)=>{ const b=el('button','tchip'+(on?' on':'')); b.type='button'; b.textContent=label; b.setAttribute('aria-pressed',String(on)); b.onclick=fn; box.appendChild(b); };
  mk('Any genre',!sel.length,()=>setGen([]));
  list.forEach(g=>mk(g,sel.includes(g),()=>{ const cur=fTagList(); setGen(cur.includes(g)?cur.filter(x=>x!==g):[...cur,g]); }));
}
function setGen(tags){
  $('fTags').value=tags.join(', '); syncGenPick();
  clearTimeout(_genT); if(view.type==='search'&&tags.length)_genT=setTimeout(()=>{ if(view.type==='search')runSearch(); },700);
}
syncGenPick();

/* ---------- theme (color <-> black & white) ---------- */
function applyTheme(bw){
  document.body.classList.toggle('bw',bw);
  for(const k in _cssVarCache)delete _cssVarCache[k];
  const b=$('themeBtn'); if(b){ b.innerHTML=icon('contrast')+`<span class="lbl">${bw?'Color':'B&amp;W'}</span>`; b.title=bw?'Switch to the color theme':'Switch to the black & white theme'; }
  lsSet('bw',bw?'1':'');
}
$('themeBtn').onclick=()=>applyTheme(!document.body.classList.contains('bw'));

/* ---------- init ---------- */
function applyIcons(){
  $('bPrev').innerHTML=icon('prev');$('bNext').innerHTML=icon('next');$('bPlay').innerHTML=icon('play'); $('bPlay').dataset.st='0'; document.documentElement.classList.add('is-paused');
  $('bShuffle').innerHTML=icon('shuffle');$('bRepeat').innerHTML=icon('repeat');
  $('npDl').innerHTML=icon('download')+'<span class="lbl">Track</span>'; $('npDlRel').innerHTML=icon('download')+'<span class="icsub">'+icon('disc')+'</span><span class="lbl">Release</span>';   // download + small disc: whole release (plain disc = Tracks)
  $('npBuy').innerHTML=icon('cart')+'<span class="lbl">Buy</span>';
  $('npLike').innerHTML=icon('heart');
  $('npDislike').innerHTML=icon('heartOff');
  $('npTracks').innerHTML=icon('disc'); $('npSup').innerHTML=icon('users'); $('npCopy').innerHTML=icon('copy'); $('npShare').innerHTML=icon('share');
  $('searchIc').innerHTML=icon('search');
  $('navMyFeed').innerHTML=icon('rss')+' My Feed <span class="badge" id="feedBadge" style="display:none"></span>';
  $('navForYou').innerHTML=icon('sparkle')+' For You';
  $('navDig').innerHTML=icon('compass')+' Dig · Supporters';
  if($('navFanFeed'))$('navFanFeed').innerHTML=icon('star')+' Fan Feed <span class="badge" id="fanFeedBadge" style="display:none"></span>';
  $('navFreeFinds').innerHTML=icon('gift')+' Free Finds';
  $('navSearch').innerHTML=icon('search')+' Search & filters';
  $('navSurprise').innerHTML=icon('dice')+' Surprise me';
  if($('navSets'))$('navSets').innerHTML=icon('headphones')+' DJ Sets';
  $('navFollowing').innerHTML=icon('star')+' Following <span class="badge" id="folBadge" style="display:none"></span><span class="cnt" id="followCnt">0</span>';
  $('navLiked').innerHTML=icon('heart')+' Liked <span class="cnt" id="likedCnt">0</span>';
  $('navHistory').innerHTML=icon('clock')+' History';
  syncSkimUI(); if($('skimBadge'))$('skimBadge').onclick=()=>toggleSkim(false);
  $('navListened').innerHTML=icon('check')+' Listened <span class="cnt" id="listenedCnt">0</span>';
  if($('navCart'))$('navCart').innerHTML=icon('cart')+' <span class="navlbl">Cart</span> <span class="cnt" id="cartCnt">0</span>';
  $('exclBtn').innerHTML=icon('ban')+' <span id="exclN">0</span>';
  $('backBtn').innerHTML=icon('back'); $('backBtn').classList.add('icon');
  $('sideBtn').innerHTML=icon(PHONE.matches?'menu':'sidebar'); $('sideBtn').onclick=()=>toggleSidebar();
  $('moreBtn').innerHTML=icon('ellipsis'); $('moreBtn').onclick=e=>openMoreMenu(e.currentTarget); $('npClose').innerHTML=icon('chevron');
  { const L={npDislike:'Not for me',npLike:'Like',npSup:'Supporters',npTracks:'Tracks',npCopy:'Copy name',npShare:'Share'}; for(const k in L)$(k).dataset.lbl=L[k]; }
  // player icons: short names for the long-press tip and the ⓘ legend (titles keep the detail)
  { const T={npDislike:'Not for me — hide artist & skip',npLike:'Like',npSup:'Supporters',npTracks:'All tracks on this release',npCopy:'Copy release name',npShare:'Share this track',
      npBuy:'Cart / buy',npDl:'Download this track',npDlRel:'Download the whole release',waveToggle:'Waveform',muteBtn:'Mute',bShuffle:'Shuffle',bRepeat:'Repeat queue',bPrev:'Previous track',bNext:'Next track',npClose:'Close player'};
    for(const k in T)if($(k))$(k).dataset.tip=T[k]; }
  if($('npInfo'))bindInfo($('npInfo'),'Player icons',()=>[['Player',document.querySelectorAll('.player button')]]);
  toggleSidebar(lsGet('sideHidden')==='1',true);
  $('helpBtn').innerHTML=icon('keyboard'); $('helpBtn').classList.add('icon');
  $('dlBtn').innerHTML=icon('download')+'<span class="lbl">Downloads</span><span class="dlbadge" id="dlN" style="display:none"></span>';
  $('filtToggle').insertAdjacentHTML('afterbegin',icon('sliders'));
  $('playAll').innerHTML=icon('play')+'<span class="lbl">Play all</span>';   // icon-only (.ico); the label is for ⋯ / a11y
  $('newPlBtn').innerHTML=icon('plus');
  $('navCreateStation').innerHTML=icon('plus')+' New station';
}
async function loadVersion(){
  try{const v=await jget('/api/version');const el=$('appVer');
    if(el)el.textContent=`v${v.version} (${v.build})`;}catch{}
}
function initCollapsibles(){
  let saved={}; try{ saved=JSON.parse(lsGet('collapsed')||'{}'); }catch{}
  document.querySelectorAll('.side .navsec').forEach(sec=>{
    const h=sec.querySelector('h3'); if(!h)return;
    const key=h.textContent.trim();
    if(saved[key])sec.classList.add('collapsed');
    h.setAttribute('role','button'); h.tabIndex=0; h.setAttribute('aria-expanded',String(!sec.classList.contains('collapsed')));
    h.onclick=()=>{
      sec.classList.toggle('collapsed'); h.setAttribute('aria-expanded',String(!sec.classList.contains('collapsed')));
      let s={}; try{ s=JSON.parse(lsGet('collapsed')||'{}'); }catch{}
      if(sec.classList.contains('collapsed'))s[key]=1; else delete s[key];
      lsSet('collapsed',JSON.stringify(s));
    };
  });
}
// Background check for unheard new releases → badge on My Feed.
async function refreshFeedBadge(){
  // stale_ok: answered from the server's cached feed (up to 6 h old, rebuilt in the
  // background at most hourly) — the badge alone never walks every follow
  try{ const d=await jget('/api/myfeed?stale_ok=1'); if(!d||!d.ok)return; MYFEED.data=d; folComputeNew(d);
    const n=(d.tracks||[]).filter(t=>t.date&&t.date>Date.now()/1000-3*86400&&!(t.releaseUrl&&PLAYED_URLS.has(t.releaseUrl))).length;
    const b=$('feedBadge'); if(b){ b.textContent=n; b.style.display=n?'':'none'; b.title=n+' unheard releases from the last 3 days'; } }catch{}
}
async function loadLiked(){ try{ const c=await jget('/api/collection'); LIKED=c.collection||[]; $('likedCnt').textContent=LIKED.length; }catch(e){ failToast('Couldn’t load your liked tracks',e,loadLiked); } }
async function loadPlaylists(){ try{ const pl=await jget('/api/playlists'); PLAYLISTS=pl.playlists||[]; renderPlaylistNav(); }catch(e){ failToast('Couldn’t load your playlists',e,loadPlaylists); } }

/* ---------- dialogs: focus management + Escape ---------- */
let _modalReturn=null;
function openModal(id){
  const m=$(id); if(!m)return;
  _modalReturn=document.activeElement;
  m.classList.add('show');
  const f=m.querySelector('input,select,button,[tabindex]'); if(f)setTimeout(()=>f.focus(),0);
}
function closeModal(id){
  const m=$(id); if(!m||!m.classList.contains('show'))return;
  m.classList.remove('show');
  if(id==='dlModal')_dlSetupDone(false);   // dismissed without saving
  if(_modalReturn&&_modalReturn.isConnected)_modalReturn.focus(); _modalReturn=null;
}
document.querySelectorAll('.modal').forEach(m=>{
  m.addEventListener('mousedown',e=>{ if(e.target===m)closeModal(m.id); });   // click the backdrop to close
  m.addEventListener('keydown',e=>{   // trap Tab inside the open dialog
    if(e.key!=='Tab')return;
    const f=[...m.querySelectorAll('button,input,select,textarea,a[href],[tabindex]:not([tabindex="-1"])')].filter(x=>!x.disabled&&x.offsetParent!==null);
    if(!f.length)return; const first=f[0], last=f[f.length-1];
    if(e.shiftKey&&document.activeElement===first){ e.preventDefault(); last.focus(); }
    else if(!e.shiftKey&&document.activeElement===last){ e.preventDefault(); first.focus(); }
  });
});
if($('helpBtn'))$('helpBtn').onclick=openHelp;
if($('dlBtn'))$('dlBtn').onclick=()=>toggleDlPanel();
if($('dlSave'))$('dlSave').onclick=saveDlSettings;
if($('dlCancel'))$('dlCancel').onclick=()=>{ closeModal('dlModal'); _dlSetupDone(false); };
if($('dlTest'))$('dlTest').onclick=testDlInbox;
if($('dlOpenFolder'))$('dlOpenFolder').onclick=()=>jpost('/api/dl/open_folder',{}).catch(e=>failToast('Couldn’t open the folder',e));
if($('dlImapUser'))$('dlImapUser').addEventListener('focus',()=>{ if(!$('dlImapUser').value)$('dlImapUser').value=$('dlEmail').value.trim(); });
if($('dlImapUser'))$('dlImapUser').addEventListener('input',renderHowto);
if($('dlEmail'))$('dlEmail').addEventListener('input',renderHowto);
if($('helpClose'))$('helpClose').onclick=()=>closeModal('helpModal');

/* ---------- accessibility pass over dynamically rendered UI ----------
   Icon-only buttons get an aria-label from their tooltip; clickable non-button
   elements (nav items, cards) become focusable role=button controls. */
const A11Y_CLICKABLE='.navitem,.fcard,.albdrop-tr';
function a11y(root){
  if(!root||root.nodeType!==1)return;
  const btns=root.matches('button')?[root]:root.querySelectorAll('button');
  btns.forEach(b=>{ if(!b.hasAttribute('type'))b.type='button';
    if(!b.hasAttribute('aria-label')&&b.title&&b.textContent.trim().length<=2)b.setAttribute('aria-label',b.title); });   // icon / glyph-only
  const cl=root.matches(A11Y_CLICKABLE)?[root]:root.querySelectorAll(A11Y_CLICKABLE);
  cl.forEach(x=>{ if(!x.hasAttribute('role'))x.setAttribute('role','button'); if(!x.hasAttribute('tabindex'))x.tabIndex=0; });
}
new MutationObserver(ms=>{ for(const m of ms)m.addedNodes.forEach(a11y); }).observe(document.body,{childList:true,subtree:true});
a11y(document.body);
// Background checks (parked while hidden). Each is cheap on the server: My Feed's badge
// reads a cached feed (rebuilt at most hourly, never two at once) and Fan Feed re-reads
// at most a few stale fans per check. First runs are staggered after launch so they
// never pile onto Free Finds opening.
const FANFEED_EVERY_MS=45*60*1000, FEED_BADGE_EVERY_MS=60*60*1000;
const FANFEED_FIRST_MS=90*1000, FEED_BADGE_FIRST_MS=3*60*1000;
async function init(){
  applyIcons();
  renderScope();
  initCollapsibles();
  loadVersion();
  loadHistory(); syncListenedCnt();
  applyTheme(lsGet('bw')==='' ? false : true);  // B&W by default
  buildStations();
  loadStations();
  await loadAccount();
  await Promise.all([loadLiked(),loadPlaylists(),loadCart(),loadFavFans()]);
  every('fanfeed',FANFEED_EVERY_MS,()=>checkFanFeed(false,true),FANFEED_FIRST_MS);   // paused in the background, caught up on return
  try{const fw=await jget('/api/follows');FOLLOWS=fw.follows||[];syncFollowNav();}catch(e){ failToast('Couldn’t load your follows',e); }
  try{const pd=await jget('/api/played');(pd.played||[]).forEach(u=>u&&PLAYED_URLS.add(u));}catch(e){ console.warn('played',e); }  // authoritative heard-set for station filtering (optional)
  loadTags();
  await loadExcl();
  openFreeFinds();   // every launch starts in Free Finds (it never autoplays; a notification tap still opens Fan Feed via __bcdOpen)
  every('feedbadge',FEED_BADGE_EVERY_MS,refreshFeedBadge,FEED_BADGE_FIRST_MS);
  loadDlSettings(); pollDl();
}
/* ============================== phone / touch layer ==============================
   Everything here is inert at >760px. Drawer, overflow menu, row action sheet,
   full-screen Now Playing (+ swipe gestures) and the hardware-Back hook. */
const haptic=()=>{ try{ navigator.vibrate&&navigator.vibrate(10); }catch{} };
function setDrawer(open){
  const app=document.querySelector('.app'); if(!app)return;
  app.classList.remove('side-hidden');
  app.classList.toggle('side-open',!!open);
  const side=$('sidePanel'); if(side){ side.inert=!open; side.setAttribute('aria-hidden',String(!open)); }
  const b=$('sideBtn'); if(b){ b.setAttribute('aria-pressed','false'); b.setAttribute('aria-expanded',String(!!open)); b.title='Menu'; b.setAttribute('aria-label',open?'Close menu':'Open menu'); }
}
function applyLayoutMode(){
  const app=document.querySelector('.app'); if(!app)return;
  { const q=$('q'); if(q)q.placeholder=PHONE.matches?'Search artists, tracks, albums, tags':'Search artists, tracks, albums, tags…  ( / )'; }
  if(PHONE.matches){ setDrawer(false); $('sideBtn').innerHTML=icon('menu'); }
  else { app.classList.remove('side-open'); closeNowPlaying(true); $('sideBtn').removeAttribute('aria-expanded'); $('sideBtn').innerHTML=icon('sidebar');
    toggleSidebar(lsGet('sideHidden')==='1',true); }
}
PHONE.addEventListener&&PHONE.addEventListener('change',applyLayoutMode);
applyLayoutMode();
$('sideScrim').addEventListener('click',()=>setDrawer(false));
$('sidePanel').addEventListener('click',e=>{ if(!PHONE.matches)return; if(e.target.closest('.navitem')&&!e.target.closest('.stx,.ffold'))setDrawer(false); });
// swipe from the left edge opens the drawer; swipe left on it closes it
(function(){ let g=null;
  document.addEventListener('touchstart',e=>{ if(!PHONE.matches||e.touches.length!==1||NPUI.full)return; const t=e.touches[0], app=document.querySelector('.app'), open=app.classList.contains('side-open');
    if((!open&&t.clientX<=22)||open)g={x:t.clientX,y:t.clientY,open,done:false}; else g=null; },{passive:true});
  document.addEventListener('touchmove',e=>{ if(!g||g.done)return; const t=e.touches[0], dx=t.clientX-g.x, dy=t.clientY-g.y;
    if(Math.abs(dx)<30||Math.abs(dx)<Math.abs(dy)*1.5)return;
    if(!g.open&&dx>0){ g.done=true; setDrawer(true); } else if(g.open&&dx<0){ g.done=true; setDrawer(false); } },{passive:true});
  document.addEventListener('touchend',()=>{ g=null; },{passive:true}); })();

/* ---- pull to refresh (phones): any view that sets view.refresh (feeds, For You, Free Finds,
   cart, Following). Pull down at the top of the list; the content follows the finger
   (transform only) and springs back; past the threshold the view reloads. */
(function(){
  const sc=document.querySelector('.main'), content=document.querySelector('.content'); if(!sc||!content)return;
  const ind=el('div','ptr'); ind.innerHTML=icon('refresh'); ind.setAttribute('aria-hidden','true'); document.body.appendChild(ind);
  const TH=64; let g=null, busy=false;
  const paint=(d,anim)=>{ const tr=anim?`transform ${MOTION.dur3}ms ${MOTION.spring},opacity ${MOTION.dur2}ms ease`:'none';
    ind.style.transition=tr; content.style.transition=anim?`transform ${MOTION.dur3}ms ${MOTION.spring}`:'none';
    ind.style.opacity=String(Math.min(1,d/40)); ind.style.transform=`translate(-50%,${d}px) rotate(${Math.round(d*4)}deg)`;
    ind.classList.toggle('ready',d>=TH); content.style.transform=d?`translateY(${Math.round(d*.6)}px)`:''; };
  sc.addEventListener('touchstart',e=>{ g=null;
    if(!PHONE.matches||busy||!view.refresh||e.touches.length!==1||sc.scrollTop>0||NPUI.full||document.querySelector('.app.side-open,.menu,.modal.show'))return;
    const t=e.touches[0]; if(t.clientX<=24)return;   // the left edge opens the drawer
    g={x:t.clientX,y:t.clientY,d:0,on:false}; },{passive:true});
  sc.addEventListener('touchmove',e=>{ if(!g)return; const t=e.touches[0], dy=t.clientY-g.y, dx=t.clientX-g.x;
    if(!g.on){ if(Math.abs(dx)<8&&Math.abs(dy)<8)return; if(dy<=0||Math.abs(dx)>dy||sc.scrollTop>0){ g=null; return; } g.on=true; }
    g.d=Math.min(110,Math.max(0,dy)*.5); paint(g.d,false); },{passive:true});
  const end=()=>{ if(!g)return; const {d,on}=g; g=null; if(!on)return;
    if(d>=TH&&view.refresh){ busy=true; haptic(); ind.classList.add('busy'); paint(44,true); const r=view.refresh;
      Promise.resolve().then(()=>r()).catch(()=>{}).finally(()=>setTimeout(()=>{ busy=false; ind.classList.remove('busy'); paint(0,true); },250)); }
    else paint(0,true); };
  sc.addEventListener('touchend',end,{passive:true}); sc.addEventListener('touchcancel',end,{passive:true});
})();

/* ---- overflow ("⋯") menu: the secondary top-bar actions ---- */
function sheetBtn(m,ic,label,fn,cls){ const b=el('button',cls||''); b.type='button'; b.innerHTML=(ic?icon(ic):'')+' '+esc(label); b.onclick=()=>{ closeMenu(); fn(); }; m.appendChild(b); return b; }
function openMoreMenu(){
  closeMenu(); const m=el('div','menu sheet'); _menu=m;
  const h=el('div','sheet-h'); h.textContent='More'; m.appendChild(h);
  sheetBtn(m,'sliders','Search filters',()=>$('filtToggle').click());
  sheetBtn(m,'layers',SCOPE==='free'?'Showing: free & name-your-price only (tap for all)':'Showing: all releases (tap for free only)',()=>{ const b=document.querySelector(`#scope button[data-v="${SCOPE==='free'?'all':'free'}"]`); if(b)b.click(); });
  sheetBtn(m,'contrast',document.body.classList.contains('bw')?'Switch to color theme':'Switch to black & white theme',()=>$('themeBtn').click());
  const n=($('exclN')||{}).textContent||'0';
  sheetBtn(m,'ban','Hidden artists & releases ('+n+')',()=>$('exclBtn').click());
  sheetBtn(m,'download','Downloads',()=>$('dlBtn').click());
  document.body.appendChild(m);
}
/* ---- row action sheet: forwards to the row's own (hidden) buttons so behaviour is identical ---- */
const ROW_LBL={mlt:'More like this',lk:'Like this track (wishlist and/or playlists)',dislk:'Not for me — never show this artist again',sup:'Supporters',alb:'Play full release',addpl:'Add to playlist…',tagbtn:'Tag…',cp:'Copy release name',bc:'Open on Bandcamp',dl:'Download',crt:'Add to cart',djswap:'Swap for another track'};
function openRowSheet(row,t){
  closeMenu(); const m=el('div','menu sheet'); _menu=m;
  const h=el('div','sheet-h rowhead'); h.innerHTML=`<img src="${esc(artFor(t,3))}" alt=""><div><b>${esc(t.title||'—')}</b><span>${esc(t.artist||'')}</span></div>`; m.appendChild(h);
  row.querySelectorAll('.acts > button:not(.morebtn)').forEach(b=>{
    const k=Object.keys(ROW_LBL).find(c=>b.classList.contains(c)); let label=k?ROW_LBL[k]:(b.title||'Action');
    if(k==='lk'&&b.classList.contains('on'))label='Liked — tap to remove';
    if(k==='crt'&&b.classList.contains('on'))label='In your cart — tap to remove';
    const it=el('button'); it.type='button'; it.innerHTML=b.innerHTML+' '+esc(label);
    if(k==='lk'&&b.classList.contains('on'))it.classList.add('liked');
    if(k==='dislk')it.classList.add('danger');
    it.onclick=()=>{ closeMenu(); b.click(); };
    m.appendChild(it);
    if(k==='crt'&&b._cartO&&(CARTS.length>1||b.classList.contains('on'))){ const o=b._cartO, cp=el('button'); cp.type='button'; cp.innerHTML=icon('layers')+' Choose carts…';
      cp.onclick=e=>{ e.stopPropagation(); closeMenu(); cartPicker(b,o); }; m.appendChild(cp); } });
  document.body.appendChild(m);
}
// dismiss the downloads bottom sheet by tapping outside it
document.addEventListener('click',e=>{ if(!PHONE.matches)return; const p=$('dlPanel'); if(p&&p.classList.contains('show')&&!p.contains(e.target)&&!e.target.closest('#dlBtn,.menu,.dlg-wrap,.modal'))toggleDlPanel(false); },true);

/* ---- full-screen Now Playing ---- */
// Mini ⇄ full: the cover flies from its mini-bar spot to the big one (FLIP, transform
// only) while the sheet fades up; closing slides the sheet down, then the mini bar rises.
function openNowPlaying(){
  if(!PHONE.matches||NPUI.full||!curTrack())return;
  const pl=document.querySelector('.player'), art=$('npArt'), r0=art.getBoundingClientRect();
  NPUI.full=true; pl.classList.add('full'); document.body.classList.add('np-open'); pl.scrollTop=0;
  pl.style.transform=''; pl.style.opacity='';
  // transform-origin is set as a style, not a keyframe: an animated transform-origin keeps the
  // whole animation off the compositor (it ran on the main thread at ~60 fps). will-change
  // only while it flies.
  if(MOTION.ok&&art.animate&&r0.width){ const r1=art.getBoundingClientRect();
    if(r1.width){ try{ art.style.transformOrigin='0 0'; art.style.willChange='transform';
      const a=art.animate([{transform:`translate(${r0.left-r1.left}px,${r0.top-r1.top}px) scale(${r0.width/r1.width})`},{transform:'none'}],{duration:MOTION.dur4,easing:MOTION.easeOut});
      a.onfinish=a.oncancel=()=>{ art.style.transformOrigin=''; art.style.willChange=''; }; }catch{} } }
  applyWaveMode(); requestAnimationFrame(()=>{ if(WAVE.on)drawWave(); });
  reportNowPlaying();
}
function closeNowPlaying(quiet){
  if(!NPUI.full)return; const pl=document.querySelector('.player');
  const finish=()=>{ NPUI.full=false; pl.classList.remove('full'); document.body.classList.remove('np-open'); setTimeout(()=>{ syncMiniVisible(); drawMiniWave(); },0);
    pl.style.transform=''; pl.style.opacity=''; if(!quiet)applyWaveMode();
    if(!quiet&&MOTION.ok&&pl.animate&&PHONE.matches)try{ pl.animate([{transform:'translateY(14px)',opacity:.35},{transform:'none',opacity:1}],{duration:MOTION.dur3,easing:MOTION.easeOut}); }catch{} };
  if(quiet||!MOTION.ok||!pl.animate||pl.style.transform){ finish(); return; }   // already swiped away: no second slide
  if(pl._closing)return; pl._closing=true;
  const a=pl.animate([{transform:'none',opacity:1},{transform:'translateY(16%)',opacity:0}],{duration:MOTION.dur2+40,easing:MOTION.easeIn,fill:'forwards'});
  const done=()=>{ if(!pl._closing)return; pl._closing=false; finish(); try{ a.cancel(); }catch{} };
  a.onfinish=done; a.oncancel=done;
}
$('npClose').onclick=()=>closeNowPlaying();
document.querySelector('.player').addEventListener('click',e=>{ if(PHONE.matches&&!NPUI.full&&!e.target.closest('button,a,#seek'))openNowPlaying(); });
(function(){
  const pl=document.querySelector('.player'), art=$('npArt'), meta=document.querySelector('.np .m');
  const hint=el('div','nphint'); pl.appendChild(hint);
  const cards=()=>[art,meta];
  const setX=(dx,anim)=>{ cards().forEach(c=>{ c.style.transition=anim?'transform .2s var(--ease),opacity .2s':'none'; c.style.transform=dx?`translateX(${dx}px) rotate(${dx/40}deg)`:''; c.style.opacity=dx?String(Math.max(.35,1-Math.abs(dx)/420)):''; }); };
  let g=null;
  pl.addEventListener('touchstart',e=>{ if(!NPUI.full||e.touches.length!==1||e.target.closest('#seek')){ g=null; return; } const t=e.touches[0]; g={x:t.clientX,y:t.clientY,mode:null,dx:0,dy:0}; },{passive:true});
  pl.addEventListener('touchmove',e=>{ if(!g)return; const t=e.touches[0]; g.dx=t.clientX-g.x; g.dy=t.clientY-g.y;
    if(!g.mode){ if(Math.abs(g.dx)<10&&Math.abs(g.dy)<10)return;
      if(Math.abs(g.dx)>Math.abs(g.dy)*1.2)g.mode='h'; else if(g.dy>0&&pl.scrollTop<=0)g.mode='v'; else { g=null; return; } }
    if(g.mode==='h'){ setX(g.dx,false); const k=g.dx>70?'like':g.dx<-70?'nope':''; if(hint.dataset.k!==k){ hint.dataset.k=k; hint.innerHTML=k==='like'?icon('heart')+'<span>Like</span>':k==='nope'?icon('heartOff')+'<span>Not for me</span>':''; } hint.classList.toggle('on',!!k); }
    else { if(e.cancelable)e.preventDefault(); const dy=Math.max(0,g.dy); pl.style.transition='none'; pl.style.transform=`translateY(${dy}px)`; pl.style.opacity=String(Math.max(.3,1-dy/600)); } },{passive:false});
  const end=()=>{ if(!g)return; const {mode,dx,dy}=g; g=null; hint.classList.remove('on'); hint.dataset.k='';
    if(mode==='h'){
      if(dx>90){ haptic(); setX(window.innerWidth,true);
        const lk=$('npLike'); if(lk.classList.contains('on'))toast('Already in your likes'); else lk.click();
        setTimeout(()=>{ setX(0,false); cards().forEach(c=>{ c.style.opacity='0'; }); requestAnimationFrame(()=>{ cards().forEach(c=>{ c.style.transition='opacity .25s'; c.style.opacity=''; }); }); },200); }
      else if(dx<-90){ haptic(); setX(-window.innerWidth,true);
        $('npDislike').click();
        setTimeout(()=>{ cards().forEach(c=>{ c.style.transition='none'; c.style.transform='translateX(60px)'; c.style.opacity='0'; }); requestAnimationFrame(()=>requestAnimationFrame(()=>{ cards().forEach(c=>{ c.style.transition='transform .28s var(--ease),opacity .28s'; c.style.transform=''; c.style.opacity=''; }); })); },220); }
      else setX(0,true);
    } else if(mode==='v'){ pl.style.transition='transform .2s var(--ease),opacity .2s'; if(dy>120){ pl.style.transform='translateY(100%)'; pl.style.opacity='0'; setTimeout(()=>{ pl.style.transition=''; closeNowPlaying(); },200); } else { pl.style.transform=''; pl.style.opacity=''; setTimeout(()=>{ pl.style.transition=''; },220); } } };
  pl.addEventListener('touchend',end,{passive:true}); pl.addEventListener('touchcancel',end,{passive:true});
})();

/* ---- hardware / gesture Back (the Android shell calls this) ---- */
window.__bcdBack=function(){
  const dlg=[...document.querySelectorAll('.dlg-wrap:not(.out)')].pop();   // skip one that is already animating out
  if(dlg){ const c=dlg.querySelector('.dlg-no'); if(c)c.click(); else dlg.remove(); return true; }
  if(_menu){ closeMenu(); return true; }
  const m=document.querySelector('.modal.show'); if(m){ closeModal(m.id); return true; }
  const dp=$('dlPanel'); if(dp&&dp.classList.contains('show')){ toggleDlPanel(false); return true; }
  if(NPUI.full){ closeNowPlaying(); return true; }
  const app=document.querySelector('.app'); if(app&&app.classList.contains('side-open')){ setDrawer(false); return true; }
  const fol=document.querySelector('.fol.show-main'); if(PHONE.matches&&fol){ fol.classList.remove('show-main'); return true; }
  if(PHONE.matches&&view.type==='following'&&FOL.inline){ FOL.inline=null; const m=document.querySelector('.fol-main.inline'); if(m){ m.classList.remove('inline'); m.remove(); } document.querySelectorAll('.fol-item.inline-open').forEach(x=>x.classList.remove('inline-open')); return true; }
  if(HIST.length){ back(); return true; }
  return false;
};

init().finally(()=>{ _bootDone=true; const w=_bootOpen; _bootOpen=null; if(w)window.__bcdOpen(w); });
