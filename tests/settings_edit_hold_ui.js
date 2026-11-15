"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const kitPath = process.argv[2];

class ClassList {
  constructor() {
    this.set = new Set();
  }
  add(...names) {
    for (const name of names) if (name) this.set.add(name);
  }
  remove(...names) {
    for (const name of names) this.set.delete(name);
  }
  contains(name) {
    return this.set.has(name);
  }
  toggle(name, force) {
    const on = force === undefined ? !this.set.has(name) : Boolean(force);
    if (on) this.set.add(name);
    else this.set.delete(name);
    return on;
  }
}

function dataKey(name) {
  return name.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
}

class El {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.parent = null;
    this.id = "";
    this.classList = new ClassList();
    this.dataset = {};
    this.listeners = {};
    this.hidden = false;
    this.disabled = false;
    this.value = "";
    this.inert = false;
    this.noValidate = false;
  }
  append(...nodes) {
    for (const node of nodes) {
      if (typeof node === "string") {
        this.children.push({ tag: "#text", text: node, parent: this, children: [] });
        continue;
      }
      node.parent = this;
      this.children.push(node);
    }
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  dispatch(type, extra) {
    const event = {
      type,
      target: this,
      currentTarget: this,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
      ...extra,
    };
    let node = this;
    while (node) {
      event.currentTarget = node;
      for (const fn of node.listeners?.[type] || []) fn(event);
      node = node.parent;
    }
    return event;
  }
  requestSubmit() {
    this.dispatch("submit");
  }
  getAttribute(name) {
    if (name.startsWith("data-")) {
      const value = this.dataset[dataKey(name.slice(5))];
      return value == null ? null : String(value);
    }
    if (name === "id") return this.id || null;
    if (name === "class") return [...this.classList.set].join(" ") || null;
    return null;
  }
  set textContent(value) {
    this.children = [{ tag: "#text", text: String(value), parent: this, children: [] }];
  }
  get textContent() {
    return this.children.map((child) => child.text ?? child.textContent ?? "").join("");
  }
  querySelector(selector) {
    return queryAll(this, selector)[0] || null;
  }
  querySelectorAll(selector) {
    return queryAll(this, selector);
  }
  closest(selector) {
    const pred = simple(selector);
    let node = this;
    while (node) {
      if (node.tag && pred(node)) return node;
      node = node.parent;
    }
    return null;
  }
  checkValidity() {
    return true;
  }
  reportValidity() {}
  focus() {}
}

function simple(selector) {
  return (el) => {
    if (!el || !el.tag || el.tag === "#text") return false;
    if (selector.startsWith("#")) return el.id === selector.slice(1);
    if (selector.startsWith(".")) return el.classList.contains(selector.slice(1));
    if (selector.startsWith("[") && selector.endsWith("]")) {
      const body = selector.slice(1, -1);
      const eq = body.indexOf("=");
      if (eq < 0) return el.getAttribute(body) != null;
      let raw = body.slice(eq + 1);
      if ((raw.startsWith("'") && raw.endsWith("'")) || (raw.startsWith('"') && raw.endsWith('"'))) {
        raw = raw.slice(1, -1);
      }
      return el.getAttribute(body.slice(0, eq)) === raw;
    }
    return el.tag === selector;
  };
}

function descendants(root) {
  const out = [];
  const walk = (node) => {
    for (const child of node.children || []) {
      if (!child || !child.tag || child.tag === "#text") continue;
      out.push(child);
      walk(child);
    }
  };
  walk(root);
  return out;
}

function queryAll(root, selector) {
  const parts = selector.trim().split(/\s+/).map(simple);
  return descendants(root).filter((el) => {
    if (!parts[parts.length - 1](el)) return false;
    let node = el;
    for (let index = parts.length - 2; index >= 0; index -= 1) {
      let parent = node.parent;
      let found = false;
      while (parent) {
        if (parts[index](parent)) {
          found = true;
          node = parent;
          break;
        }
        parent = parent.parent;
      }
      if (!found) return false;
    }
    return true;
  });
}

function h(tag, attrs = {}, children = []) {
  const node = new El(tag);
  if (attrs.id) node.id = attrs.id;
  if (attrs.class) node.classList.add(...attrs.class.split(/\s+/));
  if (attrs.value != null) node.value = String(attrs.value);
  for (const [key, value] of Object.entries(attrs)) {
    if (key.startsWith("data-")) node.dataset[dataKey(key.slice(5))] = String(value);
  }
  for (const child of children) node.append(child);
  return node;
}

const document = h("document");
const form = h("form", { id: "settings-form", class: "set-form" }, [
  h("div", { class: "field" }, [
    h("input", { "data-key": "movement.speed_kmh", "data-type": "int", value: "" }),
  ]),
  h("div", { class: "set-bar" }, [
    h("span", { class: "set-bar-state" }),
    h("span", { class: "set-bar-custom" }),
    h("button", { "data-act": "revert" }),
    h("button", { "data-act": "scenario" }),
    h("button", { "data-act": "save" }),
  ]),
]);
const message = h("p", { id: "settings-message" });
const scroller = h("main", { class: "set-main" });
const nav = h("nav", { id: "set-nav", class: "set-nav" });
document.append(form, message, scroller, nav);

const windowListeners = new El("window");
const calls = [];
const box = { server: { movement: { speed_kmh: 70 } }, rejectSave: false };
const reloaded = { count: 0 };

class EventSource {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.onmessage = null;
    this.onerror = null;
    EventSource.latest = this;
  }
  close() {
    this.readyState = 2;
  }
  emit(payload) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify(payload) });
  }
}

function response(status, body) {
  return { ok: status < 400, status, json: async () => body };
}

function fetchImpl(url, options = {}) {
  const method = options.method || "GET";
  const entry = { url: String(url), method, body: options.body ? JSON.parse(options.body) : null };
  calls.push(entry);
  if (method === "GET") return Promise.resolve(response(200, box.server));
  if (String(url).includes("/api/sim/editing")) return Promise.resolve(response(200, { paused: Boolean(entry.body.held) }));
  if (box.rejectSave) {
    return Promise.resolve(
      response(409, { detail: "Модель переписывает параметры: сохранение откроется, когда она закончит." }),
    );
  }
  box.server = entry.body;
  return Promise.resolve(response(200, entry.body));
}

const sandbox = {
  document,
  window: windowListeners,
  EventSource,
  fetch: fetchImpl,
  console,
  Map,
  JSON,
  Promise,
  Number,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: (fn) => fn(),
  HTMLSelectElement: function HTMLSelectElement() {},
  location: {
    reload() {
      reloaded.count += 1;
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(`${fs.readFileSync(kitPath, "utf8")}\nthis.SettingsKit = SettingsKit;\n`, sandbox);

const input = form.querySelector("[data-key]");
const page = sandbox.SettingsKit.create({ form });
page.setSaveUrl("/api/settings");

function editingPosts() {
  return calls.filter((call) => call.url === "/api/sim/editing");
}

async function flush() {
  for (let step = 0; step < 8; step += 1) await new Promise((resolve) => setTimeout(resolve, 0));
}

(async () => {
  assert.equal(EventSource.latest.url, "/api/stream?lite=1");
  page.fill(box.server);
  await flush();
  assert.deepEqual(editingPosts(), [], "чистая форма не ставит паузу");
  assert.equal(input.value, "70");

  input.value = "80";
  input.dispatch("input");
  await flush();
  assert.deepEqual(
    editingPosts().map((call) => ({ held: call.body.held })),
    [{ held: true }],
    "несохранённое поле ставит паузу",
  );
  assert.equal(form.querySelector(".set-bar-state").textContent.startsWith("Не сохранено"), true);

  form.querySelector("[data-act='revert']").dispatch("click");
  await flush();
  assert.equal(input.value, "70");
  assert.deepEqual(
    editingPosts().map((call) => ({ held: call.body.held })),
    [{ held: true }, { held: false }],
    "отмена правки снимает паузу редактора",
  );

  input.value = "80";
  input.dispatch("input");
  await flush();
  box.rejectSave = true;
  form.requestSubmit();
  await flush();
  assert.equal(form.inert, true, "отказ модели закрывает редактор");
  assert.equal(form.classList.contains("is-model-lock"), true);
  assert.equal(input.value, "80", "отклонённое сохранение не затирает ввод");
  assert.equal(calls.some((call) => call.method === "POST" && call.url === "/api/settings"), true);

  const postsBeforeEnd = calls.length;
  box.server = { movement: { speed_kmh: 90 } };
  EventSource.latest.emit({ lite: true, daily_call: null });
  await flush();
  assert.equal(reloaded.count, 0, "страница не перезагружается");
  assert.equal(input.value, "90");
  assert.equal(input.dataset.saved, "90");
  assert.equal(form.inert, false);
  assert.equal(message.textContent, "Модель записала новые параметры.");
  assert.equal(form.querySelector(".set-bar-state").textContent, "Изменений нет");
  const release = calls.slice(postsBeforeEnd).filter((call) => call.url === "/api/sim/editing");
  assert.deepEqual(release.map((call) => ({ held: call.body.held })), [{ held: false }]);

  input.value = "91";
  input.dispatch("input");
  await flush();
  const held = editingPosts().at(-1);
  assert.equal(held.body.held, true);
  box.server = { movement: { speed_kmh: 90 } };
  EventSource.latest.emit({ lite: true, daily_call: { company_id: "ТК1", sim_date: "02.11.2026" } });
  await flush();
  assert.equal(form.inert, true);
  assert.equal(input.value, "91");
  const beforeReset = editingPosts().length;
  EventSource.latest.emit({ lite: true, daily_call: null });
  await flush();
  assert.equal(input.value, "90", "несохранённый ввод не остаётся");
  assert.equal(message.textContent, "Несохранённый ввод сброшен.");
  assert.equal(form.inert, false);
  assert.equal(reloaded.count, 0);
  assert.deepEqual(editingPosts().slice(beforeReset).map((call) => ({ held: call.body.held })), [{ held: false }]);

  const beforeClean = editingPosts().length;
  EventSource.latest.emit({ lite: true, daily_call: { company_id: "ТК1", sim_date: "03.11.2026" } });
  await flush();
  box.server = { movement: { speed_kmh: 90 } };
  EventSource.latest.emit({ lite: true, daily_call: null });
  await flush();
  assert.equal(editingPosts().length, beforeClean, "без правок модель паузу не включает и не снимает");
  assert.equal(input.value, "90");
  assert.equal(message.textContent, "");

  input.value = "95";
  input.dispatch("input");
  await flush();
  const beforeHide = editingPosts().length;
  windowListeners.dispatch("pagehide");
  await flush();
  assert.equal(EventSource.latest.readyState, 2);
  assert.deepEqual(editingPosts().slice(beforeHide).map((call) => ({ held: call.body.held })), [{ held: false }]);
  const oldSource = EventSource.latest;
  windowListeners.dispatch("pageshow", { persisted: true });
  await flush();
  assert.notEqual(EventSource.latest, oldSource, "возврат из bfcache создаёт новый поток");
  assert.equal(editingPosts().at(-1).body.held, true, "несохранённая правка снова держит паузу");
  EventSource.latest.emit({ lite: true, daily_call: null });
  await flush();
  assert.equal(input.value, "95", "сверка неизменившегося сервера сохраняет ввод");
  EventSource.latest.emit({ lite: true, daily_call: { company_id: "ТК1" } });
  assert.equal(form.inert, true);
  box.server = { movement: { speed_kmh: 105 } };
  EventSource.latest.emit({ lite: true, daily_call: null });
  await flush();
  assert.equal(input.value, "105");
  const posts = editingPosts().map((call) => call.body);
  assert.equal(new Set(posts.map((body) => body.editor_id)).size, 1);
  assert.ok(posts[0].editor_id);
  assert.deepEqual(posts.map((body) => body.sequence), posts.map((_, index) => index + 1));
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
