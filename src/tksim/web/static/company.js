const companyId = decodeURIComponent(location.pathname.replace(/^\/company\//, "").replace(/\/$/, ""));
const clockEl = document.querySelector("#clock");
const headEl = document.querySelector("#company-head");
const busEl = document.querySelector("#bus-label");
const trucksEl = document.querySelector("#trucks");
const cargosEl = document.querySelector("#cargos");
const tripListEl = document.querySelector("#trip-list");
const dealsEl = document.querySelector("#deals");
const ratingsEl = document.querySelector("#ratings");
const offersEl = document.querySelector("#offers");
const moneySummaryEl = document.querySelector("#money-summary");
const moneyHistoryEl = document.querySelector("#money-history");
const dialogsEl = document.querySelector("#dialogs");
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
    const items = data.map(renderItem);
    list.replaceChildren(...items);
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
  paintList("trucks", trucksEl, payload.trucks, renderTruck, "Нет машин");
  paintList("trips", tripListEl, payload.trips, renderTrip, "Нет рейсов");
  paintList("cargos", cargosEl, payload.cargos, renderCargo, "Нет грузов");
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
  try {
    renderMoney();
  } catch (error) {
    console.error(error);
  }
  paintList("deals", dealsEl, payload.deals, renderDeal, "Нет сделок");
  paintList("ratings", ratingsEl, payload.ratings, renderRating, "Пока нет оценок контрагентов");
  // На длинном прогоне API раньше отдавал тысячи declined — DOM зависал, карточки казались пустыми.
  paintList("offers", offersEl, (payload.offers || []).slice(0, 200), renderOffer, "Нет предложений");
  try {
    renderDialogs();
  } catch (error) {
    console.error(error);
  }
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

function renderTruck(truck) {
  const item = document.createElement("li");
  const moving = (truck.segments || []).find((segment) => segment.kind === "move");
  const place = moving
    ? `${cityName(moving.origin)}→${cityName(moving.dest)}${moving.empty ? " · порожний" : ""}`
    : cityName(truck.city);
  item.textContent = `${truck.id} · ${truck.state_label || label(truck.state)} · ${place}${truck.cargo_id ? ` · ${truck.cargo_id}` : ""}`;
  return item;
}

function renderTrip(trip) {
  let note = "";
  if (trip.empty || trip.status === "to_pickup") note = "порожний";
  else if (trip.status === "loading") note = "ожидание";
  else if (trip.status === "unloading") note = "выгрузка";
  else if (trip.status === "delivered") note = "доставлен";
  const route = `${cityName(trip.origin)}→${cityName(trip.dest)}`;
  const pair = pairPhrase(trip);
  const tail = [trip.cargo_id, note, pair].filter(Boolean).join(" · ");
  return entityListLink(
    "trip",
    trip.cargo_id,
    `linkish trip-row${note ? ` trip-${trip.status || "ex"}` : ""}`,
    `${trip.truck_id} ${route} · ${tail}`,
    () => openTrip(trip.cargo_id, { getIds: companyTripCargoIds }),
  );
}

function renderCargo(cargo) {
  const stateKey = cargo.state || "new";
  return entityListLink(
    "cargo",
    cargo.id,
    `linkish cargo-row cargo-${stateKey}`,
    `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${money(cargo.price_rub)} ₽`,
    () => openCargo(cargo.id, { getIds: companyCargoIds }),
  );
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

function renderDeal(deal) {
  const item = document.createElement("li");
  const status = label(deal.status);
  const costName = deal.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
  const profit =
    deal.profit_rub == null
      ? ""
      : ` · выручка ${money(deal.revenue_rub)} / ${costName} ${money(deal.cost_rub)} / прибыль ${money(deal.profit_rub)} ₽ (${status})`;
  const pair = pairPhrase(deal);
  item.textContent = `${deal.id} · ${label(deal.kind)} · ${deal.truck_id} · ${deal.cargo_id}${pair ? ` · ${pair}` : ""}${profit}`;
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

function renderOffer(offer) {
  const item = document.createElement("li");
  const reason = offer.reason ? ` · ${offer.reason_label || label(offer.reason)}` : "";
  item.textContent = `${offer.id} · ${offer.state_label || label(offer.state)}${reason} · ${money(offer.rate_rub)} ₽ · ${offer.cargo_id}`;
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
  const same = [...list.querySelectorAll("button, a")].find((node) => node.dataset.key === key);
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

function rowLink(key, href, text, onOpen) {
  const item = document.createElement("li");
  const link = document.createElement("a");
  link.href = href;
  link.className = "linkish row-btn";
  link.dataset.key = String(key);
  link.textContent = text;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    onOpen();
  });
  item.append(link);
  return item;
}

function entityListLink(kind, id, className, text, onOpen) {
  const item = document.createElement("li");
  const link = document.createElement("a");
  link.href = entityHref(kind, id);
  link.className = className;
  link.dataset.key = id;
  link.textContent = text;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    onOpen();
  });
  item.append(link);
  return item;
}

function companyTripCargoIds() {
  return uniqueIds(((payload && payload.trips) || []).map((trip) => trip.cargo_id));
}

function companyCargoIds() {
  return uniqueIds(((payload && payload.cargos) || []).map((cargo) => cargo.id));
}

function renderDialogs() {
  if (unchanged("dialogs", payload.dialogs)) return;
  replaceRows(
    dialogsEl,
    payload.dialogs.map((row) => rowLink(
      row.id,
      entityHref("dialog", row.id),
      `${when(row.sim_at)} ${row.forwarder_id}–${row.carrier_id} · ${row.cargo_id} · ${row.status} · ${row.delivery}`,
      () => openThread(row.id, { getIds: () => payload.dialogs.map((item) => item.id) }),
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
  if (wantReply != null && focusChatReply(list, wantReply)) return;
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
document.querySelector("#event-close").addEventListener("click", () => {
  openEventId = null;
  dialog.close();
});
document.querySelector("#thread-close").addEventListener("click", () => threadDialog.close());
document.querySelector("#cargo-close").addEventListener("click", () => cargoDialog.close());
document.querySelector("#miss-close").addEventListener("click", () => missDialog.close());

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
