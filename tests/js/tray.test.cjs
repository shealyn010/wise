const test = require('node:test');
const assert = require('node:assert');
const { iconBitmap, menuTemplate } = require('../../desktop/tray.cjs');

const px = (buf, x, y, size = 32) => { const i = (y * size + x) * 4; return [buf[i + 2], buf[i + 1], buf[i], buf[i + 3]]; };  // RGBA

test('tray icon is the spirit in the profile colour', () => {
  const buf = iconBitmap('#7c5cff');
  assert.equal(buf.length, 32 * 32 * 4);
  assert.deepEqual(px(buf, 0, 0), [0, 0, 0, 0]);            // transparent corner
  assert.deepEqual(px(buf, 16, 26), [0x7c, 0x5c, 0xff, 255]); // body
  assert.deepEqual(px(buf, 12, 18), [255, 255, 255, 255]);    // eye
  assert.deepEqual(px(iconBitmap('#12ab34'), 16, 26), [0x12, 0xab, 0x34, 255]);
  assert.deepEqual(px(iconBitmap('not a colour'), 16, 26), [0x7c, 0x5c, 0xff, 255]);
});

test('menu follows language and current state', () => {
  const en = menuTemplate({ language: 'en', paused: true, petVisible: true, openAtLogin: false });
  assert.deepEqual(en.filter(i => i.act).map(i => i.act), ['open', 'goals', 'soul', 'memory', 'toggle-pet', 'toggle-board', 'pause', 'login', 'stop-computer', 'quit']);
  assert.equal(en.find(i => i.act === 'stop-computer').label, 'Stop computer control (Ctrl+Alt+End)');
  assert.equal(en.find(i => i.act === 'toggle-pet').label, 'Hide pet');
  assert.equal(en.find(i => i.act === 'pause').checked, true);
  assert.equal(en.find(i => i.act === 'login').checked, false);
  const zh = menuTemplate({ language: 'zh', petVisible: false, openAtLogin: true });
  assert.equal(zh.find(i => i.act === 'toggle-pet').label, '显示桌宠');
  assert.equal(zh.find(i => i.act === 'toggle-board').label, '显示待办挂件');
  assert.equal(zh.find(i => i.act === 'login').label, '开机启动');
  assert.equal(zh.find(i => i.act === 'memory').label, '记忆');
  assert.equal(zh.find(i => i.act === 'stop-computer').label, '停止操作电脑（Ctrl+Alt+End）');
  assert.equal(zh.find(i => i.act === 'login').checked, true);
  assert.equal(menuTemplate({ language: 'fr' })[0].label, 'Open Wisp');
});

test('the emergency stop has its notification text in both languages', () => {
  const { LABELS } = require('../../desktop/tray.cjs');
  assert.equal(LABELS.zh.computerStopped, '已停止操作电脑');
  assert.ok(LABELS.en.computerStopped && LABELS.en.computerStopFailed && LABELS.zh.computerStopFailed);
});
