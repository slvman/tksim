"""Prev/next в карточках груза, диалога и события журнала."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")


def test_entity_pager_markup_and_wiring(tmp_path):
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        for path in ("/", "/company/ТК1"):
            page = client.get(path).text
            for pager in ("cargo-pager", "thread-pager", "event-pager"):
                assert f'id="{pager}"' in page
                assert f'id="{pager}"' in page and 'data-pager="prev"' in page
            assert 'aria-label="Предыдущий"' in page
            assert 'aria-label="Следующий"' in page

        fmt = client.get("/static/format.js").text
        assert "function bindEntityPager(" in fmt
        assert "function uniqueIds(" in fmt
        assert "function entityFetchStale(" in fmt
        assert 'event.key !== "ArrowLeft"' in fmt
        assert "prev.disabled = !usable || index <= 0" in fmt
        assert "next.disabled = !usable || index >= ids.length - 1" in fmt
        assert "event.stopPropagation()" in fmt
        assert "event.preventDefault()" in fmt

        css = client.get("/static/app.css").text
        assert ".entity-pager" in css
        assert ".sheet-head" in css
        assert "min-width: 44px" in css
        assert "min-height: 44px" in css
        assert "width: 44px" in css
        assert "height: 44px" in css
        assert "font-size: 28px" in css
        assert ".chat-head .entity-pager button" in css
        assert ".entity-pager button svg" in css
        assert "width: 28px" in css
        assert "height: 28px" in css
        # Посещённая ссылка: :visited + литерал, не только :any-link и var().
        assert "a.entity-title:link" in css
        assert "a.entity-title:visited" in css
        assert "a.share-link:link" in css
        assert "a.share-link:visited" in css
        assert "dialog a:visited" in css
        assert "#f0b429" in css
        assert "-webkit-text-fill-color: #f0b429" in css
        assert "z-index: 3" in css
        assert ".sheet-who { flex: 1; min-width: 0; overflow: hidden; }" in css

        for page in (client.get("/").text, client.get("/company/ТК1").text):
            assert page.count('width="28"') >= 6
            assert page.count('height="28"') >= 6
            assert "stroke-width" in page
            assert "‹" not in page and "›" not in page
            assert ("/static/app.css?v=etk136" in page) or ("/static/app.css?v=f3a1" in page) or ("/static/app.css?v=553a" in page)
        assert "/static/app.css?v=etk136" in client.get("/").text
        assert client.get("/").headers["cache-control"] == "no-cache"
        assert client.get("/static/app.css?v=etk136").headers["cache-control"] == "no-cache"

        for name in ("app.js", "company.js"):
            js = client.get(f"/static/{name}").text
            assert "bindEntityPager(document.querySelector(\"#cargo-pager\")" in js
            assert "bindEntityPager(document.querySelector(\"#thread-pager\")" in js
            assert "bindEntityPager(document.querySelector(\"#event-pager\")" in js
            assert "cargoBrowseIds" in js and "threadBrowseIds" in js and "eventBrowseRows" in js
            assert "cargoFetchWant" in js and "threadFetchWant" in js
            assert "cargoGen" in js and "threadGen" in js
            assert "entityFetchStale(openCargoId, want, cargoDialog.open)" in js
            assert "if (gen !== cargoGen) return;" in js
            assert "go: (id) => openCargo(id, { kind: openCargoKind })" in js
            # SSE по-прежнему обновляет открытую карточку через load*, не через open* с новым списком.
            assert "const cargoSoon = throttle(() => openCargoId && cargoDialog.open && loadCargo(openCargoId));" in js
            assert "cargoPager.sync()" in js
            assert "threadPager.sync()" in js
            assert "eventPager.sync()" in js

        app_js = client.get("/static/app.js").text
        assert "getIds: tripCargoIds" in app_js or "openTrip(trip.cargo_id" in app_js
        assert "getIds: panelCargoIds" in app_js
        assert "visibleDialogs().map((item) => item.id)" in app_js
        assert "openEvent(row, () => journalRows)" in app_js

        company_js = client.get("/static/company.js").text
        assert "getIds: companyTripCargoIds" in company_js or "openTrip(trip.cargo_id" in company_js
        assert "getIds: companyCargoIds" in company_js
        assert "payload.dialogs.map((item) => item.id)" in company_js
        # Журнал панели компании убран (#64); события листаются из журнала карточки груза.
        assert "openEvent(row, getRows)" in company_js
        assert "payload.events.filter(" not in company_js
        assert "function renderJournal(" not in company_js

        # Компании по-прежнему отдельная страница, без in-dashboard pager.
        assert 'id="company-pager"' not in client.get("/").text
        assert not re.search(r"openCompany\(|companyBrowseIds", app_js)


def test_bind_entity_pager_logic_unit():
    """Логика краёв: disabled, без wrap, шаг меняет current через go."""

    def unique_ids(values):
        out, seen = [], set()
        for value in values or []:
            if value is None or value == "":
                continue
            item = str(value)
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
        return out

    ids = unique_ids(["C-1", "C-1", "", None, "C-2", "C-3"])
    assert ids == ["C-1", "C-2", "C-3"]

    current = "C-1"
    visited = []

    def sync(index_ids, cur):
        index = index_ids.index(cur) if cur in index_ids else -1
        usable = len(index_ids) > 1 and index >= 0
        return (
            not usable or index <= 0,
            not usable or index >= len(index_ids) - 1,
            f"{index + 1} / {len(index_ids)}" if index >= 0 and index_ids else "",
        )

    assert sync(ids, "C-1") == (True, False, "1 / 3")
    assert sync(ids, "C-2") == (False, False, "2 / 3")
    assert sync(ids, "C-3") == (False, True, "3 / 3")
    assert sync(["C-1"], "C-1") == (True, True, "1 / 1")
    assert sync(ids, "C-9") == (True, True, "")

    def step(delta):
        nonlocal current
        index = ids.index(current)
        nxt = index + delta
        if nxt < 0 or nxt >= len(ids):
            return
        current = ids[nxt]
        visited.append(current)

    step(-1)
    assert visited == []
    step(1)
    step(1)
    step(1)
    assert visited == ["C-2", "C-3"]
    assert current == "C-3"


@needs_node
def test_bind_entity_pager_click_and_stale_fetch_want(tmp_path):
    """Клики prev/next меняют current; устаревший fetchWant не должен применяться."""

    script = tmp_path / "pager_click.js"
    script.write_text(
        r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => {
  const head = src.search(new RegExp(`function ${name}\\(`));
  if (head < 0) throw new Error("нет " + name);
  // Тело после списка аргументов (в т.ч. деструктуризации `{ getIds, ... }`).
  const body = src.indexOf(") {", head);
  if (body < 0) throw new Error("нет тела " + name);
  let i = body + 2;
  let depth = 0;
  for (; i < src.length; i++) {
    const ch = src[i];
    if (ch === "{") depth++;
    else if (ch === "}") {
      depth--;
      if (depth === 0) return src.slice(head, i + 1);
    }
  }
  throw new Error("нет конца " + name);
};
eval(pick("uniqueIds") + "\n" + pick("entityFetchStale") + "\n" + pick("bindEntityPager"));
if (entityFetchStale("C-2", "C-1", true) !== true) throw new Error("stale open");
if (entityFetchStale("C-2", "C-2", true) !== false) throw new Error("same id");
if (entityFetchStale("C-2", "C-1", false) !== false) throw new Error("closed dialog");
if (entityFetchStale(null, "C-1", true) !== false) throw new Error("no open id");

class Btn {
  constructor() { this.disabled = false; this._l = []; }
  addEventListener(_n, fn) { this._l.push(fn); }
  click() {
    const event = { preventDefault() {}, stopPropagation() { this.stopped = true; }, stopped: false };
    for (const fn of this._l) fn(event);
    return event;
  }
}
class Root {
  constructor() {
    this.prev = new Btn();
    this.next = new Btn();
    this.pos = { textContent: "" };
  }
  querySelector(sel) {
    return { "[data-pager=prev]": this.prev, "[data-pager=next]": this.next, "[data-pager=pos]": this.pos }[sel];
  }
}

const ids = ["C-1", "C-2", "C-3"];
let cur = "C-1";
let kind = "trip";
const root = new Root();
const pager = bindEntityPager(root, {
  getIds: () => ids,
  getCurrent: () => cur,
  go: (id) => { cur = id; kind = "trip"; pager.sync(); },
});
pager.sync();
const nextEv = root.next.click();
if (!nextEv.stopped) throw new Error("expected stopPropagation");
if (cur !== "C-2" || root.pos.textContent !== "2 / 3") throw new Error("next failed: " + cur + " " + root.pos.textContent);
root.prev.click();
if (cur !== "C-1") throw new Error("prev failed: " + cur);

let cargoFetchWant = "C-1";
let applied = [];
function applyIfCurrent(want, id) {
  if (cargoFetchWant !== want) return false;
  applied.push(id);
  return true;
}
cargoFetchWant = "C-2";
if (applyIfCurrent("C-1", "C-1") !== false) throw new Error("stale apply");
if (applyIfCurrent("C-2", "C-2") !== true) throw new Error("fresh apply");
if (JSON.stringify(applied) !== JSON.stringify(["C-2"])) throw new Error("applied=" + applied);

console.log(JSON.stringify({ cur, kind, pos: root.pos.textContent, applied }));
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["node", str(script), str(STATIC / "format.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["cur"] == "C-1"
    assert payload["kind"] == "trip"
    assert payload["applied"] == ["C-2"]
