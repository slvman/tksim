"""Дашборд: строки журнала и диалогов — кнопки с сохранением фокуса; баннер при обрыве связи с сервером."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")

RUNNER = r"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync(process.argv[2], "utf8");
const scenario = process.argv[3];

function grab(name) {
  const head = src.search(new RegExp(`(async )?function ${name}\\(`));
  if (head < 0) throw new Error(`нет функции ${name}`);
  return src.slice(head, src.indexOf("\n}\n", head) + 3);
}

class Node_ {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.listeners = {};
    this.hidden = false;
  }
  append(...nodes) {
    for (const node of nodes) this.children.push(typeof node === "string" ? { tag: "#text", text: node } : node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  addEventListener(type, fn) {
    (this.listeners[type] ||= []).push(fn);
  }
  click(event) {
    const ev = event || { button: 0, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const fn of this.listeners.click || []) fn(ev);
  }
  keydown(key) {
    const event = { key, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const fn of this.listeners.keydown || []) fn(event);
    if (event.defaultPrevented) return;
    if (this.tag === "button" && (key === "Enter" || key === " ")) this.click();
    if (this.tag === "a" && key === "Enter") this.click();
  }
  set textContent(value) {
    this.children = [{ tag: "#text", text: String(value) }];
  }
  get textContent() {
    return this.text;
  }
  contains(other) {
    return other === this || this.children.some((child) => child.contains && child.contains(other));
  }
  querySelectorAll(selector) {
    const tags = String(selector).split(",").map((part) => part.trim());
    return this.children.flatMap((child) => {
      const hit = tags.includes(child.tag) ? [child] : [];
      return hit.concat(child.querySelectorAll ? child.querySelectorAll(selector) : []);
    });
  }
  focus() {
    document.activeElement = this;
  }
  get text() {
    return this.children.map((child) => child.text ?? "").join("");
  }
}

const document = {
  activeElement: null,
  createElement: (tag) => new Node_(tag),
  createTextNode: (text) => ({ tag: "#text", text }),
};
const calls = [];
const timers = [];

const sandbox = {
  document,
  calls,
  console,
  Map,
  JSON,
  Promise,
  encodeURIComponent,
  setTimeout: (fn, ms) => setTimeout(fn, ms),
  journalEl: new Node_("ul"),
  dialogsEl: new Node_("ul"),
  dialogSearch: { value: "" },
  dialogStatus: { value: "" },
  clockTime: (value) => value,
  cityText: (text) => text,
  when: (value) => value,
  openEvent: (row) => calls.push(["event", row.title]),
  openThread: (id) => calls.push(["thread", id]),
};
vm.createContext(sandbox);
const run = (code) => vm.runInContext(code, sandbox);

function rowsScenario() {
  run("let journalRows = []; let dialogRows = []; const renderSigs = new Map();");
  run("const entityHref = (kind, id) => `/?${kind}=${encodeURIComponent(id)}`;");
  run("const samePageEntityClick = () => true;");
  for (const name of ["unchanged", "replaceRows", "rowItem", "rowLink", "renderJournal", "visibleDialogs", "renderDialogs"]) run(grab(name));
  const journal = (rows) => {
    sandbox.rows = rows;
    run("journalRows = rows; renderJournal();");
  };
  const first = [
    { id: 1, sim_at: "10:00", title: "Груз C-1 появился" },
    { id: 2, sim_at: "09:50", title: "Сделка D-1" },
  ];
  journal(first);
  const items = sandbox.journalEl.children;
  const buttons = items.map((li) => li.children.map((child) => [child.tag, child.type]));
  items[1].children[0].keydown("Enter");
  items[1].children[0].keydown(" ");
  const dialogData = [{ id: "K-1", sim_at: "10:00", forwarder_id: "Эксп1", carrier_id: "ТК1", cargo_id: "C-1", status: "открыт", open: true }];
  sandbox.dialogData = dialogData;
  run("dialogRows = dialogData; renderDialogs();");
  const dialogLink = sandbox.dialogsEl.children[0].children[0];
  dialogLink.keydown("Enter");

  const sameItem = sandbox.journalEl.children[0];
  journal(first.map((row) => ({ ...row })));
  const rebuilt = sandbox.journalEl.children[0] !== sameItem;

  const target = sandbox.journalEl.children[1].children[0];
  target.focus();
  journal([{ id: 3, sim_at: "10:05", title: "Новое" }, ...first]);
  const focused = document.activeElement;
  return {
    buttons,
    calls,
    dialogTag: dialogLink.tag,
    dialogHref: dialogLink.href,
    dialogText: dialogLink.text,
    rebuilt,
    focusKept: focused !== target && focused.tag === "button" && focused.dataset.key === "2" && focused.text.includes("Сделка D-1"),
    focusInList: sandbox.journalEl.contains(focused),
  };
}

function companyRowsScenario() {
  run("const entityHref = (kind, id) => `/?${kind}=${encodeURIComponent(id)}`;");
  run("const samePageEntityClick = () => true;");
  run("const companyId = 'ТК1'; const cityName = (code) => code; const money = (value) => String(value);");
  run("const label = (value) => String(value); const openCargo = (id) => calls.push(['cargo', id]);");
  run("const companyCargoIds = () => []; const offerDialogIds = () => [];");
  for (const name of ["span", "rowLine", "entityLink", "dialogLink", "tonsText", "offerRateText", "renderCargoRow"]) run(grab(name));
  sandbox.rows = [
    {
      source: "offer",
      cargo_id: "C-1",
      offer: {
        cargo_id: "C-1", forwarder_id: "Эксп1", carrier_id: "ТК1", state: "ready", state_label: "готов",
        rate_rub: 120000, origin: "msk", dest: "kzn", weight_t: 20, volume_m3: 82,
        updated_at: "10:00", conversation_id: "K-1",
      },
    },
    {
      source: "direct",
      cargo_id: "C-2",
      cargo: { id: "C-2", origin: "kzn", dest: "msk", state: "searching", price_rub: 90000, weight_t: 20, volume_m3: 82, updated_at: "09:50", shared: false },
    },
  ];
  const items = run("rows.map(renderCargoRow)");
  const flat = (node) => [node, ...(node.children || []).flatMap(flat)];
  const links = (item) => flat(item).filter((node) => node.tag === "a");
  const [cargoLink, dialog] = links(items[0]);
  dialog.keydown("Enter");
  cargoLink.keydown("Enter");
  return {
    offerLinks: links(items[0]).map((node) => [node.tag, node.href]),
    directLinks: links(items[1]).map((node) => [node.tag, node.href]),
    calls,
    offerText: items[0].text,
    directText: items[1].text,
  };
}

async function companyConnectScenario() {
  const offlineEl = { hidden: true };
  sandbox.offlineEl = offlineEl;
  sandbox.companyId = "Эксп1";
  sandbox.headEl = { textContent: "" };
  sandbox.EventSource = FakeSource;
  sandbox.renderAll = () => { sandbox.rendered = (sandbox.rendered || 0) + 1; };
  sandbox.refreshCalls = [];
  sandbox.fetches = [];
  sandbox.refreshSoon = (urgent) => {
    sandbox.refreshCalls.push(Boolean(urgent));
    return sandbox.refresh();
  };
  let online = false;
  sandbox.fetch = async (url) => {
    sandbox.fetches.push(url);
    if (!online) throw new TypeError("Failed to fetch");
    return { ok: true, json: async () => ({ cities: [], company: { name: "Эксп1" } }) };
  };
  run("var openThreadId = null; var openCargoId = null; var payload; var cityByCode; let stream; var deepLinkDone = false;");
  run("var applyDeepLink = async () => {};");
  run(src.match(/const RECONNECT_MS = \d+;/)[0].replace(/\d+/, "20"));
  for (const name of ["setOffline", "api", "refresh", "attachStream"]) run(grab(name));
  const log = {};
  await run("refresh()");
  await sleep(5);
  log.offlineAtStart = offlineEl.hidden === false;
  log.streamsWhileDown = FakeSource.instances.length;
  await sleep(80);
  log.stillRetrying = offlineEl.hidden === false && !sandbox.rendered && FakeSource.instances.length === 0;
  online = true;
  await sleep(80);
  log.hiddenAfterRefresh = offlineEl.hidden;
  log.rendered = sandbox.rendered || 0;
  log.fetchedCompany = sandbox.fetches.some((url) => url.includes("/api/companies/"));
  run("attachStream()");
  log.streams = FakeSource.instances.length;
  const source = FakeSource.instances[0];
  source.onerror();
  log.offlineOnStreamError = offlineEl.hidden === false;
  source.onopen();
  log.hiddenOnOpen = offlineEl.hidden;
  source.onerror();
  source.onmessage();
  log.hiddenOnFrame = offlineEl.hidden;
  log.refreshedOnFrame = sandbox.refreshCalls.includes(false);
  source.readyState = FakeSource.CLOSED;
  const before = FakeSource.instances.length;
  source.onerror();
  source.onerror();
  log.offlineOnClosed = offlineEl.hidden === false;
  await sleep(80);
  log.reopened = FakeSource.instances.length === before + 1 && FakeSource.instances.at(-1).url === "/api/stream?lite=1";
  return log;
}

class FakeSource {
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    FakeSource.instances.push(this);
  }
}
FakeSource.CLOSED = 2;

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

async function connectScenario() {
  const offlineEl = { hidden: true };
  const snapshots = [];
  let online = false;
  sandbox.offlineEl = offlineEl;
  sandbox.applySnapshot = (payload, live) => snapshots.push([payload.tag, Boolean(live)]);
  sandbox.EventSource = FakeSource;
  sandbox.fetch = async () => {
    if (!online) throw new TypeError("Failed to fetch");
    return { ok: true, json: async () => ({ tag: "state" }) };
  };
  run(src.match(/const RECONNECT_MS = \d+;/)[0].replace(/\d+/, "20"));
  run("var applyDeepLink = async () => {};");
  for (const name of ["setOffline", "api", "openStream", "connect", "postJson"]) run(grab(name));

  const log = {};
  run("connect()");
  await sleep(5);
  log.offlineAtStart = offlineEl.hidden === false;
  log.streamsWhileDown = FakeSource.instances.length;
  log.postWhileDown = await run('postJson("/api/sim/step")');
  await sleep(60);
  log.stillRetrying = offlineEl.hidden === false && FakeSource.instances.length === 0;

  online = true;
  await sleep(60);
  log.hiddenAfterState = offlineEl.hidden;
  log.streams = FakeSource.instances.length;
  log.snapshotsAfterState = snapshots.slice();

  const source = FakeSource.instances[0];
  source.onerror();
  log.offlineOnStreamError = offlineEl.hidden === false;
  source.onopen();
  log.hiddenOnOpen = offlineEl.hidden;

  source.onerror();
  source.onmessage({ data: JSON.stringify({ tag: "frame" }) });
  log.hiddenOnFrame = offlineEl.hidden;
  log.snapshotsAfterFrame = snapshots.slice();

  source.readyState = FakeSource.CLOSED;
  source.onerror();
  log.offlineOnClosed = offlineEl.hidden === false;
  await sleep(60);
  log.reopened = FakeSource.instances.length === 2 && FakeSource.instances[1].url === "/api/stream";
  return log;
}

(async () => {
  const result = scenario === "rows" ? rowsScenario()
    : scenario === "company-rows" ? companyRowsScenario()
    : scenario === "company-connect" ? await companyConnectScenario()
    : await connectScenario();
  console.log(JSON.stringify(result));
  process.exit(0);
})();
"""


def _run(tmp_path: Path, scenario: str, script_name: str = "app.js") -> dict:
    script = tmp_path / "run.js"
    script.write_text(RUNNER, encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(STATIC / script_name), scenario],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return json.loads(completed.stdout)


def test_journal_and_dialog_rows_are_buttons_that_keep_focus(tmp_path):
    result = _run(tmp_path, "rows")
    assert result["buttons"] == [[["button", "button"]], [["button", "button"]]]
    assert result["calls"] == [["event", "Сделка D-1"], ["event", "Сделка D-1"], ["thread", "K-1"]]
    assert result["dialogTag"] == "a"
    assert result["dialogHref"] == "/?dialog=K-1"
    assert "Эксп1–ТК1 · C-1" in result["dialogText"]
    assert result["rebuilt"] is False
    assert result["focusKept"] is True
    assert result["focusInList"] is True


def test_company_cargo_rows_show_source_and_dialog_link(tmp_path):
    """Груз и предложение в одном списке: видно, прямой он или от экспедитора; у предложения ссылка на диалог."""
    result = _run(tmp_path, "company-rows", "company.js")
    assert result["offerLinks"] == [["a", "/?cargo=C-1"], ["a", "/?dialog=K-1"]]
    assert result["directLinks"] == [["a", "/?cargo=C-2"]]
    assert result["calls"] == [["thread", "K-1"], ["cargo", "C-1"]]
    assert "msk → kzn" in result["offerText"]
    assert "ставка 120000 ₽" in result["offerText"]
    assert "предложение Эксп1" in result["offerText"]
    assert "20 т · 82 м³" in result["offerText"]
    assert "актуализировано 10:00" in result["offerText"]
    assert "O-" not in result["offerText"]
    assert "прямой" in result["directText"] and "предложение" not in result["directText"]
    assert "ставка 90000 ₽" in result["directText"]


def test_company_offline_banner_follows_connection(tmp_path):
    log = _run(tmp_path, "company-connect", "company.js")
    assert log["offlineAtStart"] is True
    assert log["streamsWhileDown"] == 0
    assert log["stillRetrying"] is True
    assert log["hiddenAfterRefresh"] is True
    assert log["rendered"] >= 1
    assert log["fetchedCompany"] is True
    assert log["streams"] == 1
    assert log["offlineOnStreamError"] is True
    assert log["hiddenOnOpen"] is True
    assert log["hiddenOnFrame"] is True
    assert log["refreshedOnFrame"] is True
    assert log["offlineOnClosed"] is True
    assert log["reopened"] is True


def test_offline_banner_follows_connection(tmp_path):
    log = _run(tmp_path, "connect")
    assert log["offlineAtStart"] is True
    assert log["streamsWhileDown"] == 0
    assert log["postWhileDown"] is None
    assert log["stillRetrying"] is True
    assert log["hiddenAfterState"] is True
    assert log["streams"] == 1
    assert log["snapshotsAfterState"] == [["state", False]]
    assert log["offlineOnStreamError"] is True
    assert log["hiddenOnOpen"] is True
    assert log["hiddenOnFrame"] is True
    assert log["snapshotsAfterFrame"][-1] == ["frame", True]
    assert log["offlineOnClosed"] is True
    assert log["reopened"] is True


def test_pages_have_offline_banner_and_favicon(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        for page in ("/", "/company/Эксп1"):
            html = client.get(page).text
            assert 'href="/static/favicon.svg"' in html
            assert 'id="offline"' in html
            assert "Сервер недоступен" in html
            assert "hidden" in html
        icon = client.get("/static/favicon.svg")
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")
        assert "<svg" in icon.text


def test_city_tooltip_is_dark(tmp_path):
    chrome = shutil.which("google-chrome") or shutil.which("google-chrome-stable")
    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if chrome is None and mac_chrome.is_file():
        chrome = str(mac_chrome)
    if chrome is None:
        pytest.skip("нужен chrome")
    page = tmp_path / "tip.html"
    page.write_text(
        """<!DOCTYPE html>
<html><head>
<link rel="stylesheet" href="LEAFLET">
<link rel="stylesheet" href="APP">
</head><body>
<div id="plain" class="leaflet-tooltip leaflet-tooltip-top">plain</div>
<div id="tip" class="leaflet-tooltip city-tip leaflet-tooltip-top">Москва</div>
<pre id="out"></pre>
<script>
const read = (id) => {
  const el = document.getElementById(id);
  const box = getComputedStyle(el);
  const arrow = getComputedStyle(el, "::before");
  return {
    background: box.backgroundColor,
    color: box.color,
    border: box.borderTopColor,
    arrow: arrow.borderTopColor,
  };
};
document.getElementById("out").textContent = JSON.stringify({ plain: read("plain"), tip: read("tip") });
</script>
</body></html>
""".replace("LEAFLET", (STATIC / "vendor" / "leaflet.css").as_uri()).replace("APP", (STATIC / "app.css").as_uri()),
        encoding="utf-8",
    )
    stdout = ""
    for attempt in range(3):
        try:
            completed = subprocess.run(
                [
                    chrome,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    f"--user-data-dir={tmp_path / f'chrome-profile-{attempt}'}",
                    "--virtual-time-budget=2000",
                    "--dump-dom",
                    page.as_uri(),
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            stdout = completed.stdout
        except subprocess.TimeoutExpired as exc:
            # Chrome печатает DOM и иногда не завершается; разметка к этому моменту уже есть.
            raw = exc.stdout
            stdout = raw if isinstance(raw, str) else (raw or b"").decode()
        if re.search(r'<pre id="out">', stdout):
            break
    match = re.search(r'<pre id="out">([^<]*)</pre>', stdout)
    assert match, stdout[-500:]
    got = json.loads(match.group(1))
    assert got["plain"]["background"] == "rgb(255, 255, 255)"
    assert got["tip"]["background"] == "rgb(16, 22, 28)"
    assert got["tip"]["color"] == "rgb(231, 238, 244)"
    assert got["tip"]["border"] == "rgb(51, 69, 86)"
    assert got["tip"]["arrow"] == "rgb(16, 22, 28)"
