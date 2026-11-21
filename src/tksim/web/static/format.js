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
  position_rub: "поправка за положение машины, ₽ (оценка, не деньги)",
  route_day_rub: "маршрут круга: результат на машино-день, ₽",
  route_days: "маршрут круга: машино-дни",
  route_empty_pct: "маршрут круга: доля порожнего пробега, %",
  decision_rub: "оценка решения: ставка + поправка, ₽",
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
  sender: "от",
  recipient: "кому",
  reply: "ответ",
  reply_kind: "вид ответа",
  reply_at: "время ответа",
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

/** Положительный номер реплики: «3» → 3; «0» / «3x» / пусто → null. */
function parseReplyNo(raw) {
  if (raw == null) return null;
  const text = String(raw).trim();
  if (!/^\d+$/.test(text)) return null;
  const n = Number.parseInt(text, 10);
  return n >= 1 ? n : null;
}

/** Номер реплики из query `reply=` или hash `#reply-N`. */
function replyFromParams(params, hash) {
  const fromQuery = parseReplyNo(params instanceof URLSearchParams ? params.get("reply") : null);
  if (fromQuery != null) return fromQuery;
  const match = String(hash || "").match(/^#reply-(\d+)$/i);
  return match ? parseReplyNo(match[1]) : null;
}

/** Разбор `?cargo=` / `?dialog=` / `?trip=` из search или URLSearchParams. Первый найденный ключ.
 *  Для диалога опционально `reply` (query или hash `#reply-N`) — номер реплики с 1. */
function parseEntityLink(search, hash) {
  const params =
    search instanceof URLSearchParams
      ? search
      : new URLSearchParams(String(search || "").replace(/^\?/, ""));
  for (const kind of ENTITY_PARAMS) {
    const raw = params.get(kind);
    if (raw == null) continue;
    const id = String(raw).trim();
    if (!id) continue;
    const link = { kind, id };
    if (kind === "dialog") {
      const reply = replyFromParams(params, hash);
      if (reply != null) link.reply = reply;
    }
    return link;
  }
  return null;
}

/** Относительный href с entity-параметром; path по умолчанию — текущий pathname.
 *  Для диалога четвёртый аргумент — номер реплики (`&reply=N`). */
function entityHref(kind, id, path, reply) {
  const base = path == null ? (typeof location !== "undefined" ? location.pathname : "/") : path;
  const params = new URLSearchParams();
  params.set(kind, id);
  if (kind === "dialog") {
    const n = parseReplyNo(reply);
    if (n != null) params.set("reply", String(n));
  }
  return `${base}?${params.toString()}`;
}

/** Текущая entity-ссылка из location.search (+ hash `#reply-N` для диалога) или null. */
function currentEntityLink() {
  if (typeof location === "undefined") return null;
  return parseEntityLink(location.search, location.hash);
}

/**
 * Пишет `?kind=id` в адресную строку, остальные query сбрасывает.
 * replace: true — replaceState (закрытие / та же сущность), иначе pushState при смене.
 * reply — только для dialog: `&reply=N`.
 */
function setEntityLink(kind, id, { replace = false, reply = null } = {}) {
  if (typeof history === "undefined" || typeof location === "undefined") return;
  const next = entityHref(kind, id, null, reply);
  const same = location.pathname + location.search === next && !location.hash;
  if (same && !replace) return;
  const state = { entity: { kind, id, reply: reply == null ? undefined : reply } };
  if (replace || same) history.replaceState(state, "", next);
  else history.pushState(state, "", next);
}

/** Порядковый номер реплики в окне диалога: 1..n по хронологии массива сообщений. */
function dialogReplyNo(index) {
  return index + 1;
}

/** Прокрутка и подсветка реплики `#reply-N` / `[data-reply]` в ленте чата. */
function focusChatReply(list, reply, { once = false } = {}) {
  if (!list) return false;
  const n = parseReplyNo(reply);
  if (n == null) return false;
  const item = list.querySelector(`[data-reply="${n}"]`);
  if (!item) return false;
  for (const el of list.querySelectorAll(".bubble.is-target")) el.classList.remove("is-target");
  item.classList.add("is-target");
  const dialog = list.closest?.("dialog");
  const key = `${list.dataset.id}:${n}`;
  if ((!dialog || dialog.open) && (!once || list.dataset.replyTarget !== key) && typeof item.scrollIntoView === "function") {
    item.scrollIntoView({ block: "nearest", behavior: "smooth" });
    list.dataset.replyTarget = key;
  }
  return true;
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

/* ---------- Деньги со знаком и маржа ---------- */

/** «+12 000» / «−9 487»: знак всегда, без «₽» — рубли подписаны рядом. */
function signedMoney(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const n = Math.round(Number(value));
  if (n === 0) return "0";
  return `${n > 0 ? "+" : "−"}${money(Math.abs(n))}`;
}

/** «5,2 %», всегда один знак: 5,04 % — «5,0 %», а не «5 %», что читалось бы как ровно порог круга. */
function pctOne(value) {
  if (value == null || Number.isNaN(Number(value))) return "—";
  const text = Number(value).toLocaleString("ru-RU", { maximumFractionDigits: 1, minimumFractionDigits: 1 });
  return `${text.replace(/^-/, "−")} %`;
}

function signClass(value) {
  const n = Math.round(Number(value));
  if (value == null || Number.isNaN(n) || n === 0) return "";
  return n > 0 ? "is-pos" : "is-neg";
}

/**
 * Маржа строки прибыли — как в правилах: у экспедитора от цены заказчика (его выручки),
 * у ТК от себестоимости. Нечего делить — null.
 */
function lineMarginPct(line) {
  const base = line.role === "forwarder" ? Number(line.revenue_rub) : Number(line.cost_rub);
  if (!(base > 0)) return null;
  return (100 * Number(line.profit_rub)) / base;
}

/* ---------- Карточка груза: шапка и сводка (главная и страница компании) ---------- */

/** Целые рубли больше нуля. Ноль, пусто и нечисло в шапку не попадают. */
function shownRub(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  if (!Number.isFinite(n)) return null;
  const rounded = Math.round(n);
  return rounded > 0 ? rounded : null;
}

/** День «dd.mm» или пусто. Прочерк из `day` в шапку не берём. */
function headDay(value) {
  if (!value) return "";
  const text = day(value);
  return text && text !== "—" ? text : "";
}

/** Две разные даты — «dd.mm - dd.mm», одна — как есть. */
function headSpan(from, to) {
  if (from && to && from !== to) return `${from} - ${to}`;
  return from || to || "";
}

/**
 * Даты без слов. Есть рейс — дни стоянки на погрузке.
 * Нет рейса — день появления и срок, до которого груз ещё можно погрузить.
 */
function cargoDateText(card) {
  const trip = card.trip;
  if (trip && trip.load_start) return headSpan(headDay(trip.load_start), headDay(trip.load_end));
  return headSpan(headDay(card.created_at), headDay(card.load_deadline));
}

/**
 * Ставка заказчика числом. Текущая — `price_rub`.
 * Начальная — `initial_price_rub` лестницы, не первое повышение в журнале:
 * журнал режется и может начаться с промежуточной ставки.
 * Начальная в скобках, только если отличается от текущей.
 */
function cargoRateText(card) {
  const current = shownRub(card.price_rub);
  if (current == null) return "";
  const initial = shownRub(card.initial_price_rub);
  const text = `${money(current)} ₽`;
  if (initial != null && initial !== current) return `${text} (${money(initial)} ₽)`;
  return text;
}

/**
 * Первая строка шапки: направление, даты, ставка, номер в скобках.
 * Днями, без времени и без подписей «погрузка» и «создан».
 */
function cargoHeadText(card) {
  const direction =
    card.origin && card.dest && typeof cityName === "function" ? `${cityName(card.origin)} → ${cityName(card.dest)}` : "";
  const body = [direction, cargoDateText(card), cargoRateText(card)].filter(Boolean).join(" · ");
  const end = card.id ? `(${card.id})` : "";
  if (body && end) return `${body} ${end}`;
  return body || end;
}

/** Вторая строка шапки: только кто видит груз. */
function cargoSeenText(card) {
  const names = card.visibility && card.visibility.length ? card.visibility.join(", ") : "—";
  return `Видят ${names}`;
}

function cardDealText(card) {
  const deal = card.deal;
  const parties = deal.kind === "own_fleet" ? `свой парк ${deal.carrier_id}` : `${label(deal.kind)} ${deal.customer_id} → ${deal.carrier_id}`;
  const bits = [deal.id, parties];
  if (!card.trip && deal.truck_id) bits.push(deal.truck_id);
  // Круг с суммой — отдельной строкой ниже; если её нет (второе плечо без сделки), хотя бы ссылка словами.
  if (!deal.round_trip && pairPhrase(deal)) bits.push(pairPhrase(deal));
  return bits.join(" · ");
}

function cardTripText(trip) {
  const km = `${money(trip.loaded_km)} км${trip.deadhead_km ? ` + ${money(trip.deadhead_km)} км порожний` : ""}`;
  const bits = [trip.truck_id, km, `выезд ${when(trip.depart_at)}`, `прибытие ${when(trip.arrive_dest)}`];
  // Конец рейса — конец стоянки на выгрузке, не момент приезда.
  if (trip.unload_end && trip.unload_end !== trip.arrive_dest) bits.push(`выгрузка до ${when(trip.unload_end)}`);
  return bits.join(" · ");
}

/** Сделка ведёт на карточку груза, рейс — на карточку рейса. id рейса = cargo_id. */
function cardEntityLink(kind, id, text) {
  const link = document.createElement("a");
  link.href = entityHref(kind, id);
  link.className = "linkish";
  link.textContent = text;
  link.addEventListener("click", (event) => {
    if (!samePageEntityClick(event)) return;
    event.preventDefault();
    if (kind === "trip") {
      if (typeof openTrip === "function") openTrip(id);
      return;
    }
    if (typeof openCargo === "function") openCargo(id);
  });
  return link;
}

function cardCell(tag, text, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = text;
  return node;
}

function cardTable(className, head, rows) {
  const table = document.createElement("table");
  table.className = `card-table ${className}`;
  const thead = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const [text, cls, title] of head) {
    const th = cardCell("th", text, cls);
    if (title) th.title = title;
    headRow.append(th);
  }
  thead.append(headRow);
  const body = document.createElement("tbody");
  body.append(...rows);
  table.append(thead, body);
  return table;
}

/** «порожний пробег · Краснодар → Москва · 1 350 км · 75 600 ₽». Города — если известны. */
function emptyRunLabel(km, rub, from, to) {
  const route = from && to && typeof cityName === "function" ? `${cityName(from)} → ${cityName(to)} · ` : "";
  return `порожний пробег · ${route}${money(km)} км · ${money(rub)} ₽`;
}

function carrierEmpty(line) {
  const km = Number(line && line.empty_km);
  const rub = Number(line && line.empty_cost_rub);
  if (!(km > 0) || !Number.isFinite(rub)) return null;
  return { km, rub, from: line.empty_from, to: line.empty_to };
}

/** Сутки занятости: от выезда (уже с порожним) до конца выгрузки. Нет плана или нулевой ход — null. */
function tripDays(span) {
  if (!span || !span.depart_at || !span.unload_end) return null;
  const start = Date.parse(span.depart_at);
  const end = Date.parse(span.unload_end);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return null;
  return (end - start) / 86400000;
}

/** Прибыль в сутки: целые рубли, как остальные деньги карточки. Нет длительности — прочерк. */
function rubPerDay(profit, span) {
  const days = tripDays(span);
  if (days == null || profit == null || Number.isNaN(Number(profit))) return "—";
  return signedMoney(Number(profit) / days);
}

/** Деньги сделки по сторонам: выручка, расход, порожний этого груза, прибыль, ₽/день и маржа.
 * Колонка «Расход на пор.пробег» — рубли deadhead_km этой ТК, уже внутри её расхода.
 * Нет порожнего — пусто, не ноль сверху. Подпись роли рядом с компанией не пишем.
 * «₽/день» — прибыль стороны / сутки этого рейса (выезд → конец выгрузки). span — план груза.
 */
function cardMoneyTable(lines, span) {
  const earned = lines.length > 0 && lines.every((line) => line.recognized);
  const rows = lines.map((line) => {
    const tr = document.createElement("tr");
    const costName = line.cost_kind === "carrier_rate" ? "ставка ТК" : "себестоимость";
    const empty = line.role === "carrier" ? carrierEmpty(line) : null;
    const cost = cardCell("td", money(line.cost_rub), "num");
    cost.title = empty ? `${costName}: включая ${emptyRunLabel(empty.km, empty.rub, empty.from, empty.to)}` : costName;
    const emptyCell = cardCell("td", empty ? money(empty.rub) : "—", "num");
    if (empty) emptyCell.title = emptyRunLabel(empty.km, empty.rub, empty.from, empty.to);
    const days = tripDays(span);
    const perDay = days == null ? null : Number(line.profit_rub) / days;
    tr.append(
      cardCell("td", line.company_id),
      cardCell("td", money(line.revenue_rub), "num"),
      cost,
      emptyCell,
      cardCell("td", signedMoney(line.profit_rub), `num ${signClass(line.profit_rub)}`),
      cardCell("td", rubPerDay(line.profit_rub, span), `num ${signClass(perDay)}`),
      cardCell("td", pctOne(lineMarginPct(line)), "num"),
    );
    return tr;
  });
  return cardTable("card-money", [
    [earned ? "заработано, ₽" : "", "card-mark"],
    ["Выручка", "num"],
    ["Расход", "num", "у экспедитора — ставка ТК, у ТК — себестоимость рейса"],
    ["Расход на пор.пробег", "num", "рубли порожнего пробега этого груза, уже внутри расхода ТК"],
    ["Прибыль", "num"],
    ["₽/день", "num", "прибыль / сутки от выезда до конца выгрузки"],
    ["Маржа", "num", "у экспедитора — от цены заказчика, у ТК — от себестоимости"],
  ], rows);
}

/** Нарастающий итог прибыли по строкам круга в том порядке, как они нарисованы.
 * Пустая цепочка — null, не ноль. Строки вне круга сюда не входят.
 */
function chainRunning(legs) {
  const values = [];
  let sum = 0;
  let any = false;
  for (const leg of legs || []) {
    if (leg == null || leg.profit_rub == null || leg.profit_rub === "") {
      values.push(null);
      continue;
    }
    const profit = Number(leg.profit_rub);
    if (!Number.isFinite(profit)) {
      values.push(null);
      continue;
    }
    sum += profit;
    any = true;
    values.push(sum);
  }
  return { values, total: any ? sum : null };
}

/**
 * Доход ТК с круга: оба плеча одной машины и итог. Маржа — как в правиле пары:
 * (ставки − себестоимости) / себестоимости. Порожний — своя строка под грузом,
 * чья себестоимость его уже включает; в цифре гружёного плеча этих рублей нет.
 * «Прибыль нарастающим итогом» — сумма прибылей строк с начала этой таблицы.
 */
function cardRoundTable(round, currentId) {
  const running = chainRunning(round.legs);
  const rows = round.legs.map((leg, index) => {
    const tr = document.createElement("tr");
    if (leg.kind === "empty") {
      tr.className = "card-empty";
      const name = cardCell("td", emptyRunLabel(leg.empty_km, leg.cost_rub, leg.origin, leg.dest));
      if (leg.cargo_id) name.title = `в себестоимости ${leg.cargo_id}`;
      tr.append(
        name,
        cardCell("td", "—", "num"),
        cardCell("td", `${money(leg.cost_rub)} ₽`, "num"),
        cardCell("td", signedMoney(leg.profit_rub), `num ${signClass(leg.profit_rub)}`),
        cardCell("td", signedMoney(running.values[index]), `num ${signClass(running.values[index])}`),
        cardCell("td", "—", "num"),
        cardCell("td", leg.recognized ? "заработано" : "", "card-mark"),
      );
      return tr;
    }
    const name = document.createElement("td");
    const text = `${leg.cargo_id} · ${cityName(leg.origin)} → ${cityName(leg.dest)}`;
    if (leg.cargo_id === currentId) {
      name.textContent = text;
      name.className = "card-current";
    } else {
      const link = document.createElement("a");
      link.href = entityHref("trip", leg.cargo_id);
      link.className = "linkish";
      link.textContent = text;
      link.addEventListener("click", (event) => {
        if (!samePageEntityClick(event) || typeof openTrip !== "function") return;
        event.preventDefault();
        openTrip(leg.cargo_id);
      });
      name.append(link);
    }
    tr.append(
      name,
      cardCell("td", money(leg.revenue_rub), "num"),
      cardCell("td", money(leg.cost_rub), "num"),
      cardCell("td", signedMoney(leg.profit_rub), `num ${signClass(leg.profit_rub)}`),
      cardCell("td", signedMoney(running.values[index]), `num ${signClass(running.values[index])}`),
      cardCell("td", "—", "num"),
      cardCell("td", leg.recognized ? "заработано" : "", "card-mark"),
    );
    return tr;
  });
  const total = document.createElement("tr");
  total.className = "card-total";
  const roundDays = tripDays(round);
  const roundPerDay = roundDays == null ? null : Number(round.profit_rub) / roundDays;
  total.append(
    cardCell("td", `Доход ${round.carrier_id} с круга`),
    cardCell("td", money(round.revenue_rub), "num"),
    cardCell("td", money(round.cost_rub), "num"),
    cardCell("td", signedMoney(round.profit_rub), `num ${signClass(round.profit_rub)}`),
    cardCell("td", signedMoney(running.total), `num ${signClass(running.total)}`),
    cardCell("td", rubPerDay(round.profit_rub, round), `num ${signClass(roundPerDay)}`),
    cardCell("td", `маржа ${pctOne(round.margin_pct)}`, "num"),
  );
  rows.push(total);
  return cardTable("card-round", [
    [`плечи ${round.carrier_id}, ₽`, "card-mark"],
    ["Ставка ТК", "num"],
    ["Себестоимость", "num"],
    ["Прибыль", "num"],
    ["Прибыль нарастающим итогом", "num", "прибыль строк круга с начала цепочки до этой строки"],
    ["₽/день", "num", "прибыль круга / сутки от выезда первого плеча до конца выгрузки последнего"],
    ["", "num", "маржа круга — (ставки − себестоимости) / себестоимости, как в правиле пары"],
  ], rows);
}

/** Сводка под шапкой: [подпись, содержимое]; подпись null — строка во всю ширину (опросы). */
function cargoFacts(card, polls) {
  const rows = [];
  if (polls && card.dialogs && card.dialogs.length) rows.push([null, polls]);
  if (card.ready && card.ready.length) {
    rows.push(["Готовы", card.ready.map((row) => `${row.carrier_id} · ${row.truck_id} · ${label(row.state)}`).join("; ")]);
  }
  if (card.deal) rows.push(["Сделка", cardEntityLink("cargo", card.id, cardDealText(card))]);
  if (card.trip) rows.push(["Рейс", cardEntityLink("trip", card.id, cardTripText(card.trip))]);
  if (card.deal && card.deal.money && card.deal.money.length) rows.push(["Деньги", cardMoneyTable(card.deal.money, card.trip)]);
  if (card.deal && card.deal.round_trip) rows.push(["Круг", cardRoundTable(card.deal.round_trip, card.id)]);
  return rows;
}

function renderCargoFacts(list, card, polls) {
  list.replaceChildren();
  for (const [term, content] of cargoFacts(card, polls)) {
    const value = document.createElement("dd");
    if (typeof content === "string") value.textContent = content;
    else value.append(content);
    if (term == null) {
      value.className = "is-wide";
      list.append(value);
      continue;
    }
    list.append(cardCell("dt", term), value);
  }
}

/** Серая строка даты в журнале карточки. На событиях остаётся только время. */
function journalDateItem(date) {
  const item = document.createElement("li");
  item.className = "journal-date";
  item.textContent = date;
  return item;
}

/**
 * Журнал карточки: серая дата, когда день меняется (и перед первым днём).
 * grouped — группы раундов, если есть groupRounds. Дата внутри раунда не прячется
 * за сменой дня снаружи: после многодневного раунда дата повторяется снаружи.
 */
function journalPieces(events, grouped) {
  const source = grouped && typeof groupRounds === "function" ? groupRounds(events) : events.map((row) => ({ row }));
  const pieces = [];
  let prev = "";
  for (const entry of source) {
    if (entry.row) {
      const date = entry.row.card_date || "";
      if (date && date !== prev) {
        pieces.push({ kind: "date", text: date });
        prev = date;
      }
      pieces.push({ kind: "row", row: entry.row });
      continue;
    }
    const first = (entry.rows[0] && entry.rows[0].card_date) || "";
    if (first && first !== prev) {
      pieces.push({ kind: "date", text: first });
      prev = first;
    }
    let innerPrev = first;
    const inner = [];
    for (const row of entry.rows) {
      const date = row.card_date || "";
      if (date && date !== innerPrev) {
        inner.push({ kind: "date", text: date });
        innerPrev = date;
      }
      inner.push({ kind: "row", row });
    }
    pieces.push({ kind: "round", round: entry.round, rows: entry.rows, inner });
    // Внутренняя дата скрыта в свёрнутом раунде и не заменяет внешний разделитель.
    if (innerPrev !== first) prev = "";
  }
  return pieces;
}
