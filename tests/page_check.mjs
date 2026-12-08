// Controllo delle pagine prima di pubblicare: le apre in un Chrome senza finestra, con un finto server,
// e si ferma se c'è un errore JavaScript, se la nebulosa non è al centro o se il disegno è stirato.
// Uso: node tests/page_check.mjs   (esce con 1 se qualcosa non va)
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { mkdtempSync, readFileSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const UI = process.env.UI_DIR || join(dirname(fileURLToPath(import.meta.url)), '..', 'jarvis', 'ui');
const CHROME = process.env.CHROME || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
if (!existsSync(CHROME)) { console.log('controllo pagine saltato: Chrome non trovato'); process.exit(0); }

// Finto Jarvis: le pagine vere, risposte vuote a tutto il resto, un flusso di eventi che resta aperto.
const server = createServer((req, res) => {
  const path = new URL(req.url, 'http://x').pathname;
  if (path === '/v1/events') { res.writeHead(200, { 'Content-Type': 'text/event-stream' }); res.write('event: ui\ndata: {"sync":true}\n\n'); return; }
  if (path.startsWith('/v1/') || path === '/health') { res.writeHead(200, { 'Content-Type': 'application/json' }); return res.end('{}'); }
  const name = path === '/' || path === '/car' ? 'index.html' : path.slice(1) + (path.includes('.') ? '' : '.html');
  const file = join(UI, name);
  if (!file.startsWith(UI) || !existsSync(file)) { res.writeHead(404); return res.end(); }
  res.writeHead(200, { 'Content-Type': name.endsWith('.html') ? 'text/html; charset=utf-8' : 'application/octet-stream' });
  res.end(readFileSync(file));
});
await new Promise((ok) => server.listen(0, '127.0.0.1', ok));
const base = `http://127.0.0.1:${server.address().port}`;

const profile = mkdtempSync(join(tmpdir(), 'jarvis-check-'));
const chrome = spawn(CHROME, ['--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`, '--no-first-run', '--mute-audio', '--window-size=1280,800', 'about:blank'], { stdio: ['ignore', 'ignore', 'pipe'] });
const wsUrl = await new Promise((ok, no) => {
  let buf = '';
  chrome.stderr.on('data', (d) => { buf += d; const m = buf.match(/DevTools listening on (ws:\/\/\S+)/); if (m) ok(m[1]); });
  chrome.on('exit', () => no(new Error('Chrome non parte')));
  setTimeout(() => no(new Error('Chrome non risponde')), 20000);
});
const port = new URL(wsUrl).port;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function open(url, size) {
  const tab = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: 'PUT' })).json();
  const ws = new WebSocket(tab.webSocketDebuggerUrl);
  await new Promise((ok) => (ws.onopen = ok));
  let id = 0; const wait = new Map(), errors = [];
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && wait.has(d.id)) { wait.get(d.id)(d.result || {}); wait.delete(d.id); }
    if (d.method === 'Runtime.exceptionThrown') { const e = d.params.exceptionDetails; errors.push((e.exception?.description || e.text || 'errore').split('\n')[0] + ` (riga ${e.lineNumber + 1})`); }
    if (d.method === 'Runtime.consoleAPICalled' && d.params.type === 'error') errors.push('console: ' + d.params.args.map((a) => a.value ?? a.description ?? '').join(' ').slice(0, 200));
  };
  const send = (method, params = {}) => new Promise((ok) => { wait.set(++id, ok); ws.send(JSON.stringify({ id, method, params })); });
  await send('Runtime.enable');
  await send('Page.enable');
  if (size) await send('Emulation.setDeviceMetricsOverride', { width: size[0], height: size[1], deviceScaleFactor: size[2] || 1, mobile: !!size[3] });
  await send('Page.navigate', { url });
  await sleep(3500);
  const run = async (expression) => (await send('Runtime.evaluate', { expression, returnByValue: true })).result?.value;
  return { errors, run, close: async () => { ws.close(); await fetch(`http://127.0.0.1:${port}/json/close/${tab.id}`).catch(() => {}); } };
}

const NEBULA = `(() => {
  const j = window.jarvis, c = document.getElementById('c');
  if (!j || !c) return { missing: true };
  const d = Math.min(devicePixelRatio || 1, 2), box = c.getBoundingClientRect();
  const xs = j.P.map((p) => p.x).sort((a, b) => a - b), ys = j.P.map((p) => p.y).sort((a, b) => a - b), mid = Math.floor(xs.length / 2);
  return { w: innerWidth, h: innerHeight, cw: c.width, ch: c.height, bw: box.width, bh: box.height, left: box.left, top: box.top, d, x: xs[mid], y: ys[mid] };
})()`;

const pages = [
  ['pagina', '/', [1280, 800]],
  ['schermo a parete', '/?kiosk&room=Living%20Room', [1280, 800]],
  ['telefono', '/', [390, 844, 3, true]],
  ['auto', '/car', [1180, 820]],
  ['impostazioni', '/settings', null],
  ['automazioni', '/automations', null],
  ['skill', '/skills', null],
  ['compiti', '/tasks', null],
  ['browser', '/browser', null],
  ['da comprare', '/shopping', null],
  ['memoria', '/memory', null],
  ['mappa dei ricordi', '/map', null],
  ['diario', '/diary', null],
];
const bad = [];
for (const [label, path, size] of pages) {
  const page = await open(base + path, size);
  const fail = (why) => bad.push(`${label}: ${why}`);
  // gli avvisi di rete del finto server non contano: contano gli errori del codice
  // e nelle pagine di servizio nemmeno i dati vuoti del finto server (TypeError): lì si cercano gli errori che fermano la pagina
  for (const e of page.errors.filter((e) => !/Failed to load resource|net::ERR|NotAllowedError|AudioContext/.test(e) && (size || !/^TypeError/.test(e)))) fail(e);
  if (size && path !== '/settings') {
    const n = await page.run(NEBULA);
    if (!n || n.missing) fail('la pagina non è partita (manca Jarvis)');
    else {
      if (Math.abs(n.cw - n.w * n.d) > 2 || Math.abs(n.ch - n.h * n.d) > 2) fail(`disegno stirato: tela ${n.cw}×${n.ch}, finestra ${n.w}×${n.h} (×${n.d})`);
      if (Math.abs(n.bw - n.w) > 2 || Math.abs(n.bh - n.h) > 2 || Math.abs(n.left) > 1 || Math.abs(n.top) > 1) fail(`la tela non copre lo schermo: ${n.bw}×${n.bh} a ${n.left},${n.top}`);
      if (Math.abs(n.x - n.w / 2) > n.w * 0.12 || n.y < n.h * 0.28 || n.y > n.h * 0.6) fail(`nebulosa fuori centro: è a ${Math.round(n.x)},${Math.round(n.y)} su ${n.w}×${n.h}`);
    }
  }
  await page.close();
}

chrome.kill(); server.close();
await sleep(300);
try { rmSync(profile, { recursive: true, force: true }); } catch {}
if (bad.length) { console.log('PAGINE NON A POSTO:\n- ' + bad.join('\n- ')); process.exit(1); }
console.log(`pagine a posto (${pages.length} controllate)`);
process.exit(0);
