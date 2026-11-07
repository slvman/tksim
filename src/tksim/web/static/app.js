const MSK = 3 * 60 * 60 * 1000;
// До первого снимка — рабочий день сценария. Дальше границы приходят в clock.day_*.
let dayStartSec = 8 * 3600;
let dayEndSec = 18 * 3600;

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
const dialogSearch = document.querySelector("#dialog-search");
const dialogCompany = document.querySelector("#dialog-company");
const dialogCargo = document.querySelector("#dialog-cargo");
const dialogCargos = document.querySelector("#dialog-cargos");
const dialogStatus = document.querySelector("#dialog-status");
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

function simNowMs() {
  if (!state) return Date.now();
  const anchor = Date.parse(state.clock.sim_now);
  // Пока модель отвечает, часы симуляции стоят на 18:00, браузер их не дорисовывает.
  if (state.clock.paused || state.daily_call) return anchor;
  return addWorkMs(anchor, (performance.now() - anchorPerf) * state.clock.accel);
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
  if (previousNow !== next.clock.sim_now) anchorPerf = performance.now();
  cityByCode.clear();
  for (const city of next.cities) cityByCode.set(city.code, city);
  companyById.clear();
  for (const company of next.companies) companyById.set(company.id, company);
  document.querySelector("#bus-label").textContent = `LocalBus · ${next.rates_label || "демо-ставки"}`;
  renderSpeeds();
  // Плитки сверху меняют высоту колонки карты: заполнить их до того, как карта измерит место.
  if (typeof renderStats === "function") renderStats();
  renderCompanies();
  renderMapStructure();
  renderTrips();
  renderCargos();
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

function renderCompanies() {
  const plSig = (c) => (typeof companyPlSig === "function" ? companyPlSig(c) : null);
  const shown = state.companies.map((c) => [c.id, c.name, c.color, c.kind, c.earned_rub, c.counts, c.dialogs_in, c.dialogs_out, plSig(c)]);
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
      earned.textContent = typeof rubText === "function" ? rubText(amount) : `${money(amount)} ₽`;
      head.append(left, earned);
      // Итог от нуля, штриховка — ожидаемое по сделкам в работе; справа — покрытие постоянных маржой.
      const pl = document.createElement("div");
      pl.className = "card-pl";
      if (typeof companyPlHtml === "function") pl.innerHTML = companyPlHtml(company);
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
      card.append(head, pl, counts);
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

/** Исключения из обычного хода рейса — короткая пометка; «в рейсе» не пишем. */
function tripExceptionNote(trip) {
  if (trip.empty || trip.status === "to_pickup") return "порожний";
  if (trip.status === "loading") return "ожидание";
  if (trip.status === "unloading") return "выгрузка";
  if (trip.status === "delivered") return "доставлен";
  return "";
}

function tripCargoIds() {
  return uniqueIds(((state && state.trips) || []).map((trip) => trip.cargo_id));
}

function panelCargoIds() {
  if (!state) return [];
  const order = { searching: 0, new: 1, assigned: 2, loading: 3, in_transit: 4, delivered: 5, expired: 6 };
  return uniqueIds([...state.cargos].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9)).map((cargo) => cargo.id));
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

function renderTrips() {
  if (!tripList || !state) return;
  const rows = state.trips || [];
  if (unchanged("trips", rows.map((t) => [t.truck_id, t.origin, t.dest, t.cargo_id, t.status, t.empty, t.pair_cargo_id, t.pair_deal_id]))) return;
  tripList.replaceChildren(
    ...rows.map((trip) => {
      const note = tripExceptionNote(trip);
      const route = `${cityName(trip.origin)}→${cityName(trip.dest)}`;
      const pair = pairPhrase(trip);
      const tail = [trip.cargo_id, note, pair].filter(Boolean).join(" · ");
      return entityListLink(
        "trip",
        trip.cargo_id,
        `linkish trip-row${note ? ` trip-${trip.status || "ex"}` : ""}`,
        `${trip.truck_id} ${route} · ${tail}`,
        () => openTrip(trip.cargo_id, { getIds: tripCargoIds }),
      );
    }),
  );
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет рейсов";
    tripList.append(empty);
  }
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
}

function renderCargos() {
  if (!cargoList || !state) return;
  // поиск/новый без слова; остальные — цветом класса, без дат и «погрузка».
  const order = { searching: 0, new: 1, assigned: 2, loading: 3, in_transit: 4, delivered: 5, expired: 6 };
  const rows = [...state.cargos].sort((a, b) => (order[a.state] ?? 9) - (order[b.state] ?? 9));
  if (unchanged("cargos", rows.map((c) => [c.id, c.origin, c.dest, c.price_rub, c.state]))) return;
  cargoList.replaceChildren(
    ...rows.map((cargo) => {
      const stateKey = cargo.state || "new";
      return entityListLink(
        "cargo",
        cargo.id,
        `linkish cargo-row cargo-${stateKey}`,
        `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${money(cargo.price_rub)} ₽`,
        () => openCargo(cargo.id, { getIds: panelCargoIds }),
      );
    }),
  );
  if (!rows.length) {
    const empty = document.createElement("li");
    empty.textContent = "Нет грузов";
    cargoList.append(empty);
  }
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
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

function statItem(caption, value) {
  const span = document.createElement("span");
  span.append(document.createTextNode(`${caption} `));
  const strong = document.createElement("b");
  strong.textContent = value;
  span.append(strong);
  return span;
}

function fillStats(node, items) {
  if (!node) return;
  node.replaceChildren(...items.map(([caption, value]) => statItem(caption, value)));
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
  if (!unchanged("freight-trip-stats", [
    tripStats.in_transit,
    tripStats.waiting,
    tripStats.completed,
    tripStats.loaded_km,
    tripStats.empty_km,
    tripStats.empty_share_pct,
    tripStats.utilization_pct,
  ])) fillStats(document.querySelector("#trip-stats"), [
    ["в пути", tripStats.in_transit ?? 0],
    ["ожидание", tripStats.waiting ?? 0],
    ["завершены", tripStats.completed ?? 0],
    ["гружёные км", money(tripStats.loaded_km ?? 0)],
    ["порожние км", money(tripStats.empty_km ?? 0)],
    ["порожний", sharePct(tripStats.empty_share_pct)],
    ["загрузка", sharePct(tripStats.utilization_pct)],
  ]);
  renderDirectionTable(freight.directions || []);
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

function liveCargoIds() {
  return uniqueIds(((state && state.freight && state.freight.live) || []).map((row) => row.id));
}

/** Живой груз: те же STATUS_RU, кроме in_transit — «в пути», не «в рейсе». */
function cargoStateRu(state) {
  if (state === "in_transit") return "в пути";
  return label(state);
}

function renderLiveCargos(rows) {
  const body = document.querySelector("#live-cargos tbody");
  if (!body) return;
  const sig = rows.map((row) => [
    row.id,
    row.updated_at,
    row.price_rub,
    row.vs_avg_pct,
    row.avg_rub,
    row.state,
    row.carrier_id,
    row.load_from,
    row.load_to,
    (row.visibility || []).join(","),
  ]);
  if (unchanged("freight-live", sig)) return;
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = cell("Нет живых грузов", "freight-empty");
    td.colSpan = 9;
    tr.append(td);
    body.replaceChildren(tr);
    return;
  }
  body.replaceChildren(
    ...rows.map((row) => {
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
        cell(loadDays(row.load_from, row.load_to)),
        cell(row.price_rub == null ? "—" : `${money(row.price_rub)} ₽`, "num"),
        vs,
        cell((row.visibility || []).join(", ") || "—"),
      );
      return tr;
    }),
  );
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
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

function renderFreightTrips(listId, rows, emptyText) {
  const list = document.querySelector(`#${listId}`);
  if (!list) return;
  const sig = rows.map((trip) => [
    trip.cargo_id,
    trip.status,
    trip.phase,
    trip.customer_id,
    trip.carrier_id,
    trip.price_rub,
    trip.rate_rub,
    trip.pair_cargo_id,
    trip.money,
  ]);
  if (unchanged(`freight-${listId}`, sig)) return;
  if (!rows.length) {
    const item = document.createElement("li");
    item.className = "freight-empty";
    item.textContent = emptyText;
    list.replaceChildren(item);
    return;
  }
  list.replaceChildren(...rows.map((trip) => freightTripItem(trip, listId)));
  if (typeof cargoPager !== "undefined" && typeof cargoDialog !== "undefined" && cargoDialog.open) cargoPager.sync();
}

function freightNote(trip) {
  if (trip.phase === "waiting" && trip.status === "to_pickup") {
    return trip.empty ? "порожний, ещё не выехал" : "ещё не выехал";
  }
  if (trip.status === "loading") return "погрузка";
  if (trip.status === "unloading") return "выгрузка";
  if (trip.empty || trip.status === "to_pickup") return "порожний";
  return "";
}

function freightTripItem(trip, listId) {
  const item = document.createElement("li");
  item.className = "freight-trip";
  const head = document.createElement("div");
  head.className = "freight-trip-head";
  const link = document.createElement("a");
  link.href = entityHref("trip", trip.cargo_id);
  link.className = `linkish trip-row trip-${trip.status || "ex"}`;
  link.dataset.key = trip.cargo_id;
  const note = freightNote(trip);
  const route = directionLabel(trip.origin, trip.dest);
  link.textContent = `${trip.truck_id} ${route} · ${trip.cargo_id}`;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    openTrip(trip.cargo_id, { getIds: () => freightListIds(listId) });
  });
  head.append(link);
  if (note) {
    const mark = document.createElement("span");
    mark.className = "freight-meta";
    mark.textContent = note;
    head.append(mark);
  }
  item.append(head);
  const parties = [];
  if (trip.customer_id) parties.push(`заказчик ${trip.customer_id}`);
  if (trip.carrier_id) parties.push(`перевозчик ${trip.carrier_id}`);
  if (trip.kind) parties.push(label(trip.kind));
  const priceBits = [];
  if (trip.price_rub != null) priceBits.push(`цена ${money(trip.price_rub)} ₽`);
  if (trip.rate_rub != null) priceBits.push(`ставка ТК ${money(trip.rate_rub)} ₽`);
  const meta = document.createElement("p");
  meta.className = "freight-meta";
  meta.textContent = [...parties, ...priceBits].join(" · ");
  if (meta.textContent) item.append(meta);
  const moneyRows = trip.money || [];
  if (moneyRows.length) {
    const economics = document.createElement("ul");
    economics.className = "freight-money";
    for (const row of moneyRows) {
      const line = document.createElement("li");
      const mark = row.recognized ? "заработано" : "ожидается";
      line.textContent = `${row.company_id} · ${label(row.role)}: выручка ${money(row.revenue_rub)} ₽, ${label(row.cost_kind)} ${money(row.cost_rub)} ₽, прибыль ${money(row.profit_rub)} ₽ · ${mark}`;
      economics.append(line);
    }
    item.append(economics);
  }
  if (trip.pair_cargo_id) {
    const pair = document.createElement("a");
    pair.href = entityHref("trip", trip.pair_cargo_id);
    pair.className = "linkish";
    pair.textContent = pairPhrase(trip);
    pair.addEventListener("click", (event) => {
      if (!samePageEntityClick(event)) return;
      event.preventDefault();
      openTrip(trip.pair_cargo_id, { getIds: () => freightListIds(listId) });
    });
    item.append(pair);
  }
  return item;
}

const DASH_VIEWS = { map: "#view-map", log: "#view-log", freight: "#view-freight", report: "#view-report" };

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

/** Клиентский отбор поверх ответа API: поиск и статус. Компания/груз — на сервере. */
function visibleDialogs() {
  const q = (dialogSearch.value || "").trim().toLowerCase();
  const st = dialogStatus.value || "";
  return dialogRows.filter((row) => {
    if (st === "open" && !row.open) return false;
    if (st === "closed" && row.open) return false;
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
}

async function openThread(conversationId, opts) {
  const { syncUrl = true, getIds } = normalizeEntityOpen(opts);
  const target = String(conversationId);
  if (typeof getIds === "function") threadBrowseIds = getIds;
  else if (!threadDialog.open || openThreadId == null) threadBrowseIds = () => [target];
  // Раньше await: SSE/pager смотрят на целевой id; threadGen гасит in-flight DOM.
  const gen = ++threadGen;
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

function cargoLines(card, polls) {
  return [
    `Появился ${when(card.created_at)}. Видят: ${card.visibility.join(", ") || "—"}. Ставка ${money(card.price_rub)} ₽.`,
    polls,
    card.ready.length ? `Готовы без брони: ${card.ready.map((row) => `${row.carrier_id} (${row.truck_id}, ${label(row.state)})`).join(", ")}.` : null,
    card.deal ? `Сделка ${card.deal.id} ${label(card.deal.kind)} ${card.deal.customer_id}→${card.deal.carrier_id}, машина ${card.deal.truck_id}${pairPhrase(card.deal) ? `. ${pairPhrase(card.deal)}` : ""}.` : null,
    ...(card.deal && card.deal.money && card.deal.money.length
      ? card.deal.money.map((row) => {
          const costName = row.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
          const mark = row.recognized ? "заработано" : "ожидается";
          return `${row.company_id}: выручка ${money(row.revenue_rub)} ₽, ${costName} ${money(row.cost_rub)} ₽, прибыль ${money(row.profit_rub)} ₽ (${mark}).`;
        })
      : []),
    card.trip ? `Рейс ${card.trip.truck_id}, ${card.trip.loaded_km} км, выгрузка ${when(card.trip.unload_end)}${pairPhrase(card.trip) ? `. ${pairPhrase(card.trip)}` : ""}.` : null,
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
  list.replaceChildren(...group.rows.map((row) => {
    const item = document.createElement("li");
    item.append(eventButton(row, getRows));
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
  title.textContent = `${card.id} ${cityName(card.origin)} → ${cityName(card.dest)}`;
  title.href = entityHref(openCargoKind, want);
  document.querySelector("#cargo-state").textContent = `${label(card.state)} · ${money(card.price_rub)} ₽ · ${card.weight_t} т`;
  bindShare(document.querySelector("#cargo-share"), openCargoKind, want);
  const life = document.querySelector("#cargo-life");
  life.replaceChildren(...cargoLines(card, pollsBlock(card, pollsOpen)).map((line) => {
    const item = document.createElement("li");
    if (typeof line === "string") item.textContent = line;
    else item.append(line);
    return item;
  }));
  const getRows = () => cargoCardEvents(card);
  const items = groupRounds(card.events);
  const lastRound = Math.max(0, ...items.filter((item) => item.round != null).map((item) => item.round));
  document.querySelector("#cargo-events").replaceChildren(...items.map((entry) => {
    const item = document.createElement("li");
    if (entry.row) item.append(eventButton(entry.row, getRows));
    else item.append(roundBlock(entry, roundChoice.open.get(entry.round) ?? entry.round === lastRound, getRows));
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
dialogStatus.addEventListener("change", () => renderDialogs());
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
