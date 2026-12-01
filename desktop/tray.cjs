// Tray icon and the menu shared by the tray and the pet's right-click. Pure functions, so they're testable.

// A 32x32 BGRA bitmap of the Wisp spirit in the given colour (no icon file to ship or keep in sync).
function iconBitmap(hex = '#7c5cff', size = 32) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex) || [null, '7c5cff'];
  const n = parseInt(m[1], 16);
  const [r, g, b] = [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  const buf = Buffer.alloc(size * size * 4);
  const s = size / 32;
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      const px = (x + 0.5) / s, py = (y + 0.5) / s;
      // Body: a circle with a little flame tip on top.
      const body = (px - 16) ** 2 + (py - 18.5) ** 2 <= 12 ** 2;
      const tip = py >= 3 && py < 9 && Math.abs(px - 17) <= (py - 3) * 0.9;
      const eye = (px - 12) ** 2 / 2.2 + (py - 18) ** 2 / 5 <= 1 || (px - 20) ** 2 / 2.2 + (py - 18) ** 2 / 5 <= 1;
      const i = (y * size + x) * 4;
      if (eye) { buf[i] = 255; buf[i + 1] = 255; buf[i + 2] = 255; buf[i + 3] = 255; }
      else if (body || tip) { buf[i] = b; buf[i + 1] = g; buf[i + 2] = r; buf[i + 3] = 255; }
    }
  }
  return buf;
}

const LABELS = {
  en: { soul: 'Soul (personality)', memory: 'Memory', open: 'Open Wisp', goals: 'Goals', pause: 'Pause proactive messages', show: 'Show pet', hide: 'Hide pet',
        showBoard: 'Show to-do board', hideBoard: 'Hide to-do board', login: 'Start with Windows', quit: 'Quit Wisp', tip: 'Wisp',
        stopComputer: 'Stop computer control (Ctrl+Alt+End)', computerStopped: 'Stopped controlling the computer',
        computerStopFailed: 'Could not reach Wisp to stop computer control' },
  zh: { soul: '灵魂（性格与指令）', memory: '记忆', open: '打开 Wisp', goals: '目标', pause: '暂停主动消息', show: '显示桌宠', hide: '隐藏桌宠',
        showBoard: '显示待办挂件', hideBoard: '隐藏待办挂件', login: '开机启动', quit: '退出 Wisp', tip: 'Wisp',
        stopComputer: '停止操作电脑（Ctrl+Alt+End）', computerStopped: '已停止操作电脑',
        computerStopFailed: '联系不上 Wisp，没能停止操作电脑' },
};

// Menu template (plain data). `act` names an action main.js carries out.
function menuTemplate({ language = 'en', paused = false, petVisible = true, boardVisible = false, openAtLogin = false } = {}) {
  const t = LABELS[language] || LABELS.en;
  return [
    { label: t.open, act: 'open' },
    { label: t.goals, act: 'goals' },
    { label: t.soul, act: 'soul' },
    { label: t.memory, act: 'memory' },
    { type: 'separator' },
    { label: petVisible ? t.hide : t.show, act: 'toggle-pet' },
    { label: boardVisible ? t.hideBoard : t.showBoard, act: 'toggle-board' },
    { label: t.pause, type: 'checkbox', checked: paused, act: 'pause' },
    { label: t.login, type: 'checkbox', checked: openAtLogin, act: 'login' },
    { type: 'separator' },
    { label: t.stopComputer, act: 'stop-computer' },
    { type: 'separator' },
    { label: t.quit, act: 'quit' },
  ];
}

module.exports = { iconBitmap, menuTemplate, LABELS };
