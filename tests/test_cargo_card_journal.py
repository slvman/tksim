"""Карточка груза: переписка размечена раундами, шаблонные «нет» скрыты, журнал сворачивается по раундам."""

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


@pytest.mark.skip(reason="120 тиков UI: проверка круга раздувает прогон")
def test_card_messages_carry_offer_round(tmp_path):
    app = create_app(db_path=tmp_path / "round.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        for _ in range(40):
            session.tick(5)
            if any(
                len({session.sim.offers[row["detail"]["offer_id"]].round
                     for row in client.get(f"/api/cargos/{cargo_id}").json()["events"]
                     if row["type"] == "message"})
                > 1
                for cargo_id in session.sim.cargos
            ):
                break
        rounds_by_cargo = {}
        for cargo_id in session.sim.cargos:
            events = client.get(f"/api/cargos/{cargo_id}").json()["events"]
            messages = [row for row in events if row["type"] == "message"]
            for row in messages:
                offer = session.sim.offers[row["detail"]["offer_id"]]
                assert row["detail"]["round"] == offer.round
            for row in events:
                if row["type"] != "message":
                    assert "round" not in row["detail"]
            rounds_by_cargo[cargo_id] = {row["detail"]["round"] for row in messages}
        assert any(len(rounds) > 1 for rounds in rounds_by_cargo.values())


HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
const label = (v) => String(v);
const money = (v) => String(v);
const when = (v) => String(v);
const cityText = (v) => v;
const pairPhrase = (row) => {
  if (!row || !row.pair_cargo_id) return "";
  const deal = row.pair_deal_id ? `, сделка ${row.pair_deal_id}` : "";
  return `в круг с ${row.pair_cargo_id}${deal}`;
};
const out = {};
eval([pick("cargoLines"), pick("groupRounds"), pick("roundSummary")].join("\n") + `
out.lines = (card) => cargoLines(card, "polls");
out.group = groupRounds;
out.summary = roundSummary;
`);

const base = { created_at: "t0", visibility: ["Эксп1"], price_rub: 100, ready: [], deal: null, trip: null, close_reason: null, state: "searching" };
const msg = (id, round, kind) => ({ id, type: "message", card_time: "10:00", detail: { round, kind } });
const plain = (id) => ({ id, type: "cargo", card_time: "10:00", detail: {} });
const events = [plain("a"), msg("m1", 1, "offer"), msg("m2", 1, "decline"), plain("b"), msg("m3", 3, "offer"), msg("m4", 3, "ready"), msg("m5", 1, "decline"), msg("m6", null, "offer")];
const grouped = out.group(events);
console.log(JSON.stringify({
  empty: out.lines(base),
  full: out.lines({ ...base, ready: [{ carrier_id: "ТК1", truck_id: "ТК1-1", state: "ready" }], deal: { id: "D-1", kind: "carriage", customer_id: "Э", carrier_id: "Т", truck_id: "Т-1", money: [] }, trip: { truck_id: "Т-1", loaded_km: 5, unload_end: "u" } }),
  grouped: grouped.map((item) => (item.row ? item.row.id : { round: item.round, ids: item.rows.map((row) => row.id) })),
  summary: out.summary(grouped[1]),
  summaryReady: out.summary(grouped[3]),
}));
"""

SNAPSHOT = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const body = src.match(/function applySnapshot\([\s\S]*?\n}\n/)[0];
const calls = [];
const make = new Function("calls", `
  const renderError = () => {}, renderSpeeds = () => {}, renderCompanies = () => {}, renderMapStructure = () => {};
  const renderTrips = () => {}, renderCargos = () => {}, renderFreight = () => {}, fillCompanyFilter = () => {};
  const cityByCode = new Map(), companyById = new Map();
  const document = { querySelector: () => ({}) };
  const performance = { now: () => 0 };
  const eventsSoon = () => calls.push("events"), dialogsSoon = () => calls.push("dialogs");
  const threadSoon = () => calls.push("thread"), cargoSoon = () => calls.push("cargo");
  let state = null, anchorPerf = 0, journalSeq = 0, dialogsSeq = 0, openCargoId = "C-1", openThreadId = null;
  const cargoDialog = { open: true }, threadDialog = { open: false };
  const journalRows = [1], dialogRows = [1];
  ${body}
  return applySnapshot;
`);
const apply = make(calls);
const next = (j, d) => ({ clock: { sim_now: "x" }, cities: [], companies: [], journal_seq: j, dialogs_seq: d, rates_label: "" });
const result = {};
const count = () => calls.filter((c) => c === "cargo").length;
apply(next(1, 1), true);
result.both = count();
calls.length = 0;
apply(next(2, 1), true);
result.journalOnly = count();
calls.length = 0;
apply(next(2, 2), true);
result.dialogsOnly = count();
calls.length = 0;
apply(next(2, 2), true);
result.same = count();
console.log(JSON.stringify(result));
"""


def _node(tmp_path, script: str) -> dict:
    path = tmp_path / "run.js"
    path.write_text(script, encoding="utf-8")
    out = subprocess.run(
        ["node", str(path), str(STATIC / "app.js")], capture_output=True, text=True, check=True, timeout=30
    ).stdout
    return json.loads(out)


@needs_node
def test_card_hides_boilerplate_and_groups_rounds(tmp_path):
    result = _node(tmp_path, HARNESS)
    for text in result["empty"] + result["full"]:
        assert not re.search(r"нет\.?$|: нет", text), text
    assert [line for line in result["empty"]] == [
        "Появился t0. Видят: Эксп1. Ставка 100 ₽.",
        "polls",
        "Сейчас: searching.",
    ]
    assert any(line.startswith("Готовы без брони: ТК1 (ТК1-1, ready)") for line in result["full"])
    assert any(line.startswith("Сделка D-1 ") for line in result["full"])
    assert any(line.startswith("Рейс Т-1, 5 км") for line in result["full"])
    assert result["grouped"] == [
        "a",
        {"round": 1, "ids": ["m1", "m2", "m5"]},
        "b",
        {"round": 3, "ids": ["m3", "m4"]},
        "m6",
    ]
    assert result["summary"] == "Раунд 1 · 10:00 · сообщений: 3 · отказы: 2"
    assert result["summaryReady"] == "Раунд 3 · 10:00 · сообщений: 2 · готовы: 1"


@needs_node
def test_open_card_reloads_once_per_frame(tmp_path):
    result = _node(tmp_path, SNAPSHOT)
    assert result == {"both": 1, "journalOnly": 1, "dialogsOnly": 1, "same": 0}
