/**
 * Графики главной страницы: плитки «Сейчас», состав грузов, диаграмма парка, итог в карточках компаний
 * и вкладка «Итоги». Данные — блок stats снимка. Графики — SVG строкой, подсказки — по [data-tip].
 */

const DAY_MS = 86400000;
const HOUR_MS = 3600000;
const MSK_MS = 3 * HOUR_MS;
const CH = {
  text: "#e7eef4",
  muted: "#8ea0b3",
  grid: "#26333f",
  zero: "#5d6f82",
  track: "#243140",
  panel: "#1a242f",
  amber: "#f0b429",
  green: "#55c48b",
  blue: "#6cb0f0",
  red: "#f07167",
  slate: "#8796a8",
  night: "rgba(0, 0, 0, 0.3)",
};
const CARGO_STAGES = [
  ["new", "новые", "#5d6b7c"],
  ["searching", "поиск", "#aab7c5"],
  ["assigned", "назначены", "#f0b429"],
  ["loading", "погрузка", "#c88f12"],
  ["in_transit", "в пути", "#9ec5e8"],
  ["delivered", "доставлены", "#55c48b"],
  ["expired", "сняты", "#e45756"],
];
const OFFER_OUTCOMES = [
  ["confirmed", "сделка", "#55c48b"],
  ["low_rate", "низкая ставка", "#f0b429"],
  ["no_truck", "нет машины", "#6cb0f0"],
  ["late", "не успеть к погрузке", "#f07167"],
  ["released", "снято", "#5d6b7c"],
  ["open", "ещё идёт", "#aab7c5"],
  ["other", "другое", "#3d4b5a"],
];
const HEAT_RAMP = ["#1f2b38", "#1f3d5c", "#235a87", "#2f75b0", "#4a93d4", "#7ab3ea"];

/* ---------- форматирование ---------- */

function esc(text) {
  return String(text ?? "").replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[ch]);
}

function absNum(value) {
  return Math.round(Math.abs(Number(value) || 0)).toLocaleString("ru-RU");
}

/** «−144 897 ₽»; со sign — «+12 000 ₽». */
function rubText(value, sign = false) {
  const n = Number(value) || 0;
  const head = n < 0 ? "−" : sign && n > 0 ? "+" : "";
  return `${head}${absNum(n)} ₽`;
}

function pctText(value, digits = 0) {
  const n = Number(value) || 0;
  const body = Math.abs(n).toFixed(digits).replace(".", ",");
  return `${n < 0 && Number(body.replace(",", ".")) !== 0 ? "−" : ""}${body} %`;
}

function signedPct(value, digits = 0) {
  return `${value > 0 ? "+" : ""}${pctText(value, digits)}`;
}

/** Подпись оси: «−150 тыс». */
function kRub(value) {
  if (!value) return "0";
  return `${value < 0 ? "−" : ""}${absNum(Math.abs(value) / 1000)} тыс`;
}

function dayLabel(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
}

function f1(value) {
  return (Math.round(value * 10) / 10).toString();
}

function sum(values) {
  return values.reduce((total, value) => total + (Number(value) || 0), 0);
}

/** Шаг сетки 1–2–2,5–5 × 10ⁿ. */
function niceStep(raw) {
  if (!(raw > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(raw));
  for (const mult of [1, 2, 2.5, 5, 10]) if (mult * power >= raw) return mult * power;
  return 10 * power;
}

function companyColor(id) {
  const company = typeof companyById !== "undefined" ? companyById.get(id) : null;
  return company ? company.color : CH.slate;
}

function nowMs() {
  return typeof simNowMs === "function" ? simNowMs() : Date.parse(state.clock.sim_now);
}

/* ---------- подсказки ---------- */

const chartTip = document.querySelector("#chart-tip");

function placeTip(event) {
  if (!chartTip || chartTip.hidden) return;
  const box = chartTip.getBoundingClientRect();
  let x = event.clientX + 14;
  let y = event.clientY + 14;
  if (x + box.width > window.innerWidth - 8) x = event.clientX - box.width - 14;
  if (y + box.height > window.innerHeight - 8) y = event.clientY - box.height - 14;
  chartTip.style.left = `${Math.max(8, x)}px`;
  chartTip.style.top = `${Math.max(8, y)}px`;
}

if (chartTip) {
  document.addEventListener("mouseover", (event) => {
    const host = event.target.closest && event.target.closest("[data-tip]");
    if (!host) {
      chartTip.hidden = true;
      return;
    }
    chartTip.innerHTML = host.dataset.tip;
    chartTip.hidden = false;
    placeTip(event);
  });
  document.addEventListener("mousemove", placeTip);
  document.addEventListener("scroll", () => (chartTip.hidden = true), true);
}

/* ---------- мини-графики ---------- */

function sparkBars(values, color, todayIndex) {
  const w = 140;
  const h = 28;
  const n = Math.max(values.length, 1);
  const step = w / n;
  const gap = Math.min(n > 30 ? 1 : 2, step / 4);
  const bw = step - gap;
  const max = Math.max(1, ...values);
  const days = state.stats.days;
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="по дням">${values
    .map((value, i) => {
      const bh = Math.max(1.5, (value / max) * (h - 2));
      const today = i === todayIndex;
      const tip = `<b>${dayLabel(days[i])}${today ? " (сегодня)" : ""}</b>: ${value}`;
      return `<rect x="${i * step}" y="${f1(h - bh)}" width="${bw}" height="${f1(bh)}" rx="1.5" fill="${color}" opacity="${today ? 0.4 : 0.85}" data-tip="${esc(tip)}"/>`;
    })
    .join("")}</svg>`;
}

function sparkLine(values, color) {
  const w = 140;
  const h = 28;
  const lo = Math.min(0, ...values);
  const hi = Math.max(0, ...values);
  const range = hi - lo || 1;
  const n = values.length;
  const X = (i) => (n === 1 ? w / 2 : 3 + (i * (w - 6)) / (n - 1));
  const Y = (v) => 3 + ((hi - v) / range) * (h - 6);
  const pts = values.map((v, i) => `${f1(X(i))},${f1(Y(v))}`).join(" L");
  const zero = Y(0);
  // Один день — путь из одной точки не рисует линию, и на карточке остаётся только пунктир нуля.
  const level = f1(n === 1 ? Y(values[0]) : 0);
  const series = n === 1 ? `M8,${level} L${f1(w - 8)},${level}` : `M${pts}`;
  const area = n === 1
    ? `M8,${f1(zero)} L8,${level} L${f1(w - 8)},${level} L${f1(w - 8)},${f1(zero)} Z`
    : `M${f1(X(0))},${f1(zero)} L${pts} L${f1(X(n - 1))},${f1(zero)} Z`;
  return `<svg viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="накопленный итог по дням">
    <line x1="0" x2="${w}" y1="${f1(zero)}" y2="${f1(zero)}" stroke="${CH.zero}" stroke-dasharray="2 3" vector-effect="non-scaling-stroke"/>
    <path d="${area}" fill="${color}" opacity=".18"/>
    <path d="${series}" fill="none" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke" stroke-linejoin="round" stroke-linecap="round"/>
  </svg>`;
}

function meter(value, color) {
  const width = Math.max(0, Math.min(100, Number(value) || 0));
  return `<div class="meter" role="img" aria-label="${esc(pctText(value))}"><i style="width:${width.toFixed(1)}%;background:${color}"></i></div>`;
}

/** Время парка: с грузом, порожний подгон, простой — одна полоса. Загрузка — первая доля. */
function timeShareBar(loaded, deadhead, color = CH.amber) {
  const clamp = (v) => Math.max(0, Math.min(100, Number(v) || 0));
  const a = clamp(loaded);
  const b = Math.min(100 - a, clamp(deadhead));
  const idle = Math.max(0, 100 - a - b);
  const tip = `с грузом <b>${pctText(a)}</b> · порожний подгон ${pctText(b)} · простой ${pctText(idle)}<br><span class="t-mu">доли рабочего времени с начала прогона</span>`;
  return `<div class="meter share-meter" role="img" aria-label="${esc(`с грузом ${pctText(a)}, подгон ${pctText(b)}, простой ${pctText(idle)}`)}" data-tip="${esc(tip)}"><i style="width:${a.toFixed(1)}%;background:${color}"></i><i class="is-deadhead" style="width:${b.toFixed(1)}%;--c:${color}"></i></div>`;
}

function timeShareText(trips) {
  return `подгон ${pctText(trips.deadhead_time_pct)} · простой ${pctText(trips.idle_pct)}`;
}

/* ---------- плитки «Сейчас» ---------- */

function fixedPerDayText() {
  const monthly = new Set(state.companies.map((company) => company.fixed_cost_rub_per_month));
  if (monthly.size !== 1) return "с постоянными расходами";
  const [value] = monthly;
  return value > 0 ? `постоянные ~${absNum(value / 30)} ₽/сут у каждой` : "без постоянных расходов";
}

function renderKpis() {
  const box = document.querySelector("#kpis");
  if (!box || !state.stats || !state.freight) return;
  const stats = state.stats;
  const cargo = state.freight.cargos || {};
  const trips = state.freight.trips || {};
  const totals = stats.days.map((_, i) => sum(stats.companies.map((row) => row.cum_rub[i])));
  const earned = sum(state.companies.map((company) => company.earned_rub));
  if (unchanged("kpis", [stats.cargos, totals, earned, cargo, trips.utilization_pct, trips.deadhead_time_pct, trips.idle_pct, trips.empty_share_pct, trips.empty_km, trips.loaded_km, state.trucks.length])) return;
  const today = stats.days.length - 1;
  const created = cargo.created || 0;
  const full = stats.cargos.created.slice(0, Math.max(1, today));
  const perDay = sum(full) / full.length;
  const expiredPct = created ? (100 * (cargo.expired || 0)) / created : 0;
  const inWork = (cargo.assigned || 0) + (cargo.loading || 0) + (cargo.in_transit || 0);
  const km = (trips.empty_km || 0) + (trips.loaded_km || 0);
  const tile = (title, value, viz, sub, extra = "") =>
    `<div class="kpi${extra}"><div class="kpi-l">${title}</div><div class="kpi-v">${value}</div><div class="kpi-viz">${viz}</div><div class="kpi-s">${sub}</div></div>`;
  box.innerHTML = [
    tile("Грузы в работе", absNum(cargo.open), sparkBars(stats.cargos.created, CH.amber, today), `появляется ~${f1(perDay).replace(".", ",")} в сутки · по дням`),
    tile("Доставлено", absNum(cargo.delivered), sparkBars(stats.cargos.delivered, CH.green, today), `${pctText(created ? (100 * (cargo.delivered || 0)) / created : 0)} созданных · по дням`),
    tile("Снято без перевозки", absNum(cargo.expired), meter(expiredPct, CH.red), `${pctText(expiredPct)} созданных: машину не нашли`, expiredPct >= 10 ? " is-bad" : ""),
    tile("Загрузка парка", pctText(trips.utilization_pct), timeShareBar(trips.utilization_pct, trips.deadhead_time_pct), `с грузом · ${timeShareText(trips)} · ${state.trucks.length} машин, ${inWork} грузов в деле`),
    tile("Порожний пробег", pctText(trips.empty_share_pct), meter(trips.empty_share_pct, CH.slate), `${absNum(trips.empty_km)} из ${absNum(km)} км`),
    tile(`Итог ${state.companies.length} компаний`, rubText(earned), sparkLine(totals, earned < 0 ? CH.red : CH.green), fixedPerDayText(), earned < 0 ? " is-neg" : ""),
  ].join("");
}

/* ---------- состав грузов (вкладка «Грузы») ---------- */

function renderCargoFunnel(cargo) {
  const box = document.querySelector("#cargo-stats");
  if (!box) return;
  if (unchanged("cargo-funnel", cargo)) return;
  const created = cargo.created || 0;
  const bar = CARGO_STAGES.map(([key, name, color]) => {
    const count = cargo[key] || 0;
    if (!count) return "";
    const tip = `<b>${name}</b>: ${count} (${pctText((100 * count) / (created || 1))})`;
    return `<i style="flex:${count} 0 0;background:${color}" data-tip="${esc(tip)}"></i>`;
  }).join("");
  const legend = CARGO_STAGES.map(
    ([key, name, color]) => `<span class="${cargo[key] ? "" : "is-zero"}"><i class="sw" style="background:${color}"></i>${name} <b>${cargo[key] || 0}</b></span>`,
  ).join("");
  box.innerHTML = `
    <div class="funnel-head">всего <b>${created}</b> · живые <b>${cargo.open || 0}</b> · со ставкой <b>${cargo.with_rate || 0}</b> · без ставки <b>${cargo.without_rate || 0}</b> · общие <b>${cargo.shared || 0}</b></div>
    <div class="funnel" role="img" aria-label="Грузы по состояниям">${bar || '<i class="funnel-empty"></i>'}</div>
    <div class="funnel-legend">${legend}</div>`;
}

/* ---------- рейсы (вкладка «Рейсы») ---------- */

// Этапы по ходу рейса; подписи — те же, что в таблицах рейсов (TRIP_STAGE_RU в app.js).
const TRIP_STAGE_BAR = [
  ["not_departed", "не выехал", "#5d6b7c"],
  ["deadhead", "подгон", "repeating-linear-gradient(135deg, #f0b429 0 2px, rgba(240, 180, 41, 0.25) 2px 5px)"],
  ["to_pickup", "к погрузке", "#c88f12"],
  ["waits_load", "ждёт погрузки", "#8796a8"],
  ["loading", "погрузка", "#f0b429"],
  ["loaded", "гружёный", "#6cb0f0"],
  ["unloading", "выгрузка", "#9ec5e8"],
  ["delivered", "доставлен", "#55c48b"],
];

function signedRubText(value) {
  return value == null ? "—" : rubText(value, true);
}

function marginText(value) {
  return value == null ? "—" : pctText(value, 1);
}

function signedSpan(value, text) {
  const n = Math.round(Number(value) || 0);
  const cls = n > 0 ? "is-pos" : n < 0 ? "is-neg" : "";
  return `<span class="${cls}">${esc(text)}</span>`;
}

function tripStageBar(trips) {
  const stages = trips.stages || {};
  const total = trips.trips_total || 0;
  const bar = TRIP_STAGE_BAR.map(([key, name, fill]) => {
    const count = stages[key] || 0;
    if (!count) return "";
    const tip = `<b>${name}</b>: ${count} (${pctText((100 * count) / (total || 1))})`;
    return `<i style="flex:${count} 0 0;background:${fill}" data-tip="${esc(tip)}"></i>`;
  }).join("");
  // «ждёт погрузки», «погрузка», «выгрузка» в легенде — только если такие рейсы есть.
  const always = new Set(["not_departed", "deadhead", "loaded", "delivered"]);
  const legend = TRIP_STAGE_BAR.filter(([key]) => always.has(key) || stages[key])
    .map(([key, name, fill]) => `<span class="${stages[key] ? "" : "is-zero"}"><i class="sw" style="background:${fill}"></i>${name} <b>${stages[key] || 0}</b></span>`)
    .join("");
  return `
    <div class="funnel-head">в пути <b>${trips.in_transit || 0}</b> · ожидание <b>${trips.waiting || 0}</b> · завершены <b>${trips.completed || 0}</b> · всего <b>${total}</b></div>
    <div class="funnel" role="img" aria-label="Рейсы по этапам">${bar || '<i class="funnel-empty"></i>'}</div>
    <div class="funnel-legend">${legend}</div>`;
}

function tripTiles(trips) {
  const km = (trips.loaded_km || 0) + (trips.empty_km || 0);
  const rounds = trips.rounds || {};
  const tile = (title, value, viz, sub) =>
    `<div class="kpi"><div class="kpi-l">${title}</div><div class="kpi-v">${value}</div><div class="kpi-viz">${viz}</div><div class="kpi-s">${sub}</div></div>`;
  const avg = (value) => (value == null ? "—" : absNum(value));
  return `<div class="ts-tiles">${[
    tile("Загрузка парка", pctText(trips.utilization_pct), timeShareBar(trips.utilization_pct, trips.deadhead_time_pct), `время с грузом · ${timeShareText(trips)}`),
    tile(
      "Порожний пробег",
      pctText(trips.empty_share_pct, 1),
      meter(trips.empty_share_pct, CH.slate),
      `${absNum(trips.empty_km)} из ${absNum(km)} км · на рейс ${avg(trips.avg_empty_km)} + ${avg(trips.avg_loaded_km)} км`,
    ),
    tile(
      "Рейсы в круге",
      `${absNum(rounds.trips)} <small>из ${absNum(trips.trips_total)}</small>`,
      meter(rounds.trip_share_pct, CH.green),
      `${absNum(rounds.pairs)} кругов · доход ТК ${signedRubText(rounds.profit_rub)}`,
    ),
  ].join("")}</div>`;
}

function tripMoneyTable(trips) {
  const done = (trips.money && trips.money.completed) || {};
  const live = (trips.money && trips.money.active) || {};
  const row = (name, a, b, tip) =>
    `<tr${tip ? ` data-tip="${esc(tip)}"` : ""}><th>${name}</th><td>${a}</td><td>${b}</td></tr>`;
  const profit = (block, key, marginKey) =>
    `${signedSpan(block[key], signedRubText(block[key]))} <span class="t-mu">${marginText(block[marginKey])}</span>`;
  return `<table class="ts-table ts-money">
    <thead><tr><th>₽</th><th>заработано</th><th>ожидается</th></tr></thead>
    <tbody>
      ${row("Рейсов", absNum(done.trips), absNum(live.trips))}
      ${row("Оборот по цене заказчика", rubText(done.price_rub), rubText(live.price_rub))}
      ${row("Прибыль экспедиторов", profit(done, "forwarder_profit_rub", "forwarder_margin_pct"), profit(live, "forwarder_profit_rub", "forwarder_margin_pct"), "маржа — к цене заказчика")}
      ${row("Прибыль ТК", profit(done, "carrier_profit_rub", "carrier_margin_pct"), profit(live, "carrier_profit_rub", "carrier_margin_pct"), "маржа — к себестоимости рейсов")}
    </tbody>
  </table>`;
}

/** Круг против одиночного рейса: маржа ТК двумя полосами на одной шкале. */
function tripRoundCompare(trips) {
  const rounds = trips.rounds || {};
  const items = [
    ["в круге", rounds.margin_pct, rounds.profit_rub, `${absNum(rounds.trips)} рейсов, ${absNum(rounds.pairs)} кругов`],
    ["одиночные", rounds.single_margin_pct, rounds.single_profit_rub, `${absNum(rounds.single_trips)} рейсов`],
  ];
  const top = Math.max(1, ...items.map(([, margin]) => Math.abs(Number(margin) || 0)));
  const rows = items
    .map(([name, margin, profit, sub]) => {
      const width = (100 * Math.abs(Number(margin) || 0)) / top;
      const color = (Number(margin) || 0) < 0 ? CH.red : CH.green;
      return `<div class="ts-cmp-row">
        <span class="ts-cmp-name">${name}</span>
        <span class="ts-cmp-track"><i style="width:${width.toFixed(1)}%;background:${color}"></i></span>
        <span class="ts-cmp-val"><b>${marginText(margin)}</b> · ${signedSpan(profit, signedRubText(profit))} <span class="t-mu">${sub}</span></span>
      </div>`;
    })
    .join("");
  return `<div class="ts-cmp">${rows}</div>`;
}

function tripCarrierTable(trips) {
  const rows = trips.carriers || [];
  if (!rows.length) return "";
  const maxKm = Math.max(1, ...rows.map((row) => (row.loaded_km || 0) + (row.empty_km || 0)));
  const body = rows
    .map((row) => {
      const color = companyColor(row.id);
      const km = (row.loaded_km || 0) + (row.empty_km || 0);
      const loadedW = (100 * (row.loaded_km || 0)) / maxKm;
      const emptyW = (100 * (row.empty_km || 0)) / maxKm;
      const kmTip = `<b>${esc(row.id)}</b>: гружёных ${absNum(row.loaded_km)} км, порожних ${absNum(row.empty_km)} км (${marginText(row.empty_share_pct)})${row.rub_per_km == null ? "" : `<br>выручка ТК ${absNum(row.rub_per_km)} ₽ на км пробега`}`;
      const profitTip = `<b>${esc(row.id)}</b>: выручка ${rubText(row.revenue_rub)} − себестоимость ${rubText(row.cost_rub)}<br>заработано ${signedRubText(row.earned_rub)} · ожидается ${signedRubText(row.expected_rub)}`;
      return `<tr>
        <th><i class="sw round" style="background:${color}"></i>${esc(row.id)}</th>
        <td class="num">${absNum(row.active)} · ${absNum(row.completed)}</td>
        <td class="num ts-bar-cell" data-tip="${esc(kmTip)}">${absNum(km)}<span class="t-mu">${pctText(row.empty_share_pct)}</span><span class="ts-km"><i style="width:${loadedW.toFixed(1)}%;background:${color}"></i><i class="is-empty" style="width:${emptyW.toFixed(1)}%;--c:${color}"></i></span></td>
        <td class="num ts-bar-cell">${pctText(row.utilization_pct)}<span class="ts-util">${timeShareBar(row.utilization_pct, row.deadhead_time_pct, color)}</span></td>
        <td class="num" data-tip="${esc(profitTip)}">${signedSpan(row.profit_rub, signedMoney(row.profit_rub))}</td>
        <td class="num">${marginText(row.margin_pct)}</td>
        <td class="num">${absNum(row.rounds)}</td>
      </tr>`;
    })
    .join("");
  return `<div class="ts-scroll"><table class="ts-table ts-carriers">
    <thead><tr><th>ТК</th><th class="num">в деле · заверш.</th><th class="num">пробег, км · доля порожнего</th><th class="num">загрузка</th><th class="num">прибыль, ₽</th><th class="num">маржа</th><th class="num">круги</th></tr></thead>
    <tbody>${body}</tbody>
  </table></div>`;
}

function renderTripStats(trips) {
  const box = document.querySelector("#trip-stats");
  if (!box) return;
  const sig = { ...trips, in_transit_rows: undefined, waiting_rows: undefined, completed_rows: undefined };
  if (unchanged("trip-stats", sig)) return;
  box.innerHTML = `
    ${tripStageBar(trips)}
    ${tripTiles(trips)}
    <div class="ts-cols">
      <div>
        <h3>Деньги рейсов</h3>
        ${tripMoneyTable(trips)}
        <h3>Маржа ТК: круг и одиночный рейс</h3>
        ${tripRoundCompare(trips)}
      </div>
      <div>
        <h3>По ТК</h3>
        ${tripCarrierTable(trips)}
      </div>
    </div>`;
}

/* ---------- итог в карточке компании ---------- */

function companyMoney(id) {
  return (state.stats && state.stats.companies.find((row) => row.id === id)) || null;
}

/** Общая шкала карточек: от самого глубокого минуса до самого большого плюса с ожидаемым. */
function plScale() {
  const ends = state.companies.flatMap((company) => {
    const earned = Number(company.earned_rub) || 0;
    return [earned, earned + (Number(company.expected_rub) || 0)];
  });
  const lo = Math.min(0, ...ends);
  const hi = Math.max(0, ...ends);
  const range = hi - lo || 1;
  return (value) => ((value - lo) / range) * 100;
}

function companyPlHtml(company) {
  const pos = plScale();
  const earned = Number(company.earned_rub) || 0;
  const expected = Number(company.expected_rub) || 0;
  const money = companyMoney(company.id);
  const coverage = money && money.fixed_rub > 0 ? (100 * money.margin_rub) / money.fixed_rub : null;
  const lines = [`<b>${esc(company.name)}</b>`];
  if (money) {
    lines.push(`выручка ${rubText(money.revenue_rub)}`, `себестоимость ${rubText(-money.cost_rub)}`, `постоянные ${rubText(-money.fixed_rub)}`);
  }
  lines.push(`<b>итог ${rubText(earned)}</b>`, expected ? `ожидается ещё ${rubText(expected, true)}` : "ожидаемых сделок нет");
  if (coverage !== null) lines.push(`маржа покрывает ${pctText(Math.max(coverage, 0))} постоянных`);
  const zero = pos(0);
  const left = Math.min(pos(earned), zero);
  const bar = `<i class="pl-earn${earned < 0 ? " is-neg" : ""}" style="left:${left.toFixed(1)}%;width:${Math.abs(pos(earned) - zero).toFixed(1)}%"></i>`;
  const tail = expected
    ? `<i class="pl-exp" style="left:${Math.min(pos(earned), pos(earned + expected)).toFixed(1)}%;width:${Math.abs(pos(earned + expected) - pos(earned)).toFixed(1)}%"></i>`
    : "";
  const tone = coverage === null ? "" : coverage >= 100 ? " is-good" : coverage > 0 ? "" : " is-neg";
  const cov = coverage === null ? "—" : pctText(coverage);
  const track = `<span class="pl-track" data-tip="${esc(lines.join("<br>"))}">${bar}${tail}<i class="pl-zero" style="left:${zero.toFixed(1)}%"></i></span>`;
  return `${track}<span class="pl-cov${tone}" title="Покрытие постоянных расходов маржой">${cov}</span>`;
}

function companyPlSig(company) {
  const money = companyMoney(company.id);
  return [company.expected_rub, money ? money.margin_rub : null, money ? money.fixed_rub : null];
}

/* ---------- карточки компаний на «Сейчас» ---------- */

function carrierRow(id) {
  const rows = (state.freight && state.freight.trips && state.freight.trips.carriers) || [];
  return rows.find((row) => row.id === id) || null;
}

/** Открытые опросы экспедитора из блока stats.offers. Нет блока — null, не ноль. */
function openOfferCount(id) {
  if (!state || !state.stats || !state.stats.offers) return null;
  const row = state.stats.offers[id];
  if (!row) return 0;
  return Number(row.open) || 0;
}

/** Короткая сумма для тесной сетки: «−40 тыс ₽», «1,2 млн ₽». */
function shortRub(value, sign = false) {
  const n = Number(value) || 0;
  const head = n < 0 ? "−" : sign && n > 0 ? "+" : "";
  const a = Math.abs(n);
  if (a >= 1e6) return `${head}${(a / 1e6).toFixed(1).replace(".", ",")} млн ₽`;
  if (a >= 1e4) return `${head}${Math.round(a / 1e3)} тыс ₽`;
  return `${head}${absNum(a)} ₽`;
}

function cardStat(label, value, tip = "", tone = "") {
  const tipAttr = tip ? ` data-tip="${esc(tip)}"` : "";
  return `<div class="cs${tone}"${tipAttr}><dt>${label}</dt><dd>${value}</dd></div>`;
}

function companyCardStats(company) {
  const c = company.counts || {};
  const money = companyMoney(company.id);
  const expected = Number(company.expected_rub) || 0;
  const expectedStat = cardStat(
    "Ожидается",
    expected ? signedSpan(expected, shortRub(expected, true)) : '<span class="t-mu">—</span>',
    `прибыль по сделкам в работе: ${rubText(expected, true)}, признаётся при доставке`,
  );
  if (company.kind === "carrier") {
    const row = carrierRow(company.id) || {};
    const util = row.utilization_pct ?? 0;
    const utilTip = `с грузом ${pctText(util)} · порожний подгон ${pctText(row.deadhead_time_pct)} · простой ${pctText(row.idle_pct)}<br><span class="t-mu">среднее по ${absNum(row.trucks || c.trucks)} машинам, рабочее время с начала прогона</span>`;
    const km = (row.loaded_km || 0) + (row.empty_km || 0);
    return [
      cardStat("Загрузка", `${pctText(util)}${timeShareBar(util, row.deadhead_time_pct, company.color)}`, utilTip),
      cardStat(
        "Простой",
        row.idle_pct == null ? "—" : pctText(row.idle_pct),
        `доля рабочего времени без рейса · среднее по ${absNum(row.trucks || c.trucks)} машинам`,
      ),
      cardStat(
        "Порожн.",
        row.empty_share_pct == null ? "—" : pctText(row.empty_share_pct),
        `порожний подгон ${absNum(row.empty_km)} из ${absNum(km)} км пробега`,
      ),
      cardStat(
        "Маржа",
        marginText(row.margin_pct),
        `прибыль ${signedRubText(row.profit_rub)} к себестоимости ${rubText(row.cost_rub)} · завершённые рейсы и в деле`,
        row.margin_pct != null && row.margin_pct < 0 ? " is-neg" : "",
      ),
      cardStat("Рейсы", `${absNum(row.active)} <small>· ${absNum(row.completed)}</small>`, "в деле · завершённые"),
      cardStat("Сделки", absNum(c.deals), "сделки с начала прогона"),
      cardStat("₽/км", row.rub_per_km == null ? "—" : absNum(row.rub_per_km), "выручка ТК на километр пробега, порожний включён"),
      expectedStat,
    ].join("");
  }
  const revenue = money ? money.revenue_rub : 0;
  const margin = money && revenue > 0 ? (100 * money.margin_rub) / revenue : null;
  const openOffers = company.kind === "forwarder" ? openOfferCount(company.id) : null;
  return [
    cardStat("Нераспр.", absNum(c.open_cargos), "свои живые грузы без сделки", c.open_cargos ? " is-warn" : ""),
    cardStat("В работе", absNum(c.active_trips), "перевозки в исполнении"),
    cardStat("Сделки", absNum(c.deals), "сделки с начала прогона"),
    cardStat(
      "Открытые",
      openOffers == null ? "—" : absNum(openOffers),
      "опросы, которые ещё идут",
    ),
    cardStat("Выручка", money ? shortRub(revenue) : "—", `признанная выручка доставленных грузов: ${rubText(revenue)}`),
    cardStat(
      "Маржа",
      marginText(margin),
      money ? `валовая маржа ${rubText(money.margin_rub)} к выручке` : "",
      margin != null && margin < 0 ? " is-neg" : "",
    ),
    expectedStat,
  ].join("");
}

/** Строка под показателями: то, чего нет в сетке. */
function companyCardFoot(company) {
  const c = company.counts || {};
  const part = (value, text, hint) => `<span class="${value ? "" : "is-zero"}" title="${esc(hint)}"><b>${absNum(value)}</b> ${text}</span>`;
  if (company.kind === "carrier") {
    const row = carrierRow(company.id) || {};
    return [
      part(c.trucks, "машин", "машин в парке"),
      part(c.free, "св.", "свободные машины сейчас"),
      part(row.rounds, "кругов", "пары рейсов «в круг» с участием ТК"),
      part(c.open_cargos, "предл.", "предложенные актуальные грузы"),
    ].join("");
  }
  const money = companyMoney(company.id);
  return [
    part(c.cargos_individual, "индивидуальных", "живые грузы своего потока, которые видит экспедитор, без общих лотов"),
    part(c.cargos_lots, "в лотах", "живые общие лоты, которые видит экспедитор"),
    money ? `<span title="постоянные расходы с начала прогона · ${absNum(company.fixed_cost_rub_per_month)} ₽/мес">расходы <b>${shortRub(-money.fixed_rub)}</b></span>` : "",
  ].join("");
}

function companyCardSpark(company) {
  const row = companyMoney(company.id);
  if (!row || !row.cum_rub || !row.cum_rub.length) return "";
  const last = row.cum_rub[row.cum_rub.length - 1];
  return sparkLine(row.cum_rub, last < 0 ? CH.red : CH.green);
}

/** Тело карточки компании: шапка, итог полосой, накопленный итог по дням и показатели по роли. */
function companyCardHtml(company) {
  const amount = Number(company.earned_rub) || 0;
  const kind = company.kind === "carrier" ? "ТК" : "экспедитор";
  const home = company.home && typeof cityName === "function" ? cityName(company.home) : company.home || "";
  const earnedCls = `card-earned${amount < 0 ? " is-neg" : ""}${amount === 0 ? " is-zero" : ""}`;
  return `<header>
      <span class="card-name"><i class="swatch" style="background:${esc(company.color)}"></i>${esc(company.name)}<span class="card-kind">${esc(kind)}${home ? ` · ${esc(home)}` : ""}</span></span>
      <span class="${earnedCls}">${esc(rubText(amount))}</span>
    </header>
    <div class="card-pl">${companyPlHtml(company)}</div>
    <div class="card-spark" data-tip="${esc(`<b>${esc(company.name)}</b>: накопленный итог на конец дня`)}">${companyCardSpark(company)}</div>
    <dl class="card-stats">${companyCardStats(company)}</dl>`;
}

function companyCardSig(company) {
  return [companyPlSig(company), companyMoney(company.id), carrierRow(company.id), openOfferCount(company.id)];
}

/* ---------- диаграмма парка ---------- */

const fleetEl = document.querySelector("#fleet");

function mskMidnight(ms) {
  const t = new Date(ms + MSK_MS);
  return Date.UTC(t.getUTCFullYear(), t.getUTCMonth(), t.getUTCDate()) - MSK_MS;
}

/**
 * Шкала «Парка» относительно прежней линейной: рабочий час ×2, нерабочий ×1/5.
 * Окно по-прежнему заполняет ось, поэтому на целом дне час получается примерно
 * ×2,1 и ×0,21, а рабочий час ровно в 10 раз шире нерабочего. Данные рейсов не меняются.
 */
const FLEET_DAY_WEIGHT = 2;
const FLEET_NIGHT_WEIGHT = 1 / 5;

function mskSodMs(ms) {
  return ((ms + MSK_MS) % DAY_MS + DAY_MS) % DAY_MS;
}

function fleetIsWork(ms, startMs, endMs) {
  if (startMs >= endMs) return true;
  const sod = mskSodMs(ms);
  return sod >= startMs && sod < endMs;
}

function fleetClock(sec) {
  const hour = Math.floor(sec / 3600) % 24;
  const minute = Math.floor((sec % 3600) / 60);
  return `${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}`;
}

function fleetHourShort(sec) {
  if (Math.floor((sec % 3600) / 60)) return fleetClock(sec);
  return String(Math.floor(sec / 3600) % 24).padStart(2, "0");
}

/** Кусочно-линейный X: [from, to] → [x0, x1], вес часа зависит от рабочего окна. */
function fleetTimeScale(from, to, x0, x1, startSec, endSec) {
  const startMs = startSec * 1000;
  const endMs = endSec * 1000;
  if (!(to > from) || !(x1 > x0)) return () => x0;
  const cuts = [from, to];
  for (let d = mskMidnight(from); d <= to; d += DAY_MS) {
    for (const sod of [0, startMs, endMs]) {
      const t = d + sod;
      if (t > from && t < to) cuts.push(t);
    }
  }
  cuts.sort((a, b) => a - b);
  const points = [];
  for (const t of cuts) {
    if (!points.length || t !== points[points.length - 1]) points.push(t);
  }
  const segs = [];
  let acc = 0;
  for (let i = 0; i < points.length - 1; i += 1) {
    const a = points[i];
    const b = points[i + 1];
    const weight = fleetIsWork(a, startMs, endMs) ? FLEET_DAY_WEIGHT : FLEET_NIGHT_WEIGHT;
    const mass = ((b - a) / HOUR_MS) * weight;
    segs.push({ a, b, mass, acc });
    acc += mass;
  }
  const total = acc || 1;
  const span = x1 - x0;
  return (t) => {
    if (t <= from) return x0;
    if (t >= to) return x1;
    let lo = 0;
    let hi = segs.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (t >= segs[mid].b) lo = mid + 1;
      else hi = mid;
    }
    const seg = segs[lo];
    const local = ((t - seg.a) / (seg.b - seg.a)) * seg.mass;
    return x0 + ((seg.acc + local) / total) * span;
  };
}

/** Полосы дня и ночи, засечки часов и подписи верхней строки. Высота блока не растёт. */
function fleetAxisPieces(from, to, x0, x1, startSec, endSec) {
  const X = fleetTimeScale(from, to, x0, x1, startSec, endSec);
  const startMs = startSec * 1000;
  const endMs = endSec * 1000;
  const open = fleetHourShort(startSec);
  const close = fleetHourShort(endSec);
  const pieces = [];
  const clip = (a, b) => {
    const lo = Math.max(a, from);
    const hi = Math.min(b, to);
    if (hi <= lo) return null;
    const x = X(lo);
    const w = X(hi) - x;
    if (w <= 0) return null;
    return { lo, hi, x, w };
  };
  for (let d = mskMidnight(from) - DAY_MS; d < to; d += DAY_MS) {
    const workA = d + startMs;
    const workB = d + endMs;
    const off = clip(workB, d + DAY_MS + startMs);
    const on = clip(workA, workB);
    if (off) pieces.push({ kind: "off", x: off.x, w: off.w, tip: `нерабочие ${fleetClock(endSec)}–${fleetClock(startSec)}` });
    if (!on) continue;
    pieces.push({ kind: "on", x: on.x, w: on.w, tip: `рабочие ${fleetClock(startSec)}–${fleetClock(endSec)}` });
    const mid = (workA + workB) / 2;
    const dateX = mid > from && mid < to ? X(mid) : null;
    if (dateX != null) pieces.push({ kind: "date", x: dateX, at: mid });
    const visibleHours = (on.hi - on.lo) / HOUR_MS;
    if (on.w / visibleHours >= 4) {
      for (let t = workA + HOUR_MS; t < workB; t += HOUR_MS) {
        if (t <= on.lo || t >= on.hi) continue;
        const x = X(t);
        if (dateX != null && Math.abs(x - dateX) < 16) continue;
        pieces.push({ kind: "tick", x });
      }
    }
    const gap = 34;
    if (on.w >= 72 && workA >= from && workA <= to) {
      const x = X(workA);
      if (dateX == null || x < dateX - gap) pieces.push({ kind: "hour", x: x + 2, text: open, anchor: "start" });
    }
    if (on.w >= 72 && workB >= from && workB <= to) {
      const x = X(workB);
      if (dateX == null || x > dateX + gap) pieces.push({ kind: "hour", x: x - 2, text: close, anchor: "end" });
    }
  }
  return pieces;
}

function fleetAxisSvg(pieces, top) {
  const head = top - 4;
  const labelY = top - 6;
  let bands = "";
  let marks = "";
  for (const piece of pieces) {
    if (piece.kind === "off") {
      bands += `<rect class="fleet-off" x="${f1(piece.x)}" y="0" width="${f1(piece.w)}" height="${head}" fill="${CH.night}" data-tip="${esc(piece.tip)}"/>`;
    } else if (piece.kind === "on") {
      bands += `<rect class="fleet-on" x="${f1(piece.x)}" y="0" width="${f1(piece.w)}" height="${head}" fill="rgba(240,180,41,0.22)" data-tip="${esc(piece.tip)}"/>`;
    } else if (piece.kind === "tick") {
      marks += `<line class="fleet-tick" x1="${f1(piece.x)}" x2="${f1(piece.x)}" y1="${labelY + 1}" y2="${head}" stroke="${CH.muted}" stroke-opacity=".75"/>`;
    } else if (piece.kind === "hour") {
      marks += `<text class="fleet-hour" x="${f1(piece.x)}" y="${labelY}" text-anchor="${piece.anchor}" font-size="9" fill="${CH.muted}">${esc(piece.text)}</text>`;
    } else if (piece.kind === "date") {
      marks += `<text x="${f1(piece.x)}" y="${labelY}" text-anchor="middle" class="ax">${day(new Date(piece.at).toISOString())}</text>`;
    }
  }
  return bands + marks;
}

function fleetTripIds() {
  const fleet = state && state.stats && state.stats.fleet;
  if (!fleet) return [];
  return uniqueIds(fleet.trucks.flatMap((truck) => truck.trips.map((trip) => trip.cargo_id)));
}

/** Высота строки машины: «Парк» заполняет свою панель по высоте; без размера панели — по высоте окна. */
function fleetRowHeight() {
  const trucks = (state && state.stats && state.stats.fleet && state.stats.fleet.trucks) || [];
  const room = fleetEl ? fleetEl.clientHeight : 0;
  if (room > 0 && trucks.length) {
    const groups = new Set(trucks.map((truck) => truck.company_id)).size;
    // 18 — шкала дат сверху, 4 + 15 — запас и метка «сейчас» снизу, 5 — зазор между ТК.
    const fit = Math.floor((room - 18 - 19 - Math.max(0, groups - 1) * 5) / trucks.length);
    return Math.max(9, Math.min(40, fit));
  }
  const height = window.innerHeight || 900;
  if (height >= 880) return 13;
  return height >= 760 ? 11 : 9;
}

function fleetSvg(w, fleet, now) {
  const from = now - 3 * DAY_MS;
  const to = now + 2 * DAY_MS;
  const top = 18;
  const rowH = fleetRowHeight();
  const groupGap = rowH >= 13 ? 5 : 3;
  const fontStyle = rowH >= 13 ? (rowH >= 20 ? ' style="font-size:12px"' : "") : ` style="font-size:${rowH - 0.5}px"`;
  const labelW = 50;
  // Справа две колонки: «загрузка» (полоса и процент к возможному пробегу) и «с грузом» (доля в уже пройденном).
  const barW = 22;
  const pctW = 32;
  const pctGap = 4;
  const colGap = 12;
  const shareW = 56;
  const carriers = state.companies.filter((company) => company.kind === "carrier").map((company) => company.id);
  const order = new Map(carriers.map((id, i) => [id, i]));
  const trucks = [...fleet.trucks].sort((a, b) => (order.get(a.company_id) ?? 99) - (order.get(b.company_id) ?? 99));
  const rows = [];
  let y = top;
  let prev = null;
  for (const truck of trucks) {
    if (prev !== null && prev !== truck.company_id) y += groupGap;
    rows.push({ truck, y });
    y += rowH;
    prev = truck.company_id;
  }
  const h = y + 4;
  const x0 = labelW;
  const shareRight = w - 2;
  const utilRight = shareRight - shareW - colGap;
  const utilBarX = utilRight - pctW - pctGap - barW;
  const x1 = utilBarX - 8;
  const startSec = typeof dayStartSec === "number" ? dayStartSec : 8 * 3600;
  const endSec = typeof dayEndSec === "number" ? dayEndSec : 18 * 3600;
  const X = fleetTimeScale(from, to, x0, x1, startSec, endSec);
  const colors = [...new Set(trucks.map((truck) => truck.company_id))];
  let s = `<defs>${colors
    .map(
      (id, i) =>
        `<pattern id="fleet-h${i}" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="5" height="5" fill="${companyColor(id)}" opacity=".22"/><rect width="2" height="5" fill="${companyColor(id)}"/></pattern>`,
    )
    .join("")}</defs>`;
  for (let d = mskMidnight(from) - DAY_MS; d < to; d += DAY_MS) {
    const a = Math.max(from, d + endSec * 1000);
    const b = Math.min(to, d + DAY_MS + startSec * 1000);
    if (b > a) s += `<rect x="${f1(X(a))}" y="${top - 4}" width="${f1(X(b) - X(a))}" height="${f1(h - top + 4)}" fill="${CH.night}"/>`;
  }
  s += fleetAxisSvg(fleetAxisPieces(from, to, x0, x1, startSec, endSec), top);
  for (const { truck, y: rowY } of rows) {
    const color = companyColor(truck.company_id);
    const hatch = `url(#fleet-h${colors.indexOf(truck.company_id)})`;
    s += `<text x="${x0 - 6}" y="${f1(rowY + rowH / 2 + 4)}" text-anchor="end" class="lb"${fontStyle}>${esc(truck.id)}</text>`;
    s += `<rect x="${x0}" y="${f1(rowY + rowH * 0.2)}" width="${f1(x1 - x0)}" height="${f1(rowH * 0.6)}" rx="2" fill="${CH.track}"/>`;
    // Кругорейс: рамка вокруг обоих плеч одной машины, одна на пару.
    const rounds = new Set();
    for (const trip of truck.trips) {
      if (!trip.pair_cargo_id || !trip.round_from || !trip.round_to) continue;
      const key = [trip.cargo_id, trip.pair_cargo_id].sort().join("+");
      if (rounds.has(key)) continue;
      rounds.add(key);
      const a = Math.max(Date.parse(trip.round_from), from);
      const b = Math.min(Date.parse(trip.round_to), to);
      if (b <= a) continue;
      // Край, обрезанный окном, остаётся открытым: рамка уходит за шкалу.
      const xa = X(a) - (a > from ? 1.5 : 0);
      const xb = X(b) + (b < to ? 1.5 : 0);
      s += `<rect class="fleet-round" data-round="${esc(key)}" x="${f1(xa)}" y="${f1(rowY + 0.5)}" width="${f1(Math.max(3, xb - xa))}" height="${f1(rowH - 1)}" rx="3"/>`;
    }
    for (const trip of truck.trips) {
      const depart = Date.parse(trip.depart_at);
      const pickup = Date.parse(trip.arrive_pickup);
      // Машина уже в городе погрузки: выезд = начало погрузки, подгона нет, ожидание до выезда не рисуем.
      const deadhead = trip.from_city !== trip.origin;
      const parts = [
        [depart, deadhead ? pickup : depart, "empty"],
        [Math.max(pickup, depart), Date.parse(trip.load_end), "hold"],
        [Date.parse(trip.load_end), Date.parse(trip.arrive_dest), "move"],
        [Date.parse(trip.arrive_dest), Date.parse(trip.unload_end), "hold"],
      ];
      const future = depart > now;
      let marks = "";
      for (const [a0, b0, kind] of parts) {
        const a = Math.max(a0, from);
        const b = Math.min(b0, to);
        if (b <= a) continue;
        const fill = kind === "empty" ? hatch : color;
        const opacity = (kind === "hold" ? 0.45 : 1) * (future ? 0.55 : 1);
        marks += `<rect x="${f1(X(a))}" y="${f1(rowY + rowH * 0.12)}" width="${f1(Math.max(1, X(b) - X(a)))}" height="${f1(rowH * 0.76)}" rx="2" fill="${fill}" opacity="${opacity}"/>`;
      }
      if (!marks) continue;
      const tip = [
        `<b>${esc(truck.id)} · ${esc(trip.cargo_id)}</b>`,
        `${esc(cityName(trip.origin))} → ${esc(cityName(trip.dest))}`,
        `<span class="t-mu">порожний</span> ${absNum(trip.deadhead_km)} км · <span class="t-mu">гружёный</span> ${absNum(trip.loaded_km)} км`,
        `<span class="t-mu">выезд</span> ${when(trip.depart_at)} · <span class="t-mu">погрузка</span> ${when(trip.load_start)}`,
        `<span class="t-mu">выгрузка до</span> ${when(trip.unload_end)} · ${esc(label(trip.state))}`,
        trip.pair_cargo_id ? `<span class="t-mu">кругорейс с</span> ${esc(trip.pair_cargo_id)}` : "",
        future ? '<span class="t-mu">запланирован · клик — карточка рейса</span>' : '<span class="t-mu">клик — карточка рейса</span>',
      ]
        .filter(Boolean)
        .join("<br>");
      const round = trip.pair_cargo_id ? ` data-round="${esc([trip.cargo_id, trip.pair_cargo_id].sort().join("+"))}"` : "";
      s += `<g class="fleet-trip" data-trip="${esc(trip.cargo_id)}"${round} data-tip="${esc(tip)}">${marks}</g>`;
    }
    const util = Math.max(0, Math.min(100, truck.utilization_pct || 0));
    const dead = Math.max(0, Math.min(100 - util, truck.deadhead_time_pct || 0));
    const idle = Math.max(0, 100 - util - dead);
    const share = Math.max(0, Math.min(100, truck.loaded_share_pct || 0));
    const barY = f1(rowY + rowH * 0.3);
    const barH = f1(Math.min(rowH * 0.4, 10));
    const textY = f1(rowY + rowH / 2 + 4);
    const utilTip = `<b>${esc(truck.id)}</b>: с грузом ${pctText(util)} рабочего времени с начала прогона<br>порожний подгон ${pctText(dead)} · простой ${pctText(idle)}`;
    s += `<g data-tip="${esc(utilTip)}">`;
    s += `<rect x="${utilBarX}" y="${barY}" width="${barW}" height="${barH}" rx="2" fill="${CH.track}"/>`;
    s += `<rect x="${f1(utilBarX + (barW * util) / 100)}" y="${barY}" width="${f1((barW * dead) / 100)}" height="${barH}" fill="${hatch}"/>`;
    s += `<rect x="${utilBarX}" y="${barY}" width="${f1((barW * util) / 100)}" height="${barH}" rx="2" fill="${CH.amber}"/>`;
    s += `<text x="${utilRight}" y="${textY}" text-anchor="end" class="lb"${fontStyle}>${Math.round(util)}%</text></g>`;
    s += `<g data-tip="${esc(`<b>${esc(truck.id)}</b>: гружёные ${pctText(share)} пробега. Порожний входит, простой нет.`)}">`;
    s += `<text x="${shareRight}" y="${textY}" text-anchor="end" class="lb"${fontStyle}>${Math.round(share)}%</text></g>`;
  }
  s += `<text x="${utilRight}" y="${top - 6}" text-anchor="end" class="ax">загрузка</text>`;
  s += `<text x="${shareRight}" y="${top - 6}" text-anchor="end" class="ax">с грузом</text>`;
  const xn = X(now);
  s += `<line x1="${f1(xn)}" x2="${f1(xn)}" y1="${top - 4}" y2="${h}" stroke="${CH.amber}" stroke-width="2"/>`;
  const stamp = when(new Date(now).toISOString()).slice(-5);
  s += `<rect x="${f1(xn - 21)}" y="${h}" width="42" height="14" rx="3" fill="${CH.amber}"/><text x="${f1(xn)}" y="${h + 10.5}" text-anchor="middle" class="now">${stamp}</text>`;
  return `<svg width="${w}" height="${h + 15}" viewBox="0 0 ${w} ${h + 15}" role="img" aria-label="Рейсы машин на шкале времени, рабочий час шире ночи в 10 раз">${s}</svg>`;
}

function renderFleet() {
  if (!fleetEl || !state.stats) return;
  const width = Math.floor(fleetEl.clientWidth);
  if (width <= 0) return;
  const now = nowMs();
  if (unchanged("fleet", [state.stats.fleet, Math.round(now / 300000), width, fleetRowHeight(), dayStartSec, dayEndSec])) return;
  fleetEl.innerHTML = state.stats.fleet.trucks.length ? fleetSvg(width, state.stats.fleet, now) : '<p class="freight-empty">Машин нет</p>';
  markFleetRound(fleetRound);
}

/** Наведение на плечо кругорейса подсвечивает оба плеча и рамку; переживает перерисовку. */
let fleetRound = null;

function markFleetRound(key) {
  fleetRound = key || null;
  if (!fleetEl) return;
  for (const node of fleetEl.querySelectorAll("[data-round]")) node.classList.toggle("is-round", node.dataset.round === fleetRound);
}

if (fleetEl) {
  fleetEl.addEventListener("click", (event) => {
    const hit = event.target.closest("[data-trip]");
    if (!hit || typeof openTrip !== "function") return;
    openTrip(hit.dataset.trip, { getIds: fleetTripIds });
  });
  fleetEl.addEventListener("mouseover", (event) => {
    const hit = event.target.closest(".fleet-trip");
    const key = hit ? hit.dataset.round || null : null;
    if (key !== fleetRound) markFleetRound(key);
  });
  fleetEl.addEventListener("mouseleave", () => markFleetRound(null));
}

/* ---------- вкладка «Итоги» ---------- */

const reportEl = document.querySelector("#view-report");

function legendHtml(items) {
  return items
    .map(([name, color, kind]) =>
      kind === "line"
        ? `<span><i class="ln" style="border-color:${color}"></i>${esc(name)}</span>`
        : kind === "dash"
          ? `<span><i class="ln dash" style="border-color:${color}"></i>${esc(name)}</span>`
          : `<span><i class="sw" style="background:${color}"></i>${esc(name)}</span>`,
    )
    .join("");
}

function profitLineSvg(w, stats) {
  const h = 260;
  const L = 60;
  const R = 112;
  const T = 10;
  const B = 24;
  const days = stats.days;
  const n = days.length;
  const rows = stats.companies;
  const ref = stats.fixed_ref_rub || [];
  const values = rows.flatMap((row) => row.cum_rub).concat(ref);
  const lo = Math.min(0, ...values);
  const hi = Math.max(0, ...values);
  const step = niceStep((hi - lo) / 6);
  const ylo = Math.floor(lo / step) * step;
  const yhi = Math.ceil(hi / step) * step || step;
  const X = (i) => (n === 1 ? (L + w - R) / 2 : L + (i * (w - L - R)) / (n - 1));
  const Y = (v) => T + ((yhi - v) / (yhi - ylo || 1)) * (h - T - B);
  let s = "";
  for (let v = ylo; v <= yhi + 1; v += step) {
    s += `<line x1="${L}" x2="${w - R}" y1="${f1(Y(v))}" y2="${f1(Y(v))}" stroke="${v === 0 ? CH.zero : CH.grid}"/>`;
    s += `<text x="${L - 8}" y="${f1(Y(v) + 4)}" text-anchor="end" class="ax">${kRub(v)}</text>`;
  }
  const every = Math.max(1, Math.ceil(n / Math.max(1, Math.floor((w - L - R) / 46))));
  days.forEach((iso, i) => {
    if (i % every === 0 || i === n - 1) s += `<text x="${f1(X(i))}" y="${h - 6}" text-anchor="middle" class="ax">${dayLabel(iso)}</text>`;
  });
  if (ref.length) s += `<path d="M${ref.map((v, i) => `${f1(X(i))},${f1(Y(v))}`).join(" L")}" fill="none" stroke="${CH.slate}" stroke-width="1.5" stroke-dasharray="4 4"/>`;
  for (const row of rows) {
    const color = companyColor(row.id);
    s += `<path d="M${row.cum_rub.map((v, i) => `${f1(X(i))},${f1(Y(v))}`).join(" L")}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round"/>`;
    s += `<circle cx="${f1(X(n - 1))}" cy="${f1(Y(row.cum_rub[n - 1]))}" r="3.5" fill="${color}" stroke="${CH.panel}" stroke-width="1.5"/>`;
  }
  const ends = rows.map((row) => ({ id: row.id, value: row.cum_rub[n - 1], y: Y(row.cum_rub[n - 1]) })).sort((a, b) => a.y - b.y);
  for (let i = 1; i < ends.length; i += 1) if (ends[i].y - ends[i - 1].y < 13) ends[i].y = ends[i - 1].y + 13;
  const overflow = ends.length ? ends[ends.length - 1].y - (h - B) : 0;
  if (overflow > 0) for (const end of ends) end.y -= overflow;
  for (const end of ends) {
    s += `<text x="${w - R + 8}" y="${f1(end.y + 4)}" class="lb"><tspan font-weight="600">${esc(end.id)}</tspan> <tspan class="mu">${kRub(end.value)}</tspan></text>`;
  }
  days.forEach((iso, i) => {
    const a = n === 1 ? L : i === 0 ? L : (X(i - 1) + X(i)) / 2;
    const b = n === 1 ? w - R : i === n - 1 ? w - R : (X(i) + X(i + 1)) / 2;
    const lines = [...rows]
      .sort((p, q) => q.cum_rub[i] - p.cum_rub[i])
      .map((row) => `<span style="color:${companyColor(row.id)}">●</span> ${esc(row.id)} ${rubText(row.cum_rub[i])}`);
    if (ref.length) lines.push(`<span class="t-mu">только постоянные ${rubText(ref[i])}</span>`);
    const tip = `<b>${dayLabel(iso)}${i === n - 1 ? " (сегодня)" : ""}</b><br>${lines.join("<br>")}`;
    s += `<g class="hov" data-tip="${esc(tip)}"><rect x="${f1(a)}" y="${T}" width="${f1(Math.max(1, b - a))}" height="${h - T - B}" fill="transparent"/><line x1="${f1(X(i))}" x2="${f1(X(i))}" y1="${T}" y2="${h - B}"/></g>`;
  });
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Накопленная прибыль компаний по дням">${s}</svg>`;
}

function coverageHtml(stats) {
  const rows = stats.companies.map((row) => ({ ...row, cov: row.fixed_rub > 0 ? (100 * row.margin_rub) / row.fixed_rub : null }));
  rows.sort((a, b) => (b.cov ?? -Infinity) - (a.cov ?? -Infinity));
  const lo = Math.min(0, ...rows.map((row) => row.margin_rub));
  const hi = Math.max(1, ...rows.map((row) => Math.max(row.margin_rub, row.fixed_rub))) * 1.08;
  const pos = (v) => ((v - lo) / (hi - lo)) * 100;
  const html = rows
    .map((row) => {
      const m = row.margin_rub;
      const left = m >= 0 ? pos(0) : pos(m);
      const width = Math.abs(pos(m) - pos(0));
      const tip = `<b>${esc(row.id)}</b><br>выручка ${rubText(row.revenue_rub)}<br>себестоимость ${rubText(-row.cost_rub)}<br>валовая маржа <b>${rubText(m)}</b><br>постоянные с начала прогона ${rubText(row.fixed_rub)}`;
      return `<span class="nm"><i class="sw round" style="background:${companyColor(row.id)}"></i>${esc(row.id)}</span>
        <span class="trk" data-tip="${esc(tip)}"><i class="z" style="left:${pos(0).toFixed(2)}%"></i><i class="m${m < 0 ? " is-neg" : ""}" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%"></i>${row.fixed_rub > 0 ? `<i class="tgt" style="left:${pos(row.fixed_rub).toFixed(2)}%"></i>` : ""}</span>
        <span class="v${row.cov !== null && row.cov < 0 ? " is-neg" : ""}">${row.cov === null ? "—" : pctText(row.cov)}</span>`;
    })
    .join("");
  const best = rows.find((row) => row.cov !== null);
  const worst = [...rows].reverse().find((row) => row.cov !== null);
  let note = "";
  if (best && worst && best !== worst) {
    note = `Лучше всех <b>${esc(best.id)}</b>: маржа покрывает <b>${pctText(Math.max(best.cov, 0))}</b> постоянных.`;
    note +=
      worst.margin_rub < 0
        ? ` У <b>${esc(worst.id)}</b> маржа отрицательная: рейсы убыточны ещё до постоянных расходов.`
        : ` Хуже всех <b>${esc(worst.id)}</b>: <b>${pctText(worst.cov)}</b>.`;
  }
  return { html, note };
}

/** Геометрия графика направлений. visible — сколько строк было видно до скролла. */
function directionFrame() {
  return { head: 22, row: 26, tail: 6, visible: 10 };
}

/** Высота окна графика: сколько занимали прежние 10 строк. Лишние направления скроллятся внутри. */
function directionsViewPx() {
  const frame = directionFrame();
  return frame.head + frame.visible * frame.row + frame.tail;
}

/** «средняя ATI 60 680 ₽ (53 300–97 580)». Скобки только если в снимке есть и мин, и макс. */
function atiAverageText(row) {
  if (row.ati_avg_rub == null) return "средняя ATI нет данных ATI";
  const avg = `средняя ATI ${rubText(row.ati_avg_rub)}`;
  if (row.ati_min_rub == null || row.ati_max_rub == null) return avg;
  return `${avg} (${absNum(row.ati_min_rub)}–${absNum(row.ati_max_rub)})`;
}

function directionsSvg(w, rows) {
  const frame = directionFrame();
  const rowH = frame.row;
  const L = Math.min(210, Math.max(150, w * 0.3));
  const R = 96;
  const T = frame.head;
  const h = T + rows.length * rowH + frame.tail;
  const values = rows.flatMap((row) => [row.avg_rub, row.ati_avg_rub, row.ati_min_rub, row.ati_max_rub]).filter((v) => v != null);
  const step = niceStep(Math.max(1, ...values) / 4);
  const hi = Math.ceil(Math.max(1, ...values) / step) * step;
  const X = (v) => L + (v / hi) * (w - L - R);
  let s = "";
  for (let v = 0; v <= hi + 1; v += step) {
    s += `<line x1="${f1(X(v))}" x2="${f1(X(v))}" y1="${T - 6}" y2="${h - 4}" stroke="${CH.grid}"/>`;
    s += `<text x="${f1(X(v))}" y="${T - 10}" text-anchor="middle" class="ax">${kRub(v)}</text>`;
  }
  s += `<text x="${w - 36}" y="${T - 10}" text-anchor="end" class="ax">к ATI</text><text x="${w - 2}" y="${T - 10}" text-anchor="end" class="ax">гр.</text>`;
  rows.forEach((row, i) => {
    const y = T + i * rowH + rowH / 2;
    const name = `${cityName(row.origin)} → ${cityName(row.dest)}`;
    const both = row.avg_rub != null && row.ati_avg_rub != null && row.ati_avg_rub > 0;
    const delta = both ? ((row.avg_rub - row.ati_avg_rub) / row.ati_avg_rub) * 100 : null;
    const tone = delta === null ? CH.slate : delta >= 0 ? CH.blue : CH.red;
    const tip = [
      `<b>${esc(name)}</b>`,
      `грузов ${row.count} (${pctText(row.share_pct, 1)}; ожидалось ${pctText(row.weight_pct, 1)})`,
      `средняя в прогоне ${row.avg_rub == null ? "—" : rubText(row.avg_rub)}${row.samples === 1 ? ", один груз" : ""}`,
      atiAverageText(row),
      delta === null ? "" : `разница ${signedPct(delta, 1)}`,
    ]
      .filter(Boolean)
      .join("<br>");
    s += `<g data-tip="${esc(tip)}"><rect x="0" y="${f1(y - rowH / 2)}" width="${w}" height="${rowH}" fill="transparent"/>`;
    s += `<text x="${f1(L - 12)}" y="${f1(y + 4)}" text-anchor="end" class="lb">${esc(name)}</text>`;
    if (row.ati_min_rub != null && row.ati_max_rub != null) {
      const x1 = X(Math.min(row.ati_min_rub, row.ati_max_rub));
      const x2 = X(Math.max(row.ati_min_rub, row.ati_max_rub));
      s += `<g class="ati-band"><line x1="${f1(x1)}" x2="${f1(x2)}" y1="${y}" y2="${y}" stroke="${CH.muted}" stroke-width="1.5"/>`;
      s += `<line x1="${f1(x1)}" x2="${f1(x1)}" y1="${f1(y - 4)}" y2="${f1(y + 4)}" stroke="${CH.muted}" stroke-width="1.5"/>`;
      s += `<line x1="${f1(x2)}" x2="${f1(x2)}" y1="${f1(y - 4)}" y2="${f1(y + 4)}" stroke="${CH.muted}" stroke-width="1.5"/></g>`;
    }
    if (both) s += `<line x1="${f1(X(Math.min(row.avg_rub, row.ati_avg_rub)))}" x2="${f1(X(Math.max(row.avg_rub, row.ati_avg_rub)))}" y1="${y}" y2="${y}" stroke="${tone}" stroke-width="3" stroke-opacity=".4"/>`;
    if (row.ati_avg_rub != null) s += `<circle cx="${f1(X(row.ati_avg_rub))}" cy="${y}" r="5.5" fill="${CH.panel}" stroke="${CH.muted}" stroke-width="1.8"/>`;
    if (row.avg_rub != null) s += `<circle cx="${f1(X(row.avg_rub))}" cy="${y}" r="5" fill="${tone}"/>`;
    s += `<text x="${w - 36}" y="${f1(y + 4)}" text-anchor="end" class="lb" style="fill:${tone};font-weight:600">${delta === null ? "—" : signedPct(delta)}</text>`;
    s += `<text x="${w - 2}" y="${f1(y + 4)}" text-anchor="end" class="lb mu">${row.count}</text></g>`;
  });
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Ставка прогона против средней ATI по направлениям, с минимумом и максимумом">${s}</svg>`;
}

function directionsNote() {
  const live = (state.freight && state.freight.live) || [];
  const deltas = live.map((row) => row.vs_avg_pct).filter((value) => typeof value === "number");
  const ladder = state.stats.ladder || { live: 0, at_ceiling: 0 };
  const parts = [];
  if (deltas.length) parts.push(`Живые грузы со ставкой: в среднем <b>${signedPct(sum(deltas) / deltas.length)}</b> к ATI по ${deltas.length}.`);
  if (ladder.live) {
    const carrier = Number(ladder.max_raise_carrier_pct);
    const group = Number(ladder.max_raise_group_pct);
    const carrierText = pctText(Number.isFinite(carrier) ? carrier : 20, Number.isInteger(carrier) ? 0 : 1);
    const groupText = pctText(Number.isFinite(group) ? group : 40, Number.isInteger(group) ? 0 : 1);
    parts.push(`На потолке лестницы (прямой груз ТК +${carrierText} к ATI, экспедитор и группа +${groupText}) уже <b>${ladder.at_ceiling} из ${ladder.live}</b>: ставку поднимать некуда, а машины нет.`);
  }
  return parts.join(" ");
}

function offerBucket(key) {
  return OFFER_OUTCOMES.some(([known]) => known === key) ? key : "other";
}

function avgRepliesText(value) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  const negative = Number(value) < 0;
  const [whole, frac] = Math.abs(Number(value)).toFixed(1).split(".");
  return `${negative ? "−" : ""}${whole},${frac}`;
}

function dialogsHtml(dialogs) {
  if (!dialogs) return { html: "", note: "" };
  const refusals = dialogs.refusals || {};
  const cells = [
    ["всего", dialogs.total, "#1f2b38", CH.text],
    ["открыты", dialogs.open, "#aab7c5", "#0b121a"],
    ["закрыты", dialogs.closed, "#5d6b7c", CH.text],
    ["со сделкой", dialogs.with_deal, "#55c48b", "#0b121a"],
    ["закрыты без сделки", dialogs.closed_without_deal, "#3d4b5a", CH.text],
    ["низкая ставка", refusals.low_rate || 0, "#f0b429", "#0b121a"],
    ["не успеть к погрузке", refusals.late || 0, "#f07167", "#0b121a"],
    ["нет машины", refusals.no_truck || 0, "#6cb0f0", "#0b121a"],
    ["реплик на диалог", dialogs.total ? avgRepliesText(dialogs.avg_replies) : "—", "#1f2b38", CH.text],
  ];
  const html = cells
    .map(([name, value, color, ink]) => {
      const shown = typeof value === "number" ? absNum(value) : value;
      const tip = `<b>${esc(name)}</b><br>${esc(shown)}`;
      return `<span class="cell" style="background:${color};color:${ink}" data-tip="${esc(tip)}"><b>${esc(shown)}</b><span>${esc(name)}</span></span>`;
    })
    .join("");
  let note = "";
  if (dialogs.total) {
    note = [
      `Открыты <b>${absNum(dialogs.open)}</b> из <b>${absNum(dialogs.total)}</b>, закрыты <b>${absNum(dialogs.closed)}</b>.`,
      `Со сделкой <b>${absNum(dialogs.with_deal)}</b>, закрыты без сделки <b>${absNum(dialogs.closed_without_deal)}</b>.`,
      `Отказы: низкая ставка <b>${absNum(refusals.low_rate || 0)}</b>, не успеть к погрузке <b>${absNum(refusals.late || 0)}</b>, нет машины <b>${absNum(refusals.no_truck || 0)}</b>.`,
      `В среднем <b>${avgRepliesText(dialogs.avg_replies)}</b> реплик на диалог.`,
    ].join(" ");
  }
  return { html, note };
}

function offersHtml(stats) {
  const forwarders = state.companies.filter((company) => company.kind === "forwarder").map((company) => company.id);
  const totals = {};
  let all = 0;
  const rows = forwarders
    .map((id) => {
      const raw = stats.offers[id] || {};
      const buckets = {};
      const other = [];
      for (const [key, count] of Object.entries(raw)) {
        const bucket = offerBucket(key);
        buckets[bucket] = (buckets[bucket] || 0) + count;
        totals[bucket] = (totals[bucket] || 0) + count;
        if (bucket === "other") other.push(`${label(key)} ${count}`);
      }
      const total = sum(Object.values(buckets));
      all += total;
      const segs = OFFER_OUTCOMES.map(([key, name, color]) => {
        const count = buckets[key] || 0;
        if (!count) return "";
        const share = (100 * count) / total;
        const extra = key === "other" && other.length ? `<br><span class="t-mu">${esc(other.join(", "))}</span>` : "";
        const tip = `<b>${esc(id)}</b> · ${name}<br>${absNum(count)} из ${absNum(total)} (${pctText(share, 1)})${extra}`;
        const ink = key === "released" || key === "other" ? CH.text : "#0b121a";
        return `<i style="flex:${count} 0 0;background:${color};color:${ink}" data-tip="${esc(tip)}">${share >= 9 ? pctText(share) : ""}</i>`;
      }).join("");
      return `<span class="nm"><i class="sw round" style="background:${companyColor(id)}"></i>${esc(id)}</span><span class="row">${segs || '<i class="empty"></i>'}</span><span class="tot">${absNum(total)}</span>`;
    })
    .join("");
  const used = OFFER_OUTCOMES.filter(([key]) => totals[key]);
  const legend = legendHtml(used.map(([, name, color]) => [name, color]));
  let note = "";
  if (all) {
    const [topKey, topCount] = Object.entries(totals).sort((a, b) => b[1] - a[1])[0];
    const topName = OFFER_OUTCOMES.find(([key]) => key === topKey)[1];
    note = `Главный исход — «${topName}»: <b>${pctText((100 * topCount) / all)}</b> запросов.`;
    if (topKey !== "low_rate") note += ` Из-за низкой ставки отказывают в <b>${pctText((100 * (totals.low_rate || 0)) / all)}</b>.`;
    note += ` До сделки доходит <b>${pctText((100 * (totals.confirmed || 0)) / all, 1)}</b>.`;
  }
  return { html: rows, legend, note };
}

function pairsHtml(stats) {
  const forwarders = state.companies.filter((company) => company.kind === "forwarder").map((company) => company.id);
  const carriers = state.companies.filter((company) => company.kind === "carrier").map((company) => company.id);
  const find = (observer, subject) => stats.ratings.find((row) => row.observer === observer && row.subject === subject);
  const shares = stats.ratings.filter((row) => row.requests > 0).map((row) => row.accepted / row.requests);
  const max = Math.max(0.0001, ...shares);
  let html = `<span></span>${carriers.map((id) => `<span class="hd">${esc(id)}</span>`).join("")}`;
  for (const fwd of forwarders) {
    html += `<span class="rh"><i class="sw round" style="background:${companyColor(fwd)}"></i>${esc(fwd)}</span>`;
    for (const car of carriers) {
      const row = find(fwd, car);
      if (!row || !row.requests) {
        html += `<span class="cell is-empty">—</span>`;
        continue;
      }
      const share = row.accepted / row.requests;
      const step = Math.min(HEAT_RAMP.length - 1, Math.round((share / max) * (HEAT_RAMP.length - 1)));
      const tip = `<b>${esc(fwd)} о ${esc(car)}</b><br>запросов ${row.requests}, «готов» ${row.accepted}, отмен ${row.cancels}, доставок ${row.delivered || 0}<br>рейтинг ${row.score.toFixed(3).replace(".", ",")}`;
      html += `<span class="cell" style="background:${HEAT_RAMP[step]};color:${step >= 4 ? "#0b121a" : CH.text}" data-tip="${esc(tip)}"><b>${pctText(share * 100, 1)}</b><span>${row.accepted} из ${row.requests}</span></span>`;
    }
  }
  return html;
}

function daysSvg(w, stats) {
  const h = 170;
  const L = 30;
  const R = 4;
  const T = 8;
  const B = 22;
  const days = stats.days;
  const n = days.length;
  const series = [
    [stats.cargos.created, "создано", CH.blue],
    [stats.cargos.delivered, "доставлено", CH.green],
    [stats.cargos.expired, "снято", CH.red],
  ];
  const max = Math.max(5, ...series.flatMap(([values]) => values));
  const step = niceStep(max / 4);
  const top = Math.ceil(max / step) * step;
  const gw = (w - L - R) / n;
  const bw = Math.max(1, Math.min(20, (gw - 10) / 3));
  const Y = (v) => T + ((top - v) / top) * (h - T - B);
  let s = "";
  for (let v = 0; v <= top; v += step) {
    s += `<line x1="${L}" x2="${w - R}" y1="${f1(Y(v))}" y2="${f1(Y(v))}" stroke="${v === 0 ? CH.zero : CH.grid}"/>`;
    s += `<text x="${L - 6}" y="${f1(Y(v) + 4)}" text-anchor="end" class="ax">${v}</text>`;
  }
  const every = Math.max(1, Math.ceil(n / Math.max(1, Math.floor((w - L - R) / 42))));
  days.forEach((iso, i) => {
    const cx = L + gw * i + gw / 2;
    const today = i === n - 1;
    const tip = `<b>${dayLabel(iso)}${today ? " (сегодня)" : ""}</b><br>${series.map(([values, name]) => `${name} ${values[i]}`).join("<br>")}`;
    s += `<g data-tip="${esc(tip)}"><rect x="${f1(cx - gw / 2)}" y="${T}" width="${f1(gw)}" height="${h - T - B}" fill="transparent"/>`;
    series.forEach(([values, , color], k) => {
      const v = values[i];
      if (!v) return;
      const x = cx + (k - 1.5) * (bw + 1) + 0.5;
      s += `<rect x="${f1(x)}" y="${f1(Y(v))}" width="${f1(bw)}" height="${f1(Y(0) - Y(v))}" rx="2" fill="${color}" opacity="${today ? 0.45 : 1}"/>`;
    });
    if (i % every === 0 || today) s += `<text x="${f1(cx)}" y="${h - 6}" text-anchor="middle" class="ax">${dayLabel(iso)}</text>`;
    s += "</g>";
  });
  return {
    svg: `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Создано, доставлено и снято грузов по дням">${s}</svg>`,
    legend: legendHtml(series.map(([, name, color]) => [name, color])),
  };
}

function phaseNote(block) {
  return `завершены ${absNum(block.completed)} · в деле ${absNum(block.active)}`;
}

/** Доля стороны в прибыли рейсов через экспедитора. Сумма не положительная — не «0 %». */
function shareCell(pct, n, rub, title, color, ink) {
  if (!n || pct == null) {
    return "";
  }
  const paint = Number(pct) < 0 ? "#f07167" : color;
  const tip = `<b>${esc(title)}</b><br>${marginText(pct)} общей прибыли · ${signedRubText(rub)} по ${absNum(n)} ${plural(n, "рейсу", "рейсам", "рейсам")}<br><span class="t-mu">доли по сумме рублей, не среднее по рейсам</span><br><span class="t-mu">не маржа к цене и не маржа к себестоимости</span>`;
  return `<span class="cell" style="background:${paint};color:${ink}" data-tip="${esc(tip)}"><b>${marginText(pct)}</b><span>${esc(title)}</span></span>`;
}

function marginSplitHtml(split) {
  const via = (split && split.via) || { trips: 0 };
  if (!via.trips) return { html: "", note: "Нет грузов через экспедитора." };
  if (!via.split_n || via.forwarder_share_pct == null || via.carrier_share_pct == null) {
    return { html: "", note: "Доли не посчитать: сумма прибылей нулевая или отрицательная." };
  }
  const html = [
    shareCell(via.forwarder_share_pct, via.split_n, via.forwarder_profit_rub, "экспедитор, доля прибыли", "#6cb0f0", "#0b121a"),
    shareCell(via.carrier_share_pct, via.split_n, via.carrier_profit_rub, "ТК, доля прибыли", "#55c48b", "#0b121a"),
  ].join("");
  let note = `${phaseNote(via)}. Сумма по ${absNum(via.split_n)} ${plural(via.split_n, "рейсу", "рейсам", "рейсам")}: экспедитор ${signedRubText(via.forwarder_profit_rub)}, ТК ${signedRubText(via.carrier_profit_rub)}.`;
  const loss = via.carrier_loss_trips || 0;
  if (loss > 0) {
    const tail = Number(via.carrier_profit_rub) < 0 ? "и в сумме ТК в минусе" : "в сумме он погашен остальными";
    note += ` На ${absNum(loss)} ${plural(loss, "рейсе", "рейсах", "рейсах")} ТК в убытке, ${tail}.`;
  }
  return { html, note };
}

function directProfitHtml(split) {
  const direct = (split && split.direct) || { trips: 0 };
  if (!direct.trips || direct.avg_profit_rub == null) return { html: "", note: "Нет прямых грузов без экспедитора." };
  const value = Number(direct.avg_profit_rub);
  const color = value < 0 ? "#f07167" : value > 0 ? "#55c48b" : "#5d6b7c";
  const tip = `<b>средняя прибыль ТК</b><br>${signedRubText(value)} на рейс · ${phaseNote(direct)}`;
  let html = `<span class="cell" style="background:${color};color:#0b121a" data-tip="${esc(tip)}"><b>${signedRubText(value)}</b><span>на рейс, ₽</span></span>`;
  let note = `${phaseNote(direct)}.`;
  if (direct.rate_n && direct.avg_profit_pct != null) {
    const pct = Number(direct.avg_profit_pct);
    const pctColor = pct < 0 ? "#f07167" : pct > 0 ? "#55c48b" : "#5d6b7c";
    const pctTip = `<b>к ставке заказчика</b><br>${marginText(pct)} · рейсов ${absNum(direct.rate_n)}<br><span class="t-mu">прибыль ТК / ставка, равный вес рейса</span>`;
    html += `<span class="cell" style="background:${pctColor};color:#0b121a" data-tip="${esc(pctTip)}"><b>${marginText(pct)}</b><span>к ставке</span></span>`;
    const skipped = direct.trips - direct.rate_n;
    if (skipped > 0) {
      note += ` Процент к ставке — по ${absNum(direct.rate_n)} ${plural(direct.rate_n, "рейсу", "рейсам", "рейсам")}. ${absNum(skipped)} ${plural(skipped, "рейс", "рейса", "рейсов")} не ${plural(skipped, "вошёл", "вошли", "вошли")}: нет ставки.`;
    }
  } else {
    html += `<span class="cell is-empty" data-tip="${esc("<b>к ставке заказчика</b><br>ставку делить нельзя")}"><b>нет ставки</b><span>к ставке</span></span>`;
    note += " Процент к ставке не посчитать: нет ставки.";
  }
  return { html, note };
}

function setHtml(selector, html) {
  const node = reportEl.querySelector(selector);
  if (node) node.innerHTML = html;
}

function chartWidth(selector) {
  const node = reportEl.querySelector(selector);
  return node ? Math.floor(node.clientWidth) : 0;
}

function renderReport() {
  if (!reportEl || reportEl.hidden || !state.stats || !state.freight) return;
  const stats = state.stats;
  const live = (state.freight.live || []).map((row) => row.vs_avg_pct);
  const widths = ["#rep-line", "#rep-dirs", "#rep-days"].map(chartWidth);
  const split = state.freight.trips && state.freight.trips.role_margin;
  if (unchanged("report", [stats.days, stats.cargos, stats.companies, stats.offers, stats.ratings, stats.ladder, stats.dialogs, state.freight.directions, live, widths, split])) return;
  const first = stats.days[0];
  const last = stats.days[stats.days.length - 1];
  setHtml("#rep-range", `${dayLabel(first)} — ${dayLabel(last)} · ${stats.days.length} ${plural(stats.days.length, "день", "дня", "дней")} · грузов ${state.freight.cargos.created || 0} · сделок ${state.deals.length}`);
  if (widths[0] > 0) setHtml("#rep-line", profitLineSvg(widths[0], stats));
  setHtml(
    "#rep-line-legend",
    legendHtml([
      ...stats.companies.map((row) => [row.id, companyColor(row.id), "line"]),
      ...(stats.fixed_ref_rub ? [["только постоянные", CH.slate, "dash"]] : []),
    ]),
  );
  const coverage = coverageHtml(stats);
  setHtml("#rep-coverage", coverage.html);
  setHtml("#rep-coverage-note", coverage.note);
  const margin = marginSplitHtml(split);
  setHtml("#rep-margin-split", margin.html);
  setHtml("#rep-margin-note", margin.note);
  const direct = directProfitHtml(split);
  setHtml("#rep-direct-profit", direct.html);
  setHtml("#rep-direct-note", direct.note);
  const directions = state.freight.directions || [];
  const dirsNode = reportEl.querySelector("#rep-dirs");
  if (dirsNode) dirsNode.style.maxHeight = `${directionsViewPx()}px`;
  if (widths[1] > 0) setHtml("#rep-dirs", directions.length ? directionsSvg(widths[1], directions) : '<p class="freight-empty">Грузов ещё нет</p>');
  setHtml("#rep-dirs-note", directionsNote());
  const offers = offersHtml(stats);
  setHtml("#rep-offers", offers.html);
  setHtml("#rep-offers-legend", offers.legend);
  setHtml("#rep-offers-note", offers.note);
  const dialogs = dialogsHtml(stats.dialogs);
  setHtml("#rep-dialogs", dialogs.html);
  setHtml("#rep-dialogs-note", dialogs.note);
  setHtml("#rep-pairs", pairsHtml(stats));
  const carriers = state.companies.filter((company) => company.kind === "carrier").length;
  const pairs = reportEl.querySelector("#rep-pairs");
  if (pairs) pairs.style.gridTemplateColumns = `64px repeat(${Math.max(1, carriers)}, minmax(0, 1fr))`;
  if (widths[2] > 0) {
    const chart = daysSvg(widths[2], stats);
    setHtml("#rep-days", chart.svg);
    setHtml("#rep-days-legend", chart.legend);
  }
  for (const note of reportEl.querySelectorAll(".insight")) note.hidden = !note.innerHTML.trim();
}

function plural(n, one, few, many) {
  const tail = n % 100;
  if (tail >= 11 && tail <= 14) return many;
  if (n % 10 === 1) return one;
  if (n % 10 >= 2 && n % 10 <= 4) return few;
  return many;
}

/** Всё, что рисует этот файл. Зовётся на каждый кадр снимка и при смене вкладки. */
function renderStats() {
  if (!state || !state.stats) return;
  renderKpis();
  renderFleet();
  renderReport();
}

let statsResize = null;
window.addEventListener("resize", () => {
  clearTimeout(statsResize);
  statsResize = setTimeout(() => {
    if (typeof renderSigs !== "undefined") {
      renderSigs.delete("fleet");
      renderSigs.delete("report");
    }
    renderStats();
  }, 120);
});
