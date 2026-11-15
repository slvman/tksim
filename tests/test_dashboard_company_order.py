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

function view(nodes) {
  const rows = nodes.map((row) => ({
    tag: row.tag,
    className: row.className,
    cards: row.children.map((card) => ({
      tag: card.tag,
      title: card.title,
      className: card.className,
    })),
  }));
  return {
    rows,
    cards: rows.flatMap((row) => row.cards),
  };
}

state = { companies: scenario };
renderCompanies();
const first = companiesEl.children;
const shown = view(first);
renderCompanies();
const skipped = companiesEl.children === first;
state = { companies: scenario.map((row) => ({ ...row, earned_rub: 1 })) };
renderCompanies();
const rebuilt = view(companiesEl.children).cards.map((card) => card.title);

// ТК стоит вперемешку с экспедиторами и даже после них — в строку экспедиторов не попадает.
state = {
  companies: [
    company("Эксп2", "forwarder"),
    company("ТК3", "carrier"),
    company("Эксп1", "forwarder"),
    company("ТК1", "carrier"),
    company("Эксп3", "forwarder"),
  ].map((row) => ({ ...row, earned_rub: 2 })),
};
renderCompanies();
const trap = view(companiesEl.children);

state = {
  companies: [
    company("Эксп2", "forwarder"),
    company("Чужая", "other"),
    company("ТК3", "carrier"),
    company("Ещё", "other"),
    company("ТК1", "carrier"),
  ].map((row) => ({ ...row, earned_rub: 3 })),
};
renderCompanies();
const restRows = view(companiesEl.children).rows;

console.log(JSON.stringify({
  before,
  ordered,
  after,
  already,
  withRest,
  empty,
  onlyCarriers,
  onlyForwarders,
  rows: shown.rows,
  cards: shown.cards,
  skipped,
  rebuilt,
  trap,
  restRows,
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
    assert "/static/app.js?v=etk173" in page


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
    rows = payload["rows"]
    assert [row["tag"] for row in rows] == ["div", "div"]
    assert [row["className"] for row in rows] == ["company-row is-carrier", "company-row is-forwarder"]
    assert [card["title"] for card in rows[0]["cards"]] == [f"Открыть {name}" for name in ("ТК1", "ТК2", "ТК3")]
    assert [card["title"] for card in rows[1]["cards"]] == [f"Открыть {name}" for name in ("Эксп1", "Эксп2", "Эксп3")]
    assert all("is-carrier" not in card["className"] for card in rows[1]["cards"])
    assert all(not card["title"].startswith("Открыть ТК") for card in rows[1]["cards"])
    trap_rows = payload["trap"]["rows"]
    assert [row["className"] for row in trap_rows] == ["company-row is-carrier", "company-row is-forwarder"]
    assert [card["title"] for card in trap_rows[0]["cards"]] == ["Открыть ТК3", "Открыть ТК1"]
    assert [card["title"] for card in trap_rows[1]["cards"]] == ["Открыть Эксп2", "Открыть Эксп1", "Открыть Эксп3"]
    assert all("is-carrier" not in card["className"] for card in trap_rows[1]["cards"])
    assert all("is-forwarder" not in card["className"] for card in trap_rows[0]["cards"])
    rest = payload["restRows"]
    assert [row["className"] for row in rest] == [
        "company-row is-carrier",
        "company-row is-forwarder",
        "company-row is-other",
    ]
    assert [card["title"] for card in rest[0]["cards"]] == ["Открыть ТК3", "Открыть ТК1"]
    assert [card["title"] for card in rest[1]["cards"]] == ["Открыть Эксп2"]
    assert all("is-carrier" not in card["className"] for card in rest[1]["cards"])
    assert [card["title"] for card in rest[2]["cards"]] == ["Открыть Чужая", "Открыть Ещё"]
    assert payload["skipped"] is True
    assert payload["rebuilt"] == [f"Открыть {name}" for name in DASHBOARD_ORDER]


STATS_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const document = { querySelector() { return null; }, addEventListener() {} };
const window = { addEventListener() {} };
let state = null;
eval(src);

function cells(html) {
  const rows = {};
  for (const chunk of html.split("<dt>").slice(1)) {
    const [label, rest] = chunk.split("</dt><dd>");
    rows[label] = rest.split("</dd>")[0];
  }
  return rows;
}

state = {
  companies: [],
  stats: {
    companies: [{ id: "Эксп1", revenue_rub: 10000, margin_rub: 1500, fixed_rub: 0, cost_rub: 8500 }],
    offers: { "Эксп1": { open: 2, confirmed: 1 }, "Эксп2": {} },
  },
  freight: {
    trips: {
      carriers: [
        {
          id: "ТК1",
          utilization_pct: 40,
          deadhead_time_pct: 10,
          idle_pct: 50,
          trucks: 4,
          empty_share_pct: 12,
          empty_km: 30,
          loaded_km: 220,
          margin_pct: 8,
          profit_rub: 1000,
          cost_rub: 12000,
          active: 1,
          completed: 2,
          rub_per_km: 55,
        },
        { id: "ТК2", utilization_pct: 10, deadhead_time_pct: 5, trucks: 2 },
      ],
    },
  },
};
const tk1 = cells(companyCardStats({
  id: "ТК1", name: "ТК1", kind: "carrier", color: "#abc",
  earned_rub: 1000, expected_rub: 0, counts: { trucks: 4, deals: 7 },
}));
const tk2 = cells(companyCardStats({
  id: "ТК2", name: "ТК2", kind: "carrier", color: "#abc",
  earned_rub: 0, expected_rub: 0, counts: { trucks: 2, deals: 0 },
}));
const exp = cells(companyCardStats({
  id: "Эксп1", name: "Эксп1", kind: "forwarder", color: "#f60",
  earned_rub: 0, expected_rub: 0, counts: { deals: 4, open_cargos: 1, active_trips: 2 },
}));
const expEmpty = cells(companyCardStats({
  id: "Эксп2", name: "Эксп2", kind: "forwarder", color: "#f60",
  earned_rub: 0, expected_rub: 0, counts: { deals: 0, open_cargos: 0, active_trips: 0 },
}));
state = { companies: [], freight: { trips: { carriers: [] } } };
const noBlock = cells(companyCardStats({
  id: "Эксп1", name: "Эксп1", kind: "forwarder", color: "#f60",
  earned_rub: 0, expected_rub: 0, counts: { deals: 1 },
}));
const oneDay = sparkLine([-20000], "#f07167");
const severalDays = sparkLine([-1000, -4000, -2500], "#55c48b");
state = {
  companies: [{ id: "ТК1", earned_rub: -20000, expected_rub: 0 }],
  stats: { companies: [{ id: "ТК1", revenue_rub: 0, margin_rub: 0, fixed_rub: 20000, cost_rub: 0, cum_rub: [-20000] }], offers: {} },
  freight: { trips: { carriers: [] } },
};
const card = companyCardHtml({
  id: "ТК1", name: "ТК1", kind: "carrier", color: "#abc", home: "msk",
  earned_rub: -20000, expected_rub: 0, counts: { deals: 0, trucks: 1 },
});
const foot = companyCardFoot({
  id: "Эксп1",
  kind: "forwarder",
  fixed_cost_rub_per_month: 0,
  counts: { cargos: 5, cargos_individual: 3, cargos_lots: 2 },
});
const carrierFoot = companyCardFoot({
  id: "ТК1",
  kind: "carrier",
  counts: { trucks: 5, free: 4, open_cargos: 1, cargos_individual: 2, cargos_lots: 1 },
});
console.log(JSON.stringify({ tk1, tk2, exp, expEmpty, noBlock, oneDay, severalDays, card, foot, carrierFoot }));
"""


def _cells(script: Path, stats_js: Path) -> dict:
    completed = subprocess.run(
        ["node", str(script), str(stats_js)],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return json.loads(completed.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
def test_card_stats_reuse_figures_already_on_the_dashboard(tmp_path: Path) -> None:
    """Простой, сделки и открытые опросы — уже посчитанные поля. Нет блока — прочерк, не ноль."""
    script = tmp_path / "stats.js"
    script.write_text(STATS_HARNESS, encoding="utf-8")
    payload = _cells(script, STATIC / "stats.js")
    tk1 = payload["tk1"]
    assert "50" in tk1["Простой"]
    assert tk1["Сделки"] == "7"
    assert "55" in tk1["₽/км"]
    assert "Открытые" not in tk1
    tk2 = payload["tk2"]
    assert tk2["Простой"] == "—"
    assert "0" not in tk2["Простой"]
    assert tk2["₽/км"] == "—"
    exp = payload["exp"]
    assert exp["Открытые"] == "2"
    assert exp["Сделки"] == "4"
    assert "Простой" not in exp
    assert "Загрузка" not in exp
    assert payload["expEmpty"]["Открытые"] == "0"
    assert payload["noBlock"]["Открытые"] == "—"
    # График накопленного итога остаётся на карточке. Один день тоже рисует отрезок, не пустой путь.
    one_day = payload["oneDay"]
    assert 'aria-label="накопленный итог по дням"' in one_day
    assert "M8,25 L132,25" in one_day
    assert "M70,25" not in one_day
    assert "M3," in payload["severalDays"] and " L" in payload["severalDays"]
    assert 'class="card-spark"' in payload["card"]
    assert "накопленный итог на конец дня" in payload["card"]
    assert "<svg" in payload["card"]
    assert "<b>3</b> индивидуальных" in payload["foot"]
    assert "<b>2</b> в лотах" in payload["foot"]
    assert "грузов видно" not in payload["foot"]
    assert "в лотах" not in payload["carrierFoot"]
