"""Синхронный прогон: генератор, локальная шина, агенты, рейсы.

Panda и UI сюда не входят. Субподряд ТК→ТК не создаётся.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from heapq import heappop, heappush

from tksim.agents.rules import (
    collection_minutes,
    cost_rub,
    deadline_seconds,
    instant_take,
    offer_rate,
    passes_one_way,
    passes_round,
    reduce_margin,
    starting_margin_pct,
)
from tksim.bus.envelope import parse, render
from tksim.bus.local import LocalBus
from tksim.cargo.generator import CargoGenerator, stream_rng
from tksim.cargo.model import Cargo, Claim, claim_winner
from tksim.labels import label
from tksim.ledger import LedgerEntry, deal_profit_lines
from tksim.rates.provider import RateProvider
from tksim.rates.quote import LADDER_TONNAGE_T, mean_spread
from tksim.sim.planner import TripPlan, idle_since, plan_trip
from tksim.world.engine import WorldEngine


def _money(value: float) -> str:
    return f"{round(value):,}".replace(",", "\u00a0")


def _reply_text(offer: Offer, kind: str, fields: dict) -> str:
    if kind == "accept":
        return f"Беру, машина {fields.get('truck_id')}."
    if kind == "decline":
        text = f"Отказ: {label(fields.get('reason'))}."
        if fields.get("reason") == "low_rate" and fields.get("min_rate_rub") is not None:
            text += f" Готов от {_money(fields['min_rate_rub'])} ₽."
        return text
    if kind == "scheduled":
        return f"Рейс назначен, сделка {fields.get('deal_id')}."
    return kind


@dataclass
class Offer:
    offer_id: str
    cargo_id: str
    forwarder_id: str
    carrier_id: str
    round: int
    rate_rub: float
    state: str
    reason: str | None = None
    truck_id: str | None = None
    eta: datetime | None = None
    hold_until: datetime | None = None
    conversation_id: str | None = None
    counter_rate_rub: int | None = None


@dataclass
class Negotiation:
    forwarder_id: str
    margin_pct: float
    round: int = 0
    collect_until: datetime | None = None
    offered: dict[str, str] = field(default_factory=dict)
    next_round_at: datetime | None = None
    chosen: str | None = None
    pending_cut: bool = False
    countered: set[str] = field(default_factory=set)


@dataclass
class Board:
    """Одно окно сбора на ТК. Длительность кидается с первым оффером пачки."""

    until: datetime
    offer_ids: list[str] = field(default_factory=list)


@dataclass
class Deal:
    deal_id: str
    cargo_id: str
    kind: str
    customer_id: str
    carrier_id: str
    truck_id: str
    offer_id: str | None
    customer_price_rub: float | None
    carrier_rate_rub: float | None
    vat_basis: str
    created_at: datetime


@dataclass
class Rating:
    requests: int = 0
    accepted: int = 0
    deliveries: int = 0
    on_time: int = 0


@dataclass(frozen=True, slots=True)
class PriceRaise:
    cargo_id: str
    previous_rub: float
    price_rub: float
    sim_at: datetime


@dataclass(frozen=True, slots=True)
class StatusEvent:
    """Погрузка или доставка по A2A-сделке: идёт только в журнал, не в диалог."""

    cargo_id: str
    deal_id: str
    status: str
    offer_id: str
    carrier_id: str
    forwarder_id: str
    conversation_id: str | None
    sim_at: datetime


@dataclass(frozen=True, slots=True)
class Summary:
    created: int
    delivered: int
    expired: int
    open: int
    loaded_km: int
    empty_km: int
    empty_share: float
    utilization: float


class WorldSim:
    def __init__(self, engine: WorldEngine, provider: RateProvider, *, seed: int) -> None:
        if engine.bus_mode != "local":
            raise ValueError("phase 1 runs on the local bus only")
        self.engine = engine
        self.provider = provider
        self.seed = seed
        self.bus = LocalBus(dialog_limit=engine.scenario.policy.open_dialogs_max)
        self.generator = CargoGenerator(engine.scenario, seed, provider, engine.clock.start)
        self.cargos: dict[str, Cargo] = {}
        self.offers: dict[str, Offer] = {}
        self.deals: dict[str, Deal] = {}
        self.plans: dict[str, TripPlan] = {}
        self.negotiations: dict[str, Negotiation] = {}
        self.ratings = {
            company.company_id: Rating()
            for company in engine.scenario.companies
            if company.kind == "carrier"
        }
        self.seen: set[str] = set()
        self.boards: dict[str, Board] = {}
        self.reservations: dict[str, TripPlan] = {}
        self._agenda: list[tuple[datetime, int, str, str]] = []
        self._agenda_seq = 0
        self._deal_seq = 0
        self._offer_seq = 0
        self.rotation = 0
        self.price_raises: list[PriceRaise] = []
        self.status_events: list[StatusEvent] = []
        self.ledger: list[LedgerEntry] = []
        self._ledger_seq = 0
        self._status_sent: set[tuple[str, str]] = set()
        city_ids = {company.home_city_id for company in engine.scenario.companies} | {
            city.city_id for city in engine.scenario.cities
        }
        # Старый снимок может держать лишние направления (напр. СПб) — в среднее не входят.
        self._mean_spread = mean_spread(
            [
                quote
                for quote in provider.lane_quotes()
                if quote.from_city_id in city_ids and quote.to_city_id in city_ids
            ]
        )

    def add_cargo(self, cargo: Cargo) -> None:
        self.cargos[cargo.cargo_id] = cargo

    def run_until(self, horizon: datetime) -> Summary:
        steps = 0
        while self.engine.clock.now < horizon:
            steps += 1
            if steps > 200_000:
                raise RuntimeError("simulation did not reach the horizon")
            nxt = self._next_time()
            if nxt is None or nxt > horizon:
                self.engine.advance_to(horizon)
                self._refresh()
                self._settle()
                break
            if nxt > self.engine.clock.now:
                self.engine.advance_to(nxt)
            self._refresh()
            self._fire_agenda()
            self._settle()
        self.engine.audit()
        return self.summary()

    def tick(self, real_seconds: float) -> None:
        """Продвинуть мир на реальные секунды с текущим множителем. Пауза время не копит."""
        if real_seconds < 0:
            raise ValueError("real seconds must be >= 0")
        self.engine.advance_real(real_seconds)
        self._refresh()
        self._fire_agenda()
        self._settle()

    def step(self) -> bool:
        """До следующего события симуляции: генератор, повестка агентов, движок."""
        nxt = self._next_time()
        if nxt is None:
            return False
        if nxt > self.engine.clock.now:
            self.engine.advance_to(nxt)
        self._refresh()
        self._fire_agenda()
        self._settle()
        return True

    def summary(self) -> Summary:
        created = len(self.cargos)
        delivered = sum(1 for cargo in self.cargos.values() if cargo.state == "delivered")
        expired = sum(1 for cargo in self.cargos.values() if cargo.state == "expired")
        loaded = sum(plan.loaded_km for plan in self.plans.values())
        empty = sum(plan.deadhead_km for plan in self.plans.values())
        moved = loaded + empty
        return Summary(
            created=created,
            delivered=delivered,
            expired=expired,
            open=created - delivered - expired,
            loaded_km=loaded,
            empty_km=empty,
            empty_share=(empty / moved) if moved else 0.0,
            utilization=self._utilization(),
        )

    def _next_time(self) -> datetime | None:
        now = self.engine.clock.now
        times = [item for item in (self.generator.next_at(), self.engine.next_event_at(), self._next_price_at()) if item]
        if self._agenda:
            times.append(self._agenda[0][0])
        for negotiation in self.negotiations.values():
            for moment in (negotiation.collect_until, negotiation.next_round_at):
                if moment is not None and moment > now:
                    times.append(moment)
        return min(times) if times else None

    def _next_price_at(self) -> datetime | None:
        soon: datetime | None = None
        now = self.engine.clock.now
        limit = timedelta(days=self.engine.scenario.cargo.expire_days)
        for cargo in self.cargos.values():
            if cargo.state not in {"new", "searching"}:
                continue
            mark = cargo.created_at + limit
            if cargo.ladder is not None:
                hours = int((now - cargo.created_at).total_seconds() // 3600) + 1
                hourly = cargo.created_at + timedelta(hours=hours)
                mark = min(mark, hourly)
            if mark <= now:
                continue
            soon = mark if soon is None else min(soon, mark)
        return soon

    def _fire_agenda(self) -> None:
        now = self.engine.clock.now
        while self._agenda and self._agenda[0][0] <= now:
            _when, _seq, kind, key = heappop(self._agenda)
            if kind == "collect":
                self._close_board(key)
            elif kind == "hold_confirm":
                self._expire_hold_confirm(key)

    def _schedule(self, when: datetime, kind: str, offer_id: str) -> None:
        self._agenda_seq += 1
        heappush(self._agenda, (when, self._agenda_seq, kind, offer_id))

    def _settle(self) -> None:
        for _ in range(12):
            changed = False
            changed |= self._own_and_shared()
            changed |= self._forwarders()
            changed |= self._carriers()
            changed |= self._forwarders()
            self._ack_forwarders()
            if not changed:
                break
        self._refresh()
        self.engine.audit()

    def _refresh(self) -> None:
        now = self.engine.clock.now
        for cargo in self.generator.pop_due(now):
            self.cargos[cargo.cargo_id] = cargo
        expire_after = timedelta(days=self.engine.scenario.cargo.expire_days)
        for cargo in self.cargos.values():
            if cargo.ladder is not None and cargo.state in {"new", "searching"}:
                hours = int((now - cargo.created_at).total_seconds() // 3600)
                self._record_price_steps(cargo, hours)
                cargo.price_rub = cargo.ladder.price_after(hours)
            plan = self.plans.get(cargo.cargo_id)
            if plan is not None:
                if now >= plan.load_start:
                    self._emit_status(cargo, "picked_up")
                if now >= plan.unload_end:
                    self._deliver(cargo, plan)
                    self._emit_status(cargo, "delivered")
                elif now >= plan.load_end:
                    cargo.state = "in_transit"
                elif now >= plan.load_start:
                    cargo.state = "loading"
                elif cargo.state not in {"expired", "delivered"}:
                    cargo.state = "assigned"
                continue
            if cargo.state in {"new", "searching"} and now >= cargo.created_at + expire_after:
                cargo.state = "expired"
                cargo.close_reason = "expired"

    def _record_price_steps(self, cargo: Cargo, hours: int) -> None:
        """Каждый час, где ставка реально выросла, — отдельное событие журнала."""
        ladder = cargo.ladder
        old = cargo.price_rub
        if ladder is None or ladder.step_pct <= 0 or old is None or hours <= 0:
            return
        if old >= ladder.ceiling_rub - 1e-6:
            return
        step = ladder.average_rub * (ladder.step_pct / 100)
        if step <= 0:
            return
        prev_h = int(round((old - ladder.start_rub) / step))
        if prev_h < 0:
            prev_h = 0
        for hour in range(prev_h + 1, hours + 1):
            previous = ladder.price_after(hour - 1)
            price = ladder.price_after(hour)
            if round(price, 2) <= round(previous, 2):
                continue
            self.price_raises.append(
                PriceRaise(
                    cargo_id=cargo.cargo_id,
                    previous_rub=previous,
                    price_rub=price,
                    sim_at=cargo.created_at + timedelta(hours=hour),
                )
            )

    def _own_and_shared(self) -> bool:
        changed = False
        for company in self._carriers_companies():
            for cargo in self._visible(company.company_id):
                if cargo.shared or cargo.owner_company_id != company.company_id:
                    continue
                if cargo.state not in {"new", "searching"} or cargo.cargo_id in self.deals:
                    continue
                plan = self._best_plan(company.company_id, cargo, external=False)
                if plan is None or not self._commit(plan, kind="own_fleet", customer=company.company_id, rate=None, offer_id=None):
                    continue
                changed = True
        proposals: dict[str, list[tuple[Claim, TripPlan]]] = {}
        for company in self._carriers_companies():
            for cargo in self._visible(company.company_id):
                if not cargo.shared or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.deals:
                    continue
                plan = self._best_plan(company.company_id, cargo, external=False)
                if plan is None:
                    continue
                claim = self._upsert_claim(cargo, company.company_id, plan.load_start, plan.truck_id)
                proposals.setdefault(cargo.cargo_id, []).append((claim, plan))
        for cargo_id, rows in proposals.items():
            cargo = self.cargos[cargo_id]
            winner = claim_winner(cargo.claims)
            if winner is None:
                continue
            plan = next(plan for claim, plan in rows if claim.company_id == winner.company_id)
            if cargo.cargo_id not in self.deals and self._commit(
                plan, kind="own_fleet", customer=winner.company_id, rate=None, offer_id=None
            ):
                changed = True
        return changed

    def _forwarders(self) -> bool:
        changed = False
        for company in self.engine.scenario.companies:
            if company.kind != "forwarder":
                continue
            for cargo in self._visible(company.company_id):
                if cargo.shared and self._carrier_can_see(cargo):
                    continue
                if cargo.owner_company_id not in {None, company.company_id}:
                    continue
                if cargo.state not in {"new", "searching"} or cargo.price_rub is None or cargo.cargo_id in self.deals:
                    continue
                neg = self.negotiations.get(cargo.cargo_id)
                if neg is None:
                    self.negotiations[cargo.cargo_id] = self._open_negotiation(company.company_id, cargo)
                    changed = True
                    continue
                if neg.forwarder_id != company.company_id:
                    continue
                changed |= self._advance_negotiation(company.company_id, cargo, neg)
        return changed

    def _ack_forwarders(self) -> None:
        """Ответы ТК экспедитор разбирает по состоянию предложений; после прохода они считаются прочитанными."""
        for company in self.engine.scenario.companies:
            if company.kind != "forwarder":
                continue
            for message in list(self.bus.pending(company.company_id)):
                self.bus.ack(message.message_id)

    def _carriers(self) -> bool:
        changed = False
        for company in self._carriers_companies():
            changed |= self._read_inbox(company.company_id)
        return changed

    def _read_inbox(self, carrier_id: str) -> bool:
        changed = False
        for message in list(self.bus.pending(carrier_id)):
            if message.message_id in self.seen:
                self.bus.ack(message.message_id)
                continue
            self.seen.add(message.message_id)
            envelope = message.envelope if message.envelope is not None else parse(message.text)
            if envelope is None or envelope.get("run") != self.engine.run_id:
                self.bus.ack(message.message_id)
                continue
            kind = envelope.get("type")
            if kind == "offer":
                changed |= self._on_offer(carrier_id, envelope, message.conversation_id)
            elif kind == "confirm":
                changed |= self._on_confirm(carrier_id, envelope)
            elif kind == "release":
                changed |= self._on_release(carrier_id, envelope)
            self.bus.ack(message.message_id)
        return changed

    def _on_offer(self, carrier_id: str, envelope: dict, conversation_id: str) -> bool:
        offer_id = str(envelope["offer_id"])
        if offer_id in self.offers:
            return False
        cargo = self.cargos.get(str(envelope["cargo_id"]))
        if cargo is None or cargo.state not in {"new", "searching"}:
            return False
        rate = float(envelope["rate_rub"])
        offer = Offer(
            offer_id=offer_id,
            cargo_id=cargo.cargo_id,
            forwarder_id=str(envelope["forwarder_id"]),
            carrier_id=carrier_id,
            round=int(envelope.get("round") or 1),
            rate_rub=rate,
            state="sent",
            conversation_id=conversation_id,
        )
        self.offers[offer_id] = offer
        self.ratings[carrier_id].requests += 1
        decision = self._decide(carrier_id, cargo, rate)
        if decision is None:
            self._decline(offer, "no_truck")
            return True
        reason, plan = decision
        if plan is None:
            self._decline(offer, reason or "no_truck")
            return True
        policy = self.engine.scenario.policy
        cost = self._cost(cargo)
        if cost is not None and instant_take(rate, cost, policy.instant_accept_profit_pct):
            return self._accept(offer, plan)
        now = self.engine.clock.now
        board = self.boards.get(carrier_id)
        if board is None or board.until < now:
            minutes = collection_minutes(
                stream_rng(self.seed, f"collect:{carrier_id}:{offer.offer_id}").random(),
                policy.carrier_offer_window_min,
                policy.carrier_offer_window_max,
            )
            board = Board(until=now + timedelta(minutes=minutes))
            self.boards[carrier_id] = board
            self._schedule(board.until, "collect", carrier_id)
        board.offer_ids.append(offer.offer_id)
        return True

    def _close_board(self, carrier_id: str) -> None:
        board = self.boards.pop(carrier_id, None)
        if board is None:
            return
        viable: list[tuple[Offer, TripPlan]] = []
        for offer_id in board.offer_ids:
            offer = self.offers.get(offer_id)
            if offer is None or offer.state != "sent":
                continue
            cargo = self.cargos.get(offer.cargo_id)
            if cargo is None or cargo.state not in {"new", "searching"}:
                self._decline(offer, "no_truck")
                continue
            decision = self._decide(carrier_id, cargo, offer.rate_rub)
            if decision is None or decision[1] is None:
                self._decline(offer, (decision[0] if decision else None) or "no_truck")
                continue
            viable.append((offer, decision[1]))
        if not viable:
            return
        best_offer, best_plan = max(viable, key=lambda item: (item[0].rate_rub, item[0].offer_id))
        for offer, _plan in viable:
            if offer.offer_id != best_offer.offer_id:
                self._decline(offer, "no_truck")
        self._accept(best_offer, best_plan)

    def _decide(self, carrier_id: str, cargo: Cargo, rate: float) -> tuple[str | None, TripPlan | None] | None:
        cost = self._cost(cargo)
        company = self._company(carrier_id)
        if cost is None:
            return ("low_rate", None)
        plans = self._ranked_plans(carrier_id, cargo)
        if not plans:
            if not self._company_trucks(carrier_id):
                return ("no_truck", None)
            return ("late", None)
        if not self._rate_ok(carrier_id, cargo, rate, cost):
            return ("low_rate", None)
        for plan in plans:
            if not self._blocks_own(carrier_id, plan):
                return (None, plan)
        return ("reserved_own", None)

    def _rate_ok(self, carrier_id: str, cargo: Cargo, rate: float, cost: float) -> bool:
        company = self._company(carrier_id)
        home = company.home_city
        one = passes_one_way(
            rate,
            cost,
            origin_is_home=cargo.origin == home,
            dest_is_home=cargo.dest == home,
            home_ratio=company.policy.home_min_profit_pct,
            return_ratio=company.policy.return_min_profit_pct,
        )
        return one or self._round_ok(carrier_id, cargo, rate, cost)

    def _min_rate(self, carrier_id: str, cargo: Cargo) -> int | None:
        """Минимальная целая ставка, которую ТК принял бы для этого груза (та же проверка, что в _decide)."""
        cost = self._cost(cargo)
        if cost is None:
            return None
        company = self._company(carrier_id)
        home = company.home_city
        ratio = (
            company.policy.return_min_profit_pct
            if cargo.dest == home and cargo.origin != home
            else company.policy.home_min_profit_pct
        )
        needs = [cost * (1 + ratio / 100)]
        round_ratio = self.engine.scenario.policy.round_min_profit_pct
        for other_rate, other_cost in self._round_legs(carrier_id, cargo):
            needs.append((cost + other_cost) * (1 + round_ratio / 100) - other_rate)
        candidate = max(0, math.ceil(min(needs) - 1e-6))
        for _ in range(8):
            if self._rate_ok(carrier_id, cargo, candidate, cost):
                break
            candidate += 1
        else:
            return None
        while candidate > 0 and self._rate_ok(carrier_id, cargo, candidate - 1, cost):
            candidate -= 1
        return candidate

    def _accept(self, offer: Offer, plan: TripPlan) -> bool:
        if self._truck_held(plan.truck_id) or any(
            reserved.cargo_id == plan.cargo_id and reserved.truck_id == plan.truck_id
            for reserved in self.reservations.values()
        ):
            self._decline(offer, "no_truck")
            return True
        if plan.cargo_id in self.deals or plan.cargo_id in self.plans:
            self._decline(offer, "no_truck")
            return True
        self.reservations[offer.offer_id] = plan
        policy = self.engine.scenario.policy
        seconds = deadline_seconds(self.engine.clock.accel, policy.hold_min, policy.hold_floor_real_s)
        offer.hold_until = self.engine.clock.now + timedelta(seconds=seconds)
        offer.state = "accepted"
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        offer.reason = None
        self.ratings[offer.carrier_id].accepted += 1
        self._schedule(offer.hold_until, "hold_confirm", offer.offer_id)
        self._reply(
            offer,
            "accept",
            {
                "truck_id": plan.truck_id,
                "eta_pickup": plan.load_start.isoformat(),
                "hold_until": offer.hold_until.isoformat(),
            },
        )
        return True

    def _decline(self, offer: Offer, reason: str) -> None:
        if offer.state not in {"sent", "accepted"}:
            return
        self.reservations.pop(offer.offer_id, None)
        offer.state = "declined"
        offer.reason = reason
        fields: dict = {"reason": reason}
        if reason == "low_rate":
            cargo = self.cargos.get(offer.cargo_id)
            counter = self._min_rate(offer.carrier_id, cargo) if cargo is not None else None
            if counter is not None:
                offer.counter_rate_rub = counter
                fields["min_rate_rub"] = counter
        self._reply(offer, "decline", fields)
        if offer.conversation_id:
            self.bus.close(offer.conversation_id)

    def _on_confirm(self, carrier_id: str, envelope: dict) -> bool:
        offer = self.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.carrier_id != carrier_id:
            return False
        if offer.state == "confirmed":
            return False
        if offer.state != "accepted":
            return False
        if offer.hold_until is not None and self.engine.clock.now > offer.hold_until:
            self.reservations.pop(offer.offer_id, None)
            self._decline(offer, "hold_expired")
            return True
        plan = self.reservations.get(offer.offer_id)
        cargo = self.cargos.get(offer.cargo_id)
        if plan is None or cargo is None or cargo.state not in {"new", "searching"}:
            self.reservations.pop(offer.offer_id, None)
            self._decline(offer, "no_truck")
            return True
        truck = self.engine.trucks.get(plan.truck_id)
        if truck is None:
            self.reservations.pop(offer.offer_id, None)
            self._decline(offer, "no_truck")
            return True
        fresh = plan_trip(self.engine, truck, cargo)
        if fresh is None:
            busy = sum(1 for binding in truck.bindings if binding.end > self.engine.clock.now) >= 2
            self.reservations.pop(offer.offer_id, None)
            self._decline(offer, "no_truck" if busy else "late")
            return True
        plan = fresh
        self.reservations[offer.offer_id] = plan
        reason = self._try_commit(
            plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=offer.rate_rub,
            offer_id=offer.offer_id,
            ignore_offer=offer.offer_id,
        )
        if reason is not None:
            self.reservations.pop(offer.offer_id, None)
            self._decline(offer, reason)
            return True
        offer.eta = plan.load_start
        self.reservations.pop(offer.offer_id, None)
        offer.state = "confirmed"
        deal = self.deals[offer.cargo_id]
        self._reply(
            offer,
            "scheduled",
            {"deal_id": deal.deal_id, "eta_pickup": offer.eta.isoformat() if offer.eta else None},
        )
        return True

    def _on_release(self, carrier_id: str, envelope: dict) -> bool:
        offer = self.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.carrier_id != carrier_id:
            return False
        if offer.state != "accepted":
            return False
        self.reservations.pop(offer.offer_id, None)
        offer.state = "released"
        if offer.conversation_id:
            self.bus.close(offer.conversation_id)
        return True

    def _expire_hold_confirm(self, offer_id: str) -> None:
        offer = self.offers.get(offer_id)
        if offer is None or offer.state != "accepted":
            return
        self.reservations.pop(offer.offer_id, None)
        self._decline(offer, "hold_expired")

    def _open_negotiation(self, forwarder_id: str, cargo: Cargo) -> Negotiation:
        company = self._company(forwarder_id)
        quote = self.provider.quote(
            from_city_id=cargo.origin_city_id,
            to_city_id=cargo.dest_city_id,
            body_type=cargo.body_type,
            weight_t=LADDER_TONNAGE_T,
        )
        margin = starting_margin_pct(
            desired=company.policy.margin_pct,
            lift_max=company.policy.margin_lift_max_pct,
            spread=quote.spread_rub_per_km,
            mean_spread=self._mean_spread,
            roll=stream_rng(self.seed, f"margin:{cargo.cargo_id}").random(),
        )
        margin = max(company.policy.margin_floor_pct, margin)
        negotiation = Negotiation(forwarder_id=forwarder_id, margin_pct=margin)
        self._send_round(forwarder_id, cargo, negotiation)
        return negotiation

    def _advance_negotiation(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        now = self.engine.clock.now
        if negotiation.chosen:
            chosen = self.offers.get(negotiation.chosen)
            if chosen is not None and chosen.state in {"accepted", "confirmed"}:
                return False
            negotiation.chosen = None
        if negotiation.next_round_at is not None:
            if now < negotiation.next_round_at:
                return False
            negotiation.next_round_at = None
            if negotiation.pending_cut:
                policy = self._company(forwarder_id).policy
                negotiation.margin_pct = reduce_margin(
                    negotiation.margin_pct, policy.margin_cut_points, policy.margin_floor_pct
                )
                negotiation.pending_cut = False
            self._send_round(forwarder_id, cargo, negotiation)
            return True
        offers = [self.offers[offer_id] for offer_id in negotiation.offered.values() if offer_id in self.offers]
        if not offers:
            return False
        unread = any(offer_id not in self.offers for offer_id in negotiation.offered.values())
        if unread and negotiation.collect_until is not None and now < negotiation.collect_until:
            return False
        if self._send_counters(forwarder_id, cargo, negotiation):
            return True
        pending = [offer for offer in offers if offer.state == "sent"]
        if pending and negotiation.collect_until is not None and now < negotiation.collect_until:
            return False
        accepted = [offer for offer in offers if offer.state == "accepted"]
        if accepted:
            best = min(
                accepted,
                key=lambda offer: (
                    offer.eta or now,
                    -self._score(offer.carrier_id),
                    offer.carrier_id,
                ),
            )
            negotiation.chosen = best.offer_id
            self._confirm(best)
            for offer in accepted:
                if offer.offer_id != best.offer_id:
                    self._send_release(offer)
            return True
        policy = self._company(forwarder_id).policy
        if any(offer.reason == "low_rate" for offer in offers) and negotiation.margin_pct > policy.margin_floor_pct:
            negotiation.pending_cut = True
            negotiation.next_round_at = now + timedelta(minutes=policy.margin_cut_after_min)
            return True
        negotiation.next_round_at = now + timedelta(hours=policy.next_round_hours)
        return True

    def _send_counters(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Отказавшему по ставке ТК сразу уходит его встречная ставка, если она не выше потолка экспедитора."""
        policy = self._company(forwarder_id).policy
        ceiling = offer_rate(cargo.price_rub or 0, policy.margin_floor_pct)
        batch: list[tuple[str, int]] = []
        for carrier_id, offer_id in negotiation.offered.items():
            offer = self.offers.get(offer_id)
            if offer is None or offer.state != "declined" or offer.reason != "low_rate":
                continue
            if carrier_id in negotiation.countered or offer.counter_rate_rub is None:
                continue
            negotiation.countered.add(carrier_id)
            if offer.counter_rate_rub <= ceiling:
                batch.append((carrier_id, offer.counter_rate_rub))
        if not batch:
            return False
        before = dict(negotiation.offered)
        negotiation.round += 1
        for carrier_id, rate in batch:
            self._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate)
        if negotiation.offered == before:
            negotiation.round -= 1
            return False
        seconds = deadline_seconds(
            self.engine.clock.accel,
            policy.forwarder_collect_min,
            policy.forwarder_collect_floor_real_s,
        )
        negotiation.collect_until = self.engine.clock.now + timedelta(seconds=seconds)
        return True

    def _send_round(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        for offer_id in list(negotiation.offered.values()):
            offer = self.offers.get(offer_id)
            if offer is not None and offer.conversation_id and offer.state in {"sent", "declined", "released"}:
                self.bus.close(offer.conversation_id)
        negotiation.round += 1
        negotiation.offered = {}
        negotiation.countered = set()
        rate = offer_rate(cargo.price_rub or 0, negotiation.margin_pct)
        now = self.engine.clock.now
        policy = self._company(forwarder_id).policy
        seconds = deadline_seconds(
            self.engine.clock.accel,
            policy.forwarder_collect_min,
            policy.forwarder_collect_floor_real_s,
        )
        negotiation.collect_until = now + timedelta(seconds=seconds)
        targets = self._targets(forwarder_id, cargo)
        if not targets:
            negotiation.next_round_at = now + timedelta(hours=policy.next_round_hours)
            return
        cargo.state = "searching"
        for carrier_id in targets:
            self._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate)

    def _send_offer(self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation, rate: float) -> None:
        self._offer_seq += 1
        offer_id = f"O-{cargo.cargo_id}-{negotiation.round}-{self._offer_seq}"
        title = f"ETK {cargo.cargo_id} {cargo.origin}→{cargo.dest}"
        conversation = self.bus.start(
            forwarder_id=forwarder_id,
            carrier_id=carrier_id,
            cargo_id=cargo.cargo_id,
            title=title,
        )
        if conversation is None:
            return
        envelope = {
            "run": self.engine.run_id,
            "type": "offer",
            "offer_id": offer_id,
            "cargo_id": cargo.cargo_id,
            "forwarder_id": forwarder_id,
            "from": cargo.origin,
            "to": cargo.dest,
            "weight_t": cargo.weight_t,
            "load_from": cargo.load_from.isoformat(),
            "load_to": cargo.load_to.isoformat(),
            "deliver_by": cargo.deliver_by.isoformat(),
            "rate_rub": int(rate),
            "round": negotiation.round,
        }
        text = render(self._offer_text(conversation.conversation_id, cargo, envelope), envelope)
        self._post_message(
            conversation_id=conversation.conversation_id,
            sender=forwarder_id,
            recipient=carrier_id,
            text=text,
            envelope=envelope,
        )
        negotiation.offered[carrier_id] = offer_id

    def _city_name(self, code: str) -> str:
        try:
            return self.engine.scenario.city(code).name
        except KeyError:
            return code

    def _previous_offer(self, conversation_id: str) -> dict | None:
        previous = None
        for message in self.bus.messages.values():
            if message.conversation_id != conversation_id or message.envelope is None:
                continue
            if message.envelope.get("type") == "offer":
                previous = message.envelope
        return previous

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict) -> str:
        """Первое предложение в диалоге описывает груз целиком, следующие — только изменившееся."""
        rate = _money(envelope["rate_rub"])
        previous = self._previous_offer(conversation_id)
        if previous is not None:
            static = ("from", "to", "weight_t", "load_from", "load_to", "deliver_by")
            if all(previous.get(key) == envelope.get(key) for key in static):
                if previous.get("rate_rub") == envelope["rate_rub"]:
                    return f"Ставка прежняя: {rate} ₽."
                return f"Новая ставка {rate} ₽ (было {_money(previous['rate_rub'])} ₽)."
        route = f"{self._city_name(cargo.origin)} → {self._city_name(cargo.dest)}"
        return f"Груз {cargo.cargo_id} {route}, ставка {rate} ₽."

    def _confirm(self, offer: Offer) -> None:
        if not self._conversation_open(offer.conversation_id):
            return
        envelope = {"run": self.engine.run_id, "type": "confirm", "offer_id": offer.offer_id}
        self._post_message(
            conversation_id=offer.conversation_id,
            sender=offer.forwarder_id,
            recipient=offer.carrier_id,
            text=render("Подтверждаю.", envelope),
            envelope=envelope,
        )

    def _send_release(self, offer: Offer) -> None:
        if not self._conversation_open(offer.conversation_id):
            return
        envelope = {"run": self.engine.run_id, "type": "release", "offer_id": offer.offer_id}
        self._post_message(
            conversation_id=offer.conversation_id,
            sender=offer.forwarder_id,
            recipient=offer.carrier_id,
            text=render("Снимаю.", envelope),
            envelope=envelope,
        )

    def _reply(self, offer: Offer, kind: str, fields: dict) -> None:
        if not self._conversation_open(offer.conversation_id):
            return
        envelope = {"run": self.engine.run_id, "type": kind, "offer_id": offer.offer_id, **fields}
        self._post_message(
            conversation_id=offer.conversation_id,
            sender=offer.carrier_id,
            recipient=offer.forwarder_id,
            text=render(_reply_text(offer, kind, fields), envelope),
            envelope=envelope,
        )

    def _emit_status(self, cargo: Cargo, phase: str) -> None:
        """Погрузка и доставка A2A-сделки фиксируются для журнала; в диалог не пишутся и закрытый диалог не открывают."""
        key = (cargo.cargo_id, phase)
        if key in self._status_sent:
            return
        deal = self.deals.get(cargo.cargo_id)
        if deal is None or deal.kind != "carriage" or not deal.offer_id:
            return
        offer = self.offers.get(deal.offer_id)
        if offer is None or not offer.conversation_id:
            return
        if offer.conversation_id not in self.bus.conversations:
            return
        self.status_events.append(
            StatusEvent(
                cargo_id=cargo.cargo_id,
                deal_id=deal.deal_id,
                status=phase,
                offer_id=offer.offer_id,
                carrier_id=offer.carrier_id,
                forwarder_id=offer.forwarder_id,
                conversation_id=offer.conversation_id,
                sim_at=self.engine.clock.now,
            )
        )
        self._status_sent.add(key)
        if phase == "delivered":
            self.bus.close(offer.conversation_id)

    def _post_message(self, **kwargs):
        message = self.bus.send(**kwargs)
        if message.sim_at is None:
            message.sim_at = self.engine.clock.now
        return message

    def _conversation_open(self, conversation_id: str | None) -> bool:
        if conversation_id is None:
            return False
        conversation = self.bus.conversations.get(conversation_id)
        return conversation is not None and conversation.open

    def _targets(self, forwarder_id: str, cargo: Cargo) -> list[str]:
        policy = self.engine.scenario.policy
        carriers = [company.company_id for company in self._carriers_companies()]
        carriers.sort(key=lambda carrier_id: (-self._score(carrier_id), self.ratings[carrier_id].accepted, carrier_id))
        if not carriers:
            return []
        start = self.rotation % len(carriers)
        self.rotation += 1
        ordered = carriers[start:] + carriers[:start]
        slots = policy.open_dialogs_max - self.bus.open_count(forwarder_id)
        limit = policy.fanout_local
        chosen: list[str] = []
        for carrier_id in ordered:
            if len(chosen) >= limit or len(chosen) >= slots:
                break
            if self.bus.open_count(carrier_id) >= policy.open_dialogs_max:
                continue
            chosen.append(carrier_id)
        return chosen

    def _ranked_plans(self, carrier_id: str, cargo: Cargo) -> list[TripPlan]:
        ranked: list[TripPlan] = []
        for truck in self._company_trucks(carrier_id):
            if self._truck_held(truck.truck_id):
                continue
            plan = plan_trip(self.engine, truck, cargo)
            if plan is not None:
                ranked.append(plan)
        ranked.sort(key=lambda plan: (plan.deadhead_km, idle_since(self.engine, self.engine.trucks[plan.truck_id]), plan.truck_id))
        return ranked

    def _best_plan(self, carrier_id: str, cargo: Cargo, *, external: bool) -> TripPlan | None:
        for plan in self._ranked_plans(carrier_id, cargo):
            if external and self._blocks_own(carrier_id, plan):
                continue
            return plan
        return None

    def _truck_held(self, truck_id: str) -> bool:
        return any(plan.truck_id == truck_id for plan in self.reservations.values())

    def _blocks_own(self, carrier_id: str, plan: TripPlan) -> bool:
        city = self.engine.trucks[plan.truck_id].city
        waiting = [cargo for cargo in self._own_waiting(carrier_id) if cargo.origin == city]
        if not waiting:
            return False
        others = [
            truck
            for truck in self._company_trucks(carrier_id)
            if truck.truck_id != plan.truck_id
            and truck.city == city
            and truck.state == "free"
            and not self._truck_held(truck.truck_id)
        ]
        return not others

    def _own_waiting(self, carrier_id: str) -> list[Cargo]:
        return [
            cargo
            for cargo in self.cargos.values()
            if cargo.owner_company_id == carrier_id
            and not cargo.shared
            and cargo.state in {"new", "searching"}
            and cargo.cargo_id not in self.deals
        ]

    def _round_legs(self, carrier_id: str, cargo: Cargo) -> list[tuple[float, float]]:
        """Встречные рейсы ТК (ставка, себестоимость), с которыми груз замыкается в круг."""
        legs: list[tuple[float, float]] = []
        for truck in self._company_trucks(carrier_id):
            for binding in truck.bindings:
                other = self.cargos.get(binding.cargo_id)
                if other is None or other.ladder is None or other.dest != cargo.origin or cargo.dest != other.origin:
                    continue
                other_cost = cost_rub(other.ladder.average_rub, self.engine.scenario.policy.cost_factor)
                other_rate = other.price_rub if other.price_rub is not None else other_cost
                legs.append((other_rate, other_cost))
        return legs

    def _round_ok(self, carrier_id: str, cargo: Cargo, rate: float, cost: float) -> bool:
        return any(
            passes_round([other_rate, rate], [other_cost, cost], self.engine.scenario.policy.round_min_profit_pct)
            for other_rate, other_cost in self._round_legs(carrier_id, cargo)
        )

    def _commit(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
        ignore_offer: str | None = None,
    ) -> bool:
        return self._try_commit(
            plan,
            kind=kind,
            customer=customer,
            rate=rate,
            offer_id=offer_id,
            ignore_offer=ignore_offer,
        ) is None

    def _try_commit(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
        ignore_offer: str | None = None,
    ) -> str | None:
        """Закрепляет рейс; возвращает None при успехе либо причину отказа."""
        if kind == "subcontract" or self.engine.scenario.flags.subcontract:
            return "no_truck"
        for key, reserved in self.reservations.items():
            if key == ignore_offer:
                continue
            if reserved.truck_id == plan.truck_id:
                return "no_truck"
        result = self.engine.assign(
            plan.truck_id,
            plan.cargo_id,
            origin=plan.origin_city,
            dest=plan.dest_city,
            window_from=plan.depart_at,
            window_to=plan.unload_end,
        )
        if not result.ok:
            return "late" if result.reason in {"bad_window", "late"} else "no_truck"
        self.plans[plan.cargo_id] = plan
        cargo = self.cargos[plan.cargo_id]
        cargo.state = "assigned"
        self._store_deal(
            cargo,
            kind=kind,
            customer=customer,
            carrier=self.engine.trucks[plan.truck_id].company_id,
            truck_id=plan.truck_id,
            rate=rate,
            offer_id=offer_id,
        )
        return None

    def _store_deal(
        self,
        cargo: Cargo,
        *,
        kind: str,
        customer: str,
        carrier: str,
        truck_id: str,
        rate: float | None,
        offer_id: str | None,
    ) -> None:
        if cargo.cargo_id in self.deals:
            return
        self._deal_seq += 1
        self.deals[cargo.cargo_id] = Deal(
            deal_id=f"D-{self._deal_seq:04d}",
            cargo_id=cargo.cargo_id,
            kind=kind,
            customer_id=customer,
            carrier_id=carrier,
            truck_id=truck_id,
            offer_id=offer_id,
            customer_price_rub=cargo.price_rub,
            carrier_rate_rub=rate if rate is not None else cargo.price_rub,
            vat_basis="without_vat",
            created_at=self.engine.clock.now,
        )

    def _deliver(self, cargo: Cargo, plan: TripPlan) -> None:
        if cargo.state == "delivered":
            return
        cargo.state = "delivered"
        cargo.close_reason = None
        carrier_id = self.engine.trucks[plan.truck_id].company_id
        if carrier_id in self.ratings:
            self.ratings[carrier_id].deliveries += 1
            if plan.unload_end <= cargo.deliver_by:
                self.ratings[carrier_id].on_time += 1
        self._recognize_profit(cargo)

    def _recognize_profit(self, cargo: Cargo) -> None:
        deal = self.deals.get(cargo.cargo_id)
        if deal is None:
            return
        if any(entry.cargo_id == cargo.cargo_id and entry.recognized for entry in self.ledger):
            return
        average = None if cargo.ladder is None else cargo.ladder.average_rub
        lines = deal_profit_lines(
            kind=deal.kind,
            customer_id=deal.customer_id,
            carrier_id=deal.carrier_id,
            customer_price_rub=deal.customer_price_rub,
            carrier_rate_rub=deal.carrier_rate_rub,
            average_rub=average,
            cost_factor=self.engine.scenario.policy.cost_factor,
        )
        now = self.engine.clock.now
        for line in lines:
            self._ledger_seq += 1
            entry = LedgerEntry(
                entry_id=f"L-{self._ledger_seq:04d}",
                company_id=line.company_id,
                deal_id=deal.deal_id,
                cargo_id=cargo.cargo_id,
                role=line.role,
                revenue_rub=line.revenue_rub,
                cost_rub=line.cost_rub,
                profit_rub=line.profit_rub,
                cost_kind=line.cost_kind,
                recognized=True,
                sim_at=now,
            )
            self.ledger.append(entry)
            self.engine.store.append_ledger(
                self.engine.run_id,
                entry_id=entry.entry_id,
                company_id=entry.company_id,
                deal_id=entry.deal_id,
                cargo_id=entry.cargo_id,
                role=entry.role,
                revenue_rub=entry.revenue_rub,
                cost_rub=entry.cost_rub,
                profit_rub=entry.profit_rub,
                cost_kind=entry.cost_kind,
                sim_at=now,
            )

    def expected_profit(self, company_id: str) -> int:
        total = 0
        for cargo_id, deal in self.deals.items():
            cargo = self.cargos.get(cargo_id)
            if cargo is None or cargo.state in {"delivered", "expired"}:
                continue
            average = None if cargo.ladder is None else cargo.ladder.average_rub
            for line in deal_profit_lines(
                kind=deal.kind,
                customer_id=deal.customer_id,
                carrier_id=deal.carrier_id,
                customer_price_rub=deal.customer_price_rub,
                carrier_rate_rub=deal.carrier_rate_rub,
                average_rub=average,
                cost_factor=self.engine.scenario.policy.cost_factor,
            ):
                if line.company_id == company_id:
                    total += line.profit_rub
        return total

    def earned_profit(self, company_id: str) -> int:
        return sum(entry.profit_rub for entry in self.ledger if entry.company_id == company_id and entry.recognized)

    def deal_money(self, cargo_id: str) -> list[dict]:
        deal = self.deals.get(cargo_id)
        cargo = self.cargos.get(cargo_id)
        if deal is None or cargo is None:
            return []
        if cargo.state == "expired":
            return []
        average = None if cargo.ladder is None else cargo.ladder.average_rub
        recognized = cargo.state == "delivered"
        return [
            {
                "company_id": line.company_id,
                "role": line.role,
                "revenue_rub": line.revenue_rub,
                "cost_rub": line.cost_rub,
                "profit_rub": line.profit_rub,
                "cost_kind": line.cost_kind,
                "recognized": recognized,
            }
            for line in deal_profit_lines(
                kind=deal.kind,
                customer_id=deal.customer_id,
                carrier_id=deal.carrier_id,
                customer_price_rub=deal.customer_price_rub,
                carrier_rate_rub=deal.carrier_rate_rub,
                average_rub=average,
                cost_factor=self.engine.scenario.policy.cost_factor,
            )
        ]

    def _upsert_claim(self, cargo: Cargo, company_id: str, ready_at: datetime, truck_id: str) -> Claim:
        for index, current in enumerate(cargo.claims):
            if current.company_id == company_id:
                claim = Claim(company_id=company_id, ready_at=ready_at, claimed_at=current.claimed_at)
                cargo.claims[index] = claim
                return claim
        claim = Claim(company_id=company_id, ready_at=ready_at, claimed_at=self.engine.clock.now)
        cargo.claims.append(claim)
        return claim

    def _cost(self, cargo: Cargo) -> float | None:
        if cargo.ladder is None:
            return None
        return cost_rub(cargo.ladder.average_rub, self.engine.scenario.policy.cost_factor)

    def _visible(self, company_id: str) -> list[Cargo]:
        return [cargo for cargo in self.cargos.values() if company_id in cargo.visibility]

    def _carrier_can_see(self, cargo: Cargo) -> bool:
        carriers = {company.company_id for company in self._carriers_companies()}
        return any(company_id in carriers for company_id in cargo.visibility)

    def _carriers_companies(self):
        return [company for company in self.engine.scenario.companies if company.kind == "carrier"]

    def _company(self, company_id: str):
        return next(company for company in self.engine.scenario.companies if company.company_id == company_id)

    def _company_trucks(self, company_id: str):
        return [truck for truck in self.engine.trucks.values() if truck.company_id == company_id]

    def _score(self, carrier_id: str) -> float:
        rating = self.ratings[carrier_id]
        if rating.requests == 0 and rating.deliveries == 0:
            return 0.0
        accepted = rating.accepted / rating.requests if rating.requests else 0.0
        on_time = rating.on_time / rating.deliveries if rating.deliveries else 0.0
        return accepted + on_time

    def _utilization(self) -> float:
        start = self.engine.clock.start
        end = self.engine.clock.now
        span = (end - start).total_seconds() * len(self.engine.trucks)
        if span <= 0:
            return 0.0
        busy = 0.0
        for truck in self.engine.trucks.values():
            for binding in truck.bindings:
                left = max(binding.start, start)
                right = min(binding.end, end)
                if right > left:
                    busy += (right - left).total_seconds()
        return busy / span
