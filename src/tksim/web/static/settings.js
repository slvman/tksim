const form = document.querySelector("#settings-form");
const message = document.querySelector("#settings-message");

function setMessage(text, ok) {
  message.textContent = text;
  message.classList.toggle("is-ok", ok);
  message.classList.toggle("is-err", !ok);
}

function valueAt(data, key) {
  return key.split(".").reduce((node, part) => (node == null ? node : node[part]), data);
}

function setAt(root, key, value) {
  const parts = key.split(".");
  let node = root;
  for (const part of parts.slice(0, -1)) {
    if (!node[part] || typeof node[part] !== "object") node[part] = {};
    node = node[part];
  }
  node[parts[parts.length - 1]] = value;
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

function fill(data) {
  for (const input of form.querySelectorAll("[data-key]")) {
    const value = valueAt(data, input.dataset.key);
    if (value == null) continue;
    input.value = String(value);
  }
}

async function load() {
  const response = await fetch("/api/settings");
  if (!response.ok) {
    setMessage("Не удалось прочитать настройки", false);
    return;
  }
  fill(await response.json());
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const payload = {};
  for (const input of form.querySelectorAll("[data-key]")) {
    setAt(payload, input.dataset.key, readInput(input));
  }
  let response;
  try {
    response = await fetch("/api/settings", {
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
      /* текст ошибки остаётся общим */
    }
    setMessage(detail, false);
    return;
  }
  fill(await response.json());
  setMessage("Сохранено", true);
});

load();
