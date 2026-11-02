"""Синхронный прогон: часы, генератор грузов, вызов агентов, сделки с движком.

Решения экспедитора — ``ForwarderAgent``, решения ТК — ``CarrierAgent``.
Panda и UI сюда не входят. Субподряд ТК→ТК не создаётся.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from heapq import heappop, heappush
from typing import Any

from tksim.agents.carrier import CarrierAgent
from tksim.agents.forwarder import ForwarderAgent
from tksim.agents.rules import deadline_seconds
from tksim.bus.local import BusMessage, LocalBus
from tksim.cargo.generator import CargoGenerator
from tksim.cargo.model import Cargo, Claim
from tksim.ledger import LedgerEntry, deal_profit_lines
from tksim.money import rubles
from tksim.rates.provider import RateProvider
from tksim.rates.quote import mean_spread
from tksim.scenario import Company
from tksim.sim.planner import TripPlan
from tksim.sim.types import (
    LIVE_STATES,
    Board,
    Deal,
    Negotiation,
    Offer,
    PriceRaise,
    Rating,
    Summary,
    _money,
    _when,
)
from tksim.world.engine import TruckRuntime, WorldEngine

__all__ = [
    "LIVE_STATES",
    "Board",
    "Deal",
    "Negotiation",
    "Offer",
    "PriceRaise",
    "Rating",
    "Summary",
    "WorldSim",
    "_money",
    "_when",
]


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
        self.stalled: set[str] = set()
        self._engaged: set[str] = set()
        self._agenda: list[tuple[datetime, int, str, str]] = []
        self._agenda_seq = 0
        self._dirty = False
        self._deal_seq = 0
        self._offer_seq = 0
        self.rotation = 0
        self.price_raises: list[PriceRaise] = []
        self.ledger: list[LedgerEntry] = []
        self._ledger_seq = 0
        self._fixed_months: set[tuple[str, int, int]] = set()
        # Месяц, в котором часы уже стоят, списывается сразу — даже без единого рейса.
        self._accrue_fixed_costs()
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
        self.carrier = CarrierAgent(self)
        self.forwarder = ForwarderAgent(self)

    def add_cargo(self, cargo: Cargo) -> None:
        self.cargos[cargo.cargo_id] = cargo
        self._dirty = True

    def run_until(self, horizon: datetime) -> Summary:
        self._run_to(horizon)
        self.engine.audit()
        return self.summary()

    def tick(self, real_seconds: float, on_event: Callable[[], None] | None = None) -> None:
        """Продвинуть мир на реальные секунды с текущим множителем. Пауза время не копит.

        Внутри шага события разбираются по одному, каждое в свой момент, как в ``run_until``:
        итог прогона зависит от seed и сценария, а не от скорости и длины тика.
        ``on_event`` вызывается после каждого события — журналу нужно время события, а не конца тика.
        """
        self._run_to(self.engine.clock.after_real(real_seconds), on_event)

    def step(self) -> bool:
        """До следующего события симуляции: генератор, повестка агентов, движок."""
        nxt = self._next_time()
        if nxt is None:
            return False
        self._process(nxt)
        self.engine.flush()
        return True

    def _run_to(self, horizon: datetime, on_event: Callable[[], None] | None = None) -> None:
        """Агенты решают только в моменты событий; между ними часы идут без решений."""
        steps = 0
        while True:
            nxt = self._next_time()
            if nxt is None or nxt > horizon:
                break
            steps += 1
            if steps > 200_000:
                raise RuntimeError("simulation did not reach the horizon")
            self._process(nxt)
            if on_event is not None:
                on_event()
        if horizon > self.engine.clock.now:
            self.engine.advance_to(horizon)
            self._accrue_fixed_costs()
            self._refresh()
        self.engine.flush()

    def _process(self, moment: datetime) -> None:
        self._dirty = False
        if moment > self.engine.clock.now:
            self.engine.advance_to(moment)
        self._accrue_fixed_costs()
        self._refresh()
        self._fire_agenda()
        self._settle()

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
        if self._dirty:
            return now
        times = [item for item in (self.generator.next_at(), self.engine.next_event_at(), self._next_price_at()) if item]
        if self._agenda:
            times.append(self._agenda[0][0])
        for negotiation in self.negotiations.values():
            for moment in (negotiation.collect_until, negotiation.next_round_at, negotiation.deal_wait_until):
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
                step = self._ladder_step_seconds()
                steps = int((now - cargo.created_at).total_seconds() // step) + 1
                hourly = cargo.created_at + timedelta(seconds=steps * step)
                mark = min(mark, hourly)
            if mark <= now:
                continue
            soon = mark if soon is None else min(soon, mark)
        return soon

    def _fire_agenda(self) -> None:
        now = self.engine.clock.now
        while self._agenda and self._agenda[0][0] <= now:
            _at, _seq, kind, key = heappop(self._agenda)
            if kind == "collect":
                self._close_board(key)
            elif kind == "stall":
                offer = self.offers.get(key)
                if offer is not None:
                    self._resolve_stalls(offer.carrier_id)

    def _deadline(self, sim_minutes: int, real_floor_seconds: int) -> int:
        return deadline_seconds(
            sim_minutes,
            bus_mode=self.engine.bus_mode,
            accel=self.engine.clock.accel,
            real_floor_seconds=real_floor_seconds,
        )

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
                hours = int((now - cargo.created_at).total_seconds() // self._ladder_step_seconds())
                self._record_price_steps(cargo, hours)
                cargo.price_rub = cargo.ladder.price_after(hours)
            plan = self.plans.get(cargo.cargo_id)
            if plan is not None:
                if now >= plan.unload_end:
                    self._deliver(cargo, plan)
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
                self._release_others(cargo.cargo_id, keep=None)

    def _ladder_step_seconds(self) -> int:
        return self.engine.scenario.cargo.ladder_step_hours * 3600

    def _record_price_steps(self, cargo: Cargo, hours: int) -> None:
        """Каждый шаг лестницы, где ставка реально выросла, — отдельное событие журнала."""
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
        step_hours = self.engine.scenario.cargo.ladder_step_hours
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
                    sim_at=cargo.created_at + timedelta(hours=hour * step_hours),
                )
            )

    def _city_name(self, code: str) -> str:
        try:
            return self.engine.scenario.city(code).name
        except KeyError:
            return code

    def _route(self, origin: str, dest: str) -> str:
        return f"{self._city_name(origin)} → {self._city_name(dest)}"

    def _post_message(
        self,
        *,
        conversation_id: str,
        sender: str,
        recipient: str,
        text: str,
        envelope: dict[str, Any],
    ) -> BusMessage:
        message = self.bus.send(
            conversation_id=conversation_id,
            sender=sender,
            recipient=recipient,
            text=text,
            envelope=envelope,
        )
        if message.sim_at is None:
            message.sim_at = self.engine.clock.now
        return message

    def _conversation_open(self, conversation_id: str | None) -> bool:
        if conversation_id is None:
            return False
        conversation = self.bus.conversations.get(conversation_id)
        return conversation is not None and conversation.open

    # Имена, которые зовут тесты. Тело решения — у агента; подмена sim._targets и sim._best_plan доходит до рассылки.

    def _own_and_shared(self) -> bool:
        return self.carrier._own_and_shared()

    def _forwarders(self) -> bool:
        return self.forwarder._forwarders()

    def _ack_forwarders(self) -> None:
        return self.forwarder._ack_forwarders()

    def _forwarder_inbox(self, forwarder_id: str) -> bool:
        return self.forwarder._forwarder_inbox(forwarder_id)

    def _carriers(self) -> bool:
        return self.carrier._carriers()

    def _read_inbox(self, carrier_id: str) -> bool:
        return self.carrier._read_inbox(carrier_id)

    def _on_offer(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        return self.carrier._on_offer(carrier_id, envelope, conversation_id)

    def _close_board(self, carrier_id: str) -> None:
        return self.carrier._close_board(carrier_id)

    def _decide(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        *,
        avoid: frozenset[str] | set[str] = frozenset(),
    ) -> tuple[str | None, TripPlan | None]:
        return self.carrier._decide(carrier_id, cargo, rate, avoid=avoid)

    def _rate_plans(
        self, carrier_id: str, cargo: Cargo, rate: float, cost: float, plans: list[TripPlan]
    ) -> list[TripPlan]:
        return self.carrier._rate_plans(carrier_id, cargo, rate, cost, plans)

    def _min_rate(self, carrier_id: str, cargo: Cargo) -> int | None:
        return self.carrier._min_rate(carrier_id, cargo)

    def _ready(self, offer: Offer, plan: TripPlan) -> bool:
        return self.carrier._ready(offer, plan)

    def _decline(self, offer: Offer, reason: str) -> None:
        return self.carrier._decline(offer, reason)

    def _on_propose(self, carrier_id: str, envelope: dict[str, Any]) -> bool:
        return self.carrier._on_propose(carrier_id, envelope)

    def _answer_proposal(self, offer: Offer, *, patient: bool) -> bool:
        return self.carrier._answer_proposal(offer, patient=patient)

    def _rival(self, offer: Offer, truck_id: str, profit: float, *, patient: bool) -> Offer | None:
        return self.carrier._rival(offer, truck_id, profit, patient=patient)

    def _resolve_stalls(self, carrier_id: str) -> bool:
        return self.carrier._resolve_stalls(carrier_id)

    def _stop_stall(self, offer: Offer) -> None:
        return self.carrier._stop_stall(offer)

    def _refusal(self, offer: Offer, cargo: Cargo) -> str:
        return self.carrier._refusal(offer, cargo)

    def _taken_since_ready(self, offer: Offer) -> bool:
        return self.carrier._taken_since_ready(offer)

    def _confirm_carriage(self, offer: Offer, plan: TripPlan) -> None:
        return self.carrier._confirm_carriage(offer, plan)

    def _on_release(self, carrier_id: str, envelope: dict[str, Any]) -> bool:
        return self.carrier._on_release(carrier_id, envelope)

    def _on_deal_confirm(self, forwarder_id: str, envelope: dict[str, Any]) -> bool:
        return self.forwarder._on_deal_confirm(forwarder_id, envelope)

    def _release_others(self, cargo_id: str, *, keep: str | None) -> None:
        return self.forwarder._release_others(cargo_id, keep=keep)

    def _promised_trucks(self, carrier_id: str) -> set[str]:
        return self.carrier._promised_trucks(carrier_id)

    def _open_negotiation(self, forwarder_id: str, cargo: Cargo) -> Negotiation:
        return self.forwarder._open_negotiation(forwarder_id, cargo)

    def _advance_negotiation(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        return self.forwarder._advance_negotiation(forwarder_id, cargo, negotiation)

    def _send_counters(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        return self.forwarder._send_counters(forwarder_id, cargo, negotiation)

    def _counters(self, cargo: Cargo, negotiation: Negotiation) -> dict[str, int]:
        return self.forwarder._counters(cargo, negotiation)

    def _send_round(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        return self.forwarder._send_round(forwarder_id, cargo, negotiation)

    def _send_offer(self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation, rate: float) -> None:
        return self.forwarder._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate)

    def _previous_offer(self, conversation_id: str) -> dict[str, Any] | None:
        return self.forwarder._previous_offer(conversation_id)

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict[str, Any]) -> str:
        return self.forwarder._offer_text(conversation_id, cargo, envelope)

    def _deal_rank(self, offer: Offer) -> tuple[datetime, float, float, str]:
        return self.forwarder._deal_rank(offer)

    def _next_ready(self, negotiation: Negotiation) -> Offer | None:
        return self.forwarder._next_ready(negotiation)

    def _propose_deal(self, forwarder_id: str, negotiation: Negotiation, offer: Offer) -> None:
        return self.forwarder._propose_deal(forwarder_id, negotiation, offer)

    def _send_release(self, offer: Offer) -> None:
        return self.forwarder._send_release(offer)

    def _post_forwarder(self, offer: Offer, kind: str, fields: dict[str, Any], text: str) -> None:
        return self.forwarder._post_forwarder(offer, kind, fields, text)

    def _reply(self, offer: Offer, kind: str, fields: dict[str, Any], *, text: str | None = None) -> None:
        return self.carrier._reply(offer, kind, fields, text=text)

    def _targets(self, forwarder_id: str, cargo: Cargo) -> list[str]:
        return self.forwarder._targets(forwarder_id, cargo)

    def _ranked_plans(self, carrier_id: str, cargo: Cargo) -> list[TripPlan]:
        return self.carrier._ranked_plans(carrier_id, cargo)

    def _best_plan(self, carrier_id: str, cargo: Cargo, *, external: bool) -> TripPlan | None:
        return self.carrier._best_plan(carrier_id, cargo, external=external)

    def _blocks_own(self, carrier_id: str, plan: TripPlan) -> bool:
        return self.carrier._blocks_own(carrier_id, plan)

    def _own_waiting(self, carrier_id: str) -> list[Cargo]:
        return self.carrier._own_waiting(carrier_id)

    def _upsert_claim(self, cargo: Cargo, company_id: str, ready_at: datetime, truck_id: str) -> Claim:
        return self.carrier._upsert_claim(cargo, company_id, ready_at, truck_id)

    def _commit(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
    ) -> bool:
        return self._try_commit(plan, kind=kind, customer=customer, rate=rate, offer_id=offer_id) is None

    def _try_commit(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
    ) -> str | None:
        """Бронирует машину в движке и создаёт сделку; возвращает None при успехе либо причину отказа."""
        if kind == "subcontract" or self.engine.scenario.flags.subcontract:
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
        self._recognize_profit(cargo)

    def _recognize_profit(self, cargo: Cargo) -> None:
        deal = self.deals.get(cargo.cargo_id)
        if deal is None:
            return
        if any(entry.cargo_id == cargo.cargo_id and entry.recognized for entry in self.ledger):
            return
        lines = deal_profit_lines(
            kind=deal.kind,
            customer_id=deal.customer_id,
            carrier_id=deal.carrier_id,
            customer_price_rub=deal.customer_price_rub,
            carrier_rate_rub=deal.carrier_rate_rub,
            run_cost_rub=self._run_cost(cargo, deal.carrier_id),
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
            for line in deal_profit_lines(
                kind=deal.kind,
                customer_id=deal.customer_id,
                carrier_id=deal.carrier_id,
                customer_price_rub=deal.customer_price_rub,
                carrier_rate_rub=deal.carrier_rate_rub,
                run_cost_rub=self._run_cost(cargo, deal.carrier_id),
            ):
                if line.company_id == company_id:
                    total += line.profit_rub
        return total

    def earned_profit(self, company_id: str) -> int:
        self._accrue_fixed_costs()
        return sum(entry.profit_rub for entry in self.ledger if entry.company_id == company_id and entry.recognized)

    def _accrue_fixed_costs(self) -> None:
        """Списать фиксированные расходы за каждый календарный месяц МСК от старта до сейчас.

        Сумма месяца целиком, без пропорции по дням. Нулевая сумма проводок не пишет.
        Повторный вызов тот же месяц не дублирует.
        """
        start = self.engine.clock.start
        now = self.engine.clock.now
        if now < start:
            now = start
        for year, month in _calendar_months(start, now):
            for company in self.engine.scenario.companies:
                amount = company.fixed_cost_rub_per_month
                key = (company.company_id, year, month)
                if amount <= 0 or key in self._fixed_months:
                    continue
                self._fixed_months.add(key)
                stamp = f"{year:04d}-{month:02d}"
                when = start if (year, month) == (start.year, start.month) else _month_start(start, year, month)
                self._ledger_seq += 1
                entry = LedgerEntry(
                    entry_id=f"L-{self._ledger_seq:04d}",
                    company_id=company.company_id,
                    deal_id=f"M-{stamp}",
                    cargo_id=f"fixed:{stamp}",
                    role="fixed",
                    revenue_rub=0,
                    cost_rub=amount,
                    profit_rub=-amount,
                    cost_kind="fixed_month",
                    recognized=True,
                    sim_at=when,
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
                    sim_at=when,
                )

    def deal_money(self, cargo_id: str) -> list[dict[str, Any]]:
        deal = self.deals.get(cargo_id)
        cargo = self.cargos.get(cargo_id)
        if deal is None or cargo is None:
            return []
        if cargo.state == "expired":
            return []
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
                run_cost_rub=self._run_cost(cargo, deal.carrier_id),
            )
        ]

    def _run_cost(self, cargo: Cargo, carrier_id: str) -> int:
        cost = self._cost(cargo, carrier_id)
        return 0 if cost is None else cost

    def _cost(self, cargo: Cargo, carrier_id: str) -> int | None:
        """Себестоимость рейса: ₽/км той ТК, которая везёт, × километры плеча сценария.

        Средняя ATI и коэффициент к ней не участвуют. У экспедитора ₽/км нет.
        """
        rate = self._company(carrier_id).cost_rub_per_km
        if rate is None:
            return None
        km = self.engine.scenario.lane(cargo.origin, cargo.dest).km
        return rubles(rate * km)

    def _visible(self, company_id: str) -> list[Cargo]:
        return [cargo for cargo in self.cargos.values() if company_id in cargo.visibility]

    def _carrier_can_see(self, cargo: Cargo) -> bool:
        carriers = {company.company_id for company in self._carriers_companies()}
        return any(company_id in carriers for company_id in cargo.visibility)

    def _carriers_companies(self) -> list[Company]:
        return [company for company in self.engine.scenario.companies if company.kind == "carrier"]

    def _company(self, company_id: str) -> Company:
        return next(company for company in self.engine.scenario.companies if company.company_id == company_id)

    def _company_trucks(self, company_id: str) -> list[TruckRuntime]:
        return [truck for truck in self.engine.trucks.values() if truck.company_id == company_id]

    def _score(self, carrier_id: str) -> float:
        """Доля грузов с «Готов» среди грузов, по которым ТК спрашивали, плюс 1, если ТК уже довозила груз."""
        rating = self.ratings[carrier_id]
        if rating.requests == 0 and rating.deliveries == 0:
            return 0.0
        accepted = rating.accepted / rating.requests if rating.requests else 0.0
        delivered = 1.0 if rating.deliveries else 0.0
        return accepted + delivered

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


def _calendar_months(start: datetime, end: datetime) -> list[tuple[int, int]]:
    year, month = start.year, start.month
    last = (end.year, end.month)
    months: list[tuple[int, int]] = []
    while (year, month) <= last:
        months.append((year, month))
        if month == 12:
            year, month = year + 1, 1
        else:
            month += 1
    return months


def _month_start(start: datetime, year: int, month: int) -> datetime:
    return start.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)
