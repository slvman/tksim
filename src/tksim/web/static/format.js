/** Общие для главной и страницы компании: подписи, деньги, дата, троттлинг. */

const LABELS = {};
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
  rate_rub: "ставка, ₽",
  min_rate_rub: "минимум ТК, ₽",
  truck_id: "машина",
  forwarder_id: "экспедитор",
  carrier_id: "перевозчик",
  deal_id: "сделка",
  pair_cargo_id: "пара, груз",
  pair_deal_id: "пара, сделка",
  kind: "вид",
  customer_id: "заказчик",
  customer_price_rub: "цена заказчика, ₽",
  carrier_rate_rub: "ставка перевозчику, ₽",
  loaded_cost_rub: "гружёное плечо, ₽",
  empty_km: "порожний, км",
  empty_cost_rub: "порожний, ₽",
  margin_rub: "маржа, ₽",
  margin_pct: "маржа, %",
  rate_basis: "основание ставки",
  via_round: "через круг",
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
  declines: "отказы",
  sim_date: "дата",
  unchanged: "без изменений",
  reason: "причина",
  reasoning: "обоснование",
  transitions: "параметры",
};

function setLabels(labels) {
  if (!labels) return;
  for (const key of Object.keys(LABELS)) delete LABELS[key];
  Object.assign(LABELS, labels);
}

function label(value) {
  if (value == null || value === "") return "—";
  if (typeof value === "boolean") return value ? "да" : "нет";
  return LABELS[value] || String(value);
}

function pairPhrase(row) {
  if (!row || !row.pair_cargo_id) return "";
  const deal = row.pair_deal_id ? `, сделка ${row.pair_deal_id}` : "";
  return `в круг с ${row.pair_cargo_id}${deal}`;
}

function money(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Math.round(Number(value)).toLocaleString("ru-RU");
}

const RATE_BASIS_RU = { margin: "своя маржа", counter: "ставка ТК", ceiling: "потолок маржи" };

function detailValue(key, value) {
  if (key === "rate_basis") return RATE_BASIS_RU[value] || label(value);
  if (key.endsWith("rub") || key === "price_rub") return money(value);
  if (key === "margin_pct" && value != null && value !== "") return `${String(value).replace(/\.0$/, "")} %`;
  if (isStamp(value)) return when(value);
  if (typeof cityByCode !== "undefined" && cityByCode.has(value)) return cityName(value);
  return label(value);
}

function isStamp(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(value);
}

function mskParts(value, options) {
  if (value == null || value === "") return null;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Europe/Moscow",
    hourCycle: "h23",
    ...options,
  }).formatToParts(date);
}

function pickPart(parts, type) {
  return parts.find((part) => part.type === type).value;
}

function when(value) {
  const parts = mskParts(value, {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  if (parts == null) return "—";
  if (typeof parts === "string") return parts;
  return `${pickPart(parts, "day")}.${pickPart(parts, "month")} ${pickPart(parts, "hour")}:${pickPart(parts, "minute")}`;
}

/** Календарный день по Москве: «04.11». */
function day(value) {
  const parts = mskParts(value, { day: "2-digit", month: "2-digit" });
  if (parts == null) return "—";
  if (typeof parts === "string") return parts;
  return `${pickPart(parts, "day")}.${pickPart(parts, "month")}`;
}

/** Окно погрузки без часов: «04.11» или «04.11–06.11». */
function loadDays(from, to) {
  const start = day(from);
  const end = day(to);
  if (start === end || end === "—") return start;
  if (start === "—") return end;
  return `${start}–${end}`;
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

/** Уникальные id в порядке списка, пустые пропускаем. */
function uniqueIds(values) {
  const out = [];
  const seen = new Set();
  for (const value of values || []) {
    if (value == null || value === "") continue;
    const id = String(value);
    if (seen.has(id)) continue;
    seen.add(id);
    out.push(id);
  }
  return out;
}

/**
 * Ответ груза/диалога уже не про открытую карточку: листалка ушла вперёд,
 * пока запрос был в пути. Такой ответ нельзя ни красить, ни писать в токен.
 */
function entityFetchStale(openId, wantId, dialogOpen) {
  return Boolean(dialogOpen) && openId != null && String(openId) !== String(wantId);
}

/**
 * Prev/next в открытой карточке по тому же списку, что её открыл.
 * На краях кнопки disabled (без зацикливания). ←/→, если фокус не в поле ввода.
 */
function bindEntityPager(root, { getIds, getCurrent, go, dialog }) {
  const prev = root.querySelector("[data-pager=prev]");
  const next = root.querySelector("[data-pager=next]");
  const pos = root.querySelector("[data-pager=pos]");
  function list() {
    return uniqueIds(typeof getIds === "function" ? getIds() : []);
  }
  function sync() {
    const ids = list();
    const current = getCurrent() == null ? "" : String(getCurrent());
    const index = ids.indexOf(current);
    const usable = ids.length > 1 && index >= 0;
    prev.disabled = !usable || index <= 0;
    next.disabled = !usable || index >= ids.length - 1;
    if (pos) pos.textContent = index >= 0 && ids.length ? `${index + 1} / ${ids.length}` : "";
  }
  function step(delta) {
    const ids = list();
    const index = ids.indexOf(getCurrent() == null ? "" : String(getCurrent()));
    const nextIndex = index + delta;
    if (index < 0 || nextIndex < 0 || nextIndex >= ids.length) return;
    go(ids[nextIndex]);
  }
  // preventDefault + stopPropagation: deep-link <a> в шапке не должен забирать клик
  // (всплытие и переход по старому href, из‑за которого карточка «отскакивает»).
  function onPagerClick(delta) {
    return (event) => {
      event.preventDefault();
      event.stopPropagation();
      step(delta);
    };
  }
  prev.addEventListener("click", onPagerClick(-1));
  next.addEventListener("click", onPagerClick(1));
  if (dialog) {
    dialog.addEventListener("keydown", (event) => {
      if (!dialog.open) return;
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      const tag = (event.target && event.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (event.target && event.target.isContentEditable)) return;
      event.preventDefault();
      step(event.key === "ArrowLeft" ? -1 : 1);
    });
  }
  return { sync, step };
}

/** Query-параметры адресных ссылок: груз, диалог, рейс (id рейса = cargo_id плана). */
const ENTITY_PARAMS = ["cargo", "dialog", "trip"];

/** Разбор `?cargo=` / `?dialog=` / `?trip=` из search или URLSearchParams. Первый найденный ключ. */
function parseEntityLink(search) {
  const params =
    search instanceof URLSearchParams
      ? search
      : new URLSearchParams(String(search || "").replace(/^\?/, ""));
  for (const kind of ENTITY_PARAMS) {
    const raw = params.get(kind);
    if (raw == null) continue;
    const id = String(raw).trim();
    if (id) return { kind, id };
  }
  return null;
}

/** Относительный href с одним entity-параметром; path по умолчанию — текущий pathname. */
function entityHref(kind, id, path) {
  const base = path == null ? (typeof location !== "undefined" ? location.pathname : "/") : path;
  const params = new URLSearchParams();
  params.set(kind, id);
  return `${base}?${params.toString()}`;
}

/** Текущая entity-ссылка из location.search (или null). */
function currentEntityLink() {
  if (typeof location === "undefined") return null;
  return parseEntityLink(location.search);
}

/**
 * Пишет `?kind=id` в адресную строку, остальные query сбрасывает.
 * replace: true — replaceState (закрытие / та же сущность), иначе pushState при смене.
 */
function setEntityLink(kind, id, { replace = false } = {}) {
  if (typeof history === "undefined" || typeof location === "undefined") return;
  const next = entityHref(kind, id);
  const same = location.pathname + location.search === next;
  if (same && !replace) return;
  const state = { entity: { kind, id } };
  if (replace || same) history.replaceState(state, "", next);
  else history.pushState(state, "", next);
}

/** Убирает entity-параметры из URL, оставляя path. */
function clearEntityLink({ replace = true } = {}) {
  if (typeof history === "undefined" || typeof location === "undefined") return;
  if (!parseEntityLink(location.search)) return;
  const next = location.pathname;
  if (replace) history.replaceState({}, "", next);
  else history.pushState({}, "", next);
}

/** Клик по своей же странице без модификаторов — SPA-открытие; иначе браузер сам. */
function samePageEntityClick(event) {
  return !(
    event.defaultPrevented ||
    event.button !== 0 ||
    event.metaKey ||
    event.ctrlKey ||
    event.shiftKey ||
    event.altKey
  );
}

/** opts: function getIds (pager) или { kind, syncUrl, getIds }. */
function normalizeEntityOpen(opts) {
  if (typeof opts === "function") return { getIds: opts };
  if (opts && typeof opts === "object") return opts;
  return {};
}
