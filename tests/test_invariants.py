from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from tksim.scenario import Scenario
from tksim.store.sqlite import Store
from tksim.world.engine import WorldEngine


def test_truck_rejects_a_second_overlapping_cargo(engine: WorldEngine) -> None:
    start = engine.clock.now
    truck = "ТК1-1"
    first = engine.assign(
        truck,
        "C1",
        origin="msk",
        dest="kzn",
        window_from=start,
        window_to=start + timedelta(hours=10),
    )
    second = engine.assign(
        truck,
        "C2",
        origin="msk",
        dest="kzn",
        window_from=start + timedelta(hours=1),
        window_to=start + timedelta(hours=5),
    )
    assert first.ok
    assert second.ok is False
    assert second.reason == "double_cargo"
    assert engine.cargo_at(truck, start + timedelta(hours=2)) == "C1"
    assert engine.cargo_at(truck, start + timedelta(hours=2)) != "C2"
    engine.audit()
    bindings = engine.store.bindings(engine.run_id)
    assert [row.cargo_id for row in bindings if row.truck_id == truck] == ["C1"]
    rejected = [event for event in engine.store.events(engine.run_id) if event.type == "assign_rejected"]
    assert rejected[-1].payload["reason"] == "double_cargo"
    assert _no_overlap(bindings)


def test_future_hold_is_not_a_second_cargo_now(engine: WorldEngine) -> None:
    start = engine.clock.now
    end = start + timedelta(hours=8)
    truck = "ТК1-1"
    assert engine.assign(
        truck, "C1", origin="msk", dest="kzn", window_from=start, window_to=end
    ).ok
    assert engine.assign(
        truck, "C2", origin="kzn", dest="msk", window_from=end, window_to=end + timedelta(hours=6)
    ).ok
    assert engine.cargo_at(truck, start + timedelta(hours=1)) == "C1"
    assert engine.cargo_at(truck, end) == "C2"
    assert engine.trucks[truck].cargo_id == "C1"
    assert engine.trucks[truck].hold_cargo_id == "C2"
    third = engine.assign(
        truck,
        "C3",
        origin="msk",
        dest="kzn",
        window_from=end + timedelta(hours=6),
        window_to=end + timedelta(hours=9),
    )
    assert third.reason == "hold_taken"
    engine.step()
    assert engine.clock.now == end
    assert engine.trucks[truck].cargo_id == "C2"
    assert engine.cargo_at(truck, engine.clock.now) == "C2"
    assert engine.cargo_at(truck, start + timedelta(hours=1)) == "C1"
    engine.audit()
    assert _no_overlap(engine.store.bindings(engine.run_id))


def test_same_cargo_cannot_sit_on_two_trucks(engine: WorldEngine) -> None:
    start = engine.clock.now
    window = {"origin": "msk", "dest": "kzn", "window_from": start, "window_to": start + timedelta(hours=4)}
    assert engine.assign("ТК1-1", "C1", **window).ok
    again = engine.assign("ТК1-1", "C1", **window)
    other = engine.assign("ТК1-2", "C1", **window)
    assert again.ok
    assert other.reason == "cargo_taken"
    assert len([row for row in engine.store.bindings(engine.run_id) if row.cargo_id == "C1"]) == 1
    engine.audit()


def test_truck_in_transit_is_not_free_in_any_city(engine: WorldEngine) -> None:
    assert engine.free_in("msk") == ["ТК1-1", "ТК1-2", "ТК1-3", "ТК1-4", "ТК1-5"]
    assert engine.free_in("vlg") == ["ТК2-1", "ТК2-2", "ТК2-3", "ТК2-4", "ТК2-5"]
    assert engine.free_in("yar") == []
    start = engine.clock.now
    window_from = start + timedelta(hours=2)
    assert engine.assign(
        "ТК1-1",
        "C1",
        origin="msk",
        dest="kzn",
        window_from=window_from,
        window_to=window_from + timedelta(hours=4),
    ).ok
    assert engine.trucks["ТК1-1"].state == "held"
    assert engine.cargo_at("ТК1-1", start) is None
    engine.step()
    truck = engine.trucks["ТК1-1"]
    assert engine.clock.now == window_from
    assert truck.state == "in_transit"
    assert truck.parked is False
    assert "ТК1-1" not in engine.free_in("msk")
    assert "ТК1-1" not in engine.free_in("kzn")
    engine.audit()


def test_late_window_does_not_bind_the_truck(engine: WorldEngine) -> None:
    start = engine.clock.now
    end = start + timedelta(hours=1)
    truck = "ТК2-1"
    assert engine.assign(truck, "C1", origin="vlg", dest="msk", window_from=start, window_to=end).ok
    late = engine.assign(
        truck,
        "C2",
        origin="krd",
        dest="msk",
        window_from=end,
        window_to=end + timedelta(hours=5),
    )
    assert late.reason == "late"
    assert [row.cargo_id for row in engine.store.bindings(engine.run_id)] == ["C1"]
    reachable = engine.assign(
        truck,
        "C2",
        origin="msk",
        dest="kzn",
        window_from=end + timedelta(days=3),
        window_to=end + timedelta(days=3, hours=4),
    )
    assert reachable.ok
    assert engine.cargo_at(truck, start) == "C1"
    assert engine.trucks[truck].hold_cargo_id == "C2"
    engine.audit()


def test_queue_orders_events_by_time_then_insertion(engine: WorldEngine) -> None:
    start = engine.clock.now
    early_end = start + timedelta(hours=2)
    late_end = start + timedelta(hours=5)
    assert engine.assign(
        "ТК1-1", "A", origin="msk", dest="yar", window_from=start, window_to=early_end
    ).ok
    assert engine.assign(
        "ТК1-2", "B", origin="msk", dest="yar", window_from=start, window_to=late_end
    ).ok
    assert engine.step() is True
    assert engine.clock.now == early_end
    assert engine.cargo_at("ТК1-1", engine.clock.now) is None
    assert engine.cargo_at("ТК1-2", engine.clock.now) == "B"
    assert engine.step() is True
    assert engine.clock.now == late_end
    ended = [event.refs["truck_id"] for event in engine.store.events(engine.run_id) if event.type == "binding_ended"]
    assert ended == ["ТК1-1", "ТК1-2"]
    assert engine.step() is False


def test_same_timestamp_keeps_insertion_order(engine: WorldEngine) -> None:
    start = engine.clock.now
    end = start + timedelta(hours=4)
    assert engine.assign(
        "ТК3-1", "D", origin="kzn", dest="sam", window_from=start, window_to=end
    ).ok
    assert engine.assign(
        "ТК3-2", "E", origin="kzn", dest="sam", window_from=start, window_to=end
    ).ok
    assert engine.step() is True
    assert engine.clock.now == end
    ended = [event.refs["truck_id"] for event in engine.store.events(engine.run_id) if event.type == "binding_ended"]
    assert ended == ["ТК3-1", "ТК3-2"]
    assert engine.step() is False


def test_pause_does_not_reach_a_future_event(engine: WorldEngine) -> None:
    start = engine.clock.now
    end = start + timedelta(hours=2)
    assert engine.assign(
        "ТК4-1", "C1", origin="vrn", dest="rnd", window_from=start, window_to=end
    ).ok
    engine.pause()
    engine.advance_real(10_000)
    assert engine.clock.now == start
    assert engine.cargo_at("ТК4-1", start) == "C1"
    assert [event.type for event in engine.store.events(engine.run_id)].count("binding_ended") == 0
    engine.resume()
    engine.set_accel(600)
    engine.advance_real(12)
    assert engine.clock.now == end
    truck = engine.trucks["ТК4-1"]
    assert truck.state == "free"
    assert truck.city == "rnd"
    assert truck.parked is True
    assert engine.cargo_at("ТК4-1", end) is None
    engine.audit()


def test_same_seed_replays_the_journal(scenario: Scenario, tmp_path: Path) -> None:
    def run(name: str) -> list[tuple]:
        world = WorldEngine(scenario, seed=11, db_path=tmp_path / name, run_id="run-11")
        start = world.clock.now
        world.assign(
            "ТК5-1",
            "C1",
            origin="krd",
            dest="rnd",
            window_from=start,
            window_to=start + timedelta(hours=3),
        )
        world.assign(
            "ТК5-1",
            "C2",
            origin="krd",
            dest="vlg",
            window_from=start + timedelta(minutes=30),
            window_to=start + timedelta(hours=2),
        )
        rows = [
            (event.seq, event.type, event.refs, event.payload, event.sim_at)
            for event in world.store.events(world.run_id)
        ]
        world.close()
        return rows

    assert run("a.sqlite") == run("b.sqlite")


def test_bindings_survive_reopen(scenario: Scenario, tmp_path: Path) -> None:
    path = tmp_path / "kept.sqlite"
    world = WorldEngine(scenario, seed=4, db_path=path, run_id="kept")
    start = world.clock.now
    world.assign(
        "ТК1-3",
        "C9",
        origin="msk",
        dest="nnov",
        window_from=start,
        window_to=start + timedelta(hours=6),
    )
    world.close()
    store = Store(path)
    try:
        row = store.run("kept")
        assert row["seed"] == 4
        assert row["scenario_hash"] == scenario.scenario_hash
        assert row["bus_mode"] == "local"
        bindings = store.bindings("kept")
        assert [(item.truck_id, item.cargo_id) for item in bindings] == [("ТК1-3", "C9")]
        assert _no_overlap(bindings)
        seqs = [event.seq for event in store.events("kept")]
        assert seqs == list(range(1, len(seqs) + 1))
    finally:
        store.close()


def _no_overlap(bindings) -> bool:
    by_truck: dict[str, list] = {}
    for binding in bindings:
        by_truck.setdefault(binding.truck_id, []).append(binding)
    for rows in by_truck.values():
        for index, left in enumerate(rows):
            for right in rows[index + 1 :]:
                if left.start_at < right.end_at and right.start_at < left.end_at:
                    return False
    return True
