// Ponte WhatsApp in sola lettura per Jarvis.
// Si collega come dispositivo collegato e mette da parte il testo delle chat a due, perché Jarvis lo legga in casa.
// Tre regole, da non togliere:
//   1. mai «online», e collegato solo pochi minuti per notte: con il ponte sempre collegato WhatsApp smetteva di
//      mandare le notifiche al telefono, anche da «non disponibile». I messaggi arrivati nel frattempo li tiene da parte
//      WhatsApp e li consegna al collegamento successivo;
//   2. mai «letto»: non segna nulla come letto, le spunte e i contatori restano come sono;
//   3. mai scrivere: qui non c'è nessuna chiamata che manda un messaggio.
// Gruppi, stati, canali e liste broadcast non vengono nemmeno aperti. Foto, video e vocali non si scaricano.
import { createServer } from 'node:http';
import { appendFileSync, mkdirSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import makeWASocket, { Browsers, DisconnectReason, makeCacheableSignalKeyStore, useMultiFileAuthState } from '@whiskeysockets/baileys';
import pino from 'pino';

const DATA = process.env.WA_DATA || '/opt/jarvis/data/whatsapp';
const PORT = +(process.env.WA_PORT || 8766);
const AUTH = join(DATA, 'auth'), INBOX = join(DATA, 'inbox.jsonl');
mkdirSync(DATA, { recursive: true, mode: 0o700 });
const STAY = +(process.env.WA_STAY_MIN || 10) * 60000;  // quanto resta collegato ogni volta
const HOURS = (process.env.WA_HOURS || '2').split(',').map(Number);  // a che ora si collega (prima della lettura notturna)
const logger = pino({ level: process.env.WA_LOG || 'warn' });

let sock = null, phone = '', phoneAt = 0, retry = 0, timer = null, rest = null, resting = false;
let status = { state: 'unlinked', name: '', code: '', error: '', received: 0 };

function untilNext() {
  const now = new Date();
  return Math.min(...HOURS.map((h) => { const d = new Date(now); d.setHours(h, 0, 0, 0); if (d <= now) d.setDate(d.getDate() + 1); return d - now; }));
}
const direct = (jid) => typeof jid === 'string' && (jid.endsWith('@s.whatsapp.net') || jid.endsWith('@lid'));
const seconds = (t) => (t && typeof t === 'object' ? (t.toNumber ? t.toNumber() : t.low) : Number(t)) || 0;
const put = (row) => appendFileSync(INBOX, JSON.stringify(row) + '\n', { mode: 0o600 });

function text(message) {
  let m = message;
  for (let i = 0; m && i < 3; i++) m = m.ephemeralMessage?.message || m.viewOnceMessage?.message || m.viewOnceMessageV2?.message || m.documentWithCaptionMessage?.message || m;
  if (!m) return '';
  return (m.conversation || m.extendedTextMessage?.text || m.imageMessage?.caption || m.videoMessage?.caption || m.documentMessage?.caption || '').trim();
}

function keep(msg) {
  const chat = msg?.key?.remoteJid;
  if (!direct(chat) || !msg.key.id) return;
  const body = text(msg.message);
  if (!body) return;
  put({ t: 'msg', id: msg.key.id, chat, me: !!msg.key.fromMe, ts: seconds(msg.messageTimestamp), text: body.slice(0, 4000) });
  if (!msg.key.fromMe && msg.pushName) put({ t: 'name', chat, name: String(msg.pushName).slice(0, 80) });
  status.received++;
}

async function start() {
  clearTimeout(timer); clearTimeout(rest); resting = false;
  const { state, saveCreds } = await useMultiFileAuthState(AUTH);
  if (phone && Date.now() - phoneAt > 5 * 60000) phone = '';  // un collegamento chiesto e non finito scade
  if (!state.creds.registered && !phone) { status = { ...status, state: 'unlinked', code: '', name: '' }; return; }
  const s = sock = makeWASocket({
    auth: { creds: state.creds, keys: makeCacheableSignalKeyStore(state.keys, logger) },
    logger,
    browser: Browsers.macOS('Chrome'),
    markOnlineOnConnect: false,  // regola 1
    syncFullHistory: false,
    generateHighQualityLinkPreview: false,
    shouldIgnoreJid: (jid) => !direct(jid),
  });
  s.ev.on('creds.update', saveCreds);
  s.ev.on('connection.update', async (u) => {
    if (s !== sock) return;
    if (u.qr && phone && !s.authState.creds.registered && !status.code) {
      try {
        status = { ...status, state: 'pairing', code: await s.requestPairingCode(phone), error: '' };
      } catch (err) {
        status = { ...status, error: String(err?.message || err) };
      }
    }
    if (u.connection === 'open') {
      phone = ''; retry = 0;
      status = { ...status, state: 'open', code: '', error: '', name: s.user?.name || '' };
      s.sendPresenceUpdate('unavailable').catch(() => {});  // regola 1, detta anche a voce alta
      rest = setTimeout(() => { if (s === sock) { resting = true; s.end(undefined); } }, STAY);  // scaricate le chat, si stacca
    }
    if (u.connection === 'close') {
      const why = u.lastDisconnect?.error?.output?.statusCode;
      sock = null;
      if (why === DisconnectReason.loggedOut) {  // tolto dal telefono, o collegamento rifiutato
        rmSync(AUTH, { recursive: true, force: true });
        phone = '';
        status = { ...status, state: 'unlinked', code: '', name: '' };
        return;
      }
      if (resting && s.authState.creds.registered) {  // a riposo fino alla prossima notte: il telefono resta l'unico attivo
        resting = false;
        const wait = untilNext();
        status = { ...status, state: 'resting', code: '', next: Date.now() + wait };
        timer = setTimeout(() => start().catch(fail), wait);
        return;
      }
      status = { ...status, state: s.authState.creds.registered ? 'closed' : 'pairing', code: '' };
      timer = setTimeout(() => start().catch(fail), Math.min(60000, 2000 * 2 ** retry++));
    }
  });
  s.ev.on('messages.upsert', ({ messages }) => { for (const m of messages || []) keep(m); });
  s.ev.on('messaging-history.set', ({ messages, contacts }) => {
    for (const c of contacts || []) if (direct(c.id) && (c.name || c.notify)) put({ t: 'name', chat: c.id, name: String(c.name || c.notify).slice(0, 80) });
    for (const m of messages || []) keep(m);
  });
  s.ev.on('contacts.upsert', (list) => { for (const c of list || []) if (direct(c.id) && (c.name || c.notify)) put({ t: 'name', chat: c.id, name: String(c.name || c.notify).slice(0, 80) }); });
}
const fail = (err) => { status = { ...status, error: String(err?.message || err) }; logger.error(err); timer = setTimeout(() => start().catch(fail), 30000); };

// Comandi: solo da questa macchina (li dà Jarvis).
const body = (req) => new Promise((ok) => { let b = ''; req.on('data', (d) => { b += d; if (b.length > 2000) req.destroy(); }); req.on('end', () => { try { ok(JSON.parse(b || '{}')); } catch { ok({}); } }); });
createServer(async (req, res) => {
  const send = (code, data) => { res.writeHead(code, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(data)); };
  try {
    if (req.method === 'GET' && req.url === '/status') return send(200, status);
    if (req.method === 'POST' && req.url === '/pair') {
      const digits = String((await body(req)).phone || '').replace(/\D/g, '');
      if (digits.length < 8 || digits.length > 15) return send(400, { error: 'numero non valido: serve il prefisso internazionale, solo cifre' });
      if (status.state === 'open' || status.state === 'resting') return send(409, { error: 'già collegato' });
      phone = digits; phoneAt = Date.now(); retry = 0;
      status = { ...status, state: 'pairing', code: '', error: '' };
      try { sock?.end(undefined); } catch {}
      sock = null;
      rmSync(AUTH, { recursive: true, force: true });  // un collegamento lasciato a metà non si riusa
      start().catch(fail);
      return send(200, { ok: true });
    }
    if (req.method === 'POST' && req.url === '/unlink') {
      phone = '';
      clearTimeout(timer); clearTimeout(rest);
      try { await sock?.logout(); } catch {}
      sock = null;
      rmSync(AUTH, { recursive: true, force: true });
      status = { ...status, state: 'unlinked', code: '', name: '' };
      return send(200, { ok: true });
    }
    send(404, { error: 'non trovato' });
  } catch (err) {
    send(500, { error: String(err?.message || err) });
  }
}).listen(PORT, '127.0.0.1', () => start().catch(fail));
