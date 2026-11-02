"""Потоки входящих грузов. Свой поток компании и общий лот — разные случаи.

Общий лот виден 2–4 компаниям и не является биржей. Начало окна погрузки —
0, 1, 2 или 3 суток после появления. Длина окна берётся из сценария:
``low + roll * (high - low)``, границы включены. По умолчанию это 1 и 3 суток.
Каждый груз — полная машина: 20 т, 82 м³, тент.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import datetime

from tksim.cargo.ladder import make_ladder, step_pct
from tksim.cargo.model import Cargo
from tksim.rates.provider import RateProvider
from tksim.scenario import Company, Scenario
from tksim.world.movement import add_work


def window_start_days(roll: float) -> int:
    """Через сколько суток открывается погрузка: 0, 1, 2 или 3. ``roll == 1`` даёт 3."""
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    if roll == 1:
        return 3
    return int(roll * 4)


def window_days(roll: float, low: float = 1, high: float = 3) -> float:
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    return float(low + roll * (high - low))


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
    next_at: datetime


class CargoGenerator:
    def __init__(self, scenario: Scenario, seed: int, provider: RateProvider, start: datetime) -> None:
        self.scenario = scenario
        self.provider = provider
        self._seq = 0
        self._streams: list[_Stream] = []
        for company in scenario.companies:
            rate = scenario.cargo.carrier_per_day if company.kind == "carrier" else scenario.cargo.forwarder_per_day
            rng = stream_rng(seed, company.company_id)
            self._streams.append(
                _Stream(company.company_id, rate, rng, self._after(start, _gap_days(rng, rate)))
            )
        shared_rng = stream_rng(seed, "shared")
        self._streams.append(
            _Stream(
                "shared",
                scenario.cargo.shared_per_day,
                shared_rng,
                self._after(start, _gap_days(shared_rng, scenario.cargo.shared_per_day)),
            )
        )

    def _after(self, moment: datetime, days: float) -> datetime:
        return _shift(self.scenario, moment, days)

    def next_at(self) -> datetime | None:
        if not self._streams:
            return None
        return min(stream.next_at for stream in self._streams)

    def pop_due(self, now: datetime) -> list[Cargo]:
        born: list[Cargo] = []
        for stream in self._streams:
            while stream.next_at <= now:
                born.append(self._make(stream, stream.next_at))
                nxt = self._after(stream.next_at, _gap_days(stream.rng, stream.per_day))
                if nxt <= stream.next_at:
                    nxt = _shift(self.scenario, stream.next_at, 1 / self.scenario.day_seconds)
                stream.next_at = nxt
        return born

    def sync_rates(self) -> None:
        """Новая скорость потока — со следующего интервала. Уже назначенный ``next_at`` не трогаем."""
        cargo = self.scenario.cargo
        by_id = {company.company_id: company for company in self.scenario.companies}
        for stream in self._streams:
            if stream.salt == "shared":
                stream.per_day = cargo.shared_per_day
                continue
            company = by_id[stream.salt]
            stream.per_day = cargo.carrier_per_day if company.kind == "carrier" else cargo.forwarder_per_day

    def _make(self, stream: _Stream, created: datetime) -> Cargo:
        self._seq += 1
        rng = stream.rng
        shared = stream.salt == "shared"
        if shared:
            count = visibility_count(rng.random(), self.scenario.cargo.shared_min, self.scenario.cargo.shared_max)
            ids = [company.company_id for company in self.scenario.companies]
            visibility = tuple(rng.sample(ids, count))
            owner = None
            home = None
        else:
            owner_company = next(company for company in self.scenario.companies if company.company_id == stream.salt)
            visibility = (owner_company.company_id,)
            owner = owner_company.company_id
            home = owner_company
        origin = _pick_city(self.scenario, rng, home=home, exclude=None)
        dest = _pick_city(self.scenario, rng, home=None, exclude=origin)
        params = self.scenario.cargo
        weight = params.weight_t
        volume = params.volume_m3
        load_from = self._after(created, float(window_start_days(rng.random())))
        load_to = self._after(
            load_from,
            window_days(rng.random(), params.load_window_days_min, params.load_window_days_max),
        )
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
            ladder = make_ladder(average, step_pct(rng.random(), band))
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
            load_from=load_from,
            load_to=load_to,
            created_at=created,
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


def _pick_city(scenario: Scenario, rng: random.Random, *, home: Company | None, exclude: str | None) -> str:
    codes: list[str] = []
    weights: list[float] = []
    for city in scenario.cities:
        if city.sim_code == exclude:
            continue
        weight = city.demand_weight
        if home is not None and city.sim_code == home.home_city:
            weight *= scenario.cargo.home_origin_bias
        codes.append(city.sim_code)
        weights.append(weight)
    return rng.choices(codes, weights=weights, k=1)[0]
