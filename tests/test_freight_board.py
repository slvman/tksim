"""Вкладки «Грузы» и «Рейсы»: доли направлений прогона, живые грузы и три списка рейсов."""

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
from tksim.web.snapshot import _role_margin, build_snapshot
from tksim.world.engine import WorldEngine

FIXTURE = Path(__file__).parent / "fixtures" / "average_prices_demo.json"


def _sim(engine: WorldEngine, provider=None) -> WorldSim:
    return WorldSim(engine, provider or FixtureRateProvider.from_path(FIXTURE), seed=7)


def _ati_quote(sim: WorldSim, origin: str, dest: str):
    origin_city = sim.engine.scenario.city(origin)
    dest_city = sim.engine.scenario.city(dest)
    return sim.provider.quote(
        from_city_id=origin_city.city_id,
        to_city_id=dest_city.city_id,
        body_type="tent",
        weight_t=20.0,
    )


def _ati_avg(sim: WorldSim, origin: str, dest: str) -> float | None:
    return _ati_quote(sim, origin, dest).usable_average()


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
    sim.plans["C-DONE"] = _plan(
        "C-DONE",
        born,
        depart_at=born - timedelta(hours=6),
        unload_end=born - timedelta(hours=1),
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
    # Живые 30 000 и 10 000 в среднюю не входят: ставка прогона — только завершившийся рейс.
    assert kazan["samples"] == 1
    assert kazan["avg_rub"] == 20_000
    msk_kzn = _ati_avg(sim, "msk", "kzn")
    msk_yar = _ati_avg(sim, "msk", "yar")
    yar_msk = _ati_avg(sim, "yar", "msk")
    assert msk_kzn == 60_680
    assert kazan["ati_avg_rub"] == msk_kzn
    assert kazan["ati_avg_rub"] != kazan["avg_rub"]
    assert (kazan["ati_min_rub"], kazan["ati_max_rub"]) == _ati_quote(sim, "msk", "kzn").bounds_rub()
    assert (kazan["ati_min_rub"], kazan["ati_max_rub"]) == (53_300, 97_580)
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
    assert (by_pair[("msk", "yar")]["ati_min_rub"], by_pair[("msk", "yar")]["ati_max_rub"]) == _ati_quote(
        sim, "msk", "yar"
    ).bounds_rub()
    assert by_pair[("yar", "msk")]["ati_min_rub"] is not None
    assert by_pair[("yar", "msk")]["ati_max_rub"] is not None

    live = freight["live"]
    assert [row["id"] for row in live] == ["C-NEW", "C-GAP", "C-OLD", "C-ONE"]
    assert [row["state"] for row in live] == ["searching", "new", "new", "new"]
    assert all(row["carrier_id"] is None for row in live)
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
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-GAP-DIR", state="delivered", price_rub=10_000))
    sim.plans["C-GAP-DIR"] = _plan("C-GAP-DIR", now)
    sim.add_cargo(_cargo(now, cargo_id="C-OPEN", state="searching", price_rub=50_000))
    row = build_snapshot(sim, pulse=None)["freight"]["directions"][0]
    assert (row["origin"], row["dest"]) == ("msk", "kzn")
    assert row["ati_avg_rub"] is None
    assert row["ati_min_rub"] is None
    assert row["ati_max_rub"] is None
    assert row["count"] == 2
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
    assert freight["directions"][0]["ati_min_rub"] is None
    assert freight["directions"][0]["ati_max_rub"] is None
    assert freight["directions"][0]["avg_rub"] is None
    assert freight["directions"][0]["samples"] == 0


def test_direction_run_rate_counts_only_completed_trips(engine: WorldEngine) -> None:
    """Ставка прогона против ATI — среднее price_rub только рейсов с фазой completed.

    Фаза completed — та же, что список «Завершённые»: у груза есть план и state == delivered.
    В пути, назначенный (ещё не выехал), живой груз без рейса, доставленный без плана и снятый
    в среднее не входят. Число грузов и доля направления считаются по всем грузам.
    """
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-DONE-A", state="delivered", price_rub=20_000))
    sim.plans["C-DONE-A"] = _plan(
        "C-DONE-A", now, depart_at=now - timedelta(hours=10), unload_end=now - timedelta(hours=1)
    )
    sim.add_cargo(_cargo(now, cargo_id="C-DONE-B", state="delivered", price_rub=40_000))
    sim.plans["C-DONE-B"] = _plan(
        "C-DONE-B", now, depart_at=now - timedelta(hours=8), unload_end=now - timedelta(hours=1)
    )
    sim.add_cargo(_cargo(now, cargo_id="C-BARE", state="delivered", price_rub=66_000))
    sim.add_cargo(
        _cargo(now, cargo_id="C-NOPRICE", state="delivered", price_rub=None, ladder=None, source="gap")
    )
    sim.plans["C-NOPRICE"] = _plan("C-NOPRICE", now, unload_end=now - timedelta(hours=1))
    sim.add_cargo(_cargo(now, cargo_id="C-GO", state="in_transit", price_rub=99_000))
    sim.plans["C-GO"] = _plan("C-GO", now)
    sim.add_cargo(
        _cargo(
            now,
            cargo_id="C-WAIT",
            state="assigned",
            price_rub=88_000,
            origin="msk",
            dest="yar",
            dest_city_id=290,
        )
    )
    sim.plans["C-WAIT"] = _plan(
        "C-WAIT",
        now,
        dest_city="yar",
        depart_at=now + timedelta(hours=2),
        arrive_pickup=now + timedelta(hours=2),
        load_start=now + timedelta(hours=2),
        load_end=now + timedelta(hours=5),
        arrive_dest=now + timedelta(hours=9),
        unload_end=now + timedelta(hours=12),
    )
    sim.add_cargo(_cargo(now, cargo_id="C-LOAD", state="loading", price_rub=77_000))
    sim.plans["C-LOAD"] = _plan("C-LOAD", now)
    sim.add_cargo(_cargo(now, cargo_id="C-OPEN", state="searching", price_rub=55_000))
    sim.add_cargo(_cargo(now, cargo_id="C-DEAD", state="expired", price_rub=44_000))
    sim.plans["C-DEAD"] = _plan("C-DEAD", now)
    sim.add_cargo(
        _cargo(
            now,
            cargo_id="C-YAR",
            state="delivered",
            origin="yar",
            dest="msk",
            origin_city_id=290,
            dest_city_id=3611,
            price_rub=5_000,
        )
    )
    sim.plans["C-YAR"] = _plan(
        "C-YAR", now, origin_city="yar", dest_city="msk", unload_end=now - timedelta(hours=1)
    )

    freight = build_snapshot(sim, pulse=None)["freight"]
    listed = [
        row
        for key in ("in_transit_rows", "waiting_rows", "completed_rows")
        for row in freight["trips"][key]
    ]
    phase = {row["cargo_id"]: row["phase"] for row in listed}
    assert phase["C-DONE-A"] == "completed"
    assert phase["C-DONE-B"] == "completed"
    assert phase["C-NOPRICE"] == "completed"
    assert phase["C-YAR"] == "completed"
    assert phase["C-GO"] == "in_transit"
    assert phase["C-WAIT"] == "waiting"
    assert phase["C-LOAD"] != "completed"
    assert "C-BARE" not in phase
    assert "C-OPEN" not in phase
    assert "C-DEAD" not in phase

    by_pair = {(row["origin"], row["dest"]): row for row in freight["directions"]}
    kazan = by_pair[("msk", "kzn")]
    assert kazan["count"] == 8
    assert kazan["samples"] == 2
    assert kazan["avg_rub"] == 30_000
    assert by_pair[("msk", "yar")]["count"] == 1
    assert by_pair[("msk", "yar")]["samples"] == 0
    assert by_pair[("msk", "yar")]["avg_rub"] is None
    assert by_pair[("yar", "msk")]["samples"] == 1
    assert by_pair[("yar", "msk")]["avg_rub"] == 5_000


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
    # Точки плана для полосы хода рейса на вкладке «Рейсы».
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

    live_by_id = {row["id"]: row for row in snap["freight"]["live"]}
    assert live_by_id["C-GO"]["carrier_id"] == "ТК1"
    assert live_by_id["C-WAIT"]["carrier_id"] == "ТК2"
    assert live_by_id["C-ROLL"]["carrier_id"] is None
    assert live_by_id["C-HOLD"]["carrier_id"] is None
    assert "C-DONE" not in live_by_id
    assert "C-GONE" not in live_by_id

    # Этап — ключ для подписи в таблице и полосы статистики.
    stages = {row["cargo_id"]: row["stage"] for row in snap["trips"]}
    assert stages == {
        "C-GO": "loaded",
        "C-ROLL": "deadhead",
        "C-WAIT": "not_departed",
        "C-HOLD": "not_departed",
        "C-DONE": "delivered",
    }

    # Доход ТК с круга: плечи по погрузке и выезду, маржа — к сумме себестоимостей, как в правиле пары.
    round_trip = going["round_trip"]
    assert round_trip == done["round_trip"]
    assert [leg["cargo_id"] for leg in round_trip["legs"]] == ["C-DONE", "C-GO"]
    lines = [
        next(line for line in sim.deal_money(cargo_id) if line["role"] == "carrier") for cargo_id in ("C-DONE", "C-GO")
    ]
    assert round_trip["carrier_id"] == "ТК1"
    assert round_trip["revenue_rub"] == sum(line["revenue_rub"] for line in lines)
    assert round_trip["cost_rub"] == sum(line["cost_rub"] for line in lines)
    assert round_trip["profit_rub"] == round_trip["revenue_rub"] - round_trip["cost_rub"]
    assert round_trip["margin_pct"] == pytest.approx(100 * round_trip["profit_rub"] / round_trip["cost_rub"])
    assert [leg["recognized"] for leg in round_trip["legs"]] == [True, False]
    assert round_trip["recognized"] is False
    assert next(row for row in snap["trips"] if row["cargo_id"] == "C-WAIT")["round_trip"] is None


def test_round_card_orders_empty_by_departure_and_loaded_by_pickup(engine: WorldEngine) -> None:
    """Порожний — по выезду, гружёное плечо — по началу погрузки. Раньше выше.

    У C-LATE выезд раньше всех, но погрузка позже C-MID: строка порожнего первая,
    гружёное плечо C-LATE — после C-MID. Состав и суммы круга от порядка не зависят.
    """
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-LATE", state="in_transit"))
    sim.plans["C-LATE"] = _plan(
        "C-LATE",
        now,
        origin_city="rnd",
        deadhead_km=300,
        depart_at=now - timedelta(hours=10),
        arrive_pickup=now - timedelta(hours=1),
        load_start=now - timedelta(hours=1),
        load_end=now,
        arrive_dest=now + timedelta(hours=4),
        unload_end=now + timedelta(hours=6),
    )
    sim.deals["C-LATE"] = _deal("C-LATE", now, pair_cargo_id="C-MID", pair_deal_id="D-C-MID")
    sim.add_cargo(
        _cargo(
            now,
            cargo_id="C-MID",
            state="assigned",
            origin="kzn",
            dest="msk",
            origin_city_id=80,
            dest_city_id=3611,
        )
    )
    sim.plans["C-MID"] = _plan(
        "C-MID",
        now,
        origin_city="kzn",
        dest_city="msk",
        depart_at=now - timedelta(hours=5),
        arrive_pickup=now - timedelta(hours=5),
        load_start=now - timedelta(hours=5),
        load_end=now - timedelta(hours=3),
        arrive_dest=now - timedelta(hours=1),
        unload_end=now,
    )
    sim.deals["C-MID"] = _deal(
        "C-MID",
        now,
        deal_id="D-C-MID",
        pair_cargo_id="C-LATE",
        pair_deal_id="D-C-LATE",
    )

    late = sim.round_trip_money("C-LATE")
    mid = sim.round_trip_money("C-MID")
    assert late is not None and mid is not None
    order = [("empty", "C-LATE"), ("loaded", "C-MID"), ("loaded", "C-LATE")]
    assert [(leg["kind"], leg["cargo_id"]) for leg in late["legs"]] == order
    assert [(leg["kind"], leg["cargo_id"]) for leg in mid["legs"]] == order
    assert late["revenue_rub"] == mid["revenue_rub"]
    assert late["cost_rub"] == mid["cost_rub"]
    assert late["profit_rub"] == mid["profit_rub"]
    assert {leg["cargo_id"] for leg in late["legs"]} == {"C-LATE", "C-MID"}


def test_trip_stats_stages_money_rounds_and_carriers(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    # Круг ТК1: одно плечо доставлено, второе едет.
    sim.add_cargo(_cargo(now, cargo_id="C-A", state="delivered"))
    sim.plans["C-A"] = _plan(
        "C-A",
        now,
        depart_at=now - timedelta(hours=6),
        arrive_pickup=now - timedelta(hours=6),
        load_start=now - timedelta(hours=6),
        load_end=now - timedelta(hours=3),
        arrive_dest=now - timedelta(hours=1),
        unload_end=now,
    )
    sim.deals["C-A"] = _deal("C-A", now, pair_cargo_id="C-B", pair_deal_id="D-C-B")
    sim.add_cargo(_cargo(now, cargo_id="C-B", state="in_transit", origin="kzn", dest="msk", origin_city_id=80, dest_city_id=3611))
    sim.plans["C-B"] = _plan("C-B", now, origin_city="kzn", dest_city="msk")
    sim.deals["C-B"] = _deal("C-B", now, pair_cargo_id="C-A", pair_deal_id="D-C-A", carrier_rate_rub=9_000)
    # Одиночный рейс ТК2: машина ещё не выехала.
    sim.add_cargo(_cargo(now, cargo_id="C-S", state="assigned", origin="msk", dest="yar"))
    sim.plans["C-S"] = _plan(
        "C-S",
        now,
        truck_id="ТК2-1",
        dest_city="yar",
        depart_at=now + timedelta(hours=2),
        arrive_pickup=now + timedelta(hours=2),
        load_start=now + timedelta(hours=2),
        load_end=now + timedelta(hours=2),
        arrive_dest=now + timedelta(hours=8),
        unload_end=now + timedelta(hours=8),
    )
    sim.deals["C-S"] = _deal("C-S", now, carrier_id="ТК2", truck_id="ТК2-1", deal_id="D-C-S")

    trips = build_snapshot(sim, pulse=None)["freight"]["trips"]
    assert trips["trips_total"] == 3
    assert trips["stages"]["delivered"] == 1
    assert trips["stages"]["loaded"] == 1
    assert trips["stages"]["not_departed"] == 1
    assert sum(trips["stages"].values()) == 3
    waiting = next(row for row in trips["waiting_rows"] if row["cargo_id"] == "C-S")
    assert waiting["status"] == "to_pickup" and waiting["stage"] == "not_departed"

    lines = {cargo_id: {line["role"]: line for line in sim.deal_money(cargo_id)} for cargo_id in ("C-A", "C-B", "C-S")}
    done = trips["money"]["completed"]
    live = trips["money"]["active"]
    assert done["trips"] == 1 and live["trips"] == 2
    assert done["price_rub"] == 15_000 and live["price_rub"] == 30_000
    assert done["carrier_profit_rub"] == lines["C-A"]["carrier"]["profit_rub"]
    assert live["forwarder_profit_rub"] == lines["C-B"]["forwarder"]["profit_rub"] + lines["C-S"]["forwarder"]["profit_rub"]
    assert done["carrier_margin_pct"] == pytest.approx(
        100 * lines["C-A"]["carrier"]["profit_rub"] / lines["C-A"]["carrier"]["cost_rub"]
    )
    assert done["forwarder_margin_pct"] == pytest.approx(100 * 3_000 / 15_000)

    rounds = trips["rounds"]
    pair_profit = lines["C-A"]["carrier"]["profit_rub"] + lines["C-B"]["carrier"]["profit_rub"]
    pair_cost = lines["C-A"]["carrier"]["cost_rub"] + lines["C-B"]["carrier"]["cost_rub"]
    assert rounds["pairs"] == 1 and rounds["trips"] == 2 and rounds["single_trips"] == 1
    assert rounds["profit_rub"] == pair_profit
    assert rounds["margin_pct"] == pytest.approx(100 * pair_profit / pair_cost)
    assert rounds["single_profit_rub"] == lines["C-S"]["carrier"]["profit_rub"]
    assert rounds["trip_share_pct"] == pytest.approx(200 / 3)

    carriers = {row["id"]: row for row in trips["carriers"]}
    assert set(carriers) == {"ТК1", "ТК2", "ТК3"}
    tk1 = carriers["ТК1"]
    assert (tk1["active"], tk1["completed"], tk1["rounds"]) == (1, 1, 1)
    assert tk1["loaded_km"] == 1640 and tk1["empty_km"] == 0
    assert tk1["profit_rub"] == pair_profit
    assert tk1["earned_rub"] == lines["C-A"]["carrier"]["profit_rub"]
    assert tk1["expected_rub"] == lines["C-B"]["carrier"]["profit_rub"]
    assert tk1["utilization_pct"] is not None
    assert (carriers["ТК2"]["active"], carriers["ТК2"]["rounds"]) == (1, 0)
    assert carriers["ТК3"]["profit_rub"] == 0 and carriers["ТК3"]["margin_pct"] is None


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
        assert 'id="view-cargo"' in page
        assert 'id="tab-cargo"' in page
        assert 'cargo: "#view-cargo"' in js
        assert "Грузы и рейсы" not in page
        # Грузы — своя вкладка; «Рейсы» на вкладке рейсов на всю ширину.
        cargo_view = page[page.index('id="view-cargo"') : page.index('id="view-freight"')]
        freight_view = page[page.index('id="view-freight"') : page.index('id="view-report"')]
        assert 'id="panel-cargo-stats"' in cargo_view and 'id="panel-live-cargos"' in cargo_view
        assert 'id="panel-cargo-directions"' in cargo_view
        assert 'id="panel-cargo-stats"' not in freight_view and 'id="panel-live-cargos"' not in freight_view
        assert 'id="panel-cargo-directions"' not in freight_view
        # Сверху статистика, затем живые грузы с фильтрами городов, ниже блок «Грузы».
        assert (
            cargo_view.index('id="panel-cargo-stats"')
            < cargo_view.index('id="panel-live-cargos"')
            < cargo_view.index('id="panel-cargo-directions"')
        )
        stats_panel = cargo_view[: cargo_view.index('id="panel-live-cargos"')]
        live_panel = cargo_view[cargo_view.index('id="panel-live-cargos"') : cargo_view.index('id="panel-cargo-directions"')]
        cargo_panel = cargo_view[cargo_view.index('id="panel-cargo-directions"') :]
        assert "<h2>Статистика</h2>" in stats_panel and 'id="cargo-stats"' in stats_panel
        assert 'id="cargo-directions"' not in stats_panel and 'id="live-cargos"' not in stats_panel
        assert "<h2>Живые грузы</h2>" in live_panel
        assert 'id="live-origin"' in live_panel and 'id="live-dest"' in live_panel
        assert 'aria-label="Город погрузки"' in live_panel and 'aria-label="Город разгрузки"' in live_panel
        assert ">Все города погрузки</option>" in live_panel and ">Все города разгрузки</option>" in live_panel
        assert 'id="live-cargos-count"' in live_panel
        assert "<h2>Грузы</h2>" in cargo_panel and 'id="cargo-directions"' in cargo_panel
        assert '<section class="panel wide" id="panel-trip-stats">' in freight_view
        assert "Появился" in page and "Обновлён" in page and "К средней" in page and "Кто видит" in page
        live_head = page[page.index('id="live-cargos"') : page.index('id="panel-cargo-directions"')]
        assert "<th>Статус</th>" in live_head
        assert "<th>Перевозчик</th>" in live_head
        assert (
            live_head.index("<th>Направление</th>")
            < live_head.index("<th>Статус</th>")
            < live_head.index("<th>Перевозчик</th>")
            < live_head.index('<th class="num">Ставка</th>')
        )
        assert "Ожидаемая доля" in page
        assert "Средняя ATI" in page
        assert "Средняя в прогоне" in page
        assert "среднее ставок рейсов из списка «Завершённые»" in page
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
        # Списки «Рейсы» и «Грузы» на «Сейчас» убраны: рейсы и грузы — на этой вкладке.
        assert 'id="panel-trips"' not in page and 'id="panel-cargos"' not in page
        assert "один груз" not in page
        assert "один рейс" not in page
        assert "selectDash" in js
        assert 'entityHref("cargo"' in js
        assert 'entityHref("trip"' in js
        assert "один рейс" in js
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
        assert "cell(row.carrier_id || \"—\")" in js
        assert "td.colSpan = 8" in js
        assert "function filterLiveCargos(" in js
        assert "Нет живых грузов по фильтру" in js
        assert "state.cities.map((city) => [city.code, city.name])" in js
        assert "loadDays" not in js
        assert "Погрузка" not in page
        fmt = client.get("/static/format.js").text
        assert "function loadDays(" not in fmt
        assert "function day(" in fmt
        assert "showPane" not in js
        assert 'id="tab-log"' in page
        assert 'data-dash="log"' in page
        assert 'id="view-log"' in page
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
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
eval(fs.readFileSync(process.argv[3], "utf8"));
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
const stageSrc = src.match(/const TRIP_STAGE_RU = \{[\s\S]*?\n\};\n/)[0];
eval(stageSrc.replace("const TRIP_STAGE_RU", "var TRIP_STAGE_RU"));
eval(["tripStage", "tripMoney", "tripTotals", "tripDealText", "tripParts", "workSpan", "tripProgress"].map(pick).join("\n"));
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
  stages: Object.fromEntries(
    ["not_departed", "deadhead", "to_pickup", "waits_load", "loading", "loaded", "unloading", "delivered", "bogus"].map((stage) => [stage, tripStage({ stage })]),
  ),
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


LIVE_FILTER_HARNESS = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const pick = (name) => src.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}\\n`))[0];
eval(pick("filterLiveCargos"));
const rows = [
  { id: "a", origin: "msk", dest: "kzn" },
  { id: "b", origin: "msk", dest: "yar" },
  { id: "c", origin: "sam", dest: "kzn" },
];
const ids = (list) => list.map((row) => row.id);
const before = ids(rows);
console.log(JSON.stringify({
  all: ids(filterLiveCargos(rows, "", "")),
  blank: ids(filterLiveCargos(rows, null, undefined)),
  load: ids(filterLiveCargos(rows, "msk", "")),
  unload: ids(filterLiveCargos(rows, "", "kzn")),
  both: ids(filterLiveCargos(rows, "msk", "kzn")),
  none: ids(filterLiveCargos(rows, "yar", "msk")),
  same: ids(filterLiveCargos(rows, "sam", "sam")),
  source: before,
}));
"""


@needs_node
def test_live_cargo_city_filters_are_independent(tmp_path: Path) -> None:
    """Пустой город — все. Погрузка и разгрузка сужают список по отдельности и вместе."""
    harness = tmp_path / "live_filter.js"
    harness.write_text(LIVE_FILTER_HARNESS, encoding="utf-8")
    script = subprocess.run(
        ["node", str(harness), str(STATIC / "app.js")],
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(script.stdout)
    assert payload["all"] == ["a", "b", "c"]
    assert payload["blank"] == ["a", "b", "c"]
    assert payload["load"] == ["a", "b"]
    assert payload["unload"] == ["a", "c"]
    assert payload["both"] == ["a"]
    assert payload["none"] == []
    assert payload["same"] == []
    assert payload["source"] == ["a", "b", "c"]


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
    assert payload["one"][-1] == "5000 ₽, один рейс"
    assert "нет данных ATI" not in payload["one"][-1]


@needs_node
def test_trip_table_stage_money_and_bar(tmp_path: Path) -> None:
    harness = tmp_path / "trip_table.js"
    harness.write_text(TRIP_TABLE_HARNESS, encoding="utf-8")
    out = subprocess.run(
        ["node", str(harness), str(STATIC / "app.js"), str(STATIC / "format.js")],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout
    payload = json.loads(out)
    assert payload["stages"] == {
        "not_departed": "не выехал",
        "deadhead": "подгон",
        "to_pickup": "к погрузке",
        "waits_load": "ждёт погрузки",
        "loading": "погрузка",
        "loaded": "гружёный",
        "unloading": "выгрузка",
        "delivered": "доставлен",
        "bogus": "",
    }
    # Свой парк: ставки ТК и прибыли экспедитора нет, себестоимость — у ТК.
    assert payload["own"] == {"price": 100000, "rate": None, "cost": 80000, "forwarder": None, "carrier": 20000}
    assert payload["carriage"] == {"price": 60000, "rate": 50000, "cost": 55000, "forwarder": 10000, "carrier": -5000}
    assert payload["noDeal"] == {"price": None, "rate": None, "cost": None, "forwarder": None, "carrier": None}
    # Итого: суммы по тем, у кого число есть; пустая колонка — «—», не ноль.
    assert payload["totals"] == {"price": 160000, "rate": 50000, "cost": 135000, "forwarder": 10000, "carrier": 15000}
    assert payload["emptyTotals"]["forwarder"] is None
    assert payload["deals"] == ["свой парк", "Эксп1 → ТК2", "—"]
    assert payload["signed"] == ["+12\xa0000", "−9\xa0487", "0", "—"]
    # Подгон, стоянка до погрузки, путь, выгрузка — как на диаграмме «Парк»; пустые отрезки отбрасываются.
    assert payload["parts"] == [["empty", 2], ["hold", 3], ["move", 3], ["hold", 2]]
    # Машина уже в городе погрузки: подгона нет.
    assert payload["localParts"] == [["hold", 2], ["move", 3], ["hold", 2]]
    assert payload["progress"] == [0, 0.5, 1]


def _party(role: str, revenue: int, cost: int, profit: int) -> dict[str, object]:
    return {"role": role, "revenue_rub": revenue, "cost_rub": cost, "profit_rub": profit}


def test_role_margin_pools_profit_shares_by_rubles() -> None:
    """Доли — по сумме рублей за прогон. Убыточный рейс гасится прибыльными и не даёт выброса."""
    rows = [
        {
            "phase": "completed",
            "money": [
                _party("forwarder", 10_000, 9_000, 1_000),
                _party("carrier", 9_000, 8_000, 1_000),
            ],
        },
        {
            "phase": "in_transit",
            "money": [
                _party("forwarder", 10_000, 5_000, 5_000),
                _party("carrier", 5_000, 10_000, 9_000),
            ],
        },
        {
            "phase": "completed",
            "money": [
                _party("forwarder", 8_000, 8_000, 0),
                _party("carrier", 4_000, 0, 4_000),
            ],
        },
        {
            "phase": "completed",
            "money": [
                _party("forwarder", 10_000, 10_500, -500),
                _party("carrier", 10_500, 11_000, -500),
            ],
        },
        {
            "phase": "waiting",
            "money": [
                _party("forwarder", 5_000, 4_800, 200),
                _party("carrier", 4_800, 5_000, -200),
            ],
        },
        {"phase": "completed", "money": [_party("carrier", 10_000, 6_000, 4_000)]},
        {"phase": "waiting", "money": [_party("carrier", 2_000, 6_000, -4_000)]},
        {"phase": "completed", "money": [_party("carrier", 1_000, 1_000, 0)]},
        {"phase": "completed", "money": [_party("carrier", 0, 3_000, 3_000)]},
        {"phase": "completed", "money": []},
    ]
    split = _role_margin(rows)
    via = split["via"]
    assert (via["trips"], via["completed"], via["active"]) == (5, 3, 2)
    # Все пять рейсов в сумме, включая убыточные: доли считаются по рублям, а не по рейсам.
    assert via["split_n"] == 5
    assert via["forwarder_profit_rub"] == 1_000 + 5_000 + 0 - 500 + 200
    assert via["carrier_profit_rub"] == 1_000 + 9_000 + 4_000 - 500 - 200
    assert via["carrier_loss_trips"] == 2
    pooled = 100 * via["forwarder_profit_rub"] / (via["forwarder_profit_rub"] + via["carrier_profit_rub"])
    assert via["forwarder_share_pct"] == pytest.approx(pooled)
    assert via["carrier_share_pct"] == pytest.approx(100 - pooled)
    equal_weight = (50 + 100 * 5_000 / 14_000 + 0) / 3
    assert via["forwarder_share_pct"] != pytest.approx(equal_weight)
    direct = split["direct"]
    assert (direct["trips"], direct["completed"], direct["active"]) == (4, 3, 1)
    assert direct["avg_profit_rub"] == pytest.approx((4_000 - 4_000 + 0 + 3_000) / 4)
    assert direct["rate_n"] == 3
    assert direct["avg_profit_pct"] == pytest.approx((40 - 200 + 0) / 3)
    pooled_pct = 100 * (4_000 - 4_000 + 0) / (10_000 + 2_000 + 1_000)
    assert direct["avg_profit_pct"] != pytest.approx(pooled_pct)

    empty = _role_margin([])
    assert empty["via"]["trips"] == 0 and empty["via"]["split_n"] == 0
    assert empty["via"]["forwarder_share_pct"] is None
    assert empty["via"]["carrier_share_pct"] is None
    assert empty["direct"]["trips"] == 0
    assert empty["direct"]["avg_profit_rub"] is None
    assert empty["direct"]["rate_n"] == 0
    assert empty["direct"]["avg_profit_pct"] is None
    no_rate = _role_margin(
        [{"phase": "completed", "money": [_party("carrier", 0, 5_000, -5_000)]}]
    )["direct"]
    assert no_rate["trips"] == 1 and no_rate["rate_n"] == 0
    assert no_rate["avg_profit_rub"] == -5_000
    assert no_rate["avg_profit_pct"] is None

    dead = _role_margin(
        [
            {
                "phase": "completed",
                "money": [
                    _party("forwarder", 10_000, 10_000, 0),
                    _party("carrier", 8_000, 9_000, -1_000),
                ],
            }
        ]
    )["via"]
    assert dead["trips"] == 1 and dead["split_n"] == 0
    assert dead["forwarder_share_pct"] is None
    assert dead["carrier_share_pct"] is None
    assert dead["carrier_profit_rub"] == -1_000 and dead["carrier_loss_trips"] == 1


def test_role_margin_outlier_trip_does_not_flip_the_carrier_share() -> None:
    """Рейс с почти нулевой суммой прибылей больше не тянет долю ТК в минус.

    Равный вес давал на таком рейсе −1566 % и переворачивал знак итога. По сумме рублей
    убыток гасится прибыльными рейсами. Минус остаётся возможным, но только когда ТК
    в убытке за прогон, а общая сумма прибылей положительная.
    """
    outlier = {
        "phase": "completed",
        "money": [_party("forwarder", 30_000, 17_787, 12_213), _party("carrier", 17_787, 29_267, -11_480)],
    }
    good = [
        {
            "phase": "completed",
            "money": [_party("forwarder", 40_000, 18_000, 22_000), _party("carrier", 18_000, 4_000, 14_000)],
        },
        {
            "phase": "completed",
            "money": [_party("forwarder", 30_000, 9_000, 21_000), _party("carrier", 9_000, 1_000, 8_000)],
        },
    ]
    via = _role_margin([outlier, *good])["via"]
    assert via["split_n"] == 3 and via["carrier_loss_trips"] == 1
    assert via["forwarder_profit_rub"] == 55_213 and via["carrier_profit_rub"] == 10_520
    assert via["carrier_share_pct"] == pytest.approx(100 * 10_520 / 65_733)
    assert via["carrier_share_pct"] > 0
    sunk = _role_margin([outlier, good[0]])["via"]
    assert sunk["carrier_profit_rub"] == 2_520
    assert sunk["carrier_share_pct"] > 0

    # ТК в минусе за прогон, экспедитор перекрывает: доля ТК отрицательная, экспедитора — больше 100 %.
    deep = _role_margin([outlier, outlier])["via"]
    assert deep["carrier_profit_rub"] == -22_960
    assert deep["carrier_share_pct"] == pytest.approx(100 * -22_960 / 1_466)
    assert deep["forwarder_share_pct"] > 100


def test_role_margin_uses_deal_money_lines(engine: WorldEngine) -> None:
    sim = _sim(engine)
    now = engine.clock.now
    sim.add_cargo(_cargo(now, cargo_id="C-A", state="delivered"))
    sim.plans["C-A"] = _plan(
        "C-A",
        now,
        depart_at=now - timedelta(hours=6),
        arrive_pickup=now - timedelta(hours=6),
        load_start=now - timedelta(hours=6),
        load_end=now - timedelta(hours=3),
        arrive_dest=now - timedelta(hours=1),
        unload_end=now,
    )
    sim.deals["C-A"] = _deal("C-A", now, customer_price_rub=15_000, carrier_rate_rub=12_000)
    sim.add_cargo(_cargo(now, cargo_id="C-B", state="in_transit", origin="kzn", dest="msk", origin_city_id=80, dest_city_id=3611))
    sim.plans["C-B"] = _plan("C-B", now, origin_city="kzn", dest_city="msk")
    sim.deals["C-B"] = _deal("C-B", now, customer_price_rub=22_000, carrier_rate_rub=9_000)
    sim.add_cargo(_cargo(now, cargo_id="C-OWN", state="assigned", owner_company_id="ТК2", origin="msk", dest="yar"))
    sim.plans["C-OWN"] = _plan(
        "C-OWN",
        now,
        truck_id="ТК2-1",
        dest_city="yar",
        depart_at=now + timedelta(hours=2),
        arrive_pickup=now + timedelta(hours=2),
        load_start=now + timedelta(hours=2),
        load_end=now + timedelta(hours=2),
        arrive_dest=now + timedelta(hours=8),
        unload_end=now + timedelta(hours=8),
    )
    sim.deals["C-OWN"] = _deal(
        "C-OWN",
        now,
        kind="own_fleet",
        customer_id="ТК2",
        carrier_id="ТК2",
        truck_id="ТК2-1",
        customer_price_rub=18_000,
        carrier_rate_rub=None,
    )

    trips = build_snapshot(sim, pulse=None)["freight"]["trips"]
    split = trips["role_margin"]
    forwarder_rub = 0
    carrier_rub = 0
    for cargo_id in ("C-A", "C-B"):
        lines = {line["role"]: line for line in sim.deal_money(cargo_id)}
        assert set(lines) == {"forwarder", "carrier"}
        forwarder_rub += lines["forwarder"]["profit_rub"]
        carrier_rub += lines["carrier"]["profit_rub"]
    assert forwarder_rub + carrier_rub > 0
    via = split["via"]
    assert via["trips"] == 2 and via["split_n"] == 2
    assert via["completed"] == 1 and via["active"] == 1
    assert (via["forwarder_profit_rub"], via["carrier_profit_rub"]) == (forwarder_rub, carrier_rub)
    pooled = 100 * forwarder_rub / (forwarder_rub + carrier_rub)
    assert via["forwarder_share_pct"] == pytest.approx(pooled)
    assert via["carrier_share_pct"] == pytest.approx(100 - pooled)
    own = sim.deal_money("C-OWN")
    assert [line["role"] for line in own] == ["carrier"]
    direct = split["direct"]
    assert direct["trips"] == 1 and direct["completed"] == 0 and direct["active"] == 1
    assert direct["avg_profit_rub"] == own[0]["profit_rub"]
    assert own[0]["revenue_rub"] > 0
    assert direct["rate_n"] == 1
    assert direct["avg_profit_pct"] == pytest.approx(100 * own[0]["profit_rub"] / own[0]["revenue_rub"])
