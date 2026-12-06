/** Список сохранённых прогонов и сравнение их итогов и настроек. */

const emptyEl = document.querySelector("#runs-empty");
const errorEl = document.querySelector("#runs-error");
const scrollEl = document.querySelector("#runs-scroll");
const tableEl = document.querySelector("#runs-table");
const actionsEl = document.querySelector("#runs-actions");
const compareBtn = document.querySelector("#compare");
const hintEl = document.querySelector("#compare-hint");
const compareBox = document.querySelector("#compare-box");
const compareTable = document.querySelector("#compare-finance");
const diffsEl = document.querySelector("#compare-diffs");
const detailEl = document.querySelector("#run-detail");
const detailTitle = document.querySelector("#detail-title");
const detailNote = document.querySelector("#detail-note");
const detailSettings = document.querySelector("#detail-settings");
const detailJournal = document.querySelector("#detail-journal");

const MONEY_KEYS = new Set(["earned_rub", "revenue_rub", "cost_rub", "fixed_rub", "margin_rub"]);
const FINANCE_ROWS = [
  ["earned_rub", "Итог, ₽"],
  ["revenue_rub", "Выручка, ₽"],
  ["cost_rub", "Себестоимость, ₽"],
  ["fixed_rub", "Фиксированные, ₽"],
  ["margin_rub", "Маржа сделок, ₽"],
];

let runs = [];

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null) continue;
      if (key === "class") node.className = value;
      else if (key === "text") node.textContent = String(value);
      else node.setAttribute(key, String(value));
    }
  }
  for (const child of children || []) {
    if (child != null) node.append(child);
  }
  return node;
}

function rub(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return money(value);
}

function rubClass(value) {
  if (value == null || Number(value) === 0) return "";
  return Number(value) < 0 ? "loss" : "gain";
}

function elapsedLabel(seconds) {
  const days = Math.floor(Number(seconds) / 86400);
  const hours = Math.floor((Number(seconds) % 86400) / 3600);
  if (!hours) return `${days} сут`;
  return `${days} сут ${hours} ч`;
}

function period(run) {
  return `${when(run.sim_start)} — ${when(run.sim_end)}`;
}

function companyColumns(rows) {
  const seen = new Map();
  for (const run of rows) {
    for (const company of run.companies || []) {
      if (!seen.has(company.id)) seen.set(company.id, company);
    }
  }
  return [...seen.values()];
}

function swatch(color) {
  if (typeof color !== "string" || !/^#[0-9a-fA-F]{3,8}$/.test(color)) return null;
  const dot = el("i", { class: "swatch" });
  dot.style.background = color;
  return dot;
}

function selectedIds() {
  return [...tableEl.querySelectorAll("input[data-run]:checked")].map((input) => input.getAttribute("data-run"));
}

function paintList() {
  const companies = companyColumns(runs);
  const head = tableEl.querySelector("thead");
  const body = tableEl.querySelector("tbody");
  head.replaceChildren();
  body.replaceChildren();
  const empty = runs.length === 0;
  emptyEl.hidden = !empty;
  scrollEl.hidden = empty;
  actionsEl.hidden = empty;
  if (empty) return;
  head.append(
    el("tr", null, [
      el("th", { text: "" }),
      el("th", { class: "is-text", text: "Прогон" }),
      el("th", { text: "Сутки" }),
      el("th", { text: "Зерно" }),
      ...companies.map((company) =>
        el("th", null, [swatch(company.color), document.createTextNode(company.name || company.id)]),
      ),
    ]),
  );
  for (const run of runs) {
    const byId = new Map((run.companies || []).map((company) => [company.id, company]));
    const open = el("button", { type: "button", class: "run-link", text: period(run) });
    open.addEventListener("click", () => loadDetail(run.id));
    const meta = el("span", {
      class: "run-meta",
      text: `${run.rates_label || "ставки"} · сохранено ${when(run.saved_at)}${
        run.log_source === "engine" ? " · журнал движка, процесс оборвался" : ""
      }`,
    });
    body.append(
      el("tr", null, [
        el("td", null, [el("input", { type: "checkbox", "data-run": run.id, "aria-label": period(run) })]),
        el("td", { class: "is-text" }, [open, meta]),
        el("td", { text: elapsedLabel(run.elapsed_seconds) }),
        el("td", { text: run.seed }),
        ...companies.map((company) => {
          const earned = byId.get(company.id)?.earned_rub;
          return el("td", { class: rubClass(earned), text: rub(earned) });
        }),
      ]),
    );
  }
  syncCompare();
}

function syncCompare() {
  const count = selectedIds().length;
  compareBtn.disabled = count < 2;
  hintEl.textContent = count < 2 ? "Отметьте два прогона или больше." : `Выбрано: ${count}.`;
}

async function loadDetail(runId) {
  errorEl.hidden = true;
  const response = await fetch(`/api/runs/${encodeURIComponent(runId)}`);
  if (!response.ok) {
    showError("Не удалось открыть прогон.");
    return;
  }
  const run = await response.json();
  detailEl.hidden = false;
  detailTitle.textContent = period(run);
  detailNote.textContent =
    run.log_source === "engine"
      ? "Процесс остановился без сброса: в журнале события движка, настройки — с диска на момент следующего запуска."
      : `Журнал дашборда, ${run.journal_count} строк. Зерно ${run.seed}. ${run.rates_label || ""}.`;
  paintSettings(run);
  paintJournal(run.journal || []);
  detailEl.scrollIntoView({ block: "start" });
}

function paintSettings(run) {
  const companies = (run.settings && run.settings.companies) || [];
  const keys = [];
  const seen = new Set();
  for (const company of companies) {
    for (const key of Object.keys(company.settings || {})) {
      if (!seen.has(key)) {
        seen.add(key);
        keys.push(key);
      }
    }
  }
  const head = detailSettings.querySelector("thead");
  const body = detailSettings.querySelector("tbody");
  head.replaceChildren(el("tr", null, [el("th", { class: "is-text", text: "Поле" }), ...companies.map((company) => el("th", { text: company.name || company.id }))]));
  body.replaceChildren(
    ...keys.map((key) =>
      el("tr", null, [
        el("td", { class: "is-text", text: key }),
        ...companies.map((company) => el("td", { text: formatSetting(key, (company.settings || {})[key]) })),
      ]),
    ),
  );
}

function formatSetting(key, value) {
  if (value == null) return "—";
  if (typeof value === "boolean") return value ? "да" : "нет";
  if (typeof value === "number" && /rub/.test(key)) return rub(value);
  return String(value);
}

function paintJournal(rows) {
  const shown = rows.slice(-500);
  detailJournal.replaceChildren(
    ...shown.map((row) =>
      el("li", null, [el("time", { text: when(row.sim_at) }), el("span", { text: row.title || row.type || "" })]),
    ),
  );
  if (rows.length > shown.length) {
    detailJournal.prepend(el("li", null, [el("time", { text: "" }), el("span", { text: `Показаны последние ${shown.length} из ${rows.length}.` })]));
  }
}

function paintCompare(payload) {
  compareBox.hidden = false;
  const chosen = payload.runs || [];
  const companies = companyColumns(chosen);
  const head = compareTable.querySelector("thead");
  const body = compareTable.querySelector("tbody");
  head.replaceChildren(
    el("tr", null, [
      el("th", { class: "is-text", text: "" }),
      ...chosen.map((run) => el("th", { class: "is-text", text: `${period(run)}, зерно ${run.seed}` })),
    ]),
  );
  const fragments = [];
  for (const company of companies) {
    fragments.push(el("tr", null, [el("th", { class: "is-text", colspan: String(chosen.length + 1), text: company.name || company.id })]));
    for (const [key, label] of FINANCE_ROWS) {
      fragments.push(
        el("tr", null, [
          el("td", { class: "is-text", text: label }),
          ...chosen.map((run) => {
            const value = (run.companies || []).find((item) => item.id === company.id)?.[key];
            return el("td", { class: rubClass(value), text: rub(value) });
          }),
        ]),
      );
    }
  }
  body.replaceChildren(...fragments);
  const diffs = payload.diffs || [];
  if (!diffs.length) {
    diffsEl.replaceChildren(el("p", { class: "runs-note", text: "Настройки этих прогонов совпадают." }));
    return;
  }
  const list = el("ul", { class: "runs-diffs" });
  for (const diff of diffs) {
    const values = diff.values || {};
    const text =
      diff.scope === "scheme"
        ? "блоки или связи различаются"
        : chosen.map((run) => `${period(run)}: ${formatSetting(diff.path, values[run.id])}`).join(" · ");
    list.append(el("li", null, [el("b", { text: diff.label || diff.path }), document.createTextNode(` — ${text}`)]));
  }
  diffsEl.replaceChildren(list);
  compareBox.scrollIntoView({ block: "start" });
}

function showError(text) {
  errorEl.hidden = false;
  errorEl.textContent = text;
}

async function loadRuns() {
  const response = await fetch("/api/runs");
  if (!response.ok) {
    showError("Список прогонов не открылся.");
    return;
  }
  runs = await response.json();
  paintList();
}

tableEl.addEventListener("change", (event) => {
  if (event.target instanceof HTMLInputElement) syncCompare();
});

compareBtn.addEventListener("click", async () => {
  const ids = selectedIds();
  if (ids.length < 2) return;
  errorEl.hidden = true;
  const query = ids.map((id) => `id=${encodeURIComponent(id)}`).join("&");
  const response = await fetch(`/api/runs/compare?${query}`);
  if (!response.ok) {
    showError("Сравнение не собралось.");
    return;
  }
  paintCompare(await response.json());
});

loadRuns();
