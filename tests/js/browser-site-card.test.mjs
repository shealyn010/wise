import test from 'node:test';
import assert from 'node:assert/strict';
import { openBrowserSite } from '../../web/browser-site-card.js';

test('a needs_user card opens the existing site login without adding it again', async () => {
  const calls = [];
  const site = { id: 7, domain: 'zhipin.com', state: 'needs_user' };
  await openBrowserSite('zhipin.com', async () => ({ sites: [site] }), async (...args) => calls.push(args));
  assert.deepEqual(calls, [['/api/browser/sites/7/window']]);
});

test('only the user click adds a missing site before opening its login window', async () => {
  const calls = [];
  const post = async (...args) => { calls.push(args); return { id: 8 }; };
  await openBrowserSite('zhaopin.com', async () => ({ sites: [] }), post);
  assert.deepEqual(calls, [['/api/browser/sites', { domain: 'zhaopin.com' }], ['/api/browser/sites/8/window']]);
});

test('an old subdomain card reuses the merged root site', async () => {
  const calls = [];
  await openBrowserSite('sou.zhaopin.com', async () => ({ sites: [{ id: 3, domain: 'zhaopin.com' }] }),
    async (...args) => calls.push(args));
  assert.deepEqual(calls, [['/api/browser/sites/3/window']]);
});
