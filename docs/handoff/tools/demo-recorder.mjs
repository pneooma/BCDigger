// Demo driver: node drive.mjs <segment> <captions.json>
// Drives the app on the phone (WebView devtools on :9877 + adb taps) and logs
// caption cues with wall-clock timestamps for post-processing.
import fs from 'node:fs';
import { spawnSync } from 'node:child_process';
const OUTDIR = process.argv[2]; const DRY = process.argv[3] === 'dry';
// adb serial: $ADB_SERIAL, else the first device `adb devices` lists
const D = process.env.ADB_SERIAL || (spawnSync('adb', ['devices'], { encoding: 'utf8' }).stdout.split('\n').slice(1).map(l => l.split('\t')[0]).find(x => x) || '');
const DPR = 2.2250001430511475, OFF = 173;
const adb = (...a) => spawnSync('adb', ['-s', D, ...a], { encoding: 'utf8' }).stdout;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const cues = [], taps = [], cuts = [];
// a long wait (search, building For You): cut it out of the video in post
async function waitCut(expr, ms = 90000) { const t = Date.now(); await until(expr, ms); const e = Date.now(); if (e - t > 2500) cuts.push([t + 900, e - 350]); }
const cap = (text, sub = '') => { cues.push({ t: Date.now(), text, sub }); console.log('[cue]', text); };

let ws, id = 0; const pend = new Map();
async function connect() {
  const list = await (await fetch('http://127.0.0.1:9877/json')).json();
  const page = list.find(p => p.type === 'page' && /127\.0\.0\.1:\d+/.test(p.url));
  ws = new WebSocket(page.webSocketDebuggerUrl); await new Promise(r => ws.onopen = r);
  ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); } };
}
const ev = expr => new Promise(r => { const i = ++id; pend.set(i, d => r(d.result?.result?.value)); ws.send(JSON.stringify({ id: i, method: 'Runtime.evaluate', params: { expression: expr, awaitPromise: true, returnByValue: true } })); });
const until = async (expr, ms = 20000) => { const t0 = Date.now(); while (Date.now() - t0 < ms) { if (await ev(expr)) return true; await sleep(200); } return false; };
// tap the centre of the first element matched by a JS expression returning an Element
async function tapEl(elExpr, dx = 0.5, dy = 0.5) {
  await ev(`(()=>{ const e=(${elExpr}); if(!e)return 0; const b=e.getBoundingClientRect(); if(b.top<60||b.bottom>innerHeight-60)e.scrollIntoView({block:'center'}); return 1 })()`);
  await sleep(450);
  const r = await ev(`(()=>{ const e=(${elExpr}); if(!e)return null; const b=e.getBoundingClientRect(); return [b.x+b.width*${dx}, b.y+b.height*${dy}] })()`);
  if (!r) { console.log('!! no element for', elExpr); return false; }
  const X = Math.round(r[0] * DPR), Y = Math.round(r[1] * DPR + OFF);
  taps.push({ t: Date.now(), x: X, y: Y, kind: 'tap' });
  adb('shell', 'input', 'tap', String(X), String(Y)); return true;
}
const swipe = (x1, y1, x2, y2, ms) => { taps.push({ t: Date.now(), x: x1, y: y1, x2, y2, ms, kind: 'swipe' }); adb('shell', 'input', 'swipe', String(x1), String(y1), String(x2), String(y2), String(ms)); };
const swipeUp = (dist = 900, ms = 700) => swipe(540, 1800, 540, 1800 - dist, ms);
const swipeDown = (dist = 900, ms = 700) => swipe(540, 900, 540, 900 + dist, ms);
const key = k => { taps.push({ t: Date.now(), kind: 'key', key: k }); adb('shell', 'input', 'keyevent', k); };
// navigate like a person: open the menu, tap the page
async function nav(id, readyExpr) {
  await tapEl(`document.getElementById('sideBtn')`); await sleep(1300);
  await tapEl(`document.getElementById(${JSON.stringify(id)})`); await sleep(400);
  if (readyExpr) await waitCut(readyExpr, 90000);
}
const row = n => `[...document.querySelectorAll('#rows .trow:not(.gone)')][${n}]`;

const STATE_SAVE = `(()=>{ window.__demoFollows=(FOLLOWS||[]).map(f=>((f.artistUrl||f.artist||'')+'').trim().toLowerCase()); window.__demo={skim:SKIM.on, pack:FF.pack, filt:filtersHidden(), excl:JSON.stringify(EXCL), carts:JSON.stringify(CARTS.map(c=>[c.id,(c.items||[]).map(i=>i.key)]))}; return 1 })()`;

async function segA() {
  // fresh launch: splash -> Free Finds
  cap('Bandcamp Digger', 'Dig Bandcamp for free & name-your-price music — on your phone');
  adb('shell', 'am', 'force-stop', 'com.pneooma.bandcampdigger');
  await sleep(600);
  adb('shell', 'am', 'start', '-n', 'com.pneooma.bandcampdigger/.MainActivity');
  await sleep(4000);
  cap('Starts in Free Finds', 'A Python backend runs right on the phone — no computer needed');
  const pid = adb('shell', 'pidof', 'com.pneooma.bandcampdigger').trim();
  spawnSync('adb', ['-s', D, 'forward', 'tcp:9877', `localabstract:webview_devtools_remote_${pid}`]);
  const tBoot = Date.now();
  for (let i = 0; i < 60; i++) { try { await connect(); break; } catch { await sleep(500); } }
  await waitCut(`typeof view!=='undefined'&&view.type==='freefinds'&&Q.list.length>5`, 60000);
  if (Date.now() - tBoot > 2500) cuts.push([tBoot + 900, Date.now() - 350]);
  await ev(STATE_SAVE); await ev('audio.volume=1');
  await sleep(2500);
  cap('Free Finds', 'Free downloads & name-your-price releases — never the same ones twice');
  swipeUp(700, 900); await sleep(1600); swipeUp(700, 900); await sleep(1600); swipeDown(1400, 900); await sleep(2000);

  cap('Pick several genres at once', 'Tap genres to mix them — the list refreshes');
  if (await ev('filtersHidden()')) { await tapEl(`document.getElementById('fltBtn')`); await sleep(1200); }
  for (const g of ['Deep House', 'Minimal']) {
    await tapEl(`[...document.querySelectorAll('.ffpacks button, #chips button')].find(b=>b.textContent.trim().startsWith(${JSON.stringify(g)}))`);
    await sleep(1400);
  }
  await waitCut(`view.type==='freefinds'&&Q.list.length>5&&!document.querySelector('#rows .skel')`, 40000);
  await sleep(2500);

  cap('Every release opens its tracklist', 'Full release name on top, every action as an icon');
  await tapEl(`${row(1)}.querySelector(':scope > .albdrop-btn')`);
  await waitCut(`(${row(1)})._drop&&(${row(1)})._drop.querySelector('.albdrop-tr, .albdrop-msg .retry')`, 45000);
  if (await ev(`!!((${row(1)})._drop&&(${row(1)})._drop.querySelector('.albdrop-msg .retry'))`)) {   // throttled: retry once
    await tapEl(`(${row(1)})._drop.querySelector('.albdrop-msg .retry')`);
    await waitCut(`(${row(1)})._drop&&(${row(1)})._drop.querySelector('.albdrop-tr')`, 45000); }
  await sleep(3000);
  cap('Tap a track to play', 'It plays the release, then carries on down the list');
  if (!(await tapEl(`(${row(1)})._drop&&(${row(1)})._drop.querySelector('.albdrop-tr')`))) await tapEl(`${row(1)}.querySelector('.artwrap')`);
  await waitCut('!audio.paused', 15000); await sleep(4000);
  await tapEl(`${row(1)}.querySelector(':scope > .albdrop-btn')`); await sleep(1500);

  cap('Waveform & playing row', 'Like and Not for me — right on the playing row');
  await sleep(5000);

  // something must be playing, with its row on screen
  if (!(await ev(`!audio.paused&&!!document.querySelector('.trow.playing')`))) { await tapEl(`${row(2)}.querySelector('.artwrap')`); await waitCut('!audio.paused&&!!document.querySelector(".trow.playing")', 30000); }
  await ev(`(()=>{ const r=document.querySelector('.trow.playing'); if(r)r.scrollIntoView({block:'center'}); return 1 })()`); await sleep(1200);
  cap('Not for me', 'Hides that artist everywhere and jumps to the next track');
  await tapEl(`document.querySelector('.trow.playing .acts>.dislk')`);
  await sleep(2600);
  cap('…with Undo', 'Changed your mind? One tap brings the artist back');
  await tapEl(`[...document.querySelectorAll('#toast button')].find(b=>/undo/i.test(b.textContent))`);
  await sleep(3000);

  // Download a free release: the row's ⋯ menu → Download
  cap('Download free music', 'Free & name-your-price releases download straight to your phone');
  const fi = await ev(`(()=>{ const rs=[...document.querySelectorAll('#rows .trow:not(.gone):not(.playing)')]; const i=rs.findIndex((r,k)=>k>=1&&r.getBoundingClientRect().top>200&&r.getBoundingClientRect().bottom<innerHeight-160); return i<0?2:i })()`);
  const frow = `[...document.querySelectorAll('#rows .trow:not(.gone):not(.playing)')][${fi}]`;
  await tapEl(`${frow}.querySelector('.acts>.morebtn')`); await sleep(1500);
  await tapEl(`[...(_menu||document).querySelectorAll('button')].find(b=>/^\\s*Download\\b/.test(b.textContent))`);
  await sleep(3500);
  cap('Add to cart', 'Tap the cart in the player — tap again to remove it');
  await tapEl(`document.getElementById('npBuy')`); await sleep(2500);
  if (await ev(`!!(typeof _menu!=='undefined'&&_menu)`)) {   // several carts: tick "Cart", then Done
    await tapEl(`[..._menu.querySelectorAll('button, label, [role=checkbox]')].find(x=>/^\\s*Cart\\b/.test(x.textContent))`); await sleep(900);
    await tapEl(`[..._menu.querySelectorAll('button')].find(x=>/^\\s*Done/.test(x.textContent))`); }
  await sleep(2500);

  cap('Multiple carts', '“Buy on Bandcamp” fills your real Bandcamp cart, ready to pay');
  await nav('navCart', `view.type==='cart'`); await sleep(4000);
  swipeUp(500, 900); await sleep(2500);

  cap('Icons explained', 'Tap ⓘ for what every icon does — or long-press any icon');
  await nav('navFreeFinds', `view.type==='freefinds'&&Q.list.length>3`); await sleep(1500);
  await tapEl(`document.getElementById('hdrInfo')`); await sleep(4500);
  key('BACK'); await sleep(1500);
  await tapEl(`document.getElementById('fltBtn')`, 0.5, 0.5); // second tap below is a long-press
  await sleep(800);
  const r = await ev(`(()=>{ const b=document.getElementById('heardBtn').getBoundingClientRect(); return [b.x+b.width/2,b.y+b.height/2] })()`);
  if (r) { const X = Math.round(r[0] * DPR), Y = Math.round(r[1] * DPR + OFF); swipe(X, Y, X, Y, 1200); }
  await sleep(2500);
}

async function segB() {
  await connect();
  cap('Search everything', 'Artists, tracks, albums, fans — and matching tags');
  await tapEl(`document.getElementById('q')`); await sleep(800);
  adb('shell', 'input', 'text', 'acid%shouse'); await sleep(600);
  key('66');
  await waitCut(`view.type==='textsearch'&&document.querySelectorAll('#rows .trow:not([style*="display: none"])').length>4`, 90000); await sleep(3000);
  swipeUp(800, 1000); await sleep(2200); swipeUp(800, 1000); await sleep(2200); swipeDown(1600, 900); await sleep(1500);

  cap('For You', 'Picks from collectors who share your taste — seeded by your likes & playlists');
  await nav('navForYou', `view.type==='smartfeed'&&document.querySelectorAll('#rows .trow').length>3`); await sleep(3500);
  cap('Every pick tells you why', '“Fans of … also bought this”, “Because you liked …”');
  swipeUp(700, 1000); await sleep(3000); swipeUp(700, 1000); await sleep(3000);

  cap('Following', 'New releases from the artists & labels you follow');
  await nav('navFollowing', `view.type==='following'&&document.querySelector('.fol-item')`); await sleep(3500);
  await tapEl(`[...document.querySelectorAll('.fol-item')].find(x=>x.querySelector('.fnewb'))||document.querySelector('.fol-item')`);
  await sleep(4000);
  cap('Browse their releases', 'Play one — its “New” label clears');
  await tapEl(`document.querySelector('.frel .frel-art')`);
  await waitCut('!audio.paused', 15000); await sleep(5000);

  cap('Paid release? Save an [LQ] preview', 'A 128 kbps copy to try in your sets — buy it when it clicks');
  await ev(`(()=>{ const r=document.querySelector('.trow.playing'); if(r)r.scrollIntoView({block:'center'}); return 1 })()`); await sleep(1000);
  await tapEl(`(document.querySelector('.trow.playing')||document.querySelector('.frel .trow')).querySelector('.acts>.morebtn')`); await sleep(1500);
  await tapEl(`[...(_menu||document).querySelectorAll('button')].find(b=>/^\\s*Download\\b/.test(b.textContent))`);
  await sleep(3000);
  cap('Downloads', 'Everything you saved, with progress — files land in your Music folder');
  await tapEl(`document.getElementById('dlBtn')`); await sleep(7000);
  await tapEl(`document.getElementById('dlBtn')`); await sleep(1500);

  cap('Full-screen player', 'Big artwork, waveform and every control');
  await tapEl(`document.getElementById('npArt')`); await sleep(5000);
  key('BACK'); await sleep(2000);
}

let cardBox = null, segCStart = 0, segCEnd = 0;
async function segC() {
  segCStart = Date.now();   // background playback + notification card (cropped in post)
  cap('Keeps playing in the background', 'A full media player in your notifications — with the waveform');
  key('HOME'); await sleep(1500);
  adb('shell', 'cmd', 'statusbar', 'expand-settings'); await sleep(2500);
  adb('shell', 'uiautomator', 'dump', '/sdcard/demo-ui.xml'); const xml = adb('shell', 'cat', '/sdcard/demo-ui.xml'); adb('shell', 'rm', '-f', '/sdcard/demo-ui.xml');
  const m = xml.match(/content-desc="(?:Pause|Play)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"/);
  if (m) { const cy = (+m[2] + +m[4]) / 2; cardBox = { y1: Math.max(0, Math.round(cy - 230)), y2: Math.round(cy + 230) }; }
  await sleep(4500);
  cap('Like & Not for me from the notification', 'Plus lock screen, headphones and car controls');
  await sleep(6000);
  adb('shell', 'cmd', 'statusbar', 'collapse'); segCEnd = Date.now(); await sleep(800);
}

async function segD() {
  await connect();
  cap('All your digging spots', 'Feeds, stations, likes, playlists, carts, downloads');
  adb('shell', 'am', 'start', '-n', 'com.pneooma.bandcampdigger/.MainActivity'); await sleep(2500);
  await tapEl(`document.getElementById('sideBtn')`); await sleep(5000);
  key('BACK'); await sleep(1500);
  cap('Bandcamp Digger', 'Find music you love — and support the artists who make it');
  await sleep(5000);
}

async function restore() {
  await connect();
  const r = await ev(`(async()=>{ const s=window.__demo||{}; const out={};
    try{ audio.pause(); }catch{}
    if(s.skim!=null&&SKIM.on!==s.skim){ toggleSkim(s.skim); } out.skim=SKIM.on===s.skim;
    if(s.filt!=null&&filtersHidden()!==s.filt){ toggleFilters(); } out.filt=filtersHidden()===s.filt;
    if(s.pack&&FF.pack!==s.pack){ FF.pack=s.pack; try{ lsSet('ff_pack',s.pack); }catch{} } out.pack=FF.pack===s.pack;
    // carts: remove anything the demo added
    if(s.carts){ const before=new Map(JSON.parse(s.carts)); for(const c of CARTS){ const had=new Set(before.get(c.id)||[]); const extra=(c.items||[]).map(i=>i.key).filter(k=>!had.has(k)); if(extra.length) await cartCall({action:'remove',cart:c.id,keys:extra}); } out.carts=JSON.stringify(CARTS.map(c=>[c.id,(c.items||[]).map(i=>i.key)]))===s.carts; }
    if(s.excl){ const before=JSON.parse(s.excl).map(e=>e.match); for(const e of EXCL.filter(e=>!before.includes(e.match))) await exclAction({action:'remove',value:e.match},'x'); out.excl=JSON.stringify(EXCL)===s.excl; }
    if(window.__demoFollows){ const keep=new Set(window.__demoFollows); const now=(await jget('/api/follows')).follows||[];
      for(const f of now){ const k=((f.artistUrl||f.artist||'')+'').trim().toLowerCase(); if(!keep.has(k)&&f.source==='download') await jpost('/api/follows',{action:'remove',key:k}); }
      FOLLOWS=(await jget('/api/follows')).follows; try{ syncFollowNav(); }catch{} out.follows=FOLLOWS.length===window.__demoFollows.length; }
    navTo(()=>openFreeFinds()); return out; })()`);
  console.log('restore:', JSON.stringify(r));
}


// ---------------------------------------------------------------- orchestrate
import { spawn } from 'node:child_process';
const prev = { stay: adb('shell', 'settings', 'get', 'global', 'stay_on_while_plugged_in').trim(), touches: adb('shell', 'settings', 'get', 'system', 'show_touches').trim(), zen: adb('shell', 'settings', 'get', 'global', 'zen_mode').trim() };
adb('shell', 'settings', 'put', 'system', 'show_touches', '1');
adb('shell', 'svc', 'power', 'stayon', 'true');
adb('shell', 'cmd', 'notification', 'set_dnd', 'priority');
let rec = null, t0 = Date.now(), err = null;
try {
  if (!DRY) {
    const f = OUTDIR + '/raw.mp4'; try { fs.unlinkSync(f); } catch {}
    rec = spawn('scrcpy', ['-s', D, '--no-window', '--no-control', '--record=' + f, '--audio-codec=aac', '--audio-bit-rate=256K',
      '--video-codec=h264', '--video-bit-rate=24M', '--max-fps=60', '--audio-source=output'], { stdio: 'ignore' });
    // recording has started once the file exists and grows
    let ok = false;
    for (let i = 0; i < 200 && !ok; i++) { await sleep(100); try { ok = fs.statSync(f).size > 0; } catch {} }
    if (!ok) throw new Error('scrcpy did not start recording');
    t0 = Date.now() - 300;
    await sleep(1500);
  }
  await segA(); await segB(); await segC(); await segD();
} catch (e) { err = e; console.log('!! demo error', e); }
finally {
  await sleep(1500);
  if (rec) { rec.kill('SIGINT'); await new Promise(r => { rec.on('exit', r); setTimeout(r, 15000); }); }
  try { await restore(); } catch (e) { console.log('!! restore error', e); }
  adb('shell', 'settings', 'put', 'system', 'show_touches', prev.touches === 'null' ? '0' : prev.touches);
  adb('shell', 'cmd', 'notification', 'set_dnd', prev.zen === '0' ? 'off' : 'priority');
  adb('shell', 'settings', 'put', 'global', 'stay_on_while_plugged_in', prev.stay === 'null' ? '0' : prev.stay);
}
const rel = x => x - t0;
fs.writeFileSync(OUTDIR + '/timeline.json', JSON.stringify({ cuts: cuts.map(([a, b]) => [rel(a), rel(b)]), cues: cues.map(c => ({ ...c, t: rel(c.t) })), taps: taps.map(t => ({ ...t, t: rel(t.t) })),
  cardBox, segC: [rel(segCStart), rel(segCEnd)], error: err && String(err) }, null, 1));
console.log('done', err ? 'WITH ERROR' : 'ok');
try { ws && ws.close(); } catch {}
process.exit(0);
