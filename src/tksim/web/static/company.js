const companyId = decodeURIComponent(location.pathname.replace(/^\/company\//, "").replace(/\/$/, ""));
const clockEl = document.querySelector("#clock");
const headEl = document.querySelector("#company-head");
const busEl = document.querySelector("#bus-label");
const trucksEl = document.querySelector("#trucks");
const cargosEl = document.querySelector("#cargos");
const tripListEl = document.querySelector("#trip-list");
const ratingsEl = document.querySelector("#ratings");
const moneySummaryEl = document.querySelector("#money-summary");
const moneyHistoryEl = document.querySelector("#money-history");
const statsEl = document.querySelector("#company-stats");
const offlineEl = document.querySelector("#offline");
const dialog = document.querySelector("#event-dialog");
const threadDialog = document.querySelector("#thread-dialog");
const cargoDialog = document.querySelector("#cargo-dialog");
const missDialog = document.querySelector("#miss-dialog");
const missText = document.querySelector("#miss-text");

let payload = null;
let cityByCode = new Map();
let openThreadId = null;
let openCargoId = null;
let openEventId = null;
let openCargoKind = "cargo";
let suppressLinkClear = false;
let deepLinkDone = false;
/** Id последнего запрошенного груза/диалога: устаревший ответ SSE/листалки не перетирает DOM. */
let cargoFetchWant = null;
let threadFetchWant = null;
/** Поколение листалки: поздний ответ со старым id не откатывает карточку. */
let cargoGen = 0;
let threadGen = 0;
let cargoBrowseIds = () => [];
let threadBrowseIds = () => [];
let eventBrowseRows = () => [];

function cityName(code) {
  return cityByCode.get(code)?.name || code;
}

function cityText(text) {
  if (!text || !cityByCode.size) return text;
  return String(text).replace(/[a-z]+/g, (word) => cityByCode.get(word)?.name || word);
}

const RECONNECT_MS = 3000;

function setOffline(offline) {
  offlineEl.hidden = !offline;
}

/** fetch, который при обрыве связи включает баннер, а при ответе — гасит; null вместо исключения. */
async function api(url, options) {
  try {
    // Без no-store браузер подставляет кэш GET, и баннер гаснет, хотя сервер уже недоступен.
    const response = await fetch(url, { cache: "no-store", ...options });
    setOffline(false);
    return response;
  } catch {
    setOffline(true);
    return null;
  }
}

async function refresh() {
  const response = await api(`/api/companies/${encodeURIComponent(companyId)}`);
  if (!response) {
    setTimeout(() => refreshSoon(true), RECONNECT_MS);
    return;
  }
  if (!response.ok) {
    headEl.textContent = "Компания не найдена";
    return;
  }
  try {
    payload = await response.json();
  } catch (error) {
    console.error(error);
    return;
  }
  cityByCode = new Map((payload.cities || []).map((city) => [city.code, city]));
  renderAll();
  if (!deepLinkDone) {
    deepLinkDone = true;
    await applyDeepLink();
  }
}

/** Список панели. Повтор того же снимка не трогает DOM: SSE каждую секунду иначе не даёт отрисоваться. */
function paintList(key, list, rows, renderItem, emptyText) {
  const data = rows || [];
  let sig;
  try {
    sig = JSON.stringify(data);
  } catch (error) {
    console.error(error);
    sig = "";
  }
  if (renderSigs.get(key) === sig) return;
  try {
    const focused = list.contains(document.activeElement) ? document.activeElement.dataset.key : null;
    const items = data.map(renderItem);
    list.replaceChildren(...items);
    if (focused) {
      const link = [...list.querySelectorAll("[data-key]")].find((item) => item.dataset.key === focused);
      if (link) link.focus({ preventScroll: true });
    }
    if (!items.length && emptyText) {
      const empty = document.createElement("li");
      empty.textContent = emptyText;
      list.append(empty);
    }
    renderSigs.set(key, sig);
  } catch (error) {
    console.error(error);
    renderSigs.delete(key);
  }
}

function renderAll() {
  try {
    renderHead();
  } catch (error) {
    console.error(error);
  }
  try {
    renderStats();
  } catch (error) {
    console.error(error);
  }
  paintList("trucks", trucksEl, payload.trucks, renderTruck, "Нет машин");
  paintList("trips", tripListEl, tripDealRows(), renderTripDeal, "Нет рейсов и сделок");
  paintList("cargos", cargosEl, cargoOfferRows(), renderCargoRow, "Нет грузов и предложений");
  if (typeof threadPager !== "undefined" && typeof threadDialog !== "undefined" && threadDialog.open) threadPager.sync();
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
  try {
    renderMoney();
  } catch (error) {
    console.error(error);
  }
  paintList("ratings", ratingsEl, payload.ratings, renderRating, "Пока нет оценок контрагентов");
}

function renderHead() {
  if (payload.labels) setLabels(payload.labels);
  const company = payload.company;
  document.title = `tksim · ${company.name}`;
  const settingsLink = document.querySelector("#company-settings");
  if (settingsLink) settingsLink.href = `/company/${encodeURIComponent(companyId)}/settings`;
  headEl.replaceChildren();
  const swatch = document.createElement("i");
  swatch.className = "swatch";
  swatch.style.background = company.color;
  const title = document.createElement("span");
  title.textContent = `${company.name} · ${payload.home_name}`;
  const counts = document.createElement("div");
  counts.className = "counts-inline";
  for (const [name, value] of [
    ["маш", company.counts.trucks],
    ["св", company.counts.free],
    ["гр", company.counts.cargos],
    ["сд", company.counts.deals],
    ["заработано", `${money(company.earned_rub)} ₽`],
  ]) {
    const item = document.createElement("span");
    const strong = document.createElement("b");
    strong.textContent = String(value);
    item.append(strong, ` ${name}`);
    counts.append(item);
  }
  headEl.append(swatch, title, counts);
  busEl.textContent = `LocalBus · ${payload.rates_label || "демо-ставки"}`;
  const clock = payload.clock;
  clockEl.textContent = `${when(clock.sim_now)} · ×${clock.accel}${clock.paused ? " · пауза" : ""}`;
  clockEl.dateTime = clock.sim_now;
  renderDailyCall();
}

const SVG_NS = "http://www.w3.org/2000/svg";
let statsSig = "";

function kmText(value) {
  return `${money(Math.round(Number(value) || 0))} км`;
}

function roundsWord(count) {
  const tail = count % 100;
  if (tail >= 11 && tail <= 14) return "кругов";
  if (count % 10 === 1) return "круг";
  return count % 10 >= 2 && count % 10 <= 4 ? "круга" : "кругов";
}

function svgNode(name, attrs) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

/** Накопленная прибыль по дням: линия, нулевая отметка и точка последнего дня. */
function statSpark(values, days) {
  const box = document.createElement("div");
  box.className = "stat-viz";
  if (!values || values.length < 2) return box;
  const width = 200;
  const height = 36;
  const pad = 4;
  const low = Math.min(0, ...values);
  const high = Math.max(0, ...values);
  const span = high - low || 1;
  const x = (index) => pad + (index * (width - 2 * pad)) / (values.length - 1);
  const y = (value) => pad + ((high - value) * (height - 2 * pad)) / span;
  const svg = svgNode("svg", { viewBox: `0 0 ${width} ${height}`, preserveAspectRatio: "none", role: "img" });
  const last = values[values.length - 1];
  const title = svgNode("title", {});
  title.textContent = `Накопленная прибыль по дням: ${day(days[0])} — ${day(days[days.length - 1])}, сейчас ${signedMoney(last)} ₽`;
  svg.append(
    title,
    svgNode("line", { class: "spark-zero", x1: pad, x2: width - pad, y1: y(0), y2: y(0) }),
    svgNode("polyline", {
      class: "spark-line",
      points: values.map((value, index) => `${x(index).toFixed(1)},${y(value).toFixed(1)}`).join(" "),
    }),
  );
  box.append(svg);
  // Точка — отдельным элементом: при растянутом viewBox круг в SVG стал бы овалом.
  const dot = document.createElement("i");
  dot.className = "spark-dot";
  dot.style.left = `${(x(values.length - 1) / width) * 100}%`;
  dot.style.top = `${(y(last) / height) * 100}%`;
  box.append(dot);
  return box;
}

/** Доля в целом: закрашенная часть и остаток дорожки с зазором между ними. */
function statMeter(sharePct, title) {
  const box = document.createElement("div");
  box.className = "stat-viz";
  const bar = document.createElement("div");
  bar.className = "stat-meter";
  bar.title = title;
  const fill = document.createElement("i");
  const share = Math.max(0, Math.min(100, Number(sharePct) || 0));
  fill.style.flexBasis = `${share}%`;
  const rest = document.createElement("i");
  rest.className = "rest";
  rest.style.flexBasis = `${100 - share}%`;
  bar.append(fill, rest);
  box.append(bar);
  return box;
}

function statTile({ name, value, unit, tone, viz, facts }) {
  const tile = document.createElement("article");
  tile.className = `stat${tone ? ` ${tone}` : ""}`;
  const head = document.createElement("h3");
  head.textContent = name;
  const big = document.createElement("p");
  big.className = "stat-v";
  big.textContent = value;
  if (unit) {
    const small = document.createElement("small");
    small.textContent = ` ${unit}`;
    big.append(small);
  }
  const sub = document.createElement("p");
  sub.className = "stat-s";
  for (const [text, strong] of facts.filter(Boolean)) {
    const part = document.createElement("span");
    if (strong != null) {
      const b = document.createElement("b");
      b.textContent = strong;
      part.append(b, ` ${text}`);
    } else {
      part.textContent = text;
    }
    sub.append(part);
  }
  tile.append(head, big, viz || statMeter(0, ""), sub);
  if (!viz) tile.querySelector(".stat-viz").classList.add("is-empty");
  return tile;
}

function companyStatTiles(stats, kind) {
  const { trips, km, money: cash, cargos, fleet } = stats;
  const carrier = kind === "carrier";
  const loadedShare = km.total ? (100 * km.loaded) / km.total : 0;
  const closed = cargos.delivered + cargos.expired;
  const tiles = [
    {
      name: "Рейсы",
      value: money(trips.total),
      viz: trips.total
        ? statMeter((100 * trips.completed) / trips.total, `Завершено ${trips.completed} из ${trips.total}`)
        : null,
      facts: [
        ["завершено", money(trips.completed)],
        ["в работе", money(trips.active)],
        trips.rounds ? [roundsWord(trips.rounds), money(trips.rounds)] : null,
      ],
    },
    {
      name: carrier ? "Пробег" : "Пробег с грузом",
      value: money(km.total),
      unit: "км",
      viz:
        carrier && km.total
          ? statMeter(loadedShare, `Гружёный ${kmText(km.loaded)}, порожний ${kmText(km.empty)}`)
          : null,
      facts: carrier
        ? [
            ["гружёный", money(km.loaded)],
            ["порожний", money(km.empty)],
            km.empty_share_pct == null ? null : [`порожнего ${pctOne(km.empty_share_pct)}`],
          ]
        : [km.avg_loaded == null ? ["рейсов пока нет"] : ["км средний рейс", money(Math.round(km.avg_loaded))]],
    },
    {
      name: "Выручка",
      value: money(cash.revenue_rub),
      unit: "₽",
      facts: [
        cash.rub_per_km == null ? null : ["₽/км", money(Math.round(cash.rub_per_km))],
        [carrier ? "₽ себестоимость" : "₽ перевозчикам", money(cash.cost_rub)],
        cash.margin_pct == null ? null : [`маржа ${pctOne(cash.margin_pct)}`],
      ],
    },
    {
      name: "Заработано",
      value: signedMoney(cash.earned_rub),
      unit: "₽",
      tone: cash.earned_rub < 0 ? "is-neg" : "",
      viz: cash.cum_rub.length > 1 ? statSpark(cash.cum_rub, cash.days) : null,
      facts: [
        ["₽ ожидается", signedMoney(cash.expected_rub)],
        cash.fixed_rub ? ["₽ постоянные", `−${money(cash.fixed_rub)}`] : null,
      ],
    },
    {
      name: "Грузы",
      value: money(cargos.total),
      viz: closed
        ? statMeter((100 * cargos.delivered) / closed, `Доставлено ${cargos.delivered}, снято ${cargos.expired}`)
        : null,
      facts: [
        ["доставлено", money(cargos.delivered)],
        ["в работе", money(cargos.live)],
        ["снято", money(cargos.expired)],
      ],
    },
  ];
  if (fleet) {
    tiles.push({
      name: "Загрузка парка",
      value: fleet.utilization_pct == null ? "—" : pctOne(fleet.utilization_pct).replace(" %", ""),
      unit: "%",
      viz: fleet.utilization_pct == null ? null : statMeter(fleet.utilization_pct, "Доля времени машин в рейсах"),
      facts: [
        ["машин", money(fleet.trucks)],
        ["свободно", money(fleet.free)],
        fleet.idle_pct == null ? null : [`простой ${pctOne(fleet.idle_pct)}`],
      ],
    });
  }
  return tiles;
}

function renderStats() {
  if (!statsEl || !payload.stats) return;
  const sig = JSON.stringify(payload.stats);
  if (sig === statsSig) return;
  statsEl.replaceChildren(...companyStatTiles(payload.stats, payload.company.kind).map(statTile));
  statsSig = sig;
}

function renderTruck(truck) {
  const item = document.createElement("li");
  const moving = (truck.segments || []).find((segment) => segment.kind === "move");
  const place = moving
    ? `${cityName(moving.origin)}→${cityName(moving.dest)}${moving.empty ? " · порожний" : ""}`
    : cityName(truck.city);
  item.textContent = `${truck.id} · ${truck.state_label || label(truck.state)} · ${place}${truck.cargo_id ? ` · ${truck.cargo_id}` : ""}`;
  return item;
}

const TRIP_NOTE = { to_pickup: "порожний", loading: "ожидание", in_transit: "в пути", unloading: "выгрузка", delivered: "доставлен" };

/** Рейсы и сделки одним списком: строка на груз. Сначала рейсы в работе, затем сделки (свежие сверху), затем чужие рейсы видимых грузов. */
function tripDealRows() {
  const trips = payload.trips || [];
  const deals = payload.deals || [];
  const tripBy = new Map(trips.map((trip) => [trip.cargo_id, trip]));
  const dealBy = new Map(deals.map((deal) => [deal.cargo_id, deal]));
  const rows = [];
  const seen = new Set();
  const push = (cargoId) => {
    if (seen.has(cargoId)) return;
    seen.add(cargoId);
    rows.push({ cargo_id: cargoId, trip: tripBy.get(cargoId) || null, deal: dealBy.get(cargoId) || null });
  };
  for (const trip of trips) if (trip.phase !== "completed") push(trip.cargo_id);
  for (const deal of deals) push(deal.cargo_id);
  for (const trip of trips) push(trip.cargo_id);
  return rows.slice(0, 200);
}

/** Грузы и актуальные предложения одним списком: живые по времени актуализации, закрытые грузы — в конце. */
function cargoOfferRows() {
  const direct = (payload.cargos || []).map((cargo) => ({ source: "direct", cargo_id: cargo.id, updated_at: cargo.updated_at, cargo }));
  const offers = (payload.offers || []).map((offer) => ({ source: "offer", cargo_id: offer.cargo_id, updated_at: offer.updated_at, offer }));
  const closed = (row) => row.source === "direct" && (row.cargo.state === "delivered" || row.cargo.state === "expired");
  const live = [...offers, ...direct.filter((row) => !closed(row))];
  live.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
  return [...live, ...direct.filter(closed)].slice(0, 200);
}

function span(className, text) {
  const node = document.createElement("span");
  node.className = className;
  node.textContent = text;
  return node;
}

function rowLine(className, ...parts) {
  const line = document.createElement("div");
  line.className = className;
  line.append(...parts.filter(Boolean));
  return line;
}

function entityLink(kind, id, className, text, onOpen) {
  const link = document.createElement("a");
  link.href = entityHref(kind, id);
  link.className = className;
  link.dataset.key = `${kind}:${id}`;
  link.textContent = text;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    onOpen();
  });
  return link;
}

function dialogLink(id, getIds) {
  return entityLink("dialog", id, "linkish row-dialog", "диалог", () => openThread(id, { getIds }));
}

function dealDialogIds() {
  return uniqueIds(tripDealRows().map((row) => row.deal && row.deal.dialog_id).filter(Boolean));
}

function offerDialogIds() {
  return uniqueIds(((payload && payload.offers) || []).map((offer) => offer.conversation_id).filter(Boolean));
}

function partiesText(row) {
  const kind = row.kind;
  if (!kind) return "";
  if (kind === "own_fleet") return `свой парк ${row.carrier_id}`;
  return `${label(kind)} ${row.customer_id} → ${row.carrier_id}`;
}

function renderTripDeal(row) {
  const { trip, deal } = row;
  const item = document.createElement("li");
  const src = trip || deal;
  const status = trip ? trip.status : deal.cargo_state === "expired" ? "expired" : "planned";
  const note = trip
    ? (trip.empty ? "порожний" : TRIP_NOTE[trip.status] || "")
    : status === "expired" ? "снят" : deal.cargo_state === "delivered" ? "доставлен" : "назначен";
  const route = `${cityName(src.origin)} → ${cityName(src.dest)}`;
  const tripClass = trip ? `trip-${note ? trip.status || "ex" : "in_transit"}` : deal.cargo_state === "delivered" ? "trip-delivered" : `trip-${status}`;
  const title = trip
    ? entityLink("trip", row.cargo_id, `linkish trip-row row-title ${tripClass}`, route, () => openTrip(row.cargo_id, { getIds: companyTripCargoIds }))
    : entityLink("cargo", row.cargo_id, `linkish trip-row row-title ${tripClass}`, route, () => openCargo(row.cargo_id, { getIds: companyCargoIds }));
  item.append(rowLine("row-main", title, note ? span(`row-tag ${tripClass}`, note) : null));
  const truck = (trip && trip.truck_id) || (deal && deal.truck_id);
  const pair = pairPhrase(deal || trip);
  const facts = [row.cargo_id, truck, partiesText(deal || trip), deal ? deal.id : "без сделки компании", pair].filter(Boolean).join(" · ");
  item.append(rowLine("row-sub", span("", facts), deal && deal.dialog_id ? dialogLink(deal.dialog_id, dealDialogIds) : null));
  if (deal && deal.profit_rub != null) {
    const costName = deal.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
    const moneyLine = rowLine(
      "row-money",
      span("", `выручка ${money(deal.revenue_rub)} ₽`),
      span("", `${costName} ${money(deal.cost_rub)} ₽`),
      span(deal.profit_rub < 0 ? "is-neg" : "is-pos", `прибыль ${money(deal.profit_rub)} ₽`),
      span("row-muted", label(deal.status)),
    );
    item.append(moneyLine);
  }
  return item;
}

function tonsText(row) {
  const bits = [];
  if (row.weight_t != null) bits.push(`${Number(row.weight_t).toLocaleString("ru-RU")} т`);
  if (row.volume_m3 != null) bits.push(`${Number(row.volume_m3).toLocaleString("ru-RU")} м³`);
  return bits.join(" · ");
}

function offerRateText(offer) {
  if (Number(offer.rate_rub) > 0) return `ставка ${money(offer.rate_rub)} ₽`;
  if (offer.counter_rate_rub != null) return `ставка ТК ${money(offer.counter_rate_rub)} ₽`;
  return "запрос ставки";
}

function renderCargoRow(row) {
  const item = document.createElement("li");
  const open = () => openCargo(row.cargo_id, { getIds: companyCargoIds });
  if (row.source === "offer") {
    const offer = row.offer;
    const mine = offer.forwarder_id === companyId;
    const route = `${cityName(offer.origin)} → ${cityName(offer.dest)}`;
    item.append(
      rowLine(
        "row-main",
        entityLink("cargo", row.cargo_id, "linkish cargo-row row-title cargo-searching", route, open),
        span("row-rate", offerRateText(offer)),
        span("row-tag is-offer", mine ? `предложение для ${offer.carrier_id}` : `предложение ${offer.forwarder_id}`),
      ),
    );
    const facts = [row.cargo_id, tonsText(offer), offer.state_label || label(offer.state), offer.truck_id, `актуализировано ${when(offer.updated_at)}`]
      .filter(Boolean)
      .join(" · ");
    item.append(rowLine("row-sub", span("", facts), offer.conversation_id ? dialogLink(offer.conversation_id, offerDialogIds) : null));
    return item;
  }
  const cargo = row.cargo;
  const stateKey = cargo.state || "new";
  const route = `${cityName(cargo.origin)} → ${cityName(cargo.dest)}`;
  const origin = cargo.shared ? "прямой · общий лот" : "прямой";
  item.append(
    rowLine(
      "row-main",
      entityLink("cargo", row.cargo_id, `linkish cargo-row row-title cargo-${stateKey}`, route, open),
      span("row-rate", cargo.price_rub == null ? "без ставки" : `ставка ${money(cargo.price_rub)} ₽`),
      span("row-tag is-direct", origin),
    ),
  );
  const facts = [row.cargo_id, tonsText(cargo), cargo.carrier_id ? `везёт ${cargo.carrier_id}` : "", `актуализировано ${when(cargo.updated_at)}`]
    .filter(Boolean)
    .join(" · ");
  item.append(rowLine("row-sub", span("", facts)));
  return item;
}

function renderMoney() {
  const moneyInfo = payload.money || { earned_rub: 0, expected_rub: 0, total_rub: 0, history: [] };
  moneySummaryEl.replaceChildren();
  for (const [name, value] of [
    ["заработано", `${money(moneyInfo.earned_rub)} ₽`],
    ["ожидается", `${money(moneyInfo.expected_rub)} ₽`],
    ["итого", `${money(moneyInfo.total_rub)} ₽`],
    ["фиксированные", `${money(moneyInfo.fixed_cost_rub_per_month)} ₽/мес`],
  ]) {
    const item = document.createElement("span");
    const strong = document.createElement("b");
    strong.textContent = value;
    item.append(strong, ` ${name}`);
    moneySummaryEl.append(item);
  }
  paintList("money-history", moneyHistoryEl, moneyInfo.history, renderMoneyRow, "Пока нет признанной прибыли");
}

function renderMoneyRow(row) {
  const item = document.createElement("li");
  const title = row.cost_kind === "fixed_day" ? row.title || "фиксированные расходы" : row.cargo_id;
  item.textContent = `${when(row.sim_at)} ${title}: ${money(row.profit_rub)} ₽ → накопл. ${money(row.cumulative_rub)} ₽`;
  return item;
}

function renderRating(row) {
  const item = document.createElement("li");
  const score = Number(row.score).toLocaleString("ru-RU", { maximumFractionDigits: 2 });
  item.textContent =
    `${row.company_id}: рейтинг ${score}` +
    ` · запросов ${row.requests}` +
    ` · готов ${row.accepted}` +
    ` · отмен ${row.cancels}` +
    ` · доставок ${row.delivered ?? 0}`;
  return item;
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

const renderSigs = new Map();

function companyTripCargoIds() {
  return uniqueIds(((payload && payload.trips) || []).map((trip) => trip.cargo_id));
}

function companyCargoIds() {
  if (!payload) return [];
  return uniqueIds(cargoOfferRows().map((row) => row.cargo_id));
}

function openEvent(row, getRows) {
  if (typeof getRows === "function") eventBrowseRows = getRows;
  else if (!dialog.open || openEventId == null) eventBrowseRows = () => [row];
  openEventId = row.id;
  document.querySelector("#event-title").textContent = cityText(row.title);
  document.querySelector("#event-time").textContent = when(row.sim_at);
  const detail = document.querySelector("#event-detail");
  detail.replaceChildren();
  for (const [key, value] of Object.entries(row.detail || {})) {
    if (key === "conversation_id") continue;
    if (key === "profit" && Array.isArray(value)) {
      detail.append(...value.map(profitRow));
      continue;
    }
    const wrap = document.createElement("div");
    const dt = document.createElement("dt");
    dt.textContent = DETAIL_RU[key] || key;
    const dd = document.createElement("dd");
    dd.textContent = detailValue(key, value);
    if (key.endsWith("_rub") && typeof value === "number") dd.textContent = `${money(value)} ₽`;
    if (key === "cargo_id" && value) dd.replaceChildren(cargoLink(value));
    wrap.append(dt, dd);
    detail.append(wrap);
  }
  const cargoBtn = document.querySelector("#event-cargo");
  const cargoId = row.detail && row.detail.cargo_id;
  cargoBtn.hidden = !cargoId;
  cargoBtn.onclick = () => cargoId && openCargo(cargoId);
  const threadBtn = document.querySelector("#event-thread");
  const conversationId = row.detail && row.detail.conversation_id;
  threadBtn.hidden = !conversationId;
  threadBtn.onclick = () => conversationId && openThread(conversationId);
  eventPager.sync();
  if (!dialog.open) dialog.showModal();
}

function profitRow(part) {
  const wrap = document.createElement("div");
  const dt = document.createElement("dt");
  dt.textContent = `${DETAIL_RU.profit} ${part.company_id}`;
  const dd = document.createElement("dd");
  dd.textContent = `${part.role_label}: выручка ${money(part.revenue_rub)} ₽, ${part.cost_label} ${money(part.cost_rub)} ₽, прибыль ${money(part.profit_rub)} ₽`;
  wrap.append(dt, dd);
  return wrap;
}

function cargoLink(cargoId) {
  const link = document.createElement("a");
  link.href = entityHref("cargo", cargoId);
  link.className = "linkish";
  link.textContent = cargoId;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    openCargo(cargoId);
  });
  return link;
}

function missLabel(kind) {
  if (kind === "dialog") return "Диалог";
  if (kind === "trip") return "Рейс";
  return "Груз";
}

function showMissing(kind, id) {
  missText.textContent = `${missLabel(kind)} «${id}» не найден`;
  clearEntityLink({ replace: true });
  if (!missDialog.open) missDialog.showModal();
}

function bindShare(el, kind, id) {
  if (!el) return;
  el.href = entityHref(kind, id);
  el.onclick = async (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    const url = new URL(el.href, location.href).href;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(url);
    } catch {
      /* адрес уже в href */
    }
  };
}

function chatText(text) {
  return String(text || "").replace(/ по O-[\w-]+/g, "");
}

function renderChat(list, conversationId, messages, me) {
  const stick = list.dataset.id !== conversationId || list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.dataset.id = conversationId;
  let index = 0;
  list.replaceChildren(
    ...journalPieces(messages, false).map((piece) => {
      if (piece.kind === "date") return journalDateItem(piece.text);
      const message = piece.row;
      const n = dialogReplyNo(index++);
      const item = document.createElement("li");
      item.className = message.sender === me ? "bubble out" : "bubble in";
      item.id = `reply-${n}`;
      item.dataset.reply = String(n);
      const text = document.createElement("div");
      text.className = "bubble-text";
      text.textContent = chatText(message.text);
      const meta = document.createElement("div");
      meta.className = "bubble-meta";
      const num = document.createElement("a");
      num.className = "bubble-n";
      num.href = entityHref("dialog", conversationId, null, n);
      num.textContent = String(n);
      num.title = `реплика ${n}`;
      num.setAttribute("aria-label", `реплика ${n}`);
      num.addEventListener("click", (event) => {
        if (!samePageEntityClick(event)) return;
        event.preventDefault();
        setEntityLink("dialog", conversationId, { replace: true, reply: n });
        focusChatReply(list, n);
      });
      const stamp = message.card_time || (message.sim_at ? when(message.sim_at) : "");
      meta.append(num, document.createTextNode(` · ${message.sender} · ${stamp}`));
      item.append(text, meta);
      return item;
    }),
  );
  const link = currentEntityLink();
  const wantReply =
    link && link.kind === "dialog" && String(link.id) === String(conversationId) ? link.reply : null;
  if (wantReply != null && focusChatReply(list, wantReply, { once: true })) return;
  delete list.dataset.replyTarget;
  if (stick) list.scrollTop = list.scrollHeight;
}

function showThreadChrome(id, syncUrl) {
  suppressLinkClear = true;
  if (cargoDialog.open) cargoDialog.close();
  if (dialog.open) dialog.close();
  suppressLinkClear = false;
  if (!threadDialog.open) threadDialog.showModal();
  if (syncUrl) setEntityLink("dialog", id);
}

async function openThread(id, opts) {
  const { syncUrl = true, getIds, refresh = false } = normalizeEntityOpen(opts);
  const target = String(id);
  if (typeof getIds === "function") threadBrowseIds = getIds;
  else if (!threadDialog.open || openThreadId == null) threadBrowseIds = () => [target];
  if (refresh && entityFetchStale(openThreadId, target, threadDialog.open)) return;
  const gen = refresh ? threadGen : ++threadGen;
  if (!refresh) delete document.querySelector("#thread-messages").dataset.replyTarget;
  openThreadId = target;
  threadFetchWant = target;
  const response = await api(`/api/dialogs/${encodeURIComponent(target)}`);
  if (gen !== threadGen || threadFetchWant !== target || entityFetchStale(openThreadId, target, threadDialog.open)) return;
  if (!response || !response.ok) {
    if (gen !== threadGen || threadFetchWant !== target) return;
    openThreadId = null;
    if (syncUrl) showMissing("dialog", target);
    return;
  }
  const detail = await response.json();
  if (gen !== threadGen || threadFetchWant !== target || entityFetchStale(openThreadId, target, threadDialog.open)) return;
  const head = detail.conversation;
  openThreadId = target;
  document.querySelector("#thread-title").textContent = `${head.forwarder_id} ↔ ${head.carrier_id}`;
  document.querySelector("#thread-meta").textContent = `${head.cargo_id} · ${head.status}`;
  document.querySelector("#thread-cargo").onclick = () => openCargo(head.cargo_id);
  bindShare(document.querySelector("#thread-share"), "dialog", target);
  showThreadChrome(target, syncUrl);
  renderChat(document.querySelector("#thread-messages"), target, detail.messages, companyId);
  threadPager.sync();
}

function pollsBlock(card, open) {
  const block = document.createElement("details");
  block.className = "cargo-polls";
  block.open = open;
  const head = document.createElement("summary");
  head.textContent = `опросы: ${card.dialogs.length}`;
  const list = document.createElement("ul");
  list.replaceChildren(
    ...card.dialogs.map((row) => {
      const offers = card.offers.filter((offer) => offer.conversation_id === row.id);
      const last = offers[offers.length - 1];
      const item = document.createElement("li");
      const link = document.createElement("a");
      link.href = entityHref("dialog", row.id);
      link.className = "linkish";
      link.textContent = `${row.forwarder_id} → ${row.carrier_id} · ${last ? `${label(last.state)}${last.reason ? ` (${label(last.reason)})` : ""}` : row.status}${offers.length > 1 ? ` · раундов: ${offers.length}` : ""}`;
      link.addEventListener("click", (event) => {
        if (!samePageEntityClick(event)) return;
        event.preventDefault();
        openThread(row.id, { getIds: () => uniqueIds(card.dialogs.map((dialogRow) => dialogRow.id)) });
      });
      item.append(link);
      return item;
    }),
  );
  block.append(head, list);
  return block;
}

async function loadCargo(cargoId) {
  const want = String(cargoId);
  if (entityFetchStale(openCargoId, want, cargoDialog.open)) return undefined;
  const stamp = cargoGen;
  cargoFetchWant = want;
  const pollsOpen = cargoDialog.open && String(openCargoId) === want && Boolean(document.querySelector("#cargo-life .cargo-polls[open]"));
  const response = await api(`/api/cargos/${encodeURIComponent(want)}`);
  if (stamp !== cargoGen || cargoFetchWant !== want || entityFetchStale(openCargoId, want, cargoDialog.open)) return undefined;
  if (!response || !response.ok) return null;
  const card = await response.json();
  if (stamp !== cargoGen || cargoFetchWant !== want || entityFetchStale(openCargoId, want, cargoDialog.open)) return undefined;
  openCargoId = want;
  const title = document.querySelector("#cargo-title");
  title.textContent = cargoHeadText(card);
  title.href = entityHref(openCargoKind, want);
  document.querySelector("#cargo-state").textContent = cargoSeenText(card);
  bindShare(document.querySelector("#cargo-share"), openCargoKind, want);
  renderCargoFacts(document.querySelector("#cargo-life"), card, pollsBlock(card, pollsOpen));
  const getRows = () => card.events || [];
  const events = document.querySelector("#cargo-events");
  events.replaceChildren(
    ...journalPieces(card.events, false).map((piece) => {
      if (piece.kind === "date") return journalDateItem(piece.text);
      const row = piece.row;
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "linkish";
      button.textContent = `${row.card_time} ${cityText(row.card_title || row.title)}`;
      button.addEventListener("click", () => openEvent(row, getRows));
      item.append(button);
      return item;
    }),
  );
  cargoPager.sync();
  return card;
}

function showCargoChrome(kind, cargoId, syncUrl) {
  suppressLinkClear = true;
  if (threadDialog.open) threadDialog.close();
  if (dialog.open) dialog.close();
  suppressLinkClear = false;
  if (!cargoDialog.open) cargoDialog.showModal();
  if (syncUrl) setEntityLink(kind, cargoId);
}

async function openCargo(cargoId, opts) {
  const { kind = "cargo", syncUrl = true, getIds } = normalizeEntityOpen(opts);
  const target = String(cargoId);
  openCargoKind = kind;
  if (typeof getIds === "function") cargoBrowseIds = getIds;
  else if (!cargoDialog.open || openCargoId == null) cargoBrowseIds = () => [target];
  const gen = ++cargoGen;
  openCargoId = target;
  cargoFetchWant = target;
  const card = await loadCargo(target);
  if (gen !== cargoGen) return;
  if (card === undefined) {
    if (cargoFetchWant === target) showCargoChrome(kind, target, syncUrl);
    return;
  }
  if (!card) {
    if (cargoFetchWant !== target) return;
    openCargoId = null;
    if (syncUrl) showMissing(kind, target);
    return;
  }
  if (kind === "trip" && !card.trip) {
    if (cargoFetchWant !== target) return;
    openCargoId = null;
    if (cargoDialog.open) cargoDialog.close();
    if (syncUrl) showMissing("trip", target);
    return;
  }
  showCargoChrome(kind, target, syncUrl);
}

async function openTrip(cargoId, opts) {
  const normalized = normalizeEntityOpen(opts);
  return openCargo(cargoId, { ...normalized, kind: "trip" });
}

async function applyDeepLink() {
  const link = currentEntityLink();
  if (!link) {
    suppressLinkClear = true;
    if (cargoDialog.open) cargoDialog.close();
    if (threadDialog.open) threadDialog.close();
    suppressLinkClear = false;
    return;
  }
  if (link.kind === "dialog") await openThread(link.id, { syncUrl: false });
  else if (link.kind === "trip") await openTrip(link.id, { syncUrl: false, getIds: companyTripCargoIds });
  else await openCargo(link.id, { kind: "cargo", syncUrl: false, getIds: companyCargoIds });
  const opened =
    (link.kind === "dialog" && openThreadId === link.id && threadDialog.open) ||
    (link.kind !== "dialog" && openCargoId === link.id && cargoDialog.open);
  if (!opened) showMissing(link.kind, link.id);
}


const cargoPager = bindEntityPager(document.querySelector("#cargo-pager"), {
  getIds: () => cargoBrowseIds(),
  getCurrent: () => openCargoId,
  go: (id) => openCargo(id, { kind: openCargoKind }),
  dialog: cargoDialog,
});
const threadPager = bindEntityPager(document.querySelector("#thread-pager"), {
  getIds: () => threadBrowseIds(),
  getCurrent: () => openThreadId,
  go: (id) => openThread(id),
  dialog: threadDialog,
});
const eventPager = bindEntityPager(document.querySelector("#event-pager"), {
  getIds: () => eventBrowseRows().map((row) => row.id),
  getCurrent: () => openEventId,
  go: (id) => {
    const row = eventBrowseRows().find((item) => String(item.id) === String(id));
    if (row) openEvent(row);
  },
  dialog,
});
function closeEventDialog() {
  openEventId = null;
  dialog.close();
}
document.querySelector("#event-close").addEventListener("click", closeEventDialog);
document.querySelector("#event-x").addEventListener("click", closeEventDialog);
document.querySelector("#thread-close").addEventListener("click", () => threadDialog.close());
document.querySelector("#cargo-close").addEventListener("click", () => cargoDialog.close());
document.querySelector("#cargo-x").addEventListener("click", () => cargoDialog.close());
document.querySelector("#miss-close").addEventListener("click", () => missDialog.close());
document.querySelector("#miss-x").addEventListener("click", () => missDialog.close());

cargoDialog.addEventListener("close", () => {
  openCargoId = null;
  if (!suppressLinkClear) {
    const link = currentEntityLink();
    if (link && (link.kind === "cargo" || link.kind === "trip")) clearEntityLink({ replace: true });
  }
});
threadDialog.addEventListener("close", () => {
  openThreadId = null;
  if (!suppressLinkClear) {
    const link = currentEntityLink();
    if (link && link.kind === "dialog") clearEntityLink({ replace: true });
  }
});

document.querySelector("#cargo-title").addEventListener("click", (event) => {
  if (!openCargoId || !samePageEntityClick(event)) return;
  event.preventDefault();
  setEntityLink(openCargoKind, openCargoId, { replace: true });
});

window.addEventListener("popstate", () => {
  applyDeepLink();
});

const refreshSoon = throttle(refresh);
const threadSoon = throttle(() => openThreadId && threadDialog.open && openThread(openThreadId, { syncUrl: false, refresh: true }));
const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));

function attachStream() {
  // Полный снимок мира на этом сокете разбирается в главном потоке и снова замораживает панели.
  stream = new EventSource("/api/stream?lite=1");
  const source = stream;
  stream.onopen = () => setOffline(false);
  stream.onmessage = () => {
    setOffline(false);
    refreshSoon();
    if (openThreadId && threadDialog.open) threadSoon();
    if (openCargoId && cargoDialog.open) cargoSoon();
  };
  stream.onerror = () => {
    setOffline(true);
    // Пока поток в CONNECTING, EventSource переподключается сам. Закрытый (не 200) открываем заново.
    if (source.readyState !== EventSource.CLOSED) return;
    source.onerror = () => setOffline(true);
    setTimeout(attachStream, RECONNECT_MS);
  };
}

let stream;
attachStream();

refreshSoon();
