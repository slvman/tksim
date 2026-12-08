const form = document.querySelector("#company-form");
const homeSelect = form.querySelector("[data-key='home']");
const { KIND_LABEL, number, numberAt, plural, textAt } = SettingsKit;

const match = location.pathname.match(/^\/company\/(.+)\/settings\/?$/);
let companyId = match ? decodeURIComponent(match[1]) : "";
let navBuilt = false;

/** Части через « · »; часть-массив — [до, жирное, после]. */
function setSum(id, parts) {
  const node = document.querySelector(id);
  node.replaceChildren();
  parts.filter(Boolean).forEach((part, index) => {
    if (index) node.append(" · ");
    if (Array.isArray(part)) {
      const [before, strong, after] = part;
      const bold = document.createElement("b");
      bold.textContent = strong;
      node.append(before || "", bold, after || "");
    } else {
      node.append(part);
    }
  });
}

function range(low, high, unit) {
  if (low == null || high == null) return null;
  return `${low === high ? number(low) : `${number(low)}–${number(high)}`} ${unit}`;
}

function summarizeCompany() {
  const fixed = numberAt(form, "fixed_cost_rub_per_month");
  setSum("#sum-company", [
    textAt(form, "home") ? ["дом — ", textAt(form, "home")] : null,
    fixed != null ? ["≈ ", `${number(Math.round(fixed / 30), 0)} ₽`, " в день при 30 днях"] : null,
  ]);
}

function summarizeFleet() {
  const trucks = numberAt(form, "fleet_size");
  const cost = numberAt(form, "cost_rub_per_km");
  const empty = numberAt(form, "empty_cost_rub_per_km");
  const lift = numberAt(form, "second_leg_profit_lift_pct");
  const trips = numberAt(form, "max_open_trips");
  const isCarrier = !form.querySelector("[data-key='fleet_size']").disabled;
  const sample = 10_000;
  const extra = lift == null ? null : Math.round((sample * lift) / 100);
  setSum("#sum-fleet", [
    isCarrier && trucks != null ? ["", String(trucks), ` ${plural(trucks, "машина", "машины", "машин")} в парке`] : null,
    isCarrier && cost != null ? ["гружёный ", `${number(cost)} ₽/км`] : null,
    isCarrier && empty != null ? ["порожний ", `${number(empty)} ₽/км`] : null,
    isCarrier && lift != null && extra != null && lift > 0
      ? ["второе плечо +", `${number(lift)} %`, ` — к ${number(sample)} ₽ прибыли без него ещё ${number(extra)} ₽`]
      : null,
    trips != null ? ["до ", String(trips), " незавершённых рейсов на машину"] : null,
  ]);
  const hint = document.querySelector("#second-leg-hint");
  if (hint && isCarrier && lift != null && extra != null) {
    const base =
      `Дополнительное ограничение, по умолчанию 0. Второе плечо и так берётся, только если оно не хуже ` +
      `альтернатив — остаться ждать другой груз в городе выгрузки первого плеча или уехать оттуда порожняком: ` +
      `его ставка с поправкой на ценность города покрывает его себестоимость. `;
    hint.textContent =
      lift > 0
        ? base +
          `Сейчас сверх этого нужна прибавка: прибыль круга ≥ прибыль без плеча × (1 + ${number(lift)} / 100). ` +
          `К ${number(sample)} ₽ без плеча это ещё ${number(extra)} ₽ сверх себестоимости плеча.`
        : base + `Сейчас 0: дополнительной прибавки нет.`;
  }
}

function summarizeMargin() {
  const margin = numberAt(form, "margin_pct");
  const floor = numberAt(form, "margin_floor_pct");
  const lift = numberAt(form, "margin_lift_max_pct");
  const cut = numberAt(form, "margin_cut_points");
  const after = numberAt(form, "margin_cut_after_min");
  const start = margin == null || floor == null ? null : Math.max(margin, floor);
  setSum("#sum-margin", [
    start != null ? ["старт ", range(start, Math.max(start, margin + (lift || 0)), "%")] : null,
    cut != null && after != null ? ["после «низкой ставки» ", `−${number(cut)} п.п.`, ` через ${number(after)} мин`] : null,
    floor != null ? ["не ниже ", `${number(floor)} %`] : null,
  ]);
  drawMarginScale(margin, floor, lift);
}

function drawMarginScale(margin, floor, lift) {
  const scale = document.querySelector("#margin-scale");
  const ticks = scale.querySelector(".margin-ticks");
  const parts = {
    floor: scale.querySelector(".margin-floor"),
    lift: scale.querySelector(".margin-lift"),
    start: scale.querySelector(".margin-start"),
  };
  if (margin == null || floor == null || lift == null) {
    scale.hidden = true;
    return;
  }
  scale.hidden = false;
  const start = Math.max(margin, floor);
  const top = Math.max(start + lift, floor, 10);
  const max = Math.ceil((top * 1.15) / 10) * 10;
  const at = (value) => `${(Math.min(value, max) / max) * 100}%`;
  parts.floor.style.left = "0";
  parts.floor.style.width = at(floor);
  parts.lift.style.left = at(start);
  parts.lift.style.width = `${(lift / max) * 100}%`;
  parts.start.style.left = at(start);
  const marks = [0, floor, start, start + lift, max];
  const shown = [];
  for (const value of marks) {
    if (shown.some((item) => Math.abs(item - value) < max * 0.09)) continue;
    shown.push(value);
  }
  ticks.replaceChildren(
    ...shown.map((value) => {
      const tick = document.createElement("span");
      tick.style.left = at(value);
      tick.textContent = value === max ? `${number(value)} %` : number(value);
      if (value === 0) tick.style.transform = "none";
      if (value === max) tick.style.transform = "translateX(-100%)";
      return tick;
    }),
  );
}

function summarizePoll() {
  const fanout = numberAt(form, "fanout_local");
  const collect = numberAt(form, "forwarder_collect_min");
  const wait = numberAt(form, "forwarder_deal_wait_min");
  setSum("#sum-poll", [
    fanout != null ? ["очередь до ", `${fanout} ТК`] : null,
    collect != null ? ["ответ ждём ", `${collect} мин`] : null,
    wait != null ? ["подтверждение — ", `${wait} мин`] : null,
  ]);
}

function summarizeThreshold() {
  const home = numberAt(form, "home_direction_margin");
  const idle = numberAt(form, "idle_margin_discount");
  const chain = numberAt(form, "chain_surcharge");
  const round = numberAt(form, "round_trip_margin_pct");
  const dayMin = numberAt(form, "route_day_min");
  const step = numberAt(form, "concession_step");
  const refresh = numberAt(form, "rate_refresh_hours");
  setSum("#sum-threshold", [
    home != null ? ["домой ", `${number(home)} п.`] : null,
    idle != null ? ["простой ", `${number(idle)} п.`] : null,
    chain != null ? ["не домой ", `${number(chain)} п.`] : null,
    round != null ? ["круг ", `${number(round)} %`] : null,
    dayMin != null && dayMin > 0 ? ["круг на машино-день ", `${number(dayMin)} ₽`] : null,
    step != null ? ["уступка ", `${number(step)} п.`] : null,
    refresh != null ? ["опрос ", `${number(refresh)} ч`] : null,
  ]);
}

function summarizeExit() {
  const share = numberAt(form, "position_value_share_pct");
  const wait = numberAt(form, "wait_day_cost");
  setSum("#sum-exit", [
    share == null
      ? null
      : share > 0
        ? ["в ставку плеча — ", `${number(share)} %`, " разницы ценности городов"]
        : "поправки нет",
    share != null && share > 0 && wait != null && wait > 0 ? ["сутки ожидания ", `${number(wait)} ₽`] : null,
  ]);
}

function summarizeOwn() {
  const hold = form.querySelector("[data-key='hold_for_own_cargo']").value === "true";
  setSum("#sum-own", [hold ? "машина ждёт свой груз в городе" : "машина уходит под чужой груз"]);
}

function summarizeAnswer() {
  const low = numberAt(form, "carrier_offer_window_min");
  const high = numberAt(form, "carrier_offer_window_max");
  const stall = numberAt(form, "carrier_stall_max_min");
  setSum("#sum-answer", [
    low != null && high != null && low > high ? "окно ожидания: «от» больше «до»" : null,
    low != null && high != null && low <= high ? ["окно ожидания ", range(low, high, "мин")] : null,
    stall != null ? ["пауза ради выгодного до ", `${stall} мин`] : null,
    numberAt(form, "rival_edge_rub") > 0
      ? ["ждать, если выгоднее на ", `${number(numberAt(form, "rival_edge_rub"))} ₽`]
      : null,
    numberAt(form, "reply_reserve_min") > 0
      ? ["запас до конца дня ", `${number(numberAt(form, "reply_reserve_min"))} мин`]
      : null,
  ]);
}

function summarizeRating() {
  const penalty = numberAt(form, "cancel_rating_penalty");
  const increment = numberAt(form, "delivery_rating_increment");
  setSum("#sum-rating", [
    penalty != null ? ["отмена контрагента — ", `−${number(penalty)} «готов»`, " в его рейтинге у этой компании"] : null,
    increment != null ? ["доставка — ", `+${number(increment)}`, " к его рейтингу"] : null,
  ]);
}

function summarizeSearch() {
  const asks = numberAt(form, "return_ask_limit");
  const empty = numberAt(form, "search_empty_km");
  const pace = numberAt(form, "deal_pace_days");
  setSum("#sum-search", [
    asks != null ? ["обратный груз — ", `${asks} вопр.`] : null,
    empty != null && empty > 0 ? ["подгон своего поиска до ", `${empty} км`] : null,
    pace != null && pace > 0 ? ["темп сделок за ", `${number(pace)} сут.`] : null,
  ]);
}

function summarize() {
  summarizeCompany();
  summarizeFleet();
  summarizeThreshold();
  summarizeExit();
  summarizeOwn();
  summarizeMargin();
  summarizePoll();
  summarizeAnswer();
  summarizeSearch();
  summarizeRating();
}

function pendingNote(data) {
  const pending = data.fleet_pending || [];
  return pending.length ? `До сброса ещё в рейсе: ${pending.join(", ")}` : "";
}

const copyBox = document.querySelector("#copy-settings");
const copySource = document.querySelector("#copy-source");
const copyButton = document.querySelector("#copy-apply");
let copyBusy = false;

const COPY_TEXT = {
  carrier: {
    label: "Скопировать настройки с другой ТК",
    placeholder: "Выберите ТК",
    hint:
      "В текущую ТК записываются настройки выбранной, включая порог и остальные параметры ТК. " +
      "Имя, машины и история остаются своими. Источник не меняется.",
  },
  forwarder: {
    label: "Скопировать настройки с другого экспедитора",
    placeholder: "Выберите экспедитора",
    hint:
      "В текущего экспедитора записываются настройки выбранного. " +
      "Имя и история остаются своими. Источник не меняется.",
  },
};

function fillCopySources(companies, currentId, kind) {
  const text = COPY_TEXT[kind];
  const peers = text
    ? (companies || []).filter((company) => company.kind === kind && company.id !== currentId)
    : [];
  if (!text) {
    copyBox.hidden = true;
    return;
  }
  copyBox.querySelector("label").textContent = text.label;
  copyBox.querySelector(".field-hint").textContent = text.hint;
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = text.placeholder;
  copySource.replaceChildren(
    placeholder,
    ...peers.map((company) => {
      const option = document.createElement("option");
      option.value = company.id;
      option.textContent = company.name;
      return option;
    }),
  );
  copySource.value = "";
  copyButton.disabled = true;
  copyBox.hidden = peers.length === 0;
}

copySource.addEventListener("change", () => {
  copyButton.disabled = copyBusy || !copySource.value;
});

const page = SettingsKit.create({
  form,
  onChange: summarize,
  onFill: show,
  onSaved(saved) {
    const note = pendingNote(saved);
    return note ? `Сохранено. ${note}` : null;
  },
});

function fillCities(cities, selected) {
  homeSelect.replaceChildren(
    ...cities.map((city) => {
      const option = document.createElement("option");
      option.value = city.code;
      option.textContent = city.name;
      return option;
    }),
  );
  if (selected) homeSelect.value = selected;
}

function applyKind(kind) {
  const isCarrier = kind === "carrier";
  for (const input of form.querySelectorAll("[data-carrier]")) {
    input.disabled = !isCarrier;
    input.closest(".field").hidden = !isCarrier;
  }
  // Разделы другой роли не показываем: поля остаются в форме, чтобы сохранение
  // по-прежнему отдавало полный payload API (числа хранятся у компании).
  for (const card of form.querySelectorAll(".set-card[data-for]")) {
    card.hidden = card.dataset.for !== kind;
  }
}

function show(data) {
  companyId = data.id;
  document.title = `tksim · ${data.name}`;
  document.querySelector("#company-title").textContent = data.name;
  const own = (data.companies || []).find((company) => company.id === data.id);
  const swatch = document.querySelector("#company-swatch");
  swatch.hidden = !own || !own.color;
  if (own && own.color) swatch.style.background = own.color;
  const kind = document.querySelector("#company-kind");
  kind.textContent = KIND_LABEL[data.kind] || data.kind;
  kind.hidden = false;
  const open = document.querySelector("#company-open");
  open.href = `/company/${encodeURIComponent(data.id)}`;
  open.hidden = false;
  fillCities(data.cities || [], data.home);
  applyKind(data.kind);
  if (data.kind === "carrier") {
    for (const link of document.querySelectorAll("a[data-algorithm-link]")) {
      link.href = `/company/${encodeURIComponent(data.id)}/algorithm`;
    }
  }
  if (!navBuilt) {
    page.buildNav(data.id, data.companies || []);
    navBuilt = true;
  }
  fillCopySources(data.companies || [], data.id, data.kind);
}

copyButton.addEventListener("click", async () => {
  const sourceId = copySource.value;
  if (!sourceId || !companyId || copyBusy) return;
  const sourceName = copySource.selectedOptions[0]?.textContent || sourceId;
  copyBusy = true;
  copyButton.disabled = true;
  try {
    let response;
    try {
      response = await fetch(`/api/companies/${encodeURIComponent(companyId)}/settings/copy`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: sourceId }),
      });
    } catch {
      page.setMessage("Сервер недоступен", "err");
      return;
    }
    if (!response.ok) {
      let detail = "Не скопировалось";
      try {
        const body = await response.json();
        if (typeof body.detail === "string") detail = body.detail;
      } catch {
        /* текст ошибки остаётся общим */
      }
      page.setMessage(detail, "err");
      return;
    }
    const saved = await response.json();
    show(saved);
    page.fill(saved);
    page.setMessage(`Скопированы настройки «${sourceName}».`, "ok");
  } finally {
    copyBusy = false;
    copyButton.disabled = !copySource.value;
  }
});

async function load(id) {
  page.setSaveUrl(`/api/companies/${encodeURIComponent(id)}/settings`);
  const token = page.beginRead();
  const [settings, defaults] = await Promise.all([
    fetch(`/api/companies/${encodeURIComponent(id)}/settings`).catch(() => null),
    fetch(`/api/companies/${encodeURIComponent(id)}/settings/defaults`).catch(() => null),
  ]);
  // Значения scenario.toml не зависят от гонки с обновлением модели.
  if (defaults && defaults.ok) page.setDefaults(await defaults.json());
  if (!page.isCurrent(token)) return;
  if (!settings || !settings.ok) {
    page.setMessage(settings ? "Компания не найдена" : "Сервер недоступен", "err");
    return;
  }
  const data = await settings.json();
  if (!page.isCurrent(token)) return;
  page.fill(data);
  if (!page.isCurrent(token)) return;
  const note = pendingNote(data);
  if (note) page.setMessage(note, "info");
}

async function openFirst() {
  const response = await fetch("/api/companies").catch(() => null);
  if (!response || !response.ok) {
    page.setMessage("Не удалось прочитать компании", "err");
    return;
  }
  const companies = await response.json();
  if (!companies.length) {
    page.setMessage("Нет компаний", "err");
    return;
  }
  location.replace(`/company/${encodeURIComponent(companies[0].id)}/settings`);
}

if (!companyId) openFirst();
else load(companyId);
