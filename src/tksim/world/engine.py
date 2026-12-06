"""Движок мира. Состояние меняет только он.

Очередь событий — по времени симуляции, при равенстве по порядку постановки.
Команда, которая посадила бы машину на два груза в один момент, отклоняется
и в очередь не попадает. Бронь на будущее окно, пока машина ещё занята,
допустима, если интервалы не пересекаются и машина успевает к погрузке.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from heapq import heappop, heappush
from pathlib import Path
from typing import Any

from tksim.cargo.generator import stream_rng
from tksim.scenario import City, Scenario, TruckSpec
from tksim.store.sqlite import Store
from tksim.world.clock import SPEED_PRESETS, SimClock, ensure_msk
from tksim.world.movement import add_movement, movement_seconds


class InvariantError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CommandResult:
    ok: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class Binding:
    cargo_id: str
    origin: str
    dest: str
    start: datetime
    end: datetime


@dataclass
class TruckRuntime:
    truck_id: str
    company_id: str
    city: str
    city_id: int
    state: str = "free"
    parked: bool = True
    cargo_id: str | None = None
    hold_cargo_id: str | None = None
    bindings: list[Binding] = field(default_factory=list)


def start_city(scenario: Scenario, spec: TruckSpec, seed: int) -> City:
    """Город машины на старте: дом ТК или случайный из всех городов сценария.

    Свой поток на каждую машину: грузы и другие машины от расстановки не сдвигаются.
    """
    if scenario.policy.start_trucks == "home":
        return scenario.city(spec.home_city)
    return stream_rng(seed, f"start:{spec.truck_id}").choice(scenario.cities)


class WorldEngine:
    def __init__(
        self,
        scenario: Scenario,
        *,
        seed: int,
        db_path: Path | str,
        bus_mode: str = "local",
        run_id: str | None = None,
    ) -> None:
        if bus_mode not in {"local", "panda"}:
            raise ValueError("bus_mode must be local or panda")
        accel = scenario.speed.default_local if bus_mode == "local" else scenario.speed.default_panda
        self.scenario = scenario
        self.seed = seed
        self.bus_mode = bus_mode
        self.clock = SimClock(
            scenario.clock_start,
            accel,
            day_start=scenario.day_start,
            day_end=scenario.day_end,
        )
        self.run_id = run_id or f"run-{seed}"
        self.store = Store(db_path)
        self.instance_id = self.store.create_run(
            run_id=self.run_id,
            seed=seed,
            scenario_hash=scenario.scenario_hash,
            sim_start=self.clock.start,
            accel=accel,
            bus_mode=bus_mode,
        )
        self.trucks: dict[str, TruckRuntime] = {}
        self.retired_trucks: dict[str, TruckRuntime] = {}
        self.truck_periods: dict[str, list[tuple[datetime, datetime | None]]] = {}
        for spec in scenario.trucks:
            city = start_city(scenario, spec, seed)
            truck = TruckRuntime(
                truck_id=spec.truck_id,
                company_id=spec.company_id,
                city=city.sim_code,
                city_id=city.city_id,
            )
            self.trucks[spec.truck_id] = truck
            self.truck_periods[spec.truck_id] = [(self.clock.now, None)]
            self._persist(truck)
        self._heap: list[tuple[datetime, int]] = []
        self._wakeups: dict[int, tuple[str, str, str]] = {}
        self._heap_n = 0
        self._seq = 0
        self._log(
            "run_started",
            {},
            {"seed": seed, "accel": accel, "bus_mode": bus_mode, "scenario_hash": scenario.scenario_hash},
        )
        self.audit()
        self.flush()

    def flush(self) -> None:
        """Зафиксировать записи в SQLite. Вызывает тот, кто закончил шаг или тик; close() делает это сам."""
        self.store.note_sim_now(self.run_id, self.clock.now)
        self.store.flush()

    def close(self) -> None:
        self.store.note_sim_now(self.run_id, self.clock.now)
        self.store.close()

    def __enter__(self) -> WorldEngine:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def set_accel(self, accel: int) -> None:
        if accel not in SPEED_PRESETS:
            raise ValueError(f"accel {accel} is not a preset")
        if accel in self.scenario.speed.local_only and self.bus_mode != "local":
            raise ValueError("×3600 is only available on the local bus")
        if accel == self.clock.accel:
            return
        self.clock.set_accel(accel)
        state = "paused" if self.clock.paused else "running"
        self.store.update_run(self.run_id, accel=accel, state=state)
        self._log("speed_changed", {}, {"accel": accel})
        self.flush()

    def pause(self) -> None:
        if self.clock.paused:
            return
        self.clock.pause()
        self.store.update_run(self.run_id, accel=self.clock.accel, state="paused")
        self._log("paused", {}, {})
        self.flush()

    def resume(self) -> None:
        if not self.clock.paused:
            return
        self.clock.resume()
        self.store.update_run(self.run_id, accel=self.clock.accel, state="running")
        self._log("resumed", {}, {})
        self.flush()

    def advance_real(self, real_seconds: float) -> None:
        if real_seconds < 0:
            raise ValueError("real seconds must be >= 0")
        if not self.clock.paused:
            self.clock.advance_real(real_seconds)
        self._drain()
        self.flush()

    def tick(self) -> None:
        self.advance_real(self.scenario.tick_seconds)

    def step(self) -> bool:
        if not self._heap:
            return False
        when = self._heap[0][0]
        if when > self.clock.now:
            self.clock.jump_to(when)
        self._drain()
        self.flush()
        return True

    def next_event_at(self) -> datetime | None:
        if not self._heap:
            return None
        return self._heap[0][0]

    def advance_to(self, moment: datetime) -> None:
        ensure_msk(moment)
        if moment < self.clock.now:
            raise ValueError("cannot move the simulation clock backwards")
        self.clock.jump_to(moment)
        self._drain()

    def assign(
        self,
        truck_id: str,
        cargo_id: str,
        *,
        origin: str,
        dest: str,
        window_from: datetime,
        window_to: datetime,
    ) -> CommandResult:
        return self.assign_many([(truck_id, Binding(cargo_id, origin, dest, window_from, window_to))])

    def assign_many(self, assignments: list[tuple[str, Binding]]) -> CommandResult:
        """Проверить всю цепочку до первой записи, затем забронировать её целиком."""
        prepared: list[tuple[str, Binding]] = []
        lengths = {key: len(truck.bindings) for key, truck in self.trucks.items()}
        rejection: tuple[str, str, str] | None = None
        try:
            for truck_id, binding in assignments:
                reason = self._assignment_error(truck_id, binding)
                if reason is not None:
                    rejection = (truck_id, binding.cargo_id, reason)
                    break
                truck = self.trucks[truck_id]
                if binding not in truck.bindings:
                    truck.bindings.append(binding)
                    prepared.append((truck_id, binding))
        finally:
            for key, length in lengths.items():
                del self.trucks[key].bindings[length:]
        if rejection is not None:
            self._reject(*rejection)
            return CommandResult(False, rejection[2])
        for truck_id, binding in prepared:
            self._assign_binding(truck_id, binding)
        self._drain()
        self.audit()
        return CommandResult(True, None)

    def _assignment_error(self, truck_id: str, binding: Binding) -> str | None:
        cargo_id, origin, dest = binding.cargo_id, binding.origin, binding.dest
        window_from, window_to = binding.start, binding.end
        result = self._validate_assign(truck_id, cargo_id, origin, dest, window_from, window_to)
        if result is not None:
            return result
        truck = self.trucks[truck_id]
        duplicate = self._same_binding(truck, cargo_id, origin, dest, window_from, window_to)
        if duplicate:
            return None
        if self._cargo_owner(cargo_id) is not None:
            return "cargo_taken"
        if any(_overlaps(binding.start, binding.end, window_from, window_to) for binding in truck.bindings):
            return "double_cargo"
        candidate = Binding(cargo_id, origin, dest, window_from, window_to)
        if not self._itinerary_ok(truck, candidate):
            return "late"
        open_bindings = [binding for binding in truck.bindings if binding.end > self.clock.now]
        if len(open_bindings) >= self.scenario.find_company(truck.company_id).policy.max_open_trips:
            return "hold_taken"
        return None

    def _assign_binding(self, truck_id: str, binding: Binding) -> None:
        truck = self.trucks[truck_id]
        cargo_id, origin, dest = binding.cargo_id, binding.origin, binding.dest
        window_from, window_to = binding.start, binding.end
        truck.bindings.append(binding)
        self._schedule(window_from, "binding_started", truck_id, cargo_id)
        self._schedule(window_to, "binding_ended", truck_id, cargo_id)
        self._sync(truck)
        self._log(
            "assign",
            {"truck_id": truck_id, "cargo_id": cargo_id},
            {
                "origin": origin,
                "dest": dest,
                "window_from": window_from.isoformat(),
                "window_to": window_to.isoformat(),
            },
        )
        self._persist(truck)

    def cargo_at(self, truck_id: str, moment: datetime) -> str | None:
        ensure_msk(moment)
        hits = [
            binding.cargo_id
            for binding in self.trucks[truck_id].bindings
            if binding.start <= moment < binding.end
        ]
        if len(hits) > 1:
            raise InvariantError(f"{truck_id} is on {hits}")
        return hits[0] if hits else None

    def audit(self) -> None:
        owners: dict[str, str] = {}
        now = self.clock.now
        for truck in self.trucks.values():
            for index, binding in enumerate(truck.bindings):
                if binding.end <= binding.start:
                    raise InvariantError(f"empty window on {truck.truck_id}")
                for other in truck.bindings[index + 1 :]:
                    if _overlaps(binding.start, binding.end, other.start, other.end):
                        raise InvariantError(
                            f"{truck.truck_id} is on {binding.cargo_id} and {other.cargo_id}"
                        )
                owner = owners.get(binding.cargo_id)
                if owner is not None and owner != truck.truck_id:
                    raise InvariantError(f"{binding.cargo_id} is on two trucks")
                owners[binding.cargo_id] = truck.truck_id
            active = [binding for binding in truck.bindings if binding.start <= now < binding.end]
            if len(active) > 1:
                raise InvariantError(f"{truck.truck_id} is on two cargos at {now.isoformat()}")
            expected = active[0].cargo_id if active else None
            if truck.cargo_id != expected:
                raise InvariantError(f"{truck.truck_id} cargo pointer is {truck.cargo_id}, expected {expected}")
            if truck.state == "in_transit":
                if truck.parked or expected is None:
                    raise InvariantError(f"{truck.truck_id} is in transit and parked")
            elif truck.parked is False:
                raise InvariantError(f"{truck.truck_id} left the city without a trip")

    def _validate_assign(
        self,
        truck_id: str,
        cargo_id: str,
        origin: str,
        dest: str,
        window_from: datetime,
        window_to: datetime,
    ) -> str | None:
        if truck_id not in self.trucks:
            return "unknown_truck"
        if not cargo_id:
            return "bad_command"
        codes = {city.sim_code for city in self.scenario.cities}
        if origin not in codes or dest not in codes:
            return "unknown_city"
        try:
            ensure_msk(window_from)
            ensure_msk(window_to)
        except ValueError:
            return "bad_time"
        if window_from < self.clock.now or window_to <= window_from:
            return "bad_window"
        return None

    def _same_binding(
        self,
        truck: TruckRuntime,
        cargo_id: str,
        origin: str,
        dest: str,
        window_from: datetime,
        window_to: datetime,
    ) -> bool:
        return any(
            binding.cargo_id == cargo_id
            and binding.origin == origin
            and binding.dest == dest
            and binding.start == window_from
            and binding.end == window_to
            for binding in truck.bindings
        )

    def _cargo_owner(self, cargo_id: str) -> str | None:
        for truck in (*self.trucks.values(), *self.retired_trucks.values()):
            if any(binding.cargo_id == cargo_id for binding in truck.bindings):
                return truck.truck_id
        return None

    def _itinerary_ok(self, truck: TruckRuntime, candidate: Binding) -> bool:
        chain = sorted((*truck.bindings, candidate), key=lambda binding: (binding.start, binding.cargo_id))
        location = truck.city
        moment = self.clock.now
        for binding in chain:
            if binding is candidate or binding.start > self.clock.now:
                ready = add_movement(
                    max(moment, self.clock.now),
                    self._travel_seconds(location, binding.origin),
                    day_start=self.scenario.day_start,
                    day_end=self.scenario.day_end,
                )
                if ready > binding.start:
                    return False
            location = binding.dest
            if binding.end > moment:
                moment = binding.end
        return True

    def _travel_seconds(self, origin: str, dest: str) -> int:
        if origin == dest:
            return 0
        km = self.scenario.lane(origin, dest).km
        return movement_seconds(km, self.scenario.speed_kmh)

    def _schedule(self, when: datetime, kind: str, truck_id: str, cargo_id: str) -> None:
        self._heap_n += 1
        number = self._heap_n
        heappush(self._heap, (when, number))
        self._wakeups[number] = (kind, truck_id, cargo_id)

    def _drain(self) -> None:
        now = self.clock.now
        while self._heap and self._heap[0][0] <= now:
            _when, number = heappop(self._heap)
            kind, truck_id, cargo_id = self._wakeups.pop(number)
            # Время уже наступило для всех машин, не только для этого события.
            self._sync_all()
            truck = self.trucks[truck_id]
            if kind in {"binding_started", "binding_ended"} and not any(
                item.cargo_id == cargo_id for item in truck.bindings
            ):
                continue
            self._log(kind, {"truck_id": truck_id, "cargo_id": cargo_id}, {"state": truck.state})
            self._persist_all()
            self.audit()

    def _sync_all(self) -> None:
        for truck in self.trucks.values():
            self._sync(truck)

    def _persist_all(self) -> None:
        for truck in self.trucks.values():
            self._persist(truck)

    def _sync(self, truck: TruckRuntime) -> None:
        now = self.clock.now
        ended = [binding for binding in truck.bindings if binding.end <= now]
        if ended:
            last = max(ended, key=lambda binding: binding.end)
            city = self.scenario.city(last.dest)
            truck.city = city.sim_code
            truck.city_id = city.city_id
        active = [binding for binding in truck.bindings if binding.start <= now < binding.end]
        future = sorted(
            (binding for binding in truck.bindings if binding.start > now),
            key=lambda binding: binding.start,
        )
        if len(active) > 1:
            raise InvariantError(f"{truck.truck_id} is on two cargos")
        if active:
            truck.state = "in_transit"
            truck.parked = False
            truck.cargo_id = active[0].cargo_id
            truck.hold_cargo_id = future[0].cargo_id if future else None
            return
        truck.cargo_id = None
        truck.parked = True
        if future:
            truck.state = "held"
            truck.hold_cargo_id = future[0].cargo_id
            return
        truck.state = "free"
        truck.hold_cargo_id = None

    def _reject(self, truck_id: str, cargo_id: str, reason: str) -> None:
        self._log(
            "assign_rejected",
            {"truck_id": truck_id, "cargo_id": cargo_id},
            {"reason": reason},
        )
        self.audit()

    def sync_roster(self) -> list[str]:
        """Привести живые машины к ``scenario.trucks``.

        Новые появляются сразу. Лишняя свободная уходит сразу, история сохраняется.
        Незавершённая бронь удерживает машину до следующей синхронизации или сброса:
        её id возвращается, чтобы страница могла об этом сказать.
        """
        wanted = {spec.truck_id for spec in self.scenario.trucks}
        pending: list[str] = []
        for truck_id, truck in list(self.trucks.items()):
            if truck_id in wanted:
                continue
            if _truck_idle(truck, self.clock.now):
                del self.trucks[truck_id]
                self.retired_trucks[truck_id] = truck
                start, _end = self.truck_periods[truck_id][-1]
                self.truck_periods[truck_id][-1] = (start, self.clock.now)
            else:
                pending.append(truck_id)
        for spec in self.scenario.trucks:
            if spec.truck_id in self.trucks:
                continue
            if spec.truck_id in self.retired_trucks:
                self.trucks[spec.truck_id] = self.retired_trucks.pop(spec.truck_id)
                self.truck_periods[spec.truck_id].append((self.clock.now, None))
                continue
            city = start_city(self.scenario, spec, self.seed)
            truck = TruckRuntime(
                truck_id=spec.truck_id,
                company_id=spec.company_id,
                city=city.sim_code,
                city_id=city.city_id,
            )
            self.trucks[spec.truck_id] = truck
            self.truck_periods[spec.truck_id] = [(self.clock.now, None)]
            self._persist(truck)
        self.flush()
        return sorted(pending)

    def _persist(self, truck: TruckRuntime) -> None:
        self.store.save_truck(
            self.run_id,
            truck_id=truck.truck_id,
            company_id=truck.company_id,
            state=truck.state,
            city_code=truck.city,
            city_id=truck.city_id,
            parked=truck.parked,
            cargo_id=truck.cargo_id,
            hold_cargo_id=truck.hold_cargo_id,
            bindings=[
                (binding.cargo_id, binding.origin, binding.dest, binding.start, binding.end)
                for binding in truck.bindings
            ],
        )

    def _log(self, event_type: str, refs: dict[str, Any], payload: dict[str, Any]) -> None:
        self._seq += 1
        self.store.append_event(self.run_id, self._seq, self.clock.now, event_type, refs, payload)


def _truck_idle(truck: TruckRuntime, now: datetime) -> bool:
    return (
        truck.state == "free"
        and truck.cargo_id is None
        and truck.hold_cargo_id is None
        and all(binding.end <= now for binding in truck.bindings)
    )


def _overlaps(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    return start_a < end_b and start_b < end_a
