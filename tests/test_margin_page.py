"""Страница «Маржа»: данные прогона в /api/margin-model и формулы margin-model.js один в один с rules.py."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from test_unclaimed_raise import _cargo
from tksim.agents.rules import (
    POSITION_HORIZON,
    POSITION_ROUNDS,
    ROUTE_DAY_STEP,
    ROUTE_EMPTY_STEP,
    PositionLane,
    RouteScore,
    away_tail,
    carrier_margin,
    chain_margin,
    combined_margin_clears,
    direction_margin,
    idle_relief,
    minimum_combined_rate,
    minimum_day_rate,
    minimum_rate,
    minimum_second_leg_rate,
    offer_rate,
    passes_margin,
    position_shift,
    position_values,
    round_pair_allowed,
    starting_margin_pct,
)
from tksim.algorithm import POSITION_SHARE_DEFAULT, ROUTE_DAY_MIN_DEFAULT, ROUTE_DAY_WAIT_DEFAULT
from tksim.cargo.ladder import make_ladder
from tksim.money import rubles
from tksim.rates.snapshot import open_default_provider
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.web.margin import build_margin_model
from tksim.world.movement import add_work, movement_seconds, same_day_load, same_day_unload, work_between

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"
MODEL = STATIC / "margin-model.js"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="нужен node")


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    # Ставки — из снимка репозитория, а не из пользовательского каталога.
    data = Path(__file__).resolve().parents[1] / "data"
    monkeypatch.setattr("tksim.web.session.open_default_provider", lambda: open_default_provider(data))
    app = create_app(
        db_path=tmp_path / "web.sqlite",
        seed=4,
        autostart=False,
        settings_path=tmp_path / "system_settings.json",
        company_settings_path=tmp_path / "company_settings.json",
    )
    return TestClient(app)


def _model(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    with _client(tmp_path, monkeypatch) as client:
        response = client.get("/api/margin-model")
        assert response.status_code == 200
        return response.json()


def test_round_page_counts_the_chain_from_the_first_unload():
    """Порог второго плеча на /margin считает хвост по выгрузке первого, не по его погрузке."""
    source = (STATIC / "margin.js").read_text(encoding="utf-8")
    assert "secondLegAwayTrips(unload," in source
    assert "pickup === carrier.home" not in source


def test_margin_model_carries_live_inputs(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        model = client.get("/api/margin-model").json()
        scenario = client.app.state.session.sim.engine.scenario
        provider = client.app.state.session.sim.provider
        page = client.get("/margin")
        index = client.get("/")
    assert page.status_code == 200
    assert "margin-model.js" in page.text and "margin.js" in page.text
    assert 'href="/margin"' in index.text

    assert model["rates"] == "average_prices"
    assert len(model["cities"]) == 9
    assert len(model["lanes"]) == 72
    by_lane = {(lane["from"], lane["to"]): lane for lane in model["lanes"]}
    for lane in scenario.lanes:
        row = by_lane[(lane.origin, lane.dest)]
        assert row["km"] == lane.km
        quote = provider.quote(
            from_city_id=scenario.city(lane.origin).city_id,
            to_city_id=scenario.city(lane.dest).city_id,
            body_type="tent",
            weight_t=20,
        )
        assert row["average_rub"] == quote.usable_average()
        assert row["spread_rub_per_km"] == quote.spread_rub_per_km

    carriers = {row["id"]: row for row in model["companies"] if row["kind"] == "carrier"}
    assert {key: row["cost_rub_per_km"] for key, row in carriers.items()} == {"ТК1": 75, "ТК2": 77, "ТК3": 79}
    assert carriers["ТК1"]["tuning"] == {
        "home_direction_margin": 4.0,
        "idle_margin_discount": 1.0,
        "chain_surcharge": 3.0,
        "round_trip_margin_pct": 5.0,
        "concession_step": 0.0,
    }
    forwarder = next(row for row in model["companies"] if row["id"] == "Эксп1")
    assert forwarder["policy"]["margin_pct"] == 15
    assert forwarder["policy"]["margin_floor_pct"] == 10
    assert forwarder["policy"]["margin_lift_max_pct"] == 20
    assert model["movement"]["speed_kmh"] == 70
    assert model["movement"]["load_unload_hours"] == 2
    assert "empty_cost_rub_per_km" not in model["movement"]
    assert {key: row["empty_cost_rub_per_km"] for key, row in carriers.items()} == {
        "ТК1": 60,
        "ТК2": 61.6,
        "ТК3": 63.2,
    }
    assert model["day"] == {"start": "08:00", "end": "18:00", "dialog_cutoff_min": 20}
    assert model["constants"] == {
        "instant_margin_extra": 5.0,
        "direction_from_home": 12.0,
        "direction_other": 10.0,
        "idle_cap": 8.0,
        "chain_cap": 9.0,
        "margin_cap": 30.0,
        "route_day_step": ROUTE_DAY_STEP,
        "route_empty_step": ROUTE_EMPTY_STEP,
    }
    assert model["mean_spread_rub_per_km"] == pytest.approx(client.app.state.session.sim._mean_spread)
    # Числа схемы, которыми прогон правит порог и круг: у ТК есть, у экспедитора нет.
    for row in carriers.values():
        assert row["params"] == {
            "position_value_share_pct": POSITION_SHARE_DEFAULT,
            "route_day_min": ROUTE_DAY_MIN_DEFAULT,
            "route_day_wait_hours": ROUTE_DAY_WAIT_DEFAULT,
        }
    assert forwarder["params"] is None


def test_margin_model_follows_company_settings(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        payload = {
            key: value
            for key, value in client.get("/api/companies/ТК2/settings").json().items()
            if key not in {"id", "name", "kind", "companies", "cities", "fleet_pending"}
        }
        payload["cost_rub_per_km"] = 90
        saved = client.post("/api/companies/ТК2/settings", json=payload)
        assert saved.status_code == 200, saved.text
        model = client.get("/api/margin-model").json()
    carrier = next(row for row in model["companies"] if row["id"] == "ТК2")
    assert carrier["cost_rub_per_km"] == 90


PAGE_RUNNER = r"""
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const M = require(path.join(process.argv[2], "margin-model.js"));
const src = fs.readFileSync(path.join(process.argv[2], "margin.js"), "utf8");
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const names = ["parseHHMM", "company", "laneOf", "kmBetween", "liftEligible", "ladderInput", "buildInput", "positions", "positionValue", "positionShift", "legShift"];
const functions = names.map((name) => {
  const start = src.indexOf(`  function ${name}(`);
  if (start < 0) throw new Error(`missing ${name}`);
  return src.slice(start, src.indexOf("\n  }\n", start) + 5);
}).join("\n");
const state = { data: data.model, lanes: new Map(data.model.lanes.map((lane) => [`${lane.from}>${lane.to}`, lane])) };
const out = data.controls.map((controls) => {
  const input = vm.runInNewContext(functions + "\nbuildInput(controls, controls.origin, controls.dest)", { state, controls, M });
  const sim = M.simulate(input);
  return {
    stepPct: input.stepPct,
    shift: input.shift,
    ceiling: sim.ladder.ceiling,
    prices: Array.from({ length: 9 }, (_, hour) => sim.price(hour)),
    hasDeal: sim.deal !== null,
    quote: sim.quote && sim.quote.rate,
    threshold0: sim.threshold(0),
    base0: sim.base(0),
  };
});
console.log(JSON.stringify(out));
"""


@needs_node
@pytest.mark.parametrize("raise_pct", [5, 0, 8])
def test_margin_page_uses_live_ladder_settings(tmp_path, monkeypatch, raise_pct):
    with _client(tmp_path, monkeypatch) as client:
        settings = client.get("/api/settings").json()
        assert "unclaimed_raise_max_carrier_pct" not in settings["cargo"]
        assert "unclaimed_raise_max_group_pct" not in settings["cargo"]
        settings["cargo"]["unclaimed_raise_pct"] = raise_pct
        saved = client.post("/api/settings", json=settings)
        assert saved.status_code == 200, saved.text
        model = client.get("/api/margin-model").json()
        assert model["ladder"]["raise_pct"] == raise_pct
        assert model["ladder"]["start_delta"] == settings["cargo"]["solo_start_markup_pct"] / 100
        assert model["ladder"]["ceiling_markup_pct"] == settings["cargo"]["solo_ceiling_markup_pct"]
        assert "ceiling_delta" not in model["ladder"]
        assert "carrier_ceiling_delta" not in model["ladder"]
        lane = next(row for row in model["lanes"] if (row["from"], row["to"]) == ("msk", "kzn"))
        assert lane["ceiling_rub"] is not None and lane["ceiling_rub"] > 10_000
        lane["average_rub"] = 10_000
        carrier = next(row for row in model["companies"] if row["id"] == "ТК1")
        carrier["cost_rub_per_km"] = 10_000 / lane["km"]
        controls = [
            dict(
                origin="msk",
                dest="kzn",
                channel=channel,
                carrierId="ТК1",
                forwarderId="Эксп1",
                truckCity="msk",
                idle0=0,
                away=0,
                stepPct=step,
                appearMin=480,
                lift=0,
                tuning=carrier["tuning"],
                params=carrier["params"],
                boardMinutes=0,
            )
            for channel in ("own", "forwarder")
            for step in (0, 2.5, 5)
        ]
        script = tmp_path / "page.js"
        script.write_text(PAGE_RUNNER, encoding="utf-8")
        data = tmp_path / "page.json"
        data.write_text(json.dumps({"model": model, "controls": controls}), encoding="utf-8")
        completed = subprocess.run(
            ["node", str(script), str(STATIC), str(data)], capture_output=True, text=True, check=True, timeout=60
        )
        results = json.loads(completed.stdout)
        session = client.app.state.session
        now = session.engine.clock.now
        cargos = []
        values = next(row for row in model["positions"]["carriers"] if row["id"] == "ТК1")["values"]
        shift = position_shift(values["msk"], values["kzn"], carrier["params"]["position_value_share_pct"])
        assert shift < 0, "Казань хуже Москвы: рейс туда у ТК1 дороже на поправку"
        for index, (control, result) in enumerate(zip(controls, results, strict=True)):
            own = control["channel"] == "own"
            assert result["stepPct"] == control["stepPct"] * raise_pct / 5
            assert result["ceiling"] == lane["ceiling_rub"]
            # Порог ТК на странице — с поправкой на ценность города, как в прогоне: порог машины − поправка.
            assert result["shift"] == shift
            assert result["threshold0"] == max(0, result["base0"] - shift)
            if not own:
                assert result["quote"] is None or result["quote"] >= result["threshold0"]
            cargo = _cargo(
                now, make_ladder(10_000, control["stepPct"]), f"C-MARGIN-{index}", owner="ТК1" if own else "Эксп1"
            )
            session.sim.add_cargo(cargo)
            cargos.append(cargo)
        for hour in range(9):
            session.engine.clock.jump_to(now + timedelta(hours=hour))
            session.sim._refresh()
            assert [cargo.price_rub for cargo in cargos] == [row["prices"][hour] for row in results]


RUNNER = r"""
const M = require(process.argv[2]);
const cases = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));
const out = {};
for (const [name, rows] of Object.entries(cases.calls)) {
  out[name] = rows.map((args) => {
    switch (name) {
      case "rubles": return M.rubles(...args);
      case "offerRate": return M.offerRate(...args);
      case "directionMargin": return M.directionMargin(...args);
      case "idleRelief": return M.idleRelief(...args);
      case "chainMargin": return M.chainMargin(...args);
      case "secondLegAwayTrips": return M.secondLegAwayTrips(...args);
      case "carrierMargin": return M.carrierMargin({ direction: args[0], idleHours: args[1], awayTrips: args[2], idleDiscount: args[3], chainSurcharge: args[4] });
      case "passesMargin": return M.passesMargin(...args);
      case "minimumRate": return M.minimumRate(...args);
      case "combinedMarginClears": return M.combinedMarginClears(...args);
      case "roundPairAllowed": return M.roundPairAllowed(...args);
      case "minimumCombinedRate": return M.minimumCombinedRate(...args);
      case "minimumSecondLegRate": return M.minimumSecondLegRate(...args);
      case "positionShift": return M.positionShift(...args);
      case "minimumDayRate": return M.minimumDayRate(...args);
      case "routeScore": {
        const score = M.routeScore({ moneyRub: args[0], positionRub: args[1], days: args[2], emptyKm: args[3], loadedKm: args[4] });
        return [score.resultRub, score.dayRub, score.emptyShare, score.clears(args[5]), ...score.rank()];
      }
      case "dayNorm": return M.dayNorm(...args);
      case "planLeg": {
        const clock = M.makeClock({ dayStartMin: 480, dayEndMin: 1080, cutoffMin: 20, appearMin: args[0] });
        const leg = M.planLeg(clock, args[1], { deadheadKm: args[2], loadedKm: args[3], speedKmh: args[4], dwellHours: args[5] });
        const end = clock.wall(leg.unloadEnd, true);
        return [leg.arrivePickup, leg.loadStart, leg.loadEnd, leg.arriveDest, leg.unloadEnd, clock.calendarHours(leg.unloadEnd, true), end.day, end.minutes];
      }
      case "startingMarginPct": return M.startingMarginPct({ desired: args[0], liftMax: args[1], spread: args[2], meanSpread: args[3], roll: args[4] });
      case "ladder": {
        const ladder = M.makeLadder(args[0], args[1]);
        return [ladder.average, ladder.start, ladder.ceiling, ...args[2].map((h) => M.ladderPrice(ladder, h))];
      }
      case "loadedCost": return M.loadedCost(...args);
      case "emptyCost": return M.emptyCost(...args);
      default: throw new Error(name);
    }
  });
}
out.sims = cases.sims.map((input) => {
  const sim = M.simulate(input);
  return {
    cost: sim.cost,
    quote: sim.quote && { t: sim.quote.t, rate: sim.quote.rate, ceiling: sim.quote.ceiling },
    deal: sim.deal && { t: sim.deal.t, offerAt: sim.deal.offerAt ?? null, rate: sim.deal.rate, price: sim.deal.price, carrier: sim.deal.carrierProfit, forwarder: sim.deal.forwarderProfit },
    failure: sim.failure && sim.failure.kind,
    cutAt: sim.cutAt,
    shift: sim.shift,
    base0: sim.base(0),
  };
});
console.log(JSON.stringify(out));
"""


def _run_model(tmp_path: Path, cases: dict) -> dict:
    script = tmp_path / "run.js"
    script.write_text(RUNNER, encoding="utf-8")
    data = tmp_path / "cases.json"
    data.write_text(json.dumps(cases), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(MODEL), str(data)], capture_output=True, text=True, check=False, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    return json.loads(completed.stdout)


@needs_node
def test_js_formulas_match_rules(tmp_path):
    costs = [0, 1, 37275.0, 61500, 92246, 123456.5, 99999.99]
    margins = [-3.5, 0, 1.33, 4, 10, 12, 12.5, 17.4, 30, 35]
    rates = [0, 1, 41748, 63960, 63959, 70000.5, 101471]
    lanes = [(60550, 3.5), (50880, 2.0), (48710, 5.0), (162000, 0.0), (29320.4, 4.37)]
    calls: dict[str, list[list]] = {
        "rubles": [[v] for v in [0, 0.5, 1.5, 2.5, 41747.5, 41747.49999, 12345.678, -2.5, -0.4, 2.675, 1e-7]],
        "offerRate": [[p, m] for p in [0, 48336, 57523, 71232.4, 99999] for m in [0, 10, 15, 17.5, 35]],
        "directionMargin": [
            [o, d, h, hm]
            for o, d, h in [("kzn", "msk", "msk"), ("msk", "kzn", "msk"), ("kzn", "sam", "msk"), ("msk", "msk", "msk")]
            for hm in [4, 0, -2.5, 7]
        ],
        "idleRelief": [[h, d] for h in [-5, 0, 1, 2.9, 3, 13, 24, 25, 100] for d in [0, 1, 0.5, 2.5]],
        "chainMargin": [[n, s] for n in [0, 1, 2, 3, 4] for s in [0, 3, 2.5, 5]],
        "secondLegAwayTrips": [
            ["kzn", "msk", 0],
            ["msk", "msk", 0],
            ["msk", "msk", 2],
            ["kzn", "msk", 2],
            ["nnov", "msk", 1],
        ],
        "carrierMargin": [
            [dir_, idle, away, disc, ch]
            for dir_ in [4, 10, 12, 40, -1]
            for idle in [0, 5, 13, 30]
            for away in [0, 2, 5]
            for disc, ch in [(1, 3), (2.5, 0.5)]
        ],
        "passesMargin": [[r, c, m] for r in rates for c in costs for m in margins],
        "minimumRate": [[c, m] for c in costs for m in margins],
        "combinedMarginClears": [
            [ra, rb, ca, cb, t]
            for ra, rb in [(63960, 97774), (34780, 61691), (34780, 61690), (0, 0)]
            for ca, cb in [(32232, 59645), (61500, 61500), (0, 0)]
            for t in [5, 0, 7.5]
        ],
        "roundPairAllowed": [
            [ra, rb, ca, cb, t]
            for ra, rb, ca, cb, t in [
                (7001, 14000, 10000, 10000, 5),
                (10000, 14000, 10000, 10000, 5),
                (10500, 10500, 10000, 10000, 5),
                (10501, 10501, 10000, 10000, 5),
                (9000, 9000, 10000, 10000, -20),
            ]
        ]
        + [
            [30000, 10000, 20000, 10000, 5, 20],
            [30000, 12000, 20000, 10000, 5, 20],
            [30000, 11999, 20000, 10000, 5, 20],
            [30000, 10000, 20000, 10000, 5, 0],
        ],
        "minimumSecondLegRate": [
            [57523, 119590, 30450, 6, 20],
            [57523, 119590, 30450, 6, 0],
            [7001, 10000, 10000, 5, 20],
            [30000, 10000, 20000, 5, 20],
            [20000, 10000, 10000, 5, 1e308],
        ],
        "minimumCombinedRate": [[21_000, 10_000, 10_000, 5]]
        + [
            [pr, c, pc, t]
            for pr in [0, 34780, 63960, 500000]
            for c in [59645, 61500, 0]
            for pc in [32232, 61500]
            for t in [5, 0, 12.5]
        ],
        "startingMarginPct": [
            [15, 20, s, ms, roll]
            for s, ms in [(42.0, 29.28), (16.6, 29.28), (None, 29.28), (30.0, None)]
            for roll in [0, 0.37, 1]
        ],
        "ladder": [[avg, step, list(range(0, 40, 3))] for avg, step in lanes],
        "loadedCost": [[r, km] for r in [75, 77, 79, 75.5] for km in [312, 497, 1752]],
        "emptyCost": [[rate, km] for rate in [0, 60, 63.2, 75] for km in [0, 312, 1752]],
        "positionShift": [
            [start, dest, share]
            for start, dest in [
                (40_353, -24_759),
                (-24_759, 40_353),
                (4_448, 4_448),
                (None, 40_353),
                (40_353, None),
                (1, 2),
            ]
            for share in [100, 50, 33.3, 0, -10]
        ],
        "minimumDayRate": [
            [cost, other, days, floor]
            for cost in [10_000, 61_500.0]
            for other in [-5_000, 0, 4_000, 40_000]
            for days in [0, 1.5, 2.5, 6.0]
            for floor in [0, 3_000, 5_000]
        ],
        "routeScore": [
            [money, position, days, empty, loaded, floor]
            for money, position in [(20_000, -5_000), (12_345, 0), (-3_000, 9_000), (0, 0)]
            for days in [0, 1.0, 2.5, 6.3]
            for empty, loaded in [(600, 1_400), (0, 1_000), (0, 0), (250, 750)]
            for floor in [0, 5_000]
        ],
        "dayNorm": [[norm, wait, idle] for norm in [0, 5_000] for wait in [0, 20] for idle in [-1, 0, 5, 20, 33]],
        # Приезд ровно в конец дня: (0, 560) с 08:00, (0, 280) с 12:00, (0, 1260) — через полный день.
        "planLeg": [
            [appear, free, dead, loaded, 70, dwell]
            for appear in [480, 720]
            for free in [0, 3.5, 10, 12.25]
            for dead, loaded in [(0, 560), (0, 280), (0, 1260), (0, 0), (140, 420), (700, 1050), (210, 350)]
            for dwell in [0, 2]
        ],
    }
    sims = _sim_cases()
    result = _run_model(tmp_path, {"calls": calls, "sims": [case["input"] for case in sims]})

    expected = {
        "rubles": [rubles(*args) for args in calls["rubles"]],
        "offerRate": [offer_rate(*args) for args in calls["offerRate"]],
        "directionMargin": [direction_margin(o, d, h, home_margin=hm) for o, d, h, hm in calls["directionMargin"]],
        "idleRelief": [idle_relief(h, per_three_hours=d) for h, d in calls["idleRelief"]],
        "chainMargin": [chain_margin(n, per_trip=s) for n, s in calls["chainMargin"]],
        "secondLegAwayTrips": [
            away_tail(["away"] * before + [unload], home) for unload, home, before in calls["secondLegAwayTrips"]
        ],
        "carrierMargin": [
            carrier_margin(direction=a, idle_hours=b, away_trips=c, idle_discount=d, chain_surcharge=e)
            for a, b, c, d, e in calls["carrierMargin"]
        ],
        "passesMargin": [passes_margin(*args) for args in calls["passesMargin"]],
        "minimumRate": [minimum_rate(*args) for args in calls["minimumRate"]],
        "combinedMarginClears": [
            combined_margin_clears(a, b, c, d, threshold_pct=t) for a, b, c, d, t in calls["combinedMarginClears"]
        ],
        "roundPairAllowed": [
            round_pair_allowed(a, b, c, d, threshold_pct=t)
            if len(args) == 5
            else round_pair_allowed(a, b, c, d, threshold_pct=t, lift_pct=lift)
            for args in calls["roundPairAllowed"]
            for a, b, c, d, t, *rest in [args]
            for lift in [rest[0] if rest else None]
        ],
        "minimumSecondLegRate": [
            minimum_second_leg_rate(first, second, partner, threshold_pct=t, lift_pct=lift)
            for first, second, partner, t, lift in calls["minimumSecondLegRate"]
        ],
        "minimumCombinedRate": [
            minimum_combined_rate(a, b, c, threshold_pct=t) for a, b, c, t in calls["minimumCombinedRate"]
        ],
        "startingMarginPct": [
            starting_margin_pct(desired=a, lift_max=b, spread=c, mean_spread=d, roll=e)
            for a, b, c, d, e in calls["startingMarginPct"]
        ],
        "ladder": [_ladder_row(avg, step, hours) for avg, step, hours in calls["ladder"]],
        "loadedCost": [rubles(r * km) for r, km in calls["loadedCost"]],
        "emptyCost": [0 if km <= 0 else rubles(rate * km) for rate, km in calls["emptyCost"]],
        "positionShift": [position_shift(*args) for args in calls["positionShift"]],
        "minimumDayRate": [minimum_day_rate(*args) for args in calls["minimumDayRate"]],
        "routeScore": [_route_row(*args) for args in calls["routeScore"]],
        "dayNorm": [_day_norm(*args) for args in calls["dayNorm"]],
    }
    for name, values in expected.items():
        assert result[name] == values, name
    # План плеча — как add_work / same_day_load / same_day_unload прогона, с точностью до секунд пути.
    for args, got in zip(calls["planLeg"], result["planLeg"], strict=True):
        assert got == pytest.approx(_plan_leg_py(*args), abs=1e-3), args
    # Приезд ровно в 18:00 (08:00 + 2 ч погрузки + 560 км): разгружать негде, конец плеча — 18:00 того же дня.
    boundary = result["planLeg"][calls["planLeg"].index([480, 0, 0, 560, 70, 2])]
    assert boundary[3] == pytest.approx(10) and boundary[4] == pytest.approx(10) and boundary[5] == pytest.approx(18)
    assert boundary[6] == pytest.approx(0) and boundary[7] == pytest.approx(18 * 60)
    # Дом msk, первое плечо msk → kzn, хвост до него 0: цепочка второго — 1, маржа 15, не 12.
    assert result["secondLegAwayTrips"][0] == 1
    assert carrier_margin(direction=12, idle_hours=0, away_trips=1) == 15
    assert carrier_margin(direction=12, idle_hours=0, away_trips=0) == 12

    for case, got in zip(sims, result["sims"], strict=True):
        for key, value in case["expect"].items():
            assert got[key] == (pytest.approx(value) if isinstance(value, float) else value), (case["name"], key, got)


def _route_row(money: float, position: float, days: float, empty: int, loaded: int, floor: float) -> list:
    score = RouteScore(money_rub=money, position_rub=position, days=days, empty_km=empty, loaded_km=loaded)
    return [score.result_rub, score.day_rub, score.empty_share, score.clears(floor), *score.rank()]


def _plan_leg_py(
    appear_min: int, free_at: float, dead_km: int, loaded_km: int, speed: int, dwell: float
) -> list[float]:
    """План плеча прогона (``plan_trip``) в рабочих часах с появления груза.

    Дальше — календарный час конца разгрузки, номер дня от появления и минуты от полуночи.
    Граница дня — 18:00 дня приезда, не 08:00 следующего.
    """
    day = {"day_start": time(8), "day_end": time(18)}
    appear = datetime(2025, 11, 3, appear_min // 60, appear_min % 60)
    free = add_work(appear, free_at * 3600, **day)
    arrive_pickup = add_work(free, movement_seconds(dead_km, speed), **day)
    load_start, load_end = same_day_load(arrive_pickup, dwell * 3600, **day)
    arrive_dest = add_work(load_end, movement_seconds(loaded_km, speed), **day)
    unload_end = same_day_unload(arrive_dest, dwell * 3600, **day)
    hours = [
        work_between(appear, m, **day) / 3600 for m in (arrive_pickup, load_start, load_end, arrive_dest, unload_end)
    ]
    midnight = appear.replace(hour=0, minute=0)
    return [
        *hours,
        (unload_end - midnight).total_seconds() / 3600,
        (unload_end.date() - appear.date()).days,
        unload_end.hour * 60 + unload_end.minute,
    ]


def _day_norm(norm: float, wait: float, idle: float) -> float:
    """Норма круга свободной машины, как в ``CarrierAgent._day_min``: линейно к нулю за ``wait`` часов простоя."""
    if norm <= 0 or wait <= 0:
        return norm
    return norm * max(0.0, 1 - max(0.0, idle) / wait)


def _ladder_row(avg: float, step: float, hours: list[int]) -> list[float]:
    ladder = make_ladder(avg, step)
    return [ladder.average_rub, ladder.start_rub, ladder.ceiling_rub, *(ladder.price_after(h) for h in hours)]


def _span(avg: float, step: float):
    """Потолок этих кейсов — средняя × 1,4: так сняты часы сделок. Живая страница шлёт рубли ATI."""
    average = rubles(avg)
    return make_ladder(avg, step, ceiling_rub=rubles(average * 1.4))


TUNING = {
    "home_direction_margin": 4.0,
    "idle_margin_discount": 1.0,
    "chain_surcharge": 3.0,
    "round_trip_margin_pct": 5.0,
    "concession_step": 0.0,
}
POLICY = {
    "margin_pct": 15,
    "margin_floor_pct": 10,
    "margin_cut_after_min": 30,
    "margin_cut_points": 10,
    "next_round_hours": 2,
}


def _input(**overrides: object) -> dict:
    base = {
        "avg": 60550,
        "km": 497,
        "deadheadKm": 0,
        "costPerKm": 75,
        "emptyRubPerKm": 60,
        "origin": "msk",
        "dest": "nnov",
        "home": "msk",
        "tuning": TUNING,
        "idle0": 0,
        "awayTrips": 0,
        "stepPct": 3.5,
        "ladderStepHours": 1,
        "channel": "forwarder",
        "policy": POLICY,
        "startMargin": 15,
        "dayStartMin": 480,
        "dayEndMin": 1080,
        "cutoffMin": 20,
        "appearMin": 540,
        "speedKmh": 60,  # 600 км / 10 ч: сроки подгона ниже завязаны на 60 км/ч, не на умолчание 70
        "expireDays": 7,
        "boardMinutes": 0,
        "startDelta": 0.15,
        "ceilingDelta": 0.4,
        "noSamples": True,
    }
    base.update(overrides)
    return base


@needs_node
def test_collection_timeout_and_increasing_minimum_do_not_create_invalid_deals(tmp_path):
    inputs = [
        _input(boardMinutes=90, expireDays=1),
        _input(boardMinutes=10, expireDays=1, tuning={**TUNING, "idle_margin_discount": -1}),
        _input(boardMinutes=10, tuning={**TUNING, "idle_margin_discount": -1}),
    ]
    result = _run_model(tmp_path, {"calls": {}, "sims": inputs})["sims"]
    assert result[0]["deal"] is None, "90 минут нельзя дождаться при таймауте 30 минут до истечения груза"
    assert result[1]["deal"] is None, "растущий минимум не принимает устаревшую ставку после окна"
    assert result[2]["deal"] is not None
    deal = result[2]["deal"]
    current = carrier_margin(direction=12, idle_hours=deal["t"], away_trips=0, idle_discount=-1)
    assert passes_margin(deal["rate"], result[2]["cost"], current)
    assert deal["rate"] > result[2]["quote"]["rate"]


def _first_ceiling_hour(avg: float, step: float, counter: int) -> int:
    ladder = _span(avg, step)
    hour = 0
    while offer_rate(ladder.price_after(hour), 10) < counter:
        hour += 1
    return hour


def _sim_cases() -> list[dict]:
    cases: list[dict] = []
    # Москва → Нижний у ТК1: выезд из дома, 12 %. Встречная сразу укладывается в потолок.
    cost = rubles(75 * 497)
    quote = minimum_rate(cost, 12)
    price = _span(60550, 3.5).price_after(0)
    cases.append(
        {
            "name": "accept_quote",
            "input": _input(),
            "expect": {
                "cost": cost,
                "quote": {"t": 0, "rate": quote, "ceiling": offer_rate(price, 10)},
                "deal": {
                    "t": 0,
                    "offerAt": 0,
                    "rate": quote,
                    "price": price,
                    "carrier": quote - cost,
                    "forwarder": price - quote,
                },
                "failure": None,
                "cutAt": None,
            },
        }
    )
    # Та же сделка с поправкой на ценность города: рейс в город хуже на 4 849 ₽ — ТК называет порог
    # машины плюс поправку, экспедитор платит её, и прибыль ТК больше ровно на эти деньги.
    shift = -4_849
    cases.append(
        {
            "name": "accept_quote_shift",
            "input": _input(shift=shift),
            "expect": {
                "shift": shift,
                "base0": quote,
                "quote": {"t": 0, "rate": quote - shift, "ceiling": offer_rate(price, 10)},
                "deal": {
                    "t": 0,
                    "offerAt": 0,
                    "rate": quote - shift,
                    "price": price,
                    "carrier": quote - shift - cost,
                    "forwarder": price - (quote - shift),
                },
            },
        }
    )
    # Рейс в город лучше: поправка больше порога машины — ТК согласна везти за 0 ₽, и экспедитор берёт.
    cases.append(
        {
            "name": "accept_quote_zero",
            "input": _input(shift=quote + 10),
            "expect": {
                "quote": {"t": 0, "rate": 0, "ceiling": offer_rate(price, 10)},
                "deal": {
                    "t": 0,
                    "offerAt": 0,
                    "rate": 0,
                    "price": price,
                    "carrier": -cost,
                    "forwarder": price,
                },
            },
        }
    )
    # Казань → Москва у ТК1: домой, 4 %. Встречная выше потолка — ждём, пока цена дорастёт.
    cost = rubles(75 * 820)
    quote = minimum_rate(cost, 4)
    hour = _first_ceiling_hour(50880, 3.5, quote)
    price = _span(50880, 3.5).price_after(hour)
    cases.append(
        {
            "name": "wait_ladder",
            "input": _input(avg=50880, km=820, origin="kzn", dest="msk"),
            "expect": {
                "quote": {"t": 0, "rate": quote, "ceiling": offer_rate(_span(50880, 3.5).price_after(0), 10)},
                "deal": {
                    "t": hour,
                    "offerAt": hour,
                    "rate": quote,
                    "price": price,
                    "carrier": quote - cost,
                    "forwarder": price - quote,
                },
                "cutAt": 0.5,
            },
        }
    )
    # Порожний пробег из Ярославля: 60 ₽/км × 312 км поверх гружёного плеча, порог по сумме.
    cost = rubles(75 * 497) + rubles(60 * 312)
    cases.append(
        {
            "name": "deadhead",
            "input": _input(deadheadKm=312, idle0=6, awayTrips=1),
            "expect": {
                "cost": cost,
                "quote": {
                    "t": 0,
                    "rate": minimum_rate(cost, 12 - 2 + 3),
                    "ceiling": offer_rate(_span(60550, 3.5).price_after(0), 10),
                },
            },
        }
    )
    # Ростов → Москва у ТК2: встречная выше потолка даже при цене +40 %.
    cases.append(
        {
            "name": "never",
            "input": _input(avg=48710, km=1198, costPerKm=77, origin="rnd", dest="msk", home="vlg"),
            "expect": {"deal": None, "failure": "never"},
        }
    )
    # Свой груз ТК1 Казань → Москва: каждую минуту цена против порога машины, простой снижает порог.
    cost = rubles(75 * 820)
    ladder = _span(50880, 3.5)
    minute = 0
    while not passes_margin(
        ladder.price_after(minute // 60), cost, carrier_margin(direction=4, idle_hours=minute / 60, away_trips=0)
    ):
        minute += 1
    price = ladder.price_after(minute // 60)
    cases.append(
        {
            "name": "own",
            "input": _input(avg=50880, km=820, origin="kzn", dest="msk", channel="own"),
            "expect": {
                "quote": None,
                "deal": {
                    "t": minute / 60,
                    "offerAt": None,
                    "rate": price,
                    "price": price,
                    "carrier": price - cost,
                    "forwarder": 0,
                },
            },
        }
    )
    # Свой груз с поправкой: цена + поправка против порога машины — рейс в город лучше проходит раньше.
    minute = 0
    while not passes_margin(
        ladder.price_after(minute // 60) + 3_000,
        cost,
        carrier_margin(direction=4, idle_hours=minute / 60, away_trips=0),
    ):
        minute += 1
    price = ladder.price_after(minute // 60)
    cases.append(
        {
            "name": "own_shift",
            "input": _input(avg=50880, km=820, origin="kzn", dest="msk", channel="own", shift=3_000),
            "expect": {
                "shift": 3_000,
                "deal": {
                    "t": minute / 60,
                    "offerAt": None,
                    "rate": price,
                    "price": price,
                    "carrier": price - cost,
                    "forwarder": 0,
                },
            },
        }
    )
    # Появился после 17:40 — первый запрос цены утром, через 10 мин рабочего времени; простой за них тоже идёт.
    morning = 10 / 60
    cases.append(
        {
            "name": "after_cutoff",
            "input": _input(appearMin=17 * 60 + 50),
            "expect": {
                "quote": {
                    "t": pytest.approx(morning),
                    "rate": minimum_rate(
                        rubles(75 * 497), carrier_margin(direction=12, idle_hours=morning, away_trips=0)
                    ),
                    "ceiling": offer_rate(_span(60550, 3.5).price_after(0), 10),
                }
            },
        }
    )
    # Окна погрузки нет: подгон должен доехать к снятию груза. 1752 км — 29,2 рабочего часа,
    # а груз снимают через 2 суток (20 ч) — ТК не успевает уже к запросу цены, встречной нет.
    cases.append(
        {
            "name": "late_at_ask",
            "input": _input(deadheadKm=1752, expireDays=2),
            "expect": {"quote": None, "deal": None, "failure": "late"},
        }
    )
    # Снятие через 3 суток (30 ч): к запросу машина ещё успевает, но потолок дорастает
    # до встречной только через 13 ч — к этому часу подгон уже не доедет. Порожний 0 ₽/км,
    # чтобы далёкий подгон не поднял встречную выше максимального потолка.
    cases.append(
        {
            "name": "late_at_deal",
            "input": _input(
                avg=50880, km=820, origin="kzn", dest="msk", deadheadKm=1752, emptyRubPerKm=0, expireDays=3
            ),
            "expect": {"deal": None, "failure": "late"},
        }
    )
    # Окно вариантов ТК: ставка 41 748 ₽ ниже порога мгновенного «Готов» (12 + 5 п. п.), поэтому «Готов» —
    # через 90 мин после ставки. Сделка в этот момент и по цене на нём: лестница уже сделала шаг.
    cost = rubles(75 * 497)
    quote = minimum_rate(cost, 12)
    assert not passes_margin(quote, cost, carrier_margin(direction=12, idle_hours=0, away_trips=0) + 5)
    price = _span(60550, 3.5).price_after(1)
    cases.append(
        {
            "name": "offer_window",
            "input": _input(boardMinutes=90, policy={**POLICY, "forwarder_collect_min": 120}),
            "expect": {
                "deal": {
                    "t": 1.5,
                    "offerAt": 0,
                    "rate": quote,
                    "price": price,
                    "carrier": quote - cost,
                    "forwarder": price - quote,
                }
            },
        }
    )
    # Окно не закрывается до 18:00: опрос снят концом дня, утром ставка уходит раундом через
    # next_round_hours (2 ч), и окно идёт заново. Появился в 17:30 — до конца дня 0,5 ч.
    price = _span(60550, 3.5).price_after(3)
    cases.append(
        {
            "name": "offer_window_day_end",
            "input": _input(boardMinutes=30, appearMin=17 * 60 + 30),
            "expect": {
                "deal": {
                    "t": 3.0,
                    "offerAt": 2.5,
                    "rate": quote,
                    "price": price,
                    "carrier": quote - cost,
                    "forwarder": price - quote,
                }
            },
        }
    )
    # Граница снятия: _refresh ставит expired при now >= expire_at раньше брони. Свой груз ТК1
    # Самара → Нижний, рост 2,5 %: при старте средняя + 15 % цена впервые проходит порог
    # ровно через 10 рабочих часов.
    cost = rubles(75 * 658)
    ladder = _span(37600, 2.5)
    first = next(
        minute
        for minute in range(0, 20 * 60)
        if passes_margin(
            ladder.price_after(minute // 60), cost, carrier_margin(direction=10, idle_hours=minute / 60, away_trips=0)
        )
    )
    assert first == 10 * 60
    own = {"avg": 37600, "km": 658, "origin": "sam", "dest": "nnov", "channel": "own", "stepPct": 2.5}
    cases.append(
        {"name": "expiry_excluded", "input": _input(**own, expireDays=1), "expect": {"deal": None, "failure": "never"}}
    )
    cases.append(
        {
            "name": "expiry_after",
            "input": _input(**own, expireDays=2),
            "expect": {
                "deal": {
                    "t": 10.0,
                    "offerAt": None,
                    "rate": ladder.price_after(10),
                    "price": ladder.price_after(10),
                    "carrier": ladder.price_after(10) - cost,
                    "forwarder": 0,
                }
            },
        }
    )
    return cases


POSITIONS_RUNNER = r"""
const fs = require("fs");
const vm = require("vm");
const path = require("path");
const M = require(path.join(process.argv[2], "margin-model.js"));
const src = fs.readFileSync(path.join(process.argv[2], "margin.js"), "utf8");
const data = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const names = ["laneOf", "cityName", "positions", "positionCarrier", "positionValue", "positionEstimate", "positionCity", "positionTerms", "positionRows", "positionLoads", "positionBest", "positionShift"];
const functions = names.map((name) => {
  const start = src.indexOf(`  function ${name}(`);
  if (start < 0) throw new Error(`missing ${name}`);
  return src.slice(start, src.indexOf("\n  }\n", start) + 5);
}).join("\n");
const state = { data: data.model, lanes: new Map(data.model.lanes.map((lane) => [`${lane.from}>${lane.to}`, lane])) };
const body = `cases.map((cs) => {
  const carrier = positionCarrier(cs.carrier);
  const terms = positionTerms(carrier, cs.from, cs.to);
  const load = positionBest(carrier, cs.from, "load");
  const move = positionBest(carrier, cs.from, "move");
  return {
    shift: positionShift(carrier, cs.from, cs.to),
    loaded: terms.loaded,
    empty: terms.empty,
    profit: terms.profit,
    load: terms.load,
    move: terms.move,
    weight: terms.weight,
    chance: positionCity(cs.from).chance,
    bestLoad: load ? load.to : null,
    bestMove: move ? move.to : null,
    rows: positionRows(carrier, cs.from).length,
  };
})`;
console.log(JSON.stringify(vm.runInNewContext(functions + "\n" + body, { state, M, cases: data.cases })));
"""


def test_margin_model_carries_city_values_and_their_inputs(tmp_path, monkeypatch):
    """Блок «Ценность всех городов»: числа прогона и все входы расчёта — веса, средние, ₽/км, доля."""
    with _client(tmp_path, monkeypatch) as client:
        model = client.get("/api/margin-model").json()
        sim = client.app.state.session.sim
        scenario = sim.engine.scenario
        live = {
            company.company_id: sim._position_values(company.company_id)
            for company in scenario.companies
            if company.kind == "carrier"
        }
        lanes = sim._lanes()
    positions = model["positions"]
    assert positions["horizon"] == POSITION_HORIZON
    assert positions["rounds"] == POSITION_ROUNDS
    assert positions["weight_t"] == 20

    codes = [item["code"] for item in model["cities"]]
    assert [row["code"] for row in positions["cities"]] == codes
    assert {(row["from"], row["to"]): row["cargo_weight"] for row in model["lanes"]} == {
        pair: weight for pair, (weight, _average) in lanes.items()
    }
    for row in positions["cities"]:
        outgoing = sum(weight for (origin, _dest), (weight, _avg) in lanes.items() if origin == row["code"])
        incoming = sum(weight for (_origin, dest), (weight, _avg) in lanes.items() if dest == row["code"])
        assert (row["outgoing"], row["incoming"]) == (outgoing, incoming)
        assert row["chance"] == pytest.approx(1.0 if incoming <= 0 else min(1.0, outgoing / incoming))

    assert [row["id"] for row in positions["carriers"]] == ["ТК1", "ТК2", "ТК3"]
    for row in positions["carriers"]:
        assert row["values"] == {code: live[row["id"]].get(code) for code in codes}
        assert row["share_pct"] == POSITION_SHARE_DEFAULT
        company = next(item for item in model["companies"] if item["id"] == row["id"])
        assert row["cost_rub_per_km"] == company["cost_rub_per_km"]
        assert row["empty_cost_rub_per_km"] == company["empty_cost_rub_per_km"]
    # Числа снимка data/: Москва — лучший город, Краснодар — худший (docs/rules.md).
    first = positions["carriers"][0]["values"]
    assert first["msk"] == 40_353 and first["krd"] == -24_759
    assert max(first, key=lambda code: first[code]) == "msk"
    assert min(first, key=lambda code: first[code]) == "krd"


def test_margin_page_shows_the_city_value_block(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as client:
        page = client.get("/margin")
    assert "<h2>Ценность всех городов</h2>" in page.text
    assert 'id="positions"' in page.text and 'id="pos-lanes"' in page.text
    source = (STATIC / "margin.js").read_text(encoding="utf-8")
    assert "renderPositions(c);" in source


@needs_node
def test_page_city_value_inputs_match_rules(tmp_path, monkeypatch):
    """Поправка плеча и слагаемые ценности на странице — те же, что в rules.py."""
    with _client(tmp_path, monkeypatch) as client:
        model = client.get("/api/margin-model").json()
    codes = [item["code"] for item in model["cities"]]
    cases = [
        {"carrier": carrier, "from": origin, "to": dest}
        for carrier in ("ТК1", "ТК3")
        for origin, dest in (("msk", "krd"), ("krd", "msk"), ("kzn", "sam"), ("yar", "vrn"))
    ]
    script = tmp_path / "positions.js"
    script.write_text(POSITIONS_RUNNER, encoding="utf-8")
    data = tmp_path / "positions.json"
    data.write_text(json.dumps({"model": model, "cases": cases}), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(STATIC), str(data)], capture_output=True, text=True, check=False, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    results = json.loads(completed.stdout)

    horizon = model["positions"]["horizon"]
    lanes = {(row["from"], row["to"]): row for row in model["lanes"]}
    carriers = {row["id"]: row for row in model["positions"]["carriers"]}
    for case, got in zip(cases, results, strict=True):
        carrier = carriers[case["carrier"]]
        lane = lanes[(case["from"], case["to"])]
        values = carrier["values"]
        loaded = rubles(carrier["cost_rub_per_km"] * lane["km"])
        empty = rubles(carrier["empty_cost_rub_per_km"] * lane["km"])
        tail = horizon * values[case["to"]]
        assert got["shift"] == position_shift(values[case["from"]], values[case["to"]], carrier["share_pct"])
        assert (got["loaded"], got["empty"]) == (loaded, empty)
        assert got["profit"] == pytest.approx(lane["average_rub"] - loaded)
        assert got["load"] == pytest.approx(lane["average_rub"] - loaded + tail)
        assert got["move"] == pytest.approx(-empty + tail)
        assert got["weight"] == lane["cargo_weight"]
        assert got["chance"] == pytest.approx(
            next(row["chance"] for row in model["positions"]["cities"] if row["code"] == case["from"])
        )
        assert got["rows"] == len(codes) - 1
        # Лучший груз и лучший порожний перегон из города — те же, что в расчёте ценности.
        # Первый максимум, как у страницы: она держит строго больший результат.
        others = [dest for dest in codes if dest != case["from"]]
        rated = [dest for dest in others if lanes[(case["from"], dest)]["average_rub"] is not None]
        # Веса нет ни у одного направления со средней — они считаются поровну.
        weighted = [dest for dest in rated if lanes[(case["from"], dest)]["cargo_weight"] > 0] or rated
        best_load = max(
            weighted,
            key=lambda dest: (
                lanes[(case["from"], dest)]["average_rub"]
                - rubles(carrier["cost_rub_per_km"] * lanes[(case["from"], dest)]["km"])
                + horizon * values[dest]
            ),
        )
        best_move = max(
            others,
            key=lambda dest: (
                -rubles(carrier["empty_cost_rub_per_km"] * lanes[(case["from"], dest)]["km"]) + horizon * values[dest]
            ),
        )
        assert got["bestLoad"] == best_load
        assert got["bestMove"] == best_move


@needs_node
def test_city_without_its_own_estimate_still_explains_its_neighbours(tmp_path, engine):
    """Город без своей средней ATI: оценки у него нет, но слагаемые соседей страница считает по нему."""
    from test_exit_outlook import _provider

    sim = WorldSim(engine, _provider(engine.scenario, below=(), origins=("msk",)), seed=3)
    model = build_margin_model(sim)
    carrier = next(row for row in model["positions"]["carriers"] if row["id"] == "ТК1")
    assert carrier["values"]["msk"] is not None and carrier["values"]["kzn"] is None
    # Число Казани в пересчёте есть: рейс туда и порожний перегон в неё им и оцениваются.
    assert carrier["estimates"]["kzn"] is not None
    table, values = sim._position_table("ТК1")
    assert carrier["estimates"] == {code: table.values[code] for code in table.values}
    assert values == {"msk": carrier["values"]["msk"]}

    script = tmp_path / "positions.js"
    script.write_text(POSITIONS_RUNNER, encoding="utf-8")
    data = tmp_path / "positions.json"
    cases = [{"carrier": "ТК1", "from": "msk", "to": "kzn"}]
    data.write_text(json.dumps({"model": model, "cases": cases}), encoding="utf-8")
    completed = subprocess.run(
        ["node", str(script), str(STATIC), str(data)], capture_output=True, text=True, check=False, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    got = json.loads(completed.stdout)[0]
    lane = next(row for row in model["lanes"] if (row["from"], row["to"]) == ("msk", "kzn"))
    tail = model["positions"]["horizon"] * carrier["estimates"]["kzn"]
    assert got["load"] == pytest.approx(lane["average_rub"] - got["loaded"] + tail)
    assert got["move"] == pytest.approx(-got["empty"] + tail)
    # Поправка плеча идёт по тому, что видит ТК: у Казани оценки нет — поправки нет.
    assert got["shift"] == 0 == sim.carrier._shift("ТК1", "msk", "kzn")


def _even_model() -> dict:
    """Модель страницы на двух городах, где у направлений со средней нет весов."""
    values = {"a": 40_000, "b": 40_000}
    lanes = [
        {"from": origin, "to": dest, "km": 100, "average_rub": 120_000, "spread_rub_per_km": None, "cargo_weight": 0}
        for origin, dest in (("a", "b"), ("b", "a"))
    ]
    return {
        "cities": [{"code": "a", "name": "A"}, {"code": "b", "name": "B"}],
        "lanes": lanes,
        "positions": {
            "horizon": 0.5,
            "rounds": POSITION_ROUNDS,
            "weight_t": 20,
            "cities": [{"code": code, "outgoing": 0, "incoming": 0, "chance": 1.0} for code in ("a", "b")],
            "carriers": [
                {
                    "id": "ТК1",
                    "share_pct": 100.0,
                    "cost_rub_per_km": 1_000,
                    "empty_cost_rub_per_km": 800,
                    "values": dict(values),
                    "estimates": dict(values),
                }
            ],
        },
    }


@needs_node
def test_best_load_falls_back_to_even_weights_like_the_calculation(tmp_path):
    """Веса нет ни у одного направления со средней: расчёт считает их поровну — и страница тоже."""
    model = _even_model()
    lanes = {
        ("a", "b"): PositionLane(weight=0, rate=120_000, loaded_cost=100_000, empty_cost=80_000),
        ("b", "a"): PositionLane(weight=0, rate=120_000, loaded_cost=100_000, empty_cost=80_000),
    }
    assert position_values(["a", "b"], lanes, horizon=0.5) == {"a": 40_000, "b": 40_000}

    script = tmp_path / "positions.js"
    script.write_text(POSITIONS_RUNNER, encoding="utf-8")
    data = tmp_path / "positions.json"
    data.write_text(
        json.dumps({"model": model, "cases": [{"carrier": "ТК1", "from": "a", "to": "b"}]}), encoding="utf-8"
    )
    completed = subprocess.run(
        ["node", str(script), str(STATIC), str(data)], capture_output=True, text=True, check=False, timeout=60
    )
    if completed.returncode != 0:
        raise AssertionError(completed.stderr or completed.stdout)
    got = json.loads(completed.stdout)[0]
    # Груз с нулевым весом из выбора не выпадает: он и есть лучший, и его выгода — сама ценность.
    assert got["bestLoad"] == "b" and got["bestMove"] == "b"
    assert got["load"] == pytest.approx(120_000 - 100_000 + 0.5 * 40_000)
    assert got["move"] == pytest.approx(-80_000 + 0.5 * 40_000)
