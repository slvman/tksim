"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const staticDir = process.argv[2];

function functions(file, names, indent = "") {
  const source = fs.readFileSync(path.join(staticDir, file), "utf8");
  return names.map((name) => {
    const start = source.indexOf(`${indent}function ${name}(`);
    assert.ok(start >= 0, name);
    const end = source.indexOf(`\n${indent}}\n`, start) + indent.length + 3;
    return source.slice(start, end);
  }).join("\n");
}

{
  const sandbox = { state: { stats: { days: [] } }, f1: String, dayLabel: String, esc: String };
  vm.createContext(sandbox);
  vm.runInContext(functions("stats.js", ["sparkBars"]), sandbox);
  for (const length of [1, 30, 100, 10_000]) {
    sandbox.state.stats.days = Array.from({ length }, (_, i) => i);
    const svg = sandbox.sparkBars(Array(length).fill(1), "red", length - 1);
    const bars = [...svg.matchAll(/<rect x="([^"]+)"[^>]*width="([^"]+)"/g)];
    assert.equal(bars.length, length);
    for (const [, x, width] of bars) {
      assert.ok(Number(width) > 0);
      assert.ok(Number(x) + Number(width) <= 140 + 1e-9);
    }
  }
}

{
  let scrolls = 0;
  const dialog = { open: false };
  const target = { classList: { add() {}, remove() {} }, scrollIntoView() { scrolls += 1; } };
  const list = {
    dataset: { id: "local-1" }, closest: () => dialog,
    querySelector: () => target, querySelectorAll: () => [],
  };
  const sandbox = {};
  vm.createContext(sandbox);
  vm.runInContext(functions("format.js", ["parseReplyNo", "focusChatReply"]), sandbox);
  assert.ok(sandbox.focusChatReply(list, 20, { once: true }));
  assert.equal(scrolls, 0, "у скрытого окна нет координат для прокрутки");
  dialog.open = true;
  sandbox.focusChatReply(list, 20, { once: true });
  assert.equal(scrolls, 1, "прокрутка происходит после открытия");
  sandbox.focusChatReply(list, 20, { once: true });
  assert.equal(scrolls, 1, "обновление не отнимает прокрутку у пользователя");
  sandbox.focusChatReply(list, 20);
  assert.equal(scrolls, 2, "явный клик снова прокручивает");
  sandbox.focusChatReply(list, 21, { once: true });
  assert.equal(scrolls, 3);
}

{
  const old = { dataset: { key: "dialog:local-1" } };
  const document = { activeElement: old };
  const list = {
    children: [old], contains: (node) => node === old,
    replaceChildren(...items) { this.children = items; document.activeElement = null; },
    querySelectorAll() { return this.children; },
  };
  const sandbox = { document, renderSigs: new Map(), console };
  vm.createContext(sandbox);
  vm.runInContext(functions("company.js", ["paintList"]), sandbox);
  sandbox.paintList("trips", list, [{ id: "local-1" }], (row) => ({
    dataset: { key: `dialog:${row.id}` },
    focus(options) { assert.equal(options.preventScroll, true); document.activeElement = this; },
  }), "");
  assert.notEqual(document.activeElement, old);
  assert.equal(document.activeElement.dataset.key, old.dataset.key);
}

{
  const state = {
    data: { algorithm: { params: { margin: 10 }, nodes: [], edges: [] } },
    doc: { params: { margin: 10 }, nodes: [{ id: "a", type: "check", x: 20, params: {} }], edges: [] },
    undo: [JSON.stringify({ params: { margin: 10 }, nodes: [], edges: [] })],
    redo: [], selection: null,
  };
  const sandbox = {
    state, normalize: structuredClone, serialize: (value) => value,
    isDirty: () => true, drawTabs() {}, refresh() {}, setMessage() {},
    block: () => ({ params: [] }),
    nodeById: (id) => state.doc.nodes.find((node) => node.id === id),
    findEdge: () => null,
    show(data) { state.data = data; state.doc = structuredClone(data.algorithm); state.selection = null; },
  };
  vm.createContext(sandbox);
  vm.runInContext(functions("algorithm.js", ["selectedIds", "selectNodes", "adoptNumbers", "absorb", "travel"], "  "), sandbox);
  const newer = { name: "ТК1", revision: "new", catalog: { params: [{ key: "margin" }] },
    algorithm: { params: { margin: 15 }, nodes: [{ id: "a", type: "check", x: 0, params: {} }], edges: [] } };
  sandbox.absorb(newer);
  assert.equal(state.doc.params.margin, 15);
  assert.equal(state.doc.nodes[0].x, 20, "сохраняется локальное перемещение");
  sandbox.travel(state.undo, state.redo);
  assert.equal(state.doc.params.margin, 15, "Undo не восстанавливает старые числа сервера");
  assert.equal(state.undo.length, 0);
  sandbox.isDirty = () => false;
  state.selection = { kind: "nodes", ids: ["a", "b"] };
  const withGroup = structuredClone(newer);
  withGroup.algorithm.nodes.push({ id: "b", type: "check", x: 300, params: {} });
  sandbox.absorb(withGroup);
  assert.deepEqual(Array.from(sandbox.selectedIds()), ["a", "b"]);
  sandbox.absorb(newer);
  assert.deepEqual(Array.from(sandbox.selectedIds()), ["a"]);
}

{
  const node = { id: "right", x: 990, y: 100 };
  const state = { doc: {}, view: { x: 0, y: 0, k: 1 }, selection: null };
  let width = 1268;
  const noop = () => {};
  const sandbox = { state, NODE_W: 220, NODE_H: 72, nodeById: () => node,
    stage: { getBoundingClientRect: () => ({ width, height: 700 }) },
    analyze: () => ({}), drawNodes: noop, drawEdges: noop, drawIssues: noop,
    drawState: noop, drawParams: noop, applyView: noop, drawInspector: () => { width = 980; },
  };
  vm.createContext(sandbox);
  vm.runInContext(functions("algorithm.js", ["refresh", "focusNode", "keepNodeVisible"], "  "), sandbox);
  sandbox.focusNode("right");
  assert.ok(node.x + state.view.x >= 20);
  assert.ok(node.x + 220 + state.view.x <= width - 20, "блок виден после сужения холста");
}
