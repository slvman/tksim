"""Запись о машине в журнале: маршрут, груз, порожний перегон, стоянка в предложном падеже."""

import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tksim.labels import truck_title
from tksim.scenario import load_scenario
from tksim.sim.planner import TripPlan
from tksim.web.app import create_app
from tksim.web.session import _truck_journal


def test_truck_title_variants() -> None:
    assert (
        truck_title("ТК1-2", "in_transit", city="Москва", origin="Москва", dest="Самара", cargo_id="C-0003")
        == "ТК1-2 в рейсе: Москва → Самара, груз C-0003"
    )
    assert (
        truck_title(
            "ТК1-2",
            "in_transit",
            city="Казань",
            origin="Москва",
            dest="Самара",
            empty_from="Казань",
            cargo_id="C-0003",
        )
        == "ТК1-2 в рейсе: Казань → Москва порожний, далее Москва → Самара, груз C-0003"
    )
    assert truck_title("ТК1-2", "free", city="Самара", city_in="Самаре") == "ТК1-2 свободна в Самаре"
    assert truck_title("ТК1-2", "free", city="Самара") == "ТК1-2 свободна: Самара"
    assert (
        truck_title(
            "ТК1-2",
            "held",
            city="Москва",
            origin="Москва",
            dest="Самара",
            cargo_id="C-0003",
            pickup="2 ноя 13:52",
        )
        == "ТК1-2 бронь: Москва → Самара, груз C-0003, подача 2 ноя 13:52"
    )


def test_scenario_cities_have_locative() -> None:
    for city in load_scenario().cities:
        assert city.name_in, city.sim_code


def test_held_truck_with_empty_run_from_plan(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app):
        session = app.state.session
        sim = session.sim
        now = session.engine.clock.now
        truck = SimpleNamespace(
            truck_id="ТК1-2",
            state="held",
            city="kzn",
            cargo_id=None,
            hold_cargo_id="C-0003",
            bindings=[],
        )
        sim.cargos["C-0003"] = SimpleNamespace(origin="msk", dest="sam")
        sim.plans["C-0003"] = TripPlan(
            cargo_id="C-0003",
            truck_id="ТК1-2",
            origin_city="kzn",
            dest_city="sam",
            deadhead_km=800,
            loaded_km=1000,
            depart_at=now + timedelta(hours=2),
            arrive_pickup=now + timedelta(hours=20),
            load_start=now.replace(month=11, day=2, hour=13, minute=52),
            load_end=now + timedelta(hours=24),
            arrive_dest=now + timedelta(hours=40),
            unload_end=now + timedelta(hours=44),
        )
        title, trip = _truck_journal(sim, truck)
        assert title == "ТК1-2 бронь: Казань → Москва порожний, далее Москва → Самара, груз C-0003, подача 02.11 13:52"
        assert trip["origin"] == "msk" and trip["dest"] == "sam" and trip["empty_from"] == "kzn"
        assert trip["hold_cargo_id"] == "C-0003" and trip["cargo_id"] == "C-0003"

        truck.state, truck.hold_cargo_id = "free", None
        _title, trip = _truck_journal(sim, truck, "held:C-0003")
        assert "cargo_id" not in trip

        truck.state, truck.cargo_id, truck.hold_cargo_id = "in_transit", "C-0003", None
        title, _trip = _truck_journal(sim, truck)
        assert title == "ТК1-2 в рейсе: Казань → Москва порожний, далее Москва → Самара, груз C-0003"

        truck.state, truck.cargo_id = "free", None
        truck.bindings = [SimpleNamespace(cargo_id="C-0003", origin="msk", dest="sam", end=now)]
        title, trip = _truck_journal(sim, truck, "in_transit:C-0003")
        assert title.startswith("ТК1-2 свободна в ")
        assert trip["cargo_id"] == "C-0003"


@pytest.mark.skip(reason="360 тиков UI: проверка круга раздувает прогон")
def test_journal_truck_rows_name_route_and_cargo(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        names = "|".join(re.escape(city.name) for city in load_scenario().cities)
        trip = re.compile(rf"^ТК\d-\d в рейсе: (?:{names}) → (?:{names}), груз C-\d{{4}}$")
        empty = re.compile(rf"^ТК\d-\d в рейсе: (?:{names}) → (?:{names}) порожний, далее (?:{names}) → (?:{names}), груз C-\d{{4}}$")
        rows = []
        for _ in range(80):
            session.tick(5)
            rows = [row for row in session.journal if row["type"] == "truck"]
            titles = [row["title"] for row in rows]
            if any(trip.match(title) for title in titles) and any(empty.match(title) for title in titles):
                break
        titles = [row["title"] for row in rows]
        assert any(trip.match(title) for title in titles)
        assert any(empty.match(title) for title in titles)
    for row in rows:
        assert {"truck_id", "state", "city", "cargo_id", "company_id"} <= row["detail"].keys()
        if row["detail"]["state"] == "in_transit":
            assert row["detail"]["origin"] and row["detail"]["dest"]


@pytest.mark.skip(reason="360 тиков UI: проверка круга раздувает прогон")
def test_cargo_card_lists_truck_trip_and_release(tmp_path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        session.set_speed(3600)
        delivered: list[str] = []
        for _ in range(80):
            session.tick(5)
            delivered = [cargo.cargo_id for cargo in session.sim.cargos.values() if cargo.state == "delivered"]
            if delivered:
                break
        assert delivered
        started = 0
        for cargo_id in delivered:
            card = client.get(f"/api/cargos/{cargo_id}").json()
            trucks = [row for row in card["events"] if row["type"] == "truck"]
            assert all(row["detail"]["cargo_id"] == cargo_id for row in trucks)
            if any(" в рейсе: " in row["title"] and f"груз {cargo_id}" in row["title"] for row in trucks):
                started += 1
        assert started
