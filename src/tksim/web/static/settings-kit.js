/* Общий каркас страниц настроек: навигация, несохранённые правки, значения сценария, сохранение.
   Поле — элемент с data-key (путь через точку) и data-type: text | int | float | bool.
   Строка поля — .field, раздел — section.set-card с id. */
const SettingsKit = (() => {
  const KIND_LABEL = { carrier: "ТК", forwarder: "экспедитор" };

  function plural(count, one, few, many) {
    const tens = count % 100;
    const ones = count % 10;
    if (tens >= 11 && tens <= 14) return many;
    if (ones === 1) return one;
    if (ones >= 2 && ones <= 4) return few;
    return many;
  }

  function number(value, digits = 2) {
    return Number(value).toLocaleString("ru-RU", { maximumFractionDigits: digits });
  }

  function valueAt(data, key) {
    return key.split(".").reduce((node, part) => (node == null ? node : node[part]), data);
  }

  function setAt(root, key, value) {
    const parts = key.split(".");
    let node = root;
    for (const part of parts.slice(0, -1)) {
      if (!node[part] || typeof node[part] !== "object") node[part] = {};
      node = node[part];
    }
    node[parts[parts.length - 1]] = value;
  }

  function kindOf(input) {
    return input.dataset.type || "text";
  }

  /** Строка для сравнения: «15.0», «15» и 15 — одно и то же значение. */
  function normalize(kind, raw) {
    if (raw == null) return "";
    const text = String(raw).trim();
    if (kind === "text" || text === "") return text;
    const value = Number(text);
    return Number.isFinite(value) ? String(value) : text;
  }

  function readInput(input) {
    const kind = kindOf(input);
    const raw = input.value.trim();
    if (kind === "text") return raw;
    if (kind === "bool") return raw === "true";
    if (raw === "") return null;
    const value = Number(raw);
    if (!Number.isFinite(value)) return raw;
    return value;
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function create({ form, onChange, onSaved, onFill }) {
    const message = document.querySelector("#settings-message");
    const bar = document.querySelector(".set-bar");
    const barState = bar.querySelector(".set-bar-state");
    const barCustom = bar.querySelector(".set-bar-custom");
    const saveButton = bar.querySelector("[data-act='save']");
    const revertButton = bar.querySelector("[data-act='revert']");
    const scenarioButton = bar.querySelector("[data-act='scenario']");
    const scroller = document.querySelector(".set-main");
    let hasDefaults = false;
    let dirtyRows = 0;
    let busy = false;
    let saveUrl = "";
    let modelLock = false;
    let modelOn = false;
    let editHeld = false;
    const editorId = globalThis.crypto?.randomUUID?.() || `editor-${Date.now()}-${Math.random()}`;
    let editSequence = 0;
    let readEpoch = 0;
    let modelSource = null;
    let pageActive = true;
    let reconcileModel = false;

    form.noValidate = true;

    const inputs = () => [...form.querySelectorAll("[data-key]")].filter((input) => !input.disabled);
    const rowInputs = (row) => [...row.querySelectorAll("[data-key]")].filter((input) => !input.disabled);
    const current = (input) => normalize(kindOf(input), input.value);
    const isDirty = (input) => input.dataset.saved != null && current(input) !== input.dataset.saved;
    const isCustom = (input) => input.dataset.default != null && current(input) !== input.dataset.default;

    function setMessage(text, tone = "") {
      message.textContent = text;
      message.classList.toggle("is-ok", tone === "ok");
      message.classList.toggle("is-err", tone === "err");
      message.classList.toggle("is-info", tone === "info");
    }

    function shown(input, normalized) {
      if (input instanceof HTMLSelectElement) {
        const option = [...input.options].find((item) => item.value === normalized);
        return option ? option.textContent : normalized;
      }
      const value = kindOf(input) !== "text" && normalized !== "" ? number(normalized, 6) : normalized;
      const lead = input.dataset.note ? `${input.dataset.note} ` : "";
      const unit = input.dataset.unit ? ` ${input.dataset.unit}` : "";
      return `${lead}${value}${unit}`;
    }

    function noteOf(row) {
      let note = row.querySelector(".field-default");
      if (note) return note;
      note = el("p", "field-default");
      const button = el("button", "link-btn", "вернуть");
      button.type = "button";
      button.title = "Подставить значение из scenario.toml";
      button.addEventListener("click", () => {
        if (modelLock) return;
        for (const input of rowInputs(row)) {
          if (input.dataset.default != null) input.value = input.dataset.default;
        }
        refresh();
        rowInputs(row)[0]?.focus();
      });
      note.append("В сценарии: ", el("span"), " · ", button);
      (row.querySelector(".field-text") || row).append(note);
      return note;
    }

    function refresh() {
      let dirty = 0;
      let custom = 0;
      const perCard = new Map();
      for (const row of form.querySelectorAll(".field")) {
        const list = rowInputs(row);
        if (!list.length) continue;
        const rowDirty = list.some(isDirty);
        const differs = list.filter(isCustom);
        row.classList.toggle("is-dirty", rowDirty);
        row.classList.toggle(
          "is-invalid",
          list.some((input) => input.dataset.saved != null && !input.checkValidity()),
        );
        if (differs.length) {
          const note = noteOf(row);
          note.querySelector("span").textContent = differs
            .map((input) => shown(input, input.dataset.default))
            .join(", ");
          note.hidden = false;
          custom += 1;
        } else {
          const note = row.querySelector(".field-default");
          if (note) note.hidden = true;
        }
        if (rowDirty) {
          dirty += 1;
          const card = row.closest(".set-card");
          if (card) perCard.set(card.id, (perCard.get(card.id) || 0) + 1);
        }
      }
      dirtyRows = dirty;
      for (const link of document.querySelectorAll(".set-nav [data-section]")) {
        const badge = link.querySelector(".set-nav-dirty");
        const count = perCard.get(link.dataset.section) || 0;
        badge.hidden = count === 0;
        badge.textContent = String(count);
        badge.title = count ? `Не сохранено: ${count}` : "";
      }
      bar.classList.toggle("is-dirty", dirty > 0);
      barState.textContent = dirty
        ? `Не сохранено: ${dirty} ${plural(dirty, "поле", "поля", "полей")}`
        : "Изменений нет";
      barCustom.textContent = !hasDefaults
        ? ""
        : custom
          ? `Отличается от scenario.toml: ${custom} ${plural(custom, "поле", "поля", "полей")}`
          : "Всё как в scenario.toml";
      revertButton.disabled = dirty === 0 || modelLock;
      scenarioButton.disabled = !hasDefaults || custom === 0 || modelLock;
      saveButton.disabled = modelLock || busy;
      syncEditHold();
      if (onChange) onChange();
    }

    /** Несохранённые поля держат прогон. Нет полей — паузу редактора снимаем. */
    function syncEditHold() {
      if (!pageActive) return;
      const held = dirtyRows > 0;
      if (held === editHeld) return;
      postEditHold(held);
    }

    function postEditHold(held) {
      editHeld = held;
      const sequence = ++editSequence;
      fetch("/api/sim/editing", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ held, editor_id: editorId, sequence }),
        keepalive: true,
      }).then((response) => {
        if (!response.ok) throw new Error("edit hold failed");
      }).catch(() => {
        if (sequence === editSequence) editHeld = null;
      });
    }

    function serverDiffersFromSaved(data) {
      return inputs().some((input) => {
        const value = valueAt(data, input.dataset.key);
        if (value == null || input.dataset.saved == null) return false;
        return normalize(kindOf(input), value) !== input.dataset.saved;
      });
    }

    function setModelLock(locked) {
      modelLock = locked;
      form.inert = locked;
      form.classList.toggle("is-model-lock", locked);
      if (locked) setMessage("Модель переписывает параметры. Редактор откроется, когда она закончит.", "info");
      refresh();
    }

    /** Модель закончила: подставить её параметры и убрать несохранённый ввод, без перезагрузки. */
    async function reloadAfterModel({ preserveDirty = false } = {}) {
      if (!saveUrl) {
        setModelLock(false);
        return;
      }
      const token = ++readEpoch;
      const hadDirty = dirtyRows > 0;
      let response;
      try {
        response = await fetch(saveUrl);
      } catch {
        if (token !== readEpoch) return;
        setModelLock(false);
        setMessage("Сервер недоступен", "err");
        return;
      }
      if (token !== readEpoch) return;
      if (!response.ok) {
        setModelLock(false);
        setMessage("Не удалось прочитать параметры после модели", "err");
        return;
      }
      let data;
      try {
        data = await response.json();
      } catch {
        if (token === readEpoch) setModelLock(false);
        return;
      }
      if (token !== readEpoch) return;
      const changed = serverDiffersFromSaved(data);
      if (!preserveDirty || changed) fill(data);
      setModelLock(false);
      if (changed) setMessage("Модель записала новые параметры.", "info");
      else if (hadDirty && !preserveDirty) setMessage("Несохранённый ввод сброшен.", "info");
      else setMessage("");
    }

    function watchModel() {
      const connect = () => {
        if (!pageActive) return;
        const source = new EventSource("/api/stream?lite=1");
        modelSource = source;
        source.onmessage = (event) => {
          if (!pageActive || source !== modelSource) return;
          let payload;
          try {
            payload = JSON.parse(event.data);
          } catch {
            return;
          }
          const on = payload.daily_call != null;
          if (reconcileModel) {
            reconcileModel = false;
            modelOn = on;
            if (on) setModelLock(true);
            else reloadAfterModel({ preserveDirty: true });
            return;
          }
          if (on === modelOn) return;
          modelOn = on;
          if (on) setModelLock(true);
          else reloadAfterModel();
        };
        source.onerror = () => {
          if (!pageActive || source !== modelSource || source.readyState !== 2) return;
          setTimeout(() => {
            if (source === modelSource) connect();
          }, 2000);
        };
      };
      connect();
    }

    function fill(data) {
      if (onFill) onFill(data);
      for (const input of inputs()) {
        const value = valueAt(data, input.dataset.key);
        if (value == null) continue;
        input.value = String(value);
        input.dataset.saved = current(input);
      }
      refresh();
    }

    function setDefaults(data) {
      for (const input of form.querySelectorAll("[data-key]")) {
        const value = valueAt(data, input.dataset.key);
        if (value == null) delete input.dataset.default;
        else input.dataset.default = normalize(kindOf(input), value);
      }
      hasDefaults = true;
      refresh();
    }

    function payload() {
      const body = {};
      for (const input of inputs()) setAt(body, input.dataset.key, readInput(input));
      return body;
    }

    function reveal(node) {
      const card = node.closest(".set-card");
      if (card && card.classList.contains("is-inactive")) setOpen(card, true);
      const details = node.closest("details");
      if (details) details.open = true;
    }

    function validate() {
      const bad = inputs().filter((input) => !input.checkValidity());
      for (const row of form.querySelectorAll(".field")) {
        row.classList.toggle("is-invalid", rowInputs(row).some((input) => bad.includes(input)));
      }
      if (!bad.length) return true;
      reveal(bad[0]);
      bad[0].focus();
      bad[0].reportValidity();
      return false;
    }

    async function save() {
      if (busy || !saveUrl || modelLock) return;
      if (!validate()) {
        setMessage("Проверьте поля, отмеченные красным", "err");
        return;
      }
      busy = true;
      saveButton.disabled = true;
      saveButton.textContent = "Сохраняю…";
      const changed = dirtyRows;
      try {
        let response;
        try {
          response = await fetch(saveUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload()),
          });
        } catch {
          setMessage("Сервер недоступен", "err");
          return;
        }
        if (!response.ok) {
          let detail = "Не сохранилось";
          try {
            const body = await response.json();
            if (typeof body.detail === "string") detail = body.detail;
          } catch {
            /* текст ошибки остаётся общим */
          }
          if (response.status === 409) {
            modelOn = true;
            setModelLock(true);
            setMessage(detail, "info");
            return;
          }
          setMessage(detail, "err");
          return;
        }
        const saved = await response.json();
        const note = onSaved ? onSaved(saved) : null;
        fill(saved);
        setMessage(
          note || (changed ? `Сохранено: ${changed} ${plural(changed, "поле", "поля", "полей")}` : "Сохранено"),
          "ok",
        );
      } finally {
        busy = false;
        saveButton.disabled = modelLock;
        saveButton.textContent = "Сохранить";
      }
    }

    function setOpen(card, open) {
      card.classList.toggle("is-open", open);
      const toggle = card.querySelector(".set-card-off button");
      if (toggle) {
        toggle.textContent = open ? "Свернуть" : "Показать";
        toggle.setAttribute("aria-expanded", String(open));
      }
    }

    /** Раздел, который у компании этого типа не действует: свёрнут, с пометкой, в конце списка. */
    function setInactive(card, inactive, text) {
      card.classList.toggle("is-inactive", inactive);
      let off = card.querySelector(".set-card-off");
      if (!off) {
        off = el("div", "set-card-off");
        const button = el("button", "link-btn", "Показать");
        button.type = "button";
        button.setAttribute("aria-expanded", "false");
        button.setAttribute("aria-controls", `${card.id}-body`);
        button.addEventListener("click", () => setOpen(card, !card.classList.contains("is-open")));
        off.append(el("span"), button);
        card.querySelector(".set-card-head").append(off);
        const body = card.querySelector(".set-card-body");
        if (body) body.id = `${card.id}-body`;
      }
      off.hidden = !inactive;
      off.querySelector("span").textContent = text || "";
      if (!inactive) setOpen(card, false);
    }

    function cards() {
      return [...form.querySelectorAll(".set-card[id]")].filter((card) => !card.hidden);
    }

    function sectionList() {
      const list = el("ul", "set-nav-sections");
      for (const card of cards()) {
        const link = el("a");
        link.href = `#${card.id}`;
        link.dataset.section = card.id;
        const badge = el("i", "set-nav-dirty");
        badge.hidden = true;
        link.append(el("span", "set-nav-name", card.querySelector("h2").textContent), badge);
        const item = el("li");
        item.append(link);
        list.append(item);
      }
      return list;
    }

    /** Навигация: система, затем ТК и экспедиторы; под текущей страницей — её разделы. */
    function buildNav(current, companies) {
      const nav = document.querySelector("#set-nav");
      const nodes = [el("div", "set-nav-label", "Система")];
      const system = el("a");
      system.href = "/settings";
      system.append(el("span", "set-nav-name", "Общие настройки"));
      if (current === "system") {
        system.classList.add("is-current");
        system.setAttribute("aria-current", "page");
      }
      nodes.push(system);
      if (current === "system") nodes.push(sectionList());
      for (const kind of ["carrier", "forwarder"]) {
        const group = companies.filter((company) => company.kind === kind);
        if (!group.length) continue;
        nodes.push(el("div", "set-nav-label", kind === "carrier" ? "Перевозчики" : "Экспедиторы"));
        for (const company of group) {
          const link = el("a");
          link.href = `/company/${encodeURIComponent(company.id)}/settings`;
          const swatch = el("span", "sw round");
          swatch.style.background = company.color || "var(--muted)";
          link.append(swatch, el("span", "set-nav-name", company.name), el("span", "set-nav-kind", KIND_LABEL[kind]));
          nodes.push(link);
          if (company.id === current) {
            link.classList.add("is-current");
            link.setAttribute("aria-current", "page");
            nodes.push(sectionList());
          }
        }
      }
      nav.replaceChildren(...nodes);
      refresh();
      spy();
    }

    function spy() {
      const links = [...document.querySelectorAll(".set-nav [data-section]")];
      if (!links.length) return;
      const visible = cards().filter((card) => card.offsetParent !== null);
      let active = null;
      const top = scroller.getBoundingClientRect().top + 96;
      const ordered = visible.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
      for (const card of ordered) {
        if (card.getBoundingClientRect().top <= top) active = card;
      }
      if (scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 4 && ordered.length) {
        active = ordered[ordered.length - 1];
      }
      if (!active) active = ordered[0];
      for (const link of links) link.classList.toggle("is-active", Boolean(active) && link.dataset.section === active.id);
    }

    let spyQueued = false;
    scroller.addEventListener(
      "scroll",
      () => {
        if (spyQueued) return;
        spyQueued = true;
        requestAnimationFrame(() => {
          spyQueued = false;
          spy();
        });
      },
      { passive: true },
    );

    form.addEventListener("input", () => {
      if (modelLock) return;
      if (message.classList.contains("is-ok") || message.classList.contains("is-info")) setMessage("");
      refresh();
    });
    form.addEventListener("change", () => {
      if (modelLock) return;
      refresh();
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      save();
    });
    revertButton.addEventListener("click", () => {
      if (modelLock) return;
      for (const input of inputs()) {
        if (input.dataset.saved != null) input.value = input.dataset.saved;
      }
      setMessage("");
      refresh();
    });
    scenarioButton.addEventListener("click", () => {
      if (modelLock) return;
      let changed = 0;
      for (const input of inputs()) {
        if (input.dataset.default == null || current(input) === input.dataset.default) continue;
        input.value = input.dataset.default;
        changed += 1;
      }
      refresh();
      if (changed) setMessage("Подставлены значения scenario.toml — проверьте и сохраните", "info");
    });
    document.addEventListener("keydown", (event) => {
      if ((event.ctrlKey || event.metaKey) && !event.altKey && event.code === "KeyS") {
        event.preventDefault();
        form.requestSubmit();
      }
    });
    window.addEventListener("beforeunload", (event) => {
      if (dirtyRows === 0) return;
      event.preventDefault();
      event.returnValue = "";
    });
    window.addEventListener("pagehide", () => {
      pageActive = false;
      if (modelSource) modelSource.close();
      if (editHeld === false) return;
      postEditHold(false);
    });
    window.addEventListener("pageshow", (event) => {
      if (!event.persisted) return;
      pageActive = true;
      reconcileModel = true;
      syncEditHold();
      watchModel();
    });
    watchModel();

    return {
      fill,
      setDefaults,
      setMessage,
      setInactive,
      buildNav,
      refresh,
      beginRead() {
        return ++readEpoch;
      },
      isCurrent(token) {
        return token === readEpoch;
      },
      setSaveUrl(url) {
        saveUrl = url;
      },
    };
  }

  /** Значение поля по data-key: число или null, если поле пустое или неверное. */
  function numberAt(form, key) {
    const input = form.querySelector(`[data-key="${key}"]`);
    if (!input || input.value.trim() === "" || !input.checkValidity()) return null;
    const value = Number(input.value);
    return Number.isFinite(value) ? value : null;
  }

  function textAt(form, key) {
    const input = form.querySelector(`[data-key="${key}"]`);
    if (!input || !input.checkValidity()) return null;
    if (input instanceof HTMLSelectElement) return input.selectedOptions[0]?.textContent ?? null;
    return input.value.trim() || null;
  }

  return { create, number, numberAt, plural, textAt, KIND_LABEL };
})();
