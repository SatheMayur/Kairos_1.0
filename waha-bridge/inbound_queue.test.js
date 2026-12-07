// Run with:  node --test waha-bridge/
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const { createInboundQueue } = require('./inbound_queue');

const quiet = { log() {}, error() {} };

function tempFile() {
  return path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'inbound-q-')), 'backlog.json');
}

function httpError(status) {
  const err = new Error(`HTTP ${status}`);
  err.response = { status };
  return err;
}

// A fake server: `down` makes every post fail the way a stopped server does.
function fakeServer() {
  const server = { down: false, failWith: null, received: [] };
  server.post = async (payload) => {
    if (server.down) throw new Error('connect ECONNREFUSED');
    if (server.failWith) throw httpError(server.failWith);
    server.received.push(payload.message_id);
  };
  return server;
}

test('a message is delivered straight away when the server is up', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  await q.submit({ message_id: 'A' });
  assert.deepEqual(server.received, ['A']);
  assert.equal(q.size(), 0);
});

test('a message that arrives while the server is down is kept and delivered later', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  server.down = true;
  await q.submit({ message_id: 'A' });
  assert.equal(q.size(), 1);

  server.down = false;
  await q.flush();
  assert.deepEqual(server.received, ['A']);
  assert.equal(q.size(), 0);
});

test('a 503 from the server is retried, not dropped', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  server.failWith = 503;
  await q.submit({ message_id: 'A' });
  assert.equal(q.size(), 1);
  server.failWith = null;
  await q.flush();
  assert.deepEqual(server.received, ['A']);
});

test('waiting messages survive a bridge restart', async () => {
  const file = tempFile();
  const server = fakeServer();
  server.down = true;
  await createInboundQueue({ file, post: server.post, log: quiet }).submit({ message_id: 'A' });

  server.down = false;
  const afterRestart = createInboundQueue({ file, post: server.post, log: quiet });
  assert.equal(afterRestart.size(), 1);
  await afterRestart.flush();
  assert.deepEqual(server.received, ['A']);
});

test('messages are delivered in the order they arrived', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  server.down = true;
  await q.submit({ message_id: 'A' });
  await q.submit({ message_id: 'B' });
  server.down = false;
  await q.submit({ message_id: 'C' });   // must not jump ahead of A and B
  assert.deepEqual(server.received, ['A', 'B', 'C']);
});

test('a message the server rejects outright is dropped so it cannot block the rest', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  server.failWith = 422;
  await q.submit({ message_id: 'BAD' });
  assert.equal(q.size(), 0);
  server.failWith = null;
  await q.submit({ message_id: 'B' });
  assert.deepEqual(server.received, ['B']);
});

test('a wrong bridge key (401) keeps the message until the key is fixed', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet });
  server.failWith = 401;
  await q.submit({ message_id: 'A' });
  assert.equal(q.size(), 1);
});

test('a message older than the age limit is dropped instead of being answered late', async () => {
  const server = fakeServer();
  let now = 1_000_000;
  const q = createInboundQueue({
    file: tempFile(), post: server.post, log: quiet, maxAgeMs: 60_000, now: () => now,
  });
  server.down = true;
  await q.submit({ message_id: 'OLD' });
  now += 61_000;
  server.down = false;
  await q.flush();
  assert.deepEqual(server.received, []);
  assert.equal(q.size(), 0);
});

test('the backlog never grows past its limit; the oldest message is dropped first', async () => {
  const server = fakeServer();
  const q = createInboundQueue({ file: tempFile(), post: server.post, log: quiet, maxItems: 2 });
  server.down = true;
  for (const id of ['A', 'B', 'C']) await q.submit({ message_id: id });
  assert.equal(q.size(), 2);
  server.down = false;
  await q.flush();
  assert.deepEqual(server.received, ['B', 'C']);
});

test('a damaged backlog file does not stop the bridge from starting', async () => {
  const file = tempFile();
  fs.writeFileSync(file, '{not json');
  const server = fakeServer();
  const q = createInboundQueue({ file, post: server.post, log: quiet });
  assert.equal(q.size(), 0);
  await q.submit({ message_id: 'A' });
  assert.deepEqual(server.received, ['A']);
});
