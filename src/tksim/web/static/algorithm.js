/* Редактор алгоритма ТК: схема ответа экспедитору — на запрос ставки, на названную ставку и на предложение сделки.
 * Тот же редактор рисует схему экспедитора («Алгоритм Эксп»): раунды, очередь, сделка, ответы ТК.
 * Чья схема на странице, говорит поле side ответа API; блоки, группы и стадии приходят в catalog.
 *
 * Документ — { params, nodes, edges }, как его отдаёт и принимает /api/companies/<id>/algorithm.
 * Правила проверки повторяют src/tksim/algorithm.py: сервер проверяет ещё раз при сохранении.
 * Блок на холсте — 220×72. Выход «вниз» ведёт в верх следующего блока, выход «вправо» — в его левый край.
 */
(() => {
  "use strict";

  const NODE_W = 220;
  const NODE_H = 72;
  const GRID = 20;
  const ZOOM_MIN = 0.3;
  const ZOOM_MAX = 1.6;
  const GROUP_RU = { entry: "вход", check: "проверка", wait: "ожидание", answer: "ответ", action: "ход ТК" };
  const PALETTE_GROUPS = [
    ["check", "Проверки"],
    ["wait", "Ожидание"],
    ["answer", "Ответы"],
    ["action", "Ходы ТК"],
    ["entry", "Входы"],
  ];
  const SVG_NS = "http://www.w3.org/2000/svg";
  /* Подписи страницы для схемы экспедитора. У схемы ТК остаются те, что стоят в algorithm.html. */
  const FORWARDER_TEXT = {
    nav: "/algorithm/forwarder",
    tabs: "Экспедиторы",
    lead:
      "Как экспедитор ведёт переговоры с ТК: стартовая маржа, раунды опроса, очередь, ответ на ставки ТК, " +
      "предложение сделки и бронь, ответ на вопрос «груз ещё в силе?». Сохранённая схема действует на " +
      "следующие решения текущего прогона.",
    share: "Записать эту схему как вариант по умолчанию для всех экспедиторов",
  };

  const $ = (selector) => document.querySelector(selector);
  const stage = $("#algo-stage");
  const world = $("#algo-world");
  const nodeLayer = $("#algo-nodes");
  const edgeLayer = $("#algo-edge-list");
  const ghost = $("#algo-ghost");
  const lassoBox = $("#algo-lasso");
  const help = $("#algo-help");
  const HELP_TEXT = help.textContent;
  const PARAMS_OPEN_KEY = "tksim.algo.paramsOpen";

  function storedParamsOpen() {
    try {
      return localStorage.getItem(PARAMS_OPEN_KEY) === "1";
    } catch (error) {
      return false;
    }
  }

  const state = {
    companyId: "",
    data: null,
    blocks: {},
    doc: null,
    saved: "",
    selection: null,
    paramsOpen: storedParamsOpen(),
    view: { x: 40, y: 40, k: 1 },
    undo: [],
    redo: [],
    drag: null,
    pan: null,
    link: null,
    lasso: null,
    typing: false,
    report: { errors: [], warnings: [], bad: new Set(), idle: new Set() },
    confirm: null,
  };

  /* ---------- Мелочи ---------- */

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function num(value) {
    return Number(value).toLocaleString("ru-RU", { maximumFractionDigits: 2 });
  }

  function snap(value) {
    return Math.round(value / GRID) * GRID;
  }

  function clone(value) {
    return JSON.parse(JSON.stringify(value));
  }

  function block(node) {
    return state.blocks[node.type];
  }

  function isForwarder() {
    return Boolean(state.data) && state.data.side === "forwarder";
  }

  /** Компании с такой же схемой: вкладки и «Скопировать с». */
  function peers() {
    return state.data.peers || state.data.carriers || [];
  }

  /** Подпись группы на блоке: у схемы экспедитора свои слова («действие» вместо «ход ТК»). */
  function groupLabel(group) {
    const own = state.data.catalog.groups;
    return own && own[group] ? own[group].one : GROUP_RU[group];
  }

  function paletteGroups() {
    const own = state.data.catalog.groups;
    return PALETTE_GROUPS.map(([group, title]) => [group, own && own[group] ? own[group].many : title]);
  }

  function nodeById(id) {
    return state.doc.nodes.find((node) => node.id === id) || null;
  }

  function label(node) {
    return node.title || block(node).title;
  }

  function setMessage(text, tone = "") {
    const message = $("#algo-message");
    message.textContent = text || "";
    message.className = `settings-msg${tone ? ` is-${tone}` : ""}`;
  }

  /* ---------- Документ ---------- */

  /** Полный рабочий вид: у каждого блока все параметры, у ТК все числа. */
  function normalize(source) {
    const doc = clone(source);
    const params = {};
    for (const spec of state.data.catalog.params) {
      params[spec.key] = doc.params && doc.params[spec.key] !== undefined ? doc.params[spec.key] : spec.default;
    }
    const nodes = (doc.nodes || []).map((node) => {
      const type = state.blocks[node.type];
      const values = {};
      for (const spec of type.params) {
        values[spec.key] = node.params && node.params[spec.key] !== undefined ? node.params[spec.key] : spec.default;
      }
      return {
        id: node.id,
        type: node.type,
        x: node.x,
        y: node.y,
        title: node.title || "",
        flip: Boolean(node.flip),
        params: values,
      };
    });
    const edges = (doc.edges || []).map((edge) => ({ from: edge.from, port: edge.port, to: edge.to }));
    return { params, nodes, edges };
  }

  /** То, что уходит на сервер. Порядок полей постоянный: строка годится для сравнения «изменено / нет». */
  function serialize(doc) {
    return {
      version: 3,
      params: Object.fromEntries(state.data.catalog.params.map((spec) => [spec.key, doc.params[spec.key]])),
      nodes: doc.nodes.map((node) => {
        const out = { id: node.id, type: node.type, x: node.x, y: node.y };
        const title = node.title.trim();
        if (title && title !== block(node).title) out.title = title;
        if (node.flip && flippable(node)) out.flip = true;
        if (block(node).params.length) {
          out.params = Object.fromEntries(block(node).params.map((spec) => [spec.key, node.params[spec.key]]));
        }
        return out;
      }),
      edges: doc.edges.map((edge) => ({ from: edge.from, port: edge.port, to: edge.to })),
    };
  }

  function isDirty() {
    return JSON.stringify(serialize(state.doc)) !== state.saved;
  }

  function remember() {
    state.undo.push(JSON.stringify(state.doc));
    if (state.undo.length > 100) state.undo.shift();
    state.redo = [];
  }

  /** Одна правка схемы: запомнить прежнее состояние, изменить, перерисовать. */
  function mutate(change, options = {}) {
    remember();
    change();
    refresh(options);
  }

  function travel(from, to) {
    if (!from.length) return;
    to.push(JSON.stringify(state.doc));
    state.doc = JSON.parse(from.pop());
    if (selectedIds().length) selectNodes(selectedIds().filter((id) => nodeById(id)));
    if (state.selection && state.selection.kind === "edge" && !findEdge(state.selection.from, state.selection.port)) {
      state.selection = null;
    }
    refresh();
  }

  /* Выделение: один блок — { kind: "node", id }, несколько — { kind: "nodes", ids }, связь — { kind: "edge" }. */
  function selectedIds() {
    const selection = state.selection;
    if (!selection) return [];
    if (selection.kind === "node") return [selection.id];
    return selection.kind === "nodes" ? selection.ids : [];
  }

  function selectNodes(ids) {
    const unique = [...new Set(ids)];
    if (!unique.length) state.selection = null;
    else if (unique.length === 1) state.selection = { kind: "node", id: unique[0] };
    else state.selection = { kind: "nodes", ids: unique };
  }

  function isSelected(id) {
    return selectedIds().includes(id);
  }

  function findEdge(from, port) {
    return state.doc.edges.find((edge) => edge.from === from && edge.port === port) || null;
  }

  function newId() {
    let id;
    do {
      id = `n${Math.random().toString(36).slice(2, 8)}`;
    } while (nodeById(id));
    return id;
  }

  /* ---------- Проверка схемы (как в src/tksim/algorithm.py) ---------- */

  /** Поле действует, пока соседняя настройка блока стоит в нужном значении («Чего ждать» у «Ожидания»). */
  function active(node, spec) {
    return !spec.when || node.params[spec.when.key] === spec.when.value;
  }

  /** Стадии, на которых блок работает: у «Ожидания» их выбирает настройка. */
  function stagesOf(node) {
    const type = block(node);
    const rule = type.stages_by;
    return (rule && rule.stages[node.params[rule.key]]) || type.stages;
  }

  function waitsWindow(node) {
    return node.type === "wait" && node.params.mode === "window";
  }

  /** Стадия за выходом блока: её меняют ожидание опроса, отказ и проверка причины отказа. */
  function stageAfter(node, stageKey, port) {
    if (waitsWindow(node)) return "window";
    if (node.type === "decline") return node.params.reason === "low_rate" ? "low_rate" : "declined";
    if (node.type === "is_low_rate") return port === "yes" ? "low_rate" : "declined";
    return stageKey;
  }

  function numberProblem(value, spec) {
    if (spec.kind === "flag" || spec.kind === "choice") return null;
    if (value === null) return spec.inherit ? null : "нужно число";
    if (typeof value !== "number" || !Number.isFinite(value)) return "нужно число";
    if (spec.kind === "integer" && !Number.isInteger(value)) return "нужно целое число";
    if (spec.positive && value <= 0) return "нужно число больше 0";
    if (spec.minimum !== null && value < spec.minimum) return `нужно число ≥ ${num(spec.minimum)}`;
    return null;
  }

  function analyze(doc) {
    const errors = [];
    const warnings = [];
    const bad = new Set();
    const fail = (text, node) => {
      errors.push({ text, node: node ? node.id : null });
      if (node) bad.add(node.id);
    };
    const stages = state.data.catalog.stages;
    const byId = new Map(doc.nodes.map((node) => [node.id, node]));
    const links = new Map(doc.edges.map((edge) => [`${edge.from}\n${edge.port}`, edge.to]));

    for (const spec of state.data.catalog.params) {
      const problem = numberProblem(doc.params[spec.key], spec);
      if (problem) {
        const who = isForwarder() ? "Параметры экспедитора" : "Параметры ТК";
        fail(`${who}: «${spec.label}» — ${problem}`);
      }
    }
    if (
      typeof doc.params.margin_min === "number" &&
      typeof doc.params.margin_max === "number" &&
      doc.params.margin_min > doc.params.margin_max
    ) {
      fail("Параметры ТК: «Маржа не ниже» больше, чем «Маржа не выше»");
    }
    for (const node of doc.nodes) {
      for (const spec of block(node).params) {
        if (!active(node, spec)) continue;
        const problem = numberProblem(node.params[spec.key], spec);
        if (problem) fail(`Блок «${label(node)}»: «${spec.label}» — ${problem}`, node);
      }
      if (waitsWindow(node)) {
        const { min, max } = node.params;
        if (typeof min === "number" && typeof max === "number" && min > max) {
          fail(`Блок «${label(node)}»: «от» больше «до»`, node);
        }
      }
    }

    const entries = new Map();
    for (const node of doc.nodes) {
      if (!block(node).entry) continue;
      if (entries.has(node.type)) fail(`Вход «${block(node).title}» должен быть один`, node);
      else entries.set(node.type, node);
    }
    const required = state.data.catalog.required_entry || "start";
    if (!entries.has(required)) fail(`В схеме нет входа «${state.blocks[required].title}»`);

    const reached = new Set();
    for (const entry of entries.values()) {
      const done = new Set();
      const path = [];
      const visit = (node, stageKey) => {
        if (path.includes(node.id)) {
          const ring = [...path.slice(path.indexOf(node.id)), node.id].map((id) => `«${label(byId.get(id))}»`);
          fail(`Блоки замкнуты в кольцо: ${ring.join(" → ")}. Решение не должно возвращаться назад`, node);
          return;
        }
        const seen = `${node.id}\n${stageKey}`;
        if (done.has(seen)) return;
        done.add(seen);
        reached.add(node.id);
        if (!stagesOf(node).includes(stageKey)) {
          const allowed = stagesOf(node).map((key) => stages[key]).join(" или ");
          fail(`Блок «${label(node)}» стоит ${stages[stageKey]}, а работает только ${allowed}`, node);
          return;
        }
        path.push(node.id);
        for (const port of block(node).ports) {
          const target = byId.get(links.get(`${node.id}\n${port.key}`));
          // За отказом пустой выход — не ошибка: диалог закрыт.
          if (!target && !block(node).open) fail(`У блока «${label(node)}» не подключён выход «${port.label}»`, node);
          else if (target) visit(target, stageAfter(node, stageKey, port.key));
        }
        path.pop();
      };
      visit(entry, block(entry).stages[0]);
    }
    const kinds = new Set([...reached].map((id) => byId.get(id).type));
    if (state.blocks.ready && kinds.has("ready") && !entries.has("proposal")) {
      fail(
        `Есть блок «${state.blocks.ready.title}», но нет входа «${state.blocks.proposal.title}»: на предложение сделки ответить будет нечем`,
      );
    }
    const idle = new Set(doc.nodes.filter((node) => !reached.has(node.id)).map((node) => node.id));
    if (idle.size) {
      const first = doc.nodes.find((node) => idle.has(node.id));
      warnings.push({
        text:
          idle.size === 1
            ? `Блок «${label(first)}» ни с чем не связан и в решении не участвует`
            : `Не участвуют в решении: ${idle.size} блоков без входящей связи`,
        node: first.id,
      });
    }
    return { errors, warnings, bad, idle };
  }

  /* ---------- Геометрия ---------- */

  /** Сторону выходов можно менять у проверки и у блока с выходом «далее» («Ожидание», «Отказ»), кроме входа. */
  function flippable(node) {
    const type = block(node);
    return !type.entry && (type.ports.length === 1 || type.ports.length === 2);
  }

  function portSide(node, port) {
    if (port === "next") {
      if (block(node).entry) return "down";
      // Цепочка за отказом обычно идёт вправо: проверка причины и встречная стоят в его ряду.
      // За ожиданием — вниз. flip разворачивает выход в другую сторону.
      return (node.type === "decline") !== Boolean(node.flip) ? "right" : "down";
    }
    return (port === "yes") !== node.flip ? "down" : "right";
  }

  function outAnchor(node, port) {
    return portSide(node, port) === "down"
      ? { x: node.x + NODE_W / 2, y: node.y + NODE_H, side: "down" }
      : { x: node.x + NODE_W, y: node.y + NODE_H / 2, side: "right" };
  }

  /** Вход блока: сверху, если связь приходит сверху вниз, иначе слева. */
  function inAnchor(from, target) {
    const top = { x: target.x + NODE_W / 2, y: target.y, side: "top" };
    const left = { x: target.x, y: target.y + NODE_H / 2, side: "left" };
    if (from.side === "down") return target.y >= from.y + 8 ? top : left;
    return target.x >= from.x + 8 ? left : top;
  }

  function curve(from, to) {
    const reach = (distance) => Math.max(36, Math.min(140, Math.abs(distance) * 0.5));
    const c1 =
      from.side === "down"
        ? { x: from.x, y: from.y + reach(to.y - from.y) }
        : { x: from.x + reach(to.x - from.x), y: from.y };
    let c2;
    if (to.side === "top") c2 = { x: to.x, y: to.y - reach(to.y - from.y) };
    else if (to.side === "left") c2 = { x: to.x - reach(to.x - from.x), y: to.y };
    else c2 = { x: to.x, y: to.y };
    return `M${from.x} ${from.y} C${c1.x} ${c1.y} ${c2.x} ${c2.y} ${to.x} ${to.y}`;
  }

  function toWorld(event) {
    const box = stage.getBoundingClientRect();
    return {
      x: (event.clientX - box.left - state.view.x) / state.view.k,
      y: (event.clientY - box.top - state.view.y) / state.view.k,
    };
  }

  function applyView() {
    const { x, y, k } = state.view;
    world.style.transform = `translate(${x}px, ${y}px) scale(${k})`;
    stage.style.backgroundPosition = `${x}px ${y}px`;
    stage.style.backgroundSize = `${GRID * k}px ${GRID * k}px`;
    $("#algo-zoom-value").textContent = `${Math.round(k * 100)} %`;
  }

  function zoomAt(factor, point) {
    const box = stage.getBoundingClientRect();
    const at = point || { x: box.width / 2, y: box.height / 2 };
    const k = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, state.view.k * factor));
    const ratio = k / state.view.k;
    state.view = { x: at.x - (at.x - state.view.x) * ratio, y: at.y - (at.y - state.view.y) * ratio, k };
    applyView();
  }

  function fitView() {
    const nodes = state.doc.nodes;
    const box = stage.getBoundingClientRect();
    if (!nodes.length || !box.width) return;
    const left = Math.min(...nodes.map((node) => node.x));
    const top = Math.min(...nodes.map((node) => node.y));
    const right = Math.max(...nodes.map((node) => node.x + NODE_W));
    const bottom = Math.max(...nodes.map((node) => node.y + NODE_H));
    const pad = 44;
    const k = Math.max(
      ZOOM_MIN,
      Math.min(1, (box.width - pad * 2) / (right - left), (box.height - pad * 2 - 30) / (bottom - top)),
    );
    state.view = {
      k,
      x: (box.width - (right - left) * k) / 2 - left * k,
      y: Math.max(pad, (box.height - (bottom - top) * k) / 2) - top * k,
    };
    applyView();
  }

  /* ---------- Рисунок ---------- */

  function subtitle(node) {
    const policy = state.data.policy;
    const params = node.params;
    if (node.type === "covers_margin") return `запас ${typeof params.extra === "number" ? num(params.extra) : "?"} п.`;
    if (waitsWindow(node)) {
      const low = params.min === null ? policy.carrier_offer_window_min : params.min;
      const high = params.max === null ? policy.carrier_offer_window_max : params.max;
      const own = params.min === null && params.max === null ? " · как у компании" : "";
      return `окно ${low}–${high} мин${own}`;
    }
    if (node.type === "wait") {
      const limit = params.limit === null ? policy.carrier_stall_max_min : params.limit;
      return `пауза до ${limit} мин${params.limit === null ? " · как у компании" : ""}`;
    }
    if (node.type === "decline") {
      const spec = block(node).params[0];
      const choice = spec.choices.find((item) => item.value === params.reason);
      return choice ? choice.label : "";
    }
    const numbers = block(node).params.filter((spec) => spec.kind === "number" || spec.kind === "integer");
    if (numbers.length) {
      // Числа блока одной строкой; пустое число — «как у компании».
      const inherited = numbers.every((spec) => spec.inherit && params[spec.key] === null);
      const parts = numbers.map((spec) => {
        const value = params[spec.key] === null && spec.inherit ? policy[spec.inherit] : params[spec.key];
        return `${typeof value === "number" ? num(value) : "?"} ${spec.unit}`.trim();
      });
      return `${parts.join(" · ")}${inherited ? " · как у компании" : ""}`;
    }
    return node.title ? block(node).title : "";
  }

  function drawNodes() {
    nodeLayer.replaceChildren(
      ...state.doc.nodes.map((node) => {
        const type = block(node);
        const box = el("div", "algo-node");
        box.dataset.id = node.id;
        box.dataset.group = type.group;
        box.dataset.type = node.type;
        box.style.left = `${node.x}px`;
        box.style.top = `${node.y}px`;
        box.title = type.hint;
        if (isSelected(node.id)) box.classList.add("is-selected");
        if (state.report.bad.has(node.id)) box.classList.add("is-error");
        if (state.report.idle.has(node.id)) box.classList.add("is-idle");
        box.append(
          el("div", "algo-node-kind", groupLabel(type.group)),
          el("div", "algo-node-title", label(node)),
          el("div", "algo-node-sub", subtitle(node)),
        );
        for (const port of type.ports) {
          const arrow = portSide(node, port.key) === "right" ? "→" : "↓";
          const dot = el("span", "algo-port", port.key === "next" ? arrow : port.label);
          dot.dataset.port = port.key;
          dot.dataset.side = portSide(node, port.key);
          dot.setAttribute("role", "button");
          dot.title = `Выход «${port.label}»: тяните к блоку, чтобы связать`;
          if (!findEdge(node.id, port.key)) {
            dot.classList.add(type.open ? "is-open" : "is-free");
            if (type.open) dot.title = `Выход «${port.label}» пуст: диалог закрыт. Тяните к блоку, чтобы связать`;
          }
          if (state.link && state.link.from === node.id && state.link.port === port.key) dot.classList.add("is-armed");
          box.append(dot);
        }
        return box;
      }),
    );
  }

  function drawEdges() {
    const groups = [];
    for (const edge of state.doc.edges) {
      const source = nodeById(edge.from);
      const target = nodeById(edge.to);
      if (!source || !target) continue;
      const from = outAnchor(source, edge.port);
      const path = curve(from, inAnchor(from, target));
      const group = document.createElementNS(SVG_NS, "g");
      group.setAttribute("class", "algo-edge-group");
      group.dataset.from = edge.from;
      group.dataset.port = edge.port;
      const selected =
        state.selection &&
        state.selection.kind === "edge" &&
        state.selection.from === edge.from &&
        state.selection.port === edge.port;
      if (selected) group.classList.add("is-selected");
      if (state.report.idle.has(edge.from)) group.classList.add("is-dim");
      const line = document.createElementNS(SVG_NS, "path");
      line.setAttribute("class", "algo-edge");
      line.setAttribute("d", path);
      line.setAttribute("marker-end", `url(#${selected ? "algo-arrow-on" : "algo-arrow"})`);
      const hit = document.createElementNS(SVG_NS, "path");
      hit.setAttribute("class", "algo-edge-hit");
      hit.setAttribute("d", path);
      group.append(line, hit);
      groups.push(group);
    }
    edgeLayer.replaceChildren(...groups);
  }

  function drawIssues() {
    const list = $("#algo-issues");
    const rows = [
      ...state.report.errors.map((issue) => ({ ...issue, warn: false })),
      ...state.report.warnings.map((issue) => ({ ...issue, warn: true })),
    ];
    list.replaceChildren(
      ...rows.slice(0, 8).map((issue) => {
        const item = el("li");
        const button = el("button", issue.warn ? "is-warn" : "", issue.text);
        button.type = "button";
        if (issue.node) button.addEventListener("click", () => focusNode(issue.node));
        else button.disabled = true;
        item.append(button);
        return item;
      }),
    );
  }

  function drawState() {
    const dirty = isDirty();
    const errors = state.report.errors.length;
    const bar = $("#algo-save");
    bar.classList.toggle("is-dirty", dirty);
    $("#algo-state").textContent = dirty ? "Есть несохранённые изменения" : "Изменений нет";
    $("#algo-state-note").textContent = errors
      ? `Ошибок в схеме: ${errors} — сохранить нельзя`
      : state.data.own
        ? `У ${state.data.name} свой вариант`
        : `${state.data.name} идёт по варианту по умолчанию`;
    $("#algo-submit").disabled = !dirty || errors > 0;
    $("#algo-revert").disabled = !dirty;
    $("#algo-share").disabled = errors > 0;
    $("#algo-follow").disabled = !state.data.own;
    $("#algo-follow").title = state.data.own
      ? `Снять свой вариант: ${state.data.name} пойдёт по варианту по умолчанию`
      : `${state.data.name} уже идёт по варианту по умолчанию`;
    for (const button of document.querySelectorAll(".algo-zoom [data-zoom]")) {
      if (button.dataset.zoom === "undo") button.disabled = !state.undo.length;
      if (button.dataset.zoom === "redo") button.disabled = !state.redo.length;
    }
    for (const chip of document.querySelectorAll(".algo-chip")) {
      const type = state.blocks[chip.dataset.type];
      chip.disabled = type.entry && state.doc.nodes.some((node) => node.type === type.key);
    }
  }

  function refresh(options = {}) {
    state.report = analyze(state.doc);
    drawNodes();
    drawEdges();
    drawIssues();
    drawState();
    if (options.inspector !== false) drawInspector();
    if (options.params !== false) drawParams();
    if (!state.drag && !state.pan && state.selection?.kind === "node") {
      keepNodeVisible(nodeById(state.selection.id));
    }
  }

  function focusNode(id) {
    const node = nodeById(id);
    if (!node) return;
    state.selection = { kind: "node", id };
    refresh({ params: false });
  }

  function keepNodeVisible(node) {
    if (!node) return;
    const box = stage.getBoundingClientRect();
    const k = state.view.k;
    const cx = node.x + NODE_W / 2;
    const cy = node.y + NODE_H / 2;
    const visible =
      node.x * k + state.view.x >= 20 &&
      (node.x + NODE_W) * k + state.view.x <= box.width - 20 &&
      node.y * k + state.view.y >= 20 &&
      (node.y + NODE_H) * k + state.view.y <= box.height - 20;
    if (!visible) {
      state.view = { k, x: box.width / 2 - cx * k, y: box.height / 2 - cy * k };
      applyView();
    }
  }

  /* ---------- Палитра и вкладки ---------- */

  function drawPalette() {
    const holder = $("#algo-palette");
    holder.replaceChildren();
    for (const [group, title] of paletteGroups()) {
      holder.append(el("p", "algo-group-label", title));
      for (const type of state.data.catalog.blocks.filter((item) => item.group === group)) {
        const chip = el("button", "algo-chip", type.title);
        chip.type = "button";
        chip.draggable = true;
        chip.dataset.type = type.key;
        chip.dataset.group = type.group;
        chip.title = type.hint;
        chip.addEventListener("click", () => addBlock(type.key));
        chip.addEventListener("dragstart", (event) => {
          event.dataTransfer.setData("text/x-algo-block", type.key);
          event.dataTransfer.effectAllowed = "copy";
        });
        holder.append(chip);
      }
    }
  }

  function drawTabs() {
    const tabs = $("#algo-tabs");
    tabs.replaceChildren(
      ...peers().map((carrier) => {
        const link = el("a");
        link.href = `/company/${encodeURIComponent(carrier.id)}/algorithm`;
        if (carrier.id === state.companyId) {
          link.className = "is-current";
          link.setAttribute("aria-current", "page");
        }
        const swatch = el("span", "sw");
        swatch.style.background = carrier.color;
        link.append(swatch, el("span", "", carrier.name), el("small", "", carrier.own ? "свой" : "по умолчанию"));
        return link;
      }),
    );
    const chip = $("#algo-variant");
    chip.hidden = false;
    chip.textContent = state.data.own ? "свой вариант" : "вариант по умолчанию";
    chip.classList.toggle("is-warn", state.data.own);
    const copy = $("#algo-copy");
    copy.replaceChildren(new Option("…", ""));
    for (const carrier of peers()) {
      if (carrier.id !== state.companyId) copy.append(new Option(carrier.name, `carrier:${carrier.id}`));
    }
    copy.append(new Option("варианта по умолчанию", "default"), new Option("встроенной схемы", "builtin"));
    document.title = `tksim · алгоритм ${state.data.name}`;
    drawSide();
  }

  /** Шапка и подписи страницы под сторону схемы: ТК или экспедитор. */
  function drawSide() {
    const forwarder = isForwarder();
    for (const link of document.querySelectorAll(".top .nav-link")) {
      const href = link.getAttribute("href");
      if (href !== "/algorithm" && href !== FORWARDER_TEXT.nav) continue;
      if ((href === FORWARDER_TEXT.nav) === forwarder) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    }
    const hasParams = state.data.catalog.params.length > 0;
    const paramsTitle = forwarder ? "Параметры экспедитора" : "Параметры ТК";
    const toggle = $("#algo-params-toggle");
    toggle.hidden = !hasParams;
    toggle.textContent = paramsTitle;
    toggle.title = forwarder
      ? "Показать или скрыть общие числа этого экспедитора"
      : "Показать или скрыть общие числа этой ТК";
    const paramsHead = document.querySelector("#algo-params-panel h2");
    if (paramsHead) paramsHead.textContent = paramsTitle;
    const paramsNote = document.querySelector("#algo-params-panel .algo-note");
    if (paramsNote) {
      paramsNote.textContent = forwarder
        ? "Общие числа этого экспедитора: новые диалоги, отказы «низкая ставка», первый опрос и выбор готовой ТК."
        : "Общие числа этой ТК. Маржу машины используют все её решения: ответ на запрос ставки и на ставку, свой груз и общий лот.";
    }
    if (!hasParams && state.paramsOpen) {
      state.paramsOpen = false;
      layoutInspector();
    }
    if (!forwarder) return;
    $("#algo-tabs").setAttribute("aria-label", FORWARDER_TEXT.tabs);
    const lead = document.querySelector(".algo-lead");
    lead.textContent = FORWARDER_TEXT.lead;
    lead.title = FORWARDER_TEXT.lead;
    $("#algo-share").title = FORWARDER_TEXT.share;
    $("#algo-copy").setAttribute("aria-label", "Скопировать схему");
  }

  function addBlock(type, at) {
    const kind = state.blocks[type];
    if (kind.entry && state.doc.nodes.some((node) => node.type === type)) return;
    const box = stage.getBoundingClientRect();
    let x = at ? at.x - NODE_W / 2 : (box.width / 2 - state.view.x) / state.view.k - NODE_W / 2;
    let y = at ? at.y - NODE_H / 2 : (box.height / 2 - state.view.y) / state.view.k - NODE_H / 2;
    x = snap(x);
    y = snap(y);
    const taken = () =>
      state.doc.nodes.some((node) => Math.abs(node.x - x) < NODE_W && Math.abs(node.y - y) < NODE_H);
    while (taken()) {
      x += GRID * 2;
      y += GRID * 2;
    }
    const id = newId();
    mutate(() => {
      state.doc.nodes.push({
        id,
        type,
        x,
        y,
        title: "",
        flip: false,
        params: Object.fromEntries(kind.params.map((spec) => [spec.key, spec.default])),
      });
      state.selection = { kind: "node", id };
    });
    setMessage("");
  }

  function removeSelection() {
    const selection = state.selection;
    if (!selection) return;
    if (selection.kind === "edge") {
      mutate(() => {
        state.doc.edges = state.doc.edges.filter(
          (edge) => !(edge.from === selection.from && edge.port === selection.port),
        );
        state.selection = null;
      });
      return;
    }
    // Вход «Экспедитор назвал ставку» не удаляется: без него схема не работает.
    const kept = selectedIds().filter((id) => (nodeById(id) || {}).type === "start");
    const gone = new Set(selectedIds().filter((id) => nodeById(id) && !kept.includes(id)));
    if (!gone.size) return;
    mutate(() => {
      state.doc.nodes = state.doc.nodes.filter((item) => !gone.has(item.id));
      state.doc.edges = state.doc.edges.filter((edge) => !gone.has(edge.from) && !gone.has(edge.to));
      selectNodes(kept);
    });
    if (kept.length) setMessage(`Вход «${state.blocks.start.title}» остался: с него начинается решение.`, "info");
  }

  function connect(from, port, to) {
    const source = nodeById(from);
    const target = nodeById(to);
    if (!source || !target || source === target) return false;
    if (block(target).entry) {
      setMessage(`Во вход «${label(target)}» связь вести нельзя: с него решение начинается`, "err");
      return false;
    }
    const current = findEdge(from, port);
    if (current && current.to === to) return true;
    mutate(() => {
      state.doc.edges = state.doc.edges.filter((edge) => !(edge.from === from && edge.port === port));
      state.doc.edges.push({ from, port, to });
      state.selection = { kind: "edge", from, port };
    });
    setMessage("");
    return true;
  }

  /* ---------- Свойства блока ---------- */

  function numberField(spec, value, onChange, inherited) {
    const field = el("div", "algo-field");
    const row = el("div", "algo-row");
    const id = `f-${spec.key}-${Math.random().toString(36).slice(2, 7)}`;
    const caption = el("label", "", spec.label);
    caption.htmlFor = id;
    const wrap = el("span", "unit-input");
    const input = el("input");
    input.id = id;
    input.type = "number";
    input.step = spec.kind === "integer" ? "1" : "any";
    if (spec.minimum !== null) input.min = String(spec.minimum);
    wrap.append(input);
    if (spec.unit) wrap.append(el("i", "", spec.unit));
    row.append(caption, wrap);
    field.append(row);
    const read = () => {
      if (input.value.trim() === "") return NaN;
      return Number(input.value);
    };
    const check = (next) => field.classList.toggle("is-invalid", Boolean(numberProblem(next, spec)));
    input.addEventListener("input", () => {
      const next = read();
      check(next);
      onChange(next);
    });
    if (spec.inherit) {
      const toggle = el("label", "algo-check");
      const box = el("input");
      box.type = "checkbox";
      box.checked = value === null;
      toggle.append(box, el("span", "", `как в настройках компании: ${num(inherited)} ${spec.unit}`));
      const sync = () => {
        input.disabled = box.checked;
        wrap.classList.toggle("is-off", box.checked);
        if (box.checked) {
          input.value = String(inherited);
          field.classList.remove("is-invalid");
        }
      };
      box.addEventListener("change", () => {
        sync();
        onChange(box.checked ? null : Number(input.value));
      });
      input.value = String(value === null ? inherited : value);
      sync();
      field.append(toggle);
    } else {
      input.value = typeof value === "number" && Number.isFinite(value) ? String(value) : "";
      check(value);
    }
    if (spec.hint) field.append(el("p", "algo-hint", spec.hint));
    return field;
  }

  /** Правка из поля ввода: одна запись в истории на всё время, пока курсор в поле. */
  function typed(change) {
    if (!state.typing) {
      remember();
      state.typing = true;
    }
    change();
    refresh({ inspector: false, params: false });
  }

  /* Правая колонка занимает место, только пока выбран блок или связь либо открыты параметры ТК. */
  function layoutInspector() {
    $("#algo-node-panel").hidden = !state.selection;
    $("#algo-params-panel").hidden = !state.paramsOpen;
    $("#algo-shell").classList.toggle("has-inspector", Boolean(state.selection) || state.paramsOpen);
    const toggle = $("#algo-params-toggle");
    toggle.setAttribute("aria-expanded", String(state.paramsOpen));
    toggle.classList.toggle("is-on", state.paramsOpen);
  }

  function setParamsOpen(open) {
    state.paramsOpen = open;
    try {
      localStorage.setItem(PARAMS_OPEN_KEY, open ? "1" : "0");
    } catch (error) {
      /* Без хранилища панель просто откроется закрытой в следующий раз. */
    }
    layoutInspector();
  }

  function drawInspector() {
    const holder = $("#algo-node-form");
    holder.replaceChildren();
    layoutInspector();
    const selection = state.selection;
    if (!selection) return;
    if (selection.kind === "edge") {
      const edge = findEdge(selection.from, selection.port);
      const source = edge && nodeById(edge.from);
      const target = edge && nodeById(edge.to);
      if (!edge || !source || !target) return;
      const port = block(source).ports.find((item) => item.key === edge.port);
      holder.append(
        el("p", "algo-hint is-head", `Связь: «${label(source)}» — выход «${port.label}» → «${label(target)}».`),
      );
      const remove = el("button", "btn-ghost algo-danger", "Удалить связь");
      remove.type = "button";
      remove.addEventListener("click", removeSelection);
      const actions = el("div", "algo-actions");
      actions.append(remove);
      holder.append(actions);
      return;
    }
    if (selection.kind === "nodes") {
      holder.append(
        el("p", "algo-hint is-head", `Выбрано блоков: ${selection.ids.length}. Тяните любой из них, чтобы переставить все; стрелки сдвигают на шаг сетки.`),
      );
      const remove = el("button", "btn-ghost algo-danger", "Удалить блоки");
      remove.type = "button";
      remove.addEventListener("click", removeSelection);
      const actions = el("div", "algo-actions");
      actions.append(remove);
      holder.append(actions);
      return;
    }
    const node = nodeById(selection.id);
    if (!node) return;
    const type = block(node);

    const head = el("p", "algo-hint is-head");
    head.append(el("b", "", `${groupLabel(type.group)} · `), type.hint);
    holder.append(head);

    const titleField = el("div", "algo-field");
    const titleLabel = el("label", "", "Подпись");
    const title = el("input");
    title.type = "text";
    title.maxLength = 80;
    title.id = "algo-title";
    title.placeholder = type.title;
    title.value = node.title;
    titleLabel.htmlFor = title.id;
    title.addEventListener("input", () => typed(() => (node.title = title.value)));
    titleField.append(titleLabel, title);
    holder.append(titleField);

    for (const spec of type.params) {
      if (!active(node, spec)) continue;
      if (spec.kind === "choice") {
        // От этой настройки зависят другие поля блока: после выбора форма рисуется заново.
        const dependents = type.params.filter((item) => item.when && item.when.key === spec.key);
        const field = el("div", "algo-field");
        const caption = el("label", "", spec.label);
        const select = el("select");
        select.id = `algo-${spec.key}`;
        caption.htmlFor = select.id;
        for (const choice of spec.choices) select.append(new Option(choice.label, choice.value));
        select.value = node.params[spec.key];
        select.addEventListener("change", () =>
          mutate(
            () => {
              node.params[spec.key] = select.value;
              for (const item of dependents) if (!active(node, item)) node.params[item.key] = item.default;
            },
            { inspector: dependents.length > 0, params: false },
          ),
        );
        field.append(caption, select);
        holder.append(field);
        continue;
      }
      holder.append(
        numberField(
          spec,
          node.params[spec.key],
          (value) => typed(() => (node.params[spec.key] = value)),
          spec.inherit ? state.data.policy[spec.inherit] : null,
        ),
      );
    }

    if (type.ports.length) {
      holder.append(el("p", "algo-group-label", "Выходы"));
      const list = el("ul", "algo-links");
      for (const port of type.ports) {
        const edge = findEdge(node.id, port.key);
        const target = edge && nodeById(edge.to);
        const row = el("li");
        const portClass = port.key === "yes" ? "is-yes" : port.key === "no" ? "is-no" : "";
        row.append(el("b", portClass, port.key === "next" ? "далее" : port.label));
        const unlinked = type.open ? "пусто — диалог закрыт" : "не подключён";
        const where = el("span", target || type.open ? "" : "is-free", target ? label(target) : unlinked);
        row.append(where);
        if (edge) {
          const cut = el("button", "btn-ghost", "×");
          cut.type = "button";
          cut.title = "Убрать связь";
          cut.addEventListener("click", () =>
            mutate(() => {
              state.doc.edges = state.doc.edges.filter((item) => item !== edge);
            }),
          );
          row.append(cut);
        }
        list.append(row);
      }
      holder.append(list);
    }

    const actions = el("div", "algo-actions");
    if (type.ports.length === 2) {
      const flip = el("button", "btn-ghost", node.flip ? "«Да» вправо, «нет» вниз" : "«Да» вниз, «нет» вправо");
      flip.type = "button";
      flip.title = "Поменять выходы местами на рисунке. На решение не влияет";
      flip.addEventListener("click", () => mutate(() => (node.flip = !node.flip)));
      actions.append(flip);
    } else if (flippable(node)) {
      const side = el("div", "algo-field");
      const caption = el("label", "", "Выход «далее»");
      caption.htmlFor = "algo-exit-side";
      side.append(caption);
      const select = el("select");
      select.id = "algo-exit-side";
      for (const [value, text] of [["down", "вниз"], ["right", "вправо"]]) {
        const option = el("option", "", text);
        option.value = value;
        select.append(option);
      }
      select.value = portSide(node, "next");
      select.title = "Куда на рисунке смотрит выход блока. На решение не влияет";
      select.addEventListener("change", () =>
        mutate(() => {
          if (select.value !== portSide(node, "next")) node.flip = !node.flip;
        }),
      );
      side.append(select);
      holder.append(side);
    }
    const remove = el("button", "btn-ghost algo-danger", "Удалить блок");
    remove.type = "button";
    remove.disabled = node.type === "start";
    if (remove.disabled) remove.title = "С этого входа начинается решение: без него схема не работает";
    remove.addEventListener("click", removeSelection);
    actions.append(remove);
    holder.append(actions);
  }

  /* ---------- Параметры ТК ---------- */

  function drawParams() {
    const holder = $("#algo-params");
    holder.replaceChildren();
    if (state.data.daily_agent) {
      const note = el("p", "algo-hint is-head");
      const link = el("a", "", "журнал решений");
      link.href = `/company/${encodeURIComponent(state.companyId)}`;
      note.append(
        el("b", "", "Дневной агент. "),
        "По вечерам он меняет числа этой схемы — параметры ТК и числа блоков — и записывает их сюда же: ",
        link,
        ".",
      );
      holder.append(note);
    }
    let group = "";
    for (const spec of state.data.catalog.params) {
      if (spec.group !== group) {
        group = spec.group;
        holder.append(el("p", "algo-group-label", group));
      }
      if (spec.kind === "choice") {
        const field = el("div", "algo-field");
        const caption = el("label", "", spec.label);
        const select = el("select");
        select.id = `algo-param-${spec.key}`;
        caption.htmlFor = select.id;
        for (const choice of spec.choices) select.append(new Option(choice.label, choice.value));
        select.value = state.doc.params[spec.key];
        select.addEventListener("change", () =>
          mutate(() => (state.doc.params[spec.key] = select.value), { inspector: false, params: false }),
        );
        field.append(caption, select);
        if (spec.hint) field.append(el("p", "algo-hint", spec.hint));
        holder.append(field);
        continue;
      }
      if (spec.kind === "flag") {
        const field = el("div", "algo-field");
        const row = el("label", "algo-flag");
        const box = el("input");
        box.type = "checkbox";
        box.checked = Boolean(state.doc.params[spec.key]);
        box.addEventListener("change", () =>
          mutate(() => (state.doc.params[spec.key] = box.checked), { inspector: false, params: false }),
        );
        row.append(box, el("span", "", spec.label));
        field.append(row);
        if (spec.hint) field.append(el("p", "algo-hint", spec.hint));
        holder.append(field);
        continue;
      }
      holder.append(
        numberField(spec, state.doc.params[spec.key], (value) => typed(() => (state.doc.params[spec.key] = value))),
      );
    }
  }

  /* ---------- Мышь на холсте ---------- */

  function nodeUnder(event) {
    const hit = document.elementFromPoint(event.clientX, event.clientY);
    const box = hit && hit.closest ? hit.closest(".algo-node") : null;
    return box ? nodeById(box.dataset.id) : null;
  }

  function markTarget(node) {
    for (const box of nodeLayer.querySelectorAll(".algo-node.is-target")) box.classList.remove("is-target");
    if (!node) return;
    const box = nodeLayer.querySelector(`.algo-node[data-id="${CSS.escape(node.id)}"]`);
    if (box) box.classList.add("is-target");
  }

  function stopLink() {
    state.link = null;
    ghost.hidden = true;
    stage.classList.remove("is-linking");
    help.textContent = HELP_TEXT;
    help.classList.remove("is-on");
    markTarget(null);
  }

  function armLink(from, port) {
    state.link = { from, port, armed: true };
    stage.classList.add("is-linking");
    help.textContent = "Нажмите блок, в который ведёт выход. Esc — отмена.";
    help.classList.add("is-on");
    drawNodes();
  }

  stage.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    const target = event.target;
    if (target.closest(".algo-zoom") || target.closest(".algo-issues")) return;
    stage.focus({ preventScroll: true });
    state.typing = false;
    const port = target.closest(".algo-port");
    const box = target.closest(".algo-node");
    if (state.link && state.link.armed) {
      const { from, port: armed } = state.link;
      stopLink();
      if (box && !port) {
        connect(from, armed, box.dataset.id);
        refresh();
        event.preventDefault();
        return;
      }
      refresh({ params: false });
      if (!port) return;
    }
    if (port && box) {
      state.link = { from: box.dataset.id, port: port.dataset.port, armed: false, moved: false, x: event.clientX, y: event.clientY };
      stage.setPointerCapture(event.pointerId);
      stage.classList.add("is-linking");
      event.preventDefault();
      return;
    }
    if (box) {
      const node = nodeById(box.dataset.id);
      const at = toWorld(event);
      const extend = event.ctrlKey || event.metaKey || event.shiftKey;
      const grouped = isSelected(node.id) && selectedIds().length > 1;
      if (extend) {
        // Ctrl / Shift + клик: добавить блок к выделению или снять его.
        selectNodes(isSelected(node.id) ? selectedIds().filter((id) => id !== node.id) : [...selectedIds(), node.id]);
        refresh({ params: false });
        event.preventDefault();
        if (!isSelected(node.id)) return;
      } else if (!grouped) {
        state.selection = { kind: "node", id: node.id };
      }
      state.drag = {
        id: node.id,
        dx: at.x - node.x,
        dy: at.y - node.y,
        moved: false,
        x: event.clientX,
        y: event.clientY,
        // Клик без сдвига по блоку группы оставляет выбранным только его.
        collapse: grouped && !extend,
        origin: selectedIds().map((id) => ({ id, x: nodeById(id).x, y: nodeById(id).y })),
      };
      stage.setPointerCapture(event.pointerId);
      refresh({ params: false });
      event.preventDefault();
      return;
    }
    const edge = target.closest(".algo-edge-group");
    if (edge) {
      state.selection = { kind: "edge", from: edge.dataset.from, port: edge.dataset.port };
      refresh({ params: false });
      return;
    }
    if (event.ctrlKey || event.metaKey || event.shiftKey) {
      // Ctrl / Shift + протяжка по пустому месту: рамка. Блоки в рамке добавляются к выделению.
      const box = stage.getBoundingClientRect();
      state.lasso = { x: event.clientX - box.left, y: event.clientY - box.top, base: selectedIds() };
      stage.setPointerCapture(event.pointerId);
      stage.classList.add("is-lasso");
      event.preventDefault();
      return;
    }
    if (state.selection) {
      state.selection = null;
      refresh({ params: false });
    }
    state.pan = { x: event.clientX, y: event.clientY, viewX: state.view.x, viewY: state.view.y };
    stage.setPointerCapture(event.pointerId);
    stage.classList.add("is-panning");
  });

  stage.addEventListener("pointermove", (event) => {
    if (state.drag) {
      const drag = state.drag;
      if (!drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 4) return;
      const node = nodeById(drag.id);
      if (!node) return;
      if (!drag.moved) {
        remember();
        drag.moved = true;
      }
      const at = toWorld(event);
      const start = drag.origin.find((item) => item.id === node.id);
      const shiftX = snap(at.x - drag.dx) - start.x;
      const shiftY = snap(at.y - drag.dy) - start.y;
      for (const item of drag.origin) {
        const moving = nodeById(item.id);
        if (!moving) continue;
        moving.x = item.x + shiftX;
        moving.y = item.y + shiftY;
        const box = nodeLayer.querySelector(`.algo-node[data-id="${CSS.escape(item.id)}"]`);
        if (box) {
          box.style.left = `${moving.x}px`;
          box.style.top = `${moving.y}px`;
        }
      }
      drawEdges();
      return;
    }
    if (state.lasso) {
      const lasso = state.lasso;
      const box = stage.getBoundingClientRect();
      const left = Math.min(lasso.x, event.clientX - box.left);
      const top = Math.min(lasso.y, event.clientY - box.top);
      const width = Math.abs(event.clientX - box.left - lasso.x);
      const height = Math.abs(event.clientY - box.top - lasso.y);
      lassoBox.hidden = false;
      lassoBox.style.left = `${left}px`;
      lassoBox.style.top = `${top}px`;
      lassoBox.style.width = `${width}px`;
      lassoBox.style.height = `${height}px`;
      const { x, y, k } = state.view;
      const frame = { left: (left - x) / k, top: (top - y) / k, right: (left + width - x) / k, bottom: (top + height - y) / k };
      const inside = state.doc.nodes
        .filter(
          (node) =>
            node.x < frame.right && node.x + NODE_W > frame.left && node.y < frame.bottom && node.y + NODE_H > frame.top,
        )
        .map((node) => node.id);
      selectNodes([...lasso.base, ...inside]);
      for (const item of nodeLayer.querySelectorAll(".algo-node")) {
        item.classList.toggle("is-selected", isSelected(item.dataset.id));
      }
      return;
    }
    if (state.link && !state.link.armed) {
      const link = state.link;
      if (!link.moved && Math.hypot(event.clientX - link.x, event.clientY - link.y) < 4) return;
      link.moved = true;
      const source = nodeById(link.from);
      if (!source) return;
      const from = outAnchor(source, link.port);
      const at = toWorld(event);
      const over = nodeUnder(event);
      const valid = over && over.id !== source.id && !block(over).entry ? over : null;
      const to = valid ? inAnchor(from, valid) : { x: at.x, y: at.y, side: "free" };
      ghost.setAttribute("d", curve(from, to));
      ghost.hidden = false;
      markTarget(valid);
      return;
    }
    if (state.pan) {
      state.view.x = state.pan.viewX + event.clientX - state.pan.x;
      state.view.y = state.pan.viewY + event.clientY - state.pan.y;
      applyView();
    }
  });

  function release(event) {
    if (stage.hasPointerCapture(event.pointerId)) stage.releasePointerCapture(event.pointerId);
    if (state.drag) {
      const { moved, collapse, id } = state.drag;
      state.drag = null;
      if (moved) refresh();
      else if (collapse && event.type === "pointerup") {
        state.selection = { kind: "node", id };
        refresh({ params: false });
      }
      return;
    }
    if (state.lasso) {
      state.lasso = null;
      lassoBox.hidden = true;
      stage.classList.remove("is-lasso");
      refresh({ params: false });
      return;
    }
    if (state.link && !state.link.armed) {
      const link = state.link;
      if (!link.moved) {
        armLink(link.from, link.port);
        return;
      }
      const over = event.type === "pointerup" ? nodeUnder(event) : null;
      stopLink();
      if (over) connect(link.from, link.port, over.id);
      refresh();
      return;
    }
    if (state.pan) {
      state.pan = null;
      stage.classList.remove("is-panning");
    }
  }
  stage.addEventListener("pointerup", release);
  stage.addEventListener("pointercancel", release);

  stage.addEventListener(
    "wheel",
    (event) => {
      event.preventDefault();
      const box = stage.getBoundingClientRect();
      zoomAt(event.deltaY < 0 ? 1.1 : 1 / 1.1, { x: event.clientX - box.left, y: event.clientY - box.top });
    },
    { passive: false },
  );

  stage.addEventListener("dragover", (event) => {
    if ([...event.dataTransfer.types].includes("text/x-algo-block")) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    }
  });
  stage.addEventListener("drop", (event) => {
    const type = event.dataTransfer.getData("text/x-algo-block");
    if (!type || !state.blocks[type]) return;
    event.preventDefault();
    addBlock(type, toWorld(event));
  });

  document.querySelector(".algo-zoom").addEventListener("click", (event) => {
    const button = event.target.closest("[data-zoom]");
    if (!button) return;
    const action = button.dataset.zoom;
    if (action === "in") zoomAt(1.2);
    else if (action === "out") zoomAt(1 / 1.2);
    else if (action === "fit") fitView();
    else if (action === "undo") travel(state.undo, state.redo);
    else if (action === "redo") travel(state.redo, state.undo);
  });

  document.addEventListener("focusin", () => {
    state.typing = false;
  });

  document.addEventListener("keydown", (event) => {
    const field = event.target instanceof HTMLElement && event.target.matches("input, select, textarea");
    const command = event.ctrlKey || event.metaKey;
    if (command && event.key.toLowerCase() === "s") {
      event.preventDefault();
      save();
      return;
    }
    if (event.key === "Escape") {
      if (state.confirm) closeConfirm();
      else if (state.link) {
        stopLink();
        refresh({ params: false });
      }
      return;
    }
    if (field) return;
    if (command && event.key.toLowerCase() === "z") {
      event.preventDefault();
      if (event.shiftKey) travel(state.redo, state.undo);
      else travel(state.undo, state.redo);
      return;
    }
    if (command && event.key.toLowerCase() === "y") {
      event.preventDefault();
      travel(state.redo, state.undo);
      return;
    }
    if (event.key === "Delete" || event.key === "Backspace") {
      if (state.selection) {
        event.preventDefault();
        removeSelection();
      }
      return;
    }
    if (command && event.key.toLowerCase() === "a") {
      event.preventDefault();
      selectNodes(state.doc.nodes.map((node) => node.id));
      refresh({ params: false });
      return;
    }
    const step = { ArrowLeft: [-GRID, 0], ArrowRight: [GRID, 0], ArrowUp: [0, -GRID], ArrowDown: [0, GRID] }[event.key];
    if (step && selectedIds().length) {
      event.preventDefault();
      mutate(
        () => {
          for (const id of selectedIds()) {
            const node = nodeById(id);
            node.x += step[0];
            node.y += step[1];
          }
        },
        { inspector: false, params: false },
      );
    }
  });

  /* ---------- Варианты: сохранить, по умолчанию, копия ---------- */

  function closeConfirm() {
    state.confirm = null;
    $("#algo-confirm").hidden = true;
  }

  function ask(text, action) {
    state.confirm = action;
    $("#algo-confirm-text").textContent = text;
    $("#algo-confirm").hidden = false;
    $("#algo-confirm-yes").focus();
  }
  $("#algo-confirm-no").addEventListener("click", closeConfirm);
  $("#algo-confirm-x").addEventListener("click", closeConfirm);
  $("#algo-confirm-yes").addEventListener("click", () => {
    const action = state.confirm;
    closeConfirm();
    if (action) action();
  });

  /** Ответ сервера: { status, data } при успехе, { status, detail } при отказе, status 0 — сервер недоступен. */
  async function request(method, url, body) {
    let response;
    try {
      response = await fetch(url, {
        method,
        headers: body === undefined ? {} : { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (_error) {
      return { status: 0, detail: "Сервер недоступен" };
    }
    if (!response.ok) {
      let detail = "Не удалось выполнить запрос";
      try {
        const payload = await response.json();
        if (typeof payload.detail === "string") detail = payload.detail;
      } catch (_error) {
        /* ответ без JSON — остаётся общий текст */
      }
      return { status: response.status, detail };
    }
    return { status: response.status, data: await response.json() };
  }

  async function send(method, url, body) {
    const answer = await request(method, url, body);
    if (answer.data === undefined) {
      setMessage(answer.detail, "err");
      return null;
    }
    return answer.data;
  }

  /* ---------- Схему изменили на сервере: дневной агент или другая вкладка ---------- */

  /** Числа, которые изменились на сервере и не тронуты в редакторе, подставляются в рабочую схему. */
  function adoptNumbers(base, theirs) {
    let taken = 0;
    for (const spec of state.data.catalog.params) {
      const key = spec.key;
      if (state.doc.params[key] === base.params[key] && theirs.params[key] !== base.params[key]) {
        state.doc.params[key] = theirs.params[key];
        taken += 1;
      }
    }
    const before = new Map(base.nodes.map((node) => [node.id, node]));
    const after = new Map(theirs.nodes.map((node) => [node.id, node]));
    for (const node of state.doc.nodes) {
      const was = before.get(node.id);
      const now = after.get(node.id);
      if (!was || !now || was.type !== node.type || now.type !== node.type) continue;
      for (const spec of block(node).params) {
        if (node.params[spec.key] === was.params[spec.key] && now.params[spec.key] !== was.params[spec.key]) {
          node.params[spec.key] = now.params[spec.key];
          taken += 1;
        }
      }
    }
    return taken;
  }

  /** Новая схема с сервера. Без своих правок редактор просто показывает её; с правками — вливает её числа. */
  function absorb(data) {
    const who = data.daily_agent ? "дневной агент" : "другая вкладка";
    if (!isDirty()) {
      const selection = state.selection;
      const ids = selectedIds();
      show(data, { keepView: true });
      if (ids.length) {
        selectNodes(ids.filter((id) => nodeById(id)));
        refresh({ params: false });
      } else if (selection?.kind === "edge" && findEdge(selection.from, selection.port)) {
        state.selection = selection;
        refresh({ params: false });
      }
      setMessage(`Схему ${data.name} изменил ${who}: на странице её новые числа.`, "info");
      return;
    }
    const base = normalize(state.data.algorithm);
    state.data = data;
    const theirs = normalize(data.algorithm);
    const taken = adoptNumbers(base, theirs);
    // Старые снимки содержат прежние числа сервера. Undo с новой revision
    // не должен незаметно вернуть их при следующем сохранении.
    state.undo = [];
    state.redo = [];
    state.saved = JSON.stringify(serialize(theirs));
    drawTabs();
    refresh();
    setMessage(
      taken
        ? `Схему ${data.name} изменил ${who}. Его новые числа (${taken}) подставлены в вашу правку — проверьте и сохраните.`
        : `Схему ${data.name} изменил ${who}. «Сохранить» запишет вашу версию поверх, «Отменить» покажет новую.`,
      "info",
    );
  }

  async function checkServer() {
    if (!state.data || document.hidden || state.drag || state.link || state.pan || state.confirm || state.typing) return;
    const answer = await request("GET", `/api/companies/${encodeURIComponent(state.companyId)}/algorithm`);
    if (!answer.data || !state.data || answer.data.id !== state.companyId) return;
    if (answer.data.revision !== state.data.revision) absorb(answer.data);
  }

  function show(data, options = {}) {
    state.data = data;
    state.companyId = data.id;
    state.blocks = Object.fromEntries(data.catalog.blocks.map((item) => [item.key, item]));
    state.doc = normalize(data.algorithm);
    state.saved = JSON.stringify(serialize(state.doc));
    state.undo = [];
    state.redo = [];
    state.selection = null;
    state.typing = false;
    stopLink();
    drawTabs();
    drawPalette();
    if (!options.keepView) fitView();
    refresh();
  }

  async function save() {
    if (!state.data || $("#algo-submit").disabled) return;
    const company = encodeURIComponent(state.companyId);
    const base = encodeURIComponent(state.data.revision || "");
    const answer = await request("POST", `/api/companies/${company}/algorithm?base=${base}`, serialize(state.doc));
    if (answer.status === 409) {
      // Пока схему правили, её числа записал дневной агент: забираем их и просим сохранить ещё раз.
      const fresh = await request("GET", `/api/companies/${company}/algorithm`);
      if (fresh.data) absorb(fresh.data);
      else setMessage(answer.detail, "err");
      return;
    }
    if (!answer.data) {
      setMessage(answer.detail, "err");
      return;
    }
    show(answer.data, { keepView: true });
    setMessage(`Сохранено. ${answer.data.name} идёт по этой схеме со следующего решения.`, "ok");
  }

  function names(ids) {
    return ids.map((id) => (peers().find((carrier) => carrier.id === id) || { name: id }).name).join(", ");
  }

  $("#algo-submit").addEventListener("click", save);
  $("#algo-revert").addEventListener("click", () => {
    if (!isDirty()) return;
    mutate(() => {
      state.doc = normalize(state.data.algorithm);
      state.selection = null;
    });
    setMessage("Возвращена сохранённая схема.", "info");
  });

  $("#algo-follow").addEventListener("click", () => {
    ask(
      `Снять свой вариант ${state.data.name}? Она пойдёт по варианту по умолчанию, несохранённые правки пропадут.`,
      async () => {
        const data = await send("DELETE", `/api/companies/${encodeURIComponent(state.companyId)}/algorithm`);
        if (!data) return;
        show(data);
        setMessage(`${data.name} идёт по варианту по умолчанию.`, "ok");
      },
    );
  });

  $("#algo-share").addEventListener("click", () => {
    if (state.report.errors.length) return;
    const others = peers().filter((carrier) => carrier.id !== state.companyId);
    const follow = [state.companyId, ...others.filter((carrier) => !carrier.own).map((carrier) => carrier.id)];
    const keep = others.filter((carrier) => carrier.own).map((carrier) => carrier.id);
    const what = state.data.catalog.params.length ? "эту схему и параметры" : "эту схему";
    let text = `Записать ${what} как вариант по умолчанию? По нему пойдут: ${names(follow)}.`;
    if (keep.length) text += ` Свой вариант останется у: ${names(keep)}.`;
    ask(text, async () => {
      const url = `/api/algorithm/default?company=${encodeURIComponent(state.companyId)}`;
      const data = await send("POST", url, serialize(state.doc));
      if (!data) return;
      show(data, { keepView: true });
      setMessage(`Вариант по умолчанию сохранён. По нему идут: ${names(data.applied_to)}.`, "ok");
    });
  });

  $("#algo-copy").addEventListener("change", async (event) => {
    const choice = event.target.value;
    event.target.value = "";
    if (!choice) return;
    let source;
    let from;
    if (choice === "default") {
      source = state.data.default;
      from = "Вариант по умолчанию";
    } else if (choice === "builtin") {
      source = state.data.builtin;
      from = "Встроенная схема";
    } else {
      const id = choice.slice("carrier:".length);
      const data = await send("GET", `/api/companies/${encodeURIComponent(id)}/algorithm`);
      if (!data) return;
      source = data.algorithm;
      from = `Схема и параметры ${data.name}`;
    }
    mutate(() => {
      state.doc = normalize(source);
      state.selection = null;
    });
    fitView();
    setMessage(
      isDirty()
        ? `${from}: скопировано. Сохраните, чтобы применить к ${state.data.name}.`
        : `${from}: совпадает с текущей схемой ${state.data.name}.`,
      "info",
    );
  });

  window.addEventListener("beforeunload", (event) => {
    if (state.doc && isDirty()) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.addEventListener("resize", applyView);
  // Дневной агент пишет числа в ту же схему: открытая страница подхватывает их сама.
  window.setInterval(checkServer, 10000);
  window.addEventListener("focus", checkServer);
  $("#algo-params-toggle").addEventListener("click", () => setParamsOpen(!state.paramsOpen));
  $("#algo-params-close").addEventListener("click", () => setParamsOpen(false));

  /* ---------- Старт ---------- */

  async function start() {
    const match = location.pathname.match(/^\/company\/(.+)\/algorithm\/?$/);
    if (!match) {
      location.replace("/algorithm");
      return;
    }
    const data = await send("GET", `/api/companies/${encodeURIComponent(decodeURIComponent(match[1]))}/algorithm`);
    if (data) show(data);
  }

  layoutInspector();
  applyView();
  start();
})();
