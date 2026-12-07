/**
 * Durable retry queue for inbound WhatsApp messages.
 *
 * The bridge used to make ONE attempt to forward a candidate's message to the
 * server and drop it on any failure — so a reply that arrived while the server
 * was restarting was lost for good. Messages now wait on disk and are retried
 * until the server accepts them. The server de-duplicates by message_id, so
 * delivering the same message twice is harmless.
 *
 * No WhatsApp or network code lives here: `post` is injected, which is what
 * makes this testable without a live session (see inbound_queue.test.js).
 */
const fs = require('fs');

// Statuses worth retrying even though they are 4xx: a wrong/missing bridge key
// (fix the config, the message is still good), timeouts and rate limits.
const RETRYABLE_4XX = new Set([401, 403, 408, 429]);

function isPermanentRejection(err) {
  const status = err && err.response && err.response.status;
  return Boolean(status) && status >= 400 && status < 500 && !RETRYABLE_4XX.has(status);
}

function createInboundQueue({
  file,
  post,
  log = console,
  maxAgeMs = 24 * 60 * 60 * 1000,
  maxItems = 500,
  now = Date.now,
}) {
  let items = [];
  let flushing = false;

  try {
    const loaded = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (Array.isArray(loaded)) items = loaded.filter((it) => it && it.payload);
    if (items.length) log.log(`[INBOUND-Q] loaded ${items.length} undelivered message(s) from disk`);
  } catch (e) { items = []; }

  function save() {
    try { fs.writeFileSync(file, JSON.stringify(items)); }
    catch (e) { log.error('[INBOUND-Q] could not persist backlog:', e.message); }
  }

  function enqueue(payload) {
    items.push({ payload, queuedAt: now() });
    while (items.length > maxItems) {
      const dropped = items.shift();
      log.error(`[INBOUND-Q] backlog full — dropped oldest message ${dropped.payload.message_id || ''}`);
    }
    save();
  }

  // Deliver waiting messages oldest-first. Stops at the first retryable failure
  // so order is preserved. Returns true when the backlog is empty.
  async function flush() {
    if (flushing) return false;
    flushing = true;
    try {
      while (items.length) {
        const head = items[0];
        if (now() - head.queuedAt > maxAgeMs) {
          items.shift();
          save();
          log.error(`[INBOUND-Q] dropped stale message ${head.payload.message_id || ''} (waited too long)`);
          continue;
        }
        try {
          await post(head.payload);
        } catch (err) {
          if (!isPermanentRejection(err)) {
            log.error(`[INBOUND-Q] forward failed (${items.length} waiting, will retry):`, err.message);
            return false;
          }
          log.error(`[INBOUND-Q] server rejected message ${head.payload.message_id || ''} — dropped:`, err.message);
        }
        items.shift();
        save();
      }
      return true;
    } finally {
      flushing = false;
    }
  }

  // Always goes through the queue so a new message can never overtake older
  // ones that are still waiting.
  async function submit(payload) {
    enqueue(payload);
    return flush();
  }

  return { submit, flush, size: () => items.length };
}

module.exports = { createInboundQueue, isPermanentRejection };
