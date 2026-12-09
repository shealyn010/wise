import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const source = readFileSync(new URL('../../web/app.js', import.meta.url), 'utf8');
const start = source.indexOf('async function viewChat()');
const view = source.slice(start, source.indexOf('\nfunction emptyChat()', start));

function fixture() {
  let finish; const response = new Promise(resolve => { finish = resolve; });
  const element = () => ({style:{},addEventListener(){},focus(){},scrollHeight:1});
  const input = element(), send = element(), form = element(), chat = {isConnected:true,addEventListener(){}};
  const stream = element(), others = {'#stop':element(),'#search':element(),'#attachments':element(),'#attach-input':element()};
  const root = {set innerHTML(html) {
    input.disabled = /<textarea[^>]*\bdisabled/.test(html);
    send.disabled = /<button[^>]*id="send"[^>]*\bdisabled/.test(html);
  }};
  const ctx = {S:{view:'chat',threadId:1,state:{threads:[{id:1,kind:'main'}]},profile:{name:'Wise'}},
    $: selector => ({'#view':root,'#view .chat':chat,'#input':input,'#send':send,'#composer':form,
      '#stream':chat.isConnected ? stream : null,...others}[selector]),
    GET:()=>response,esc:x=>x,emptyChat:()=>'',updateRunning(){},appendMessage(){},
    onStreamClick(){},POST(){},sendText(){},runSearch(){}};
  const render = runInNewContext(view+';viewChat', ctx);
  return {render,finish,input,send,form,chat};
}

test('composer blocks native submission until history and handlers are ready', async () => {
  const f = fixture(), rendering = f.render();
  assert(f.input.disabled && f.send.disabled);
  let prevented = false; f.form.onsubmit({preventDefault(){prevented=true;}});
  assert(prevented);
  f.finish([]); await rendering;
  assert(!f.input.disabled && !f.send.disabled);
});

test('a late chat response cannot overwrite another page or bind to its controls', async () => {
  const f = fixture(), rendering = f.render();
  f.chat.isConnected = false; f.finish([]);
  await rendering;
  assert(f.send.disabled);
});

function settingsFixture() {
  const pending = [];
  const ctx = {S:{view:'settings',profile:{}},painted:0,GET:()=>new Promise(resolve=>pending.push(resolve))};
  const begin = source.indexOf('async function viewSettings()');
  const prefix = source.slice(begin, source.indexOf('  $("#view").innerHTML =', begin));
  return {ctx,pending,render:runInNewContext(prefix+'painted++; };viewSettings',ctx)};
}

test('late settings requests cannot overwrite the chat after navigation', async () => {
  const f=settingsFixture(), rendering=f.render();
  f.ctx.S.view='chat'; f.pending.forEach(resolve=>resolve({})); await rendering;
  assert.equal(f.ctx.painted,0);
});

test('only the newest settings request can paint the page', async () => {
  const f=settingsFixture(), old=f.render(), current=f.render();
  f.pending.slice(3).forEach(resolve=>resolve({})); await current;
  f.pending.slice(0,3).forEach(resolve=>resolve({})); await old;
  assert.equal(f.ctx.painted,1);
});
