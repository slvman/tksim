"""Блоки компаний на главной: сначала ТК, потом экспедиторы."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.web.app import create_app

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

SCENARIO_ORDER = ["Эксп1", "ТК1", "Эксп2", "ТК2", "Эксп3", "ТК3"]
DASHBOARD_ORDER = ["ТК1", "ТК2", "ТК3", "Эксп1", "Эксп2", "Эксп3"]

HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");

function grab(name) {
  const head = src.search(new RegExp(`function ${name}\\(`));
  if (head < 0) throw new Error(`нет функции ${name}`);
  const end = src.indexOf("\n}\n", head);
  if (end < 0) throw new Error(`нет конца ${name}`);
  return src.slice(head, end + 3);
}

function el(tag) {
  const node = {
    tag,
    className: "",
    title: "",
    textContent: "",
    innerHTML: "",
    children: [],
    style: { setProperty() {} },
    append(...nodes) { node.children.push(...nodes); },
    addEventListener() {},
  };
  return node;
}

const companiesEl = {
  children: [],
  replaceChildren(...nodes) { this.children = nodes; },
};
const document = { createElement: (tag) => el(tag) };
const window = { open() {} };
const renderSigs = new Map();
let state = null;

eval(grab("unchanged"));
eval(grab("dashboardCompanies"));
eval(grab("renderCompanies"));

function company(id, kind) {
  return {
    id,
    name: id,
    kind,
    color: "#000",
    home: "msk",
    earned_rub: 0,
    counts: {},
    dialogs_in: 0,
    dialogs_out: 0,
  };
}

const scenario = ["Эксп1", "ТК1", "Эксп2", "ТК2", "Эксп3", "ТК3"].map((id) =>
  company(id, id.startsWith("ТК") ? "carrier" : "forwarder"),
);
const before = scenario.map((row) => row.id);
const ordered = dashboardCompanies(scenario).map((row) => row.id);
const after = scenario.map((row) => row.id);
const already = dashboardCompanies([
  company("ТК2", "carrier"),
  company("ТК1", "carrier"),
  company("Эксп3", "forwarder"),
  company("Эксп1", "forwarder"),
]).map((row) => row.id);
const withRest = dashboardCompanies([
  company("Эксп2", "forwarder"),
  company("Чужая", "other"),
  company("ТК3", "carrier"),
  company("Ещё", "other"),
  company("ТК1", "carrier"),
]).map((row) => row.id);
const empty = dashboardCompanies([]).map((row) => row.id);
const onlyCarriers = dashboardCompanies([
  company("ТК3", "carrier"),
  company("ТК1", "carrier"),
]).map((row) => row.id);
const onlyForwarders = dashboardCompanies([
  company("Эксп3", "forwarder"),
  company("Эксп1", "forwarder"),
]).map((row) => row.id);

state = { companies: scenario };
renderCompanies();
const first = companiesEl.children;
const cards = first.map((card) => ({
  tag: card.tag,
  title: card.title,
  className: card.className,
}));
renderCompanies();
const skipped = companiesEl.children === first;
state = { companies: scenario.map((row) => ({ ...row, earned_rub: 1 })) };
renderCompanies();
const rebuilt = companiesEl.children.map((card) => card.title);

console.log(JSON.stringify({
  before,
  ordered,
  after,
  already,
  withRest,
  empty,
  onlyCarriers,
  onlyForwarders,
  cards,
  skipped,
  rebuilt,
}));
"""


def _js(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _render_body(js: str) -> str:
    head = js.split("function renderCompanies()", 1)
    assert len(head) == 2
    return head[1].split("\nfunction ", 1)[0]


def test_sort_is_limited_to_dashboard_home_blocks() -> None:
    app_js = _js(STATIC / "app.js")
    stats_js = _js(STATIC / "stats.js")
    settings_js = _js(STATIC / "settings.js")
    company_js = _js(STATIC / "company.js")
    assert app_js.count("dashboardCompanies(") == 2
    body = _render_body(app_js)
    assert "dashboardCompanies(state.companies)" in body
    assert "state.companies.map" not in body
    # Журнал и диалоги на той же странице остаются в порядке снимка.
    assert app_js.count("state.companies.map((company) => [company.id, company.name])") == 2
    assert "dashboardCompanies" not in stats_js
    assert "dashboardCompanies" not in settings_js
    assert "dashboardCompanies" not in company_js
    fleet = stats_js.split("function fleetSvg(", 1)[1].split("\nfunction ", 1)[0]
    assert 'filter((company) => company.kind === "carrier")' in fleet


def test_api_lists_keep_scenario_order(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "order.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        state_ids = [row["id"] for row in client.get("/api/state").json()["companies"]]
        list_ids = [row["id"] for row in client.get("/api/companies").json()]
        page = client.get("/").text
    assert state_ids == SCENARIO_ORDER
    assert list_ids == SCENARIO_ORDER
    assert 'id="companies"' in page
    assert "/static/app.js?v=etk153" in page


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_home_blocks_put_carriers_before_forwarders(tmp_path: Path) -> None:
    script = tmp_path / "order.js"
    script.write_text(HARNESS, encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(STATIC / "app.js")],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    payload = json.loads(completed.stdout)
    assert payload["before"] == SCENARIO_ORDER
    assert payload["after"] == SCENARIO_ORDER
    assert payload["ordered"] == DASHBOARD_ORDER
    assert payload["already"] == ["ТК2", "ТК1", "Эксп3", "Эксп1"]
    assert payload["withRest"] == ["ТК3", "ТК1", "Эксп2", "Чужая", "Ещё"]
    assert payload["empty"] == []
    assert payload["onlyCarriers"] == ["ТК3", "ТК1"]
    assert payload["onlyForwarders"] == ["Эксп3", "Эксп1"]
    assert [card["tag"] for card in payload["cards"]] == ["button"] * 6
    assert [card["title"] for card in payload["cards"]] == [f"Открыть {name}" for name in DASHBOARD_ORDER]
    assert [card["className"] for card in payload["cards"]] == [
        "card company-card is-carrier",
        "card company-card is-carrier",
        "card company-card is-carrier",
        "card company-card is-forwarder",
        "card company-card is-forwarder",
        "card company-card is-forwarder",
    ]
    assert payload["skipped"] is True
    assert payload["rebuilt"] == [f"Открыть {name}" for name in DASHBOARD_ORDER]
