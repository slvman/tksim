const form = document.querySelector("#settings-form");
const { number, numberAt, plural, textAt } = SettingsKit;
let companies = [];

function minutesOf(value) {
  const match = /^([01][0-9]|2[0-3]):([0-5][0-9])$/.exec(value);
  return match ? Number(match[1]) * 60 + Number(match[2]) : null;
}

function clock(minutes) {
  const hours = Math.floor(minutes / 60);
  return `${String(hours).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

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

function dayLength() {
  const start = minutesOf(form.querySelector("[data-key='day.start']").value.trim());
  const end = minutesOf(form.querySelector("[data-key='day.end']").value.trim());
  return start == null || end == null || end <= start ? null : { start, end };
}

function summarizeDay() {
  const day = dayLength();
  const work = document.querySelector("#day-bar .day-work");
  const cut = document.querySelector("#day-bar .day-cut");
  if (!day) {
    work.style.width = "0";
    cut.style.width = "0";
    setSum("#sum-day", ["конец дня должен быть позже начала"]);
    return;
  }
  const cutoff = numberAt(form, "day.dialog_cutoff_min");
  const length = day.end - day.start;
  const quiet = cutoff == null ? 0 : Math.min(cutoff, length);
  const share = (minutes) => `${(minutes / 1440) * 100}%`;
  work.style.left = share(day.start);
  work.style.width = share(length - quiet);
  cut.style.left = share(day.end - quiet);
  cut.style.width = share(quiet);
  setSum("#sum-day", [
    ["", `${clock(day.start)}–${clock(day.end)}`, `, ${number(length / 60, 1)} ч`],
    quiet >= length
      ? "пауза диалогов на весь день"
      : quiet > 0
        ? ["новые диалоги до ", clock(day.end - quiet)]
        : "диалоги до конца дня",
  ]);
}

function summarizeMove() {
  const day = dayLength();
  const km = numberAt(form, "movement.km_per_day");
  const load = numberAt(form, "movement.load_hours");
  const unload = numberAt(form, "movement.unload_hours");
  const empty = numberAt(form, "movement.empty_cost_factor");
  setSum("#sum-move", [
    km != null && day ? ["", `${number(km / ((day.end - day.start) / 60), 1)} км/ч`, " в рабочие часы"] : null,
    load != null && unload != null ? ["погрузка и выгрузка ", `${number(load + unload)} ч`, " на рейс"] : null,
    empty != null ? ["порожний км — ", `${number(empty * 100, 1)} %`, " ₽/км ТК"] : null,
  ]);
}

function summarizeCargo() {
  const carriers = companies.filter((company) => company.kind === "carrier").length;
  const forwarders = companies.filter((company) => company.kind === "forwarder").length;
  const carrierRate = numberAt(form, "cargo.carrier_per_day");
  const forwarderRate = numberAt(form, "cargo.forwarder_per_day");
  const sharedRate = numberAt(form, "cargo.shared_per_day");
  const parts = [
    { label: `у ТК (${carriers})`, value: carrierRate == null ? null : carrierRate * carriers, color: "var(--amber)" },
    {
      label: `у экспедиторов (${forwarders})`,
      value: forwarderRate == null ? null : forwarderRate * forwarders,
      color: "var(--blue)",
    },
    { label: "общих лотов", value: sharedRate, color: "var(--good)" },
  ];
  const bar = document.querySelector("#cargo-mix .mix-bar");
  const legend = document.querySelector("#cargo-mix .mix-legend");
  const known = companies.length > 0 && parts.every((part) => part.value != null);
  const total = known ? parts.reduce((sum, part) => sum + part.value, 0) : null;
  bar.replaceChildren(
    ...(known
      ? parts.map((part) => {
          const item = document.createElement("i");
          item.style.flex = String(part.value);
          item.style.background = part.color;
          return item;
        })
      : []),
  );
  legend.replaceChildren(
    ...(known
      ? parts.map((part) => {
          const item = document.createElement("span");
          const swatch = document.createElement("span");
          swatch.className = "sw";
          swatch.style.background = part.color;
          item.append(swatch, `${number(part.value, 1)} ${part.label}`);
          return item;
        })
      : []),
  );
  const windowMin = numberAt(form, "cargo.load_window_days_min");
  const windowMax = numberAt(form, "cargo.load_window_days_max");
  const expire = numberAt(form, "cargo.expire_days");
  setSum("#sum-cargo", [
    total != null ? ["", `≈ ${number(total, 1)}`, " грузов в сутки"] : null,
    windowMin != null && windowMax != null
      ? windowMin > windowMax
        ? "окно погрузки: «от» больше «до»"
        : ["окно погрузки ", `${windowMin === windowMax ? windowMin : `${windowMin}–${windowMax}`} сут`]
      : null,
    expire != null ? ["снятие через ", `${expire} сут`] : null,
  ]);
}

function summarizeDialogs() {
  const open = numberAt(form, "policy.open_dialogs_max");
  setSum("#sum-dialogs", [
    open != null ? ["лимит открытых диалогов у компании — ", String(open)] : null,
    textAt(form, "policy.start_trucks")?.toLowerCase(),
  ]);
}

function summarizeAgent() {
  const model = textAt(form, "agent.model");
  const temperature = numberAt(form, "agent.temperature");
  const history = numberAt(form, "agent.history_days");
  setSum("#sum-agent", [
    model ? ["", model] : null,
    temperature != null ? `t = ${number(temperature, 2)}` : null,
    history != null ? `история ${history} ${plural(history, "день", "дня", "дней")}` : null,
    "решение в конце дня, действует со следующего",
  ]);
}

function summarize() {
  summarizeDay();
  summarizeMove();
  summarizeCargo();
  summarizeDialogs();
  summarizeAgent();
}

const page = SettingsKit.create({ form, onChange: summarize });
page.setSaveUrl("/api/settings");

async function load() {
  const [settings, defaults, list] = await Promise.all([
    fetch("/api/settings").catch(() => null),
    fetch("/api/settings/defaults").catch(() => null),
    fetch("/api/companies").catch(() => null),
  ]);
  if (list && list.ok) companies = await list.json();
  page.buildNav("system", companies);
  if (!settings || !settings.ok) {
    page.setMessage("Не удалось прочитать настройки", "err");
    return;
  }
  page.fill(await settings.json());
  if (defaults && defaults.ok) page.setDefaults(await defaults.json());
}

load();
