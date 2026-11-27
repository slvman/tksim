/* Страница «Маржа»: контролы, ставки во времени, разложение порога, ход торга, ценность городов,
 * карта направлений, круг с оценкой маршрута на машино-день.
 * Порог ТК везде — с поправкой на ценность города, как в прогоне: ТК сравнивает ставку + поправку с порогом
 * машины и называет порог − поправку. Поправка — оценка, не деньги: прибыль сторон считается без неё.
 * Формулы — margin-model.js (зеркало rules.py). Данные — /api/margin-model или window.__MARGIN_DATA__. */
"use strict";

(function () {
  const M = window.MarginModel;
  const SVG = "http://www.w3.org/2000/svg";
  const NB = " ";
  const C = {
    price: "#3987e5",
    forwarder: "#d95926",
    carrier: "#199e70",
    cost: "#8796a5",
    costDark: "#4f5d6b",
    grid: "#2a3644",
    axis: "#3a4a5a",
    surface: "#1a242f",
    text: "#e7eef4",
    muted: "#8ea0b3",
    amber: "#f0b429",
  };
  /* Последовательная шкала карты направлений: синий, от тёмного (мало) к светлому (много). */
  const RAMP = ["#184f95", "#1c5cab", "#2a78d6", "#5598e7", "#86b6ef", "#b7d3f6"];
  const RAMP_INK = ["#ffffff", "#ffffff", "#ffffff", "#ffffff", "#0b0b0b", "#0b0b0b"];

  const SERIES = [
    { key: "price", name: "Цена заказчика (лестница)", short: "Цена", color: C.price, channels: ["forwarder", "own"] },
    { key: "ceiling", name: "Потолок экспедитора = цена × (1 − пол маржи)", short: "Потолок эксп.", color: C.forwarder, channels: ["forwarder"] },
    { key: "round", name: "Ставка раунда = цена × (1 − маржа)", short: "Ставка раунда", color: C.forwarder, dash: "6 4", channels: ["forwarder"] },
    { key: "threshold", name: "Порог ТК = порог машины − поправка на ценность города (встречная экспедитору)", short: "Порог ТК", color: C.carrier, channels: ["forwarder", "own"] },
    { key: "base", name: "Порог машины = себестоимость × (1 + маржа машины), без поправки", short: "Без поправки", color: C.carrier, dash: "2 3", channels: ["forwarder", "own"], shiftOnly: true },
    { key: "instant", name: "«Готов» сразу = порог машины + 5 п. п. − поправка", short: "«Готов» сразу", color: C.carrier, dash: "6 4", channels: ["forwarder"] },
    { key: "cost", name: "Себестоимость рейса", short: "Себестоимость", color: C.cost, channels: ["forwarder", "own"] },
  ];

  const state = {
    data: null,
    lanes: new Map(),
    hidden: new Set(),
    sim: null,
    controls: null,
    hoverIndex: null,
    roundRate: new Map(),
    roundPickup: null,
  };

  const $ = (selector) => document.querySelector(selector);

  /* ---------- форматирование ---------- */

  function num(value, digits = 1) {
    return Number(value).toLocaleString("ru-RU", { maximumFractionDigits: digits, minimumFractionDigits: 0 });
  }
  function rub(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    const n = Math.round(Number(value));
    return (n < 0 ? "−" : "") + Math.abs(n).toLocaleString("ru-RU") + NB + "₽";
  }
  function signedRub(value) {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return (Number(value) > 0 ? "+" : "") + rub(value);
  }
  function pct(value, digits = 1) {
    if (value == null || !Number.isFinite(value)) return "—";
    return (value < 0 ? "−" : "") + num(Math.abs(value), digits) + NB + "%";
  }
  function pts(value) {
    return num(value, 2) + NB + "п." + NB + "п.";
  }
  function signed(value, digits = 2) {
    const text = num(Math.abs(value), digits);
    if (Math.abs(value) < 1e-9) return "0";
    return (value < 0 ? "−" : "+") + text;
  }
  function duration(hours) {
    if (hours < 1e-9) return "сразу";
    const total = Math.round(hours * 60);
    const h = Math.floor(total / 60);
    const m = total % 60;
    if (!h) return `${m}${NB}мин`;
    return m ? `${h}${NB}ч ${m}${NB}мин` : `${h}${NB}ч`;
  }
  function compactRub(value) {
    if (Math.abs(value) >= 10000) return `${num(value / 1000, 1)}${NB}тыс.`;
    return num(value, 0);
  }
  function hhmm(minutes) {
    const h = Math.floor(minutes / 60);
    const m = minutes % 60;
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
  }
  function baseDate() {
    const iso = state.data.clock.now || state.data.clock.start;
    const [y, mo, d] = iso.slice(0, 10).split("-").map(Number);
    return { y, mo, d };
  }
  function dayLabel(dayIndex) {
    const { y, mo, d } = baseDate();
    const date = new Date(Date.UTC(y, mo - 1, d + dayIndex));
    return `${String(date.getUTCDate()).padStart(2, "0")}.${String(date.getUTCMonth() + 1).padStart(2, "0")}`;
  }
  function daysInMonth(dayIndex) {
    const { y, mo, d } = baseDate();
    const date = new Date(Date.UTC(y, mo - 1, d + dayIndex));
    return new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).getUTCDate();
  }
  function wall(sim, t, dayEnd = false) {
    const { day, minutes } = sim.clock.wall(t, dayEnd);
    return `${dayLabel(day)} ${hhmm(minutes)}`;
  }
  function parseHHMM(text) {
    const [h, m] = text.split(":").map(Number);
    return h * 60 + m;
  }

  /* ---------- DOM ---------- */

  function svg(tag, attrs = {}, text) {
    const node = document.createElementNS(SVG, tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value != null) node.setAttribute(key, String(value));
    }
    if (text != null) node.textContent = text;
    return node;
  }
  function html(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value == null) continue;
      if (key === "className") node.className = value;
      else if (key === "style") Object.assign(node.style, value);
      else node.setAttribute(key, String(value));
    }
    for (const child of children) {
      if (child == null) continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    return node;
  }
  function option(value, text, selected) {
    const node = html("option", { value }, text);
    if (selected) node.selected = true;
    return node;
  }

  const tooltip = {
    node: null,
    show(x, y, build) {
      const node = this.node;
      node.replaceChildren();
      build(node);
      node.hidden = false;
      const rect = node.getBoundingClientRect();
      const left = x + 16 + rect.width > window.innerWidth ? x - 16 - rect.width : x + 16;
      const top = Math.min(Math.max(8, y - rect.height / 2), window.innerHeight - rect.height - 8);
      node.style.left = `${Math.max(8, left)}px`;
      node.style.top = `${top}px`;
    },
    hide() {
      this.node.hidden = true;
    },
  };
  function ttHead(node, text) {
    node.append(html("div", { className: "tt-head" }, text));
  }
  function ttRow(node, value, name, color, dash) {
    const key = html("span", { className: dash ? "key dash" : "key", style: { borderTopColor: color || C.muted } });
    node.append(html("div", { className: "tt-row" }, html("b", {}, value), key, html("span", {}, name)));
  }
  function ttFoot(node, text) {
    node.append(html("div", { className: "tt-foot" }, text));
  }

  /* ---------- данные и контролы ---------- */

  function company(id) {
    return state.data.companies.find((item) => item.id === id);
  }
  function city(code) {
    return state.data.cities.find((item) => item.code === code);
  }
  function cityName(code) {
    const found = city(code);
    return found ? found.name : code;
  }
  function laneOf(origin, dest) {
    return state.lanes.get(`${origin}>${dest}`) || null;
  }
  function kmBetween(origin, dest) {
    if (origin === dest) return 0;
    const lane = laneOf(origin, dest);
    return lane ? lane.km : 0;
  }
  function liftEligible(lane) {
    const mean = state.data.mean_spread_rub_per_km;
    return lane && lane.spread_rub_per_km != null && mean != null && lane.spread_rub_per_km > mean;
  }

  function fillControls() {
    const d = state.data;
    const cities = d.cities;
    for (const id of ["#f-origin", "#f-dest", "#f-truck-city"]) $(id).replaceChildren();
    $("#f-truck-city").append(option("", "в городе погрузки"));
    for (const item of cities) {
      $("#f-origin").append(option(item.code, item.name));
      $("#f-dest").append(option(item.code, item.name));
      $("#f-truck-city").append(option(item.code, item.name));
    }
    for (const item of d.companies) {
      if (item.kind === "forwarder") $("#f-forwarder").append(option(item.id, item.name));
      if (item.kind === "carrier") $("#f-carrier").append(option(item.id, item.name));
    }
    const start = parseHHMM(d.day.start);
    const end = parseHHMM(d.day.end);
    for (let minute = start; minute < end; minute += 15) {
      $("#f-appear").append(option(String(minute), hhmm(minute), minute === start + 60));
    }
    for (const item of $("#f-step").options) {
      const rolled = Number(item.value);
      const share = rolled === 0 ? " (10 % грузов)" : rolled === d.ladder.fixed_step_pct ? " (30 % грузов)" : "";
      item.textContent = `${num(ladderInput({ stepPct: rolled }).stepPct, 2)} %${share}`;
    }
    $("#margin-source").textContent = d.rates_label;
  }

  function applyQuery() {
    const params = new URLSearchParams(window.location.search);
    const set = (id, key) => {
      const value = params.get(key);
      if (value == null) return;
      const node = $(id);
      if (node.tagName === "SELECT" && ![...node.options].some((item) => item.value === value)) return;
      node.value = value;
    };
    $("#f-origin").value = "kzn";
    $("#f-dest").value = "msk";
    set("#f-origin", "from");
    set("#f-dest", "to");
    set("#f-channel", "channel");
    set("#f-forwarder", "forwarder");
    set("#f-carrier", "carrier");
    set("#f-truck-city", "truck");
    set("#f-idle", "idle");
    set("#f-away", "away");
    set("#f-step", "step");
    set("#f-appear", "appear");
    set("#f-lift", "lift");
    if ($("#f-origin").value === $("#f-dest").value) $("#f-dest").value = state.data.cities.find((item) => item.code !== $("#f-origin").value).code;
    resetTuning();
    set("#f-board", "board");
  }

  function writeQuery(c) {
    const params = new URLSearchParams({
      from: c.origin,
      to: c.dest,
      channel: c.channel,
      forwarder: c.forwarderId,
      carrier: c.carrierId,
      step: String(c.stepPct),
      appear: String(c.appearMin),
      idle: String(c.idle0),
      away: String(c.away),
      board: String(c.boardMinutes),
    });
    if ($("#f-truck-city").value) params.set("truck", $("#f-truck-city").value);
    if (c.lift) params.set("lift", String(c.lift));
    if (window.__MARGIN_DATA__ || !window.location.protocol.startsWith("http")) return;
    try {
      window.history.replaceState(null, "", `${window.location.pathname}?${params}`);
    } catch (error) {
      /* Адрес — удобство, не состояние: без него страница работает так же. */
    }
  }

  function resetTuning() {
    const tuning = company($("#f-carrier").value).tuning;
    $("#t-home").value = tuning.home_direction_margin;
    $("#t-idle").value = tuning.idle_margin_discount;
    $("#t-chain").value = tuning.chain_surcharge;
    $("#t-round").value = tuning.round_trip_margin_pct;
    $("#t-concession").value = tuning.concession_step;
    const params = company($("#f-carrier").value).params || {};
    $("#t-share").value = params.position_value_share_pct ?? 0;
    $("#t-day").value = params.route_day_min ?? 0;
    $("#t-wait").value = params.route_day_wait_hours ?? 0;
    /* Окно вариантов в прогоне случайное: carrier_offer_window_min..max этой ТК. По умолчанию — середина. */
    const policy = company($("#f-carrier").value).policy;
    $("#f-board").value = Math.round((policy.carrier_offer_window_min + policy.carrier_offer_window_max) / 2);
  }

  function finite(value, fallback) {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
  }

  function readControls() {
    const origin = $("#f-origin").value;
    const live = company($("#f-carrier").value).tuning;
    const liveParams = company($("#f-carrier").value).params || {};
    return {
      origin,
      dest: $("#f-dest").value,
      channel: $("#f-channel").value,
      forwarderId: $("#f-forwarder").value,
      carrierId: $("#f-carrier").value,
      truckCity: $("#f-truck-city").value || origin,
      idle0: Math.max(0, finite($("#f-idle").value, 0)),
      away: Number($("#f-away").value),
      boardMinutes: Math.max(0, finite($("#f-board").value, 0)),
      stepPct: Number($("#f-step").value),
      appearMin: Number($("#f-appear").value),
      lift: Number($("#f-lift").value),
      tuning: {
        home_direction_margin: finite($("#t-home").value, live.home_direction_margin),
        idle_margin_discount: finite($("#t-idle").value, live.idle_margin_discount),
        chain_surcharge: finite($("#t-chain").value, live.chain_surcharge),
        round_trip_margin_pct: finite($("#t-round").value, live.round_trip_margin_pct),
        concession_step: finite($("#t-concession").value, live.concession_step),
      },
      /* Числа схемы, которыми прогон правит порог и круг поверх пяти параметров. */
      params: {
        position_value_share_pct: Math.max(0, finite($("#t-share").value, liveParams.position_value_share_pct ?? 0)),
        route_day_min: Math.max(0, finite($("#t-day").value, liveParams.route_day_min ?? 0)),
        route_day_wait_hours: Math.max(0, finite($("#t-wait").value, liveParams.route_day_wait_hours ?? 0)),
      },
    };
  }

  function ladderInput(c) {
    const ladder = state.data.ladder;
    return {
      stepPct: c.stepPct * (ladder.raise_pct / ladder.fixed_step_pct),
    };
  }

  function buildInput(c, origin, dest, extra = {}) {
    const d = state.data;
    const lane = laneOf(origin, dest);
    const carrier = company(c.carrierId);
    const policy = company(c.forwarderId).policy;
    const lift = liftEligible(lane) ? Math.min(c.lift, policy.margin_lift_max_pct) : 0;
    const startMargin = Math.max(policy.margin_floor_pct, policy.margin_pct + lift);
    const truckCity = extra.truckCity || c.truckCity;
    return {
      avg: lane.average_rub,
      km: lane.km,
      deadheadKm: kmBetween(truckCity, origin),
      costPerKm: carrier.cost_rub_per_km,
      emptyRubPerKm: carrier.empty_cost_rub_per_km,
      origin,
      dest,
      home: carrier.home,
      tuning: c.tuning,
      idle0: c.idle0,
      awayTrips: c.away,
      ...ladderInput(c),
      ceilingRub: lane.ceiling_rub,
      shift: legShift(c, truckCity, dest),
      ladderStepHours: d.cargo.ladder_step_hours,
      channel: c.channel,
      policy,
      startMargin,
      dayStartMin: parseHHMM(d.day.start),
      dayEndMin: parseHHMM(d.day.end),
      cutoffMin: d.day.dialog_cutoff_min,
      appearMin: c.appearMin,
      speedKmh: d.movement.speed_kmh,
      expireDays: d.cargo.expire_days,
      startDelta: d.ladder.start_delta,
      boardMinutes: c.boardMinutes,
      noSamples: Boolean(extra.noSamples),
    };
  }

  function directionText(origin, dest, home) {
    if (dest === home && origin !== home) return "домой";
    if (origin === home) return "из дома";
    return "мимо дома";
  }

  function failureText(sim, c) {
    const f = sim.failure;
    if (!f) return "";
    if (f.kind === "gap") return "У направления нет средней ATI: цены и лестницы нет, экспедитор не торгуется, груз снимут через 7 суток.";
    if (f.kind === "late") return `К ${wall(sim, f.t)} машина из ${cityName(c.truckCity)} уже не доедет до ${cityName(c.origin)} к снятию груза (${wall(sim, sim.horizon)}): ТК ответит «не успеть к погрузке».`;
    if (f.kind === "never") {
      if (c.channel === "own") return "Цена по лестнице не догоняет порог машины за срок груза — ТК его не возьмёт, груз снимут.";
      if (sim.ladder.stepPct <= 0) return "Цена не растёт (шаг 0 %), а встречная ТК выше потолка экспедитора — сделки не будет, груз снимут через 7 суток.";
      const rate = sim.waits.filter((item) => item.kind === "requote").at(-1)?.rate ?? sim.quote.rate;
      return `Даже при максимальной цене потолок экспедитора ${rub(M.offerRate(sim.ladder.ceiling, sim.floor))} ниже встречной ТК ${rub(rate)} — сделки с этой ТК не будет.`;
    }
    if (f.kind === "expired") return "Срок 7 суток вышел раньше, чем ставки сошлись, — груз снят.";
    return "";
  }

  /* ---------- KPI ---------- */

  function kpi(label, value, sub, opts = {}) {
    const node = html("div", { className: opts.warn ? "mg-kpi is-warn" : "mg-kpi" });
    const head = html("div", { className: "k-label" });
    if (opts.color) head.append(html("span", { className: "swatch", style: { display: "inline-block", width: "10px", height: "10px", borderRadius: "3px", background: opts.color } }));
    head.append(label);
    node.append(head, html("div", { className: "k-value" }, value));
    if (sub) node.append(html("div", { className: "k-sub" }, sub));
    return node;
  }

  function renderKpis(sim, c) {
    const host = $("#mg-kpis");
    host.replaceChildren();
    const deal = sim.deal;
    const avg = sim.ladder ? sim.ladder.average : null;
    if (!deal) {
      host.append(kpi("Сделка", "нет", failureText(sim, c), { warn: true }));
      host.append(kpi("Цена заказчика на старте", sim.ladder ? rub(sim.ladder.start) : "—", avg ? `средняя ATI ${rub(avg)}` : "нет данных ATI"));
      host.append(kpi("Себестоимость рейса", rub(sim.cost), `гружёный ${rub(sim.loaded)} + порожний ${rub(sim.empty)}`));
      if (sim.quote) host.append(kpi("Встречная ТК", rub(sim.quote.rate), `потолок экспедитора тогда ${rub(sim.quote.ceiling)}`, { color: C.carrier }));
      host.append(shiftKpi(sim, c));
      return;
    }
    host.append(kpi("Сделка", wall(sim, deal.t), deal.t < 1e-9 ? "сразу после запроса" : `через ${duration(deal.t)} рабочего времени`));
    host.append(
      kpi(
        "Цена заказчика",
        rub(deal.price),
        avg ? `${pct(((deal.price - avg) / avg) * 100)} к средней ATI ${rub(avg)}` : "груз без цены ATI",
        { color: C.price }
      )
    );
    host.append(kpi("Ставка ТК", rub(deal.rate), c.channel === "own" ? "свой груз: ставка = цена груза" : `встречная ТК в ${wall(sim, sim.quote.t)}`, { color: C.carrier }));
    host.append(shiftKpi(sim, c));
    if (c.channel === "forwarder") {
      host.append(kpi("Маржа экспедитора", rub(deal.forwarderProfit), `${pct((deal.forwarderProfit / deal.price) * 100)} цены`, { color: C.forwarder }));
    }
    host.append(
      kpi("Маржа ТК", rub(deal.carrierProfit), `${pct((deal.carrierProfit / deal.cost) * 100)} к себестоимости ${rub(deal.cost)}`, {
        color: C.carrier,
        warn: deal.carrierProfit < 0,
      })
    );
    const fwdDay = fixedPerDay(c.forwarderId, deal.t, sim);
    const tkDay = fixedPerDay(c.carrierId, deal.t, sim);
    const need = (profit, perDay) => (profit > 0 ? num(Math.ceil(perDay / profit), 0) : "∞");
    const parts = [];
    if (c.channel === "forwarder") parts.push(`эксп. ${need(deal.forwarderProfit, fwdDay)}`);
    parts.push(`ТК ${need(deal.carrierProfit, tkDay)}`);
    host.append(kpi("Таких сделок на фикс. расходы дня", parts.join(" · "), `${rub(tkDay)} в день у ${c.carrierId}${c.channel === "forwarder" ? `, ${rub(fwdDay)} у ${c.forwarderId}` : ""}`));
  }

  /* Поправка выбранного плеча: доля × (ценность города выгрузки − ценность города, где машина стоит). */
  function shiftKpi(sim, c) {
    const label = "Поправка на ценность города";
    const share = c.params.position_value_share_pct;
    const from = positionValue(c.carrierId, c.truckCity);
    const to = positionValue(c.carrierId, c.dest);
    if (share <= 0) return kpi(label, "нет", "учёт ценности города 0 %: порог ТК только от себестоимости");
    if (from == null || to == null) return kpi(label, "нет", `у ${cityName(from == null ? c.truckCity : c.dest)} нет оценки: нет средних ATI из него`);
    if (c.truckCity === c.dest) return kpi(label, "0 ₽", "машина вернётся в тот же город");
    const s = sim.shift;
    const node = kpi(
      label,
      signedRub(s),
      `${pct(share, 0)} × (${cityName(c.dest)} ${rub(to)} − ${cityName(c.truckCity)} ${rub(from)}) · ${s < 0 ? "рейс в город хуже: ТК просит дороже на эту сумму" : s > 0 ? "рейс в город лучше: ТК согласна дешевле на эту сумму" : "города равны"}`,
      { color: C.carrier, warn: s < 0 }
    );
    node.querySelector(".k-value").classList.add("is-shift");
    return node;
  }

  function fixedPerDay(companyId, t, sim) {
    const monthly = company(companyId).fixed_cost_rub_per_month || 0;
    const { day } = sim.clock.wall(t);
    return M.rubles(monthly / daysInMonth(day));
  }

  /* ---------- ставки во времени ---------- */

  function niceTicks(lo, hi, count) {
    if (!(hi - lo > 1e-9)) hi = lo + 1;
    const raw = (hi - lo) / count;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const norm = raw / mag;
    const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * mag;
    const ticks = [];
    for (let v = Math.floor(lo / step) * step; v <= Math.ceil(hi / step) * step + step / 2; v += step) ticks.push(Math.round(v * 1000) / 1000);
    return ticks;
  }

  /* Линии канала; «порог машины без поправки» показывается, только когда поправка есть. */
  function channelSeries(channel, sim) {
    return SERIES.filter((item) => item.channels.includes(channel) && (!item.shiftOnly || (sim && sim.shift)));
  }
  function visibleSeries(channel, sim) {
    return channelSeries(channel, sim).filter((item) => !state.hidden.has(item.key));
  }

  function renderLegend(sim, c) {
    const host = $("#timeline-legend");
    host.replaceChildren();
    for (const item of channelSeries(c.channel, sim)) {
      const on = !state.hidden.has(item.key);
      const button = html("button", { type: "button", "aria-pressed": on ? "true" : "false", title: on ? "Скрыть линию" : "Показать линию" });
      button.append(html("span", { className: item.dash ? "key dash" : "key", style: { borderTopColor: item.color } }), item.name);
      button.addEventListener("click", () => {
        if (state.hidden.has(item.key)) state.hidden.delete(item.key);
        else state.hidden.add(item.key);
        render();
      });
      host.append(button);
    }
    const avg = html("span", { className: "item" });
    avg.append(html("span", { className: "key", style: { borderTopColor: C.muted, borderTopWidth: "1px" } }), "средняя ATI");
    host.append(avg);
  }

  function renderTimeline(sim, c) {
    const host = $("#timeline");
    host.replaceChildren();
    if (!sim.ladder && c.channel === "forwarder") {
      host.append(html("p", { className: "mg-empty" }, failureText(sim, c)));
      return;
    }
    const series = visibleSeries(c.channel, sim);
    const width = Math.max(560, host.clientWidth);
    const height = 380;
    const m = { l: 64, r: 128, t: 36, b: 30 };
    const iw = width - m.l - m.r;
    const ih = height - m.t - m.b;
    const x = (t) => m.l + (t / sim.horizon) * iw;

    let lo = Infinity;
    let hi = -Infinity;
    const take = (v) => {
      if (v == null || !Number.isFinite(v)) return;
      lo = Math.min(lo, v);
      hi = Math.max(hi, v);
    };
    for (const sample of sim.samples) for (const item of series) take(sample[item.key]);
    if (sim.ladder) take(sim.ladder.average);
    if (sim.quote) take(sim.quote.rate);
    if (sim.deal) {
      take(sim.deal.price);
      take(sim.deal.rate);
    }
    if (!Number.isFinite(lo)) {
      lo = 0;
      hi = 1;
    }
    const ticks = niceTicks(lo - (hi - lo) * 0.04, hi + (hi - lo) * 0.04, 6);
    const y0 = ticks[0];
    const y1 = ticks[ticks.length - 1];
    const y = (v) => m.t + ih - ((v - y0) / (y1 - y0)) * ih;

    const root = svg("svg", {
      width,
      height,
      viewBox: `0 0 ${width} ${height}`,
      role: "img",
      tabindex: 0,
      "aria-label": "Ставки во времени: цена заказчика, потолок экспедитора, порог ТК с поправкой на ценность города и себестоимость. Стрелки влево и вправо двигают курсор по часам.",
    });

    /* «Поздно»: окна погрузки нет, но подгон должен доехать до снятия груза. */
    const clampT = (t) => Math.min(sim.horizon, Math.max(0, t));
    if (sim.latestDeal < sim.horizon) {
      const a = x(clampT(sim.latestDeal));
      root.append(svg("rect", { x: a, y: m.t, width: Math.max(0, m.l + iw - a), height: ih, fill: "rgba(0,0,0,0.3)" }));
      root.append(svg("text", { x: Math.max(m.l + 4, Math.min(a + 4, m.l + iw - 230)), y: m.t - 8 }, "поздно: подгон не доедет до снятия груза"));
    }
    root.append(svg("text", { x: m.l + iw, y: m.t - 8, "text-anchor": "end" }, `снятие ${wall(sim, sim.horizon)}`));

    /* Сетка и ось ₽. */
    for (const tick of ticks) {
      root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: y(tick), y2: y(tick), stroke: C.grid, "stroke-width": 1 }));
      root.append(svg("text", { x: m.l - 8, y: y(tick) + 4, "text-anchor": "end", class: "tick" }, compactRub(tick)));
    }
    /* Дни: рабочее время сжато, ночи нет — граница дня это 18:00 → 08:00. */
    for (let dayIndex = 0; ; dayIndex += 1) {
      const start = dayIndex * sim.dayHours - sim.clock.offset;
      if (start >= sim.horizon - 1e-9) break;
      const end = Math.min(sim.horizon, start + sim.dayHours);
      if (start > 1e-9) root.append(svg("line", { x1: x(start), x2: x(start), y1: m.t, y2: m.t + ih, stroke: C.axis, "stroke-width": 1 }));
      const a = Math.max(0, start);
      if (end - a >= sim.dayHours * 0.3) root.append(svg("text", { x: (x(a) + x(end)) / 2, y: m.t + ih + 18, "text-anchor": "middle", class: "tick" }, dayLabel(dayIndex)));
    }
    root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: m.t + ih, y2: m.t + ih, stroke: C.axis, "stroke-width": 1 }));

    /* Средняя ATI — опорная тонкая линия. */
    if (sim.ladder) {
      const yy = y(sim.ladder.average);
      root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: yy, y2: yy, stroke: C.muted, "stroke-width": 1, opacity: 0.6 }));
      root.append(svg("text", { x: m.l + iw - 4, y: yy - 4, "text-anchor": "end" }, `средняя ATI ${rub(sim.ladder.average)}`));
    }

    /* Встречная ТК держится у экспедитора от запроса до сделки. */
    if (sim.quote && (!sim.deal || sim.deal.t > sim.quote.t + 1e-9)) {
      const end = sim.deal ? sim.deal.t : sim.horizon;
      const yy = y(sim.quote.rate);
      root.append(svg("line", { x1: x(sim.quote.t), x2: x(end), y1: yy, y2: yy, stroke: C.carrier, "stroke-width": 1, "stroke-dasharray": "2 3" }));
    }

    /* Линии. */
    const ends = [];
    for (const item of series) {
      let d = "";
      let pen = false;
      let last = null;
      for (const sample of sim.samples) {
        const v = sample[item.key];
        if (v == null) {
          pen = false;
          continue;
        }
        d += `${pen ? "L" : "M"}${x(sample.t).toFixed(1)},${y(v).toFixed(1)}`;
        pen = true;
        last = v;
      }
      if (!d) continue;
      root.append(svg("path", { d, fill: "none", stroke: item.color, "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round", "stroke-dasharray": item.dash || null }));
      if (last != null) ends.push({ y: y(last), text: item.short, color: item.color });
    }

    /* Подписи на правом конце с выносками, без наложения. */
    ends.sort((a, b) => a.y - b.y);
    const gap = 14;
    for (let i = 0; i < ends.length; i += 1) ends[i].ly = Math.max(ends[i].y, i ? ends[i - 1].ly + gap : m.t);
    for (let i = ends.length - 1; i >= 0; i -= 1) {
      const limit = i === ends.length - 1 ? m.t + ih : ends[i + 1].ly - gap;
      ends[i].ly = Math.min(ends[i].ly, limit);
    }
    for (const end of ends) {
      root.append(svg("path", { d: `M${m.l + iw + 2},${end.y}L${m.l + iw + 10},${end.ly}L${m.l + iw + 14},${end.ly}`, fill: "none", stroke: end.color, "stroke-width": 1 }));
      root.append(svg("text", { x: m.l + iw + 17, y: end.ly + 4, class: "ink" }, end.text));
    }

    /* Снижение маржи раунда. */
    if (sim.cutAt != null && sim.cutAt <= sim.horizon && !state.hidden.has("round") && c.channel === "forwarder") {
      const sample = sim.sampleAt(sim.cutAt);
      if (sample.round != null) {
        root.append(svg("circle", { cx: x(sim.cutAt), cy: y(sample.round), r: 3.5, fill: C.forwarder, stroke: C.surface, "stroke-width": 2 }));
        root.append(svg("text", { x: x(sim.cutAt) + 7, y: y(sample.round) + 14 }, `маржа ${num(sim.startMargin)} → ${num(sim.cutMargin)} %`));
      }
    }

    /* Встречная ТК в момент запроса. */
    if (sim.quote) {
      const qx = x(sim.quote.t);
      const qy = y(sim.quote.rate);
      root.append(svg("circle", { cx: qx, cy: qy, r: 4.5, fill: C.carrier, stroke: C.surface, "stroke-width": 2 }));
      if (!sim.deal || sim.deal.t > sim.quote.t + 1e-9) root.append(svg("text", { x: qx + 8, y: qy - 6, class: "ink" }, `встречная ТК ${rub(sim.quote.rate)}`));
    }

    /* Сделка: вертикаль, точки и полоса «кому сколько». */
    if (sim.deal && sim.ladder) {
      const dx = x(sim.deal.t);
      root.append(svg("line", { x1: dx, x2: dx, y1: m.t, y2: m.t + ih, stroke: C.text, "stroke-width": 1, opacity: 0.55 }));
      const flip = dx > m.l + iw - 150;
      const bx = flip ? dx - 14 : dx + 6;
      const bar = (from, to, color) => {
        const top = Math.min(y(from), y(to));
        const h = Math.abs(y(from) - y(to));
        if (h < 1) return;
        root.append(svg("rect", { x: bx, y: top + 1, width: 8, height: Math.max(0, h - 2), rx: 3, fill: color }));
      };
      bar(sim.deal.cost, sim.deal.rate, C.carrier);
      if (c.channel === "forwarder") bar(sim.deal.rate, sim.deal.price, C.forwarder);
      const label = (value, text, cls) => {
        root.append(svg("text", { x: flip ? bx - 6 : bx + 14, y: y(value) + 4, "text-anchor": flip ? "end" : "start", class: cls }, text));
      };
      if (c.channel === "forwarder") label((sim.deal.rate + sim.deal.price) / 2, `экспедитор ${rub(sim.deal.forwarderProfit)}`, "ink");
      label((sim.deal.cost + sim.deal.rate) / 2, `ТК ${rub(sim.deal.carrierProfit)}`, "ink");
      root.append(svg("text", { x: flip ? dx - 6 : dx + 6, y: m.t + 12, "text-anchor": flip ? "end" : "start", class: "strong" }, `сделка ${wall(sim, sim.deal.t)}`));
      for (const [value, color] of [[sim.deal.price, C.price], [sim.deal.rate, C.carrier]]) {
        root.append(svg("circle", { cx: dx, cy: y(value), r: 4.5, fill: color, stroke: C.surface, "stroke-width": 2 }));
      }
    }

    /* Курсор и подсказка. */
    const cross = svg("line", { y1: m.t, y2: m.t + ih, stroke: C.text, "stroke-width": 1, opacity: 0.4, visibility: "hidden" });
    const dots = svg("g", { visibility: "hidden" });
    root.append(cross, dots);
    const hit = svg("rect", { x: m.l, y: m.t, width: iw, height: ih, fill: "transparent" });
    root.append(hit);

    const show = (index, clientX, clientY) => {
      index = Math.max(0, Math.min(sim.samples.length - 1, index));
      state.hoverIndex = index;
      const sample = sim.samples[index];
      const px = x(sample.t);
      cross.setAttribute("x1", px);
      cross.setAttribute("x2", px);
      cross.setAttribute("visibility", "visible");
      dots.replaceChildren();
      for (const item of series) {
        const v = sample[item.key];
        if (v == null) continue;
        dots.append(svg("circle", { cx: px, cy: y(v), r: 4, fill: item.color, stroke: C.surface, "stroke-width": 2 }));
      }
      dots.setAttribute("visibility", "visible");
      if (clientX == null) {
        const rect = root.getBoundingClientRect();
        clientX = rect.left + px;
        clientY = rect.top + m.t + ih / 3;
      }
      tooltip.show(clientX, clientY, (node) => {
        ttHead(node, `${wall(sim, sample.t)} · ${duration(sample.t)} после появления`);
        for (const item of series) {
          const v = sample[item.key];
          if (v != null) ttRow(node, rub(v), item.short, item.color, item.dash);
        }
        const mg = sample.margin;
        ttFoot(node, `маржа машины ${pts(mg.margin)} · простой ${num(sample.idle, 1)}${NB}ч${sim.shift ? ` · поправка на ценность города ${signedRub(sim.shift)}` : ""}`);
        if (sample.t > sim.latestDeal) ttFoot(node, "подгон уже не доедет до снятия груза");
      });
      renderWaterfall(sim, c, sample.t);
    };
    const hide = () => {
      state.hoverIndex = null;
      cross.setAttribute("visibility", "hidden");
      dots.setAttribute("visibility", "hidden");
      tooltip.hide();
      renderWaterfall(sim, c, defaultMoment(sim));
    };
    const indexAt = (clientX) => {
      const rect = root.getBoundingClientRect();
      const t = ((clientX - rect.left - m.l) / iw) * sim.horizon;
      return Math.round(t / sim.sampleStep);
    };
    hit.addEventListener("pointermove", (event) => show(indexAt(event.clientX), event.clientX, event.clientY));
    hit.addEventListener("pointerleave", hide);
    root.addEventListener("blur", hide);
    root.addEventListener("focus", () => show(Math.round(defaultMoment(sim) / sim.sampleStep)));
    root.addEventListener("keydown", (event) => {
      const perHour = Math.round(1 / sim.sampleStep);
      const current = state.hoverIndex == null ? 0 : state.hoverIndex;
      if (event.key === "ArrowRight") show(current + (event.shiftKey ? 1 : perHour));
      else if (event.key === "ArrowLeft") show(current - (event.shiftKey ? 1 : perHour));
      else if (event.key === "Home") show(0);
      else if (event.key === "End") show(sim.samples.length - 1);
      else if (event.key === "Escape") hide();
      else return;
      event.preventDefault();
    });
    host.append(root);
  }

  function defaultMoment(sim) {
    if (sim.deal) return sim.deal.t;
    if (sim.quote) return sim.quote.t;
    return 0;
  }

  function renderTable(sim, c) {
    const host = $("#timeline-table");
    host.replaceChildren();
    const series = channelSeries(c.channel, sim);
    const table = html("table");
    const head = html("tr", {}, html("th", {}, "Время"), html("th", {}, "С появления"));
    for (const item of series) head.append(html("th", {}, item.short));
    head.append(html("th", {}, "Маржа машины"), html("th", {}, "Простой"));
    table.append(html("thead", {}, head));
    const body = html("tbody");
    const perHour = Math.round(1 / sim.sampleStep);
    const dealIndex = sim.deal ? Math.round(sim.deal.t / sim.sampleStep) : -1;
    for (let i = 0; i < sim.samples.length; i += 1) {
      if (i % perHour !== 0 && i !== dealIndex) continue;
      const sample = sim.samples[i];
      const row = html("tr", { className: i === dealIndex ? "is-deal" : null }, html("td", {}, wall(sim, sample.t) + (i === dealIndex ? " · сделка" : "")), html("td", {}, duration(sample.t)));
      for (const item of series) row.append(html("td", {}, rub(sample[item.key])));
      row.append(html("td", {}, pts(sample.margin.margin)), html("td", {}, `${num(sample.idle, 1)}${NB}ч`));
      body.append(row);
    }
    table.append(body);
    host.append(table);
  }

  /* ---------- деление цены ---------- */

  function renderSplit(sim, c) {
    const host = $("#split");
    host.replaceChildren();
    const deal = sim.deal;
    if (!deal) {
      host.append(html("p", { className: "mg-empty" }, `Сделки нет — делить нечего. ${failureText(sim, c)}`));
      return;
    }
    if (!sim.ladder) {
      host.append(html("p", { className: "mg-empty" }, "Свой груз без средней ATI ТК везёт с нулевой ценой: выручки нет, убыток — вся себестоимость " + rub(sim.cost) + "."));
      return;
    }
    const parts = [
      { name: "Гружёный пробег", value: deal.loaded, color: C.costDark, ink: "#ffffff", note: "себестоимость" },
      { name: "Порожний подгон", value: deal.empty, color: C.cost, ink: "#0b0b0b", note: "себестоимость" },
      { name: "Маржа ТК", value: deal.carrierProfit, color: C.carrier, ink: "#ffffff", note: "ставка − себестоимость" },
    ];
    if (c.channel === "forwarder") parts.push({ name: "Маржа экспедитора", value: deal.forwarderProfit, color: C.forwarder, ink: "#ffffff", note: "цена − ставка ТК" });
    const positive = parts.filter((part) => part.value > 0);
    const total = positive.reduce((sum, part) => sum + part.value, 0);
    const barWidth = Math.max(240, host.clientWidth);
    const bar = html("div", { className: "mg-split-bar", role: "img", "aria-label": parts.map((part) => `${part.name} ${rub(part.value)}`).join(", ") });
    for (const part of positive) {
      const share = part.value / total;
      const text = rub(part.value);
      const seg = html("div", { className: "seg", tabindex: 0, style: { flex: `${part.value} 1 0`, background: part.color, color: part.ink } });
      if (share * barWidth > text.length * 7 + 14) seg.append(text);
      const tip = (event) => {
        const rect = seg.getBoundingClientRect();
        tooltip.show(event && event.clientX != null ? event.clientX : rect.left + rect.width / 2, event && event.clientY != null ? event.clientY : rect.top, (node) => {
          ttHead(node, part.name);
          ttRow(node, text, `${pct((part.value / deal.price) * 100)} цены`, part.color);
          ttFoot(node, part.note);
        });
      };
      seg.addEventListener("pointermove", tip);
      seg.addEventListener("focus", () => tip(null));
      seg.addEventListener("pointerleave", () => tooltip.hide());
      seg.addEventListener("blur", () => tooltip.hide());
      bar.append(seg);
    }
    host.append(bar);
    host.append(html("div", { className: "mg-split-scale" }, html("span", {}, "0"), html("span", {}, `цена заказчика ${rub(deal.price)}`)));
    const legend = html("div", { className: "mg-legend" });
    for (const part of parts) {
      legend.append(html("span", { className: "item" }, html("span", { className: "swatch", style: { background: part.color } }), part.name));
    }
    host.append(legend);
    const table = html("table", { className: "mg-split-table" });
    table.append(html("thead", {}, html("tr", {}, html("th", {}, "Часть"), html("th", {}, "₽"), html("th", {}, "% цены"))));
    const body = html("tbody");
    for (const part of parts) body.append(html("tr", {}, html("td", {}, part.name), html("td", {}, rub(part.value)), html("td", {}, pct((part.value / deal.price) * 100))));
    body.append(html("tr", {}, html("td", {}, html("b", {}, "Цена заказчика")), html("td", {}, html("b", {}, rub(deal.price))), html("td", {}, "100 %")));
    table.append(body);
    host.append(table);
    if (deal.carrierProfit < 0) {
      const why = deal.shift > 0
        ? `рейс ведёт в город лучше, и поправка на ценность города ${signedRub(deal.shift)} покрыла разницу — оценка ТК ${rub(deal.decision)} не ниже порога машины`
        : "шаг уступки больше маржи машины";
      host.append(html("p", { className: "mg-warn" }, `Ставка ниже себестоимости на ${rub(-deal.carrierProfit)}: ${why}. Полоса показывает только положительные части.`));
    }
    const fwdDay = fixedPerDay(c.forwarderId, deal.t, sim);
    const tkDay = fixedPerDay(c.carrierId, deal.t, sim);
    const share = (profit, perDay) => (perDay > 0 ? pct((profit / perDay) * 100, 0) : "—");
    const line = [`Фиксированные расходы дня: ${c.carrierId} ${rub(tkDay)} — сделка покрывает ${share(deal.carrierProfit, tkDay)}`];
    if (c.channel === "forwarder") line.push(`${c.forwarderId} ${rub(fwdDay)} — ${share(deal.forwarderProfit, fwdDay)}`);
    host.append(html("p", { className: "mg-formula" }, `${line.join("; ")}. Прибыль признаётся при доставке.`));
  }

  /* ---------- маржа машины: водопад ---------- */

  function renderWaterfall(sim, c, t) {
    const host = $("#waterfall");
    host.replaceChildren();
    const mg = sim.marginAt(t);
    const idle = c.idle0 + t;
    $("#waterfall-note").textContent = `${wall(sim, t)} · простой ${num(idle, 1)} ч · наведите на ставки, чтобы сменить час`;
    const carrier = company(c.carrierId);
    const steps = [
      { label: ["Направление", directionText(c.origin, c.dest, carrier.home)], delta: mg.direction },
      { label: ["Простой", `${num(idle, 1)} ч`], delta: -mg.relief },
      { label: ["Цепочка", `${c.away} не домой`], delta: mg.chain },
    ];
    if (Math.abs(mg.clamped - mg.raw) > 1e-9) steps.push({ label: ["Зажим", "0…30"], delta: mg.clamped - mg.raw });
    if (c.channel === "forwarder") steps.push({ label: ["Уступка", "чужой запрос"], delta: -mg.concession });
    const bars = [];
    let run = 0;
    for (const step of steps) {
      bars.push({ ...step, from: run, to: run + step.delta });
      run += step.delta;
    }
    bars.push({ label: ["Маржа", "машины"], from: 0, to: mg.margin, total: true });
    if (c.channel === "forwarder") bars.push({ label: ["«Готов»", "сразу +5"], from: mg.margin, to: mg.margin + M.INSTANT_MARGIN_EXTRA, ghost: true });
    const values = bars.flatMap((bar) => [bar.from, bar.to]).concat([0]);
    const low = Math.min(...values);
    const high = Math.max(...values);
    const ticks = niceTicks(low - (low < 0 ? (high - low) * 0.1 : 0), high + (high - low) * 0.12, 5);
    const y0 = ticks[0];
    const y1 = ticks[ticks.length - 1];
    const width = Math.max(320, host.clientWidth);
    const height = 250;
    const m = { l: 40, r: 10, t: 18, b: 40 };
    const iw = width - m.l - m.r;
    const ih = height - m.t - m.b;
    const y = (v) => m.t + ih - ((v - y0) / (y1 - y0)) * ih;
    const slot = iw / bars.length;
    const bw = Math.min(24, slot * 0.5);
    const root = svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `Маржа машины ${pts(mg.margin)}: ${steps.map((step) => `${step.label.join(" ")} ${signed(step.delta)}`).join(", ")}` });
    for (const tick of ticks) {
      root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: y(tick), y2: y(tick), stroke: C.grid, "stroke-width": 1 }));
      root.append(svg("text", { x: m.l - 6, y: y(tick) + 4, "text-anchor": "end", class: "tick" }, num(tick, 1)));
    }
    root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: y(0), y2: y(0), stroke: C.axis, "stroke-width": 1 }));
    root.append(svg("text", { x: m.l - 6, y: m.t - 6, "text-anchor": "end" }, "п. п."));
    bars.forEach((bar, i) => {
      const cx = m.l + slot * i + slot / 2;
      const top = Math.min(y(bar.from), y(bar.to));
      const h = Math.max(1, Math.abs(y(bar.from) - y(bar.to)));
      const zero = Math.abs(bar.to - bar.from) < 1e-9;
      if (!zero) {
        root.append(
          svg("rect", {
            x: cx - bw / 2,
            y: top,
            width: bw,
            height: h,
            rx: 3,
            fill: bar.ghost ? "none" : bar.total ? C.carrier : "#5d6f82",
            stroke: bar.ghost ? C.carrier : null,
            "stroke-width": bar.ghost ? 1.5 : null,
            "stroke-dasharray": bar.ghost ? "4 3" : null,
          })
        );
      }
      if (i < bars.length - 1 && !bars[i + 1].total && !bar.ghost) {
        const nx = m.l + slot * (i + 1) + slot / 2;
        root.append(svg("line", { x1: cx + bw / 2, x2: nx - bw / 2, y1: y(bar.to), y2: y(bar.to), stroke: C.axis, "stroke-width": 1 }));
      }
      const value = bar.total ? num(bar.to, 2) : signed(bar.to - bar.from);
      const up = bar.to >= bar.from;
      root.append(svg("text", { x: cx, y: up ? top - 5 : top + h + 13, "text-anchor": "middle", class: bar.total ? "strong" : "ink" }, value));
      const label = svg("text", { x: cx, y: m.t + ih + 15, "text-anchor": "middle" });
      label.append(svg("tspan", { x: cx, dy: 0 }, bar.label[0]));
      label.append(svg("tspan", { x: cx, dy: 12 }, bar.label[1]));
      root.append(label);
    });
    host.append(root);
    const base = M.minimumRate(sim.cost, mg.margin);
    const formula = $("#waterfall-formula");
    formula.replaceChildren(
      "Порог машины = себестоимость ",
      html("b", {}, rub(sim.cost)),
      ` × (1 + ${num(mg.margin, 2)} / 100) → `,
      html("b", {}, rub(base))
    );
    if (sim.shift) {
      formula.append(
        ` · поправка на ценность города ${signedRub(sim.shift)} → порог ТК = ${rub(base)} ${sim.shift < 0 ? "+" : "−"} ${rub(Math.abs(sim.shift))} = `,
        html("b", {}, rub(sim.threshold(t)))
      );
    }
    if (c.channel === "forwarder") formula.append(` · «Готов» сразу от ${rub(sim.instant(t))}`);
    formula.append(html("br"), "Ставка проходит, если ставка + поправка ≥ порога машины. Поправка — оценка, не деньги: в прибыль ТК она не входит.");
  }

  /* ---------- ход торга ---------- */

  function step(list, t, who, color, text, small, cls) {
    list.push({ t, who, color, text, small, cls });
  }

  function chronology(sim, c) {
    const items = [];
    const d = state.data;
    const policy = company(c.forwarderId).policy;
    const ladder = sim.ladder;
    if (ladder) {
      const perStep = ladder.average * (ladder.stepPct / 100);
      step(
        items,
        0,
        "Груз",
        C.price,
        `Появился ${cityName(c.origin)} → ${cityName(c.dest)}, цена ${rub(ladder.start)}`,
        ladder.stepPct > 0
          ? `средняя ATI ${rub(ladder.average)} + ${pct((d.ladder.start_delta || 0) * 100, 0)}; каждые ${num(d.cargo.ladder_step_hours)} ч + ${rub(perStep)} (${num(ladder.stepPct, 2)} % средней) до потолка ${rub(ladder.ceiling)} (${pct(((ladder.ceiling - ladder.average) / ladder.average) * 100, 1)} к средней, макс ATI + ${pct(d.ladder.ceiling_markup_pct, 0)})`
          : `средняя ATI ${rub(ladder.average)} + ${pct((d.ladder.start_delta || 0) * 100, 0)}; шаг лестницы 0 % — цена не растёт`
      );
    } else {
      step(items, 0, "Груз", C.price, `Появился ${cityName(c.origin)} → ${cityName(c.dest)} без средней ATI`, "цены и лестницы нет");
    }
    if (c.channel === "own") return ownChronology(items, sim, c);
    if (!ladder) {
      step(items, 0, "Итог", null, failureText(sim, c), null, "is-bad");
      return items;
    }
    const q = sim.quote;
    const t1 = q ? q.t : sim.failure && sim.failure.t != null ? sim.failure.t : 0;
    if (t1 > 0) step(items, 0, "Экспедитор", C.forwarder, `До конца дня меньше ${d.day.dialog_cutoff_min} мин — новый диалог не начинается`, `первый запрос — утром ${wall(sim, t1)}`);
    step(
      items,
      t1,
      "Экспедитор",
      C.forwarder,
      "Запрос цены: «какая ставка на перевозку?»",
      `своей ставки не называет; желаемая маржа ${num(sim.startMargin)} %${sim.startMargin > policy.margin_pct ? ` (${num(policy.margin_pct)} % + подъём за широкий разброс)` : ""}, пол ${num(sim.floor)} %`
    );
    if (!q) {
      step(items, t1, "ТК", C.carrier, "«Отказ: не успеть к погрузке»", failureText(sim, c), "is-bad");
      return items;
    }
    const mg = q.margin;
    const parts = [`направление ${num(mg.direction)}`, `простой ${signed(-mg.relief)}`, `цепочка ${signed(mg.chain)}`];
    if (mg.concession) parts.push(`уступка ${signed(-mg.concession)}`);
    const shiftNote = sim.shift
      ? `; поправка на ценность города ${signedRub(sim.shift)}: ${cityName(c.dest)} ${sim.shift < 0 ? "хуже" : "лучше"}, чем ${cityName(c.truckCity)}, — ставка ${sim.shift < 0 ? "дороже" : "дешевле"} на ${rub(Math.abs(sim.shift))}`
      : "";
    step(items, t1, "ТК", C.carrier, `«Готов от ${rub(q.rate)}»`, `порог машины = себестоимость ${rub(sim.cost)} × (1 + ${num(mg.margin, 2)} %) = ${rub(sim.base(t1))}; маржа машины: ${parts.join(", ")}${shiftNote}`);
    if (q.accepted) {
      step(items, t1, "Экспедитор", C.forwarder, `${rub(q.rate)} ≤ потолка ${rub(q.ceiling)} — ставка ровно ${rub(q.rate)}`, `потолок = цена ${rub(q.price)} × (1 − ${num(sim.floor)} %); своя ставка раунда была бы ${rub(M.offerRate(q.price, sim.startMargin))}`);
    } else {
      step(items, t1, "Экспедитор", C.forwarder, `${rub(q.rate)} выше потолка ${rub(q.ceiling)} — шлёт свой максимум ${rub(q.ceiling)}`, `потолок = цена ${rub(q.price)} × (1 − ${num(sim.floor)} %)`);
      step(items, t1, "ТК", C.carrier, `«Отказ: низкая ставка. Готов от ${rub(q.rate)}»`, "встречная та же: машина и час не изменились");
      if (sim.cutAt != null && sim.cutAt <= sim.horizon) {
        step(
          items,
          sim.cutAt,
          "Экспедитор",
          C.forwarder,
          `Маржа раунда ${num(sim.startMargin)} % → ${num(sim.cutMargin)} %`,
          `через ${policy.margin_cut_after_min} мин после «низкой ставки»; ТК со встречной выше потолка в раунд не попадает, раунды каждые ${policy.next_round_hours} ч идут без неё`
        );
      }
      const end = sim.deal ? sim.deal.t : sim.failure ? sim.failure.t : sim.horizon;
      const firstNight = Math.ceil((sim.clock.offset + t1 + 1e-9) / sim.dayHours) * sim.dayHours - sim.clock.offset;
      if (firstNight < end - 1e-9) {
        const nights = Math.ceil((sim.clock.offset + end - 1e-9) / sim.dayHours) - Math.ceil((sim.clock.offset + t1 + 1e-9) / sim.dayHours);
        step(items, firstNight - 1e-6, "Система", C.muted, `${d.day.end} — диалоги прерваны`, `встречная ${rub(q.rate)} у экспедитора сохраняется; ночей до развязки: ${Math.max(1, nights)}`);
      }
      if (sim.deal) {
        const at = sim.deal.offerAt;
        const ceiling = M.offerRate(sim.price(at), sim.floor);
        step(items, at, "Груз", C.price, `Цена ${rub(sim.price(at))} → потолок ${rub(ceiling)} ≥ ${rub(q.rate)}`, `лестница: ${duration(at)} роста`);
        const live = sim.threshold(at);
        step(
          items,
          at,
          "Экспедитор",
          C.forwarder,
          `Ставка ровно по встречной: ${rub(q.rate)}`,
          live < q.rate ? `порог ТК к этому часу уже ${rub(live)} (простой ${num(c.idle0 + at, 1)} ч), но экспедитор знает только встречную из ${wall(sim, q.t)}` : null
        );
      }
    }
    for (const wait of sim.waits) {
      if (wait.kind === "requote") {
        step(items, wait.t, "ТК", C.carrier, `Новая встречная: ${rub(wait.rate)}`, "Прежняя ставка с поправкой больше не проходит текущий порог машины");
      } else {
        step(items, wait.t, "Система", C.muted,
          wait.kind === "timeout" ? "Ответ не пришёл вовремя — опрос снят" : `${d.day.end} — опрос снят концом дня`,
          `Следующая попытка через ${policy.next_round_hours} ч`);
      }
    }
    if (sim.deal) {
      const at = sim.deal.t;
      const offerAt = sim.deal.offerAt;
      const instant = sim.instant(offerAt);
      const carrierPolicy = company(c.carrierId).policy;
      if (sim.deal.retries) {
        step(items, offerAt, "Экспедитор", C.forwarder, `Ставка снова: ${rub(sim.deal.rate)}`, `повторных попыток: ${sim.deal.retries}`);
      }
      if (sim.deal.instant) {
        step(items, at, "ТК", C.carrier, "«Готов, машина …» — сразу", `ставка${sim.shift ? " с поправкой" : ""} ≥ порога машины + ${M.INSTANT_MARGIN_EXTRA} п. п. (${rub(instant)})`);
      } else {
        step(
          items,
          at,
          "ТК",
          C.carrier,
          `«Готов» — после окна вариантов, ${duration(at - offerAt)}`,
          `ставка${sim.shift ? " с поправкой" : ""} ниже порога машины + ${M.INSTANT_MARGIN_EXTRA} п. п. (${rub(instant)}): ТК собирает запросы и берёт по грузу самый дорогой; в прогоне окно случайное, ${carrierPolicy.carrier_offer_window_min}–${carrierPolicy.carrier_offer_window_max} мин, одно на ТК`
        );
      }
      step(
        items,
        at,
        "Экспедитор",
        C.forwarder,
        "Предложение сделки → «Подтверждаю перевозку» → «Рейс назначен»",
        `ответа ждёт ${policy.forwarder_deal_wait_min} мин; ТК может молчать до ${company(c.carrierId).policy.carrier_stall_max_min} мин, если по этой машине идёт диалог выгоднее`
      );
      exitStep(items, sim, c);
      step(
        items,
        at,
        "Итог",
        null,
        `Экспедитор ${rub(sim.deal.forwarderProfit)} (${pct((sim.deal.forwarderProfit / sim.deal.price) * 100)} цены), ТК ${rub(sim.deal.carrierProfit)} (${pct((sim.deal.carrierProfit / sim.cost) * 100)} к себестоимости)`,
        "прибыль признаётся при доставке",
        "is-final"
      );
    } else {
      step(items, sim.failure.t, "Итог", null, failureText(sim, c), null, "is-bad");
    }
    return items;
  }

  /* «Выезд из города выгрузки окупается?» — проверка схемы перед согласием на одиночный рейс. */
  function exitStep(items, sim, c) {
    const value = positionValue(c.carrierId, c.dest);
    if (!sim.deal || value == null || value >= 0) return;
    step(
      items,
      sim.deal.t,
      "ТК",
      C.carrier,
      `Выезд из ${cityName(c.dest)} не окупается — ищет обратный груз`,
      `ценность города ${rub(value)} ниже нуля: как только рейс назначен, ТК спрашивает экспедиторов о грузах из ${cityName(c.dest)} в города лучше — «ещё в силе? какая ставка?»`
    );
  }

  function ownChronology(items, sim, c) {
    if (!sim.ladder) {
      if (sim.deal) step(items, 0, "ТК", C.carrier, "Везёт своим парком сразу, с нулевой ценой", `убыток — себестоимость ${rub(sim.cost)}`, "is-final");
      else step(items, 0, "Итог", null, failureText(sim, c), null, "is-bad");
      return items;
    }
    const t0 = sim.threshold(0);
    const p0 = sim.price(0);
    if (!sim.deal || sim.deal.t > 1e-9) {
      step(items, 0, "ТК", C.carrier, `Порог ТК ${rub(t0)} выше цены ${rub(p0)} — груз ждёт`, `без A2A: каждый проход сравнивает цену${sim.shift ? ` с поправкой ${signedRub(sim.shift)}` : ""} с порогом машины${sim.shift ? ` ${rub(sim.base(0))}` : ""}, шаг уступки не вычитается`);
    }
    if (sim.deal) {
      const at = sim.deal.t;
      const mg = sim.marginAt(at);
      step(items, at, "ТК", C.carrier, `Цена ${rub(sim.deal.price)} ≥ порога ТК ${rub(sim.threshold(at))} — везёт своим парком`, `маржа машины ${pts(mg.margin)}: направление ${num(mg.direction)}, простой ${signed(-mg.relief)} (${num(c.idle0 + at, 1)} ч), цепочка ${signed(mg.chain)}${sim.shift ? `; порог машины ${rub(sim.base(at))}, поправка на ценность города ${signedRub(sim.shift)}` : ""}`);
      exitStep(items, sim, c);
      step(items, at, "Итог", null, `ТК ${rub(sim.deal.carrierProfit)} (${pct((sim.deal.carrierProfit / sim.cost) * 100)} к себестоимости)`, "общий лот разыгрывается так же: побеждает самая ранняя погрузка среди ТК, у которых цена проходит порог", "is-final");
    } else {
      step(items, sim.failure.t, "Итог", null, failureText(sim, c), null, "is-bad");
    }
    return items;
  }

  function renderChronology(sim, c) {
    const host = $("#chronology");
    host.replaceChildren();
    const items = chronology(sim, c).sort((a, b) => a.t - b.t);
    for (const item of items) {
      const who = html("span", { className: "who" });
      if (item.color) who.append(html("i", { style: { background: item.color } }));
      who.append(item.who);
      const what = html("span", { className: "what" }, item.text);
      if (item.small) what.append(html("small", {}, item.small));
      host.append(html("li", { className: item.cls || null }, html("span", { className: "when" }, wall(sim, Math.max(0, item.t))), who, what));
    }
  }

  /* ---------- карта направлений ---------- */

  /* Расходящаяся шкала поправки: оранжевый — рейс в город хуже (дороже), зелёный — в город лучше (дешевле). */
  const DIVERGE = ["#b4571f", "#d98c4a", "#2a3644", "#2f8f6d", "#1b6a50"];
  const DIVERGE_INK = ["#ffffff", "#0b0b0b", "#e7eef4", "#ffffff", "#ffffff"];
  const BINS = {
    hours: { edges: [0, 1, 3, 6, 10, 20], labels: ["0 ч", "1–2", "3–5", "6–9", "10–19", "20+ ч"] },
    forwarder: { edges: [-Infinity, 5, 10, 15, 20, 25], labels: ["< 5 %", "5–10", "10–15", "15–20", "20–25", "25+ %"] },
    carrier: { edges: [-Infinity, 5, 10, 15, 20, 25], labels: ["< 5 %", "5–10", "10–15", "15–20", "20–25", "25+ %"] },
    shift: {
      edges: [-Infinity, -20000, -5000, 5000, 20000],
      labels: ["дороже на 20+ тыс.", "дороже на 5–20 тыс.", "в пределах ±5 тыс.", "дешевле на 5–20 тыс.", "дешевле на 20+ тыс."],
      ramp: DIVERGE,
      ink: DIVERGE_INK,
    },
  };

  function binOf(metric, value) {
    const edges = BINS[metric].edges;
    let index = 0;
    for (let i = 0; i < edges.length; i += 1) if (value >= edges[i]) index = i;
    return index;
  }

  function cellValue(metric, sim) {
    if (metric === "shift") return sim.shift;
    if (!sim.deal) return null;
    if (metric === "hours") return sim.deal.t;
    if (metric === "forwarder") return (sim.deal.forwarderProfit / sim.deal.price) * 100;
    return (sim.deal.carrierProfit / sim.deal.cost) * 100;
  }

  function cellText(metric, value) {
    if (metric === "hours") return value < 1e-9 ? "0" : num(value, value < 10 ? 1 : 0);
    if (metric === "shift") return (value > 0 ? "+" : value < 0 ? "−" : "") + num(Math.abs(value) / 1000, 0);
    return num(value, 0);
  }

  function renderHeatmap(c) {
    const host = $("#heatmap");
    host.replaceChildren();
    const select = $("#hm-metric");
    select.querySelector('option[value="forwarder"]').disabled = c.channel === "own";
    if (c.channel === "own" && select.value === "forwarder") select.value = "carrier";
    const metric = select.value;
    const ramp = BINS[metric].ramp || RAMP;
    const ink = BINS[metric].ink || RAMP_INK;
    const cities = state.data.cities;
    $("#heatmap-note").textContent = `${c.carrierId}, машина в городе погрузки, простой ${num(c.idle0)} ч, рейсов не домой ${c.away}, рост ${num(ladderInput(c).stepPct, 2)} % за ${num(state.data.cargo.ladder_step_hours)} ч, параметры — как выше · клик — открыть направление`;
    host.append(html("div", { className: "hm-corner" }, "откуда ↓ куда →"));
    for (const item of cities) host.append(html("div", { className: "hm-head hm-col" }, item.name));
    for (const from of cities) {
      host.append(html("div", { className: "hm-head" }, from.name));
      for (const to of cities) {
        if (from.code === to.code) {
          host.append(html("div", { className: "hm-self" }));
          continue;
        }
        const lane = laneOf(from.code, to.code);
        const sim = M.simulate(buildInput(c, from.code, to.code, { truckCity: from.code, noSamples: true }));
        const value = cellValue(metric, sim);
        const cell = html("button", { type: "button", className: "hm-cell" });
        if (value == null) {
          cell.classList.add("hm-none");
          cell.style.background = "#243140";
          cell.textContent = sim.failure && sim.failure.kind === "late" ? "поздно" : sim.failure && sim.failure.kind === "gap" ? "нет ATI" : "—";
        } else {
          const bin = binOf(metric, value);
          cell.style.background = ramp[bin];
          cell.style.color = ink[bin];
          cell.textContent = cellText(metric, value);
        }
        if (from.code === c.origin && to.code === c.dest) cell.classList.add("is-on");
        const label = `${from.name} → ${to.name}`;
        cell.setAttribute("aria-label", `${label}: ${value == null ? "нет сделки" : cellText(metric, value)}`);
        const tip = (event) => {
          const rect = cell.getBoundingClientRect();
          tooltip.show(event && event.clientX != null ? event.clientX : rect.right, event && event.clientY != null ? event.clientY : rect.top + rect.height / 2, (node) => {
            ttHead(node, `${label} · ${lane.km} км`);
            if (sim.ladder) ttRow(node, rub(sim.ladder.average), "средняя ATI", C.muted);
            ttRow(node, rub(sim.cost), "себестоимость", C.cost);
            const ask = sim.quote ? sim.quote.rate : sim.threshold(0);
            ttRow(node, rub(ask), sim.ladder ? `порог ТК (${pct((ask / sim.ladder.average) * 100, 0)} средней)` : "порог ТК", C.carrier);
            if (sim.shift) ttRow(node, signedRub(sim.shift), `поправка на ценность города, порог машины ${rub(sim.base(sim.quote ? sim.quote.t : 0))}`, C.muted);
            if (sim.deal) {
              ttRow(node, duration(sim.deal.t), sim.deal.t < 1e-9 ? "сделка без ожидания" : "ожидание сделки", null);
              if (c.channel === "forwarder") ttRow(node, rub(sim.deal.forwarderProfit), `экспедитор, ${pct((sim.deal.forwarderProfit / sim.deal.price) * 100)}`, C.forwarder);
              ttRow(node, rub(sim.deal.carrierProfit), `ТК, ${pct((sim.deal.carrierProfit / sim.deal.cost) * 100)}`, C.carrier);
            } else {
              ttFoot(node, failureText(sim, { ...c, origin: from.code, dest: to.code, truckCity: from.code }));
            }
          });
        };
        cell.addEventListener("pointermove", tip);
        cell.addEventListener("focus", () => tip(null));
        cell.addEventListener("pointerleave", () => tooltip.hide());
        cell.addEventListener("blur", () => tooltip.hide());
        cell.addEventListener("click", () => {
          $("#f-origin").value = from.code;
          $("#f-dest").value = to.code;
          tooltip.hide();
          render();
          $(".margin-scroll").scrollTo({ top: 0, behavior: "smooth" });
        });
        host.append(cell);
      }
    }
    const legend = $("#heatmap-legend");
    legend.replaceChildren();
    BINS[metric].labels.forEach((text, i) => {
      legend.append(html("span", { className: "item" }, html("span", { className: "swatch", style: { background: ramp[i] } }), text));
    });
    if (metric !== "shift") legend.append(html("span", { className: "item" }, html("span", { className: "swatch", style: { background: "#243140" } }), "— сделки нет"));
    legend.append(
      html("span", { className: "item" }, metric === "hours" ? "больше часов ожидания — светлее" : metric === "shift" ? "тыс. ₽; минус — рейс в город хуже, ТК просит дороже" : "больше маржа — светлее")
    );
  }

  /* ---------- ценность городов ---------- */

  function positions() {
    return state.data.positions;
  }

  function positionCarrier(id) {
    const rows = positions().carriers;
    return rows.find((row) => row.id === id) || rows[0] || null;
  }

  function positionValue(carrierId, code) {
    const row = positions().carriers.find((item) => item.id === carrierId);
    if (!row) return null;
    const value = row.values[code];
    return value == null ? null : value;
  }

  /* Число города в самом пересчёте. Есть и у города без своей оценки: в ценность соседей
     (рейс туда и порожний перегон) оно входит, хотя решения ТК такой город не оценивают. */
  function positionEstimate(carrierId, code) {
    const row = positions().carriers.find((item) => item.id === carrierId);
    if (!row) return null;
    const value = row.estimates[code];
    return value == null ? null : value;
  }

  function positionCity(code) {
    return positions().cities.find((row) => row.code === code) || null;
  }

  /* Слагаемые ценности по одному направлению этой ТК: как в rules.position_values. Ставка
     направления — средняя ATI × доля, которую ТК ждёт получить за рейс (по её сделкам). */
  function positionTerms(carrier, from, to) {
    const lane = laneOf(from, to);
    if (!lane) return null;
    const rate = lane.average_rub == null ? null : lane.average_rub * (carrier.rate_factor ?? 1);
    const horizon = positions().horizon;
    const estimate = positionEstimate(carrier.id, to);
    const tail = estimate == null ? null : horizon * estimate;
    const loaded = M.loadedCost(carrier.cost_rub_per_km, lane.km);
    const empty = M.emptyCost(carrier.empty_cost_rub_per_km, lane.km);
    return {
      lane,
      weight: lane.cargo_weight,
      loaded,
      empty,
      rate,
      profit: rate == null ? null : rate - loaded,
      load: rate == null || tail == null ? null : rate - loaded + tail,
      move: tail == null ? null : -empty + tail,
    };
  }

  function positionRows(carrier, from) {
    return state.data.cities
      .filter((item) => item.code !== from)
      .map((item) => ({ to: item.code, terms: positionTerms(carrier, from, item.code) }))
      .filter((row) => row.terms);
  }

  /* Направления, которые входят в среднюю выгоду груза: со средней ATI и весом. Если веса нет
     ни у одного такого направления, они считаются поровну — как в rules.position_table. */
  function positionLoads(carrier, from) {
    const rows = positionRows(carrier, from).filter((row) => row.terms.lane.average_rub != null);
    return rows.some((row) => row.terms.weight > 0) ? rows.filter((row) => row.terms.weight > 0) : rows;
  }

  /* Лучшее направление из города: "load" — среди грузов, "move" — среди порожних перегонов. */
  function positionBest(carrier, from, key) {
    let best = null;
    for (const row of key === "load" ? positionLoads(carrier, from) : positionRows(carrier, from)) {
      if (row.terms[key] == null) continue;
      if (best === null || row.terms[key] > best.terms[key]) best = row;
    }
    return best;
  }

  /* Поправка плеча по ценностям прогона; доля — из прогона или, для «что если», со страницы. */
  function positionShift(carrier, start, dest, share = carrier.share_pct) {
    if (start === dest) return 0;
    return M.positionShift(positionValue(carrier.id, start), positionValue(carrier.id, dest), share);
  }

  /* Поправка плеча выбранной ТК с долей со страницы: от города, где машина стоит, до выгрузки. */
  function legShift(c, start, dest) {
    const carrier = positions().carriers.find((row) => row.id === c.carrierId);
    if (!carrier) return 0;
    return positionShift(carrier, start, dest, c.params.position_value_share_pct);
  }

  function positionTip(carrier, item, value) {
    const city = positionCity(item.code);
    const load = positionBest(carrier, item.code, "load");
    const move = positionBest(carrier, item.code, "move");
    const estimate = positionEstimate(carrier.id, item.code);
    return (node) => {
      ttHead(node, `${item.name} · ${carrier.id}`);
      ttRow(node, value == null ? "нет оценки" : rub(value), "ценность города", C.carrier);
      if (value == null && estimate != null) {
        ttRow(node, rub(estimate), "число пересчёта: в ценность соседей входит, решения ТК город не оценивают", C.muted);
      }
      if (city) {
        ttRow(node, num(city.chance, 2), `шанс груза = min(1, вывоз ${num(city.outgoing, 0)} / ввоз ${num(city.incoming, 0)})`, C.muted);
      }
      if (load) {
        ttRow(node, rub(load.terms.load), `лучший груз: ${cityName(load.to)}, ожидаемая ставка ${rub(load.terms.rate)} − ${rub(load.terms.loaded)} + ${num(positions().horizon, 2)} × ценность`, C.price);
      }
      if (move) {
        ttRow(node, rub(move.terms.move), `лучший перегон: ${cityName(move.to)}, −${rub(move.terms.empty)} + ${num(positions().horizon, 2)} × ценность`, C.cost);
      }
      ttFoot(node, `₽/км ТК: ${num(carrier.cost_rub_per_km, 2)} гружёный, ${num(carrier.empty_cost_rub_per_km, 2)} порожний · ${positions().rounds} шагов пересчёта`);
    };
  }

  function renderPositions(c) {
    const pos = positions();
    const carriers = pos.carriers;
    const selected = positionCarrier(c.carrierId);
    const host = $("#positions");
    host.replaceChildren();
    if (!carriers.length) {
      host.append(html("p", { className: "mg-empty" }, "Ценности городов нет: у ТК не задана себестоимость ₽/км."));
      $("#pos-note").textContent = "";
      $("#pos-formula").replaceChildren();
      $("#pos-lanes").replaceChildren();
      return;
    }
    $("#pos-note").textContent = `ожидаемая прибыль машины, которая освободилась в городе · числа прогона, страница их не пересчитывает · вес следующего рейса ${num(pos.horizon, 2)}, ${pos.rounds} шагов`;
    const table = html("table");
    const head = html("tr", {}, html("th", {}, "Город"));
    for (const row of carriers) {
      head.append(html("th", { className: row.id === selected.id ? "is-on" : null }, `${row.id}, ₽`));
    }
    head.append(html("th", {}, "Грузов из города"), html("th", {}, "Грузов в город"), html("th", {}, "Шанс груза p"));
    table.append(html("thead", {}, head));
    const body = html("tbody");
    const order = state.data.cities.slice().sort((a, b) => {
      const va = positionValue(selected.id, a.code);
      const vb = positionValue(selected.id, b.code);
      if (va == null) return vb == null ? 0 : 1;
      if (vb == null) return -1;
      return vb - va;
    });
    for (const item of order) {
      const city = positionCity(item.code);
      const row = html("tr", {}, html("td", {}, item.name + (item.code === c.truckCity ? " · машина здесь" : item.code === c.dest ? " · выгрузка" : "")));
      for (const carrier of carriers) {
        const value = positionValue(carrier.id, item.code);
        const classes = ["pos-value"];
        if (carrier.id === selected.id) classes.push("is-on");
        if (value != null && value < 0) classes.push("is-bad");
        const cell = html("td", { className: classes.join(" "), tabindex: "0" }, value == null ? "нет оценки" : rub(value));
        const build = positionTip(carrier, item, value);
        const tip = (event) => {
          const rect = cell.getBoundingClientRect();
          const x = event && event.clientX != null ? event.clientX : rect.right;
          const y = event && event.clientY != null ? event.clientY : rect.top + rect.height / 2;
          tooltip.show(x, y, build);
        };
        cell.addEventListener("pointermove", tip);
        cell.addEventListener("focus", () => tip(null));
        cell.addEventListener("pointerleave", () => tooltip.hide());
        cell.addEventListener("blur", () => tooltip.hide());
        row.append(cell);
      }
      row.append(
        html("td", {}, city ? num(city.outgoing, 0) : "—"),
        html("td", {}, city ? num(city.incoming, 0) : "—"),
        html("td", {}, city ? num(city.chance, 2) : "—")
      );
      body.append(row);
    }
    table.append(body);
    host.append(table);
    renderPositionFormula(c, selected);
    renderPositionLanes(selected);
  }

  function renderPositionFormula(c, carrier) {
    const pos = positions();
    const node = $("#pos-formula");
    node.replaceChildren();
    node.append(
      html("b", {}, carrier.id),
      `: ${num(carrier.cost_rub_per_km, 2)} ₽/км гружёного, ${num(carrier.empty_cost_rub_per_km, 2)} ₽/км порожнего, учёт ценности города ${pct(carrier.share_pct, 0)} · ожидаемая ставка ТК — ${num(carrier.rate_factor ?? 1, 2)} средней ATI (по её сделкам в прогоне) · средние ATI — тент, ${num(pos.weight_t)} т, те же, что в лестнице · веса направлений — число грузов за месяц.`
    );
    const start = c.truckCity;
    const share = c.params.position_value_share_pct;
    const shift = positionShift(carrier, start, c.dest, share);
    const from = positionValue(carrier.id, start);
    const to = positionValue(carrier.id, c.dest);
    const shareNote = Math.abs(share - carrier.share_pct) > 1e-9 ? ` (на странице; в прогоне ${pct(carrier.share_pct, 0)})` : "";
    node.append(html("br"));
    if (from == null || to == null) {
      node.append(`Поправка выбранного рейса ${cityName(start)} → ${cityName(c.dest)}: нет — у города нет оценки.`);
    } else if (share <= 0) {
      node.append(`Поправка выбранного рейса ${cityName(start)} → ${cityName(c.dest)}: нет — учёт ценности города 0 %${shareNote}.`);
    } else {
      node.append(
        `Поправка выбранного рейса ${cityName(start)} → ${cityName(c.dest)}: ${pct(share, 0)}${shareNote} × (${rub(to)} − ${rub(from)}) = `,
        html("b", {}, signedRub(shift)),
        shift < 0 ? " — рейс в город хуже, ТК просит дороже на эту сумму." : shift > 0 ? " — рейс в город лучше, ТК согласна дешевле на эту сумму." : " — города равны."
      );
    }
    node.append(html("br"), "Поправка — оценка, не деньги: порог ТК на графиках выше считается с ней, как в прогоне, а в ставку сделки и прибыль она не входит. Город ниже нуля — тупик: после брони рейса туда ТК сразу ищет обратный груз.");
    node.append(
      html("br"),
      "В прогоне к ней добавляется поправка на скопление машин: стоимость ожидания груза в городе стоянки минус в городе выгрузки, по очереди своих машин ТК в этот час. Страница её не считает."
    );
  }

  function renderPositionLanes(carrier) {
    const host = $("#pos-lanes");
    host.replaceChildren();
    const horizon = positions().horizon;
    const table = html("table");
    table.append(
      html(
        "thead",
        {},
        html(
          "tr",
          {},
          html("th", {}, "Откуда"),
          html("th", {}, "Куда"),
          html("th", {}, "км"),
          html("th", {}, "Грузов за месяц"),
          html("th", {}, "Средняя ATI"),
          html("th", {}, "Ожидаемая ставка ТК"),
          html("th", {}, "Гружёное плечо"),
          html("th", {}, "Прибыль плеча"),
          html("th", {}, `Груз: прибыль + ${num(horizon, 2)} × ценность`),
          html("th", {}, "Порожнее плечо"),
          html("th", {}, `Перегон: −порожнее + ${num(horizon, 2)} × ценность`)
        )
      )
    );
    const body = html("tbody");
    for (const from of state.data.cities) {
      const best = {
        load: positionBest(carrier, from.code, "load"),
        move: positionBest(carrier, from.code, "move"),
      };
      for (const row of positionRows(carrier, from.code)) {
        const terms = row.terms;
        const isBest = (best.load && best.load.to === row.to) || (best.move && best.move.to === row.to);
        body.append(
          html(
            "tr",
            { className: isBest ? "is-deal" : null },
            html("td", {}, from.name),
            html("td", {}, cityName(row.to)),
            html("td", {}, num(terms.lane.km, 0)),
            html("td", {}, num(terms.weight, 0)),
            html("td", {}, terms.lane.average_rub == null ? "нет ATI" : rub(terms.lane.average_rub)),
            html("td", {}, terms.rate == null ? "—" : rub(terms.rate)),
            html("td", {}, rub(terms.loaded)),
            html("td", {}, terms.profit == null ? "—" : rub(terms.profit)),
            html("td", {}, terms.load == null ? "—" : rub(terms.load)),
            html("td", {}, rub(terms.empty)),
            html("td", {}, terms.move == null ? "—" : rub(terms.move))
          )
        );
      }
    }
    table.append(body);
    host.append(table);
  }

  /* ---------- круг ---------- */

  function roundRateKey(c, pickup, drop) {
    return `${c.origin}>${c.dest}>${pickup}>${drop}>${c.carrierId}`;
  }

  function renderRound(sim, c) {
    const unload = c.dest;
    const originSelect = $("#rt-origin");
    const destSelect = $("#rt-dest");
    const prevDrop = destSelect.value;
    const pickup = state.roundPickup && state.data.cities.some((item) => item.code === state.roundPickup) ? state.roundPickup : unload;
    originSelect.replaceChildren();
    for (const item of state.data.cities) originSelect.append(option(item.code, item.name));
    originSelect.value = pickup;
    destSelect.replaceChildren();
    for (const item of state.data.cities) {
      if (item.code === pickup) continue;
      destSelect.append(option(item.code, item.name));
    }
    const dropOk = prevDrop && prevDrop !== pickup && [...destSelect.options].some((item) => item.value === prevDrop);
    destSelect.value = dropOk ? prevDrop : c.origin !== pickup ? c.origin : destSelect.options[0].value;
    const drop = destSelect.value;
    const d = state.data;
    const carrier = company(c.carrierId);
    const lane = laneOf(pickup, drop);
    const lane1 = laneOf(c.origin, c.dest);
    const negotiate = c.channel === "forwarder";
    /* Первое плечо — этот груз: ставка, себестоимость и поправка из расчёта выше. */
    const c1 = sim.cost;
    const r1 = sim.deal ? sim.deal.rate : sim.quote ? sim.quote.rate : sim.threshold(0);
    const s1 = sim.shift;
    /* Второе плечо: машина стоит в городе выгрузки первого, поправка — от него до выгрузки второго. */
    const s2 = legShift(c, unload, drop);
    const deadheadKm = kmBetween(unload, pickup);
    const km2 = lane ? lane.km : 0;
    const loaded2 = lane ? M.loadedCost(carrier.cost_rub_per_km, lane.km) : 0;
    const empty2 = M.emptyCost(carrier.empty_cost_rub_per_km, deadheadKm);
    const c2 = loaded2 + empty2;
    const startPrice = lane && lane.average_rub != null ? M.makeLadder(lane.average_rub, 0, d.ladder.start_delta).start : c2;
    const key = roundRateKey(c, pickup, drop);
    const rateInput = $("#rt-rate");
    if (!state.roundRate.has(key)) state.roundRate.set(key, startPrice);
    rateInput.value = state.roundRate.get(key);
    const r2 = Math.max(0, finite(rateInput.value, startPrice));
    const thr = c.tuning.round_trip_margin_pct;
    const lift = carrier.second_leg_profit_lift_pct == null ? 0 : carrier.second_leg_profit_lift_pct;
    /* В правила круга ставки входят вместе с поправками плеч. */
    const felt1 = r1 + s1;
    const felt2 = r2 + s2;
    const pairMin = Math.max(0, M.minimumSecondLegRate(felt1, c2, c1, thr, lift) - s2);
    /* Маршрут целиком — до конца выгрузки второго плеча. Начало — момент сделки: на нём ТК заново
     * проверяет круг и строит план от свободной машины (dependent_pair_cargo, since = _free_at).
     * Сделки нет — момент, когда ТК назвала ставку. */
    const since = sim.deal ? sim.deal.t : sim.quote ? sim.quote.t : 0;
    const legOpts = { speedKmh: d.movement.speed_kmh, dwellHours: d.movement.load_unload_hours };
    const leg1 = M.planLeg(sim.clock, since, { deadheadKm: kmBetween(c.truckCity, c.origin), loadedKm: lane1 ? lane1.km : 0, ...legOpts });
    const leg2 = M.planLeg(sim.clock, leg1.unloadEnd, { deadheadKm, loadedKm: km2, ...legOpts });
    const days = Math.max(0, (sim.clock.calendarHours(leg2.unloadEnd, true) - sim.clock.calendarHours(since)) / 24);
    const idleAt = c.idle0 + since;
    const norm = M.dayNorm(c.params.route_day_min, c.params.route_day_wait_hours, idleAt);
    const dayFloor = Math.max(0, M.minimumDayRate(c2, felt1 - c1, days, norm) - s2);
    const named = Math.max(pairMin, dayFloor);
    const away = M.secondLegAwayTrips(unload, carrier.home, c.away);
    const m2 = M.truckMargin({ origin: pickup, dest: drop, home: carrier.home, tuning: c.tuning, awayTrips: away }, c.idle0, negotiate);
    const single = Math.max(0, M.minimumRate(c2, m2.margin) - s2);
    const combined = ((felt1 + felt2 - c1 - c2) / (c1 + c2)) * 100;
    const mathClears = M.combinedMarginClears(felt1, felt2, c1, c2, thr);
    const covers = felt2 + 1e-6 >= c2;
    const without = felt1 - c1;
    const needProfit = without * (1 + lift / 100);
    const roundProfit = felt1 + felt2 - c1 - c2;
    const lifts = roundProfit + 1e-6 >= needProfit;
    const rulesOk = M.roundPairAllowed(felt1, felt2, c1, c2, thr, lift);
    const score = M.routeScore({
      moneyRub: r1 + r2 - c1 - c2,
      positionRub: s1 + s2,
      days,
      emptyKm: leg1.deadheadKm + deadheadKm,
      loadedKm: leg1.loadedKm + km2,
    });
    const normOk = score.clears(norm);
    const clears = rulesOk && normOk;
    const emptyNote = deadheadKm
      ? `порожний до второго плеча ${num(deadheadKm, 0)} км × ${num(carrier.empty_cost_rub_per_km, 2)} ₽/км = ${rub(empty2)}, он в себестоимости и в прибыли`
      : `погрузка в ${cityName(unload)}, порожнего до второго плеча нет`;
    const shiftNote1 = s1 ? `, поправка ${signedRub(s1)}` : "";
    $("#round-note").textContent = `первое плечо — этот груз: ставка ${rub(r1)}${sim.deal ? "" : " (порог ТК, сделки нет)"}, себестоимость ${rub(c1)}${shiftNote1}; ${emptyNote}`;

    const host = $("#roundtrip");
    host.replaceChildren();
    const rows = [
      { name: "Себестоимость второго плеча", value: c2, color: C.cost },
      { name: `Минимум по правилам круга (+${num(lift)} % к прибыли)`, value: pairMin, color: C.carrier },
    ];
    if (norm > 0) rows.push({ name: `Минимум по норме ${compactRub(norm)} ₽ на машино-день`, value: dayFloor, color: C.amber });
    rows.push({ name: "Порог одного рейса", value: single, color: C.carrier });
    const width = Math.max(420, host.clientWidth);
    const rowH = 30;
    const m = { l: 250, r: 120, t: 22, b: 24 };
    const height = m.t + m.b + rows.length * rowH;
    const iw = width - m.l - m.r;
    const hi = Math.max(r2, ...rows.map((row) => row.value)) * 1.05 || 1;
    const ticks = niceTicks(0, hi, 4);
    const top = ticks[ticks.length - 1];
    const x = (v) => m.l + (v / top) * iw;
    const root = svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": rows.map((row) => `${row.name} ${rub(row.value)}`).join(", ") + `, ставка второго плеча ${rub(r2)}` });
    for (const tick of ticks) {
      root.append(svg("line", { x1: x(tick), x2: x(tick), y1: m.t - 6, y2: height - m.b, stroke: C.grid, "stroke-width": 1 }));
      root.append(svg("text", { x: x(tick), y: height - 6, "text-anchor": "middle", class: "tick" }, compactRub(tick)));
    }
    rows.forEach((row, i) => {
      const cy = m.t + i * rowH + rowH / 2;
      root.append(svg("text", { x: m.l - 10, y: cy + 4, "text-anchor": "end" }, row.name));
      root.append(svg("rect", { x: m.l, y: cy - 8, width: Math.max(1, x(row.value) - m.l), height: 16, rx: 4, fill: row.color }));
      const end = x(row.value);
      const near = Math.abs(end - x(r2)) < 72 && row.value <= r2;
      root.append(svg("text", { x: (near ? x(r2) : end) + 6, y: cy + 4, class: "ink" }, rub(row.value)));
    });
    const rx = x(r2);
    root.append(svg("line", { x1: rx, x2: rx, y1: m.t - 10, y2: height - m.b, stroke: C.price, "stroke-width": 2 }));
    root.append(svg("text", { x: rx + 4, y: m.t - 10, class: "strong" }, `ставка второго плеча ${rub(r2)}`));
    host.append(root);

    const text = $("#roundtrip-text");
    const withShift = (rate, shift) => (shift ? `${rub(rate)} ${shift < 0 ? "−" : "+"} ${rub(Math.abs(shift))}` : rub(rate));
    text.replaceChildren(
      "Общая маржа пары = (",
      html("b", {}, withShift(r1, s1)),
      " + ",
      html("b", {}, withShift(r2, s2)),
      ` − ${rub(c1)} − ${rub(c2)}) / ${rub(c1 + c2)} = `,
      html("b", {}, pct(combined, 2)),
      clears
        ? ` > ${num(thr)} % — пара проходит.`
        : rulesOk && !normOk
          ? ` > ${num(thr)} % и правила круга пройдены, но маршрут даёт ${rub(score.dayRub)} на машино-день при норме ${rub(norm)} — пару не берём.`
          : mathClears && !covers
            ? ` > ${num(thr)} %, но обратное плечо с поправкой ниже своей себестоимости — пару не берём.`
            : mathClears && covers && !lifts
              ? ` > ${num(thr)} % и плечо на себестоимости, но прибыль круга ${rub(roundProfit)} меньше ${rub(needProfit)} — пару не берём.`
              : ` — не больше ${num(thr)} %, пары нет.`
    );
    if (s1 || s2) text.append(" Ставки плеч входят в правила круга вместе с поправками на ценность города; деньги ТК считаются без них.");
    if (empty2 > 0) {
      text.append(
        ` Себестоимость второго плеча ${rub(c2)} = гружёное ${rub(loaded2)} + порожний до погрузки ${rub(empty2)}. Прибыль второго плеча ${rub(r2 - c2)} уже без этого пробега.`
      );
    }
    if (mathClears && !covers) text.append(" Обратное плечо должно покрывать свою себестоимость. Исходящее может быть ниже.");
    if (mathClears && covers && !lifts) {
      text.append(
        ` К ${rub(without)} прибыли без второго плеча ${num(lift)} % — это ещё ${rub(needProfit - without)}: ставка не останавливается на себестоимости.`
      );
    }
    text.append(
      ` ТК назовёт за второе плечо `,
      html("b", {}, rub(named)),
      named <= 0 ? " — поправка покрыла правила целиком, подойдёт любая ставка." : dayFloor > pairMin ? " — держит норма на машино-день, а не правила круга." : norm > 0 ? " — держат правила круга, норма ниже." : " — по правилам круга, нормы нет."
    );
    if (clears && r2 < single) text.append(` Одним рейсом второе плечо не прошло бы: порог ТК ${rub(single)} (маржа машины ${pts(m2.margin)}).`);

    /* Маршрут целиком: по нему ТК выбирает между кругами и проверяет норму. */
    const route = $("#roundtrip-route");
    const totalKm = score.emptyKm + score.loadedKm;
    const cell = (label, value, sub, bad) => {
      const node = html("span", {}, html("b", { className: bad ? "is-bad" : null }, value), label);
      if (sub) node.append(html("small", {}, sub));
      return node;
    };
    const normNote = c.params.route_day_min > 0
      ? norm < c.params.route_day_min - 1e-9
        ? `норма ${rub(c.params.route_day_min)} × (1 − ${num(idleAt, 1)} ч / ${num(c.params.route_day_wait_hours)} ч простоя) = ${rub(norm)}`
        : `норма ${rub(norm)}${c.params.route_day_wait_hours > 0 ? `, снижается за ${num(c.params.route_day_wait_hours)} ч простоя` : ""}`
      : "нормы нет";
    route.replaceChildren(
      cell("деньги маршрута", rub(score.moneyRub), "ставки − себестоимость обоих плеч и подгонов"),
      cell("поправка на ценность города", signedRub(score.positionRub), `конец маршрута ${cityName(drop)}, старт ${cityName(c.truckCity)}`),
      cell("машино-дней", num(score.days, 1), `${sim.deal ? "сделка" : "ставка"} ${wall(sim, since)} → ${wall(sim, leg2.unloadEnd, true)}, календарных суток`),
      cell("на машино-день", rub(score.dayRub), normNote, !normOk),
      cell("порожний пробег", pct(score.emptyShare * 100, 0), `${num(score.emptyKm, 0)} из ${num(totalKm, 0)} км`)
    );
  }

  /* ---------- сборка ---------- */

  function renderNotes(c) {
    const d = state.data;
    const lane = laneOf(c.origin, c.dest);
    const carrier = company(c.carrierId);
    const forwarder = company(c.forwarderId);
    const eligible = liftEligible(lane);
    const lift = $("#f-lift");
    lift.max = forwarder.policy.margin_lift_max_pct;
    lift.disabled = !eligible;
    $("#f-lift-out").textContent = eligible ? `${lift.value}` : "нет";
    const mean = d.mean_spread_rub_per_km;
    const laneNote = $("#f-lane-note");
    laneNote.replaceChildren(html("b", {}, `${lane.km} км`), " по сценарию");
    if (lane.average_rub != null) {
      laneNote.append(` · средняя ATI ${rub(lane.average_rub)} (${num(lane.average_rub / lane.km, 1)} ₽/км)`);
    } else {
      laneNote.append(" · средней ATI нет");
    }
    if (lane.spread_rub_per_km != null && mean != null) {
      laneNote.append(` · разброс ${num(lane.spread_rub_per_km, 1)} ₽/км, средний ${num(mean, 1)}: ${eligible ? "шире — экспедитор поднимает маржу на 0…" + num(forwarder.policy.margin_lift_max_pct) + " п. п." : "подъёма маржи нет"}`);
    }
    const deadhead = kmBetween(c.truckCity, c.origin);
    $("#f-carrier-note").replaceChildren(
      html("b", {}, `${num(carrier.cost_rub_per_km, 2)} ₽/км`),
      ` · дом ${cityName(carrier.home)} · рейс ${directionText(c.origin, c.dest, carrier.home)} · порожний пробег ${deadhead} км × ${num(carrier.empty_cost_rub_per_km, 2)} ₽/км`
    );
    const live = { ...carrier.tuning, ...(carrier.params || {}) };
    const mine = { ...c.tuning, ...c.params };
    const changed = Object.keys(live).some((key) => Math.abs(live[key] - mine[key]) > 1e-9);
    $("#t-note").textContent = changed
      ? "Числа изменены только на этой странице — прогон их не видит."
      : `Текущие числа ${carrier.id} в прогоне.${carrier.id === "ТК1" ? " Их может переписать дневной агент в 18:00." : ""}`;
    for (const node of document.querySelectorAll("[data-forwarder]")) node.hidden = c.channel !== "forwarder";
  }

  function render() {
    if (!state.data) return;
    const c = readControls();
    if (c.origin === c.dest) {
      const other = state.data.cities.find((item) => item.code !== c.origin);
      $("#f-dest").value = other.code;
      c.dest = other.code;
    }
    state.controls = c;
    renderNotes(c);
    const sim = M.simulate(buildInput(c, c.origin, c.dest));
    state.sim = sim;
    renderKpis(sim, c);
    renderLegend(sim, c);
    renderTimeline(sim, c);
    renderTable(sim, c);
    renderSplit(sim, c);
    renderWaterfall(sim, c, defaultMoment(sim));
    renderChronology(sim, c);
    renderHeatmap(c);
    renderPositions(c);
    renderRound(sim, c);
    writeQuery(c);
  }

  function bind() {
    const form = $("#margin-controls");
    form.addEventListener("submit", (event) => event.preventDefault());
    form.addEventListener("input", (event) => {
      if (event.target.id === "f-lift") $("#f-lift-out").textContent = event.target.value;
    });
    form.addEventListener("change", (event) => {
      if (event.target.id === "f-carrier") resetTuning();
      render();
    });
    $("#t-reset").addEventListener("click", () => {
      resetTuning();
      render();
    });
    $("#hm-metric").addEventListener("change", () => renderHeatmap(state.controls));
    $("#rt-origin").addEventListener("change", () => {
      const c = state.controls;
      const value = $("#rt-origin").value;
      state.roundPickup = value === c.dest ? null : value;
      renderRound(state.sim, c);
    });
    $("#rt-dest").addEventListener("change", () => renderRound(state.sim, state.controls));
    $("#rt-rate").addEventListener("change", () => {
      const c = state.controls;
      const key = roundRateKey(c, $("#rt-origin").value, $("#rt-dest").value);
      state.roundRate.set(key, Math.max(0, finite($("#rt-rate").value, 0)));
      renderRound(state.sim, c);
    });
    $("#rt-reset").addEventListener("click", () => {
      const c = state.controls;
      state.roundRate.delete(roundRateKey(c, $("#rt-origin").value, $("#rt-dest").value));
      renderRound(state.sim, c);
    });
    let timer = null;
    window.addEventListener("resize", () => {
      clearTimeout(timer);
      timer = setTimeout(render, 150);
    });
  }

  async function boot() {
    tooltip.node = $("#mg-tooltip");
    try {
      state.data = window.__MARGIN_DATA__ || (await (await fetch("/api/margin-model", { cache: "no-store" })).json());
    } catch (error) {
      const node = $("#margin-error");
      node.textContent = "Сервер недоступен — не удалось загрузить параметры прогона.";
      node.hidden = false;
      return;
    }
    for (const lane of state.data.lanes) state.lanes.set(`${lane.from}>${lane.to}`, lane);
    fillControls();
    applyQuery();
    bind();
    render();
  }

  boot();
})();
