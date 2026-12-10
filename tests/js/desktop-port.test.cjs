const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { stablePort } = require('../../desktop/port.cjs');

test('the desktop port stays the same across launches so the paired extension keeps working', async () => {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'wisp-port-')), 'data', 'desktop-port');
  let picks = 0;
  const pick = async () => { picks += 1; return 50000 + picks; };
  const first = await stablePort(file, async () => true, pick);
  assert.strictEqual(first, 50001);
  assert.strictEqual(await stablePort(file, async () => true, pick), 50001);
  assert.strictEqual(picks, 1);
  // Saved port taken by something else: pick and remember a new one.
  assert.strictEqual(await stablePort(file, async () => false, pick), 50002);
  assert.strictEqual(fs.readFileSync(file, 'utf8'), '50002');
});

test('a corrupt saved port is ignored', async () => {
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'wisp-port-')), 'desktop-port');
  fs.writeFileSync(file, 'abc');
  assert.strictEqual(await stablePort(file, async () => true, async () => 41234), 41234);
});

test('isFree really checks the port', async () => {
  const net = require('node:net');
  const { isFree } = require('../../desktop/port.cjs');
  const srv = net.createServer();
  await new Promise(r => srv.listen(0, '127.0.0.1', r));
  const { port } = srv.address();
  assert.strictEqual(await isFree(port), false);
  await new Promise(r => srv.close(r));
  assert.strictEqual(await isFree(port), true);
});
