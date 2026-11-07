"""Стартовая расстановка машин: случайно по городам от seed или в доме ТК."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from tksim.rates.snapshot import open_default_provider
from tksim.scenario import Scenario, load_scenario
from tksim.sim.runner import WorldSim
from tksim.web.app import create_app
from tksim.world.engine import WorldEngine

HOMES = {"Эксп1": "msk", "ТК1": "msk", "Эксп2": "yar", "ТК2": "vlg", "Эксп3": "nnov", "ТК3": "kzn"}


def _placement(scenario: Scenario, seed: int, path: Path) -> dict[str, tuple[str, int]]:
    path.mkdir(parents=True, exist_ok=True)
    with WorldEngine(scenario, seed=seed, db_path=path / f"start-{seed}-{scenario.policy.start_trucks}.sqlite") as world:
        return {truck.truck_id: (truck.city, truck.city_id) for truck in world.trucks.values()}


def test_random_start_spreads_trucks_by_seed_and_keeps_company_homes(tmp_path: Path) -> None:
    scenario = load_scenario()
    assert scenario.policy.start_trucks == "random"
    ids = {city.sim_code: city.city_id for city in scenario.cities}
    first = _placement(scenario, 4, tmp_path / "a")
    again = _placement(scenario, 4, tmp_path / "b")
    other = _placement(scenario, 7, tmp_path / "c")
    assert first == again
    assert first != other
    for placement in (first, other):
        assert len(placement) == 15
        assert all(ids[city] == city_id for city, city_id in placement.values())
        assert len({city for city, _ in placement.values()}) > 3
    with WorldEngine(scenario, seed=4, db_path=tmp_path / "state.sqlite") as world:
        assert all(truck.state == "free" and truck.parked and truck.cargo_id is None for truck in world.trucks.values())
        world.audit()
    assert {company.company_id: company.home_city for company in scenario.companies} == HOMES
    assert all(spec.home_city == HOMES[spec.company_id] for spec in scenario.trucks)


def test_home_start_keeps_trucks_in_company_homes(scenario: Scenario, tmp_path: Path) -> None:
    assert scenario.policy.start_trucks == "home"
    placement = _placement(scenario, 4, tmp_path)
    assert {truck_id: city for truck_id, (city, _) in placement.items()} == {
        spec.truck_id: HOMES[spec.company_id] for spec in scenario.trucks
    }


def test_start_placement_does_not_shift_the_cargo_stream(scenario: Scenario, tmp_path: Path) -> None:
    def cargos(world_scenario: Scenario, name: str) -> list[tuple]:
        with WorldEngine(world_scenario, seed=4, db_path=tmp_path / name) as world:
            sim = WorldSim(world, open_default_provider(tmp_path / "rates"), seed=4)
            born = sim.generator.pop_due(world.clock.start + timedelta(days=3))
            return [(c.cargo_id, c.origin, c.dest, c.created_at, c.visibility) for c in born]

    (tmp_path / "rates").mkdir()
    home = cargos(scenario, "home.sqlite")
    assert home
    assert cargos(load_scenario(), "random.sqlite") == home


def test_state_at_start_and_after_reset_uses_the_same_seeded_placement(tmp_path: Path) -> None:
    app = create_app(db_path=tmp_path / "web.sqlite", seed=4, autostart=False)
    with TestClient(app) as client:
        session = client.app.state.session
        expected = {truck_id: city for truck_id, (city, _) in _placement(load_scenario(), 4, tmp_path).items()}
        state = client.get("/api/state").json()
        assert {truck["id"]: truck["city"] for truck in state["trucks"]} == expected
        assert set(state["free_by_city"]) == set(expected.values())
        assert sum(sum(row.values()) for row in state["free_by_city"].values()) == 15
        session.set_speed(3600)
        session.tick(60)
        reset = client.post("/api/sim/reset").json()
        assert {truck["id"]: truck["city"] for truck in reset["trucks"]} == expected
