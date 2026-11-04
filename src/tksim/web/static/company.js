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
  payload = await response.json();
  cityByCode = new Map(payload.cities.map((city) => [city.code, city]));
  renderAll();
  if (!deepLinkDone) {
    deepLinkDone = true;
    await applyDeepLink();
  }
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
    }),
  );
  if (!trips.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет рейсов";
    tripListEl.append(empty);
  }

  cargosEl.replaceChildren(
    ...payload.cargos.map((cargo) => {
      const stateKey = cargo.state || "new";
      return entityListLink(
        "cargo",
        cargo.id,
        `linkish cargo-row cargo-${stateKey}`,
        `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${money(cargo.price_rub)} ₽`,
        () => openCargo(cargo.id, { getIds: companyCargoIds }),
      );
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
      const pair = pairPhrase(deal);
      item.textContent = `${deal.id} · ${label(deal.kind)} · ${deal.truck_id} · ${deal.cargo_id}${pair ? ` · ${pair}` : ""}${profit}`;
      return item;
    }),
  );
  if (!payload.deals.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет сделок";
    dealsEl.append(empty);
  }

  const ratings = payload.ratings || [];
  ratingsEl.replaceChildren(
    ...ratings.map((row) => {
      const item = document.createElement("li");
      const score = Number(row.score).toLocaleString("ru-RU", { maximumFractionDigits: 2 });
      item.textContent =
        `${row.company_id}: рейтинг ${score}` +
        ` · запросов ${row.requests}` +
        ` · готов ${row.accepted}` +
        ` · отмен ${row.cancels}`;
      return item;
    }),
  );
  if (!ratings.length) {
    const empty = document.createElement("li");
    empty.textContent = "Пока нет оценок контрагентов";
    ratingsEl.append(empty);
  }

  // На длинном прогоне API раньше отдавал тысячи declined — DOM зависал, карточки казались пустыми.
  const offers = (payload.offers || []).slice(0, 200);
  offersEl.replaceChildren(
    ...offers.map((offer) => {
      const item = document.createElement("li");
      const reason = offer.reason ? ` · ${offer.reason_label || label(offer.reason)}` : "";
      item.textContent = `${offer.id} · ${offer.state_label || label(offer.state)}${reason} · ${money(offer.rate_rub)} ₽ · ${offer.cargo_id}`;
      return item;
    }),
  );
  if (!offers.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет предложений";
    offersEl.append(empty);
  }

  renderParameterJournal();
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
  title.textContent = `${card.id} ${cityName(card.origin)}→${cityName(card.dest)}`;
  title.href = entityHref(openCargoKind, want);
  document.querySelector("#cargo-state").textContent = `${label(card.state)} · ${money(card.price_rub)} ₽ · видимость ${card.visibility.join(", ")}`;
  bindShare(document.querySelector("#cargo-share"), openCargoKind, want);
  const life = document.querySelector("#cargo-life");
  life.replaceChildren();
  for (const bit of [
    `создан ${when(card.created_at)}`,
    `погрузка ${when(card.load_from)}–${when(card.load_to)}`,
    card.deal ? `сделка ${card.deal.id} · ${label(card.deal.kind)} · ${card.deal.truck_id}${pairPhrase(card.deal) ? ` · ${pairPhrase(card.deal)}` : ""}` : "сделки нет",
    ...(card.deal && card.deal.money
      ? card.deal.money.map((row) => {
          const costName = row.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
          const mark = row.recognized ? "заработано" : "ожидается";
          return `${row.company_id}: выручка ${money(row.revenue_rub)} ₽, ${costName} ${money(row.cost_rub)} ₽, прибыль ${money(row.profit_rub)} ₽ (${mark})`;
        })
      : []),
    pollsBlock(card, pollsOpen),
    card.trip ? `рейс ${card.trip.truck_id} · выезд ${when(card.trip.depart_at)}${pairPhrase(card.trip) ? ` · ${pairPhrase(card.trip)}` : ""}` : null,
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
