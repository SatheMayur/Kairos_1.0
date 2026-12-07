/**
 * K. Girdharlal International — WhatsApp Bridge (Baileys)
 *
 * Architecture (no public URL needed — works over port 443 only):
 *   OUTGOING: polls GET /api/v1/wa/poll every 3 s → sends via Baileys → POSTs ACK
 *   INCOMING: Baileys receives → POSTs to POST /api/v1/wa/inbound
 *
 * First-time setup:
 *   - Run: node bridge.js
 *   - A QR code appears in the terminal
 *   - On phone: WhatsApp → Settings → Linked Devices → Link a Device → scan QR
 *   - Session is saved to ./session/ and reconnects automatically on next run
 */

const {
  default: makeWASocket,
  useMultiFileAuthState,
  DisconnectReason,
  fetchLatestBaileysVersion,
  downloadMediaMessage,
} = require('@whiskeysockets/baileys');
const express = require('express');
const axios = require('axios');
const FormData = require('form-data');
const path = require('path');
const fs = require('fs');
const pino = require('pino');
const qrcode = require('qrcode-terminal');

const SESSION_DIR = path.join(__dirname, 'session');

function readEnvValue(name) {
  const envPath = path.join(__dirname, '..', '.env');
  if (!fs.existsSync(envPath)) return '';
  const lines = fs.readFileSync(envPath, 'utf8').split(/\r?\n/);
  const prefix = `${name}=`;
  const line = lines.find((item) => item.trim().startsWith(prefix));
  return line ? line.split('=').slice(1).join('=').trim().replace(/^['"]|['"]$/g, '') : '';
}

// Backend the bridge talks to. Defaults to the LOCAL app running on THIS PC
// (the one you start with run.bat). Override with BACKEND_URL / VERCEL_URL.
// We default to local because the old Vercel host is paused and returns 402.
const VERCEL = (process.env.BACKEND_URL || process.env.VERCEL_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
const BRIDGE_KEY = process.env.BRIDGE_API_KEY || readEnvValue('BRIDGE_API_SECRET');
if (!BRIDGE_KEY) {
  console.error('[CONFIG] Missing BRIDGE_API_KEY or parent .env BRIDGE_API_SECRET. Refusing to start.');
  process.exit(1);
}
const POLL_INTERVAL_MS = 3000;

// Self-update: pull the latest bridge from GitHub on every start, so fixes
// apply automatically and this file never has to be replaced by hand again.
const SELF_UPDATE_URL = 'https://raw.githubusercontent.com/Web-Portfolio1/Kairos.1.0/master/waha-bridge/bridge.js';
async function selfUpdate() {
  // DISABLED for local hosting. This used to pull bridge.js from GitHub on every
  // start — but the hosted copy points at the (now paused) Vercel server, which
  // would overwrite the local-app setting and bring back the 402 errors. We keep
  // THIS local file as the source of truth instead.
  console.log('[UPDATE] self-update disabled — using local bridge (talks to your PC).');
  return;
}

const headers = { 'x-bridge-key': BRIDGE_KEY, 'Content-Type': 'application/json' };

let sock = null;
let isConnected = false;
let pollTimer = null;
let qrCommandTimer = null;
let reconnectCount = 0;
let messagesSentToday = 0;
let waitingForQR = false;

const logger = pino({ level: 'silent' });

// Reset daily message counter at midnight
function scheduleDailyReset() {
  const now = new Date();
  const msUntilMidnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1) - now;
  setTimeout(() => {
    messagesSentToday = 0;
    console.log('[BRIDGE] Daily message counter reset');
    scheduleDailyReset();
  }, msUntilMidnight);
}
scheduleDailyReset();

// Heartbeat: log status every 60 seconds
setInterval(() => {
  console.log(`[BRIDGE] ✅ Running — ${messagesSentToday} messages sent today (reconnects: ${reconnectCount})`);
}, 60000);

// ── Memory sync: refresh the agent's memory tree every 20 minutes ───────────
// The bridge is the always-on machine, so it drives the 20-min sync (Vercel
// Hobby crons only run once/day). Side-effect-free on the server (sends nothing).
const MEMORY_SYNC_MS = 20 * 60 * 1000;
async function memorySync() {
  try {
    const { data } = await axios.post(`${VERCEL}/api/v1/memory/sync`, {}, { headers, timeout: 15000 });
    console.log(`[MEMORY] synced — replies:${data.new_replies} wa:${data.whatsapp_sent} email:${data.email_sent} interested:${data.interested_now}`);
  } catch (e) {
    console.log('[MEMORY] sync failed (will retry in 20 min):', e.message);
  }
}
setTimeout(memorySync, 30000);            // first sync 30s after start
setInterval(memorySync, MEMORY_SYNC_MS);  // then every 20 minutes

// ── Local health server (optional, port 3001) ──────────────────────────────
const app = express();
app.use(express.json());
app.get('/health', (_, res) => res.json({ connected: isConnected }));
app.get('/api/sessions/default', (_, res) => res.json({
  name: 'default',
  status: isConnected ? 'WORKING' : 'STARTING',
  engine: { state: isConnected ? 'CONNECTED' : 'CONNECTING' }
}));
app.listen(3001, () => console.log('[BRIDGE] Local health server on :3001'));

// ── Switch number (relink): log out current, clear session, show fresh QR ──
let relinking = false;
async function doRelink() {
  if (relinking) return;
  relinking = true;
  console.log('[RELINK] Switching WhatsApp number — logging out current device…');
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  try { if (sock) await sock.logout(); } catch (e) { console.error('[RELINK] logout:', e.message); }
  try {
    if (fs.existsSync(SESSION_DIR)) fs.rmSync(SESSION_DIR, { recursive: true, force: true });
  } catch (e) { console.error('[RELINK] clear session:', e.message); }
  isConnected = false;
  console.log('[RELINK] Cleared. Generating a new QR code to scan…');
  setTimeout(() => { relinking = false; connectToWhatsApp().catch(console.error); }, 1500);
}

// ── Phone number pairing (alternative to QR scan) ─────────────────────────
async function doPairWithPhone(phone) {
  if (!sock) { console.log('[PAIR] No socket — cannot pair'); return; }
  try {
    console.log(`[PAIR] Requesting pairing code for ${phone}…`);
    const code = await sock.requestPairingCode(phone);
    console.log(`[PAIR] ✅ Code: ${code} — enter this on your phone`);
    await axios.post(`${VERCEL}/api/v1/wa/pair-code`, { code }, { headers, timeout: 8000 });
  } catch (err) {
    console.error('[PAIR ERR]', err.message);
    await axios.post(`${VERCEL}/api/v1/wa/pair-code`, { error: err.message }, { headers, timeout: 8000 }).catch(() => {});
  }
}

// ── Check backend for one-shot commands (RELINK, PAIR) ────────────────────
async function checkCommand() {
  try {
    const { data } = await axios.get(`${VERCEL}/api/v1/wa/command`, { headers, timeout: 8000 });
    if (!data || !data.command) return;
    if (data.command === 'RELINK') await doRelink();
    if (data.command === 'PAIR' && data.phone) await doPairWithPhone(data.phone);
  } catch (err) {
    if (err.response?.status !== 401) console.error('[CMD ERR]', err.message);
  }
}

// ── Durable ACK backlog ─────────────────────────────────────────────────────
// A message that was SENT but whose ACK never reached the server used to be
// re-handed to us 3 minutes later and re-sent to the candidate (duplicate
// message). Send results are now persisted to disk until the server confirms
// the ACK — surviving crashes/restarts — and any queue id still in the backlog
// is never sent a second time, only re-ACKed. Lives OUTSIDE session/ so a
// number relink (which wipes session/) can't drop unacked send results.
const ACK_BACKLOG_FILE = path.join(__dirname, 'ack-backlog.json');
let ackBacklog = [];
try {
  ackBacklog = JSON.parse(fs.readFileSync(ACK_BACKLOG_FILE, 'utf8')) || [];
  if (ackBacklog.length) console.log(`[ACK] loaded ${ackBacklog.length} unacked result(s) from disk`);
} catch (e) { ackBacklog = []; }

function saveAckBacklog() {
  try { fs.writeFileSync(ACK_BACKLOG_FILE, JSON.stringify(ackBacklog)); }
  catch (e) { console.error('[ACK] could not persist backlog:', e.message); }
}

async function flushAcks() {
  if (!ackBacklog.length) return true;
  try {
    await axios.post(`${VERCEL}/api/v1/wa/ack`, { results: ackBacklog }, { headers, timeout: 8000 });
    console.log(`[ACK] flushed ${ackBacklog.length} result(s)`);
    ackBacklog = [];
    saveAckBacklog();
    return true;
  } catch (err) {
    console.error(`[ACK] flush failed (${ackBacklog.length} pending, will retry):`, err.message);
    return false;
  }
}

// ── Durable inbound backlog ─────────────────────────────────────────────────
// A candidate's message that could not be forwarded (server down, restarting,
// or answering 503) used to be dropped after one attempt. It now waits on disk
// and is retried every 15 s until the server takes it. The server de-duplicates
// by message_id, so a repeat delivery is harmless. Logic + tests live in
// inbound_queue.js / inbound_queue.test.js.
const { createInboundQueue } = require('./inbound_queue');
const inboundQueue = createInboundQueue({
  file: path.join(__dirname, 'inbound-backlog.json'),
  post: (payload) => axios.post(`${VERCEL}/api/v1/wa/inbound`, payload, { headers, timeout: 10000 }),
});
setInterval(() => { inboundQueue.flush().catch((e) => console.error('[INBOUND-Q]', e.message)); }, 15000);

// ── Poll Vercel for outgoing messages ─────────────────────────────────────
let polling = false;  // setInterval fires every 3 s regardless of how long the
                      // previous cycle took — overlapping cycles caused double polls
async function pollAndSend() {
  if (!isConnected || polling) return;
  polling = true;
  try {
    await checkCommand();
    if (relinking) return;

    // Unacked results from a previous cycle/crash go first. If the server
    // can't take them, do NOT fetch new work: sending while ACKs are stuck is
    // exactly how duplicates happen.
    if (!(await flushAcks())) return;

    const { data: messages } = await axios.get(`${VERCEL}/api/v1/wa/poll`, { headers, timeout: 8000 });
    if (!messages.length) return;

    for (const msg of messages) {
      // Already sent in an earlier cycle but the ACK didn't land? Never send
      // again — the existing backlog entry will re-ACK it.
      if (ackBacklog.some(r => r.id === msg.id)) {
        console.log(`[SEND] skip id=${msg.id} — already sent, ack pending`);
        continue;
      }
      try {
        // If the server gives us a full JID (e.g. a privacy "<id>@lid" from an
        // inbound reply), send to it AS-IS so the message actually reaches the
        // person. Otherwise build the JID from the phone digits.
        let jid;
        if ((msg.phone || '').includes('@')) {
          jid = msg.phone;
        } else {
          const phone = (msg.phone || '').replace(/\D/g, '');
          jid = phone.length === 10 ? `91${phone}@s.whatsapp.net` : `${phone}@s.whatsapp.net`;
        }
        const sent = await sock.sendMessage(jid, { text: msg.message });
        messagesSentToday++;
        console.log(`[SEND] → ${jid}: ${msg.message.substring(0, 50)}`);
        ackBacklog.push({ id: msg.id, status: 'sent', msg_id: sent?.key?.id });
      } catch (err) {
        console.error(`[SEND ERR] id=${msg.id}: ${err.message}`);
        ackBacklog.push({ id: msg.id, status: 'failed', error: err.message });
      }
      saveAckBacklog();   // persist after EVERY send — a crash mid-batch must not lose sent results
    }

    await flushAcks();
  } catch (err) {
    if (err.response?.status !== 401) {
      console.error('[POLL ERR]', err.message);
    }
  } finally {
    polling = false;
  }
}

// ── Baileys WhatsApp connection ────────────────────────────────────────────
async function connectToWhatsApp() {
  if (!fs.existsSync(SESSION_DIR)) fs.mkdirSync(SESSION_DIR, { recursive: true });

  const { state, saveCreds } = await useMultiFileAuthState(SESSION_DIR);
  const { version } = await fetchLatestBaileysVersion();

  sock = makeWASocket({
    version,
    logger,
    auth: state,
    printQRInTerminal: false,
    browser: ['K. Girdharlal HR', 'Chrome', '120.0'],
  });

  sock.ev.on('creds.update', saveCreds);

  sock.ev.on('connection.update', async ({ connection, lastDisconnect, qr }) => {
    if (qr) {
      waitingForQR = true;
      console.log('\n[WA] QR code ready — open your dashboard to scan:');
      console.log('     http://127.0.0.1:8000/ui/whatsapp');
      console.log('     (or use "Link with phone number" on the dashboard)\n');
      qrcode.generate(qr, { small: true });
      axios.post(`${VERCEL}/api/v1/wa/qr`, { qr }, { headers, timeout: 8000 })
        .then(() => console.log('[QR] Pushed to dashboard ✓'))
        .catch(e => console.error('[QR PUSH]', e.message));

      // Poll for PAIR command while waiting for QR scan
      if (!qrCommandTimer) {
        qrCommandTimer = setInterval(checkCommand, 3000);
      }
    }

    if (connection === 'open') {
      isConnected = true;
      waitingForQR = false;
      reconnectCount++;
      if (qrCommandTimer) { clearInterval(qrCommandTimer); qrCommandTimer = null; }
      console.log(`[WA] ✅ Connected to WhatsApp — starting poll loop (connection #${reconnectCount})`);
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(pollAndSend, POLL_INTERVAL_MS);

      // Notify backend: connected (clears QR from dashboard)
      axios.post(`${VERCEL}/api/v1/wa/qr`, { status: 'CONNECTED' }, { headers }).catch(() => {});

    } else if (connection === 'close') {
      isConnected = false;
      waitingForQR = false;
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      if (qrCommandTimer) { clearInterval(qrCommandTimer); qrCommandTimer = null; }
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const loggedOut = statusCode === DisconnectReason.loggedOut;
      console.log('[WA] Disconnected. Status:', statusCode, 'LoggedOut:', loggedOut);
      axios.post(`${VERCEL}/api/v1/wa/disconnect`, {}, { headers }).catch(() => {});
      if (loggedOut) {
        // Session expired or device unlinked — clear creds and reconnect for fresh QR
        console.log('[WA] Logged out — clearing session for fresh QR…');
        try { if (fs.existsSync(SESSION_DIR)) fs.rmSync(SESSION_DIR, { recursive: true, force: true }); } catch (e) {}
        setTimeout(() => connectToWhatsApp().catch(console.error), 3000);
      } else {
        console.log('[BRIDGE] Restarting in 5 seconds…');
        setTimeout(() => connectToWhatsApp().catch(console.error), 5000);
      }
    }
  });

  // ── Delivery/read receipts → backend ───────────────────────────────────
  // Baileys reports status per message: 3 = delivered to device, 4/5 = read.
  // Only REAL receipts are forwarded — the dashboard never fabricates ticks.
  sock.ev.on('messages.update', async (updates) => {
    const receipts = [];
    for (const u of updates) {
      if (!u.key?.fromMe || !u.key?.id) continue;
      const s = u.update?.status;
      if (s === 3) receipts.push({ msg_id: u.key.id, type: 'delivered' });
      else if (s === 4 || s === 5) receipts.push({ msg_id: u.key.id, type: 'read' });
    }
    if (!receipts.length) return;
    try {
      await axios.post(`${VERCEL}/api/v1/wa/receipt`, { receipts }, { headers, timeout: 8000 });
      console.log(`[RECEIPT] forwarded ${receipts.length} status update(s)`);
    } catch (err) {
      if (err.response?.status !== 401 && err.response?.status !== 404) {
        console.error('[RECEIPT ERR]', err.message);
      }
    }
  });

  // ── Inbound messages → Vercel ────────────────────────────────────────────
  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    if (type !== 'notify') return;
    for (const msg of messages) {
      if (msg.key.fromMe) continue;
      let from = msg.key.remoteJid;
      if (!from || from.endsWith('@g.us')) continue;

      // WhatsApp privacy "LID": incoming chats can report a privacy id
      // (<id>@lid) instead of the real phone number, which won't match the
      // candidate we sent TO. Resolve it back to the phone number when WhatsApp
      // provides it, so replies match the right candidate and we reply to the
      // real number. Falls back to the raw value if no mapping is available.
      const k = msg.key;
      const pn = k.remoteJidAlt || k.senderPn || k.participantPn || null;
      if (from.endsWith('@lid') && pn) {
        console.log(`[LID] resolved ${from} -> ${pn}`);
        from = pn;
      }

      const body = msg.message?.conversation || msg.message?.extendedTextMessage?.text || '';

      // ── CV / resume attachment → Resume Bank ──────────────────────────────
      // A document (PDF/DOC/DOCX/TXT) sent by a candidate is downloaded and
      // pushed to the Resume Bank, tagged with their phone number. Text messages
      // fall through to the normal reply handler below.
      const docMsg = msg.message?.documentMessage
                  || msg.message?.documentWithCaptionMessage?.message?.documentMessage;
      if (docMsg) {
        const fname = docMsg.fileName || 'cv';
        const mime = docMsg.mimetype || '';
        const looksLikeCv = /\.(pdf|docx?|txt)$/i.test(fname)
                          || /pdf|word|officedocument|msword|text\/plain/i.test(mime);
        if (looksLikeCv) {
          try {
            const buf = await downloadMediaMessage(
              msg, 'buffer', {}, { reuploadRequest: sock.updateMediaMessage }
            );
            const fd = new FormData();
            fd.append('file', buf, { filename: fname });
            fd.append('source', 'WHATSAPP');
            fd.append('from_contact', from);
            await axios.post(`${VERCEL}/api/v1/resumes/ingest`, fd, {
              headers: { ...fd.getHeaders(), 'x-bridge-key': BRIDGE_KEY }, timeout: 30000,
            });
            console.log(`[CV] ← ${from}: ${fname} → Resume Bank`);
          } catch (err) {
            console.error('[CV ERR]', err.message);
          }
          continue;  // handled as a CV; don't treat as a text reply
        }
      }

      if (!body) continue;

      console.log(`[RECV] ← ${from}: ${body.substring(0, 60)}`);

      // Queued on disk and retried until the server accepts it (never dropped
      // after a single failed attempt).
      try {
        await inboundQueue.submit({
          from, body, session: 'default',
          push_name: msg.pushName || null,
          raw_jid: msg.key.remoteJid,   // original (lid) for diagnostics
          message_id: msg.key.id || null,   // idempotency key — dedup re-deliveries
        });
      } catch (err) {
        console.error('[FORWARD ERR]', err.message);
      }
    }
  });
}

// ── Entry point ───────────────────────────────────────────────────────────
// Check for updates first, then connect. (selfUpdate exits if it installed a
// new version; start-whatsapp.bat relaunches with the new code.)
selfUpdate().then(() => connectToWhatsApp().catch(console.error));

process.on('unhandledRejection', err => console.error('[UNHANDLED]', err?.message));
process.on('uncaughtException', err => {
  console.error('[UNCAUGHT]', err?.message);
  console.log('[BRIDGE] Restarting in 5 seconds…');
  setTimeout(() => connectToWhatsApp().catch(console.error), 5000);
});
