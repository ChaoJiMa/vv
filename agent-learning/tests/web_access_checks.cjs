/* 网页权限退场回归：执行实际app.js，用虚构DOM/HTTP验证各错误入口及在途响应竞争。 */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

class Element {
  constructor() { this.children = []; this.className = ''; this.value = ''; this.style = {}; this.dataset = {}; this.hidden = false; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute() {}
  addEventListener() {}
  querySelector(selector) {
    return this.children.find(node => node.className?.split(' ').includes(selector.slice(1))) || null;
  }
  get classList() { return {toggle() {}, add() {}, contains: () => false}; }
  remove() {}
}

const ready = () => ({ready: true, loading: false, is_demo: false, fatal: false, csrf: 'SYNTHETIC_CSRF',
  messages: [{role: 'user', text: '虚构旧消息'}, {role: 'assistant', text: '虚构旧回答'}],
  pending: null, contact: '虚构人工入口', requires_entry: false, can_reconnect: true});
const response = (status, data) => ({ok: status < 400, status, json: async () => {
  if (data === undefined) throw new SyntaxError('empty');
  return data;
}});
const settle = async () => { for (let i = 0; i < 12; i++) await Promise.resolve(); };

async function browser() {
  const elements = new Map();
  const context = vm.createContext({URL, URLSearchParams, Intl, Date, Error, JSON, console,
    window: {location: {href: 'http://127.0.0.1:8766/?conversation=SYNTHETIC_HANDLE', pathname: '/'}, setTimeout() {}},
    history: {replaceState() {}}, navigator: {},
    document: {hidden: false, getElementById(id) {
      if (!elements.has(id)) elements.set(id, new Element());
      return elements.get(id);
    }, createElement: () => new Element(), createTextNode: text => ({textContent: text}),
    querySelectorAll: () => [], addEventListener() {}},
    requestAnimationFrame: callback => callback(), setInterval: () => 1, clearInterval() {}, setTimeout() {},
    EventSource: class { static CLOSED = 2; close() {} addEventListener() {} },
    fetch: async () => response(200, ready())});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'web', 'app.js'), 'utf8'), context);
  await settle();
  return {context, elements, run: source => vm.runInContext(source, context)};
}

function assertCleared(page, expired = true) {
  assert.equal(page.run('view.state.ready'), false);
  assert.equal(page.run('view.state.messages.length'), 0);
  assert.equal(page.run('view.state.pending'), null);
  assert.equal(page.run('view.job'), null);
  assert.equal(page.elements.get('messages').children.length, 0);
  assert.equal(page.elements.get('send-button').disabled, true);
  assert.equal(page.elements.get('question').value, '');
  assert.equal(page.run('view.conversation'), expired ? '' : 'SYNTHETIC_HANDLE');
}

(async () => {
  let checks = 0;
  // 切回页面/刷新状态、发送及完成后同步均使用实际请求入口；非JSON拒绝也须清屏。
  for (const [operation, status, body] of [
    ['syncSession()', 403, {error: '已撤权'}],
    ['syncSession()', 503, undefined],
    ["send('虚构问题')", 401, {error: '已过期'}],
    ["finishJob({id: 'SYNTHETIC_JOB', status: 'complete'})", 403, {error: '已撤权'}],
  ]) {
    const page = await browser();
    page.run("view.job = 'SYNTHETIC_JOB'; document.getElementById('question').value = '待发送的虚构内容'");
    page.context.fetch = async () => response(status, body);
    await page.run(operation).catch(() => {});
    assertCleared(page, status !== 503);
    checks++;
  }
  // 退场之前已发出的成功HTTP响应不能重新填回历史或把发送按钮恢复。
  const raced = await browser();
  let release;
  raced.context.fetch = () => new Promise(resolve => { release = resolve; });
  const pending = raced.run('syncSession()');
  raced.run('stopForAccess({status: 403})');
  release(response(200, ready()));
  await assert.rejects(pending, error => error.accessStopped === true);
  assertCleared(raced);
  checks++;
  // 提交频率超额不冒充撤权，也不丢失合法历史；已有状态允许稍后重试。
  const limited = await browser();
  limited.context.fetch = async () => response(429, {error: '请求较频繁'});
  await limited.run("request('/api/messages', {method: 'POST', body: '{}'})").catch(() => {});
  assert.equal(limited.run('view.state.ready'), true);
  assert.equal(limited.run('view.state.messages.length'), 2);
  checks++;
  process.stdout.write(`网页权限退场检查 ${checks} 项通过\n`);
})().catch(error => { console.error(error); process.exitCode = 1; });
