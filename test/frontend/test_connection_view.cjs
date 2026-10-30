/* 连接视图：内核状态、v3 设备列表、配对表单、一次性凭据与撤销。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.attributes = {}; this.events = {};
    this.style = {}; this.dataset = {}; this.className = ''; this.textContent = ''; this.value = '';
  }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { const at = this.children.indexOf(child); if (at >= 0) this.children.splice(at, 1); return child; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key]; }
  addEventListener(name, handler) { this.events[name] = handler; }
  get firstChild() { return this.children[0]; }
}

function loadConnectionView(data) {
  const posts = [];
  const gets = [];
  const toasts = [];
  const holder = new Element();
  const document = { createElement: tag => new Element(tag), createTextNode: t => ({ textContent: t }) };
  const window = {};
  const sandbox = { window, document, setTimeout, clearTimeout };
  vm.createContext(sandbox);
  for (const file of ['ui.js', 'views/connection.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../pages/diary', file), 'utf8'), sandbox);
  }
  const ctx = {
    UI: window.UI,
    toast: (msg, isErr) => toasts.push([String(msg), !!isErr]),
    apiGet: async key => { gets.push(key); return data; },
    apiPost: async (key, body) => { posts.push([key, body]); return { ok: true, credential: 'denia3.test-credential-value' }; },
  };
  const view = window.createConnectionView(ctx);
  view.mount(holder);
  return { view, holder, posts, toasts };
}

function findButtons(node) {
  let found = [];
  if (node.tagName === 'button') found.push(node);
  (node.children || []).forEach(child => { found = found.concat(findButtons(child)); });
  return found;
}

function textOf(node) {
  let out = node.textContent || '';
  (node.children || []).forEach(child => { out += textOf(child); });
  return out;
}

const payload = () => ({
  ok: true,
  scope_id: 'personal',
  agent_id: 'yaya',
  listener: { running: true, host: '127.0.0.1', port: 6196, configured_host: '127.0.0.1', configured_port: 6196, error: '' },
  kernel: { state: 'ready', reason: '' },
  characters: [{ character_id: 'char_a', display_name: '达妮娅', enabled: true }],
  characters_error: '',
  subjects: ['10001'],
  devices: [{ device_id: 'dv3_' + '0'.repeat(32), name: '书桌电脑', character_id: 'char_a', subject_id: '10001', permissions: ['chat:write', 'turn:read', 'state:read'] }],
  protocol_version: 3,
});

test('ready kernel shows listener and device list with revoke', async () => {
  const f = loadConnectionView(payload());
  await f.view.refresh();
  const text = textOf(f.holder);
  assert.ok(text.includes('就绪'), 'kernel state shown');
  assert.ok(text.includes('v3'), 'protocol mentioned');
  assert.ok(text.includes('书桌电脑'), 'device listed');
  assert.ok(!text.includes('v1/v2 设备'), 'no legacy protocol entry');
  const revoke = findButtons(f.holder).find(btn => btn.textContent === '撤销');
  assert.ok(revoke, 'revoke button rendered');
  await revoke.events.click();
  const call = f.posts.find(([key]) => key === 'petV3DeviceRevoke');
  assert.equal(call[1].device_id, 'dv3_' + '0'.repeat(32));
});

test('pairing issues a one-time credential and shows it once', async () => {
  const f = loadConnectionView(payload());
  await f.view.refresh();
  const issue = findButtons(f.holder).find(btn => btn.textContent === '签发凭据');
  assert.ok(issue, 'issue button rendered');
  await issue.events.click();
  const call = f.posts.find(([key]) => key === 'petV3DeviceIssue');
  assert.deepEqual(Object.keys(call[1]).sort(), ['character_id', 'name', 'subject_id'],
    'client sends only name/character/subject — scope and permissions are server-side');
  const text = textOf(f.holder);
  assert.ok(text.includes('denia3.test-credential-value'), 'credential shown after issue');
});

test('unready kernel blocks pairing but keeps devices visible', async () => {
  const data = payload();
  data.kernel = { state: 'unavailable', reason: '内核模块缺失' };
  const f = loadConnectionView(data);
  await f.view.refresh();
  const text = textOf(f.holder);
  assert.ok(text.includes('内核模块缺失'), 'reason visible');
  assert.ok(text.includes('内核未就绪，不能配对新设备'), 'pairing blocked');
  assert.ok(text.includes('书桌电脑'), 'existing devices still listed');
  assert.ok(!findButtons(f.holder).find(btn => btn.textContent === '签发凭据'), 'no issue button');
});
