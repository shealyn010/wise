// The desktop app's backend port. Kept stable across launches so the paired browser extension
// (which stores http://127.0.0.1:<port>) keeps working after a restart; a new port is picked only
// when the saved one is taken, and then the user re-pairs (extension/README.md says so).
const fs = require('node:fs');
const net = require('node:net');
const path = require('node:path');

function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
  });
}

function isFree(port) {
  return new Promise(resolve => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', () => resolve(false));
    srv.listen(port, '127.0.0.1', () => srv.close(() => resolve(true)));
  });
}

async function stablePort(file, free = isFree, pick = freePort) {
  let saved = 0;
  try { saved = Number(fs.readFileSync(file, 'utf8').trim()); } catch { /* first launch */ }
  if (Number.isInteger(saved) && saved >= 1024 && saved <= 65535 && await free(saved)) return saved;
  const port = await pick();
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, String(port));
  } catch { /* still usable this launch */ }
  return port;
}

module.exports = { freePort, isFree, stablePort };
