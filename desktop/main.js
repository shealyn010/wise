const { app, BrowserWindow, Menu, Tray, Notification, nativeImage, ipcMain, screen, shell, dialog, globalShortcut } = require('electron');
const { spawn } = require('node:child_process');
const path = require('node:path');
const fs = require('node:fs');
const net = require('node:net');
const { origin, setOrigin, local, external, snap, frameAllowed, grow, backendEnv } = require('./security.cjs');
const { iconBitmap, menuTemplate, LABELS } = require('./tray.cjs');
const root = path.resolve(__dirname, '..');
let backend, pet, full, tray, expanded = false, stopping = false;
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
let mode = 'small';
// Always move with setBounds and an explicit size. On Windows at 125% scaling every setPosition() on this
// transparent frameless window grows it by 1px (measured: 160x160 -> 220x220 after a 60-step drag), and the
// spirit, anchored bottom-right, drifts down-right with it.
function place(x, y) {
  const [w, h] = SIZES[mode];
  pet.setBounds({ x: Math.round(x), y: Math.round(y), width: w, height: h });
}
function resize(next) {
  const [w, h] = SIZES[next];
  const b = grow({ ...pet.getBounds(), width: SIZES[mode][0], height: SIZES[mode][1] }, w, h);
  const p = snap(b, screen.getDisplayMatching(b).workArea);
  mode = next;
  place(p.x, p.y);
}
function trusted(e) { return pet && !pet.isDestroyed() && e.sender === pet.webContents && e.senderFrame === pet.webContents.mainFrame && local(e.senderFrame.url); }
async function profile() {
  return fetch(`${origin()}/api/state`).then(r => r.json()).then(s => s.profile).catch(() => ({}));
}
// Keep the pet above everything, including other always-on-top windows.
function pinOnTop() { if (pet && !pet.isDestroyed()) { pet.setAlwaysOnTop(true, 'screen-saver'); pet.moveTop(); } }
function createPet() {
  expanded = false; mode = 'small';
  pet = new BrowserWindow({ width: 160, height: 160, transparent: true, frame: false, alwaysOnTop: true,
    skipTaskbar: true, resizable: false, hasShadow: false, focusable: true, show: false,
    webPreferences: { ...prefs, preload: path.join(__dirname, 'preload.js') } });
  guard(pet);
  pet.loadURL(`${origin()}/pet.html`);
  pet.once('ready-to-show', showPet);
  pet.on('show', pinOnTop);
  pet.on('blur', pinOnTop);  // another topmost window took focus: stay above it
  // Closing the pet (e.g. Alt+F4) only hides it: Wisp stays resident in the tray until you quit.
  pet.on('close', e => { if (!stopping) { e.preventDefault(); pet.hide(); } });
  return pet;
}
// The pet window, alive: recreated if it was ever destroyed (never touch a destroyed window).
function livePet() { return pet && !pet.isDestroyed() ? pet : createPet(); }
function showPet() { const w = livePet(); w.showInactive(); pinOnTop(); }
function togglePet() { if (stopping) return; const w = livePet(); if (w.isVisible()) w.hide(); else showPet(); }
// The to-do board: a small widget on the desktop (top-right by default). Not on top unless pinned, so it sits on
// the desktop behind your work; position, size, pin and visibility are remembered.
let board;
const boardFile = () => path.join(app.getPath('userData'), 'todo-board.json');
function boardState() {
  try { return JSON.parse(fs.readFileSync(boardFile(), 'utf8')); } catch { return {}; }
}
function saveBoard(change) {
  try { fs.writeFileSync(boardFile(), JSON.stringify({ ...boardState(), ...change })); } catch {}
}
function createBoard() {
  const s = boardState(), area = screen.getPrimaryDisplay().workArea;
  const width = 300, height = 420;
  const b = s.bounds && screen.getDisplayMatching(s.bounds) ? s.bounds : { x: area.x + area.width - width - 24, y: area.y + 24, width, height };
  board = new BrowserWindow({ ...b, minWidth: 240, minHeight: 200, frame: false, transparent: true, skipTaskbar: true,
    resizable: true, hasShadow: false, show: false, alwaysOnTop: !!s.pinned,
    webPreferences: { ...prefs, preload: path.join(__dirname, 'preload-todo.js') } });
  guard(board);
  board.loadURL(`${origin()}/todo.html`);
  board.once('ready-to-show', () => { board.showInactive(); board.webContents.send('todo-pinned', !!s.pinned); });
  const remember = () => { if (!board.isDestroyed()) saveBoard({ bounds: board.getBounds() }); };
  board.on('moved', remember); board.on('resized', remember);
  board.on('close', e => { if (!stopping) { e.preventDefault(); board.hide(); saveBoard({ hidden: true }); } });
  return board;
}
function liveBoard() { return board && !board.isDestroyed() ? board : createBoard(); }
function toggleBoard() {
  if (stopping) return;
  const w = liveBoard();
  if (w.isVisible()) { w.hide(); saveBoard({ hidden: true }); } else { w.showInactive(); saveBoard({ hidden: false }); }
}
function boardTrusted(e) { return board && !board.isDestroyed() && e.sender === board.webContents && e.senderFrame === board.webContents.mainFrame && local(e.senderFrame.url); }
function loginItem(on) {
  // Dev build: start this Electron with the desktop folder as the app (a packaged build needs no args).
  const opts = app.isPackaged ? {} : { path: process.execPath, args: [app.getAppPath()] };
  if (on === undefined) return app.getLoginItemSettings(opts).openAtLogin;
  app.setLoginItemSettings({ ...opts, openAtLogin: on });
}
async function buildMenu() {
  const p = await profile();
  const template = menuTemplate({ language: p.language === 'zh' ? 'zh' : 'en', paused: p.proactivity === 'off',
                                  petVisible: livePet().isVisible(), boardVisible: !!(board && !board.isDestroyed() && board.isVisible()),
                                  openAtLogin: loginItem() });
  const run = {
    open: () => openFull(), goals: () => openFull('#/goals'), soul: () => openFull('#/soul'), memory: () => openFull('#/memory'),
    'toggle-pet': togglePet,
    'toggle-board': toggleBoard,
    pause: () => fetch(`${origin()}/api/profile`, { method: 'PUT', headers: { 'Content-Type': 'application/json', 'X-Wisp': '1' },
      body: JSON.stringify({ proactivity: p.proactivity === 'off' ? 'normal' : 'off' }) }).catch(() => {}),
    login: () => loginItem(!loginItem()),
    'stop-computer': stopComputer,
    quit: () => app.quit(),
  };
  return Menu.buildFromTemplate(template.map(({ act, ...item }) => (act ? { ...item, click: run[act] } : item)));
}
// Emergency stop for computer control: Sentinel then denies every mouse/keyboard action until resumed in Settings.
async function stopComputer() {
  let ok = false;
  try {
    const r = await fetch(`${origin()}/api/computer/stop`, { method: 'POST', headers: { 'X-Wisp': '1' }, signal: AbortSignal.timeout(3000) });
    ok = r.ok;
  } catch {}
  const p = ok ? await profile() : {};
  const t = LABELS[p.language === 'zh' ? 'zh' : (ok ? 'en' : 'zh')];
  if (Notification.isSupported()) new Notification({ title: 'Wisp', body: ok ? t.computerStopped : t.computerStopFailed }).show();
}
async function refreshTray() {
  const p = await profile();
  if (!tray || tray.isDestroyed()) return;
  tray.setImage(nativeImage.createFromBitmap(iconBitmap(p.color), { width: 32, height: 32 }).resize({ width: 16, height: 16 }));
  tray.setToolTip((LABELS[p.language] || LABELS.en).tip);
}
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
const primary = app.requestSingleInstanceLock();
if (!primary) app.quit();
// Starting Wisp again just brings the resident pet back.
app.on('second-instance', () => { if (!stopping && pet) showPet(); });  // pet exists only once the backend is up
if (primary) app.whenReady().then(async () => {
  await ready();
  createPet();
  if (!boardState().hidden) createBoard();  // shown on start unless you hid it last time
  ipcMain.on('todo-window', (e, action) => {
    if (!boardTrusted(e)) return;
    if (action === 'pin' || action === 'unpin') {
      const on = action === 'pin';
      board.setAlwaysOnTop(on); saveBoard({ pinned: on }); board.webContents.send('todo-pinned', on);
    } else if (action === 'hide') { board.hide(); saveBoard({ hidden: true }); }
    else if (action === 'open') openFull();
  });
  // The pet lives in the system tray, not on the taskbar.
  tray = new Tray(nativeImage.createFromBitmap(iconBitmap(), { width: 32, height: 32 }).resize({ width: 16, height: 16 }));
  tray.setToolTip('Wisp');
  tray.on('click', togglePet);
  tray.on('right-click', async () => { if (stopping) return; const menu = await buildMenu(); if (!tray.isDestroyed()) tray.popUpContextMenu(menu); });
  refreshTray();
  globalShortcut.register('Control+Alt+End', () => { stopComputer(); });  // false if another app owns it: tray still works
  // Drag from the real cursor position: window = start window + (cursor - start cursor). Summing per-event
  // deltas drifted toward the bottom-right on scaled displays (rounding on every move).
  let dragFrom = null;
  // New-mail notice while the pet is hidden: a Windows notification (plain text only); clicking shows the pet.
  ipcMain.on('pet-notify', (e, text) => {
    if (!trusted(e) || typeof text !== 'string' || pet.isVisible() || !Notification.isSupported()) return;
    const n = new Notification({ title: 'Wisp', body: text.slice(0, 200), silent: false });
    n.on('click', showPet);
    n.show();
  });
  ipcMain.on('pet-menu', async (e, action) => {
    if (!trusted(e)) return;
    if (action === 'drag-start') { dragFrom = { cursor: screen.getCursorScreenPoint(), win: pet.getPosition() }; return; }
    if (action === 'drag-move' && dragFrom) {
      const c = screen.getCursorScreenPoint();
      place(dragFrom.win[0] + c.x - dragFrom.cursor.x, dragFrom.win[1] + c.y - dragFrom.cursor.y);
      return;
    }
    if (action === 'snap') {
      dragFrom = null;
      const b = { ...pet.getBounds(), width: SIZES[mode][0], height: SIZES[mode][1] };
      const p = snap(b, screen.getDisplayMatching(b).workArea);
      place(p.x, p.y);
      return;
    }
    if (action === 'chat') { expanded = !expanded; resize(expanded ? 'chat' : 'small'); return; }
    if (action === 'bubble') { if (!expanded) resize('bubble'); return; }
    if (action === 'unbubble') { if (!expanded) resize('small'); return; }
    if (action !== 'menu') return;
    const menu = await buildMenu();
    if (trusted(e)) menu.popup({ window: pet });
  });
}).catch(e => { dialog.showErrorBox('Wisp could not start', e.message); app.quit(); });
app.on('window-all-closed', () => { /* resident in the tray; quit from the tray or pet menu */ });
app.on('will-quit', () => globalShortcut.unregisterAll());
app.on('before-quit', e => {
  if (stopping) return;
  e.preventDefault(); stopping = true;
  if (tray && !tray.isDestroyed()) tray.destroy();  // no clicks on a half-closed app
  stopBackend().finally(() => app.quit());
});
