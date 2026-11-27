"""Потоки входящих грузов. Свой поток компании и общий лот — разные случаи.

Общий лот виден 2–4 компаниям и не является биржей. Окна погрузки нет: груз
можно погрузить в любой момент рабочего дня до снятия. Каждый груз — полная
машина: 20 т, 82 м³, тент. Направление — пара городов с весом из месячной
статистики ``data/cargo_directions.json``.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime

from tksim.cargo.directions import CargoDirections, load_cargo_directions
from tksim.cargo.ladder import make_ladder, step_pct
from tksim.cargo.model import Cargo
from tksim.rates.provider import RateProvider
from tksim.scenario import Scenario
from tksim.world.movement import add_work


def visibility_count(roll: float, low: int, high: int) -> int:
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    if high < low:
        raise ValueError("visibility range is empty")
    if roll == 1:
        return high
    return low + int(roll * (high - low + 1))


def stream_rng(seed: int, salt: str) -> random.Random:
    digest = hashlib.sha256(f"{seed}:{salt}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


@dataclass
class _Stream:
    salt: str
    per_day: float
    rng: random.Random
    next_at: datetime | None


class CargoGenerator:
    def __init__(self, scenario: Scenario, seed: int, provider: RateProvider, start: datetime) -> None:
        self.scenario = scenario
        self.provider = provider
        self._directions = load_cargo_directions(scenario)
        if not self._directions.pairs:
            raise ValueError("no cargo directions with a positive weight")
        self._seq = 0
        self._streams: list[_Stream] = []
        for company in scenario.companies:
            rate = scenario.cargo.carrier_per_day if company.kind == "carrier" else scenario.cargo.forwarder_per_day
            rng = stream_rng(seed, company.company_id)
            self._streams.append(_Stream(company.company_id, rate, rng, self._first_at(start, rng, rate)))
        shared_rng = stream_rng(seed, "shared")
        shared_rate = scenario.cargo.shared_per_day
        self._streams.append(_Stream("shared", shared_rate, shared_rng, self._first_at(start, shared_rng, shared_rate)))

    @property
    def directions(self) -> CargoDirections:
        """Веса пар из data/cargo_directions.json, те же, что выбирают направление груза."""
        return self._directions

    def _after(self, moment: datetime, days: float) -> datetime:
        return _shift(self.scenario, moment, days)

    def _first_at(self, start: datetime, rng: random.Random, per_day: float) -> datetime | None:
        """Первый груз потока. 0 — категория молчит, розыгрыша интервала нет."""
        if per_day <= 0:
            return None
        return self._after(start, _gap_days(rng, per_day))

    def next_at(self) -> datetime | None:
        due = [stream.next_at for stream in self._streams if stream.next_at is not None]
        if not due:
            return None
        return min(due)

    def pop_due(self, now: datetime) -> list[Cargo]:
        born: list[Cargo] = []
        for stream in self._streams:
            while True:
                due = stream.next_at
                if due is None or due > now:
                    break
                born.append(self._make(stream, due))
                if stream.per_day <= 0:
                    stream.next_at = None
                    break
                nxt = self._after(due, _gap_days(stream.rng, stream.per_day))
                if nxt <= due:
                    nxt = _shift(self.scenario, due, 1 / self.scenario.day_seconds)
                stream.next_at = nxt
        return born

    def sync_rates(self, now: datetime) -> None:
        """Положительная скорость — со следующего интервала, уже назначенный ``next_at`` не трогаем.

        Ноль гасит категорию сразу: следующего груза нет, и ноль не подменяется единицей.
        Молчавший поток при ставке больше 0 получает первый интервал от ``now``.
        """
        cargo = self.scenario.cargo
        by_id = {company.company_id: company for company in self.scenario.companies}
        for stream in self._streams:
            if stream.salt == "shared":
                rate = cargo.shared_per_day
            else:
                company = by_id[stream.salt]
                rate = cargo.carrier_per_day if company.kind == "carrier" else cargo.forwarder_per_day
            stream.per_day = rate
            if rate <= 0:
                stream.next_at = None
            elif stream.next_at is None:
                stream.next_at = self._after(now, _gap_days(stream.rng, rate))

    def _make(self, stream: _Stream, created: datetime) -> Cargo:
        self._seq += 1
        rng = stream.rng
        shared = stream.salt == "shared"
        if shared:
            count = visibility_count(rng.random(), self.scenario.cargo.shared_min, self.scenario.cargo.shared_max)
            ids = [company.company_id for company in self.scenario.companies]
            visibility = tuple(rng.sample(ids, count))
            owner = None
        else:
            owner_company = next(company for company in self.scenario.companies if company.company_id == stream.salt)
            visibility = (owner_company.company_id,)
            owner = owner_company.company_id
        origin, dest = self._directions.pick(rng)
        params = self.scenario.cargo
        weight = params.weight_t
        volume = params.volume_m3
        origin_city = self.scenario.city(origin)
        dest_city = self.scenario.city(dest)
        quote = self.provider.quote(
            from_city_id=origin_city.city_id,
            to_city_id=dest_city.city_id,
            body_type="tent",
            weight_t=weight,
        )
        average = quote.usable_average()
        ladder = None
        price = None
        source = "gap"
        demo = False
        if average is not None:
            band = BAND_MIN + rng.random() * (BAND_MAX - BAND_MIN)
            cargo_params = self.scenario.cargo
            ladder = make_ladder(
                average,
                step_pct(rng.random(), band),
                ceiling_rub=quote.growth_ceiling_rub(
                    shared=shared,
                    ceiling_markup_pct=cargo_params.solo_ceiling_markup_pct,
                ),
                shared=shared,
                start_markup_pct=cargo_params.solo_start_markup_pct,
                ceiling_markup_pct=cargo_params.solo_ceiling_markup_pct,
            )
            price = ladder.start_rub
            source = "average_prices"
            demo = quote.demo
        return Cargo(
            cargo_id=f"C-{self._seq:04d}",
            owner_company_id=owner,
            visibility=visibility,
            shared=shared,
            channel="private",
            origin=origin,
            dest=dest,
            origin_city_id=origin_city.city_id,
            dest_city_id=dest_city.city_id,
            weight_t=weight,
            body_type="tent",
            volume_m3=volume,
            created_at=created,
            updated_at=created,
            price_rub=price,
            source=source,
            vat_basis="without_vat",
            demo=demo,
            ladder=ladder,
        )


BAND_MIN = 2.0
BAND_MAX = 5.0


def _gap_days(rng: random.Random, per_day: float) -> float:
    """Интервал потока в рабочих сутках: сутки = длина рабочего дня."""
    return rng.expovariate(per_day)


def _shift(scenario: Scenario, moment: datetime, days: float) -> datetime:
    return add_work(
        moment,
        days * scenario.day_seconds,
        day_start=scenario.day_start,
        day_end=scenario.day_end,
    )
