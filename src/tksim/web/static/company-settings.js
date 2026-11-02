const form = document.querySelector("#company-form");
const message = document.querySelector("#settings-message");
const picker = document.querySelector("#company-pick");
const kindLabel = document.querySelector("#company-kind");
const homeSelect = form.querySelector("[data-key='home']");

const match = location.pathname.match(/^\/company\/(.+)\/settings\/?$/);
let companyId = match ? decodeURIComponent(match[1]) : "";

function setMessage(text, ok) {
  message.textContent = text;
  message.classList.toggle("is-ok", ok);
  message.classList.toggle("is-err", !ok);
}

function readInput(input) {
  const kind = input.dataset.type || "text";
  const raw = input.value.trim();
  if (kind === "text") return raw;
  if (raw === "") return null;
  const value = Number(raw);
  if (!Number.isFinite(value)) return raw;
  return value;
}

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

function fillCompanies(companies) {
  const previous = picker.value;
  picker.replaceChildren(
    ...companies.map((company) => {
      const option = document.createElement("option");
      option.value = company.id;
      option.textContent = company.name;
      return option;
    }),
  );
  picker.value = companies.some((company) => company.id === companyId) ? companyId : previous;
}

function showCarrier(isCarrier) {
  for (const node of form.querySelectorAll("[data-carrier]")) {
    const label = node.closest("label") || node;
    label.hidden = !isCarrier;
    if (node instanceof HTMLInputElement) node.disabled = !isCarrier;
  }
}

function fill(data) {
  companyId = data.id;
  kindLabel.textContent = data.kind === "carrier" ? "ТК" : "экспедитор";
  document.title = `tksim · ${data.name}`;
  fillCompanies(data.companies || []);
  fillCities(data.cities || [], data.home);
  showCarrier(data.kind === "carrier");
  for (const input of form.querySelectorAll("[data-key]")) {
    if (input.disabled) continue;
    if (input === homeSelect) continue;
    const value = data[input.dataset.key];
    if (value == null) continue;
    input.value = String(value);
  }
  const pending = data.fleet_pending || [];
  if (pending.length) {
    setMessage(`Сохранено. До сброса ещё в рейсе: ${pending.join(", ")}`, true);
  }
}

async function load(id) {
  const response = await fetch(`/api/companies/${encodeURIComponent(id)}/settings`);
  if (!response.ok) {
    setMessage("Компания не найдена", false);
    return;
  }
  fill(await response.json());
}

async function openFirst() {
  const response = await fetch("/api/companies");
  if (!response.ok) {
    setMessage("Не удалось прочитать компании", false);
    return;
  }
  const companies = await response.json();
  if (!companies.length) {
    setMessage("Нет компаний", false);
    return;
  }
  location.replace(`/company/${encodeURIComponent(companies[0].id)}/settings`);
}

picker.addEventListener("change", () => {
  if (!picker.value || picker.value === companyId) return;
  location.assign(`/company/${encodeURIComponent(picker.value)}/settings`);
});

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!companyId) return;
  const payload = {};
  for (const input of form.querySelectorAll("[data-key]")) {
    if (input.disabled) continue;
    payload[input.dataset.key] = readInput(input);
  }
  let response;
  try {
    response = await fetch(`/api/companies/${encodeURIComponent(companyId)}/settings`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch {
    setMessage("Сервер недоступен", false);
    return;
  }
  if (!response.ok) {
    let detail = "Не сохранилось";
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      /* общий текст */
    }
    setMessage(detail, false);
    return;
  }
  const saved = await response.json();
  fill(saved);
  if (!(saved.fleet_pending || []).length) setMessage("Сохранено", true);
});

if (!companyId) openFirst();
else load(companyId);
