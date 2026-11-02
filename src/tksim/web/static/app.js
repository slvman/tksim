const MSK = 3 * 60 * 60 * 1000;
// До первого снимка — ночь сценария. Дальше границы приходят в clock.night_*.
let nightStartSec = 22 * 3600;
let nightEndSec = 6 * 3600;

const STATE_RU = {
  free: "свободна",
  held: "бронь",
  in_transit: "в рейсе",
  new: "новый",
  searching: "поиск",
  assigned: "назначен",
  loading: "погрузка",
  delivered: "доставлен",
  expired: "снят",
  sent: "отправлено",
  ready: "готов",
  proposed: "предложение сделки",
  agreed: "подтверждение перевозки",
  declined: "отказ",
  confirmed: "подтверждено",
  released: "снято",
  own_fleet: "свой парк",
  carriage: "перевозка",
  paused: "пауза",
  running: "идёт",
  no_truck: "нет машины",
  late: "не успеть к погрузке",
  low_rate: "низкая ставка",
  truck_busy: "машина занята",
  offer: "предложение",
  propose_deal: "предложение сделки",
  deal_confirm: "подтверждение перевозки",
  decline: "отказ",
  scheduled: "назначение",
  release: "снятие",
  to_pickup: "подгон",
  unloading: "выгрузка",
};

const DETAIL_RU = {
  cargo_id: "груз",
  state: "состояние",
  previous: "было",
  origin: "откуда",
  dest: "куда",
  price_rub: "ставка, ₽",
  previous_price_rub: "была ставка, ₽",
  shared: "общий лот",
  owner: "владелец",
  offer_id: "предложение",
  reason: "причина",
  round: "раунд",
  first_sent_at: "первая рассылка",
  rate_rub: "ставка ТК, ₽",
  truck_id: "машина",
  forwarder_id: "экспедитор",
  carrier_id: "перевозчик",
  deal_id: "сделка",
  kind: "вид",
  customer_id: "заказчик",
  customer_price_rub: "цена заказчика, ₽",
  carrier_rate_rub: "ставка перевозчику, ₽",
  margin_rub: "маржа экспедитора, ₽",
  margin_pct: "маржа экспедитора, %",
  city: "город",
  empty_from: "откуда порожний",
  hold_cargo_id: "бронь на груз",
  pickup_at: "подача",
  company_id: "компания",
  accel: "множитель",
  paused: "пауза",
  seed: "зерно",
  conversation_id: "диалог",
  profit: "прибыль",
};

const clockEl = document.querySelector("#clock");
const speedsEl = document.querySelector("#speeds");
const pauseBtn = document.querySelector("#pause");
const stepBtn = document.querySelector("#step");
const resetBtn = document.querySelector("#reset");
const simErrorEl = document.querySelector("#sim-error");
const companiesEl = document.querySelector("#companies");

const journalEl = document.querySelector("#journal");
const filterCompany = document.querySelector("#filter-company");
const filterType = document.querySelector("#filter-type");
const cargoList = document.querySelector("#cargo-list");
const tripList = document.querySelector("#trip-list");
const dialogsEl = document.querySelector("#dialogs");
const dialogCompany = document.querySelector("#dialog-company");
const dialogCargo = document.querySelector("#dialog-cargo");
const dialogCargos = document.querySelector("#dialog-cargos");
const dialog = document.querySelector("#event-dialog");
const eventTitle = document.querySelector("#event-title");
const eventTime = document.querySelector("#event-time");
const eventDetail = document.querySelector("#event-detail");
const threadDialog = document.querySelector("#thread-dialog");
const cargoDialog = document.querySelector("#cargo-dialog");
const resetDialog = document.querySelector("#reset-dialog");

let state = null;
let anchorPerf = performance.now();
let journalSeq = -1;
let dialogsSeq = -1;
let journalRows = [];
let dialogRows = [];
let openThreadId = null;
let openCargoId = null;
const cityByCode = new Map();
const companyById = new Map();

const map = L.map("map", {
  // Zoom ± не обязателен лицензией OSM — attribution оставляем (требования тайлов).
  zoomControl: false,
  attributionControl: true,
  maxBoundsViscosity: 1.0,
  // Дробный zoom — тесный fitBounds без запаса под Балтику/Чёрное море.
  zoomSnap: 0,
  zoomDelta: 0.25,
  minZoom: 4,
  maxZoom: 12,
});
L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 12,
  attribution: "&copy; OpenStreetMap",
}).addTo(map);
const cityLayer = L.layerGroup().addTo(map);
const lineLayer = L.layerGroup().addTo(map);
const truckLayer = L.layerGroup().addTo(map);
const cityMarkers = new Map();
const truckMarkers = new Map();
let fitted = false;
let lineSig = "";
let citySig = "";

function sodSeconds(ms) {
  const day = new Date(ms + MSK);
  return (
    day.getUTCHours() * 3600 +
    day.getUTCMinutes() * 60 +
    day.getUTCSeconds() +
    day.getUTCMilliseconds() / 1000
  );
}

function clockParts(seconds) {
  return {
    hour: Math.floor(seconds / 3600),
    minute: Math.floor((seconds % 3600) / 60),
    second: seconds % 60,
  };
}

function isNight(ms) {
  const sod = sodSeconds(ms);
  if (nightStartSec < nightEndSec) return sod >= nightStartSec && sod < nightEndSec;
  return sod >= nightStartSec || sod < nightEndSec;
}

function nextOpening(ms) {
  const day = new Date(ms + MSK);
  const end = clockParts(nightEndSec);
  const opening = Date.UTC(
    day.getUTCFullYear(),
    day.getUTCMonth(),
    day.getUTCDate(),
    end.hour,
    end.minute,
    end.second,
  ) - MSK;
  if (sodSeconds(ms) < nightEndSec) return opening;
  return opening + 86400000;
}

function movementElapsed(startMs, endMs) {
  if (endMs <= startMs) return 0;
  let cursor = startMs;
  let elapsed = 0;
  let guard = 0;
  while (cursor < endMs) {
    guard += 1;
    if (guard > 100000) break;
    if (isNight(cursor)) {
      const opening = nextOpening(cursor);
      cursor = opening >= endMs ? endMs : opening;
      continue;
    }
    const day = new Date(cursor + MSK);
    const start = clockParts(nightStartSec);
    let dayEnd = Date.UTC(
      day.getUTCFullYear(),
      day.getUTCMonth(),
      day.getUTCDate(),
      start.hour,
      start.minute,
      start.second,
    ) - MSK;
    if (dayEnd <= cursor) dayEnd += 86400000;
    const stop = dayEnd >= endMs ? endMs : dayEnd;
    elapsed += stop - cursor;
    cursor = stop;
  }
  return elapsed / 1000;
}

function simNowMs() {
  if (!state) return Date.now();
  const anchor = Date.parse(state.clock.sim_now);
  if (state.clock.paused) return anchor;
  return anchor + (performance.now() - anchorPerf) * state.clock.accel;
}

function cityOf(code) {
  return cityByCode.get(code);
}

function positionOf(truck, nowMs) {
  const parked = cityOf(truck.city);
  const segments = truck.segments || [];
  if (!segments.length || !parked) return parked;
  for (const segment of segments) {
    const start = Date.parse(segment.start);
    const end = Date.parse(segment.end);
    if (nowMs < start) return cityOf(segment.origin) || parked;
    if (nowMs < end) {
      if (segment.kind !== "move") return cityOf(segment.origin) || parked;
      const total = movementElapsed(start, end);
      const done = movementElapsed(start, nowMs);
      const ratio = total <= 0 ? 1 : Math.min(1, done / total);
      const origin = cityOf(segment.origin);
      const dest = cityOf(segment.dest);
      if (!origin || !dest) return parked;
      return {
        lat: origin.lat + (dest.lat - origin.lat) * ratio,
        lon: origin.lon + (dest.lon - origin.lon) * ratio,
      };
    }
  }
  const last = segments[segments.length - 1];
  return cityOf(last.dest) || parked;
}

function label(value) {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? "да" : "нет";
  return STATE_RU[value] || String(value);
}

function money(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Math.round(Number(value)).toLocaleString("ru-RU");
}

function isStamp(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(value);
}

function when(value) {
  if (value == null || value === "") return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const parts = new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Moscow",
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).formatToParts(date);
  const pick = (type) => parts.find((part) => part.type === type).value;
  return `${pick("day")}/${pick("month")} ${pick("hour")}:${pick("minute")}`;
}

function throttle(fn, ms = 1000) {
  let last = -Infinity;
  let timer = null;
  let running = false;
  let again = false;
  async function fire() {
    timer = null;
    running = true;
    last = performance.now();
    try {
      await fn();
    } finally {
      running = false;
      if (again) {
        again = false;
        run();
      }
    }
  }
  function run(now = false) {
    if (now) {
      last = -Infinity;
      clearTimeout(timer);
      timer = null;
    }
    if (running) {
      again = true;
      return;
    }
    if (timer === null) timer = setTimeout(fire, Math.max(0, last + ms - performance.now()));
  }
  return run;
}

const RECONNECT_MS = 3000;
const offlineEl = document.querySelector("#offline");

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

const eventsSoon = throttle(loadEvents);
const dialogsSoon = throttle(loadDialogs);
const threadSoon = throttle(() => openThreadId && threadDialog.open && loadThread(openThreadId));
const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));

function renderError(error) {
  simErrorEl.hidden = !error;
  simErrorEl.textContent = error ? `Симуляция остановлена, нужен сброс · ${error}` : "";
  simErrorEl.title = error || "";
  pauseBtn.disabled = Boolean(error);
  stepBtn.disabled = Boolean(error);
}

function applySnapshot(next, live = false) {
  renderError(next.error);
  if (!next.clock) {
    if (state) state.clock = { ...state.clock, paused: true };
    return;
  }
  const previousNow = state ? state.clock.sim_now : null;
  // Границы ночи из снимка. Разбор здесь, а не вызовом: тест карточки вырезает только эту функцию.
  const nightStartMatch = /^(\d{2}):(\d{2})$/.exec(next.clock.night_start || "");
  const nightEndMatch = /^(\d{2}):(\d{2})$/.exec(next.clock.night_end || "");
  if (nightStartMatch && nightEndMatch) {
    const nightStart = Number(nightStartMatch[1]) * 3600 + Number(nightStartMatch[2]) * 60;
    const nightEnd = Number(nightEndMatch[1]) * 3600 + Number(nightEndMatch[2]) * 60;
    if (nightStart !== nightEnd) {
      nightStartSec = nightStart;
      nightEndSec = nightEnd;
    }
  }
  state = next;
  if (previousNow !== next.clock.sim_now) anchorPerf = performance.now();
  cityByCode.clear();
  for (const city of next.cities) cityByCode.set(city.code, city);
  companyById.clear();
  for (const company of next.companies) companyById.set(company.id, company);
  document.querySelector("#bus-label").textContent = `LocalBus · ${next.rates_label || "демо-ставки"}`;
  renderSpeeds();
  renderCompanies();
  renderMapStructure();
  renderTrips();
  renderCargos();
  fillCompanyFilter();
  let cargoStale = false;
  if (next.journal_seq !== journalSeq || !live) {
    journalSeq = next.journal_seq;
    eventsSoon(!live);
    cargoStale = true;
  } else if (journalRows.length === 0 && next.journal_seq > 0) {
    eventsSoon(!live);
  }
  if (next.dialogs_seq !== dialogsSeq || !live) {
    dialogsSeq = next.dialogs_seq;
    dialogsSoon(!live);
    if (openThreadId && threadDialog.open) threadSoon(!live);
    cargoStale = true;
  } else if (dialogRows.length === 0 && next.dialogs_seq > 0) {
    dialogsSoon(!live);
  }
  if (cargoStale && openCargoId && cargoDialog.open) cargoSoon(!live);
}

// Пересборка списка сбрасывает hover и выделение текста — без изменений список не трогаем.
const renderSigs = new Map();
function unchanged(key, value) {
  const sig = JSON.stringify(value);
  if (renderSigs.get(key) === sig) return true;
  renderSigs.set(key, sig);
  return false;
}

function renderSpeeds() {
  const presets = state.clock.presets;
  if (unchanged("speeds", [presets, state.clock.accel, state.clock.paused])) return;
  speedsEl.replaceChildren(
    ...presets.map((accel) => {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = `×${accel}`;
      if (accel === state.clock.accel) button.classList.add("is-on");
      button.addEventListener("click", () => postSpeed(accel));
      return button;
    }),
  );
  pauseBtn.textContent = state.clock.paused ? "Пуск" : "Пауза";
  pauseBtn.classList.toggle("is-paused", state.clock.paused);
}

function renderCompanies() {
  const shown = state.companies.map((c) => [c.id, c.name, c.color, c.kind, c.earned_rub, c.counts, c.dialogs_in, c.dialogs_out]);
  if (unchanged("companies", shown)) return;
  companiesEl.replaceChildren(
    ...state.companies.map((company) => {
      const card = document.createElement("button");
      card.type = "button";
      card.className = "card";
      card.title = `Открыть ${company.name}`;
      const head = document.createElement("header");
      const left = document.createElement("span");
      left.className = "card-name";
      const swatch = document.createElement("i");
      swatch.className = "swatch";
      swatch.style.background = company.color;
      left.append(swatch, document.createTextNode(company.name));
      const earned = document.createElement("span");
      const amount = Number(company.earned_rub) || 0;
      earned.className = "card-earned" + (amount < 0 ? " is-neg" : "") + (amount === 0 ? " is-zero" : "");
      earned.textContent = `${money(amount)} ₽`;
      head.append(left, earned);
      const counts = document.createElement("div");
      counts.className = "counts";
      const c = company.counts;
      const bits =
        company.kind === "forwarder"
          ? [
              ["нераспр.", c.open_cargos, "Нераспределённые грузы"],
              ["перев.", c.active_trips, "Исполняемые перевозки"],
            ]
          : [
              ["рейс.", c.active_trips, "Рейсы в исполнении"],
              ["св.", c.free, "Свободные машины"],
              ["предл.", c.open_cargos, "Предложенные актуальные грузы"],
            ];
      for (const [name, value, hint] of bits) {
        const item = document.createElement("span");
        item.title = hint;
        if (!value) item.className = "is-zero";
        const strong = document.createElement("b");
        strong.textContent = String(value);
        item.append(strong, ` ${name}`);
        counts.append(item);
      }
      const pulse = document.createElement("span");
      pulse.className = "dialog-pulse";
      for (const [arrow, value] of [["↓", company.dialogs_in ?? 0], ["↑", company.dialogs_out ?? 0]]) {
        const part = document.createElement("span");
        if (!value) part.className = "is-zero";
        part.textContent = `${arrow}${value}`;
        pulse.append(part, " ");
      }
      counts.append(pulse);
      card.append(head, counts);
      card.addEventListener("click", () => {
        window.open(`/company/${encodeURIComponent(company.id)}`, "_blank", "noopener");
      });
      return card;
    }),
  );
}

function cityName(code) {
  return cityByCode.get(code)?.name || code;
}

function cityText(text) {
  if (!text || !cityByCode.size) return text;
  return String(text).replace(/[a-z]+/g, (word) => cityByCode.get(word)?.name || word);
}

function clockTime(value) {
  if (value == null || value === "") return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  }).format(date);
}

function freeCount(code) {
  const row = state.free_by_city[code] || {};
  return Object.values(row).reduce((sum, value) => sum + value, 0);
}

function openCargoCount(code) {
  const row = state.open_cargos_by_city[code] || {};
  return Object.values(row).reduce((sum, value) => sum + value, 0);
}

function cityTip(city) {
  const box = document.createElement("div");
  const section = (title, row) => {
    const head = document.createElement("b");
    head.textContent = title;
    box.append(head);
    const rows = Object.entries(row).sort(([a], [b]) => a.localeCompare(b));
    if (!rows.length) {
      const line = document.createElement("div");
      line.className = "is-zero";
      line.textContent = "нет";
      box.append(line);
    }
    for (const [id, count] of rows) {
      const line = document.createElement("div");
      line.textContent = `${id === "shared" ? DETAIL_RU.shared : companyById.get(id)?.name || id}: ${count}`;
      box.append(line);
    }
  };
  section(`Грузы: ${openCargoCount(city.code)}`, state.open_cargos_by_city[city.code] || {});
  section(`Свободные машины: ${freeCount(city.code)}`, state.free_by_city[city.code] || {});
  return box;
}

function cityBoundsOf(cities) {
  return L.latLngBounds(cities.map((city) => [city.lat, city.lon]));
}

/** Кадр только по 9 городам; soft — небольшой запас в долях стороны для maxBounds. */
function citiesFrame(cities, soft = 0.03) {
  return cityBoundsOf(cities).pad(soft);
}

/** Ширина/высота географического кадра с учётом сжатия долготы. */
function geoAspect(bounds) {
  const sw = bounds.getSouthWest();
  const ne = bounds.getNorthEast();
  const mid = ((sw.lat + ne.lat) / 2) * (Math.PI / 180);
  const width = Math.max(1e-6, (ne.lng - sw.lng) * Math.cos(mid));
  const height = Math.max(1e-6, ne.lat - sw.lat);
  return width / height;
}

function applyMapLimits(cities) {
  // Лимит снимается до fit и ставится после (lockMapLimits): иначе setView
  // центрирует кадр по maxBounds и съедает padding под подписи крайних городов.
  map.setMaxBounds(null);
  // Fit строго по маркерам; место под подписи даёт pixel-padding в fitBounds.
  return cityBoundsOf(cities);
}

function lockMapLimits(cities) {
  // maxBounds чуть шире fit-кадра — нельзя уехать к Балтике/Чёрному морю.
  const limit = map.getBounds().extend(citiesFrame(cities, 0.05)).pad(0.02);
  map.setMaxBounds(limit);
}

/** Насколько бейджи и подписи городов вылезают за край карты (с отступом edge), px. */
function pinOverflow(edge) {
  const box = map.getContainer().getBoundingClientRect();
  const out = { left: 0, top: 0, right: 0, bottom: 0 };
  for (const marker of cityMarkers.values()) {
    const pin = marker.getElement();
    if (!pin) continue;
    for (const part of pin.querySelectorAll(".city-count, .city-name")) {
      const r = part.getBoundingClientRect();
      out.left = Math.max(out.left, box.left + edge - r.left);
      out.top = Math.max(out.top, box.top + edge - r.top);
      out.right = Math.max(out.right, r.right - (box.right - edge));
      out.bottom = Math.max(out.bottom, r.bottom - (box.bottom - edge));
    }
  }
  return out;
}

/**
 * fitBounds по городам с padding под реальные размеры бейджей и подписей:
 * «Нижний Новгород» шире иконки 80 px, ширина бейджа зависит от чисел.
 */
const PIN_EDGE = 6;
// Только растёт: повторный fit с прежним padding не гоняет зум туда-обратно,
// иначе Leaflet пересоздаёт тайлы и карта мигает при каждом resize.
const pinPad = { tl: [PIN_EDGE, PIN_EDGE], br: [PIN_EDGE, PIN_EDGE] };

function fitFrame(frame, cities) {
  const { tl, br } = pinPad;
  for (let pass = 0; pass < 4; pass += 1) {
    map.fitBounds(frame, { paddingTopLeft: tl, paddingBottomRight: br, maxZoom: 9, animate: false });
    const out = pinOverflow(PIN_EDGE);
    if (Math.max(out.left, out.top, out.right, out.bottom) < 1) break;
    tl[0] += Math.ceil(out.left);
    tl[1] += Math.ceil(out.top);
    br[0] += Math.ceil(out.right);
    br[1] += Math.ceil(out.bottom);
  }
  lockMapLimits(cities);
}

/** Высота блока всех компаний (по 2 в ряд) по натуральному scrollHeight. */
function companiesBlockHeight(companiesEl) {
  if (!companiesEl) return 220;
  const prevH = companiesEl.style.height;
  const prevMin = companiesEl.style.minHeight;
  companiesEl.style.height = "auto";
  companiesEl.style.minHeight = "0";
  companiesEl.style.maxHeight = "none";
  companiesEl.style.overflow = "visible";
  // scrollHeight надёжнее getBoundingClientRect, пока карта не отъела место.
  const need = Math.ceil(companiesEl.scrollHeight) + 6;
  companiesEl.style.height = prevH;
  companiesEl.style.minHeight = prevMin;
  return Math.max(need, 40);
}

/**
 * Блок #map с geo-aspect (~0.62). Сначала резерв под все компании без скролла,
 * карте — оставшаяся высота (можно чуть меньше); при нехватке сужаем ширину.
 */
function sizeMapForCities(cities) {
  const column = document.querySelector(".map-column");
  const mapEl = document.querySelector("#map");
  const companies = document.querySelector("#companies");
  if (!column || !mapEl || !cities.length) return null;
  const frame = applyMapLimits(cities);
  const aspect = geoAspect(cityBoundsOf(cities));
  const col = column.getBoundingClientRect();
  // Обнулить карту, чтобы колонка и компании измерились без сжатия.
  mapEl.style.height = "0px";
  mapEl.style.maxHeight = "0px";
  mapEl.style.width = "100%";
  void column.offsetHeight;
  const needCompanies = companiesBlockHeight(companies);
  if (companies) {
    companies.style.height = `${needCompanies}px`;
    companies.style.minHeight = `${needCompanies}px`;
    companies.style.maxHeight = `${needCompanies}px`;
    companies.style.overflow = "hidden";
  }
  let chromeH = 0;
  for (const bar of column.querySelectorAll(".toolbar")) {
    chromeH += bar.getBoundingClientRect().height;
  }
  // gap'ы колонки (4 × 6px между 5 рядами сетки) + небольшой запас.
  chromeH += 6 * 4 + 8;
  const maxH = Math.max(120, col.height - needCompanies - chromeH);
  const maxW = Math.max(220, col.width);
  let width = maxW;
  let height = width / aspect;
  if (height > maxH) {
    height = maxH;
    width = height * aspect;
  }
  mapEl.style.width = `${Math.round(width)}px`;
  mapEl.style.height = `${Math.round(height)}px`;
  mapEl.style.aspectRatio = String(aspect);
  mapEl.style.maxWidth = "100%";
  mapEl.style.maxHeight = `${Math.round(maxH)}px`;
  return frame;
}

function fitCities(cities) {
  const frame = sizeMapForCities(cities);
  if (!frame) return;
  requestAnimationFrame(() => {
    map.invalidateSize({ pan: false });
    fitFrame(frame, cities);
    requestAnimationFrame(() => {
      // Если 5-я строка компаний всё ещё ниже низа колонки — ещё ужать карту.
      const column = document.querySelector(".map-column");
      const companies = document.querySelector("#companies");
      const mapEl = document.querySelector("#map");
      const last = companies && companies.querySelector(".card:last-child");
      if (column && companies && mapEl && last) {
        const colBottom = column.getBoundingClientRect().bottom;
        const lastBottom = last.getBoundingClientRect().bottom;
        if (lastBottom > colBottom - 1) {
          const shrink = Math.ceil(lastBottom - colBottom + 4);
          const nextH = Math.max(120, mapEl.getBoundingClientRect().height - shrink);
          const aspect = geoAspect(cityBoundsOf(cities));
          mapEl.style.height = `${nextH}px`;
          mapEl.style.width = `${Math.round(nextH * aspect)}px`;
          mapEl.style.maxHeight = `${nextH}px`;
        }
      }
      map.invalidateSize({ pan: false });
      fitFrame(frame, cities);
    });
  });
}

function pinIcon(city) {
  const part = (value) => `<b${value ? "" : ' class="is-zero"'}>${value}</b>`;
  const count = `${part(openCargoCount(city.code))}<i>/</i>${part(freeCount(city.code))}`;
  return L.divIcon({
    className: "city-marker",
    html: `<div class="city-pin"><span class="city-count">${count}</span><span class="city-name">${city.name}</span></div>`,
    iconSize: [80, 36],
    iconAnchor: [40, 12],
  });
}

function renderMapStructure() {
  const nextCitySig = state.cities
    .map(
      (city) =>
        `${city.code}:${JSON.stringify(state.open_cargos_by_city[city.code] || {})}:${JSON.stringify(state.free_by_city[city.code] || {})}`,
    )
    .join("|");
  if (nextCitySig !== citySig) {
    citySig = nextCitySig;
    for (const city of state.cities) {
      const icon = pinIcon(city);
      let marker = cityMarkers.get(city.code);
      if (!marker) {
        // Интерактивен только ради подсказки; попапа и обработчиков клика нет.
        marker = L.marker([city.lat, city.lon], {
          icon,
          keyboard: false,
          bubblingMouseEvents: true,
          zIndexOffset: 1000,
        });
        marker.bindTooltip(cityTip(city), { direction: "auto", offset: [22, 0], className: "city-tip" });
        cityMarkers.set(city.code, marker);
        cityLayer.addLayer(marker);
      } else {
        marker.setIcon(icon);
        marker.setTooltipContent(cityTip(city));
      }
    }
  }
  if (state.cities.length) {
    if (!fitted) {
      fitCities(state.cities);
      fitted = true;
    }
  }
  const nextLineSig = state.trucks
    .map((truck) =>
      (truck.segments || [])
        .filter((segment) => segment.kind === "move")
        .map((segment) => `${truck.id}:${segment.start}:${segment.end}:${segment.empty}`)
        .join(","),
    )
    .join("|");
  if (nextLineSig !== lineSig) {
    lineSig = nextLineSig;
    lineLayer.clearLayers();
    for (const truck of state.trucks) {
      const company = companyById.get(truck.company_id);
      const color = company ? company.color : "#333";
      for (const segment of truck.segments || []) {
        if (segment.kind !== "move") continue;
        const origin = cityOf(segment.origin);
        const dest = cityOf(segment.dest);
        if (!origin || !dest) continue;
        lineLayer.addLayer(
          L.polyline(
            [
              [origin.lat, origin.lon],
              [dest.lat, dest.lon],
            ],
            { color, weight: 2, opacity: 0.85, dashArray: segment.empty ? "6 6" : null },
          ),
        );
      }
    }
  }
  const seen = new Set();
  for (const truck of state.trucks) {
    const company = companyById.get(truck.company_id);
    const color = company ? company.color : "#333";
    seen.add(truck.id);
    if (truckMarkers.has(truck.id)) continue;
    const icon = L.divIcon({
      className: "",
      html: `<div class="truck-dot" style="background:${color}"></div>`,
      iconSize: [12, 12],
      iconAnchor: [6, 6],
    });
    const marker = L.marker([0, 0], { icon, title: truck.id, zIndexOffset: 400 });
    truckMarkers.set(truck.id, marker);
  }
  for (const [id, marker] of truckMarkers) {
    if (!seen.has(id)) {
      truckLayer.removeLayer(marker);
      truckMarkers.delete(id);
    }
  }
}

/** Исключения из обычного хода рейса — короткая пометка; «в рейсе» не пишем. */
function tripExceptionNote(trip) {
  if (trip.empty || trip.status === "to_pickup") return "порожний";
  if (trip.status === "loading") return "ожидание";
  if (trip.status === "unloading") return "выгрузка";
  if (trip.status === "delivered") return "доставлен";
  return "";
}

function renderTrips() {
  if (!tripList || !state) return;
  const rows = state.trips || [];
  if (unchanged("trips", rows.map((t) => [t.truck_id, t.origin, t.dest, t.cargo_id, t.status, t.empty]))) return;
  tripList.replaceChildren(
    ...rows.map((trip) => {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      const note = tripExceptionNote(trip);
      button.className = `linkish trip-row${note ? ` trip-${trip.status || "ex"}` : ""}`;
      const route = `${cityName(trip.origin)}→${cityName(trip.dest)}`;
      button.textContent = note
        ? `${trip.truck_id} ${route} · ${trip.cargo_id} · ${note}`
        : `${trip.truck_id} ${route} · ${trip.cargo_id}`;
      button.addEventListener("click", () => openCargo(trip.cargo_id));
      item.append(button);
      return item;
    }),
  );
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет рейсов";
    tripList.append(empty);
  }
}

function renderCargos() {
  if (!cargoList || !state) return;
  // поиск/новый без слова; остальные — цветом класса, без дат и «погрузка».
  const order = { searching: 0, new: 1, assigned: 2, loading: 3, in_transit: 4, delivered: 5, expired: 6 };
  const rows = [...state.cargos].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9));
  if (unchanged("cargos", rows.map((c) => [c.id, c.origin, c.dest, c.price_rub, c.state]))) return;
  cargoList.replaceChildren(
    ...rows.map((cargo) => {
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      const stateKey = cargo.state || "new";
      button.className = `linkish cargo-row cargo-${stateKey}`;
      button.textContent = `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${money(cargo.price_rub)} ₽`;
      button.addEventListener("click", () => openCargo(cargo.id));
      item.append(button);
      return item;
    }),
  );
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет грузов";
    cargoList.append(empty);
  }
}

function renderClock() {
  if (!state) return;
  const pause = state.clock.paused ? " · пауза" : "";
  clockEl.textContent = `${when(simNowMs())} · ×${state.clock.accel}${pause}`;
  clockEl.dateTime = state.clock.sim_now;
}

function isMoving(truck, nowMs) {
  return (truck.segments || []).some((segment) => {
    if (segment.kind !== "move") return false;
    const start = Date.parse(segment.start);
    const end = Date.parse(segment.end);
    return nowMs >= start && nowMs < end;
  });
}

/** Точка только у машины на перегоне; стоящие в городе закрыли бы числа в кружке. */
function placeTrucks() {
  if (!state) return;
  const now = simNowMs();
  for (const truck of state.trucks) {
    const marker = truckMarkers.get(truck.id);
    if (!marker) continue;
    const spot = isMoving(truck, now) ? positionOf(truck, now) : null;
    if (!spot) {
      if (truckLayer.hasLayer(marker)) truckLayer.removeLayer(marker);
      continue;
    }
    marker.setLatLng([spot.lat, spot.lon]);
    if (!truckLayer.hasLayer(marker)) truckLayer.addLayer(marker);
  }
}

async function loadEvents() {
  const limit = state && state.journal_query_limit != null ? state.journal_query_limit : 80;
  const params = new URLSearchParams({ limit: String(limit) });
  if (filterCompany.value) params.set("company", filterCompany.value);
  if (filterType.value) params.set("type", filterType.value);
  const response = await api(`/api/events?${params}`);
  if (!response || !response.ok) return;
  journalRows = await response.json();
  renderJournal();
  fillCompanyFilter();
}

function fillCompanyFilter() {
  if (!state) return;
  fillSelect(
    filterCompany,
    "Все компании",
    state.companies.map((company) => [company.id, company.name]),
  );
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

function rowItem(key, onOpen, ...content) {
  const item = document.createElement("li");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "linkish row-btn";
  button.dataset.key = key;
  button.append(...content);
  button.addEventListener("click", onOpen);
  item.append(button);
  return item;
}

function renderJournal() {
  if (unchanged("journal", journalRows)) return;
  replaceRows(
    journalEl,
    journalRows.map((row) => {
      const time = document.createElement("time");
      time.textContent = clockTime(row.sim_at);
      return rowItem(String(row.id), () => openEvent(row), time, document.createTextNode(cityText(row.title)));
    }),
  );
}

function openEvent(row) {
  eventTitle.textContent = cityText(row.title);
  eventTime.textContent = when(row.sim_at);
  eventDetail.replaceChildren();
  for (const [key, value] of Object.entries(row.detail || {})) {
    if (key === "conversation_id") continue;
    if (key === "profit" && Array.isArray(value)) {
      eventDetail.append(...value.map(profitRow));
      continue;
    }
    const wrap = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = DETAIL_RU[key] || key;
    const desc = document.createElement("dd");
    desc.textContent = key.endsWith("rub") || key === "price_rub" ? money(value) : (isStamp(value) ? when(value) : (cityByCode.has(value) ? cityName(value) : label(value)));
    if (key === "cargo_id" && value) desc.replaceChildren(cargoLink(value));
    wrap.append(term, desc);
    eventDetail.append(wrap);
  }
  const cargoButton = document.querySelector("#event-cargo");
  const cargoId = row.detail && row.detail.cargo_id;
  cargoButton.hidden = !cargoId;
  cargoButton.onclick = () => openCargo(cargoId);
  const threadButton = document.querySelector("#event-thread");
  const conversationId = row.detail && row.detail.conversation_id;
  threadButton.hidden = !conversationId;
  threadButton.onclick = () => openThread(conversationId);
  if (!dialog.open) dialog.showModal();
}

function profitRow(part) {
  const wrap = document.createElement("div");
  const term = document.createElement("dt");
  term.textContent = `${DETAIL_RU.profit} ${part.company_id}`;
  const desc = document.createElement("dd");
  desc.textContent = `${part.role_label}: выручка ${money(part.revenue_rub)} ₽, ${part.cost_label} ${money(part.cost_rub)} ₽, прибыль ${money(part.profit_rub)} ₽`;
  wrap.append(term, desc);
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

function fillSelect(select, blankLabel, pairs) {
  const sig = ["", ...pairs.map((pair) => pair[0])].join("|");
  if (select.dataset.sig === sig) return;
  const current = select.value;
  select.replaceChildren(new Option(blankLabel, ""));
  for (const [value, text] of pairs) select.append(new Option(text, value));
  if ([...select.options].some((option) => option.value === current)) select.value = current;
  select.dataset.sig = sig;
}

async function loadDialogs() {
  const params = new URLSearchParams({ with_deal: "true" });
  if (dialogCompany.value) params.set("company", dialogCompany.value);
  const cargo = dialogCargo.value.trim().toUpperCase();
  if (cargo) params.set("cargo", cargo);
  const response = await api(`/api/dialogs?${params}`);
  if (!response || !response.ok) return;
  dialogRows = await response.json();
  renderDialogs();
  if (!cargo) {
    const ids = [...new Set(dialogRows.map((row) => row.cargo_id))].sort();
    dialogCargos.replaceChildren(...ids.map((id) => new Option(id, id)));
  }
  if (state) {
    fillSelect(dialogCompany, "Все компании", state.companies.map((company) => [company.id, company.name]));
  }
}

function renderDialogs() {
  if (unchanged("dialogs", dialogRows)) return;
  replaceRows(
    dialogsEl,
    dialogRows.map((row) => {
      const at = row.sim_at ? when(row.sim_at) : "—";
      return rowItem(String(row.id), () => openThread(row.id), `${at} ${row.forwarder_id}–${row.carrier_id} · ${row.cargo_id}`);
    }),
  );
  if (!dialogRows.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет диалогов со сделкой";
    dialogsEl.append(empty);
  }
}

function chatText(text) {
  return String(text || "").replace(/ по O-[\w-]+/g, "");
}

function envelopeBlock(message, open) {
  const block = document.createElement("details");
  block.className = "bubble-envelope";
  block.dataset.id = message.id;
  block.open = open;
  const head = document.createElement("summary");
  head.textContent = "конверт";
  const body = document.createElement("pre");
  body.textContent = `ETK/1 ${JSON.stringify(message.envelope, null, 2)}`;
  block.append(head, body);
  return block;
}

function renderChat(list, conversationId, messages, me) {
  const stick = list.dataset.id !== conversationId || list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  const opened = list.dataset.id === conversationId
    ? new Set([...list.querySelectorAll(".bubble-envelope[open]")].map((block) => block.dataset.id))
    : new Set();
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
      if (message.envelope) item.append(envelopeBlock(message, opened.has(message.id)));
      return item;
    }),
  );
  if (stick) list.scrollTop = list.scrollHeight;
}

async function loadThread(conversationId) {
  const response = await api(`/api/dialogs/${conversationId}`);
  if (!response || !response.ok) return;
  const payload = await response.json();
  const head = payload.conversation;
  openThreadId = conversationId;
  document.querySelector("#thread-title").textContent = `${head.forwarder_id} ↔ ${head.carrier_id}`;
  document.querySelector("#thread-meta").textContent = `${head.cargo_id} · ${head.status}`;
  document.querySelector("#thread-cargo").onclick = () => openCargo(head.cargo_id);
  const me = [head.forwarder_id, head.carrier_id].includes(dialogCompany.value) ? dialogCompany.value : head.forwarder_id;
  renderChat(document.querySelector("#thread-messages"), conversationId, payload.messages, me);
}

async function openThread(conversationId) {
  await loadThread(conversationId);
  if (cargoDialog.open) cargoDialog.close();
  if (dialog.open) dialog.close();
  if (!threadDialog.open) threadDialog.showModal();
}

function pollsBlock(card, open) {
  const block = document.createElement("details");
  block.className = "cargo-polls";
  block.open = open;
  const head = document.createElement("summary");
  head.textContent = `Опросы: ${card.dialogs.length}`;
  const list = document.createElement("ul");
  list.replaceChildren(...card.dialogs.map((row) => {
    const offers = card.offers.filter((offer) => offer.conversation_id === row.id);
    const last = offers[offers.length - 1];
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "linkish";
    button.textContent = `${row.forwarder_id} → ${row.carrier_id} · ${last ? `${label(last.state)}${last.reason ? ` (${label(last.reason)})` : ""}` : row.status}${offers.length > 1 ? ` · раундов: ${offers.length}` : ""}`;
    button.addEventListener("click", () => openThread(row.id));
    item.append(button);
    return item;
  }));
  block.append(head, list);
  return block;
}

function cargoLines(card, polls) {
  return [
    `Появился ${when(card.created_at)}. Видят: ${card.visibility.join(", ") || "—"}. Ставка ${money(card.price_rub)} ₽.`,
    polls,
    card.ready.length ? `Готовы без брони: ${card.ready.map((row) => `${row.carrier_id} (${row.truck_id}, ${label(row.state)})`).join(", ")}.` : null,
    card.deal ? `Сделка ${card.deal.id} ${label(card.deal.kind)} ${card.deal.customer_id}→${card.deal.carrier_id}, машина ${card.deal.truck_id}.` : null,
    ...(card.deal && card.deal.money && card.deal.money.length
      ? card.deal.money.map((row) => {
          const costName = row.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
          const mark = row.recognized ? "заработано" : "ожидается";
          return `${row.company_id}: выручка ${money(row.revenue_rub)} ₽, ${costName} ${money(row.cost_rub)} ₽, прибыль ${money(row.profit_rub)} ₽ (${mark}).`;
        })
      : []),
    card.trip ? `Рейс ${card.trip.truck_id}, ${card.trip.loaded_km} км, выгрузка ${when(card.trip.unload_end)}.` : null,
    card.close_reason ? `Снят: ${label(card.close_reason)}.` : `Сейчас: ${label(card.state)}.`,
  ].filter(Boolean);
}

// Переписка раунда сворачивается в одну группу на месте первого сообщения; остальные записи остаются строками.
function groupRounds(events) {
  const groups = new Map();
  const items = [];
  for (const row of events) {
    const round = row.type === "message" && row.detail ? row.detail.round : null;
    if (round == null) {
      items.push({ row });
    } else if (groups.has(round)) {
      groups.get(round).rows.push(row);
    } else {
      const group = { round, rows: [row] };
      groups.set(round, group);
      items.push(group);
    }
  }
  return items;
}

function roundSummary(group) {
  const count = (kind) => group.rows.filter((row) => row.detail.kind === kind).length;
  const bits = [`Раунд ${group.round}`, group.rows[0].card_time, `сообщений: ${group.rows.length}`];
  if (count("ready")) bits.push(`готовы: ${count("ready")}`);
  if (count("decline")) bits.push(`отказы: ${count("decline")}`);
  return bits.join(" · ");
}

let roundChoice = { cargoId: null, open: new Map() };

function eventButton(row) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "linkish";
  button.textContent = `${row.card_time} ${cityText(row.card_title || row.title)}`;
  button.addEventListener("click", () => openEvent(row));
  return button;
}

function roundBlock(group, open) {
  const block = document.createElement("details");
  block.className = "cargo-round";
  block.open = open;
  const head = document.createElement("summary");
  head.textContent = roundSummary(group);
  head.addEventListener("click", () => roundChoice.open.set(group.round, !block.open));
  const list = document.createElement("ul");
  list.replaceChildren(...group.rows.map((row) => {
    const item = document.createElement("li");
    item.append(eventButton(row));
    return item;
  }));
  block.append(head, list);
  return block;
}

async function loadCargo(cargoId) {
  const response = await api(`/api/cargos/${cargoId}`);
  if (!response || !response.ok) return;
  const card = await response.json();
  const pollsOpen = cargoDialog.open && openCargoId === cargoId && Boolean(document.querySelector("#cargo-life .cargo-polls[open]"));
  openCargoId = cargoId;
  if (roundChoice.cargoId !== cargoId) roundChoice = { cargoId, open: new Map() };
  document.querySelector("#cargo-title").textContent = `${card.id} ${cityName(card.origin)} → ${cityName(card.dest)}`;
  document.querySelector("#cargo-state").textContent = `${label(card.state)} · ${money(card.price_rub)} ₽ · ${card.weight_t} т`;
  const life = document.querySelector("#cargo-life");
  life.replaceChildren(...cargoLines(card, pollsBlock(card, pollsOpen)).map((line) => {
    const item = document.createElement("li");
    if (typeof line === "string") item.textContent = line;
    else item.append(line);
    return item;
  }));
  const items = groupRounds(card.events);
  const lastRound = Math.max(0, ...items.filter((item) => item.round != null).map((item) => item.round));
  document.querySelector("#cargo-events").replaceChildren(...items.map((entry) => {
    const item = document.createElement("li");
    if (entry.row) item.append(eventButton(entry.row));
    else item.append(roundBlock(entry, roundChoice.open.get(entry.round) ?? entry.round === lastRound));
    return item;
  }));
}

async function openCargo(cargoId) {
  await loadCargo(cargoId);
  if (threadDialog.open) threadDialog.close();
  if (dialog.open) dialog.close();
  if (!cargoDialog.open) cargoDialog.showModal();
}

async function postJson(url, body) {
  const response = await api(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : "{}",
  });
  if (!response || !response.ok) return null;
  return response.json();
}

async function postSpeed(accel) {
  const clock = await postJson("/api/sim/speed", { accel });
  if (!clock || !state) return;
  state.clock = { ...state.clock, ...clock };
  anchorPerf = performance.now();
  renderSpeeds();
}

pauseBtn.addEventListener("click", async () => {
  const clock = await postJson(state && state.clock.paused ? "/api/sim/resume" : "/api/sim/pause");
  if (!clock || !state) return;
  state.clock = { ...state.clock, ...clock };
  anchorPerf = performance.now();
  renderSpeeds();
});

stepBtn.addEventListener("click", async () => {
  const snap = await postJson("/api/sim/step");
  if (!snap) return;
  applySnapshot(snap);
});

// window.confirm молча возвращает false во встроенном браузере редактора (iframe без allow-modals).
resetBtn.addEventListener("click", () => {
  if (!resetDialog.open) resetDialog.showModal();
});
document.querySelector("#reset-cancel").addEventListener("click", () => resetDialog.close());
document.querySelector("#reset-confirm").addEventListener("click", async () => {
  resetDialog.close();
  journalSeq = -1;
  dialogsSeq = -1;
  journalRows = [];
  dialogRows = [];
  dialogCargo.value = "";
  openThreadId = null;
  openCargoId = null;
  fitted = false;
  citySig = "";
  lineSig = "";
  cityMarkers.clear();
  cityLayer.clearLayers();
  truckMarkers.clear();
  truckLayer.clearLayers();
  lineLayer.clearLayers();
  if (dialog.open) dialog.close();
  if (threadDialog.open) threadDialog.close();
  if (cargoDialog.open) cargoDialog.close();
  const snap = await postJson("/api/sim/reset");
  if (!snap) return;
  applySnapshot(snap);
});

function refitMap() {
  if (!state || !state.cities.length) return;
  fitCities(state.cities);
}

window.addEventListener("resize", refitMap);
if (typeof ResizeObserver !== "undefined") {
  const mapColumn = document.querySelector(".map-column");
  if (mapColumn) {
    let last = "";
    new ResizeObserver(() => {
      if (!state || !state.cities.length) return;
      const box = mapColumn.getBoundingClientRect();
      const sig = `${Math.round(box.width)}x${Math.round(box.height)}`;
      if (sig === last) return;
      last = sig;
      refitMap();
    }).observe(mapColumn);
  }
}

filterCompany.addEventListener("change", () => eventsSoon(true));
filterType.addEventListener("change", () => eventsSoon(true));
dialogCompany.addEventListener("change", () => dialogsSoon(true));
dialogCargo.addEventListener("change", () => dialogsSoon(true));
document.querySelector("#event-close").addEventListener("click", () => dialog.close());
document.querySelector("#thread-close").addEventListener("click", () => threadDialog.close());
document.querySelector("#cargo-close").addEventListener("click", () => {
  openCargoId = null;
  cargoDialog.close();
});

function frame() {
  renderClock();
  placeTrucks();
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

function openStream() {
  const source = new EventSource("/api/stream");
  source.onopen = () => setOffline(false);
  source.onmessage = (event) => {
    setOffline(false);
    applySnapshot(JSON.parse(event.data), true);
  };
  source.onerror = () => {
    setOffline(true);
    // Пока поток в CONNECTING, EventSource переподключается сам. Закрытый (не 200) открываем заново.
    if (source.readyState !== EventSource.CLOSED) return;
    source.onerror = () => setOffline(true);
    setTimeout(openStream, RECONNECT_MS);
  };
}

async function connect() {
  const response = await api("/api/state");
  if (!response || !response.ok) {
    setOffline(true);
    setTimeout(connect, RECONNECT_MS);
    return;
  }
  applySnapshot(await response.json());
  openStream();
}

connect();
