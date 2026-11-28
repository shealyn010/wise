const { app, BrowserWindow, Menu, ipcMain, screen, shell, dialog } = require('electron');
const { spawn } = require('node:child_process');
const path = require('node:path');
const net = require('node:net');
const { backendEnv } = require('./security.cjs');
const { origin, setOrigin, local, external, snap, frameAllowed, grow } = require('./security.cjs');
const root = path.resolve(__dirname, '..');
let backend, pet, full, expanded = false, paused = false, stopping = false;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const prefs = { contextIsolation: true, nodeIntegration: false, sandbox: true };
function guard(win) {
  win.webContents.on('will-navigate', (e, url) => { if (!local(url)) e.preventDefault(); });
  win.webContents.on('will-redirect', (e, url) => { if (!local(url)) e.preventDefault(); });
  // Covers subframes too: an artifact iframe can't navigate itself to an outside URL to leak data.
  win.webContents.on('will-frame-navigate', (details) => { if (!frameAllowed(details.url)) details.preventDefault(); });
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (external(url)) shell.openExternal(url);
    return { action: 'deny' };
  });
  win.webContents.session.setPermissionRequestHandler((_wc, _permission, callback) => callback(false));
}
function openFull(route = '') {
  if (!full || full.isDestroyed()) {
    full = new BrowserWindow({ width: 1150, height: 820, webPreferences: prefs });
    guard(full);
  }
  full.loadURL(`${origin()}/${route}`); full.show();
}
const SIZES = { small: [160, 160], bubble: [300, 250], chat: [400, 570] };
function resize(mode) {
  const [w, h] = SIZES[mode];
  const b = grow(pet.getBounds(), w, h);
  const p = snap(b, screen.getDisplayMatching(b).workArea);
  pet.setBounds({ x: p.x, y: p.y, width: w, height: h });
}
function trusted(e) { return pet && e.sender === pet.webContents && e.senderFrame === pet.webContents.mainFrame && local(e.senderFrame.url); }
function freePort() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.unref();
    srv.on('error', reject);
    srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
  });
}
async function ready() {
  // Refuse to adopt an unrelated listener; only terminate the child we created.
  const port = Number(process.env.WISP_DESKTOP_PORT) || await freePort();
  setOrigin(port);
  // Never adopt a listener we didn't start (it could be anything).
  if (await new Promise(resolve => { const c = net.connect(port, '127.0.0.1', () => { c.destroy(); resolve(true); }); c.on('error', () => resolve(false)); }))
    throw new Error(`Port ${port} is already in use. Unset WISP_DESKTOP_PORT or pick another port.`);
  backend = spawn(path.join(root, '.venv', 'Scripts', 'python.exe'), ['-m', 'wisp', '--port', String(port)], {
    cwd: root, windowsHide: true, stdio: 'ignore', env: backendEnv(process.env)
  });
  let failed = false;
  backend.on('error', () => { failed = true; });
  backend.on('exit', () => { failed = true; if (pet && !stopping) app.quit(); });
  for (let i = 0; i < 120; i++) {
    if (failed) throw new Error('Python backend could not start. Check .venv and run python -m wisp manually for diagnostics.');
    try { const r = await fetch(`${origin()}/api/state`, { signal: AbortSignal.timeout(700) }); if (r.ok) return; } catch {}
    await sleep(250);
  }
  throw new Error('Python backend did not become ready within 30 seconds.');
}
async function stopBackend() {
  if (!backend || backend.exitCode !== null) return;
  const child = backend;
  const exited = new Promise(resolve => child.once('exit', resolve));
  child.kill();
  await Promise.race([exited, sleep(3000)]);
  if (child.exitCode === null) child.kill('SIGKILL');
}
if (!app.requestSingleInstanceLock()) app.quit();
else app.whenReady().then(async () => {
  await ready();
  pet = new BrowserWindow({ width: 160, height: 160, transparent: true, frame: false, alwaysOnTop: true,
    resizable: false, hasShadow: false, webPreferences: { ...prefs, preload: path.join(__dirname, 'preload.js') } });
  guard(pet);
  pet.loadURL(`${origin()}/pet.html`);
  ipcMain.on('pet-drag', (e, delta) => {
    if (!trusted(e) || !delta || !Number.isFinite(delta.x) || !Number.isFinite(delta.y)) return;
    const [x, y] = pet.getPosition(); pet.setPosition(x + Math.round(Math.max(-200, Math.min(200, delta.x))), y + Math.round(Math.max(-200, Math.min(200, delta.y))));
  });
  ipcMain.on('pet-menu', async (e, action) => {
    if (!trusted(e)) return;
    if (action === 'snap') { const b = pet.getBounds(); pet.setPosition(...Object.values(snap(b, screen.getDisplayMatching(b).workArea))); return; }
    if (action === 'chat') { expanded = !expanded; resize(expanded ? 'chat' : 'small'); return; }
    if (action === 'bubble') { if (!expanded) resize('bubble'); return; }
    if (action === 'unbubble') { if (!expanded) resize('small'); return; }
    if (action !== 'menu') return;
    const state = await fetch(`${origin()}/api/state`).then(r => r.json()).catch(() => null);
    paused = state?.profile?.proactivity === 'off';
    Menu.buildFromTemplate([
      { label: 'Open Wisp', click: () => openFull() }, { label: 'Goals', click: () => openFull('#/goals') },
      { label: 'Pause proactive', type: 'checkbox', checked: paused, click: async () => {
        await fetch(`${origin()}/api/profile`, { method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-Wisp': '1' }, body: JSON.stringify({ proactivity: paused ? 'normal' : 'off' }) }).catch(() => {});
      } }, { type: 'separator' }, { label: 'Quit', click: () => app.quit() }
    ]).popup({ window: pet });
  });
}).catch(e => { dialog.showErrorBox('Wisp could not start', e.message); app.quit(); });
app.on('window-all-closed', () => app.quit());
app.on('before-quit', e => {
  if (stopping) return;
  e.preventDefault(); stopping = true;
  stopBackend().finally(() => app.quit());
});
