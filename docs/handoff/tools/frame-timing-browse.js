(async()=>{
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const until=async(f,ms=20000)=>{ const t0=Date.now(); while(Date.now()-t0<ms){ try{ const v=f(); if(v)return v; }catch{} await sleep(100); } return null; };
// frame-time monitor: per action, count frames over 20 ms (missed 60 Hz frames) and the worst frame
const frames=[]; let last=performance.now(), on=true;
(function loop(t){ frames.push(t-last); last=t; if(on)requestAnimationFrame(loop); })(performance.now());
const stats={}; const measure=async(name,fn,settle=900)=>{ const i0=frames.length; const t0=performance.now(); await fn(); await sleep(settle);
  const f=frames.slice(i0); const long=f.filter(x=>x>20); stats[name]={ms:Math.round(performance.now()-t0), frames:f.length, janky:long.length, worst:Math.round(Math.max(0,...f)), p95:Math.round(f.sort((a,b)=>a-b)[Math.floor(f.length*.95)]||0)}; };
const origToast=window.toast; audio.volume=0.1;
const exclBefore=JSON.stringify(EXCL);
await until(()=>view.type==='freefinds'&&Q.list.length,30000);
const sc=document.scrollingElement||document.documentElement; const main=document.querySelector('main')||sc;
const scroller=[main,sc,document.getElementById('rows')].find(x=>x&&x.scrollHeight>x.clientHeight+50)||sc;
await measure('scroll_down', async()=>{ for(let i=0;i<12;i++){ scroller.scrollBy(0,160); await sleep(60);} });
await measure('scroll_up', async()=>{ scroller.scrollTo({top:0,behavior:'smooth'}); await sleep(700); });
const rows=()=>[...document.querySelectorAll('#rows .trow')];
await measure('open_tracklist', async()=>{ const r=rows().find(r=>r.querySelector(':scope > .albdrop-btn:not(.one)')); r.querySelector(':scope > .albdrop-btn').click(); await until(()=>r._drop&&r._drop.querySelector('.albdrop-tr'),15000); });
await measure('close_tracklist', async()=>{ const r=rows().find(r=>r._drop); r&&r.querySelector(':scope > .albdrop-btn').click(); });
await measure('play_track', async()=>{ play(1); await until(()=>!audio.paused,15000); });
for(let k=0;k<3;k++){
  let undo=null; window.toast=(m,e,a)=>{ undo=a&&a.fn; origToast(m,e,a); };
  await measure('reject_'+(k+1), async()=>{ const c=curTrack(); const r=c&&c._row; r&&r.querySelector('.acts>.dislk').click(); await until(()=>curTrack()!==c,8000); },1400);
  if(undo)await undo(); window.toast=origToast; await sleep(300);
}
await measure('nav_search', async()=>{ navTo(()=>doTextSearch('acid house')); await until(()=>view.type==='textsearch'&&rows().length>5,25000); },1200);
await measure('nav_for_you', async()=>{ navTo(()=>openForYou(false)); await until(()=>view.type==='smartfeed'&&rows().length>3,60000); },1200);
await measure('nav_following', async()=>{ navTo(openFollowing); await until(()=>view.type==='following'&&document.querySelector('.fol-item'),30000); },1200);
await measure('back', async()=>{ window.__bcdBack(); await sleep(400); },1200);
await measure('open_full_player', async()=>{ const m=document.querySelector('.player .np, #npArt'); m&&m.click(); await sleep(500); },1000);
await measure('close_full_player', async()=>{ window.__bcdBack(); await sleep(400); },1000);
await measure('nav_free_finds', async()=>{ navTo(()=>openFreeFinds(true)); await until(()=>view.type==='freefinds'&&rows().length,30000); },1200);
on=false; audio.pause(); window.toast=origToast;
return {exclusionsRestored:JSON.stringify(EXCL)===exclBefore, stats};
})()
