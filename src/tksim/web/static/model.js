/* Страница модели: решения дневного агента по дням и настройки его вызова. */
const form = document.querySelector("#settings-form");
const offlineEl = document.querySelector("#offline");
const { number, numberAt, plural, textAt } = SettingsKit;
const RECONNECT_MS = 3000;

let payload = null;
let journalSig = null;

function setOffline(offline) {
  offlineEl.hidden = !offline;
}

function formatParam(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  return number.toLocaleString("ru-RU", { maximumFractionDigits: 4 });
}

function outcomeOf(row) {
  if (row.outcome) return row.outcome;
  if (!row.unchanged) return "applied";
  const reason = row.reason || "";
  if (reason.startsWith("ошибка API") || reason.startsWith("нет ключа")) return "api_error";
  return "unchanged";
}

function outcomeLabel(row) {
  if (row.outcome_label) return row.outcome_label;
  const outcome = outcomeOf(row);
  if (outcome === "applied") return "применено";
  if (outcome === "api_error") return "ошибка API";
  return "без изменений";
}

function seenText(seen) {
  const facts = seen || {};
  const idle = Number(facts.idle_hours);
  const idleText = Number.isFinite(idle) ? idle.toLocaleString("ru-RU", { maximumFractionDigits: 1 }) : "—";
  return `Видела: прибыль ${money(facts.profit_rub)} ₽, сделки ${facts.deals ?? "—"}, порожние ${facts.empty_km ?? "—"} км, простой ${idleText} ч`;
}

const PARAM_COLORS = ["#f0b429", "#7dcea0", "#85c1e9", "#f5b7b1", "#d2b4de"];
const SVG_NS = "http://www.w3.org/2000/svg";
const openParamDays = new Set();

function renderParameterChart() {
  const host = document.querySelector("#parameter-chart");
  if (!host) return;
  const chart = payload.parameter_chart || { dates: [], series: [] };
  const dates = chart.dates || [];
  const all = chart.series || [];
  if (!dates.length || !all.length) {
    host.hidden = true;
    host.replaceChildren();
    return;
  }
  host.hidden = false;
  // Чисел схемы много: на графике те, что хоть раз менялись.
  const series = all.filter((item) => (item.points || []).some((point) => !point.flat));
  if (!series.length) {
    const note = document.createElement("p");
    note.className = "param-note";
    note.textContent = `Числа схемы (${all.length}) пока не менялись.`;
    host.replaceChildren(note);
    return;
  }
  const width = 240;
  const height = 36;
  const pad = 5;
  const table = document.createElement("table");
  table.className = "param-sparks";
  const caption = document.createElement("caption");
  caption.textContent = `Числа схемы по дням: те, что менялись (${series.length} из ${all.length}). Ровная линия — число не менялось. Красная точка — ошибка API.`;
  table.append(caption);
  series.forEach((item, index) => {
    const row = document.createElement("tr");
    const labelCell = document.createElement("th");
    labelCell.scope = "row";
    labelCell.textContent = item.label;
    row.append(labelCell);
    const spark = document.createElement("td");
    spark.append(sparkline(item.points || [], PARAM_COLORS[index % PARAM_COLORS.length], width, height, pad));
    row.append(spark);
    table.append(row);
  });
  const axis = document.createElement("tr");
  const axisLabel = document.createElement("th");
  axisLabel.scope = "row";
  axisLabel.textContent = "Дата";
  axis.append(axisLabel);
  const axisCell = document.createElement("td");
  const datesRow = document.createElement("div");
  datesRow.className = "param-dates";
  for (const date of dates) {
    const mark = document.createElement("span");
    mark.textContent = String(date).slice(0, 5);
    mark.title = date;
    datesRow.append(mark);
  }
  axisCell.append(datesRow);
  axis.append(axisCell);
  table.append(axis);
  host.replaceChildren(table);
}

function sparkline(points, color, width, height, pad) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("role", "img");
  const paint = (pixelWidth) => {
    const box = Math.max(pixelWidth, pad * 2 + 1);
    svg.replaceChildren();
    svg.setAttribute("viewBox", `0 0 ${box} ${height}`);
    const values = points.map((point) => Number(point.value));
    let min = Math.min(...values);
    let max = Math.max(...values);
    if (!Number.isFinite(min) || !Number.isFinite(max)) {
      min = 0;
      max = 1;
    }
    if (min === max) {
      min -= 1;
      max += 1;
    }
    const xAt = (index) => {
      if (points.length <= 1) return box / 2;
      return pad + (index * (box - pad * 2)) / (points.length - 1);
    };
    const yAt = (value) => pad + ((max - value) * (height - pad * 2)) / (max - min);
    const path = document.createElementNS(SVG_NS, "path");
    const drawn = points.length === 1
      ? [`M${pad},${yAt(Number(points[0].value)).toFixed(1)}`, `L${box - pad},${yAt(Number(points[0].value)).toFixed(1)}`]
      : points.map((point, index) => `${index ? "L" : "M"}${xAt(index).toFixed(1)},${yAt(Number(point.value)).toFixed(1)}`);
    path.setAttribute("d", drawn.join(" "));
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", color);
    path.setAttribute("stroke-width", "1.6");
    path.setAttribute("vector-effect", "non-scaling-stroke");
    svg.append(path);
    for (const [index, point] of points.entries()) {
      if (!point.error) continue;
      const dot = document.createElementNS(SVG_NS, "circle");
      dot.setAttribute("cx", xAt(index).toFixed(1));
      dot.setAttribute("cy", yAt(Number(point.value)).toFixed(1));
      dot.setAttribute("r", "3.2");
      dot.setAttribute("fill", "#e45756");
      svg.append(dot);
    }
  };
  let drawn = 0;
  const redraw = () => {
    const laidOut = svg.clientWidth;
    if (laidOut > 0 && laidOut !== drawn) {
      drawn = laidOut;
      paint(laidOut);
    }
  };
  paint(width);
  svg.redraw = redraw;
  if (typeof ResizeObserver !== "undefined") new ResizeObserver(redraw).observe(svg);
  queueMicrotask(redraw);
  return svg;
}

function renderHead() {
  const name = payload.company_name || payload.company_id;
  document.title = `tksim · модель ${name}`;
  document.querySelector("#model-title").textContent = `Модель ${name}`;
  const base = `/company/${encodeURIComponent(payload.company_id)}`;
  document.querySelector("#model-company").href = base;
  document.querySelector("#model-algorithm").href = `${base}/algorithm`;
  const state = document.querySelector("#model-state");
  state.hidden = payload.enabled;
  state.textContent = payload.enabled ? "" : "агент выключен в этом прогоне";
  state.classList.toggle("is-warn", !payload.enabled);
}

function renderDailyCall() {
  const call = payload && payload.daily_call;
  for (const box of document.querySelectorAll(".daily-call")) {
    box.hidden = !call;
    const text = box.querySelector(".daily-call-text");
    if (!call || !text) continue;
    const date = call.sim_date ? ` ${call.sim_date}` : "";
    text.textContent = `Модель анализирует день${date}…`;
  }
}

function summarizeDecisions(rows) {
  const node = document.querySelector("#sum-decisions");
  if (!rows.length) {
    node.textContent = "Пока нет дней";
    return;
  }
  const counts = { applied: 0, unchanged: 0, api_error: 0 };
  for (const row of rows) counts[outcomeOf(row)] = (counts[outcomeOf(row)] || 0) + 1;
  const parts = [`${rows.length} ${plural(rows.length, "день", "дня", "дней")}`, `применено ${counts.applied}`];
  if (counts.unchanged) parts.push(`без изменений ${counts.unchanged}`);
  if (counts.api_error) parts.push(`ошибка API ${counts.api_error}`);
  node.textContent = parts.join(" · ");
}

function renderParameterJournal() {
  const list = document.querySelector("#parameter-journal");
  const rows = payload.parameter_journal || [];
  const sig = JSON.stringify([rows, payload.parameter_chart]);
  if (sig === journalSig) return;
  journalSig = sig;
  summarizeDecisions(rows);
  renderParameterChart();
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.className = "param-day";
    empty.textContent = payload.enabled ? "Пока нет дней: модель отвечает вечером." : "Пока нет дней";
    list.replaceChildren(empty);
    return;
  }
  const previous = new Set([...list.querySelectorAll("details")].map((node) => node.dataset.date));
  if (previous.size) {
    openParamDays.clear();
    for (const node of list.querySelectorAll("details")) {
      if (node.open) openParamDays.add(node.dataset.date || "");
    }
  }
  const newest = rows[rows.length - 1].sim_date;
  if (!previous.has(newest)) openParamDays.add(newest);
  // Свежий день сверху: страница открывается на последнем решении.
  list.replaceChildren(
    ...rows
      .slice()
      .reverse()
      .map((row) => {
        const item = document.createElement("li");
        item.className = "param-day";
        const details = document.createElement("details");
        details.dataset.date = row.sim_date;
        details.open = openParamDays.has(row.sim_date);
        const summary = document.createElement("summary");
        const date = document.createElement("span");
        date.className = "param-date";
        date.textContent = row.sim_date;
        const outcome = document.createElement("span");
        const kind = outcomeOf(row);
        outcome.className = `param-outcome is-${kind}`;
        outcome.textContent = outcomeLabel(row);
        summary.append(date, outcome);
        details.append(summary);
        const seen = document.createElement("p");
        seen.className = "param-note";
        seen.textContent = seenText(row.seen);
        details.append(seen);
        const note = document.createElement("p");
        note.className = "param-note";
        note.textContent = kind === "applied" ? (row.reasoning || "") : (row.reason || row.reasoning || "");
        details.append(note);
        const changes = document.createElement("ul");
        changes.className = "param-changes";
        const moved = (row.changes || []).filter((change) => change.before !== change.after);
        for (const change of moved) {
          const line = document.createElement("li");
          line.textContent = `${change.label}: ${formatParam(change.before)} → ${formatParam(change.after)}`;
          changes.append(line);
        }
        const rest = (row.changes || []).length - moved.length;
        if (kind === "applied" && rest > 0) {
          const line = document.createElement("li");
          line.textContent = moved.length ? `остальные числа схемы (${rest}) прежние` : `все числа схемы (${rest}) прежние`;
          changes.append(line);
        }
        details.append(changes);
        item.append(details);
        return item;
      }),
  );
}

function renderAll() {
  for (const step of [renderHead, renderDailyCall, renderParameterJournal]) {
    try {
      step();
    } catch (error) {
      console.error(error);
    }
  }
}

async function refresh() {
  let response;
  try {
    response = await fetch("/api/model", { cache: "no-store" });
    setOffline(false);
  } catch {
    setOffline(true);
    setTimeout(() => refreshSoon(), RECONNECT_MS);
    return;
  }
  if (!response.ok) return;
  try {
    payload = await response.json();
  } catch (error) {
    console.error(error);
    return;
  }
  renderAll();
}

const refreshSoon = throttle(refresh);

function attachStream() {
  const source = new EventSource("/api/stream?lite=1");
  source.onopen = () => setOffline(false);
  source.onmessage = () => {
    setOffline(false);
    refreshSoon();
  };
  source.onerror = () => {
    setOffline(true);
    if (source.readyState !== EventSource.CLOSED) return;
    source.onerror = () => setOffline(true);
    setTimeout(attachStream, RECONNECT_MS);
  };
  window.addEventListener("pagehide", () => source.close(), { once: true });
}

/* ---------- Настройки вызова ---------- */

function summarizeAgent() {
  const node = document.querySelector("#sum-agent");
  const model = textAt(form, "agent.model");
  const temperature = numberAt(form, "agent.temperature");
  const history = numberAt(form, "agent.history_days");
  const every = numberAt(form, "agent.every_n_days");
  const parts = [];
  if (model) parts.push(["", model]);
  if (temperature != null) parts.push(`t = ${number(temperature, 2)}`);
  if (history != null) parts.push(`история ${history} ${plural(history, "день", "дня", "дней")}`);
  if (every != null) {
    parts.push(every === 1 ? "правка каждый вечер" : `правка раз в ${every} ${plural(every, "день", "дня", "дней")}`);
  }
  parts.push("действует со следующего утра");
  node.replaceChildren();
  parts.forEach((part, index) => {
    if (index) node.append(" · ");
    if (Array.isArray(part)) {
      const bold = document.createElement("b");
      bold.textContent = part[1];
      node.append(part[0], bold);
    } else {
      node.append(part);
    }
  });
}

const page = SettingsKit.create({ form, onChange: summarizeAgent });
page.setSaveUrl("/api/model/settings");

async function loadSettings() {
  const token = page.beginRead();
  const [settings, defaults] = await Promise.all([
    fetch("/api/model/settings").catch(() => null),
    fetch("/api/model/settings/defaults").catch(() => null),
  ]);
  if (!page.isCurrent(token)) return;
  if (!settings || !settings.ok) {
    page.setMessage("Не удалось прочитать настройки модели", "err");
    return;
  }
  page.fill(await settings.json());
  if (!page.isCurrent(token)) return;
  if (defaults && defaults.ok) page.setDefaults(await defaults.json());
}

loadSettings();
refresh();
attachStream();
