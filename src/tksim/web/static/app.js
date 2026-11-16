const MSK = 3 * 60 * 60 * 1000;
// До первого снимка — рабочий день сценария. Дальше границы приходят в clock.day_*.
let dayStartSec = 8 * 3600;
let dayEndSec = 18 * 3600;

const clockEl = document.querySelector("#clock");
const speedsEl = document.querySelector("#speeds");
const pauseBtn = document.querySelector("#pause");
const stepBtn = document.querySelector("#step");
const resetBtn = document.querySelector("#reset");
const modelBtn = document.querySelector("#model-switch");
const simErrorEl = document.querySelector("#sim-error");
const companiesEl = document.querySelector("#companies");

const journalEl = document.querySelector("#journal");
const filterCompany = document.querySelector("#filter-company");
const filterType = document.querySelector("#filter-type");
const dialogsEl = document.querySelector("#dialogs");
const dialogSearch = document.querySelector("#dialog-search");
const dialogCompany = document.querySelector("#dialog-company");
const dialogCargo = document.querySelector("#dialog-cargo");
const dialogCargos = document.querySelector("#dialog-cargos");
const dialogStatus = document.querySelector("#dialog-status");
const liveOrigin = document.querySelector("#live-origin");
const liveDest = document.querySelector("#live-dest");
const dialog = document.querySelector("#event-dialog");
const eventTitle = document.querySelector("#event-title");
const eventTime = document.querySelector("#event-time");
const eventDetail = document.querySelector("#event-detail");
const threadDialog = document.querySelector("#thread-dialog");
const cargoDialog = document.querySelector("#cargo-dialog");
const resetDialog = document.querySelector("#reset-dialog");
const missDialog = document.querySelector("#miss-dialog");
const missText = document.querySelector("#miss-text");

let state = null;
let anchorPerf = performance.now();
let journalSeq = -1;
let dialogsSeq = -1;
let journalRows = [];
let dialogRows = [];
let openThreadId = null;
let openCargoId = null;
let openEventId = null;
/** Какой entity-параметр сейчас в URL у открытой карточки груза: cargo | trip. */
let openCargoKind = "cargo";
/** Не очищать URL при программном close перед сменой карточки. */
let suppressLinkClear = false;
/** Id последнего запрошенного груза/диалога: устаревший ответ SSE/листалки не перетирает DOM. */
let cargoFetchWant = null;
let threadFetchWant = null;
/** Поколение листалки: поздний load* со старым id не откатывает поколение и DOM. */
let cargoGen = 0;
let threadGen = 0;
/** Списки, из которых открыли карточку: getter актуального порядка (SSE обновляет содержимое). */
let cargoBrowseIds = () => [];
let threadBrowseIds = () => [];
let eventBrowseRows = () => [];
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

function inWork(ms) {
  const sod = sodSeconds(ms);
  return sod >= dayStartSec && sod < dayEndSec;
}

function openingOn(ms, extraDays) {
  const day = new Date(ms + MSK);
  const start = clockParts(dayStartSec);
  return Date.UTC(
    day.getUTCFullYear(),
    day.getUTCMonth(),
    day.getUTCDate() + extraDays,
    start.hour,
    start.minute,
    start.second,
  ) - MSK;
}

function snapForward(ms) {
  if (inWork(ms)) return ms;
  const sod = sodSeconds(ms);
  return openingOn(ms, sod >= dayEndSec ? 1 : 0);
}

function dayCloseOn(ms) {
  const day = new Date(ms + MSK);
  const end = clockParts(dayEndSec);
  let close = Date.UTC(
    day.getUTCFullYear(),
    day.getUTCMonth(),
    day.getUTCDate(),
    end.hour,
    end.minute,
    end.second,
  ) - MSK;
  if (close < ms) close += 86400000;
  return close;
}

function addWorkMs(startMs, deltaMs) {
  if (deltaMs <= 0) return startMs;
  let cursor = sodSeconds(startMs) === dayEndSec ? openingOn(startMs, 1) : snapForward(startMs);
  let left = deltaMs;
  let guard = 0;
  while (left > 0) {
    guard += 1;
    if (guard > 100000) break;
    const close = dayCloseOn(cursor);
    const room = close - cursor;
    if (room <= 0) {
      cursor = openingOn(close, 1);
      continue;
    }
    const step = Math.min(left, room);
    cursor += step;
    left -= step;
    if (left > 0) cursor = openingOn(cursor, 1);
  }
  return cursor;
}

function movementElapsed(startMs, endMs) {
  if (endMs <= startMs) return 0;
  let cursor = sodSeconds(startMs) === dayEndSec ? openingOn(startMs, 1) : snapForward(startMs);
  let elapsed = 0;
  let guard = 0;
  while (cursor < endMs) {
    guard += 1;
    if (guard > 100000) break;
    const close = dayCloseOn(cursor);
    const stop = close >= endMs ? endMs : close;
    if (stop > cursor) elapsed += stop - cursor;
    if (stop >= endMs) break;
    cursor = openingOn(close, 1);
  }
  return elapsed / 1000;
}

/** Рабочие мс от a до b со знаком (ночь не считается). */
function workBetween(aMs, bMs) {
  return bMs >= aMs ? movementElapsed(aMs, bMs) * 1000 : -movementElapsed(bMs, aMs) * 1000;
}

/*
 * Снимок с sim_now приходит раз в ~секунду, а часы сервера идут чуть медленнее стены (работа тика не в счёт)
 * и снимок ещё едет по сети. Жёсткая перепривязка к sim_now дёргала машины назад-вперёд на каждом кадре SSE.
 * Поэтому показанное время не прыгает: от того, что уже нарисовано, догоняем линию сервера за CLOCK_EASE_MS.
 */
const CLOCK_EASE_MS = 1000;
/** Расхождение больше стольких реальных мс (сброс, шаг, долгий обрыв) — прыжок без сглаживания. */
const CLOCK_SNAP_MS = 3000;
let clockSeen = null;
let clockBaseMs = 0;
let clockBaseAt = 0;
let clockFixMs = 0;

/** Привязать часы к новому sim_now; shownMs — время, которое было на экране, null — прыжок. */
function easeClock(shownMs) {
  const anchor = Date.parse(state.clock.sim_now);
  clockSeen = state.clock.sim_now;
  clockBaseMs = anchor;
  clockBaseAt = anchorPerf;
  clockFixMs = 0;
  if (shownMs == null || !Number.isFinite(anchor) || state.clock.paused || state.daily_call) return;
  const fix = workBetween(shownMs, anchor);
  if (Math.abs(fix) > state.clock.accel * CLOCK_SNAP_MS) return;
  clockBaseMs = shownMs;
  clockFixMs = fix;
}

function simNowMs() {
  if (!state) return Date.now();
  const anchor = Date.parse(state.clock.sim_now);
  // Пока модель отвечает, часы симуляции стоят на 18:00, браузер их не дорисовывает.
  if (state.clock.paused || state.daily_call) return anchor;
  if (clockSeen !== state.clock.sim_now) {
    return addWorkMs(anchor, (performance.now() - anchorPerf) * state.clock.accel);
  }
  const elapsed = performance.now() - clockBaseAt;
  // Поправка вливается линейно: время замедляется или ускоряется, но назад не идёт (addWorkMs держит ≤0 на базе).
  const work = elapsed * state.clock.accel + clockFixMs * Math.min(1, elapsed / CLOCK_EASE_MS);
  return addWorkMs(clockBaseMs, work);
}

function renderDailyCall() {
  const call = state && state.daily_call;
  for (const box of document.querySelectorAll(".daily-call")) {
    box.hidden = !call;
    const text = box.querySelector(".daily-call-text");
    if (!call || !text) continue;
    const date = call.sim_date ? ` ${call.sim_date}` : "";
    text.textContent = `Модель анализирует день${date}…`;
  }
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
  if (typeof setLabels === "function" && next.labels) setLabels(next.labels);
  if (!next.clock) {
    if (state) state.clock = { ...state.clock, paused: true };
    return;
  }
  const previousNow = state ? state.clock.sim_now : null;
  // Что сейчас на экране — от этого времени часы плавно догоняют новый sim_now.
  const shownNow = state && typeof simNowMs === "function" ? simNowMs() : null;
  // Границы рабочего дня из снимка. Разбор здесь, а не вызовом: тест карточки вырезает только эту функцию.
  const dayStartMatch = /^(\d{2}):(\d{2})$/.exec(next.clock.day_start || "");
  const dayEndMatch = /^(\d{2}):(\d{2})$/.exec(next.clock.day_end || "");
  if (dayStartMatch && dayEndMatch) {
    const dayStart = Number(dayStartMatch[1]) * 3600 + Number(dayStartMatch[2]) * 60;
    const dayEnd = Number(dayEndMatch[1]) * 3600 + Number(dayEndMatch[2]) * 60;
    if (dayEnd > dayStart) {
      dayStartSec = dayStart;
      dayEndSec = dayEnd;
    }
  }
  state = next;
  if (previousNow !== next.clock.sim_now) {
    anchorPerf = performance.now();
    if (typeof easeClock === "function") easeClock(live ? shownNow : null);
  }
  cityByCode.clear();
  for (const city of next.cities) cityByCode.set(city.code, city);
  companyById.clear();
  for (const company of next.companies) companyById.set(company.id, company);
  document.querySelector("#bus-label").textContent = `LocalBus · ${next.rates_label || "демо-ставки"}`;
  renderSpeeds();
  if (typeof renderModelSwitch === "function") renderModelSwitch();
  // Плитки сверху меняют высоту колонки карты: заполнить их до того, как карта измерит место.
  if (typeof renderStats === "function") renderStats();
  renderCompanies();
  renderMapStructure();
  renderFreight();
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

/** Выключатель модели: нет снимка или нет поля — выключено. */
function renderModelSwitch() {
  if (!modelBtn) return;
  const on = Boolean(state && state.model_enabled === true);
  modelBtn.textContent = on ? "Модель: вкл" : "Модель: выкл";
  modelBtn.setAttribute("aria-checked", on ? "true" : "false");
  modelBtn.classList.toggle("is-off", !on);
}

/** Блоки на главной: сначала ТК, потом экспедиторы. Внутри группы порядок снимка не меняется. */
function dashboardCompanies(companies) {
  const carriers = [];
  const forwarders = [];
  const rest = [];
  for (const company of companies) {
    if (company.kind === "carrier") carriers.push(company);
    else if (company.kind === "forwarder") forwarders.push(company);
    else rest.push(company);
  }
  return carriers.concat(forwarders, rest);
}

function renderCompanies() {
  function companyButton(company) {
    const card = document.createElement("button");
    card.type = "button";
    card.className = `card company-card is-${company.kind}`;
    card.style.setProperty("--c", company.color);
    card.title = `Открыть ${company.name}`;
    if (typeof companyCardHtml === "function") {
      card.innerHTML = companyCardHtml(company);
    } else {
      const head = document.createElement("header");
      head.textContent = company.name;
      card.append(head);
    }
    // Под показателями — то, чего в них нет, и диалоги за последний час.
    const counts = document.createElement("div");
    counts.className = "counts";
    if (typeof companyCardFoot === "function") counts.innerHTML = companyCardFoot(company);
    const pulse = document.createElement("span");
    pulse.className = "dialog-pulse";
    pulse.title = "Диалоги за последний час: входящие ↓ и исходящие ↑";
    for (const [arrow, value] of [["↓", company.dialogs_in ?? 0], ["↑", company.dialogs_out ?? 0]]) {
      const part = document.createElement("span");
      if (!value) part.className = "is-zero";
      part.textContent = `${arrow}${value}`;
      pulse.append(part, " ");
    }
    counts.append(pulse);
    card.append(counts);
    card.addEventListener("click", () => {
      window.open(`/company/${encodeURIComponent(company.id)}`, "_blank", "noopener");
    });
    return card;
  }

  const sig = (c) => (typeof companyCardSig === "function" ? companyCardSig(c) : null);
  const companies = dashboardCompanies(state.companies);
  const shown = companies.map((c) => [c.id, c.name, c.color, c.kind, c.home, c.earned_rub, c.counts, c.dialogs_in, c.dialogs_out, sig(c)]);
  if (unchanged("companies", shown)) return;
  // Две строки: все ТК, затем все экспедиторы. Чужой kind — отдельной строкой, не в чужой ряд.
  const groups = [];
  for (const company of companies) {
    const kind = company.kind === "carrier" || company.kind === "forwarder" ? company.kind : "other";
    const last = groups[groups.length - 1];
    if (!last || last.kind !== kind) groups.push({ kind, cards: [] });
    groups[groups.length - 1].cards.push(companyButton(company));
  }
  companiesEl.replaceChildren(
    ...groups.map((group) => {
      const row = document.createElement("div");
      row.className = `company-row is-${group.kind}`;
      row.append(...group.cards);
      return row;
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
  // Узкая карта: подписи не влезают даже на minZoom. Запас без потолка рос с каждым проходом,
  // fitBounds получал отступы больше самой карты и уходил в maxZoom — города пропадали из кадра.
  const size = map.getSize();
  const capX = Math.floor(size.x / 4);
  const capY = Math.floor(size.y / 4);
  for (let pass = 0; pass < 4; pass += 1) {
    map.fitBounds(frame, {
      paddingTopLeft: [Math.min(tl[0], capX), Math.min(tl[1], capY)],
      paddingBottomRight: [Math.min(br[0], capX), Math.min(br[1], capY)],
      maxZoom: 9,
      animate: false,
    });
    const out = pinOverflow(PIN_EDGE);
    if (Math.max(out.left, out.top, out.right, out.bottom) < 1) break;
    tl[0] = Math.min(capX, tl[0] + Math.ceil(out.left));
    tl[1] = Math.min(capY, tl[1] + Math.ceil(out.top));
    br[0] = Math.min(capX, br[0] + Math.ceil(out.right));
    br[1] = Math.min(capY, br[1] + Math.ceil(out.bottom));
  }
  lockMapLimits(cities);
}

/** Карта на «Сейчас» — во всю высоту своего ряда, ширина по geo-aspect (~0.62), не шире половины дашборда. */
function sizeMapForCities(cities) {
  const column = document.querySelector(".map-column");
  const mapEl = document.querySelector("#map");
  const board = document.querySelector("#view-map");
  if (!column || !mapEl || !board || !cities.length) return null;
  const frame = applyMapLimits(cities);
  const aspect = geoAspect(cityBoundsOf(cities));
  let chromeH = 0;
  for (const bar of column.querySelectorAll(".toolbar")) chromeH += bar.getBoundingClientRect().height + 6;
  const maxH = Math.max(240, column.clientHeight - chromeH);
  // Узкий экран: колонки встают друг под другом, карта может занять всю ширину.
  const stacked = window.matchMedia && window.matchMedia("(max-width: 900px)").matches;
  const maxW = Math.max(240, stacked ? board.clientWidth - 20 : board.clientWidth * 0.5);
  let height = maxH;
  let width = height * aspect;
  if (width > maxW) {
    width = maxW;
    height = width / aspect;
  }
  mapEl.style.width = `${Math.round(width)}px`;
  mapEl.style.height = `${Math.round(height)}px`;
  mapEl.style.aspectRatio = String(aspect);
  mapEl.style.maxWidth = "none";
  mapEl.style.maxHeight = "none";
  return frame;
}

function fitCities(cities) {
  const frame = sizeMapForCities(cities);
  if (!frame) return;
  requestAnimationFrame(() => {
    map.invalidateSize({ pan: false });
    fitFrame(frame, cities);
    // Ширина «Парка» — остаток от карты: перерисовать сразу, а не со следующим кадром сервера.
    if (typeof renderFleet === "function") renderFleet();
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
  if (state.cities.length && !fitted) refitMap();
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

function tripCargoIds() {
  return uniqueIds(((state && state.trips) || []).map((trip) => trip.cargo_id));
}

function panelCargoIds() {
  if (!state) return [];
  const order = { searching: 0, new: 1, assigned: 2, loading: 3, in_transit: 4, delivered: 5, expired: 6 };
  return uniqueIds([...state.cargos].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9)).map((cargo) => cargo.id));
}

function sharePct(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return `${Number(value).toLocaleString("ru-RU", { maximumFractionDigits: 1, minimumFractionDigits: 0 })} %`;
}

function vsPct(value, avg) {
  if (avg == null) return "нет данных ATI";
  if (value == null || Number.isNaN(Number(value))) return "—";
  const n = Number(value);
  const digits = n.toLocaleString("ru-RU", { maximumFractionDigits: 1, minimumFractionDigits: 0 });
  return `${n > 0 ? "+" : ""}${digits} %`;
}

function cell(text, className) {
  const td = document.createElement("td");
  if (className) td.className = className;
  td.textContent = text;
  return td;
}

function directionLabel(origin, dest) {
  return `${cityName(origin)} → ${cityName(dest)}`;
}

function rateNote(avg) {
  if (avg == null) return "";
  return `средняя ATI ${money(avg)} ₽`;
}

function renderFreight() {
  if (!state || !state.freight) return;
  const freight = state.freight;
  const cargoStats = freight.cargos || {};
  const tripStats = freight.trips || {};
  // Состав грузов — одной полосой по состояниям (stats.js), числа — в легенде под ней.
  if (typeof renderCargoFunnel === "function") renderCargoFunnel(cargoStats);
  if (typeof renderTripStats === "function") renderTripStats(tripStats);
  renderDirectionTable(freight.directions || []);
  fillLiveCityFilters();
  renderLiveCargos(freight.live || []);
  renderFreightTrips("trips-transit", tripStats.in_transit_rows || [], "Нет рейсов в пути");
  renderFreightTrips("trips-waiting", tripStats.waiting_rows || [], "Нет ожидающих рейсов");
  renderFreightTrips("trips-done", tripStats.completed_rows || [], "Нет завершённых рейсов");
}

function renderDirectionTable(rows) {
  const body = document.querySelector("#cargo-directions tbody");
  if (!body) return;
  if (unchanged("freight-directions", rows)) return;
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = cell("Грузов ещё нет", "freight-empty");
    td.colSpan = 7;
    tr.append(td);
    body.replaceChildren(tr);
    return;
  }
  body.replaceChildren(
    ...rows.map((row) => {
      const tr = document.createElement("tr");
      const ati = cell(row.ati_avg_rub == null ? "нет данных ATI" : `${money(row.ati_avg_rub)} ₽`, "num");
      const avg = cell(row.avg_rub == null ? "—" : `${money(row.avg_rub)} ₽`, "num");
      if (row.samples === 1) avg.textContent = `${money(row.avg_rub)} ₽, один груз`;
      tr.append(
        cell(directionLabel(row.origin, row.dest)),
        cell(String(row.count), "num"),
        cell(sharePct(row.share_pct), "num"),
        cell(money(row.weight), "num"),
        cell(sharePct(row.weight_pct), "num"),
        ati,
        avg,
      );
      return tr;
    }),
  );
}

function fillLiveCityFilters() {
  if (!state || !liveOrigin || !liveDest) return;
  const pairs = state.cities.map((city) => [city.code, city.name]);
  fillSelect(liveOrigin, "Все города погрузки", pairs);
  fillSelect(liveDest, "Все города разгрузки", pairs);
}

function liveCargoQuery() {
  return {
    origin: liveOrigin ? liveOrigin.value : "",
    dest: liveDest ? liveDest.value : "",
  };
}

/** Пустой город — все. Список на экране, массив грузов не меняется. */
function filterLiveCargos(rows, origin, dest) {
  const from = origin || "";
  const to = dest || "";
  return rows.filter((row) => (!from || row.origin === from) && (!to || row.dest === to));
}

function visibleLiveCargos(rows) {
  const query = liveCargoQuery();
  return filterLiveCargos(rows || [], query.origin, query.dest);
}

function liveCargoIds() {
  return uniqueIds(visibleLiveCargos((state && state.freight && state.freight.live) || []).map((row) => row.id));
}

function syncLiveCargoPager() {
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
}

/** Живой груз: те же STATUS_RU, кроме in_transit — «в пути», не «в рейсе». */
function cargoStateRu(state) {
  if (state === "in_transit") return "в пути";
  return label(state);
}

function renderLiveCargos(rows) {
  const body = document.querySelector("#live-cargos tbody");
  const count = document.querySelector("#live-cargos-count");
  if (!body) return;
  const query = liveCargoQuery();
  const visible = filterLiveCargos(rows, query.origin, query.dest);
  if (count) count.textContent = String(visible.length);
  const sig = {
    origin: query.origin,
    dest: query.dest,
    total: rows.length,
    rows: visible.map((row) => [
      row.id,
      row.origin,
      row.dest,
      row.updated_at,
      row.price_rub,
      row.vs_avg_pct,
      row.avg_rub,
      row.state,
      row.carrier_id,
      (row.visibility || []).join(","),
    ]),
  };
  if (unchanged("freight-live", sig)) return;
  if (!visible.length) {
    const tr = document.createElement("tr");
    const td = cell(rows.length ? "Нет живых грузов по фильтру" : "Нет живых грузов", "freight-empty");
    td.colSpan = 8;
    tr.append(td);
    body.replaceChildren(tr);
    syncLiveCargoPager();
    return;
  }
  body.replaceChildren(
    ...visible.map((row) => {
      const tr = document.createElement("tr");
      const direction = document.createElement("td");
      const link = document.createElement("a");
      link.href = entityHref("cargo", row.id);
      link.className = `linkish cargo-row cargo-${row.state || "new"}`;
      link.dataset.key = row.id;
      link.textContent = `${row.id} · ${directionLabel(row.origin, row.dest)}`;
      link.addEventListener("click", (event) => {
        if (!samePageEntityClick(event)) return;
        event.preventDefault();
        openCargo(row.id, { getIds: liveCargoIds });
      });
      direction.append(link);
      const vs = document.createElement("td");
      vs.className = "num";
      const delta = vsPct(row.vs_avg_pct, row.avg_rub);
      vs.textContent = delta;
      if (typeof row.vs_avg_pct === "number" && row.vs_avg_pct > 0) vs.classList.add("vs-up");
      if (typeof row.vs_avg_pct === "number" && row.vs_avg_pct < 0) vs.classList.add("vs-down");
      const note = rateNote(row.avg_rub);
      if (note) vs.title = note;
      tr.append(
        cell(when(row.created_at)),
        cell(when(row.updated_at)),
        direction,
        cell(cargoStateRu(row.state)),
        cell(row.carrier_id || "—"),
        cell(row.price_rub == null ? "—" : `${money(row.price_rub)} ₽`, "num"),
        vs,
        cell((row.visibility || []).join(", ") || "—"),
      );
      return tr;
    }),
  );
  syncLiveCargoPager();
}

function freightListIds(listId) {
  const trips = state && state.freight && state.freight.trips;
  const key = {
    "trips-transit": "in_transit_rows",
    "trips-waiting": "waiting_rows",
    "trips-done": "completed_rows",
  }[listId];
  return uniqueIds(((trips && key && trips[key]) || []).map((trip) => trip.cargo_id));
}

/** Колонки таблиц рейсов — одни и те же у «В пути», «Ожидание» и «Завершённые», чтобы их можно было сравнить. */
const TRIP_COLUMNS = [
  ["Машина", ""],
  ["Рейс", ""],
  ["Ход рейса", ""],
  ["Выезд", ""],
  ["Прибытие", ""],
  ["Сделка", ""],
  ["Цена", "num"],
  ["Ставка ТК", "num"],
  ["Себестоимость", "num"],
  ["Прибыль эксп.", "num"],
  ["Прибыль ТК", "num"],
  ["Круг: доход ТК, маржа", ""],
];

function renderFreightTrips(listId, rows, emptyText) {
  const table = document.querySelector(`#${listId}`);
  if (!table) return;
  const count = document.querySelector(`#${listId}-count`);
  if (count) count.textContent = String(rows.length);
  const head = table.querySelector("thead");
  if (head && !head.children.length) {
    const tr = document.createElement("tr");
    for (const [title, className] of TRIP_COLUMNS) {
      const th = document.createElement("th");
      if (className) th.className = className;
      th.textContent = title;
      tr.append(th);
    }
    head.append(tr);
  }
  const body = table.querySelector("tbody");
  const foot = table.querySelector("tfoot");
  const now = tripNowMs();
  if (!unchanged(`freight-${listId}`, rows)) {
    if (!rows.length) {
      const tr = document.createElement("tr");
      const td = cell(emptyText, "freight-empty");
      td.colSpan = TRIP_COLUMNS.length;
      tr.append(td);
      body.replaceChildren(tr);
      if (foot) foot.replaceChildren();
    } else {
      body.replaceChildren(...rows.map((trip) => freightTripRow(trip, listId)));
      if (foot) foot.replaceChildren(tripTotalsRow(rows));
    }
    if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
  }
  syncTripBars(table, now);
}

function tripNowMs() {
  return typeof simNowMs === "function" ? simNowMs() : Date.parse(state.clock.sim_now);
}

/** Этап одним словом — ключ считает сервер (snapshot._trip_stage); те же слова у полосы статистики «Рейсы». */
const TRIP_STAGE_RU = {
  not_departed: "не выехал",
  deadhead: "подгон",
  to_pickup: "к погрузке",
  waits_load: "ждёт погрузки",
  loading: "погрузка",
  loaded: "гружёный",
  unloading: "выгрузка",
  delivered: "доставлен",
};

function tripStage(trip) {
  return TRIP_STAGE_RU[trip.stage] || "";
}

/** Деньги рейса по сторонам. У своего парка ставки ТК и экспедитора нет — только прибыль ТК. */
function tripMoney(trip) {
  const lines = trip.money || [];
  const forwarder = lines.find((line) => line.role === "forwarder");
  const carrier = lines.find((line) => line.role === "carrier");
  return {
    price: trip.price_rub ?? null,
    rate: trip.kind === "own_fleet" ? null : (trip.rate_rub ?? null),
    cost: carrier ? carrier.cost_rub : null,
    forwarder: forwarder ? forwarder.profit_rub : null,
    carrier: carrier ? carrier.profit_rub : null,
  };
}

/** Суммы колонок; колонка без единого числа — null («—»), а не ноль. */
function tripTotals(rows) {
  const totals = { price: null, rate: null, cost: null, forwarder: null, carrier: null };
  for (const trip of rows) {
    const parts = tripMoney(trip);
    for (const key of Object.keys(totals)) {
      if (parts[key] == null) continue;
      totals[key] = (totals[key] ?? 0) + Number(parts[key]);
    }
  }
  return totals;
}

function tripDealText(trip) {
  if (trip.kind === "own_fleet") return "свой парк";
  if (trip.customer_id && trip.carrier_id) return `${trip.customer_id} → ${trip.carrier_id}`;
  return "—";
}

function profitCell(value) {
  const sign = signClass(value);
  return cell(signedMoney(value), `num${sign ? ` ${sign}` : ""}`);
}

function moneyCells(parts, profit) {
  return [
    cell(money(parts.price), "num"),
    cell(parts.rate == null ? "—" : money(parts.rate), "num"),
    cell(parts.cost == null ? "—" : money(parts.cost), "num"),
    profit(parts.forwarder),
    profit(parts.carrier),
  ];
}

function tripTotalsRow(rows) {
  const tr = document.createElement("tr");
  const caption = cell("Итого", "trip-total");
  caption.colSpan = 6;
  tr.append(caption, ...moneyCells(tripTotals(rows), profitCell), cell(""));
  return tr;
}

/**
 * Отрезки рейса как на диаграмме «Парк»: порожний подгон, стоянка на погрузке, гружёный путь, выгрузка.
 * Стоянка — «Длительность погрузки/разгрузки» на каждой точке; нулевая длительность отрезок не рисует.
 * Машина уже в городе погрузки — подгона нет, выезд совпадает с погрузкой.
 */
function tripParts(trip) {
  const depart = Date.parse(trip.depart_at);
  const pickup = Date.parse(trip.arrive_pickup);
  const loadEnd = Date.parse(trip.load_end);
  const arrive = Date.parse(trip.arrive_at);
  const unload = Date.parse(trip.unload_end);
  if (![depart, pickup, loadEnd, arrive, unload].every(Number.isFinite)) return [];
  const deadhead = Boolean(trip.from_city) && trip.from_city !== trip.origin;
  return [
    ["empty", depart, deadhead ? pickup : depart],
    ["hold", Math.max(pickup, depart), loadEnd],
    ["move", loadEnd, arrive],
    ["hold", arrive, unload],
  ].filter(([, start, end]) => end > start);
}

/** Длина отрезка — рабочее время: ночью машина стоит, и полоса это не растягивает. */
function workSpan(startMs, endMs) {
  if (endMs <= startMs) return 0;
  const work = typeof movementElapsed === "function" ? movementElapsed(startMs, endMs) : 0;
  return work > 0 ? work : (endMs - startMs) / 1000;
}

function tripBarSegments(parts, total) {
  const box = document.createElement("span");
  box.className = "trip-bar-layer";
  for (const [kind, start, end] of parts) {
    const seg = document.createElement("i");
    seg.className = `seg-${kind}`;
    seg.style.width = `${((100 * workSpan(start, end)) / total).toFixed(2)}%`;
    box.append(seg);
  }
  return box;
}

function tripBarTip(trip) {
  const lines = [`<b>${esc(trip.truck_id)} · ${esc(trip.cargo_id)}</b>`];
  const km = [];
  if (trip.deadhead_km) km.push(`<span class="t-mu">порожний</span> ${money(trip.deadhead_km)} км`);
  if (trip.loaded_km != null) km.push(`<span class="t-mu">гружёный</span> ${money(trip.loaded_km)} км`);
  if (km.length) lines.push(km.join(" · "));
  lines.push(`<span class="t-mu">выезд</span> ${when(trip.depart_at)} · <span class="t-mu">погрузка</span> ${when(trip.load_start)}`);
  lines.push(`<span class="t-mu">прибытие</span> ${when(trip.arrive_at)}`);
  return lines.join("<br>");
}

/** Полоса хода рейса: весь план бледно, пройденное до «сейчас» — цветом компании. */
function tripBar(trip, color) {
  const bar = document.createElement("span");
  bar.className = "trip-bar";
  bar.style.setProperty("--c", color);
  const parts = tripParts(trip);
  if (!parts.length) return bar;
  const start = parts[0][1];
  const end = parts[parts.length - 1][2];
  const total = parts.reduce((sum, [, a, b]) => sum + workSpan(a, b), 0) || 1;
  const done = tripBarSegments(parts, total);
  done.classList.add("is-done");
  const now = document.createElement("i");
  now.className = "trip-bar-now";
  now.hidden = true;
  bar.append(tripBarSegments(parts, total), done, now);
  bar.dataset.start = String(start);
  bar.dataset.end = String(end);
  if (trip.status === "delivered") {
    bar.dataset.progress = "1";
    bar.classList.add("is-past");
  }
  bar.dataset.tip = tripBarTip(trip);
  return bar;
}

function tripProgress(startMs, endMs, nowMs) {
  if (!(endMs > startMs) || nowMs <= startMs) return 0;
  if (nowMs >= endMs) return 1;
  const total = workSpan(startMs, endMs);
  return total > 0 ? Math.min(1, workSpan(startMs, nowMs) / total) : 0;
}

/** Пройденная часть двигается с часами без пересборки строк: hover и выделение не сбиваются. */
function syncTripBars(root, now) {
  for (const bar of root.querySelectorAll(".trip-bar[data-start]")) {
    const share = bar.dataset.progress === "1" ? 1 : tripProgress(Number(bar.dataset.start), Number(bar.dataset.end), now);
    const done = bar.querySelector(".is-done");
    if (done) done.style.clipPath = `inset(0 ${(100 - share * 100).toFixed(2)}% 0 0)`;
    // Метка «сейчас» — только у идущего рейса: у не выехавшего и доставленного она стояла бы на краю.
    const mark = bar.querySelector(".trip-bar-now");
    if (mark) {
      mark.hidden = !(share > 0 && share < 1);
      mark.style.left = `${(share * 100).toFixed(2)}%`;
    }
  }
}

function roundTripTip(round) {
  const lines = [`<b>Круг ${esc(round.carrier_id)}</b>${round.recognized ? " · заработано" : ""}`];
  for (const leg of round.legs) {
    if (leg.kind === "empty") {
      const label = typeof emptyRunLabel === "function"
        ? emptyRunLabel(leg.empty_km, leg.cost_rub, leg.origin, leg.dest)
        : `порожний пробег ${money(leg.empty_km)} км · ${money(leg.cost_rub)} ₽`;
      lines.push(`${esc(label)}${leg.cargo_id ? ` · ${esc(leg.cargo_id)}` : ""}`);
      continue;
    }
    lines.push(
      `${esc(leg.cargo_id)} ${esc(cityName(leg.origin))} → ${esc(cityName(leg.dest))}: ${money(leg.revenue_rub)} − ${money(leg.cost_rub)} = ${signedMoney(leg.profit_rub)} ₽`,
    );
  }
  lines.push(`<b>доход ${signedMoney(round.profit_rub)} ₽ · маржа ${pctOne(round.margin_pct)}</b>`);
  lines.push('<span class="t-mu">ставки ТК − себестоимости; маржа — к себестоимостям, как в правиле пары</span>');
  return lines.join("<br>");
}

function freightTripRow(trip, listId) {
  const tr = document.createElement("tr");
  const company = companyById.get(trip.company_id);
  const color = company ? company.color : "#8796a8";

  const truck = cell("", "trip-truck");
  const dot = document.createElement("i");
  dot.className = "trip-dot";
  dot.style.background = color;
  truck.append(dot, document.createTextNode(trip.truck_id || "—"));

  const route = document.createElement("td");
  const link = document.createElement("a");
  link.href = entityHref("trip", trip.cargo_id);
  link.className = `linkish trip-row trip-${trip.status || "ex"}`;
  link.dataset.key = trip.cargo_id;
  link.textContent = `${trip.cargo_id} · ${directionLabel(trip.origin, trip.dest)}`;
  link.title = link.textContent;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    openTrip(trip.cargo_id, { getIds: () => freightListIds(listId) });
  });
  route.append(link);

  const stage = cell("", "trip-stage");
  const word = document.createElement("span");
  word.className = `trip-stage trip-stage-${trip.stage || "ex"}`;
  word.textContent = tripStage(trip);
  stage.append(tripBar(trip, color), word);

  const pair = cell("", "trip-pair");
  if (trip.pair_cargo_id) {
    const back = document.createElement("a");
    back.href = entityHref("trip", trip.pair_cargo_id);
    back.className = "linkish";
    back.textContent = trip.pair_cargo_id;
    back.title = pairPhrase(trip);
    back.addEventListener("click", (event) => {
      if (!samePageEntityClick(event)) return;
      event.preventDefault();
      openTrip(trip.pair_cargo_id, { getIds: () => freightListIds(listId) });
    });
    pair.append(back);
    const round = trip.round_trip;
    if (round) {
      // Доход ТК с круга целиком — по обоим плечам, маржа как в правиле пары.
      const income = document.createElement("span");
      income.className = `trip-round ${signClass(round.profit_rub)}`;
      income.textContent = signedMoney(round.profit_rub);
      const margin = document.createElement("span");
      margin.className = "trip-round-pct";
      margin.textContent = pctOne(round.margin_pct);
      pair.append(income, margin);
      pair.dataset.tip = roundTripTip(round);
    }
  }

  tr.append(
    truck,
    route,
    stage,
    cell(when(trip.depart_at), "trip-time"),
    cell(when(trip.arrive_at), "trip-time"),
    cell(tripDealText(trip), "trip-deal"),
    ...moneyCells(tripMoney(trip), profitCell),
    pair,
  );
  return tr;
}

const DASH_VIEWS = { map: "#view-map", log: "#view-log", cargo: "#view-cargo", freight: "#view-freight", report: "#view-report" };

function selectDash(name) {
  const pick = DASH_VIEWS[name] ? name : "map";
  for (const [key, selector] of Object.entries(DASH_VIEWS)) {
    const view = document.querySelector(selector);
    if (view) view.hidden = key !== pick;
  }
  for (const button of document.querySelectorAll(".dash-tab")) {
    const on = button.dataset.dash === pick;
    button.classList.toggle("is-on", on);
    button.setAttribute("aria-selected", on ? "true" : "false");
  }
  try {
    sessionStorage.setItem("tksim-dash", pick);
  } catch {
    /* приватный режим не хранит вкладку */
  }
  if (pick === "map" && typeof map !== "undefined" && map) {
    map.invalidateSize();
    refitMap();
  }
  // Скрытая вкладка не знает своей ширины: графики дорисовываются, когда она открыта.
  if (typeof renderStats === "function") renderStats();
}

function renderClock() {
  if (!state) return;
  const pause = state.clock.paused ? " · пауза" : "";
  clockEl.textContent = `${when(simNowMs())} · ×${state.clock.accel}${pause}`;
  clockEl.dateTime = state.clock.sim_now;
  renderDailyCall();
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
  const same = [...list.querySelectorAll("button, a")].find((node) => node.dataset.key === key);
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

function rowLink(key, href, onOpen, ...content) {
  const item = document.createElement("li");
  const link = document.createElement("a");
  link.href = href;
  link.className = "linkish row-btn";
  link.dataset.key = key;
  link.append(...content);
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    onOpen();
  });
  item.append(link);
  return item;
}

function renderJournal() {
  if (unchanged("journal", journalRows)) return;
  replaceRows(
    journalEl,
    journalRows.map((row) => {
      const time = document.createElement("time");
      time.textContent = when(row.sim_at);
      return rowItem(String(row.id), () => openEvent(row, () => journalRows), time, document.createTextNode(cityText(row.title)));
    }),
  );
  if (typeof eventPager !== "undefined" && typeof dialog !== "undefined" && dialog.open) eventPager.sync();
}

function openEvent(row, getRows) {
  if (typeof getRows === "function") eventBrowseRows = getRows;
  else if (!dialog.open || openEventId == null) eventBrowseRows = () => [row];
  openEventId = row.id;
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
    desc.textContent = detailValue(key, value);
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
  eventPager.sync();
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
  const params = new URLSearchParams();
  if (dialogCompany.value) params.set("company", dialogCompany.value);
  const cargo = dialogCargo.value.trim().toUpperCase();
  if (cargo) params.set("cargo", cargo);
  // «Сделка» — серверный отбор with_deal (диалог Эксп→ТК, по которому назначили рейс).
  if (dialogStatus && dialogStatus.value === "deal") params.set("with_deal", "true");
  const query = params.toString();
  const response = await api(`/api/dialogs${query ? `?${query}` : ""}`);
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

/** Клиентский отбор поверх ответа API: поиск и открыт/закрыт. Компания/груз/сделка — на сервере. */
function visibleDialogs() {
  const q = (dialogSearch.value || "").trim().toLowerCase();
  const st = dialogStatus.value || "";
  return dialogRows.filter((row) => {
    if (st === "open" && !row.open) return false;
    if (st === "closed" && row.open) return false;
    if (st === "deal" && !row.has_deal) return false;
    if (!q) return true;
    const hay = [
      row.id,
      row.title,
      row.cargo_id,
      row.forwarder_id,
      row.carrier_id,
      row.status,
      row.last_type,
      row.deal_id,
      row.deal_kind,
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
    return hay.includes(q);
  });
}

function renderDialogs() {
  const rows = visibleDialogs();
  if (unchanged("dialogs", { rows, q: dialogSearch.value, st: dialogStatus.value })) return;
  replaceRows(
    dialogsEl,
    rows.map((row) => {
      const at = row.sim_at ? when(row.sim_at) : "—";
      // «сделка» только у has_deal: сделка этого диалога и этих сторон, как фильтр «Сделка».
      const deal = row.has_deal ? " · сделка" : "";
      return rowLink(
        String(row.id),
        entityHref("dialog", row.id),
        () => openThread(row.id, { getIds: () => visibleDialogs().map((item) => item.id) }),
        `${at} ${row.forwarder_id}–${row.carrier_id} · ${row.cargo_id} · ${row.status}${deal}`,
      );
    }),
  );
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = dialogRows.length ? "Нет диалогов по фильтру" : "Нет диалогов";
    dialogsEl.append(empty);
  }
  if (typeof threadPager !== "undefined" && typeof threadDialog !== "undefined" && threadDialog.open) threadPager.sync();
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
      if (message.envelope) item.append(envelopeBlock(message, opened.has(message.id)));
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

async function loadThread(conversationId) {
  const want = String(conversationId);
  if (entityFetchStale(openThreadId, want, threadDialog.open)) return undefined;
  const stamp = threadGen;
  threadFetchWant = want;
  const response = await api(`/api/dialogs/${encodeURIComponent(want)}`);
  if (stamp !== threadGen || threadFetchWant !== want || entityFetchStale(openThreadId, want, threadDialog.open)) return undefined;
  if (!response || !response.ok) return false;
  const payload = await response.json();
  if (stamp !== threadGen || threadFetchWant !== want || entityFetchStale(openThreadId, want, threadDialog.open)) return undefined;
  const head = payload.conversation;
  openThreadId = want;
  document.querySelector("#thread-title").textContent = `${head.forwarder_id} ↔ ${head.carrier_id}`;
  document.querySelector("#thread-meta").textContent = `${head.cargo_id} · ${head.status}`;
  document.querySelector("#thread-cargo").onclick = () => openCargo(head.cargo_id);
  bindShare(document.querySelector("#thread-share"), "dialog", want);
  const me = [head.forwarder_id, head.carrier_id].includes(dialogCompany.value) ? dialogCompany.value : head.forwarder_id;
  renderChat(document.querySelector("#thread-messages"), want, payload.messages, me);
  threadPager.sync();
  return true;
}

function showThreadChrome(conversationId, syncUrl) {
  suppressLinkClear = true;
  if (cargoDialog.open) cargoDialog.close();
  if (dialog.open) dialog.close();
  suppressLinkClear = false;
  if (!threadDialog.open) threadDialog.showModal();
  if (syncUrl) setEntityLink("dialog", conversationId);
  const link = currentEntityLink();
  if (link?.kind === "dialog" && String(link.id) === String(conversationId) && link.reply != null) {
    focusChatReply(document.querySelector("#thread-messages"), link.reply, { once: true });
  }
}

async function openThread(conversationId, opts) {
  const { syncUrl = true, getIds } = normalizeEntityOpen(opts);
  const target = String(conversationId);
  if (typeof getIds === "function") threadBrowseIds = getIds;
  else if (!threadDialog.open || openThreadId == null) threadBrowseIds = () => [target];
  // Раньше await: SSE/pager смотрят на целевой id; threadGen гасит in-flight DOM.
  const gen = ++threadGen;
  delete document.querySelector("#thread-messages").dataset.replyTarget;
  openThreadId = target;
  threadFetchWant = target;
  const ok = await loadThread(target);
  if (gen !== threadGen) return;
  if (ok === undefined) {
    if (threadFetchWant === target) showThreadChrome(target, syncUrl);
    return;
  }
  if (!ok) {
    if (threadFetchWant !== target) return;
    openThreadId = null;
    if (syncUrl) showMissing("dialog", target);
    return;
  }
  showThreadChrome(target, syncUrl);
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
  }));
  block.append(head, list);
  return block;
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

/** Строка раунда: сколько сообщений и чем кончилось. Запрос цены с ответом — одна строка, но два сообщения. */
function roundSummary(group) {
  const replies = group.rows.filter((row) => row.detail.reply_kind);
  const count = (kind) =>
    group.rows.filter((row) => row.detail.kind === kind).length + replies.filter((row) => row.detail.reply_kind === kind).length;
  const bits = [`Раунд ${group.round}`, group.rows[0].card_time, `сообщений: ${group.rows.length + replies.length}`];
  if (count("quote")) bits.push(`ставки ТК: ${count("quote")}`);
  if (count("ready")) bits.push(`готовы: ${count("ready")}`);
  if (count("decline")) bits.push(`отказы: ${count("decline")}`);
  return bits.join(" · ");
}

let roundChoice = { cargoId: null, open: new Map() };

function cargoCardEvents(card) {
  return card.events || [];
}

function eventButton(row, getRows) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "linkish";
  button.textContent = `${row.card_time} ${cityText(row.card_title || row.title)}`;
  button.addEventListener("click", () => openEvent(row, getRows));
  return button;
}

function roundBlock(group, open, getRows) {
  const block = document.createElement("details");
  block.className = "cargo-round";
  block.open = open;
  const head = document.createElement("summary");
  head.textContent = roundSummary(group);
  head.addEventListener("click", () => roundChoice.open.set(group.round, !block.open));
  const list = document.createElement("ul");
  list.replaceChildren(...(group.inner || group.rows.map((row) => ({ kind: "row", row }))).map((part) => {
    if (part.kind === "date") return journalDateItem(part.text);
    const item = document.createElement("li");
    item.append(eventButton(part.row, getRows));
    return item;
  }));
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
  if (roundChoice.cargoId !== want) roundChoice = { cargoId: want, open: new Map() };
  const title = document.querySelector("#cargo-title");
  title.textContent = cargoHeadText(card);
  title.href = entityHref(openCargoKind, want);
  document.querySelector("#cargo-state").textContent = cargoSeenText(card);
  bindShare(document.querySelector("#cargo-share"), openCargoKind, want);
  renderCargoFacts(document.querySelector("#cargo-life"), card, pollsBlock(card, pollsOpen));
  const getRows = () => cargoCardEvents(card);
  const pieces = journalPieces(card.events, true);
  const lastRound = Math.max(0, ...pieces.filter((piece) => piece.kind === "round").map((piece) => piece.round));
  document.querySelector("#cargo-events").replaceChildren(...pieces.map((piece) => {
    if (piece.kind === "date") return journalDateItem(piece.text);
    if (piece.kind === "round") {
      const item = document.createElement("li");
      item.append(roundBlock(piece, roundChoice.open.get(piece.round) ?? piece.round === lastRound, getRows));
      return item;
    }
    const item = document.createElement("li");
    item.append(eventButton(piece.row, getRows));
    return item;
  }));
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
  // Раньше await: SSE не тянет предыдущий id; cargoGen гасит in-flight DOM.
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
  else if (link.kind === "trip") await openTrip(link.id, { syncUrl: false, getIds: tripCargoIds });
  else await openCargo(link.id, { kind: "cargo", syncUrl: false, getIds: panelCargoIds });
  const opened =
    (link.kind === "dialog" && openThreadId === link.id && threadDialog.open) ||
    (link.kind !== "dialog" && openCargoId === link.id && cargoDialog.open);
  if (!opened) showMissing(link.kind, link.id);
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
  const shown = simNowMs();
  state.clock = { ...state.clock, ...clock };
  anchorPerf = performance.now();
  easeClock(shown);
  renderSpeeds();
}

pauseBtn.addEventListener("click", async () => {
  const clock = await postJson(state && state.clock.paused ? "/api/sim/resume" : "/api/sim/pause");
  if (!clock || !state) return;
  state.clock = { ...state.clock, ...clock };
  anchorPerf = performance.now();
  easeClock(null);
  renderSpeeds();
});

if (modelBtn) {
  modelBtn.addEventListener("click", async () => {
    if (!state) return;
    modelBtn.disabled = true;
    try {
      const body = await postJson("/api/sim/model", { enabled: state.model_enabled !== true });
      if (!body || !state) return;
      state.model_enabled = body.model_enabled;
      renderModelSwitch();
    } finally {
      modelBtn.disabled = false;
    }
  });
}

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
  if (dialogSearch) dialogSearch.value = "";
  if (dialogStatus) dialogStatus.value = "";
  openThreadId = null;
  openCargoId = null;
  openEventId = null;
  cargoBrowseIds = () => [];
  threadBrowseIds = () => [];
  eventBrowseRows = () => [];
  fitted = false;
  citySig = "";
  lineSig = "";
  cityMarkers.clear();
  cityLayer.clearLayers();
  truckMarkers.clear();
  truckLayer.clearLayers();
  lineLayer.clearLayers();
  suppressLinkClear = true;
  if (dialog.open) dialog.close();
  if (threadDialog.open) threadDialog.close();
  if (cargoDialog.open) cargoDialog.close();
  if (missDialog.open) missDialog.close();
  suppressLinkClear = false;
  clearEntityLink({ replace: true });
  const snap = await postJson("/api/sim/reset");
  if (!snap) return;
  applySnapshot(snap);
});

/** Карта на скрытой вкладке имеет нулевой размер: подгонка под него раздувает pinPad, и кадр улетает. */
function mapVisible() {
  const view = document.querySelector("#view-map");
  return !view || !view.hidden;
}

function refitMap() {
  if (!state || !state.cities.length || !mapVisible()) return;
  fitCities(state.cities);
  fitted = true;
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
dialogCargo.addEventListener("input", () => {
  if (!dialogCargo.value.trim()) dialogsSoon(true);
});
dialogSearch.addEventListener("input", () => renderDialogs());
function rerenderLiveCargos() {
  if (!state || !state.freight) return;
  renderLiveCargos(state.freight.live || []);
}
if (liveOrigin) liveOrigin.addEventListener("change", rerenderLiveCargos);
if (liveDest) liveDest.addEventListener("change", rerenderLiveCargos);
// Смена статуса: «сделка» ходит на сервер (with_deal), открыт/закрыт — поверх полного списка.
dialogStatus.addEventListener("change", () => dialogsSoon(true));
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
document.querySelector("#reset-x").addEventListener("click", () => resetDialog.close());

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
  await applyDeepLink();
}

for (const button of document.querySelectorAll(".dash-tab")) {
  button.addEventListener("click", () => selectDash(button.dataset.dash || "map"));
}
let savedDash = "map";
try {
  savedDash = sessionStorage.getItem("tksim-dash") || "map";
} catch {
  savedDash = "map";
}
selectDash(savedDash);

connect();
