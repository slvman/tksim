const MSK = 3 * 60 * 60 * 1000;
const NIGHT_START = 22 * 3600;
const NIGHT_END = 6 * 3600;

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
  accepted: "принято",
  declined: "отказ",
  confirmed: "подтверждено",
  released: "снято",
  own_fleet: "свой парк",
  carriage: "перевозка",
};

const DETAIL_RU = {
  cargo_id: "груз",
  state: "состояние",
  previous: "было",
  origin: "откуда",
  dest: "куда",
  price_rub: "ставка, ₽",
  shared: "общий лот",
  owner: "владелец",
  offer_id: "предложение",
  reason: "причина",
  rate_rub: "ставка ТК, ₽",
  truck_id: "машина",
  forwarder_id: "экспедитор",
  carrier_id: "перевозчик",
  deal_id: "сделка",
  kind: "вид",
  customer_id: "заказчик",
  customer_price_rub: "цена заказчика, ₽",
  city: "город",
  company_id: "компания",
  accel: "множитель",
  paused: "пауза",
};

const clockEl = document.querySelector("#clock");
const speedsEl = document.querySelector("#speeds");
const pauseBtn = document.querySelector("#pause");
const companiesEl = document.querySelector("#companies");
const journalEl = document.querySelector("#journal");
const filterCompany = document.querySelector("#filter-company");
const filterType = document.querySelector("#filter-type");
const freeMatrix = document.querySelector("#free-matrix");
const cargoList = document.querySelector("#cargo-list");
const tripList = document.querySelector("#trip-list");
const dialog = document.querySelector("#event-dialog");
const eventTitle = document.querySelector("#event-title");
const eventTime = document.querySelector("#event-time");
const eventDetail = document.querySelector("#event-detail");

let state = null;
let anchorPerf = performance.now();
let journalSeq = -1;
let journalRows = [];
const cityByCode = new Map();
const companyById = new Map();

const map = L.map("map", { zoomControl: true, attributionControl: true });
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

function isNight(ms) {
  const sod = sodSeconds(ms);
  return sod >= NIGHT_START || sod < NIGHT_END;
}

function nextOpening(ms) {
  const day = new Date(ms + MSK);
  const opening = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), 6, 0, 0) - MSK;
  if (sodSeconds(ms) < NIGHT_END) return opening;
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
    let dayEnd = Date.UTC(day.getUTCFullYear(), day.getUTCMonth(), day.getUTCDate(), 22, 0, 0) - MSK;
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

function parkJitter(id) {
  let hash = 0;
  for (const ch of id) hash = (hash * 33 + ch.charCodeAt(0)) % 997;
  const angle = (hash % 12) * (Math.PI / 6);
  const ring = 0.035 + (hash % 3) * 0.012;
  return { dlat: Math.sin(angle) * ring, dlon: Math.cos(angle) * ring };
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

function applySnapshot(next) {
  const previousNow = state ? state.clock.sim_now : null;
  state = next;
  if (previousNow !== next.clock.sim_now) anchorPerf = performance.now();
  cityByCode.clear();
  for (const city of next.cities) cityByCode.set(city.code, city);
  companyById.clear();
  for (const company of next.companies) companyById.set(company.id, company);
  renderSpeeds();
  renderCompanies();
  renderMapStructure();
  renderMapDetails();
  if (next.journal_seq !== journalSeq) {
    journalSeq = next.journal_seq;
    loadEvents();
  }
}

function renderSpeeds() {
  const presets = state.clock.presets;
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
  const expanded = document.body.dataset.companies === "expanded";
  companiesEl.replaceChildren(
    ...state.companies.map((company) => {
      const card = document.createElement("article");
      card.className = "card";
      const head = document.createElement("header");
      const swatch = document.createElement("i");
      swatch.className = "swatch";
      swatch.style.background = company.color;
      head.append(swatch, document.createTextNode(company.name));
      const counts = document.createElement("div");
      counts.className = "counts";
      const bits = [
        ["маш", company.counts.trucks],
        ["св", company.counts.free],
        ["гр", company.counts.cargos],
        ["сд", company.counts.deals],
      ];
      for (const [name, value] of bits) {
        const item = document.createElement("span");
        const strong = document.createElement("b");
        strong.textContent = String(value);
        item.append(strong, ` ${name}`);
        counts.append(item);
      }
      card.append(head, counts);
      if (expanded) card.append(companyDetails(company));
      return card;
    }),
  );
}

function companyDetails(company) {
  const list = document.createElement("ul");
  list.className = "detail-list";
  const trucks = state.trucks.filter((truck) => truck.company_id === company.id);
  for (const truck of trucks) {
    const item = document.createElement("li");
    item.textContent = `${truck.id} · ${label(truck.state)} · ${cityName(truck.city)}`;
    list.append(item);
  }
  const cargos = state.cargos.filter(
    (cargo) => cargo.visibility.includes(company.id) && cargo.state !== "delivered" && cargo.state !== "expired",
  );
  for (const cargo of cargos.slice(0, 8)) {
    const item = document.createElement("li");
    item.textContent = `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${label(cargo.state)} · ${money(cargo.price_rub)} ₽`;
    list.append(item);
  }
  if (cargos.length > 8) {
    const more = document.createElement("li");
    more.textContent = `ещё грузов: ${cargos.length - 8}`;
    list.append(more);
  }
  const deals = state.deals.filter(
    (deal) => deal.customer_id === company.id || deal.carrier_id === company.id,
  );
  for (const deal of deals.slice(0, 6)) {
    const item = document.createElement("li");
    item.textContent = `${deal.id} · ${label(deal.kind)} · ${deal.truck_id} · ${money(deal.price_rub)} ₽`;
    list.append(item);
  }
  return list;
}

function cityName(code) {
  return cityByCode.get(code)?.name || code;
}

function freeCount(code) {
  const row = state.free_by_city[code] || {};
  return Object.values(row).reduce((sum, value) => sum + value, 0);
}

function pinIcon(city) {
  return L.divIcon({
    className: "",
    html: `<div class="city-pin"><span class="city-count">${freeCount(city.code)}</span><span class="city-name">${city.name}</span></div>`,
    iconSize: [80, 36],
    iconAnchor: [40, 12],
  });
}

function renderMapStructure() {
  const nextCitySig = state.cities.map((city) => `${city.code}:${freeCount(city.code)}`).join("|");
  if (nextCitySig !== citySig) {
    citySig = nextCitySig;
    for (const city of state.cities) {
      const icon = pinIcon(city);
      let marker = cityMarkers.get(city.code);
      if (!marker) {
        marker = L.marker([city.lat, city.lon], { icon, interactive: false });
        cityMarkers.set(city.code, marker);
        cityLayer.addLayer(marker);
      } else {
        marker.setIcon(icon);
      }
    }
  }
  if (!fitted && state.cities.length) {
    map.invalidateSize();
    map.fitBounds(
      state.cities.map((city) => [city.lat, city.lon]),
      { padding: [28, 28] },
    );
    fitted = true;
  }
  const expanded = document.body.dataset.map === "expanded";
  if (!expanded) {
    if (lineSig !== "") {
      lineLayer.clearLayers();
      lineSig = "";
    }
    truckLayer.clearLayers();
    truckMarkers.clear();
    return;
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
    truckLayer.addLayer(marker);
  }
  for (const [id, marker] of truckMarkers) {
    if (!seen.has(id)) {
      truckLayer.removeLayer(marker);
      truckMarkers.delete(id);
    }
  }
}

function renderMapDetails() {
  if (document.body.dataset.map !== "expanded") return;
  freeMatrix.replaceChildren();
  for (const city of state.cities) {
    const row = state.free_by_city[city.code] || {};
    const line = document.createElement("div");
    line.className = "free-row";
    const name = document.createElement("b");
    name.textContent = city.name;
    line.append(name);
    const parts = Object.entries(row);
    if (!parts.length) {
      const empty = document.createElement("span");
      empty.textContent = "0";
      line.append(empty);
    }
    for (const [companyId, count] of parts) {
      const bit = document.createElement("span");
      bit.textContent = `${companyId} ×${count}`;
      line.append(bit);
    }
    freeMatrix.append(line);
  }
  const openCargos = state.cargos.filter((cargo) => cargo.state !== "delivered" && cargo.state !== "expired");
  cargoList.replaceChildren(
    ...openCargos.slice(0, 12).map((cargo) => {
      const item = document.createElement("li");
      item.textContent = `${cargo.id} ${cityName(cargo.origin)}→${cityName(cargo.dest)} · ${label(cargo.state)} · ${money(cargo.price_rub)} ₽`;
      return item;
    }),
  );
  tripList.replaceChildren(
    ...state.trips.slice(0, 12).map((trip) => {
      const item = document.createElement("li");
      item.textContent = `${trip.truck_id} ${cityName(trip.origin)}→${cityName(trip.dest)} · ${trip.empty ? "порожний" : "гружёный"}`;
      return item;
    }),
  );
}

function renderClock() {
  if (!state) return;
  const text = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  }).format(new Date(simNowMs()));
  const pause = state.clock.paused ? " · пауза" : "";
  clockEl.textContent = `${text} · ×${state.clock.accel}${pause}`;
  clockEl.dateTime = state.clock.sim_now;
}

function placeTrucks() {
  if (!state || document.body.dataset.map !== "expanded") return;
  const now = simNowMs();
  for (const truck of state.trucks) {
    const marker = truckMarkers.get(truck.id);
    if (!marker) continue;
    const spot = positionOf(truck, now);
    if (!spot) continue;
    const moving = (truck.segments || []).some((segment) => {
      if (segment.kind !== "move") return false;
      const start = Date.parse(segment.start);
      const end = Date.parse(segment.end);
      return now >= start && now < end;
    });
    const jitter = moving ? { dlat: 0, dlon: 0 } : parkJitter(truck.id);
    marker.setLatLng([spot.lat + jitter.dlat, spot.lon + jitter.dlon]);
  }
}

async function loadEvents() {
  const params = new URLSearchParams({ limit: "80" });
  if (filterCompany.value) params.set("company", filterCompany.value);
  if (filterType.value) params.set("type", filterType.value);
  const response = await fetch(`/api/events?${params}`);
  journalRows = await response.json();
  renderJournal();
  fillCompanyFilter();
}

function fillCompanyFilter() {
  if (filterCompany.options.length > 1 || !state) return;
  const current = filterCompany.value;
  filterCompany.replaceChildren(new Option("Все компании", ""));
  for (const company of state.companies) {
    filterCompany.append(new Option(company.name, company.id));
  }
  filterCompany.value = current;
}

function renderJournal() {
  journalEl.replaceChildren(
    ...journalRows.map((row) => {
      const item = document.createElement("li");
      const time = document.createElement("time");
      time.textContent = new Intl.DateTimeFormat("ru-RU", {
        timeZone: "Europe/Moscow",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      }).format(new Date(row.sim_at));
      item.append(time, document.createTextNode(row.title));
      item.addEventListener("click", () => openEvent(row));
      return item;
    }),
  );
}

function openEvent(row) {
  eventTitle.textContent = row.title;
  eventTime.textContent = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow",
    dateStyle: "medium",
    timeStyle: "medium",
  }).format(new Date(row.sim_at));
  eventDetail.replaceChildren();
  for (const [key, value] of Object.entries(row.detail || {})) {
    const wrap = document.createElement("div");
    const term = document.createElement("dt");
    term.textContent = DETAIL_RU[key] || key;
    const desc = document.createElement("dd");
    desc.textContent = key.endsWith("rub") || key === "price_rub" ? money(value) : label(value);
    wrap.append(term, desc);
    eventDetail.append(wrap);
  }
  if (!dialog.open) dialog.showModal();
}

async function postJson(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : "{}",
  });
  if (!response.ok) return null;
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

for (const button of document.querySelectorAll("[data-map-mode]")) {
  button.addEventListener("click", () => {
    document.body.dataset.map = button.dataset.mapMode;
    for (const item of document.querySelectorAll("[data-map-mode]")) {
      item.classList.toggle("is-on", item === button);
    }
    if (state) {
      renderMapStructure();
      renderMapDetails();
    }
    setTimeout(() => map.invalidateSize(), 50);
  });
}

for (const button of document.querySelectorAll("[data-company-mode]")) {
  button.addEventListener("click", () => {
    document.body.dataset.companies = button.dataset.companyMode;
    for (const item of document.querySelectorAll("[data-company-mode]")) {
      item.classList.toggle("is-on", item === button);
    }
    if (state) renderCompanies();
  });
}

filterCompany.addEventListener("change", loadEvents);
filterType.addEventListener("change", loadEvents);
document.querySelector("#event-close").addEventListener("click", () => dialog.close());

function frame() {
  renderClock();
  placeTrucks();
  requestAnimationFrame(frame);
}
requestAnimationFrame(frame);

fetch("/api/state")
  .then((response) => response.json())
  .then((payload) => {
    applySnapshot(payload);
    const source = new EventSource("/api/stream");
    source.onmessage = (event) => applySnapshot(JSON.parse(event.data));
  });
