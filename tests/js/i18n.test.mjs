import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { translate, useDictionary } from '../../web/i18n.js';

useDictionary(JSON.parse(readFileSync(new URL('../../web/i18n/zh.json', import.meta.url), 'utf8')));

test('empty chat heading and suggested tasks are translated', () => {
  assert.equal(translate('Give Wise something to do'), '给 Wise 安排一件事');
  assert.equal(translate('Help me run a 10k by spring'), '帮我在春天前跑完 10 公里');
  assert.equal(translate('Remind me every 2 hours to drink water'), '每两小时提醒我喝水');
});

test('approval cards keep the text to type, control names and window names exactly as they are', () => {
  // "Settings" and "Click here" look like interface text; translating them would show something other than
  // what will really be typed or clicked.
  assert.equal(translate('Type “Settings” into the window “Settings”'), '在 窗口“Settings” 输入“Settings”');
  assert.equal(translate('Click “Click here” (Hyperlink) in “Settings”'), '点击 窗口“Settings”里的“Click here”（Hyperlink）');
  assert.equal(translate('Open the program “Settings”'), '打开程序“Settings”');
  assert.equal(translate('Press ctrl+s in the window “Stop now”'), '在 窗口“Stop now” 里按下 ctrl+s');
});

test('Enter and Tab presses stay visible in Chinese, and "$" in the text is not a replacement pattern', () => {
  assert.equal(translate('Type “好的⏎” into the window “微信” (⏎ presses Enter: 1)'),
    '在 窗口“微信” 输入“好的⏎”（⏎ 处按回车，共 1 次）');
  assert.equal(translate('Type “a$&b$1” into the window “x”'), '在 窗口“x” 输入“a$&b$1”');
});

test('a grant in Settings is translated four levels deep', () => {
  assert.equal(translate('Computer control: type “hi⇥there” into “名字” (Edit) in “表单” (⇥ presses Tab: 1)'),
    '操作电脑：在 窗口“表单”里的“名字”（Edit） 输入“hi⇥there”（⇥ 处按 Tab，共 1 次）');
});
