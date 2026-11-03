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
  return `${pick("day")}.${pick("month")} ${pick("hour")}:${pick("minute")}`;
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
  prev.addEventListener("click", () => step(-1));
  next.addEventListener("click", () => step(1));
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
