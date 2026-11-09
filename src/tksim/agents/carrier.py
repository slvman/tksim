"""ТК: свой парк, ответы на опрос, пауза и отказ.

Сообщения этого агента уходят только с отправителем ТК. Цену своего груза и общего
лота агент читает с груза: отдельного конверта на них нет.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from tksim.agents.rules import (
    INSTANT_MARGIN_EXTRA,
    away_tail,
    carrier_margin,
    collection_minutes,
    direction_margin,
    leg_covers_cost,
    minimum_combined_rate,
    minimum_rate,
    passes_margin,
    round_pair_allowed,
)
from tksim.bus.envelope import parse, render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo, Claim, claim_winner
from tksim.sim.planner import TripPlan, idle_since, plan_trip
from tksim.sim.types import LIVE_STATES, Board, Booking, Offer, _reply_text
from tksim.world.engine import Binding, TruckRuntime

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim


@dataclass(frozen=True, slots=True)
class RememberedOffer:
    """Груз, который экспедитор уже предлагал этой ТК, и ставка того предложения."""

    cargo_id: str
    forwarder_id: str
    offer_id: str
    rate_rub: float
    conversation_id: str | None
    epoch: int


@dataclass(frozen=True, slots=True)
class _RoundInquiry:
    round_id: str
    carrier_id: str
    new_cargo_id: str
    new_rate: float
    kind: str
    customer: str
    offer_id: str | None
    memory_cargo_id: str
    memory_offer_id: str
    memory_forwarder_id: str
    truck_id: str
    memory_first: bool


@dataclass(frozen=True, slots=True)
class _OwnRound:
    """Круг оферты со своим ещё не взятым грузом. Ставку этого груза ТК знает сама."""

    own_cargo_id: str
    own_rate: float
    truck_id: str
    own_first: bool
    first: TripPlan
    second: TripPlan


class CarrierAgent:
    """Решения перевозчика. Публикует: quote, ready, decline, propose_deal, deal_confirm, round_ask."""

    def __init__(self, world: WorldSim) -> None:
        self.world = world
        self.memory: dict[str, dict[str, RememberedOffer]] = {}
        self._pending: dict[str, _RoundInquiry] = {}
        # Ответ «груз в силе» по номеру запроса: (подтверждён, ставка). Пока запрос и ставка те же, второй круг не нужен.
        self._answered: dict[tuple[str, str], tuple[bool, float]] = {}
        self._solo_only: set[tuple[str, str]] = set()
        self._memory_epoch: dict[str, int] = {}
        # Груз уже сверен с памятью до этого номера и с этой ставкой. Повторный тик его не пересчитывает:
        # новое предложение экспедитора или новая цена запускают проверку снова.
        self._pair_scanned: dict[tuple[str, str], tuple[int, float, datetime]] = {}
        self._pair_context: dict[str, tuple[object, ...]] = {}

    def _own_and_shared(self) -> bool:
        changed = False
        for company in self.world._carriers_companies():
            for cargo in self.world._visible(company.company_id):
                if cargo.shared or cargo.owner_company_id != company.company_id:
                    continue
                if cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
                    continue
                if self._pair_waiting(company.company_id, cargo.cargo_id):
                    continue
                if self._ask_memory_pair(
                    company.company_id,
                    cargo,
                    None if cargo.price_rub is None else float(cargo.price_rub),
                    kind="own_fleet",
                    customer=company.company_id,
                    offer_id=None,
                ):
                    changed = True
                    continue
                plan = self.world._best_plan(company.company_id, cargo, external=False)
                if plan is None:
                    continue
                if self.book_plan(
                    plan,
                    kind="own_fleet",
                    customer=company.company_id,
                    rate=None,
                    offer_id=None,
                    negotiate=False,
                ) is not None:
                    continue
                changed = True
        proposals: dict[str, list[tuple[Claim, TripPlan]]] = {}
        for company in self.world._carriers_companies():
            for cargo in self.world._visible(company.company_id):
                if not cargo.shared or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
                    continue
                if self._pair_waiting(company.company_id, cargo.cargo_id):
                    continue
                if self._ask_memory_pair(
                    company.company_id,
                    cargo,
                    None if cargo.price_rub is None else float(cargo.price_rub),
                    kind="own_fleet",
                    customer=company.company_id,
                    offer_id=None,
                ):
                    changed = True
                    continue
                plan = self.world._best_plan(company.company_id, cargo, external=False)
                if plan is None:
                    continue
                claim = self._upsert_claim(cargo, company.company_id, plan.load_start, plan.truck_id)
                proposals.setdefault(cargo.cargo_id, []).append((claim, plan))
        for cargo_id, rows in proposals.items():
            cargo = self.world.cargos[cargo_id]
            # Заявка из прошлого тика без плана сейчас (машину заняли) розыгрыш не выигрывает.
            winner = claim_winner([claim for claim, _plan in rows])
            if winner is None:
                continue
            plan = next(plan for claim, plan in rows if claim.company_id == winner.company_id)
            if cargo.cargo_id not in self.world.deals and self.book_plan(
                plan,
                kind="own_fleet",
                customer=winner.company_id,
                rate=None,
                offer_id=None,
                negotiate=False,
            ) is None:
                changed = True
        return changed

    def book_plan(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
        negotiate: bool,
    ) -> str | None:
        """Повторно проверить цену и обеспечить бронью оба зависимых плеча."""
        cargo = self.world.cargos[plan.cargo_id]
        truck = self.world.engine.trucks[plan.truck_id]
        carrier_id = truck.company_id
        price = cargo.price_rub if kind == "own_fleet" else rate
        if price is not None and not self._rate_plans(carrier_id, cargo, price, [plan], negotiate=negotiate):
            return "low_rate"
        partner_id = self.dependent_pair_cargo(carrier_id, cargo, price, plan, negotiate=negotiate)
        booking = Booking(plan, kind, customer, rate, offer_id, partner_id)
        if partner_id is None or partner_id in self.world.deals:
            return self.world._try_commit(
                plan, kind=kind, customer=customer, rate=rate,
                offer_id=offer_id, pair_cargo_id=partner_id,
            )
        partner = self.world.cargos[partner_id]
        if partner.shared or partner.owner_company_id != carrier_id:
            return "low_rate"
        second = self._second_plan(truck, plan, partner)
        if second is None:
            return "late"
        return self.world._try_commit_many([
            booking, Booking(second, "own_fleet", carrier_id, None, None, cargo.cargo_id),
        ])

    def _carriers(self) -> bool:
        changed = False
        for company in self.world._carriers_companies():
            changed |= self._read_inbox(company.company_id)
            changed |= self._resolve_stalls(company.company_id)
        return changed

    def _read_inbox(self, carrier_id: str) -> bool:
        changed = False
        for message in list(self.world.bus.pending(carrier_id)):
            if message.message_id in self.world.seen:
                self.world.bus.ack(message.message_id)
                continue
            self.world.seen.add(message.message_id)
            envelope = message.envelope if message.envelope is not None else parse(message.text)
            if envelope is None or envelope.get("run") != self.world.engine.run_id:
                self.world.bus.ack(message.message_id)
                continue
            kind = envelope.get("type")
            if kind == "ask_price":
                changed |= self._on_ask_price(carrier_id, envelope, message.conversation_id)
            elif kind == "offer":
                changed |= self._on_offer(carrier_id, envelope, message.conversation_id)
            elif kind == "round_answer":
                changed |= self._on_round_answer(carrier_id, envelope)
            elif kind == "propose_deal":
                changed |= self._on_propose(carrier_id, envelope)
            elif kind == "release":
                changed |= self._on_release(carrier_id, envelope)
            self.world.bus.ack(message.message_id)
        return changed

    def _on_ask_price(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        """Запрос цены без ставки экспедитора: ТК называет свой минимум или отказывает без ставки."""
        offer_id = str(envelope["offer_id"])
        if offer_id in self.world.offers:
            return False
        cargo = self.world.cargos.get(str(envelope["cargo_id"]))
        if cargo is None or cargo.state not in {"new", "searching"}:
            return False
        offer = Offer(
            offer_id=offer_id,
            cargo_id=cargo.cargo_id,
            forwarder_id=str(envelope["forwarder_id"]),
            carrier_id=carrier_id,
            round=int(envelope.get("round") or 1),
            rate_rub=0.0,
            state="sent",
            conversation_id=conversation_id,
            ask_price=True,
        )
        self.world.offers[offer_id] = offer
        self.world._offer_epoch += 1
        self.world._rating(offer.forwarder_id, carrier_id).asked.add(cargo.cargo_id)
        reason, _plan = self._decide(carrier_id, cargo, float("inf"), avoid=self._promised_trucks(carrier_id))
        if reason is not None and reason != "low_rate":
            self._decline(offer, reason)
            return True
        detail = self._min_rate_detail(carrier_id, cargo)
        if detail is None:
            self._decline(offer, "low_rate")
            return True
        offer.counter_rate_rub = int(detail["rate_rub"])
        offer.state = "quoted"
        self.world._offer_epoch += 1
        self._reply(offer, "quote", detail)
        return True

    def _on_offer(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        offer_id = str(envelope["offer_id"])
        if offer_id in self.world.offers:
            return False
        cargo = self.world.cargos.get(str(envelope["cargo_id"]))
        if cargo is None:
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
        self.world.offers[offer_id] = offer
        self.world._offer_epoch += 1
        self.world._rating(offer.forwarder_id, carrier_id).asked.add(cargo.cargo_id)
        self._remember(offer)
        if cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            self._decline(offer, "no_truck")
            return True
        if self._ask_memory_pair(
            carrier_id,
            cargo,
            rate,
            kind="carriage",
            customer=offer.forwarder_id,
            offer_id=offer.offer_id,
        ):
            return True
        if self._accept_own_round(offer):
            return True
        return self._finish_single(offer)

    def _finish_single(self, offer: Offer) -> bool:
        """Обычный путь одного рейса: мгновенное «Готов», окно вариантов или отказ."""
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            return False
        if offer.state != "sent":
            return False
        carrier_id = offer.carrier_id
        rate = offer.rate_rub
        reason, plan = self._decide(carrier_id, cargo, rate, avoid=self._promised_trucks(carrier_id))
        if plan is None:
            self._decline(offer, reason or "no_truck")
            return True
        policy = self.world._company(carrier_id).policy
        cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        truck = self.world.engine.trucks[plan.truck_id]
        margin = self._negotiated_margin(carrier_id, cargo, truck)
        if cost is not None and passes_margin(rate, cost, margin + INSTANT_MARGIN_EXTRA):
            return self._ready(offer, plan)
        now = self.world.engine.clock.now
        board = self.world.boards.get(carrier_id)
        if board is None or board.until < now:
            minutes = collection_minutes(
                stream_rng(self.world.seed, f"collect:{carrier_id}:{offer.offer_id}").random(),
                policy.carrier_offer_window_min,
                policy.carrier_offer_window_max,
            )
            board = Board(until=self.world._later(now, minutes * 60))
            self.world.boards[carrier_id] = board
            self.world._schedule(board.until, "collect", carrier_id)
        board.offer_ids.append(offer.offer_id)
        return True

    def _accept_own_round(self, offer: Offer) -> bool:
        """Свой груз уже есть: ставка оферты решается как круг в этом же ответе.

        Соло ниже себестоимости по-прежнему отказ. Круг, который сходится, закрывается
        сразу. Цену своего груза ТК знает, ставка экспедитора только что названа,
        поэтому «ещё в силе?» в этом тике не спрашивается. Опоздание и отсутствие
        машины этим путём не обходятся. Новый свой груз в другом тике по-прежнему
        переспрашивает запомненное предложение.
        """
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None:
            return False
        reason, plan = self._decide(
            offer.carrier_id, cargo, offer.rate_rub, avoid=self._promised_trucks(offer.carrier_id)
        )
        if plan is not None or reason != "low_rate":
            return False
        found = self._best_own_round(offer.carrier_id, cargo, offer.rate_rub)
        if found is None:
            return False
        return self._close_own_round(offer, found)

    def _best_own_round(self, carrier_id: str, cargo: Cargo, rate: float) -> _OwnRound | None:
        """Лучший круг оферты со своим грузом. Порядок плеч тот же, что у пары по памяти.

        Исходящее может быть ниже себестоимости, обратное — нет. Общая маржа строго
        выше порога компании. Новой ставки ₽/км нет: цены плеч уже названы.
        """
        loaded_new = self.world._cost(cargo, carrier_id)
        if loaded_new is None:
            return None
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        best_key: tuple[object, ...] | None = None
        best: _OwnRound | None = None
        for partner, partner_rate in self._open_pair_rates(carrier_id, cargo):
            loaded_partner = self.world._cost(partner, carrier_id)
            if loaded_partner is None:
                continue
            if not self._either_order_allowed(
                rate, loaded_new, partner_rate, loaded_partner, threshold=threshold
            ):
                continue
            for truck in self.world._company_trucks(carrier_id):
                for own_first in (False, True):
                    if not self._money_clears(
                        carrier_id,
                        truck,
                        cargo,
                        rate,
                        partner,
                        partner_rate,
                        memory_first=own_first,
                        loaded_new=loaded_new,
                        loaded_partner=loaded_partner,
                        threshold=threshold,
                    ):
                        continue
                    planned = self._plan_memory_pair(
                        carrier_id,
                        cargo,
                        rate,
                        partner,
                        partner_rate,
                        truck_id=truck.truck_id,
                        memory_first=own_first,
                    )
                    if planned is None:
                        continue
                    first, second = planned
                    key = (
                        first.deadhead_km,
                        second.deadhead_km,
                        idle_since(self.world.engine, truck),
                        truck.truck_id,
                        partner.cargo_id,
                        own_first,
                    )
                    if best_key is not None and key >= best_key:
                        continue
                    best_key = key
                    best = _OwnRound(
                        own_cargo_id=partner.cargo_id,
                        own_rate=partner_rate,
                        truck_id=truck.truck_id,
                        own_first=own_first,
                        first=first,
                        second=second,
                    )
        return best

    def _close_own_round(self, offer: Offer, found: _OwnRound) -> bool:
        """Принять оферту как плечо круга со своим грузом. False — диалог не открыт, решает один рейс."""
        cargo = self.world.cargos.get(offer.cargo_id)
        own = self.world.cargos.get(found.own_cargo_id)
        if cargo is None or own is None:
            return False
        if found.own_first:
            first_cargo, first_plan = own, found.first
            second_cargo, second_plan = cargo, found.second
        else:
            first_cargo, first_plan = cargo, found.first
            second_cargo, second_plan = own, found.second
        offer_plan = first_plan if first_cargo.cargo_id == offer.cargo_id else second_plan
        self._voice_pair_leg(offer, offer_plan)
        if self._proposal_count(offer) == 0:
            return False
        carrier_id = offer.carrier_id

        def booking(leg: Cargo, plan: TripPlan, pair_id: str) -> Booking:
            if leg.cargo_id == offer.cargo_id:
                return Booking(
                    plan, "carriage", offer.forwarder_id, offer.rate_rub, offer.offer_id, pair_id
                )
            return Booking(plan, "own_fleet", carrier_id, None, None, pair_id)

        if self.world._try_commit_many([
            booking(first_cargo, first_plan, second_cargo.cargo_id),
            booking(second_cargo, second_plan, first_cargo.cargo_id),
        ]) is not None:
            return True
        self.world._link_pair(first_cargo.cargo_id, second_cargo.cargo_id)
        self.world.forwarder.announce_closed(offer, offer_plan)
        return True

    def _own_first_counter(self, carrier_id: str, cargo: Cargo, loaded: int) -> dict[str, Any] | None:
        """Минимум оферты, когда свой груз идёт первым, а оферта — обратным плечом.

        Обратное покрывает свою себестоимость. Это не новая ₽/км: порог пары от уже
        названных цен и прежней себестоимости плеч.
        """
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        best: dict[str, Any] | None = None
        for partner, partner_rate in self._open_pair_rates(carrier_id, cargo):
            for truck in self.world._company_trucks(carrier_id):
                first = plan_trip(self.world.engine, truck, partner)
                if first is None or self._blocks_pair(carrier_id, first, {cargo.cargo_id, partner.cargo_id}):
                    continue
                second = self._second_plan(truck, first, cargo)
                if second is None:
                    continue
                own_cost = self.world._trip_cost(partner, carrier_id, first.deadhead_km)
                offer_cost = self.world._trip_cost(cargo, carrier_id, second.deadhead_km)
                empty = self.world._empty_cost(carrier_id, second.deadhead_km)
                if own_cost is None or offer_cost is None or empty is None:
                    continue
                combined = minimum_combined_rate(
                    partner_rate, float(offer_cost), float(own_cost), threshold_pct=threshold
                )
                if not leg_covers_cost(float(combined), float(offer_cost)):
                    combined = minimum_rate(float(offer_cost), 0)
                if not round_pair_allowed(
                    partner_rate, float(combined), float(own_cost), float(offer_cost), threshold_pct=threshold
                ):
                    continue
                if best is not None and int(combined) >= int(best["rate_rub"]):
                    continue
                margin = self._negotiated_margin(carrier_id, cargo, truck)
                best = {
                    "rate_rub": int(combined),
                    "min_rate_rub": int(combined),
                    "truck_id": truck.truck_id,
                    "loaded_cost_rub": int(loaded),
                    "empty_km": int(second.deadhead_km),
                    "empty_cost_rub": int(empty),
                    "margin_pct": float(margin),
                    "margin_rub": int(combined) - int(offer_cost),
                    "via_round": True,
                }
        return best

    def _close_board(self, carrier_id: str) -> None:
        """По каждому грузу ТК оставляет самый дорогой опрос и отвечает «Готов» по всем, где есть машина.

        Брони нет: машины-кандидаты по возможности разные, но одна машина может быть названа
        в нескольких диалогах — кто первым предложит сделку, тот и получит её.
        """
        board = self.world.boards.pop(carrier_id, None)
        if board is None:
            return
        best: dict[str, Offer] = {}
        for offer_id in board.offer_ids:
            offer = self.world.offers.get(offer_id)
            if offer is None or offer.state != "sent":
                continue
            cargo = self.world.cargos.get(offer.cargo_id)
            if cargo is None or cargo.state not in {"new", "searching"}:
                self._decline(offer, "no_truck")
                continue
            current = best.get(offer.cargo_id)
            if current is None or (offer.rate_rub, offer.offer_id) > (current.rate_rub, current.offer_id):
                if current is not None:
                    self._decline(current, "no_truck")
                best[offer.cargo_id] = offer
            else:
                self._decline(offer, "no_truck")
        for offer in sorted(best.values(), key=lambda item: (-item.rate_rub, item.offer_id)):
            cargo = self.world.cargos[offer.cargo_id]
            reason, plan = self._decide(carrier_id, cargo, offer.rate_rub, avoid=self._promised_trucks(carrier_id))
            if plan is None:
                self._decline(offer, reason or "no_truck")
                continue
            self._ready(offer, plan)

    def _decide(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        *,
        avoid: frozenset[str] | set[str] = frozenset(),
    ) -> tuple[str | None, TripPlan | None]:
        """Причина отказа либо план; машины из ``avoid`` (уже названы в других диалогах) берутся в последнюю очередь."""
        if self.world._cost(cargo, carrier_id) is None:
            return ("low_rate", None)
        plans = self._ranked_plans(carrier_id, cargo)
        if not plans:
            if not self.world._company_trucks(carrier_id):
                return ("no_truck", None)
            return ("late", None)
        plans = [plan for plan in plans if not self._blocks_own(carrier_id, plan)]
        if not plans:
            return ("no_truck", None)
        free = self._rate_plans(carrier_id, cargo, rate, plans, negotiate=True)
        if not free:
            return ("low_rate", None)
        for plan in free:
            if plan.truck_id not in avoid:
                return (None, plan)
        return (None, free[0])

    def _truck_margin(self, carrier_id: str, cargo: Cargo, truck: TruckRuntime) -> float:
        """Маржа этой машины на этом грузе: направление, простой, цепочка рейсов не домой."""
        company = self.world._company(carrier_id)
        tuning = company.tuning
        now = self.world.engine.clock.now
        since = idle_since(self.world.engine, truck)
        hours = self.world._elapsed(since, now) / 3600
        ordered = sorted(truck.bindings, key=lambda binding: (binding.end, binding.cargo_id))
        away = away_tail([binding.dest for binding in ordered], company.home_city)
        return carrier_margin(
            direction=direction_margin(
                cargo.origin, cargo.dest, company.home_city, home_margin=tuning.home_direction_margin
            ),
            idle_hours=hours,
            away_trips=away,
            idle_discount=tuning.idle_margin_discount,
            chain_surcharge=tuning.chain_surcharge,
        )

    def _negotiated_margin(self, carrier_id: str, cargo: Cargo, truck: TruckRuntime) -> float:
        """Маржа чужого запроса: маржа машины минус шаг уступки. Шаг не зажимается."""
        return self._truck_margin(carrier_id, cargo, truck) - self.world._company(carrier_id).tuning.concession_step

    def _rate_plans(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        plans: list[TripPlan],
        *,
        negotiate: bool = False,
    ) -> list[TripPlan]:
        """Планы, у которых ставка проходит маржу машины или пару «в круг» на этой машине.

        Себестоимость у каждого плана своя: гружёное плечо плюс порожний подгон этой машины.
        ``negotiate`` вычитает шаг уступки: так решается чужой запрос. Свой груз и общий лот — нет.
        """
        trucks = self.world.engine.trucks
        accepted: list[TripPlan] = []
        for plan in plans:
            cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
            if cost is None:
                accepted.append(plan)
                continue
            truck = trucks[plan.truck_id]
            margin = self._truck_margin(carrier_id, cargo, truck)
            if negotiate:
                margin -= self.world._company(carrier_id).tuning.concession_step
            if passes_margin(rate, cost, margin):
                accepted.append(plan)
                continue
            if self._round_pair(carrier_id, cargo, rate, truck, plan):
                accepted.append(plan)
        return accepted

    def _min_rate(self, carrier_id: str, cargo: Cargo) -> int | None:
        """Минимальная целая ставка по машинам, которые успевают и не удержаны под свой груз."""
        detail = self._min_rate_detail(carrier_id, cargo)
        return None if detail is None else int(detail["rate_rub"])

    def _min_rate_detail(self, carrier_id: str, cargo: Cargo) -> dict[str, Any] | None:
        """Минимум и разбивка выбранной машины: гружёное, порожний, маржа, круг.

        Учитывается пара «в круг»: ставка не выше той, с которой общая маржа уже выше порога компании.
        Шаг уступки снижает обычный порог, но не порог пары.
        """
        loaded = self.world._cost(cargo, carrier_id)
        if loaded is None:
            return None
        plans = [plan for plan in self._ranked_plans(carrier_id, cargo) if not self._blocks_own(carrier_id, plan)]
        if not plans:
            return None
        trucks = self.world.engine.trucks
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        best: dict[str, Any] | None = None
        for plan in plans:
            empty = self.world._empty_cost(carrier_id, plan.deadhead_km)
            trip = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
            if empty is None or trip is None:
                continue
            truck = trucks[plan.truck_id]
            margin = self._negotiated_margin(carrier_id, cargo, truck)
            ordinary = minimum_rate(trip, margin)
            candidate = ordinary
            via_round = False
            for partner_rate, partner_cost, partner, booked in self._partner_quotes(carrier_id, cargo, plan):
                if not booked and not self._fits_after(truck, plan, partner):
                    continue
                combined = minimum_combined_rate(partner_rate, trip, partner_cost, threshold_pct=threshold)
                # Груз за уже взятым рейсом — обратное плечо: ниже его себестоимости не называем.
                # Исходящее может быть ниже. Это минимум пары, не новая ставка ₽/км.
                if booked and not leg_covers_cost(float(combined), trip):
                    combined = minimum_rate(trip, 0)
                if combined < candidate and self._travel_pair_allowed(
                    float(combined),
                    trip,
                    partner_rate,
                    partner_cost,
                    booked=booked,
                    threshold=threshold,
                ):
                    candidate = combined
                    via_round = True
            detail = {
                "rate_rub": int(candidate),
                "min_rate_rub": int(candidate),
                "truck_id": plan.truck_id,
                "loaded_cost_rub": int(loaded),
                "empty_km": int(plan.deadhead_km),
                "empty_cost_rub": int(empty),
                "margin_pct": float(margin),
                "margin_rub": int(candidate) - int(trip),
                "via_round": via_round,
            }
            if best is None or int(candidate) < int(best["rate_rub"]):
                best = detail
        own_first = self._own_first_counter(carrier_id, cargo, loaded)
        if own_first is not None and (best is None or int(own_first["rate_rub"]) < int(best["rate_rub"])):
            best = own_first
        return best

    def _travel_pair_allowed(
        self,
        new_rate: float,
        new_cost: float,
        partner_rate: float,
        partner_cost: float,
        *,
        booked: bool,
        threshold: float,
    ) -> bool:
        """Порядок — ход машины. Уже взятый рейс исходящий, новый груз — обратный.

        Свободная машина сначала везёт новый груз: он может быть ниже себестоимости.
        """
        if booked:
            return round_pair_allowed(
                partner_rate, new_rate, partner_cost, new_cost, threshold_pct=threshold
            )
        return round_pair_allowed(new_rate, partner_rate, new_cost, partner_cost, threshold_pct=threshold)

    def _either_order_allowed(
        self,
        new_rate: float,
        new_cost: float,
        partner_rate: float,
        partner_cost: float,
        *,
        threshold: float,
    ) -> bool:
        """Грубый отсев до плана: какое плечо первое, ещё неизвестно.

        Порожний подгон только увеличивает себестоимость. Если ни один порядок
        не проходит без него, с ним тоже не пройдёт.
        """
        return self._travel_pair_allowed(
            new_rate, new_cost, partner_rate, partner_cost, booked=False, threshold=threshold
        ) or self._travel_pair_allowed(
            partner_rate, partner_cost, new_rate, new_cost, booked=False, threshold=threshold
        )

    def _round_pair(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        truck: TruckRuntime,
        plan: TripPlan,
    ) -> bool:
        """Ставка ниже порога машины, но пара с другим рейсом этой машины строго выше порога компании.

        Исходящее плечо может быть ниже себестоимости. Обратное — нет: плюсовый рейс
        убыточным следующим плечом не дополняется.
        Сначала деньги, потом план: неуспевающий по марже партнёр не требует расчёта рейса.
        """
        cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        if cost is None:
            return False
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        for partner_rate, partner_cost, partner, booked in self._partner_quotes(carrier_id, cargo, plan):
            if not self._travel_pair_allowed(
                rate, cost, partner_rate, partner_cost, booked=booked, threshold=threshold
            ):
                continue
            if booked or self._fits_after(truck, plan, partner):
                return True
        return False

    def dependent_pair_cargo(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float | None,
        plan: TripPlan,
        *,
        negotiate: bool,
    ) -> str | None:
        """Груз, без которого эта ставка не проходит. None — рейс берётся и сам по себе."""
        if rate is None:
            return None
        cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        if cost is None:
            return None
        truck = self.world.engine.trucks[plan.truck_id]
        margin = (
            self._negotiated_margin(carrier_id, cargo, truck)
            if negotiate
            else self._truck_margin(carrier_id, cargo, truck)
        )
        if passes_margin(rate, cost, margin):
            return None
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        for partner_rate, partner_cost, partner, booked in self._partner_quotes(carrier_id, cargo, plan):
            if not self._travel_pair_allowed(
                rate, cost, partner_rate, partner_cost, booked=booked, threshold=threshold
            ):
                continue
            if booked or self._fits_after(truck, plan, partner):
                return partner.cargo_id
        return None

    def _partner_quotes(self, carrier_id: str, cargo: Cargo, plan: TripPlan) -> list[tuple[float, float, Cargo, bool]]:
        """Пары (ставка, себестоимость, груз, уже взят) рейса сразу перед планом или сразу после.

        Четвёртый элемент True — уже взятый незавершённый рейс: окно проверил планировщик, ещё раз его
        не считаем. Для свободной машины груз ещё не взят, и успевание на погрузку проверяет вызывающий.
        Завершённый рейс в пару не входит. В себестоимость партнёра входит его порожний подгон.
        Запомненное предложение экспедитора сюда не входит: его ТК сначала переспрашивает.
        """
        truck = self.world.engine.trucks[plan.truck_id]
        now = self.world.engine.clock.now
        live = [binding for binding in truck.bindings if binding.end > now]
        if live:
            last = max(live, key=lambda binding: (binding.end, binding.cargo_id))
            if last.cargo_id == cargo.cargo_id:
                return []
            other = self.world.cargos.get(last.cargo_id)
            deal = self.world.deals.get(last.cargo_id)
            if other is None or deal is None or deal.carrier_rate_rub is None:
                return []
            stored = self.world.plans.get(last.cargo_id)
            deadhead = 0 if stored is None else stored.deadhead_km
            other_cost = self.world._trip_cost(other, carrier_id, deadhead)
            if other_cost is None:
                return []
            return [(float(deal.carrier_rate_rub), float(other_cost), other, True)]
        quotes: list[tuple[float, float, Cargo, bool]] = []
        for partner, partner_rate in self._open_pair_rates(carrier_id, cargo):
            deadhead = self.world._empty_km(plan.dest_city, partner.origin)
            partner_cost = self.world._trip_cost(partner, carrier_id, deadhead)
            if partner_cost is None:
                continue
            quotes.append((partner_rate, float(partner_cost), partner, False))
        return quotes

    def _open_pair_rates(self, carrier_id: str, cargo: Cargo) -> list[tuple[Cargo, float]]:
        """Свой груз можно забронировать вместе с первым плечом.

        Предложение экспедитора сюда не подставляется. Оно лежит в памяти и закрывается
        только после ответа, что ставка ещё в силе. Общий лот до победы в розыгрыше
        не гарантирован: его нельзя учитывать в доходности другого рейса.
        """
        rates: list[tuple[Cargo, float]] = []
        for partner in self.world.cargos.values():
            if partner.shared or partner.owner_company_id != carrier_id:
                continue
            if partner.cargo_id == cargo.cargo_id or partner.cargo_id in self.world.deals:
                continue
            if partner.state not in {"new", "searching"}:
                continue
            rate = self._posted_rate(carrier_id, partner)
            if rate is None:
                continue
            rates.append((partner, rate))
        rates.sort(key=lambda item: item[0].cargo_id)
        return rates

    def _posted_rate(self, carrier_id: str, partner: Cargo) -> float | None:
        if partner.price_rub is None:
            return None
        own = partner.owner_company_id == carrier_id and not partner.shared
        shared = partner.shared and carrier_id in partner.visibility
        if own or shared:
            return float(partner.price_rub)
        return None

    def _fits_after(self, truck: TruckRuntime, first: TripPlan, second: Cargo) -> bool:
        """Второй груз успевает в своё окно погрузки, если встать под него сразу после первого рейса."""
        return self._second_plan(truck, first, second) is not None

    def _second_plan(self, truck: TruckRuntime, first: TripPlan, second: Cargo) -> TripPlan | None:
        binding = Binding(
            cargo_id=first.cargo_id,
            origin=first.origin_city,
            dest=first.dest_city,
            start=first.depart_at,
            end=first.unload_end,
        )
        truck.bindings.append(binding)
        try:
            return plan_trip(self.world.engine, truck, second)
        finally:
            truck.bindings.pop()

    def _remember(self, offer: Offer) -> None:
        self._solo_only = {key for key in self._solo_only if key[0] != offer.carrier_id}
        epoch = self._memory_epoch.get(offer.carrier_id, 0) + 1
        self._memory_epoch[offer.carrier_id] = epoch
        self.memory.setdefault(offer.carrier_id, {})[offer.cargo_id] = RememberedOffer(
            cargo_id=offer.cargo_id,
            forwarder_id=offer.forwarder_id,
            offer_id=offer.offer_id,
            rate_rub=float(offer.rate_rub),
            conversation_id=offer.conversation_id,
            epoch=epoch,
        )

    def _pair_waiting(self, carrier_id: str, cargo_id: str) -> bool:
        return any(item.carrier_id == carrier_id and item.new_cargo_id == cargo_id for item in self._pending.values())

    def _invalidate_pair_cache(self, carrier_id: str) -> None:
        scenario = self.world.engine.scenario
        now = self.world.engine.clock.now
        fleet = tuple(
            (truck.truck_id, truck.city, truck.state, tuple(b for b in truck.bindings if b.end > now))
            for truck in self.world._company_trucks(carrier_id)
        )
        context = (
            self.world._company(carrier_id),
            scenario.speed_kmh,
            scenario.cargo.expire_days,
            scenario.policy,
            scenario.day_start,
            scenario.day_end,
            scenario.empty_cost_factor,
            now.date(),
            fleet,
        )
        if self._pair_context.get(carrier_id) == context:
            return
        self._pair_context[carrier_id] = context
        self._pair_scanned = {key: value for key, value in self._pair_scanned.items() if key[0] != carrier_id}
        self._solo_only = {key for key in self._solo_only if key[0] != carrier_id}

    def _ask_memory_pair(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float | None,
        *,
        kind: str,
        customer: str,
        offer_id: str | None,
    ) -> bool:
        """Пара по памяти. True — новое плечо ушло в круг или экспедитору ушёл вопрос.

        Уже подтверждённая ставка повторно не спрашивается: пара закрывается сразу,
        а если пара не собралась, но ставка проходит порог одного рейса — сделка предлагается.
        """
        confirmed = self._best_memory_pair(
            carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id, confirmed_only=True,
        )
        if confirmed is not None:
            stored = self._held_rate(confirmed.carrier_id, confirmed.memory_offer_id)
            if stored is not None and self._close_answered_pair(confirmed, stored) != "miss":
                return True
        self._propose_confirmed_solos(carrier_id, except_cargo=cargo.cargo_id)
        inquiry = self._best_memory_pair(carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id)
        if inquiry is None or not self._send_round_ask(inquiry):
            return False
        self._pending[inquiry.round_id] = inquiry
        return True

    def _best_memory_pair(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float | None,
        *,
        kind: str,
        customer: str,
        offer_id: str | None,
        confirmed_only: bool = False,
    ) -> _RoundInquiry | None:
        self._invalidate_pair_cache(carrier_id)
        if (
            rate is None
            or (carrier_id, cargo.cargo_id) in self._solo_only
            or self._pair_waiting(carrier_id, cargo.cargo_id)
        ):
            return None
        epoch = self._memory_epoch.get(carrier_id, 0)
        skip_key = (carrier_id, cargo.cargo_id)
        stamp = (rate, cargo.created_at)
        seen = self._pair_scanned.get(skip_key)
        if not confirmed_only and seen is not None and seen[0] == epoch and seen[1:] == stamp:
            return None
        from_epoch = 0 if seen is None or seen[1:] != stamp else seen[0]
        best_key: tuple[object, ...] | None = None
        best: _RoundInquiry | None = None
        loaded_new = self.world._cost(cargo, carrier_id)
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        for cargo_id in sorted(self.memory.get(carrier_id, {})):
            if cargo_id == cargo.cargo_id or cargo_id in self.world.deals:
                continue
            remembered = self.memory[carrier_id][cargo_id]
            if not confirmed_only and remembered.epoch <= from_epoch:
                continue
            partner = self.world.cargos.get(cargo_id)
            if partner is None or partner.state not in {"new", "searching"}:
                continue
            if self.world.offers.get(remembered.offer_id) is None:
                continue
            held = self._held_rate(carrier_id, remembered.offer_id)
            if confirmed_only:
                if held is None:
                    continue
                partner_rate = held
            elif held is not None:
                # Экспедитор эту ставку уже назвал. Второй круг по тому же запросу не нужен.
                continue
            else:
                partner_rate = float(remembered.rate_rub)
            # Порожний только увеличивает себестоимость: без него пара уже не проходит — план не нужен.
            loaded_partner = None if loaded_new is None else self.world._cost(partner, carrier_id)
            if loaded_new is None or loaded_partner is None:
                continue
            if not self._either_order_allowed(
                rate, loaded_new, partner_rate, loaded_partner, threshold=threshold
            ):
                continue
            for truck in self.world._company_trucks(carrier_id):
                for memory_first in (False, True):
                    if not self._money_clears(
                        carrier_id,
                        truck,
                        cargo,
                        rate,
                        partner,
                        partner_rate,
                        memory_first=memory_first,
                        loaded_new=loaded_new,
                        loaded_partner=loaded_partner,
                        threshold=threshold,
                    ):
                        continue
                    planned = self._plan_memory_pair(
                        carrier_id,
                        cargo,
                        rate,
                        partner,
                        partner_rate,
                        truck_id=truck.truck_id,
                        memory_first=memory_first,
                    )
                    if planned is None:
                        continue
                    first, second = planned
                    key = (
                        first.deadhead_km,
                        second.deadhead_km,
                        idle_since(self.world.engine, truck),
                        truck.truck_id,
                        cargo_id,
                        memory_first,
                    )
                    if best_key is not None and key >= best_key:
                        continue
                    best_key = key
                    best = _RoundInquiry(
                        round_id=f"{carrier_id}:{cargo.cargo_id}:{cargo_id}",
                        carrier_id=carrier_id,
                        new_cargo_id=cargo.cargo_id,
                        new_rate=rate,
                        kind=kind,
                        customer=customer,
                        offer_id=offer_id,
                        memory_cargo_id=cargo_id,
                        memory_offer_id=remembered.offer_id,
                        memory_forwarder_id=remembered.forwarder_id,
                        truck_id=truck.truck_id,
                        memory_first=memory_first,
                    )
        if best is None and not confirmed_only:
            self._pair_scanned[skip_key] = (epoch, rate, cargo.created_at)
        return best

    def _free_city(self, truck: TruckRuntime) -> str:
        now = self.world.engine.clock.now
        future = [binding for binding in truck.bindings if binding.end > now]
        if not future:
            return truck.city
        return max(future, key=lambda binding: binding.end).dest

    def _money_clears(
        self,
        carrier_id: str,
        truck: TruckRuntime,
        new_cargo: Cargo,
        new_rate: float,
        memory_cargo: Cargo,
        memory_rate: float,
        *,
        memory_first: bool,
        loaded_new: int,
        loaded_partner: int,
        threshold: float,
    ) -> bool:
        """Грубая маржа до плана: порожний от города освобождения и от выгрузки первого плеча.

        Километры совпадают с планом. Срок снятия груза здесь не проверяется.
        """
        first_origin = memory_cargo.origin if memory_first else new_cargo.origin
        first_dest = memory_cargo.dest if memory_first else new_cargo.dest
        second_origin = new_cargo.origin if memory_first else memory_cargo.origin
        first_loaded = loaded_partner if memory_first else loaded_new
        second_loaded = loaded_new if memory_first else loaded_partner
        first_rate = memory_rate if memory_first else new_rate
        second_rate = new_rate if memory_first else memory_rate
        first_empty = self.world._empty_cost(carrier_id, self._deadhead_km(self._free_city(truck), first_origin))
        second_empty = self.world._empty_cost(carrier_id, self._deadhead_km(first_dest, second_origin))
        if first_empty is None or second_empty is None:
            return False
        return round_pair_allowed(
            first_rate,
            second_rate,
            first_loaded + first_empty,
            second_loaded + second_empty,
            threshold_pct=threshold,
        )

    def _deadhead_km(self, origin: str, dest: str) -> int:
        if origin == dest:
            return 0
        return self.world.engine.scenario.lane(origin, dest).km

    def _plan_memory_pair(
        self,
        carrier_id: str,
        new_cargo: Cargo,
        new_rate: float,
        memory_cargo: Cargo,
        memory_rate: float,
        *,
        truck_id: str,
        memory_first: bool,
    ) -> tuple[TripPlan, TripPlan] | None:
        truck = self.world.engine.trucks.get(truck_id)
        if truck is None or truck.company_id != carrier_id:
            return None
        first_cargo = memory_cargo if memory_first else new_cargo
        second_cargo = new_cargo if memory_first else memory_cargo
        first = plan_trip(self.world.engine, truck, first_cargo)
        if first is None or self._blocks_pair(carrier_id, first, {new_cargo.cargo_id, memory_cargo.cargo_id}):
            return None
        second = self._second_plan(truck, first, second_cargo)
        if second is None:
            return None
        first_rate = memory_rate if memory_first else new_rate
        second_rate = new_rate if memory_first else memory_rate
        first_cost = self.world._trip_cost(first_cargo, carrier_id, first.deadhead_km)
        second_cost = self.world._trip_cost(second_cargo, carrier_id, second.deadhead_km)
        if first_cost is None or second_cost is None:
            return None
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        if not round_pair_allowed(first_rate, second_rate, first_cost, second_cost, threshold_pct=threshold):
            return None
        return first, second

    def _blocks_pair(self, carrier_id: str, plan: TripPlan, leg_ids: set[str]) -> bool:
        """Как удержание под свой груз, но плечи самой пары машину не удерживают."""
        city = plan.origin_city
        waiting = [
            cargo for cargo in self._own_waiting(carrier_id) if cargo.origin == city and cargo.cargo_id not in leg_ids
        ]
        if not waiting:
            return False
        others = [
            truck
            for truck in self.world._company_trucks(carrier_id)
            if truck.truck_id != plan.truck_id and truck.city == city and truck.state == "free"
        ]
        return not others

    def _send_round_ask(self, inquiry: _RoundInquiry) -> bool:
        offer = self.world.offers.get(inquiry.memory_offer_id)
        if offer is None:
            return False
        conversation_id = self._reopen(offer)
        if conversation_id is None:
            return False
        envelope = {
            "run": self.world.engine.run_id,
            "type": "round_ask",
            "round_id": inquiry.round_id,
            "offer_id": offer.offer_id,
            "cargo_id": offer.cargo_id,
            "with_cargo_id": inquiry.new_cargo_id,
        }
        self.world._post_message(
            conversation_id=conversation_id,
            sender=inquiry.carrier_id,
            recipient=offer.forwarder_id,
            text=render(f"Груз {offer.cargo_id} ещё в силе? Какая ставка?", envelope),
            envelope=envelope,
        )
        return True

    def _reopen(self, offer: Offer) -> str | None:
        if offer.conversation_id and self.world._conversation_open(offer.conversation_id):
            return offer.conversation_id
        cargo = self.world.cargos.get(offer.cargo_id)
        title = (
            offer.cargo_id if cargo is None else f"ETK {offer.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"
        )
        conversation = self.world.bus.start(
            forwarder_id=offer.forwarder_id,
            carrier_id=offer.carrier_id,
            cargo_id=offer.cargo_id,
            title=title,
        )
        if conversation is None:
            return None
        offer.conversation_id = conversation.conversation_id
        return conversation.conversation_id

    def _on_round_answer(self, carrier_id: str, envelope: dict[str, Any]) -> bool:
        inquiry = self._pending.get(str(envelope.get("round_id")))
        if inquiry is None or inquiry.carrier_id != carrier_id:
            return False
        self._pending.pop(inquiry.round_id, None)
        raw = envelope.get("rate_rub")
        if not envelope.get("valid") or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            self._give_up(inquiry)
            return True
        rate = float(raw)
        # Экспедитор уже назвал ставку. Пока запрос тот же, второй round_ask не нужен.
        self._answered[(carrier_id, inquiry.memory_offer_id)] = (True, rate)
        status = self._close_answered_pair(inquiry, rate)
        if status != "closed":
            # Пара не собралась. Та же ставка может проходить порог одного рейса —
            # тогда сделка предлагается, даже если новый раунд уже успел снять запрос.
            if status != "voiced":
                self._propose_confirmed_solo(carrier_id, inquiry.memory_offer_id, rate, allow_released=True)
            self._give_up(inquiry)
        return True

    def _held_rate(self, carrier_id: str, offer_id: str) -> float | None:
        """Ставка из ответа «в силе», если запрос и число не менялись и груз ещё можно взять."""
        record = self._answered.get((carrier_id, offer_id))
        if record is None or not record[0]:
            return None
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.state in {"released", "confirmed"} or float(offer.rate_rub) != record[1]:
            return None
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            return None
        return record[1]

    def _close_answered_pair(self, inquiry: _RoundInquiry, memory_rate: float) -> str:
        """Закрыть пару по ответу. Сначала машина из вопроса, затем другая машина этой ТК.

        ``closed`` — обе сделки есть. ``voiced`` — реплики уже ушли, бронь не встала.
        ``miss`` — плана пары нет.
        """
        status = self._close_memory_pair(inquiry, memory_rate)
        if status != "miss":
            return status
        for alternative in self._other_pair_inquiries(inquiry, memory_rate):
            status = self._close_memory_pair(alternative, memory_rate)
            if status != "miss":
                return status
        return "miss"

    def _other_pair_inquiries(self, inquiry: _RoundInquiry, memory_rate: float) -> list[_RoundInquiry]:
        """Другие машины и порядок плеч, на которых названная ставка всё ещё собирает пару."""
        new_cargo = self.world.cargos.get(inquiry.new_cargo_id)
        memory_cargo = self.world.cargos.get(inquiry.memory_cargo_id)
        if new_cargo is None or memory_cargo is None:
            return []
        loaded_new = self.world._cost(new_cargo, inquiry.carrier_id)
        loaded_partner = self.world._cost(memory_cargo, inquiry.carrier_id)
        if loaded_new is None or loaded_partner is None:
            return []
        threshold = self.world._company(inquiry.carrier_id).tuning.round_trip_margin_pct
        if not self._either_order_allowed(
            inquiry.new_rate, loaded_new, memory_rate, loaded_partner, threshold=threshold
        ):
            return []
        found: list[tuple[tuple[object, ...], _RoundInquiry]] = []
        for truck in self.world._company_trucks(inquiry.carrier_id):
            for memory_first in (False, True):
                if truck.truck_id == inquiry.truck_id and memory_first == inquiry.memory_first:
                    continue
                if not self._money_clears(
                    inquiry.carrier_id,
                    truck,
                    new_cargo,
                    inquiry.new_rate,
                    memory_cargo,
                    memory_rate,
                    memory_first=memory_first,
                    loaded_new=loaded_new,
                    loaded_partner=loaded_partner,
                    threshold=threshold,
                ):
                    continue
                planned = self._plan_memory_pair(
                    inquiry.carrier_id,
                    new_cargo,
                    inquiry.new_rate,
                    memory_cargo,
                    memory_rate,
                    truck_id=truck.truck_id,
                    memory_first=memory_first,
                )
                if planned is None:
                    continue
                first, second = planned
                alt = replace(inquiry, truck_id=truck.truck_id, memory_first=memory_first)
                found.append(
                    (
                        (
                            first.deadhead_km,
                            second.deadhead_km,
                            idle_since(self.world.engine, truck),
                            truck.truck_id,
                            memory_first,
                        ),
                        alt,
                    )
                )
        found.sort(key=lambda item: item[0])
        return [item[1] for item in found]

    def _propose_confirmed_solos(self, carrier_id: str, *, except_cargo: str | None = None) -> None:
        """Подтверждённая ставка, которая уже проходит порог одного рейса, не ждёт нового вопроса."""
        pending = {item.memory_offer_id for item in self._pending.values() if item.carrier_id == carrier_id}
        for cargo_id in sorted(self.memory.get(carrier_id, {})):
            if cargo_id == except_cargo or cargo_id in self.world.deals:
                continue
            remembered = self.memory[carrier_id][cargo_id]
            if remembered.offer_id in pending:
                continue
            rate = self._held_rate(carrier_id, remembered.offer_id)
            if rate is None:
                continue
            self._propose_confirmed_solo(carrier_id, remembered.offer_id, rate)

    def _propose_confirmed_solo(
        self,
        carrier_id: str,
        offer_id: str,
        rate: float,
        *,
        allow_released: bool = False,
    ) -> bool:
        """Предложение сделки по названной ставке, если она устраивает ТК без пары.

        ``allow_released`` — только сразу после ответа «в силе»: новый раунд экспедитора
        мог снять запрос в том же проходе, уже после подтверждения.
        """
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.carrier_id != carrier_id:
            return False
        if offer.state in {"proposed", "agreed", "confirmed"}:
            return False
        if offer.state == "released" and not allow_released:
            return False
        if offer.state not in {"sent", "quoted", "ready", "declined", "released"}:
            return False
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            return False
        if self._proposal_count(offer) > 0:
            return False
        offer.rate_rub = rate
        plan = self._decide(carrier_id, cargo, rate, avoid=self._promised_trucks(carrier_id))[1]
        if plan is None:
            return False
        self._voice_pair_leg(offer, plan)
        if self._proposal_count(offer) == 0:
            return False
        if self.world._try_commit(
            plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=rate,
            offer_id=offer.offer_id,
        ) is not None:
            return False
        self.world.forwarder.announce_closed(offer, plan)
        return True

    def _proposal_count(self, offer: Offer) -> int:
        if not offer.conversation_id:
            return 0
        return sum(
            1
            for message in self.world.bus.messages_in(offer.conversation_id)
            if message.envelope
            and message.envelope.get("type") == "propose_deal"
            and message.envelope.get("offer_id") == offer.offer_id
        )

    def _give_up(self, inquiry: _RoundInquiry) -> None:
        """Пара не собралась: новое предложение идёт как один рейс."""
        self._solo_only.add((inquiry.carrier_id, inquiry.new_cargo_id))
        self._pending.pop(inquiry.round_id, None)
        if inquiry.offer_id is None:
            return
        offer = self.world.offers.get(inquiry.offer_id)
        if offer is not None:
            self._finish_single(offer)

    def _close_memory_pair(self, inquiry: _RoundInquiry, memory_rate: float) -> str:
        """``closed`` / ``voiced`` / ``miss``. См. ``_close_answered_pair``."""
        new_cargo = self.world.cargos.get(inquiry.new_cargo_id)
        memory_cargo = self.world.cargos.get(inquiry.memory_cargo_id)
        if new_cargo is None or memory_cargo is None:
            return "miss"
        if new_cargo.cargo_id in self.world.deals or memory_cargo.cargo_id in self.world.deals:
            return "miss"
        if new_cargo.state not in {"new", "searching"} or memory_cargo.state not in {"new", "searching"}:
            return "miss"
        planned = self._plan_memory_pair(
            inquiry.carrier_id,
            new_cargo,
            inquiry.new_rate,
            memory_cargo,
            memory_rate,
            truck_id=inquiry.truck_id,
            memory_first=inquiry.memory_first,
        )
        if planned is None:
            return "miss"
        first, second = planned
        order = (
            (memory_cargo, first, new_cargo, second)
            if inquiry.memory_first
            else (new_cargo, first, memory_cargo, second)
        )
        first_cargo, first_plan, second_cargo, second_plan = order
        legs = ((first_cargo, first_plan), (second_cargo, second_plan))
        for cargo, plan in legs:
            offer = self._pair_dialog_offer(inquiry, cargo.cargo_id)
            if offer is None:
                continue
            if cargo.cargo_id == inquiry.memory_cargo_id:
                offer.rate_rub = memory_rate
            self._voice_pair_leg(offer, plan)
        if self.world._try_commit_many([
            self._pair_booking(inquiry, first_cargo, first_plan, memory_rate, pair_cargo_id=second_cargo.cargo_id),
            self._pair_booking(inquiry, second_cargo, second_plan, memory_rate, pair_cargo_id=first_cargo.cargo_id),
        ]) is not None:
            return "voiced"
        self.world._link_pair(first_cargo.cargo_id, second_cargo.cargo_id)
        for cargo, plan in legs:
            offer = self._pair_dialog_offer(inquiry, cargo.cargo_id)
            if offer is None:
                continue
            if cargo.cargo_id == inquiry.memory_cargo_id:
                offer.rate_rub = memory_rate
            self.world.forwarder.announce_closed(offer, plan)
        return "closed"

    def _pair_dialog_offer(self, inquiry: _RoundInquiry, cargo_id: str) -> Offer | None:
        """Запрос экспедитора по плечу. Свой груз и общий лот диалога не ведут."""
        if inquiry.kind == "own_fleet" and cargo_id == inquiry.new_cargo_id:
            return None
        offer_id = inquiry.offer_id if cargo_id == inquiry.new_cargo_id else inquiry.memory_offer_id
        if offer_id is None:
            return None
        return self.world.offers.get(offer_id)

    def _voice_pair_leg(self, offer: Offer, plan: TripPlan) -> None:
        """После «груз в силе»: ТК предлагает сделку, экспедитор подтверждает перевозку.

        Тексты те же, что при обычном закрытии, но авторы наоборот: ставка уже подтверждена
        ответом «в силе», поэтому предлагает ТК. Реплики сразу сняты с ящика: иначе
        экспедитор разобрал бы подтверждение ещё раз и забронировал плечо отдельно от пары.
        """
        if not self.world.forwarder._ensure_dialog(offer):
            return
        self._reply(
            offer,
            "propose_deal",
            {
                "cargo_id": offer.cargo_id,
                "rate_rub": int(offer.rate_rub),
                "truck_id": plan.truck_id,
            },
            ack=True,
        )
        if self._proposal_count(offer) == 0:
            return
        self.world.forwarder.post_deal_confirm(
            offer,
            truck_id=plan.truck_id,
            eta_pickup=plan.load_start.isoformat(),
        )

    def _pair_booking(
        self,
        inquiry: _RoundInquiry,
        cargo: Cargo,
        plan: TripPlan,
        memory_rate: float,
        *,
        pair_cargo_id: str,
    ) -> Booking:
        if cargo.cargo_id == inquiry.new_cargo_id:
            kind = inquiry.kind
            customer = inquiry.customer
            rate = None if kind == "own_fleet" else inquiry.new_rate
            offer_id = inquiry.offer_id
        else:
            kind = "carriage"
            customer = inquiry.memory_forwarder_id
            rate = memory_rate
            offer_id = inquiry.memory_offer_id
        return Booking(
            plan,
            kind=kind,
            customer=customer,
            rate=rate,
            offer_id=offer_id,
            pair_cargo_id=pair_cargo_id,
        )

    def _ready(self, offer: Offer, plan: TripPlan) -> bool:
        """«Готов»: машина названа кандидатом, но не бронируется и остаётся доступной другим планам."""
        if plan.cargo_id in self.world.deals or plan.cargo_id in self.world.plans:
            self._decline(offer, "no_truck")
            return True
        offer.state = "ready"
        self.world._offer_epoch += 1
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        offer.ready_at = self.world.engine.clock.now
        offer.reason = None
        self.world._engaged.add(offer.offer_id)
        self.world._rating(offer.forwarder_id, offer.carrier_id).ready.add(offer.cargo_id)
        self._reply(
            offer,
            "ready",
            {
                "truck_id": plan.truck_id,
                "eta_pickup": plan.load_start.isoformat(),
                "rate_rub": int(offer.rate_rub),
            },
        )
        return True

    def _decline(self, offer: Offer, reason: str) -> None:
        if offer.state not in {"sent", "quoted"} | LIVE_STATES:
            return
        self._stop_stall(offer)
        offer.state = "declined"
        self.world._offer_epoch += 1
        offer.reason = reason
        fields: dict[str, Any] = {"reason": reason}
        if reason == "low_rate":
            cargo = self.world.cargos.get(offer.cargo_id)
            detail = self._min_rate_detail(offer.carrier_id, cargo) if cargo is not None else None
            if detail is not None:
                offer.counter_rate_rub = int(detail["rate_rub"])
                fields.update(detail)
        self._reply(offer, "decline", fields)
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)

    def _on_propose(self, carrier_id: str, envelope: dict[str, Any]) -> bool:
        offer = self.world.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.carrier_id != carrier_id or offer.state != "proposed":
            return False
        return self._answer_proposal(offer, patient=True)

    def _answer_proposal(self, offer: Offer, *, patient: bool) -> bool:
        """Повторное решение ТК по предложению сделки: план пересчитывается на текущий момент.

        Машина-кандидат идёт первой, затем остальные по рангу. Машина «занята», если по ней
        уже подтверждена другая перевозка или (пока ``patient``) есть более выгодный живой
        диалог по той же машине — соло или пара «в круг». Если свободной машины нет только
        из-за такого соперника — ТК молчит до ``carrier_stall_max_min``; по истечении паузы
        решает здесь.
        """
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            return False
        carrier_id = offer.carrier_id
        if self.world._cost(cargo, carrier_id) is None:
            self._decline(offer, "low_rate")
            return True
        ranked = self._ranked_plans(carrier_id, cargo)
        plans = [
            plan
            for plan in self._rate_plans(carrier_id, cargo, offer.rate_rub, ranked, negotiate=True)
            if not self._blocks_own(carrier_id, plan)
        ]
        if not plans:
            # Кандидата из «Готов» уже забрала другая сделка — это «машина занята», даже если
            # на другой машине ставка просто не проходит порог (без окна погрузки так бывает чаще).
            if self._taken_since_ready(offer):
                self._decline(offer, "truck_busy")
            else:
                unblocked = [plan for plan in ranked if not self._blocks_own(carrier_id, plan)]
                self._decline(offer, "low_rate" if unblocked else self._refusal(offer, cargo))
            return True
        plans.sort(key=lambda plan: plan.truck_id != offer.truck_id)
        for plan in plans:
            trip = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
            profit = offer.rate_rub - (0.0 if trip is None else trip)
            if self._rival(offer, plan.truck_id, profit, patient=patient) is None:
                self._confirm_carriage(offer, plan)
                return True
        if not patient:
            return False
        if offer.stall_until is not None:
            return False
        policy = self.world._company(carrier_id).policy
        seconds = self.world._deadline(policy.carrier_stall_max_min, policy.carrier_stall_floor_real_s)
        offer.stall_until = self.world._later(self.world.engine.clock.now, seconds)
        self.world.stalled.add(offer.offer_id)
        self.world._schedule(offer.stall_until, "stall", offer.offer_id)
        return True

    def _rival(self, offer: Offer, truck_id: str, profit: float, *, patient: bool) -> Offer | None:
        """Другой живой диалог ТК по той же машине, ради которого здесь надо подождать или отказать.

        Соперник выгоднее, если соло (ставка − себестоимость с порожним) выше, или если он
        собирает пару «в круг» с уже взятым рейсом / своим грузом и общая прибыль пары выше.
        Пауза — ``carrier_stall_max_min``.
        """
        for other_id in list(self.world._engaged):
            other = self.world.offers.get(other_id)
            if other is None or other.state not in LIVE_STATES:
                self.world._engaged.discard(other_id)
                continue
            if other.carrier_id != offer.carrier_id or other.cargo_id == offer.cargo_id or other.truck_id != truck_id:
                continue
            if other.cargo_id in self.world.deals:
                continue
            if other.state == "agreed":
                return other
            if not patient:
                continue
            rival_profit = self._rival_profit(other, truck_id)
            if rival_profit is not None and rival_profit > profit + 1e-6:
                return other
        return None

    def _rival_profit(self, other: Offer, truck_id: str) -> float | None:
        """Выгода соперника: максимум из соло и прибыли пары «в круг», если она проходит порог."""
        other_cargo = self.world.cargos.get(other.cargo_id)
        if other_cargo is None or other_cargo.state not in {"new", "searching"}:
            return None
        truck = self.world.engine.trucks.get(truck_id)
        if truck is None:
            return None
        other_plan = plan_trip(self.world.engine, truck, other_cargo)
        other_cost = (
            None if other_plan is None else self.world._trip_cost(other_cargo, other.carrier_id, other_plan.deadhead_km)
        )
        if other_plan is None or other_cost is None:
            return None
        best = other.rate_rub - other_cost
        threshold = self.world._company(other.carrier_id).tuning.round_trip_margin_pct
        for partner_rate, partner_cost, _partner, booked in self._partner_quotes(
            other.carrier_id, other_cargo, other_plan
        ):
            if not self._travel_pair_allowed(
                other.rate_rub,
                other_cost,
                partner_rate,
                partner_cost,
                booked=booked,
                threshold=threshold,
            ):
                continue
            best = max(best, other.rate_rub + partner_rate - other_cost - partner_cost)
        return best

    def _resolve_stalls(self, carrier_id: str) -> bool:
        """ТК на паузе возвращается к предложению, когда выгодный соперник решился или пауза вышла."""
        changed = False
        now = self.world.engine.clock.now
        for offer_id in sorted(self.world.stalled):
            offer = self.world.offers.get(offer_id)
            if offer is None or offer.state != "proposed":
                self.world.stalled.discard(offer_id)
                continue
            if offer.carrier_id != carrier_id:
                continue
            patient = offer.stall_until is not None and now < offer.stall_until
            changed |= self._answer_proposal(offer, patient=patient)
        return changed

    def _stop_stall(self, offer: Offer) -> None:
        offer.stall_until = None
        self.world.stalled.discard(offer.offer_id)

    def _refusal(self, offer: Offer, cargo: Cargo) -> str:
        """Честная причина отказа на предложение сделки; «машина занята» — если кандидата забрала сделка после «Готов»."""
        if self._taken_since_ready(offer):
            return "truck_busy"
        reason, _plan = self._decide(offer.carrier_id, cargo, offer.rate_rub)
        return reason or "no_truck"

    def _taken_since_ready(self, offer: Offer) -> bool:
        if offer.truck_id is None or offer.ready_at is None:
            return False
        return any(
            deal.truck_id == offer.truck_id and deal.cargo_id != offer.cargo_id and deal.created_at >= offer.ready_at
            for deal in self.world.deals.values()
        )

    def _confirm_carriage(self, offer: Offer, plan: TripPlan) -> None:
        swapped = offer.truck_id is not None and plan.truck_id != offer.truck_id
        self._stop_stall(offer)
        offer.state = "agreed"
        self.world._offer_epoch += 1
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        text = f"Подтверждаю перевозку, машина {plan.truck_id}." if swapped else None
        self._reply(
            offer,
            "deal_confirm",
            {"truck_id": plan.truck_id, "eta_pickup": plan.load_start.isoformat()},
            text=text,
        )

    def _on_release(self, carrier_id: str, envelope: dict[str, Any]) -> bool:
        offer = self.world.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.carrier_id != carrier_id:
            return False
        self._stop_stall(offer)
        if offer.state in {"sent", "quoted"} | LIVE_STATES:
            offer.state = "released"
            self.world._offer_epoch += 1
        if offer.state != "released":
            return False
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)
        return True

    def _promised_trucks(self, carrier_id: str) -> set[str]:
        trucks: set[str] = set()
        for offer_id in list(self.world._engaged):
            offer = self.world.offers.get(offer_id)
            if offer is None or offer.state not in LIVE_STATES:
                self.world._engaged.discard(offer_id)
                continue
            if offer.carrier_id == carrier_id and offer.truck_id:
                trucks.add(offer.truck_id)
        return trucks

    def _reply(
        self,
        offer: Offer,
        kind: str,
        fields: dict[str, Any],
        *,
        text: str | None = None,
        ack: bool = False,
    ) -> None:
        conversation_id = offer.conversation_id
        if conversation_id is None or not self.world._conversation_open(conversation_id):
            return
        envelope = {"run": self.world.engine.run_id, "type": kind, "offer_id": offer.offer_id, **fields}
        message = self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.carrier_id,
            recipient=offer.forwarder_id,
            text=render(text or _reply_text(offer, kind, fields), envelope),
            envelope=envelope,
        )
        if ack:
            self.world.bus.ack(message.message_id)

    def _ranked_plans(self, carrier_id: str, cargo: Cargo) -> list[TripPlan]:
        ranked: list[TripPlan] = []
        for truck in self.world._company_trucks(carrier_id):
            plan = plan_trip(self.world.engine, truck, cargo)
            if plan is not None:
                ranked.append(plan)
        ranked.sort(
            key=lambda plan: (
                plan.deadhead_km,
                idle_since(self.world.engine, self.world.engine.trucks[plan.truck_id]),
                plan.truck_id,
            )
        )
        return ranked

    def _best_plan(self, carrier_id: str, cargo: Cargo, *, external: bool) -> TripPlan | None:
        """Машина своего парка под груз; при известной цене — только если цена проходит порог ставки ТК.

        Цена заказчика (``price_rub``) — ставка своего груза и общего лота. Отдельного конверта нет.
        """
        plans = self._ranked_plans(carrier_id, cargo)
        price = cargo.price_rub
        if price is None or self.world._cost(cargo, carrier_id) is None:
            for plan in plans:
                if external and self._blocks_own(carrier_id, plan):
                    continue
                return plan
            return None
        for plan in plans:
            if external and self._blocks_own(carrier_id, plan):
                continue
            if not self._rate_plans(carrier_id, cargo, price, [plan]):
                continue
            return plan
        return None

    def _blocks_own(self, carrier_id: str, plan: TripPlan) -> bool:
        city = plan.origin_city
        waiting = [cargo for cargo in self._own_waiting(carrier_id) if cargo.origin == city]
        if not waiting:
            return False
        others = [
            truck
            for truck in self.world._company_trucks(carrier_id)
            if truck.truck_id != plan.truck_id and truck.city == city and truck.state == "free"
        ]
        return not others

    def _own_waiting(self, carrier_id: str) -> list[Cargo]:
        return [
            cargo
            for cargo in self.world.cargos.values()
            if cargo.owner_company_id == carrier_id
            and not cargo.shared
            and cargo.state in {"new", "searching"}
            and cargo.cargo_id not in self.world.deals
        ]

    def _upsert_claim(self, cargo: Cargo, company_id: str, ready_at: datetime, truck_id: str) -> Claim:
        for index, current in enumerate(cargo.claims):
            if current.company_id == company_id:
                claim = Claim(company_id=company_id, ready_at=ready_at, claimed_at=current.claimed_at)
                cargo.claims[index] = claim
                return claim
        claim = Claim(company_id=company_id, ready_at=ready_at, claimed_at=self.world.engine.clock.now)
        cargo.claims.append(claim)
        return claim

    def plan_for_booking(self, offer: Offer, truck_id: Any) -> TripPlan | None:
        """Повторная проверка перед бронью. Нельзя везти — отказ публикует ТК и метод возвращает None."""
        cargo = self.world.cargos[offer.cargo_id]
        truck = self.world.engine.trucks.get(str(truck_id or offer.truck_id))
        plan = None if truck is None else plan_trip(self.world.engine, truck, cargo)
        if plan is None:
            busy = truck is not None and any(binding.end > self.world.engine.clock.now for binding in truck.bindings)
            self._decline(offer, "truck_busy" if busy else "late")
            return None
        if self.world._cost(cargo, offer.carrier_id) is None or not self._rate_plans(
            offer.carrier_id, cargo, offer.rate_rub, [plan], negotiate=True
        ):
            # Обычная маржа машины выросла или пара «в круг» уже не собирается.
            self._decline(offer, "low_rate")
            return None
        return plan

    def decline_unassigned(self, offer: Offer, assign_reason: str) -> None:
        """Движок не забронировал машину. Отказ уходит от имени ТК."""
        self._decline(offer, "truck_busy" if assign_reason == "no_truck" else assign_reason)
