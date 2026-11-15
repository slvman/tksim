"""Порожний между плечами круга виден у следующего груза и отдельной строкой круга.

Стоимость не переносится: это deadhead_km плана того груза, к которому машина едет порожняком.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
from pathlib import Path

import pytest

from test_phase1_sim import _cargo
from tksim.rates.provider import GapRateProvider
from tksim.sim.planner import plan_trip
from tksim.sim.runner import WorldSim
from tksim.sim.types import Booking
from tksim.world.engine import WorldEngine

STATIC = Path(__file__).resolve().parents[1] / "src" / "tksim" / "web" / "static"

RENDER = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
eval(fs.readFileSync(process.argv[2], "utf8"));
function el(tag) {
  return {
    tag,
    children: [],
    className: "",
    textContent: "",
    title: "",
    colSpan: 1,
    href: "",
    append(...nodes) { this.children.push(...nodes); },
    addEventListener() {},
  };
}
const document = { createElement: (tag) => el(tag) };
const NAMES = { krd: "Краснодар", msk: "Москва", rnd: "Ростов-на-Дону", sam: "Самара", kzn: "Казань" };
function cityName(code) { return NAMES[code] || code; }
function cellText(td) {
  if (td.textContent) return td.textContent;
  return (td.children || []).map((child) => child.textContent || "").join("");
}
function describe(table) {
  const head = table.children.find((node) => node.tag === "thead");
  const body = table.children.find((node) => node.tag === "tbody");
  return {
    head: head.children[0].children.map(cellText),
    rows: body.children.map((tr) => ({
      className: tr.className || "",
      cells: tr.children.map(cellText),
      title: (tr.children[0] && tr.children[0].title) || "",
    })),
  };
}
const out = {};
for (const [key, block] of Object.entries(payload)) {
  out[key] = {
    money: describe(cardMoneyTable(block.money, block.trip || null)),
    round: describe(cardRoundTable(block.round, block.current)),
  };
}
process.stdout.write(JSON.stringify(out));
"""


def _sim(engine: WorldEngine) -> WorldSim:
    return WorldSim(engine, GapRateProvider(), seed=3)


def _move(engine: WorldEngine, company_id: str, city: str):
    truck = next(item for item in engine.trucks.values() if item.company_id == company_id and item.state == "free")
    spot = engine.scenario.city(city)
    truck.city = spot.sim_code
    truck.city_id = spot.city_id
    return truck


def _lane_cargo(engine: WorldEngine, cargo_id: str, origin: str, dest: str):
    now = engine.clock.now
    return _cargo(
        now,
        cargo_id=cargo_id,
        origin=origin,
        dest=dest,
        origin_city_id=engine.scenario.city(origin).city_id,
        dest_city_id=engine.scenario.city(dest).city_id,
    )


def _carrier(sim: WorldSim, cargo_id: str) -> dict:
    return next(row for row in sim.deal_money(cargo_id) if row["role"] == "carrier")


def _book(sim: WorldSim, first, second, truck) -> None:
    sim.add_cargo(first)
    sim.add_cargo(second)
    opening = plan_trip(sim.engine, truck, first)
    assert opening is not None
    follow = sim.carrier._second_plan(truck, opening, second)
    assert follow is not None
    assert sim._try_commit_many(
        [
            Booking(opening, "carriage", "Эксп1", 80_000, None, second.cargo_id),
            Booking(follow, "carriage", "Эксп1", 90_000, None, first.cargo_id),
        ]
    ) is None


def _flat(text: str) -> str:
    return text.replace("\xa0", "").replace("\u202f", "").replace(" ", "")


def _js_round(value: float) -> int:
    """Как Math.round: половина к +∞."""
    return math.floor(value + 0.5)


def _signed(value: int) -> str:
    if value == 0:
        return "0"
    sign = "+" if value > 0 else "−"
    return f"{sign}{abs(value)}"


def _unsign(text: str) -> int:
    flat = _flat(text).replace("−", "-").replace("+", "")
    return int(flat)


def _text(table: dict) -> str:
    return " ".join([*table["head"], *(" ".join(row["cells"]) for row in table["rows"])])


def _cell(table: dict, header: str, company: str) -> str:
    index = table["head"].index(header)
    row = next(item for item in table["rows"] if item["cells"] and item["cells"][0] == company)
    return row["cells"][index]


def _render(tmp_path: Path, payload: dict) -> dict:
    path = tmp_path / "render-deadhead.js"
    path.write_text(RENDER, encoding="utf-8")
    out = subprocess.run(
        ["node", str(path), str(STATIC / "format.js")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(out.stdout)


def test_between_leg_stays_on_the_next_cargo_and_shows_in_money_and_round(engine: WorldEngine, tmp_path: Path) -> None:
    """Краснодар → Москва — порожний плана второго груза, не подхода первого.

    Машина ТК2 стоит в Краснодаре. Первое плечо Ростов → Краснодар: свой подгон
    Краснодар → Ростов. Второе, Москва → Самара, начинается с порожнего Краснодар → Москва.
    """
    sim = _sim(engine)
    truck = _move(engine, "ТК2", "krd")
    first = _lane_cargo(engine, "C-OUT", "rnd", "krd")
    second = _lane_cargo(engine, "C-NEXT", "msk", "sam")
    _book(sim, first, second, truck)

    between_km = sim._empty_km("krd", "msk")
    approach_km = sim._empty_km("krd", "rnd")
    assert between_km == 1345
    assert approach_km == 276
    assert sim.plans["C-NEXT"].deadhead_km == between_km
    assert sim.plans["C-OUT"].deadhead_km == approach_km
    assert sim.plans["C-NEXT"].origin_city == "krd"
    assert sim.plans["C-OUT"].origin_city == "krd"

    between_rub = sim._empty_cost("ТК2", between_km)
    approach_rub = sim._empty_cost("ТК2", approach_km)
    assert between_rub is not None and approach_rub is not None
    assert between_rub != approach_rub

    own = _carrier(sim, "C-OUT")
    nxt = _carrier(sim, "C-NEXT")
    assert own["empty_km"] == approach_km
    assert own["empty_cost_rub"] == approach_rub
    assert own["empty_from"] == "krd" and own["empty_to"] == "rnd"
    assert own["cost_rub"] == sim._cost(first, "ТК2") + approach_rub
    assert nxt["empty_km"] == between_km
    assert nxt["empty_cost_rub"] == between_rub
    assert nxt["empty_from"] == "krd" and nxt["empty_to"] == "msk"
    assert nxt["cost_rub"] == sim._cost(second, "ТК2") + between_rub
    assert nxt["profit_rub"] == 90_000 - nxt["cost_rub"]
    assert between_km != own["empty_km"]
    assert between_rub != own["empty_cost_rub"]

    round_trip = sim.round_trip_money("C-NEXT")
    assert round_trip is not None
    assert round_trip["cost_rub"] == own["cost_rub"] + nxt["cost_rub"]
    assert round_trip["profit_rub"] == round_trip["revenue_rub"] - round_trip["cost_rub"]
    assert round_trip["margin_pct"] == pytest.approx(100 * round_trip["profit_rub"] / round_trip["cost_rub"])
    assert sum(leg["cost_rub"] for leg in round_trip["legs"]) == round_trip["cost_rub"]

    loaded = [leg for leg in round_trip["legs"] if leg["kind"] == "loaded"]
    empty = [leg for leg in round_trip["legs"] if leg["kind"] == "empty"]
    assert [leg["cargo_id"] for leg in loaded] == ["C-OUT", "C-NEXT"]
    assert [(leg["cargo_id"], leg["empty_km"], leg["cost_rub"]) for leg in empty] == [
        ("C-OUT", approach_km, approach_rub),
        ("C-NEXT", between_km, between_rub),
    ]
    assert empty[1]["origin"] == "krd" and empty[1]["dest"] == "msk"
    nxt_loaded = loaded[1]
    assert nxt_loaded["cost_rub"] == nxt["cost_rub"] - between_rub
    assert nxt_loaded["cost_rub"] + empty[1]["cost_rub"] == nxt["cost_rub"]
    out_plan = sim.plans["C-OUT"]
    next_plan = sim.plans["C-NEXT"]
    assert out_plan.depart_at < out_plan.load_start < next_plan.depart_at < next_plan.load_start
    assert round_trip["depart_at"] == out_plan.depart_at.isoformat()
    assert round_trip["unload_end"] == next_plan.unload_end.isoformat()
    kinds = [(leg["kind"], leg["cargo_id"]) for leg in round_trip["legs"]]
    assert kinds == [
        ("empty", "C-OUT"),
        ("loaded", "C-OUT"),
        ("empty", "C-NEXT"),
        ("loaded", "C-NEXT"),
    ]

    if shutil.which("node") is None:
        pytest.skip("нужен node")
    view = _render(
        tmp_path,
        {
            "out": {"money": sim.deal_money("C-OUT"), "round": round_trip, "current": "C-OUT"},
            "next": {
                "money": sim.deal_money("C-NEXT"),
                "round": round_trip,
                "current": "C-NEXT",
                "trip": {
                    "depart_at": next_plan.depart_at.isoformat(),
                    "unload_end": next_plan.unload_end.isoformat(),
                },
            },
        },
    )
    out_money = view["out"]["money"]
    next_money = view["next"]["money"]
    for table in (out_money, next_money, view["out"]["round"], view["next"]["round"]):
        assert "ожидается" not in _text(table)
        assert "экспедитор" not in _text(table)
        assert "· ТК" not in _text(table)
    assert out_money["head"].count("Расход на пор.пробег") == 1
    assert _flat(_cell(out_money, "Расход на пор.пробег", "ТК2")) == str(approach_rub)
    assert _flat(_cell(next_money, "Расход на пор.пробег", "ТК2")) == str(between_rub)
    assert _cell(next_money, "Расход на пор.пробег", "Эксп1") == "—"
    assert not any("порожний" in " ".join(row["cells"]) for row in next_money["rows"])
    cost_at = next_money["head"].index("Расход")
    carrier = next(row for row in next_money["rows"] if row["cells"][0] == "ТК2")
    assert str(nxt["cost_rub"]) in _flat(carrier["cells"][cost_at])
    round_rows = view["next"]["round"]["rows"]
    empty_rows = [row for row in round_rows if "порожний пробег" in " ".join(row["cells"])]
    assert [row["title"] for row in empty_rows] == ["в себестоимости C-OUT", "в себестоимости C-NEXT"]
    between_line = " ".join(empty_rows[1]["cells"])
    assert "Краснодар → Москва" in between_line and "₽" in between_line
    assert str(between_km) in _flat(between_line) and str(between_rub) in _flat(between_line)
    own_line = " ".join(empty_rows[0]["cells"])
    assert "Краснодар → Ростов-на-Дону" in own_line and "Москва" not in own_line
    total = round_rows[-1]
    assert total["className"] == "card-total"
    assert str(round_trip["cost_rub"]) in _flat(" ".join(total["cells"]))
    profit_at = view["next"]["round"]["head"].index("Прибыль")
    run_at = view["next"]["round"]["head"].index("Прибыль нарастающим итогом")
    running = 0
    for row in round_rows[:-1]:
        running += _unsign(row["cells"][profit_at])
        assert _flat(row["cells"][run_at]) == _signed(running)
    assert _flat(round_rows[-1]["cells"][run_at]) == _signed(running)
    assert running == round_trip["profit_rub"]
    day_at = view["next"]["round"]["head"].index("₽/день")
    assert all(row["cells"][day_at] == "—" for row in round_rows[:-1])
    days = (next_plan.unload_end - out_plan.depart_at).total_seconds() / 86400
    assert _flat(total["cells"][day_at]) == _signed(_js_round(round_trip["profit_rub"] / days))
    money_day = next_money["head"].index("₽/день")
    cargo_days = (next_plan.unload_end - next_plan.depart_at).total_seconds() / 86400
    for line in sim.deal_money("C-NEXT"):
        row = next(item for item in next_money["rows"] if item["cells"][0] == line["company_id"])
        assert _flat(row["cells"][money_day]) == _signed(_js_round(line["profit_rub"] / cargo_days))
    assert all(row["cells"][out_money["head"].index("₽/день")] == "—" for row in out_money["rows"])


def test_zero_deadhead_does_not_show_an_empty_cost(engine: WorldEngine, tmp_path: Path) -> None:
    """Плечо из города, где машина уже стоит, не получает строку порожнего и лишние рубли."""
    sim = _sim(engine)
    truck = _move(engine, "ТК1", "msk")
    first = _lane_cargo(engine, "C-THERE", "msk", "kzn")
    second = _lane_cargo(engine, "C-BACK", "kzn", "msk")
    _book(sim, first, second, truck)

    assert sim.plans["C-THERE"].deadhead_km == 0
    assert sim.plans["C-BACK"].deadhead_km == 0
    for cargo_id in ("C-THERE", "C-BACK"):
        line = _carrier(sim, cargo_id)
        assert line["empty_km"] == 0
        assert line["empty_cost_rub"] == 0
        assert line["empty_from"] is None and line["empty_to"] is None
        assert line["cost_rub"] == sim._cost(sim.cargos[cargo_id], "ТК1")

    round_trip = sim.round_trip_money("C-BACK")
    assert round_trip is not None
    assert [leg["kind"] for leg in round_trip["legs"]] == ["loaded", "loaded"]
    assert round_trip["cost_rub"] == sum(leg["cost_rub"] for leg in round_trip["legs"])
    assert all(leg["cost_rub"] == _carrier(sim, leg["cargo_id"])["cost_rub"] for leg in round_trip["legs"])

    if shutil.which("node") is None:
        pytest.skip("нужен node")
    view = _render(
        tmp_path,
        {"back": {"money": sim.deal_money("C-BACK"), "round": round_trip, "current": "C-BACK"}},
    )
    money = view["back"]["money"]
    circle = view["back"]["round"]
    assert _cell(money, "Расход на пор.пробег", "ТК1") == "—"
    assert "ожидается" not in _text(money) and "ожидается" not in _text(circle)
    assert not any("порожний" in " ".join(row["cells"]) for row in money["rows"])
    assert not any("порожний" in " ".join(row["cells"]) for row in circle["rows"])
    assert not any("₽" in " ".join(row["cells"]) for row in money["rows"])
    assert not any("₽" in " ".join(row["cells"]) for row in circle["rows"])
