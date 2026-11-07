"""Вкладка «Грузы и рейсы»: доли направлений прогона, живые грузы и три списка рейсов."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tksim.cargo.ladder import Ladder, make_ladder
from tksim.cargo.model import Cargo
from tksim.rates.provider import FixtureRateProvider, GapRateProvider
from tksim.sim.planner import TripPlan
from tksim.sim.runner import Deal, WorldSim
from tksim.web.app import create_app
from tksim.web.snapshot import build_snapshot
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def _sim(engine: WorldEngine, provider=None) -> WorldSim:
    return WorldSim(engine, provider or FixtureRateProvider.from_path(FIXTURE), seed=7)


def _ati_avg(sim: WorldSim, origin: str, dest: str) -> float | None:
    origin_city = sim.engine.scenario.city(origin)
    dest_city = sim.engine.scenario.city(dest)
    return sim.provider.quote(
        from_city_id=origin_city.city_id,
        to_city_id=dest_city.city_id,
        body_type="tent",
        weight_t=20.0,
    ).usable_average()


def _cargo(now, **overrides) -> Cargo:
    fields = dict(
        cargo_id="C-EXT",
        owner_company_id="Эксп1",
        visibility=("Эксп1", "ТК1"),
        shared=False,
        channel="private",
        origin="msk",
        dest="kzn",
        origin_city_id=3611,
        dest_city_id=80,
        weight_t=20.0,
        body_type="tent",
        load_from=now,
        load_to=now + timedelta(days=2),
        created_at=now,
        updated_at=now,
        price_rub=10_000.0,
        source="average_prices",
        vat_basis="without_vat",
        demo=True,
        ladder=Ladder(average_rub=10_000, step_pct=0, start_rub=10_000, ceiling_rub=14_000),
    )
    fields.update(overrides)
    return Cargo(**fields)


def _plan(cargo_id: str, now, **overrides) -> TripPlan:
    fields = dict(
        cargo_id=cargo_id,
        truck_id="ТК1-1",
        origin_city="msk",
        dest_city="kzn",
        deadhead_km=0,
        loaded_km=820,
        depart_at=now,
        arrive_pickup=now,
        load_start=now,
        load_end=now,
        arrive_dest=now + timedelta(hours=5),
        unload_end=now + timedelta(hours=8),
    )
    fields.update(overrides)
    return TripPlan(**fields)


def _deal(cargo_id: str, now, **overrides) -> Deal:
    fields = dict(
        deal_id=f"D-{cargo_id}",
        cargo_id=cargo_id,
        kind="carriage",
        customer_id="Эксп1",
        carrier_id="ТК1",
        truck_id="ТК1-1",
        offer_id=None,
        customer_price_rub=15_000,
        carrier_rate_rub=12_000,
        vat_basis="without_vat",
        created_at=now,
    )
    fields.update(overrides)
    return Deal(**fields)


def test_direction_shares_and_live_cargos_compare_to_ati_lane_average(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    born = now
    sim.add_cargo(
        _cargo(
            born,
            cargo_id="C-NEW",
            state="searching",
            price_rub=30_000,
            updated_at=born + timedelta(hours=4),
            created_at=born,
        )
    )
    sim.add_cargo(
        _cargo(
            born,
            cargo_id="C-OLD",
            state="new",
            price_rub=10_000,
            updated_at=born + timedelta(hours=1),
        )
    )
    sim.add_cargo(
        _cargo(
            born,
            cargo_id="C-GAP",
            state="new",
            origin="msk",
            dest="yar",
            dest_city_id=290,
            price_rub=None,
            ladder=None,
            source="gap",
            updated_at=born + timedelta(hours=3),
            visibility=("Эксп2", "ТК3"),
        )
    )
    sim.add_cargo(
        _cargo(
            born,
            cargo_id="C-ONE",
            state="new",
            origin="yar",
            dest="msk",
            origin_city_id=290,
            dest_city_id=3611,
            price_rub=5_000,
            updated_at=born,
            shared=True,
            owner_company_id=None,
            visibility=("Эксп1", "Эксп2"),
        )
    )
    sim.add_cargo(
        _cargo(
            born,
            cargo_id="C-DONE",
            state="delivered",
            price_rub=20_000,
            updated_at=born + timedelta(hours=5),
        )
    )

    freight = build_snapshot(sim, pulse=None)["freight"]
    stats = freight["cargos"]
    assert stats["created"] == 5
    assert stats["open"] == 4
    assert stats["delivered"] == 1
    assert stats["with_rate"] == 4
    assert stats["without_rate"] == 1
    assert stats["shared"] == 1
    assert stats["searching"] == 1

    by_pair = {(row["origin"], row["dest"]): row for row in freight["directions"]}
    assert list(by_pair)[0] == ("msk", "kzn")
    kazan = by_pair[("msk", "kzn")]
    assert kazan["count"] == 3
    assert kazan["share_pct"] == 60
    assert kazan["samples"] == 3
    assert kazan["avg_rub"] == 20_000
    msk_kzn = _ati_avg(sim, "msk", "kzn")
    msk_yar = _ati_avg(sim, "msk", "yar")
    yar_msk = _ati_avg(sim, "yar", "msk")
    assert msk_kzn == 60_680
    assert kazan["ati_avg_rub"] == msk_kzn
    assert kazan["ati_avg_rub"] != kazan["avg_rub"]
    assert kazan["weight"] == sim.generator.directions.weight("msk", "kzn")
    assert kazan["weight"] > 0
    total_weight = sum(sim.generator.directions.weights)
    assert kazan["weight_pct"] == 100.0 * kazan["weight"] / total_weight
    assert by_pair[("msk", "yar")]["count"] == 1
    assert by_pair[("msk", "yar")]["share_pct"] == 20
    assert by_pair[("msk", "yar")]["samples"] == 0
    assert by_pair[("msk", "yar")]["avg_rub"] is None
    assert by_pair[("msk", "yar")]["ati_avg_rub"] == msk_yar
    assert by_pair[("msk", "yar")]["ati_avg_rub"] is not None

    live = freight["live"]
    assert [row["id"] for row in live] == ["C-NEW", "C-GAP", "C-OLD", "C-ONE"]
    assert [row["state"] for row in live] == ["searching", "new", "new", "new"]
    assert live[0]["avg_rub"] == msk_kzn
    assert live[0]["vs_avg_pct"] == (30_000 - msk_kzn) / msk_kzn * 100
    assert "avg_samples" not in live[0]
    assert live[2]["vs_avg_pct"] == (10_000 - msk_kzn) / msk_kzn * 100
    assert live[1]["price_rub"] is None
    assert live[1]["avg_rub"] == msk_yar
    assert live[1]["vs_avg_pct"] is None
    assert live[1]["visibility"] == ["Эксп2", "ТК3"]
    alone = live[3]
    assert alone["avg_rub"] == yar_msk
    assert alone["vs_avg_pct"] == (5_000 - yar_msk) / yar_msk * 100
    assert alone["created_at"] == born.isoformat()
    assert "C-DONE" not in {row["id"] for row in live}


def test_direction_ati_average_is_none_when_provider_has_no_quote(engine: WorldEngine) -> None:
    sim = WorldSim(engine, GapRateProvider(), seed=7)
    sim.add_cargo(_cargo(engine.clock.now, cargo_id="C-GAP-DIR"))
    row = build_snapshot(sim, pulse=None)["freight"]["directions"][0]
    assert (row["origin"], row["dest"]) == ("msk", "kzn")
    assert row["ati_avg_rub"] is None
    assert row["avg_rub"] == 10_000
    assert row["samples"] == 1


def test_vs_avg_is_empty_when_ati_has_no_lane(engine: WorldEngine) -> None:
    sim = _sim(engine, GapRateProvider())
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-NOATI", state="searching", price_rub=30_000))
    freight = build_snapshot(sim, pulse=None)["freight"]
    row = freight["live"][0]
    assert row["price_rub"] == 30_000
    assert row["avg_rub"] is None
    assert row["vs_avg_pct"] is None
    assert freight["directions"][0]["ati_avg_rub"] is None
    assert freight["directions"][0]["avg_rub"] == 30_000


def test_trips_split_into_transit_waiting_and_completed(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-GO", state="in_transit"))
    sim.plans["C-GO"] = _plan("C-GO", now, origin_city="vlg", deadhead_km=0)
    sim.deals["C-GO"] = _deal("C-GO", now, pair_cargo_id="C-DONE", pair_deal_id="D-C-DONE")
    sim.add_cargo(_cargo(now, cargo_id="C-WAIT", state="assigned", origin="msk", dest="yar"))
    sim.plans["C-WAIT"] = _plan(
        "C-WAIT",
        now,
        truck_id="ТК2-1",
        dest_city="yar",
        depart_at=now + timedelta(hours=2),
        arrive_pickup=now + timedelta(hours=2),
        load_start=now + timedelta(hours=2),
        load_end=now + timedelta(hours=5),
        arrive_dest=now + timedelta(hours=9),
        unload_end=now + timedelta(hours=12),
    )
    sim.deals["C-WAIT"] = _deal(
        "C-WAIT",
        now,
        customer_id="Эксп2",
        carrier_id="ТК2",
        truck_id="ТК2-1",
        deal_id="D-C-WAIT",
    )
    sim.add_cargo(_cargo(now, cargo_id="C-DONE", state="delivered"))
    sim.plans["C-DONE"] = _plan(
        "C-DONE",
        now,
        depart_at=now - timedelta(hours=6),
        arrive_pickup=now - timedelta(hours=5),
        load_start=now - timedelta(hours=5),
        load_end=now - timedelta(hours=2),
        arrive_dest=now - timedelta(hours=1),
        unload_end=now,
    )
    sim.deals["C-DONE"] = _deal(
        "C-DONE",
        now,
        deal_id="D-C-DONE",
        pair_cargo_id="C-GO",
        pair_deal_id="D-C-GO",
    )
    sim.deals["C-GO"].pair_deal_id = "D-C-DONE"
    sim.add_cargo(_cargo(now, cargo_id="C-ROLL", state="assigned"))
    sim.plans["C-ROLL"] = _plan(
        "C-ROLL",
        now,
        origin_city="vlg",
        depart_at=now - timedelta(hours=1),
        arrive_pickup=now + timedelta(hours=2),
        load_start=now + timedelta(hours=2),
        load_end=now + timedelta(hours=5),
        arrive_dest=now + timedelta(hours=9),
        unload_end=now + timedelta(hours=12),
    )
    sim.add_cargo(_cargo(now, cargo_id="C-HOLD", state="assigned"))
    sim.plans["C-HOLD"] = _plan(
        "C-HOLD",
        now,
        depart_at=now + timedelta(hours=3),
        arrive_pickup=now + timedelta(hours=3),
        load_start=now + timedelta(hours=3),
        load_end=now + timedelta(hours=6),
        arrive_dest=now + timedelta(hours=10),
        unload_end=now + timedelta(hours=13),
    )
    sim.add_cargo(_cargo(now, cargo_id="C-GONE", state="expired"))
    sim.plans["C-GONE"] = _plan("C-GONE", now)

    snap = build_snapshot(sim, pulse=None)
    board = snap["freight"]["trips"]
    assert [row["cargo_id"] for row in board["in_transit_rows"]] == ["C-GO", "C-ROLL"]
    assert {row["cargo_id"] for row in board["waiting_rows"]} == {"C-WAIT", "C-HOLD"}
    assert [row["cargo_id"] for row in board["completed_rows"]] == ["C-DONE"]
    assert "C-GONE" not in {row["cargo_id"] for row in snap["trips"]}

    going = board["in_transit_rows"][0]
    assert going["phase"] == "in_transit"
    # Точки плана для полосы хода рейса на вкладке «Грузы и рейсы».
    assert going["from_city"] == "vlg"
    assert going["loaded_km"] == 820
    assert going["deadhead_km"] == 0
    plan = sim.plans["C-GO"]
    assert going["arrive_pickup"] == plan.arrive_pickup.isoformat()
    assert going["load_start"] == plan.load_start.isoformat()
    assert going["load_end"] == plan.load_end.isoformat()
    assert going["customer_id"] == "Эксп1"
    assert going["carrier_id"] == "ТК1"
    assert going["pair_cargo_id"] == "C-DONE"
    assert going["price_rub"] == 15_000
    assert going["rate_rub"] == 12_000
    money = {row["company_id"]: row for row in going["money"]}
    assert money["Эксп1"]["profit_rub"] == 3_000
    assert money["Эксп1"]["recognized"] is False
    assert money["ТК1"]["profit_rub"] == 2_000
    assert money["ТК1"]["revenue_rub"] == 12_000
    assert money["ТК1"]["cost_rub"] == 10_000

    done = board["completed_rows"][0]
    assert done["pair_cargo_id"] == "C-GO"
    assert {row["recognized"] for row in done["money"]} == {True}

    rolling = next(row for row in board["in_transit_rows"] if row["cargo_id"] == "C-ROLL")
    assert rolling["status"] == "to_pickup"
    assert rolling["empty"] is True
    waiting = next(row for row in board["waiting_rows"] if row["cargo_id"] == "C-HOLD")
    assert waiting["status"] == "to_pickup"
    assert waiting["phase"] == "waiting"


def test_freight_lists_every_completed_trip_and_the_map_keeps_twenty(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    for index in range(21):
        cargo_id = f"C-{index:04d}"
        sim.add_cargo(_cargo(now, cargo_id=cargo_id, state="delivered"))
        sim.plans[cargo_id] = _plan(cargo_id, now, unload_end=now + timedelta(hours=index))
    snap = build_snapshot(sim, pulse=None)
    completed = [row for row in snap["trips"] if row["phase"] == "completed"]
    assert len(completed) == 20
    assert completed[0]["cargo_id"] == "C-0020"
    assert "C-0000" not in {row["cargo_id"] for row in snap["trips"]}
    assert snap["freight"]["trips"]["completed"] == 21
    assert snap["freight"]["trips"]["completed_rows"][0]["cargo_id"] == "C-0020"
    assert snap["freight"]["trips"]["completed_rows"][-1]["cargo_id"] == "C-0000"


def test_price_step_moves_the_update_time(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    ladder = make_ladder(10_000, 5)
    flat = make_ladder(10_000, 0)
    rising = _cargo(now, cargo_id="C-LAD", price_rub=ladder.start_rub, ladder=ladder, updated_at=now)
    still = _cargo(now, cargo_id="C-FLAT", price_rub=flat.start_rub, ladder=flat, updated_at=now)
    sim.add_cargo(rising)
    sim.add_cargo(still)
    later = sim._later(now, 3600)
    for stream in sim.generator._streams:
        stream.next_at = sim._later(now, 100 * 3600)
    engine.advance_to(later)
    sim._refresh()
    assert rising.price_rub > ladder.start_rub
    assert rising.updated_at == later
    assert still.price_rub == flat.start_rub
    assert still.updated_at == now


def test_freight_tab_markup(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "freight.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        page = client.get("/").text
        js = client.get("/static/app.js").text
        assert 'id="map"' in page
        assert 'id="view-map"' in page
        assert 'id="view-freight"' in page
        assert 'id="tab-freight"' in page
        assert "Грузы и рейсы" in page
        assert "Появился" in page and "Обновлён" in page and "К средней" in page and "Кто видит" in page
        live_head = page[page.index('id="live-cargos"') : page.index('id="trips-transit"')]
        assert "<th>Статус</th>" in live_head
        assert live_head.index("<th>Направление</th>") < live_head.index("<th>Статус</th>") < live_head.index("<th>Погрузка</th>")
        assert "Ожидаемая доля" in page
        assert "Средняя ATI" in page
        assert "Средняя в прогоне" in page
        assert "нет данных ATI" in js
        assert "ati_avg_rub" in js
        assert 'id="trips-transit"' in page
        assert 'id="trips-waiting"' in page
        assert 'id="trips-done"' in page
        assert ">В пути<" in page and ">Ожидание<" in page and ">Завершённые<" in page
        # Рейсы — таблицы, строка на рейс, а не абзацы в списке.
        for table_id in ("trips-transit", "trips-waiting", "trips-done"):
            assert f'<table class="freight-table trip-table" id="{table_id}">' in page
            assert f'id="{table_id}-count"' in page
        assert '<ul id="trips-' not in page
        assert "<tfoot></tfoot>" in page
        assert "прибыль ожидается" in page and "прибыль заработана" in page
        assert 'id="panel-trips"' in page and 'id="panel-cargos"' in page
        assert "один груз" not in page
        assert "selectDash" in js
        assert 'entityHref("cargo"' in js
        assert 'entityHref("trip"' in js
        assert "один груз" in js
        assert "нет данных ATI" in js
        assert "средняя ATI" in js
        assert "не выехал" in js
        assert "ждёт погрузки" in js
        assert "const TRIP_COLUMNS" in js
        assert "function freightTripItem" not in js
        assert "function cargoStateRu" in js
        assert 'state === "in_transit") return "в пути"' in js
        assert "label(state)" in js
        assert "cell(cargoStateRu(row.state))" in js
        assert "td.colSpan = 8" in js
        assert "loadDays(row.load_from, row.load_to)" in js
        assert "when(row.load_from)" not in js
        assert "when(row.load_to)" not in js
        fmt = client.get("/static/format.js").text
        assert "function loadDays(" in fmt
        assert "function day(" in fmt
        assert "showPane" not in js
        assert "tab-journal" not in js
        state = client.get("/api/state").json()
        assert "freight" in state
        assert state["freight"]["live"] == []
        assert state["freight"]["directions"] == []
        assert state["freight"]["trips"]["in_transit_rows"] == []


needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")
STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

DIRECTION_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
function el() {
  return {
    children: [],
    className: "",
    textContent: "",
    colSpan: 1,
    append(...nodes) { this.children.push(...nodes); },
  };
}
let target = [];
const document = {
  createElement: el,
  querySelector() {
    return { replaceChildren(...nodes) { target = nodes; } };
  },
};
function unchanged() { return false; }
function cityName(code) { return code; }
function money(value) { return String(Math.round(Number(value))); }
function sharePct(value) { return value == null ? "—" : String(value); }
eval([pick("cell"), pick("directionLabel"), pick("renderDirectionTable")].join("\n"));
renderDirectionTable([]);
const empty = { colSpan: target[0].children[0].colSpan, text: target[0].children[0].textContent };
function cells(tr) { return tr.children.map((td) => td.textContent); }
renderDirectionTable([
  { origin: "msk", dest: "kzn", count: 3, share_pct: 60, weight: 12, weight_pct: 8, avg_rub: 20000, samples: 3, ati_avg_rub: 60680 },
  { origin: "msk", dest: "yar", count: 1, share_pct: 20, weight: 1, weight_pct: 1, avg_rub: null, samples: 0, ati_avg_rub: null },
  { origin: "yar", dest: "msk", count: 1, share_pct: 20, weight: 1, weight_pct: 1, avg_rub: 5000, samples: 1, ati_avg_rub: 23088 },
]);
console.log(JSON.stringify({
  emptyColSpan: empty.colSpan,
  emptyText: empty.text,
  kazan: cells(target[0]),
  gap: cells(target[1]),
  one: cells(target[2]),
}));
"""

TRIP_TABLE_HARNESS = r"""
const src = require("fs").readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
function money(value) { return String(Math.round(Number(value))); }
eval(["tripStage", "tripMoney", "tripTotals", "tripDealText", "signedMoney", "tripParts", "workSpan", "tripProgress"].map(pick).join("\n"));
const H = 3600000;
const t0 = Date.parse("2026-11-04T09:00:00+03:00");
const iso = (ms) => new Date(ms).toISOString();
const own = {
  kind: "own_fleet", customer_id: "ТК1", carrier_id: "ТК1", price_rub: 100000, rate_rub: 100000,
  money: [{ company_id: "ТК1", role: "carrier", revenue_rub: 100000, cost_rub: 80000, profit_rub: 20000 }],
};
const carriage = {
  kind: "carriage", customer_id: "Эксп1", carrier_id: "ТК2", price_rub: 60000, rate_rub: 50000,
  money: [
    { company_id: "Эксп1", role: "forwarder", revenue_rub: 60000, cost_rub: 50000, profit_rub: 10000 },
    { company_id: "ТК2", role: "carrier", revenue_rub: 50000, cost_rub: 55000, profit_rub: -5000 },
  ],
};
const plan = {
  origin: "msk", from_city: "vlg",
  depart_at: iso(t0), arrive_pickup: iso(t0 + 2 * H), load_start: iso(t0 + 3 * H),
  load_end: iso(t0 + 5 * H), arrive_at: iso(t0 + 8 * H), unload_end: iso(t0 + 10 * H),
};
const local = { ...plan, from_city: "msk", depart_at: plan.load_start };
console.log(JSON.stringify({
  stages: {
    notDeparted: tripStage({ status: "to_pickup", phase: "waiting", empty: true }, t0),
    deadhead: tripStage({ status: "to_pickup", phase: "in_transit", empty: true }, t0),
    loaded: tripStage({ status: "in_transit", phase: "in_transit" }, t0),
    waitsLoad: tripStage({ status: "loading", phase: "waiting", load_start: plan.load_start }, t0 + 2.5 * H),
    loading: tripStage({ status: "loading", phase: "waiting", load_start: plan.load_start }, t0 + 4 * H),
    unloading: tripStage({ status: "unloading", phase: "waiting" }, t0),
    delivered: tripStage({ status: "delivered", phase: "completed" }, t0),
  },
  own: tripMoney(own),
  carriage: tripMoney(carriage),
  noDeal: tripMoney({ kind: null, price_rub: null, rate_rub: null, money: [] }),
  totals: tripTotals([own, carriage]),
  emptyTotals: tripTotals([{ money: [] }]),
  deals: [tripDealText(own), tripDealText(carriage), tripDealText({})],
  signed: [signedMoney(12000), signedMoney(-9487), signedMoney(0), signedMoney(null)],
  parts: tripParts(plan).map(([kind, a, b]) => [kind, (b - a) / H]),
  localParts: tripParts(local).map(([kind, a, b]) => [kind, (b - a) / H]),
  progress: [
    tripProgress(t0, t0 + 10 * H, t0 - H),
    tripProgress(t0, t0 + 10 * H, t0 + 5 * H),
    tripProgress(t0, t0 + 10 * H, t0 + 11 * H),
  ],
}));
"""

LOAD_DAYS_RUN = r"""
const src = require("fs").readFileSync(process.argv[2], "utf8");
eval(src);
console.log(JSON.stringify({
  same: loadDays("2026-11-04T14:55:00+03:00", "2026-11-04T23:00:00+03:00"),
  span: loadDays("2026-11-04T14:55:00+03:00", "2026-11-06T11:51:00+03:00"),
  mskMidnight: loadDays("2026-11-04T21:00:00Z", "2026-11-04T22:30:00Z"),
  empty: loadDays(null, null),
  whenStill: when("2026-11-04T14:55:00+03:00"),
}));
"""


@needs_node
def test_direction_table_shows_ati_and_run_mean(tmp_path: Path) -> None:
    harness = tmp_path / "direction_table.js"
    harness.write_text(DIRECTION_HARNESS, encoding="utf-8")
    script = subprocess.run(
        ["node", str(harness), str(STATIC / "app.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(script.stdout)
    assert payload["emptyColSpan"] == 7
    assert payload["emptyText"] == "Грузов ещё нет"
    assert payload["kazan"][-2] == "60680 ₽"
    assert payload["kazan"][-1] == "20000 ₽"
    assert payload["gap"][-2] == "нет данных ATI"
    assert payload["gap"][-1] == "—"
    assert payload["one"][-1] == "5000 ₽, один груз"
    assert "нет данных ATI" not in payload["one"][-1]


@needs_node
def test_load_column_shows_dates_without_times(tmp_path: Path) -> None:
    script = tmp_path / "load_days.js"
    script.write_text(LOAD_DAYS_RUN, encoding="utf-8")
    static = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static" / "format.js"
    out = subprocess.run(
        ["node", str(script), str(static)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    ).stdout
    payload = json.loads(out)
    assert payload["same"] == "04.11"
    assert payload["span"] == "04.11–06.11"
    assert payload["mskMidnight"] == "05.11"
    assert payload["empty"] == "—"
    assert payload["whenStill"] == "04.11 14:55"
    assert ":" not in payload["same"]
    assert ":" not in payload["span"]


@needs_node
def test_trip_table_stage_money_and_bar(tmp_path: Path) -> None:
    harness = tmp_path / "trip_table.js"
    harness.write_text(TRIP_TABLE_HARNESS, encoding="utf-8")
    out = subprocess.run(
        ["node", str(harness), str(STATIC / "app.js")],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    payload = json.loads(out)
    assert payload["stages"] == {
        "notDeparted": "не выехал",
        "deadhead": "порожний подгон",
        "loaded": "гружёный",
        "waitsLoad": "ждёт погрузки",
        "loading": "погрузка",
        "unloading": "выгрузка",
        "delivered": "доставлен",
    }
    # Свой парк: ставки ТК и прибыли экспедитора нет, себестоимость — у ТК.
    assert payload["own"] == {"price": 100000, "rate": None, "cost": 80000, "forwarder": None, "carrier": 20000}
    assert payload["carriage"] == {"price": 60000, "rate": 50000, "cost": 55000, "forwarder": 10000, "carrier": -5000}
    assert payload["noDeal"] == {"price": None, "rate": None, "cost": None, "forwarder": None, "carrier": None}
    # Итого: суммы по тем, у кого число есть; пустая колонка — «—», не ноль.
    assert payload["totals"] == {"price": 160000, "rate": 50000, "cost": 135000, "forwarder": 10000, "carrier": 15000}
    assert payload["emptyTotals"]["forwarder"] is None
    assert payload["deals"] == ["свой парк", "Эксп1 → ТК2", "—"]
    assert payload["signed"] == ["+12000", "−9487", "0", "—"]
    # Подгон, погрузка (с ожиданием окна), путь, выгрузка — как на диаграмме «Парк».
    assert payload["parts"] == [["empty", 2], ["hold", 3], ["move", 3], ["hold", 2]]
    # Машина уже в городе погрузки: подгона нет.
    assert payload["localParts"] == [["hold", 2], ["move", 3], ["hold", 2]]
    assert payload["progress"] == [0, 0.5, 1]
