/* 角色与记忆视图：内核未就绪明示原因；角色创建/编辑带 revision；记忆检索与归档恢复。 */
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
  replaceWith(node) { return node; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key]; }
  addEventListener(name, handler) { this.events[name] = handler; }
  get firstChild() { return this.children[0]; }
}

function loadRolesView({ roles = [], kernel = { state: 'ready', reason: '' }, memoryItems = [], access = null,
  defaultCharacterId = '', postResult = null } = {}) {
  const posts = [];
  const gets = [];
  const toasts = [];
  const holder = new Element();
  const document = { createElement: tag => new Element(tag), createTextNode: t => ({ textContent: t }) };
  const window = {};
  const sandbox = { window, document, setTimeout, clearTimeout };
  vm.createContext(sandbox);
  for (const file of ['ui.js', 'views/roles.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../../pages/diary', file), 'utf8'), sandbox);
  }
  const ctx = {
    UI: window.UI,
    who: () => '10001',
    toast: (msg, isErr) => toasts.push([String(msg), !!isErr]),
    apiGet: async (key, params) => {
      gets.push([key, params]);
      if (key === 'companionRoles') return { ok: true, roles, kernel, default_character_id: defaultCharacterId };
      if (key === 'companionAccess') {
        return access === null
          ? { ok: true, chat_roster_mode: 'unconfigured', chat_roster: [], intimate: [] }
          : { ok: true, ...access };
      }
      return { ok: true, memories: memoryItems };
    },
    apiPost: async (key, body) => {
      posts.push([key, body]);
      if (postResult && postResult.key === key) return { ok: false, error: postResult.error };
      return { ok: true, role: body };
    },
  };
  const view = window.createRolesView(ctx);
  view.mount(holder);
  return { view, holder, posts, gets, toasts };
}

function findAll(node, predicate, found = []) {
  if (predicate(node)) found.push(node);
  (node.children || []).forEach(child => findAll(child, predicate, found));
  return found;
}

test('kernel unavailable shows the reason instead of a fake editor', async () => {
  const f = loadRolesView({ kernel: { state: 'unavailable', reason: '内核模块缺失' } });
  await f.view.refresh();
  const text = JSON.stringify(f.holder).replace(/\\"/g, '');
  assert.ok(text.includes('陪伴内核未就绪'), 'should show the gate card');
  assert.ok(text.includes('内核模块缺失'), 'should show the reason');
  assert.ok(!text.includes('创建角色'), 'should not render the create form');
});

test('create posts a brand-new role with no legacy preset fields', async () => {
  const f = loadRolesView();
  await f.view.refresh();
  // 找到「创建角色」按钮（无选中角色 → 新建表单）
  const findButtons = node => {
    let found = [];
    if (node.tagName === 'button') found.push(node);
    (node.children || []).forEach(child => { found = found.concat(findButtons(child)); });
    return found;
  };
  const buttons = findButtons(f.holder);
  const create = buttons.find(btn => btn.textContent === '创建角色');
  assert.ok(create, 'create button rendered from empty state');
  await create.events.click();
  const call = f.posts.find(([key]) => key === 'companionRoleCreate');
  assert.ok(call, 'create posted');
  assert.deepEqual(Object.keys(call[1]).sort(),
    ['display_name', 'persona_text', 'relationship_boundaries', 'style_text'],
    'definition carries only the four persona fields');
});

test('memory actions carry subject and expected revision', async () => {
  const items = [{ memory_id: 'mem_1', text: '她喜欢桂花', source: 'manual', visibility: 'private', revision: 3, archived: false }];
  const f = loadRolesView({
    roles: [{ character_id: 'char_a', display_name: '达妮娅', enabled: true, revision: 1 }],
    memoryItems: items,
  });
  await f.view.refresh();
  // 切到「记忆」子页签，等记忆列表装完
  const tabs = f.holder.children[0].children.filter(node => node.tagName === 'button');
  const memoryTab = tabs.find(btn => btn.textContent === '记忆');
  memoryTab.events.click();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  const posts = f.posts;
  // 更正/归档按钮通过点击触发（找到归档按钮）
  const findButtons = node => {
    let found = [];
    if (node.tagName === 'button') found.push(node);
    (node.children || []).forEach(child => { found = found.concat(findButtons(child)); });
    return found;
  };
  const archive = findButtons(f.holder).find(btn => btn.textContent === '归档');
  assert.ok(archive, 'archive button rendered');
  await archive.events.click();
  const call = posts.find(([key]) => key === 'companionMemoryArchive');
  assert.ok(call, 'archive posted');
  assert.equal(call[1].memory_id, 'mem_1');
  assert.equal(call[1].expected_revision, 3);
  assert.equal(call[1].character_id, 'char_a');
  assert.equal(call[1].subject_id, '10001');
});

/* ---- 名单子页签（聊天许可 / 亲密对象）---- */

async function openAccessTab(f) {
  const tabs = f.holder.children[0].children.filter(node => node.tagName === 'button');
  const tab = tabs.find(btn => btn.textContent === '名单');
  assert.ok(tab, '名单 subtab rendered');
  tab.events.click();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
}

test('access tab loads the roster snapshot and shows the current mode', async () => {
  const f = loadRolesView({
    access: { chat_roster_mode: 'allow_list', chat_roster: ['10001', '10002'], intimate: ['10001'] },
  });
  await f.view.refresh();
  await openAccessTab(f);
  assert.ok(f.gets.some(([key]) => key === 'companionAccess'), 'access snapshot requested');
  const selects = findAll(f.holder, node => node.tagName === 'select');
  assert.ok(selects.length >= 1, 'mode select rendered');
  assert.equal(selects[0].value, 'allow_list', 'current mode shown');
  const text = JSON.stringify(f.holder).replace(/\\"/g, '');
  assert.ok(text.includes('白名单'), 'mode explanation rendered');
});

test('saving the roster posts mode, chat roster and intimate list', async () => {
  const f = loadRolesView({
    access: { chat_roster_mode: 'unconfigured', chat_roster: [], intimate: [] },
  });
  await f.view.refresh();
  await openAccessTab(f);
  const areas = findAll(f.holder, node => node.tagName === 'textarea');
  assert.equal(areas.length, 2, 'chat roster and intimate textareas rendered');
  areas[0].value = '10001\n10002，10003';
  areas[1].value = '10001';
  const selects = findAll(f.holder, node => node.tagName === 'select');
  selects[0].value = 'allow_list';
  const save = findAll(f.holder, node => node.tagName === 'button').find(btn => btn.textContent === '保存名单');
  assert.ok(save, 'save button rendered');
  await save.events.click();
  const call = f.posts.find(([key]) => key === 'companionAccessSave');
  assert.ok(call, 'access saved');
  assert.equal(call[1].chat_roster_mode, 'allow_list');
  assert.equal(Array.from(call[1].chat_roster).join(','), '10001,10002,10003');
  assert.equal(Array.from(call[1].intimate).join(','), '10001');
});

test('editing the roster marks the view as having unsaved changes', async () => {
  const f = loadRolesView({
    access: { chat_roster_mode: 'allow_list', chat_roster: ['10001'], intimate: [] },
  });
  await f.view.refresh();
  await openAccessTab(f);
  assert.equal(f.view.hasUnsavedChanges(), false, 'clean after load');
  const areas = findAll(f.holder, node => node.tagName === 'textarea');
  areas[0].value = '10001 10002';
  areas[0].events.input({ target: areas[0] });
  assert.equal(f.view.hasUnsavedChanges(), true, 'dirty after editing the roster');
});

/* ---- 默认角色（QQ 接管与主动消息用它）---- */

test('a role can be set as the instance default character', async () => {
  const f = loadRolesView({
    roles: [{ character_id: 'char_a', display_name: '达妮娅', enabled: true, revision: 1 }],
  });
  await f.view.refresh();
  const setDefault = findAll(f.holder, node => node.tagName === 'button')
    .find(btn => btn.textContent === '设为默认');
  assert.ok(setDefault, '设为默认角色 button rendered');
  await setDefault.events.click();
  const call = f.posts.find(([key]) => key === 'companionDefaultCharacterSet');
  assert.ok(call, 'default character posted');
  assert.equal(call[1].character_id, 'char_a', '只传角色 id（用户不用手写映射键）');
});

test('the current default character is marked in the role list', async () => {
  const f = loadRolesView({
    roles: [{ character_id: 'char_a', display_name: '达妮娅', enabled: true, revision: 1 }],
    defaultCharacterId: 'char_a',
  });
  await f.view.refresh();
  const text = JSON.stringify(f.holder).replace(/\\"/g, '');
  assert.ok(text.includes('默认角色'), '默认角色 marked');
  const buttons = findAll(f.holder, node => node.tagName === 'button');
  assert.ok(buttons.some(btn => btn.textContent === '默认角色'),
    '已是默认的角色显示为「默认角色」而不是「设为默认」');
});

test('the intimate list explains that it is the same list as the settings', async () => {
  const f = loadRolesView({
    access: { chat_roster_mode: 'unconfigured', chat_roster: [], intimate: [] },
  });
  await f.view.refresh();
  await openAccessTab(f);
  const text = JSON.stringify(f.holder).replace(/\\"/g, '');
  assert.ok(text.includes('最亲密名单'), '说明它就是设置里的最亲密名单');
  assert.ok(text.includes('不推导聊天许可'), '说清亲密不推导聊天许可');
});

test('a refused roster save is reported instead of claiming success', async () => {
  const f = loadRolesView({
    access: { chat_roster_mode: 'unconfigured', chat_roster: [], intimate: [] },
    postResult: { key: 'companionAccessSave', error: '实例归属不可用，未做改动。' },
  });
  await f.view.refresh();
  await openAccessTab(f);
  const save = findAll(f.holder, node => node.tagName === 'button').find(btn => btn.textContent === '保存名单');
  await save.events.click();
  const errors = f.toasts.filter(([, isErr]) => isErr);
  assert.ok(errors.length >= 1, '失败要报错');
  assert.ok(errors[0][0].includes('实例归属不可用'), '报的是服务端的原话');
  assert.ok(!f.toasts.some(([msg]) => msg.includes('名单已保存')), '不许同时说"已保存"');
});

test('a refused default-character save is reported instead of claiming success', async () => {
  const f = loadRolesView({
    roles: [{ character_id: 'char_a', display_name: '达妮娅', enabled: true, revision: 1 }],
    postResult: { key: 'companionDefaultCharacterSet', error: '角色已禁用，不能设为默认角色。' },
  });
  await f.view.refresh();
  const setDefault = findAll(f.holder, node => node.tagName === 'button')
    .find(btn => btn.textContent === '设为默认');
  await setDefault.events.click();
  const errors = f.toasts.filter(([, isErr]) => isErr);
  assert.ok(errors.length >= 1, '失败要报错');
  assert.ok(errors[0][0].includes('角色已禁用'), '报的是服务端的原话');
  assert.ok(!f.toasts.some(([msg]) => msg.includes('已设为默认角色')), '不许同时说"已设为默认角色"');
});
