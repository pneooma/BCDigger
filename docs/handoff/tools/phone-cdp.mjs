// usage: node phone-cdp.mjs '<js expression>'   (adb forward tcp:9877 -> phone WebView devtools)
import fs from 'node:fs'; const a2 = process.argv[2]; const expr = a2.startsWith('@') ? fs.readFileSync(a2.slice(1),'utf8') : a2;
const list = await (await fetch('http://127.0.0.1:9877/json')).json();
const page = list.find(p => p.type === 'page' && /127\.0\.0\.1:\d+/.test(p.url)) || list[0];
const ws = new WebSocket(page.webSocketDebuggerUrl);
await new Promise(r => ws.onopen = r);
let id = 0; const pend = new Map();
ws.onmessage = m => { const d = JSON.parse(m.data); if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); } };
const send = (method, params = {}) => new Promise(r => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true, userGesture: true });
console.log(JSON.stringify(r.result?.result?.value ?? r.result?.exceptionDetails ?? r, null, 1));
ws.close();
