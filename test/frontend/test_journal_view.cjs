/* 日记与生活复合视图：四个既有视图的子页签调度与未保存保护。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

class Element {
  constructor(tag = 'div') {
    this.tagName = tag; this.children = []; this.attributes = {}; this.events = {};
    this.style = {}; this.dataset = {}; this.className = ''; this.textContent = '';
  }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key]; }
  addEventListener(name, handler) { this.events[name] = handler; }
  removeChild(child) { const at = this.children.indexOf(child); if (at >= 0) this.children.splice(at, 1); return child; }
  querySelectorAll(selector) {
    const tag = String(selector || '').trim().toLowerCase();
    return this.children.filter(child => child.tagName === tag);
  }
}

function loadJournalView() {
  const holder = new Element();
  const document = { createElement: tag => new Element(tag), createTextNode: t => ({ textContent: t }) };
  const window = {};
  const sandbox = { window, document, setTimeout, clearTimeout, Promise, console };
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../pages/diary/ui.js'), 'utf8'), sandbox);
  const mounted = [];
  const factories = {};
  for (const key of ['life', 'diary', 'notebook', 'affinity']) {
    const name = key[0].toUpperCase() + key.slice(1);
    factories[key] = ctx => ({
      name,
      mount: target => { mounted.push(name); target.appendChild({ textContent: name, tagName: 'div', children: [] }); },
      unmount() {},
      refresh: async () => {},
      hasUnsavedChanges: () => name === 'Diary' && global.__dirty,
    });
    window['create' + name + 'View'] = factories[key];
  }
  const ctx = { UI: window.UI };
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../../pages/diary/views/journal.js'), 'utf8'), sandbox);
  const view = window.createJournalView(ctx);
  view.mount(holder);
  return { view, holder, mounted, factories };
}

test('journal defaults to today and switches between the four sub-views', async () => {
  const f = loadJournalView();
  await f.view.refresh();
  assert.deepEqual(f.mounted, ['Life']);
  const tabs = f.holder.children[0].children.map(btn => btn.textContent);
  assert.deepEqual(tabs, ['今天', '日记', '小本本', '熟悉度']);
  await tabs && f.holder.children[0].children[1].events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(f.mounted.includes('Diary'), 'diary sub-view mounted');
});

test('unsaved-changes guard follows the active sub-view', async () => {
  const f = loadJournalView();
  await f.view.refresh();
  assert.equal(f.view.hasUnsavedChanges(), false);
  f.holder.children[0].children[1].events.click();
  await new Promise(resolve => setImmediate(resolve));
  global.__dirty = true;
  assert.equal(f.view.hasUnsavedChanges(), true, 'diary draft protection delegates');
  global.__dirty = false;
  assert.equal(f.view.hasUnsavedChanges(), false);
});
