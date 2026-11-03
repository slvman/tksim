const companyId = decodeURIComponent(location.pathname.replace(/^\/company\//, "").replace(/\/$/, ""));
const clockEl = document.querySelector("#clock");
const headEl = document.querySelector("#company-head");
const busEl = document.querySelector("#bus-label");
const trucksEl = document.querySelector("#trucks");
const cargosEl = document.querySelector("#cargos");
const tripListEl = document.querySelector("#trip-list");
const dealsEl = document.querySelector("#deals");
const offersEl = document.querySelector("#offers");
const moneySummaryEl = document.querySelector("#money-summary");
const moneyHistoryEl = document.querySelector("#money-history");
const journalEl = document.querySelector("#journal");
const dialogsEl = document.querySelector("#dialogs");
const offlineEl = document.querySelector("#offline");
const filterType = document.querySelector("#filter-type");
const dialog = document.querySelector("#event-dialog");
const threadDialog = document.querySelector("#thread-dialog");
const cargoDialog = document.querySelector("#cargo-dialog");

let payload = null;
let cityByCode = new Map();
let openThreadId = null;
let openCargoId = null;
let openEventId = null;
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
  payload = await response.json();
  cityByCode = new Map(payload.cities.map((city) => [city.code, city]));
  renderAll();
}

function renderAll() {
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

  trucksEl.replaceChildren(
    ...payload.trucks.map((truck) => {
      const item = document.createElement("li");
      const moving = (truck.segments || []).find((segment) => segment.kind === "move");
      const place = moving
        ? `${cityName(moving.origin)}→${cityName(moving.dest)}${moving.empty ? " · порожний" : ""}`
        : cityName(truck.city);
      item.textContent = `${truck.id} · ${truck.state_label || label(truck.state)} · ${place}${truck.cargo_id ? ` · ${truck.cargo_id}` : ""}`;
      return item;
    }),
  );
  if (!payload.trucks.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет машин";
    trucksEl.append(empty);
  }

  const trips = payload.trips || [];
  tripListEl.replaceChildren(
    ...trips.map((trip) => {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      let note = "";
      if (trip.empty || trip.status === "to_pickup") note = "порожний";
      else if (trip.status === "loading") note = "ожидание";
      else if (trip.status === "unloading") note = "выгрузка";
      else if (trip.status === "delivered") note = "доставлен";
      button.className = `linkish trip-row${note ? ` trip-${trip.status || "ex"}` : ""}`;
      const route = `${cityName(trip.origin)}→${cityName(trip.dest)}`;
      button.textContent = note
        ? `${trip.truck_id} ${route} · ${trip.cargo_id} · ${note}`
        : `${trip.truck_id} ${route} · ${trip.cargo_id}`;
      button.addEventListener("click", () => openCargo(trip.cargo_id, companyTripCargoIds));
      item.append(button);
      return item;
    }),
  );
  if (!trips.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет рейсов";
    tripListEl.append(empty);
  }

  cargosEl.replaceChildren(
    ...payload.cargos.map((cargo) => {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      const stateKey = cargo.state || "new";
      button.className = `linkish cargo-row cargo-${stateKey}`;
      button.textContent = `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${money(cargo.price_rub)} ₽`;
      button.addEventListener("click", () => openCargo(cargo.id, companyCargoIds));
      item.append(button);
      return item;
    }),
  );
  if (!payload.cargos.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет грузов";
    cargosEl.append(empty);
  }
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();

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
  moneyHistoryEl.replaceChildren(
    ...(moneyInfo.history || []).map((row) => {
      const item = document.createElement("li");
      const title = row.cost_kind === "fixed_day" ? row.title || "фиксированные расходы" : row.cargo_id;
      item.textContent = `${when(row.sim_at)} ${title}: ${money(row.profit_rub)} ₽ → накопл. ${money(row.cumulative_rub)} ₽`;
      return item;
    }),
  );
  if (!(moneyInfo.history || []).length) {
    const empty = document.createElement("li");
    empty.textContent = "Пока нет признанной прибыли";
    moneyHistoryEl.append(empty);
  }

  dealsEl.replaceChildren(
    ...payload.deals.map((deal) => {
      const item = document.createElement("li");
      const status = label(deal.status);
      const costName = deal.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
      const profit =
        deal.profit_rub == null
          ? ""
          : ` · выручка ${money(deal.revenue_rub)} / ${costName} ${money(deal.cost_rub)} / прибыль ${money(deal.profit_rub)} ₽ (${status})`;
      item.textContent = `${deal.id} · ${label(deal.kind)} · ${deal.truck_id} · ${deal.cargo_id}${profit}`;
      return item;
    }),
  );
  if (!payload.deals.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет сделок";
    dealsEl.append(empty);
  }

  offersEl.replaceChildren(
    ...payload.offers.map((offer) => {
      const item = document.createElement("li");
      const reason = offer.reason ? ` · ${offer.reason_label || label(offer.reason)}` : "";
      item.textContent = `${offer.id} · ${offer.state_label || label(offer.state)}${reason} · ${money(offer.rate_rub)} ₽ · ${offer.cargo_id}`;
      return item;
    }),
  );
  if (!payload.offers.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет предложений";
    offersEl.append(empty);
  }

  renderParameterJournal();
  renderJournal();
  renderDialogs();
}

function formatParam(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return String(value);
  return number.toLocaleString("ru-RU", { maximumFractionDigits: 4 });
}

function renderParameterJournal() {
  const block = document.querySelector("#parameter-journal-block");
  const list = document.querySelector("#parameter-journal");
  if (!payload.daily_agent) {
    block.hidden = true;
    return;
  }
  block.hidden = false;
  const rows = payload.parameter_journal || [];
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.className = "param-day";
    empty.textContent = "Пока нет дней";
    list.replaceChildren(empty);
    return;
  }
  list.replaceChildren(
    ...rows.map((row) => {
      const item = document.createElement("li");
      item.className = "param-day";
      const date = document.createElement("div");
      date.className = "param-date";
      date.textContent = row.sim_date;
      item.append(date);
      if (row.unchanged) {
        const note = document.createElement("p");
        note.className = "param-note";
        note.textContent = `без изменений. ${row.reason || row.reasoning || ""}`;
        item.append(note);
      }
      const changes = document.createElement("ul");
      changes.className = "param-changes";
      for (const change of row.changes || []) {
        const line = document.createElement("li");
        line.textContent = `${change.label}: ${formatParam(change.before)} → ${formatParam(change.after)}`;
        changes.append(line);
      }
      item.append(changes);
      const reasoning = document.createElement("p");
      reasoning.className = "param-note";
      reasoning.textContent = row.reasoning || "";
      item.append(reasoning);
      return item;
    }),
  );
}

const renderSigs = new Map();
function unchanged(key, value) {
  const sig = JSON.stringify(value);
  if (renderSigs.get(key) === sig) return true;
  renderSigs.set(key, sig);
  return false;
}

/** Пересборка уничтожает сфокусированную кнопку — возвращаем фокус на ту же строку. */
function replaceRows(list, items) {
  const active = document.activeElement;
  const key = active && list.contains(active) ? active.dataset.key : undefined;
  list.replaceChildren(...items);
  if (key === undefined) return;
  const same = [...list.querySelectorAll("button")].find((button) => button.dataset.key === key);
  if (same) same.focus();
}

function rowButton(key, text, onOpen) {
  const item = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "linkish row-btn";
  button.dataset.key = String(key);
  button.textContent = text;
  button.addEventListener("click", onOpen);
  item.append(button);
  return item;
}

function companyTripCargoIds() {
  return uniqueIds(((payload && payload.trips) || []).map((trip) => trip.cargo_id));
}

function companyCargoIds() {
  return uniqueIds(((payload && payload.cargos) || []).map((cargo) => cargo.id));
}

function renderJournal() {
  const kind = filterType.value;
  const rows = payload.events.filter((row) => !kind || row.type === kind);
  if (unchanged("journal", [kind, rows])) return;
  replaceRows(
    journalEl,
    rows.map((row) => rowButton(
      row.id,
      `${when(row.sim_at)} ${cityText(row.title)}`,
      () => openEvent(row, () => payload.events.filter((item) => !filterType.value || item.type === filterType.value)),
    )),
  );
  if (typeof eventPager !== "undefined" && typeof dialog !== "undefined" && dialog.open) eventPager.sync();
}

function renderDialogs() {
  if (unchanged("dialogs", payload.dialogs)) return;
  replaceRows(
    dialogsEl,
    payload.dialogs.map((row) => rowButton(
      row.id,
      `${when(row.sim_at)} ${row.forwarder_id}–${row.carrier_id} · ${row.cargo_id} · ${row.status} · ${row.delivery}`,
      () => openThread(row.id, () => payload.dialogs.map((item) => item.id)),
    )),
  );
  if (typeof threadPager !== "undefined" && typeof threadDialog !== "undefined" && threadDialog.open) threadPager.sync();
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
    dd.textContent = isStamp(value) ? when(value) : (cityByCode.has(value) ? cityName(value) : label(value));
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
  const button = document.createElement("button");
  button.type = "button";
  button.className = "linkish";
  button.textContent = cargoId;
  button.addEventListener("click", () => openCargo(cargoId));
  return button;
}

function chatText(text) {
  return String(text || "").replace(/ по O-[\w-]+/g, "");
}

function renderChat(list, conversationId, messages, me) {
  const stick = list.dataset.id !== conversationId || list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.dataset.id = conversationId;
  list.replaceChildren(
    ...messages.map((message) => {
      const item = document.createElement("li");
      item.className = message.sender === me ? "bubble out" : "bubble in";
      const text = document.createElement("div");
      text.className = "bubble-text";
      text.textContent = chatText(message.text);
      const meta = document.createElement("div");
      meta.className = "bubble-meta";
      meta.textContent = `${message.sender} · ${message.sim_at ? when(message.sim_at) : ""}`;
      item.append(text, meta);
      return item;
    }),
  );
  if (stick) list.scrollTop = list.scrollHeight;
}

async function openThread(id, getIds) {
  if (typeof getIds === "function") threadBrowseIds = getIds;
  else if (!threadDialog.open || openThreadId == null) threadBrowseIds = () => [String(id)];
  openThreadId = id;
  const response = await api(`/api/dialogs/${encodeURIComponent(id)}`);
  if (!response || !response.ok) return;
  const detail = await response.json();
  const head = detail.conversation;
  document.querySelector("#thread-title").textContent = `${head.forwarder_id} ↔ ${head.carrier_id}`;
  document.querySelector("#thread-meta").textContent = `${head.cargo_id} · ${head.status}`;
  document.querySelector("#thread-cargo").onclick = () => openCargo(head.cargo_id);
  if (!threadDialog.open) threadDialog.showModal();
  renderChat(document.querySelector("#thread-messages"), id, detail.messages, companyId);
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
      const button = document.createElement("button");
      button.type = "button";
      button.className = "linkish";
      button.textContent = `${row.forwarder_id} → ${row.carrier_id} · ${last ? `${label(last.state)}${last.reason ? ` (${label(last.reason)})` : ""}` : row.status}${offers.length > 1 ? ` · раундов: ${offers.length}` : ""}`;
      button.addEventListener("click", () => openThread(row.id, () => uniqueIds(card.dialogs.map((dialogRow) => dialogRow.id))));
      item.append(button);
      return item;
    }),
  );
  block.append(head, list);
  return block;
}

async function loadCargo(cargoId) {
  const pollsOpen = cargoDialog.open && openCargoId === cargoId && Boolean(document.querySelector("#cargo-life .cargo-polls[open]"));
  openCargoId = cargoId;
  const response = await api(`/api/cargos/${encodeURIComponent(cargoId)}`);
  if (!response || !response.ok) return false;
  const card = await response.json();
  document.querySelector("#cargo-title").textContent = `${card.id} ${cityName(card.origin)}→${cityName(card.dest)}`;
  document.querySelector("#cargo-state").textContent = `${label(card.state)} · ${money(card.price_rub)} ₽ · видимость ${card.visibility.join(", ")}`;
  const life = document.querySelector("#cargo-life");
  life.replaceChildren();
  for (const bit of [
    `создан ${when(card.created_at)}`,
    `погрузка ${when(card.load_from)}–${when(card.load_to)}`,
    card.deal ? `сделка ${card.deal.id} · ${label(card.deal.kind)} · ${card.deal.truck_id}` : "сделки нет",
    ...(card.deal && card.deal.money
      ? card.deal.money.map((row) => {
          const costName = row.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
          const mark = row.recognized ? "заработано" : "ожидается";
          return `${row.company_id}: выручка ${money(row.revenue_rub)} ₽, ${costName} ${money(row.cost_rub)} ₽, прибыль ${money(row.profit_rub)} ₽ (${mark})`;
        })
      : []),
    pollsBlock(card, pollsOpen),
    card.trip ? `рейс ${card.trip.truck_id} · выезд ${when(card.trip.depart_at)}` : null,
  ]) {
    if (!bit) continue;
    const item = document.createElement("li");
    if (typeof bit === "string") item.textContent = bit;
    else item.append(bit);
    life.append(item);
  }
  const getRows = () => card.events || [];
  const events = document.querySelector("#cargo-events");
  events.replaceChildren(
    ...card.events.map((row) => {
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
  return true;
}

async function openCargo(cargoId, getIds) {
  if (typeof getIds === "function") cargoBrowseIds = getIds;
  else if (!cargoDialog.open || openCargoId == null) cargoBrowseIds = () => [String(cargoId)];
  if (!(await loadCargo(cargoId))) return;
  if (threadDialog.open) threadDialog.close();
  if (dialog.open) dialog.close();
  if (!cargoDialog.open) cargoDialog.showModal();
}


filterType.addEventListener("change", () => {
  if (payload) renderJournal();
});
const cargoPager = bindEntityPager(document.querySelector("#cargo-pager"), {
  getIds: () => cargoBrowseIds(),
  getCurrent: () => openCargoId,
  go: (id) => openCargo(id),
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
document.querySelector("#event-close").addEventListener("click", () => {
  openEventId = null;
  dialog.close();
});
document.querySelector("#thread-close").addEventListener("click", () => {
  openThreadId = null;
  threadDialog.close();
});
document.querySelector("#cargo-close").addEventListener("click", () => {
  openCargoId = null;
  cargoDialog.close();
});

const refreshSoon = throttle(refresh);
const threadSoon = throttle(() => openThreadId && threadDialog.open && openThread(openThreadId));
const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));

function attachStream() {
  stream = new EventSource("/api/stream");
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
