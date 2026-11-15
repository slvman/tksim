"""Адресные ссылки ?cargo= / ?dialog= / ?trip=: разбор URL и открытие карточек."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")

PARSE = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => {
  const head = src.search(new RegExp(`function ${name}\\(`));
  if (head < 0) throw new Error(`нет ${name}`);
  return src.slice(head, src.indexOf("\n}\n", head) + 3);
};
const ENTITY_PARAMS = ["cargo", "dialog", "trip"];
eval([
  pick("parseReplyNo"),
  pick("replyFromParams"),
  pick("parseEntityLink"),
  pick("entityHref"),
  pick("dialogReplyNo"),
].join("\n"));
const out = {
  cargo: parseEntityLink("?cargo=C-0001&dialog=x"),
  dialog: parseEntityLink("dialog=K-9&trip=C-1"),
  trip: parseEntityLink(new URLSearchParams("trip=C-0042")),
  empty: parseEntityLink("?foo=1"),
  blank: parseEntityLink("?cargo=%20"),
  hrefCargo: entityHref("cargo", "C-1", "/"),
  hrefDialog: entityHref("dialog", "K-2", "/company/%D0%A2%D0%9A1"),
  hrefTrip: entityHref("trip", "C-9", "/"),
  dialogReply: parseEntityLink("?dialog=local-459&reply=3"),
  dialogReplyHash: parseEntityLink("?dialog=local-459", "#reply-3"),
  dialogReplyBad: parseEntityLink("?dialog=local-459&reply=0"),
  dialogReplyJunk: parseEntityLink("?dialog=local-459&reply=3x"),
  cargoIgnoresReply: parseEntityLink("?cargo=C-1&reply=3"),
  hrefDialogReply: entityHref("dialog", "local-459", "/", 3),
  hrefDialogNoReply: entityHref("dialog", "local-459", "/", 0),
  replyNos: [0, 1, 2].map(dialogReplyNo),
};
console.log(JSON.stringify(out));
"""

# Открытие по URL: те же ветки, что applyDeepLink/openCargo/openThread/openTrip в app.js,
# на реальных parseEntityLink/clearEntityLink из format.js и мок-API.
OPEN = r"""
const fs = require("fs");
const formatSrc = fs.readFileSync(process.argv[2], "utf8");
const kind = process.argv[3];
const id = process.argv[4];
const mode = process.argv[5] || "ok";

const pick = (src, name) => {
  const head = src.search(new RegExp(`function ${name}\\(`));
  if (head < 0) throw new Error(`нет ${name}`);
  return src.slice(head, src.indexOf("\n}\n", head) + 3);
};
const ENTITY_PARAMS = ["cargo", "dialog", "trip"];
eval([
  pick(formatSrc, "parseReplyNo"),
  pick(formatSrc, "replyFromParams"),
  pick(formatSrc, "parseEntityLink"),
  pick(formatSrc, "entityHref"),
  pick(formatSrc, "currentEntityLink"),
  pick(formatSrc, "setEntityLink"),
  pick(formatSrc, "clearEntityLink"),
].join("\n"));

const history = {
  stack: ["/"],
  replaceState(_s, _t, url) { this.stack[this.stack.length - 1] = url; },
  pushState(_s, _t, url) { this.stack.push(url); },
};
const location = {
  get pathname() { return "/"; },
  get search() {
    const cur = history.stack[history.stack.length - 1];
    const i = cur.indexOf("?");
    return i < 0 ? "" : cur.slice(i);
  },
};
globalThis.history = history;
globalThis.location = location;

const apiMap = {
  ok: {
    cargo: { ok: true, card: { id, trip: { truck_id: "T-1" } } },
    dialog: { ok: true },
  },
  miss: {
    cargo: { ok: false },
    dialog: { ok: false },
  },
  notrip: {
    cargo: { ok: true, card: { id, trip: null } },
    dialog: { ok: false },
  },
};
const responses = apiMap[mode];
const apis = [];
async function fetchCargo(cargoId) {
  apis.push(`/api/cargos/${cargoId}`);
  return responses.cargo;
}
async function fetchDialog(dialogId) {
  apis.push(`/api/dialogs/${dialogId}`);
  return responses.dialog;
}

let openCargoId = null;
let openThreadId = null;
let cargoOpen = false;
let threadOpen = false;
let missOpen = false;
let missText = "";

function showMissing(entityKind, entityId) {
  const label = entityKind === "dialog" ? "Диалог" : entityKind === "trip" ? "Рейс" : "Груз";
  missText = `${label} «${entityId}» не найден`;
  clearEntityLink({ replace: true });
  missOpen = true;
}

async function openCargo(cargoId, { kind: entityKind = "cargo", syncUrl = true } = {}) {
  const res = await fetchCargo(cargoId);
  if (!res.ok) {
    openCargoId = null;
    if (syncUrl) showMissing(entityKind, cargoId);
    return;
  }
  if (entityKind === "trip" && !res.card.trip) {
    openCargoId = null;
    cargoOpen = false;
    if (syncUrl) showMissing("trip", cargoId);
    return;
  }
  openCargoId = cargoId;
  cargoOpen = true;
  threadOpen = false;
  if (syncUrl) setEntityLink(entityKind, cargoId);
}

async function openTrip(cargoId, opts) {
  return openCargo(cargoId, { ...opts, kind: "trip" });
}

async function openThread(conversationId, { syncUrl = true } = {}) {
  const res = await fetchDialog(conversationId);
  if (!res.ok) {
    openThreadId = null;
    if (syncUrl) showMissing("dialog", conversationId);
    return;
  }
  openThreadId = conversationId;
  threadOpen = true;
  cargoOpen = false;
  if (syncUrl) setEntityLink("dialog", conversationId);
}

async function applyDeepLink() {
  const link = currentEntityLink();
  if (!link) {
    cargoOpen = false;
    threadOpen = false;
    return;
  }
  if (link.kind === "dialog") await openThread(link.id, { syncUrl: false });
  else if (link.kind === "trip") await openTrip(link.id, { syncUrl: false });
  else await openCargo(link.id, { kind: "cargo", syncUrl: false });
  const opened =
    (link.kind === "dialog" && openThreadId === link.id && threadOpen) ||
    (link.kind !== "dialog" && openCargoId === link.id && cargoOpen);
  if (!opened) showMissing(link.kind, link.id);
}

(async () => {
  history.stack = [`/?${kind}=${encodeURIComponent(id)}`];
  await applyDeepLink();
  console.log(JSON.stringify({
    kind, id, mode,
    openCargoId, openThreadId, cargoOpen, threadOpen, missOpen, missText,
    search: location.search,
    apis,
  }));
})();
"""

WIRE = r"""
const fs = require("fs");
const app = fs.readFileSync(process.argv[2], "utf8");
const company = fs.readFileSync(process.argv[3], "utf8");
const format = fs.readFileSync(process.argv[4], "utf8");
const checks = {
  parse: /function parseEntityLink/.test(format),
  href: /function entityHref/.test(format),
  focus: /function focusChatReply/.test(format),
  replyNo: /function dialogReplyNo/.test(format),
  appApply: /async function applyDeepLink/.test(app),
  appTrip: /async function openTrip/.test(app),
  appCargoHref: /entityHref\(\s*["']cargo["']/.test(app),
  appDialogHref: /entityHref\(\s*["']dialog["']/.test(app),
  appReplyMark: /dataset\.reply/.test(app) && /focusChatReply/.test(app),
  companyApply: /async function applyDeepLink/.test(company),
  companyTrip: /async function openTrip/.test(company) && /entityLink\(\s*["']trip["']/.test(company),
  companyReplyMark: /dataset\.reply/.test(company) && /focusChatReply/.test(company),
  popstate: /addEventListener\(\s*["']popstate["']/.test(app) && /addEventListener\(\s*["']popstate["']/.test(company),
};
console.log(JSON.stringify(checks));
"""

FOCUS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => {
  const head = src.search(new RegExp(`function ${name}\\(`));
  if (head < 0) throw new Error(`нет ${name}`);
  return src.slice(head, src.indexOf("\n}\n", head) + 3);
};
eval([pick("parseReplyNo"), pick("focusChatReply")].join("\n"));

function el(reply, target) {
  return {
    dataset: { reply: String(reply) },
    classList: {
      _on: !!target,
      add(name) { if (name === "is-target") this._on = true; },
      remove(name) { if (name === "is-target") this._on = false; },
      contains(name) { return name === "is-target" && this._on; },
    },
    scrollIntoView() { this.scrolled = true; },
  };
}
const a = el(1);
const b = el(2);
const c = el(3);
const items = [a, b, c];
const list = {
  dataset: { id: "local-1" },
  querySelectorAll(sel) {
    if (sel === ".bubble.is-target") return items.filter((item) => item.classList.contains("is-target"));
    return [];
  },
  querySelector(sel) {
    const m = String(sel).match(/data-reply="(\d+)"/);
    if (!m) return null;
    return items.find((item) => item.dataset.reply === m[1]) || null;
  },
};
b.classList.add("is-target");
const ok = focusChatReply(list, 3);
const after = {
  aOn: a.classList.contains("is-target"),
  bOn: b.classList.contains("is-target"),
  cOn: c.classList.contains("is-target"),
  cScrolled: !!c.scrolled,
};
const miss = focusChatReply(list, 9);
const bad = focusChatReply(list, 0);
console.log(JSON.stringify({
  ok, miss, bad, ...after,
  afterMiss: c.classList.contains("is-target"),
}));
"""


def _run_file(tmp_path: Path, script: str, *args: str) -> dict:
    path = tmp_path / "deep.js"
    path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        ["node", str(path), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return json.loads(completed.stdout)


@needs_node
def test_parse_entity_link_kinds(tmp_path):
    result = _run_file(tmp_path, PARSE, str(STATIC / "format.js"))
    assert result["cargo"] == {"kind": "cargo", "id": "C-0001"}
    assert result["dialog"] == {"kind": "dialog", "id": "K-9"}
    assert result["trip"] == {"kind": "trip", "id": "C-0042"}
    assert result["empty"] is None
    assert result["blank"] is None
    assert result["hrefCargo"] == "/?cargo=C-1"
    assert result["hrefDialog"] == "/company/%D0%A2%D0%9A1?dialog=K-2"
    assert result["hrefTrip"] == "/?trip=C-9"
    assert result["dialogReply"] == {"kind": "dialog", "id": "local-459", "reply": 3}
    assert result["dialogReplyHash"] == {"kind": "dialog", "id": "local-459", "reply": 3}
    assert result["dialogReplyBad"] == {"kind": "dialog", "id": "local-459"}
    assert result["dialogReplyJunk"] == {"kind": "dialog", "id": "local-459"}
    assert result["cargoIgnoresReply"] == {"kind": "cargo", "id": "C-1"}
    assert result["hrefDialogReply"] == "/?dialog=local-459&reply=3"
    assert result["hrefDialogNoReply"] == "/?dialog=local-459"
    assert result["replyNos"] == [1, 2, 3]


@needs_node
def test_focus_chat_reply(tmp_path):
    result = _run_file(tmp_path, FOCUS, str(STATIC / "format.js"))
    assert result["ok"] is True
    assert result["miss"] is False
    assert result["bad"] is False
    assert result["aOn"] is False
    assert result["bOn"] is False
    assert result["cOn"] is True
    assert result["cScrolled"] is True
    assert result["afterMiss"] is True


@pytest.mark.parametrize(
    ("kind", "entity_id", "mode", "expect_cargo", "expect_thread", "expect_miss"),
    [
        ("cargo", "C-0007", "ok", True, False, False),
        ("dialog", "K-42", "ok", False, True, False),
        ("trip", "C-0007", "ok", True, False, False),
        ("cargo", "C-missing", "miss", False, False, True),
        ("dialog", "K-missing", "miss", False, False, True),
        ("trip", "C-notrip", "notrip", False, False, True),
    ],
)
@needs_node
def test_apply_deep_link_opens_each_kind(tmp_path, kind, entity_id, mode, expect_cargo, expect_thread, expect_miss):
    result = _run_file(tmp_path, OPEN, str(STATIC / "format.js"), kind, entity_id, mode)
    assert result["cargoOpen"] is expect_cargo
    assert result["threadOpen"] is expect_thread
    assert result["missOpen"] is expect_miss
    if expect_cargo:
        assert result["openCargoId"] == entity_id
        assert any(entity_id in url for url in result["apis"])
    if expect_thread:
        assert result["openThreadId"] == entity_id
        assert any("/api/dialogs/" in url for url in result["apis"])
    if expect_miss:
        assert entity_id in result["missText"]
        assert result["search"] in {"", "?"}


@needs_node
def test_scripts_wire_deep_links(tmp_path):
    result = _run_file(
        tmp_path,
        WIRE,
        str(STATIC / "app.js"),
        str(STATIC / "company.js"),
        str(STATIC / "format.js"),
    )
    assert all(result.values()), result


def test_pages_expose_entity_link_hooks(tmp_path):
    app = create_app(db_path=tmp_path / "deep.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        for page in ("/", "/company/Эксп1"):
            html = client.get(page).text
            assert 'id="miss-dialog"' in html
            assert 'id="cargo-share"' in html
            assert 'id="thread-share"' in html
            assert 'id="cargo-title"' in html
        assert "parseEntityLink" in client.get("/static/format.js").text
