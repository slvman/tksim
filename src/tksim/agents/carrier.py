"""ТК: свой парк, ответы на опрос, пауза и отказ.

Сообщения этого агента уходят только с отправителем ТК. Цену своего груза и общего
лота агент читает с груза: отдельного конверта на них нет.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from tksim.agents.rules import (
    INSTANT_MARGIN_EXTRA,
    away_tail,
    carrier_margin,
    collection_minutes,
    combined_margin_clears,
    direction_margin,
    minimum_combined_rate,
    minimum_rate,
    passes_margin,
)
from tksim.bus.envelope import parse, render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo, Claim, claim_winner
from tksim.sim.planner import TripPlan, idle_since, plan_trip
from tksim.sim.types import LIVE_STATES, Board, Offer, _reply_text
from tksim.world.engine import Binding, TruckRuntime

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim


class CarrierAgent:
    """Решения перевозчика. Публикует: quote, ready, decline, deal_confirm."""

    def __init__(self, world: WorldSim) -> None:
        self.world = world
        self._quoted_cache: dict[str, tuple[int, dict[str, float]]] = {}

    def _own_and_shared(self) -> bool:
        changed = False
        for company in self.world._carriers_companies():
            for cargo in self.world._visible(company.company_id):
                if cargo.shared or cargo.owner_company_id != company.company_id:
                    continue
                if cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
                    continue
                plan = self.world._best_plan(company.company_id, cargo, external=False)
                if plan is None or not self.world._commit(
                    plan, kind="own_fleet", customer=company.company_id, rate=None, offer_id=None
                ):
                    continue
                changed = True
        proposals: dict[str, list[tuple[Claim, TripPlan]]] = {}
        for company in self.world._carriers_companies():
            for cargo in self.world._visible(company.company_id):
                if not cargo.shared or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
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
            if cargo.cargo_id not in self.world.deals and self.world._commit(
                plan, kind="own_fleet", customer=winner.company_id, rate=None, offer_id=None
            ):
                changed = True
        return changed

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
        counter = self._min_rate(carrier_id, cargo)
        if counter is None:
            self._decline(offer, "low_rate")
            return True
        offer.counter_rate_rub = counter
        offer.state = "quoted"
        self.world._offer_epoch += 1
        self._reply(offer, "quote", {"rate_rub": int(counter), "min_rate_rub": int(counter)})
        return True

    def _on_offer(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        offer_id = str(envelope["offer_id"])
        if offer_id in self.world.offers:
            return False
        cargo = self.world.cargos.get(str(envelope["cargo_id"]))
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
        self.world.offers[offer_id] = offer
        self.world._offer_epoch += 1
        self.world._rating(offer.forwarder_id, carrier_id).asked.add(cargo.cargo_id)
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
        """Минимальная целая ставка по машинам, которые успевают и не удержаны под свой груз.

        Учитывается и пара «в круг»: встречная не выше ставки, с которой общая маржа уже выше порога компании.
        Шаг уступки снижает обычный порог, но не порог пары.
        """
        if self.world._cost(cargo, carrier_id) is None:
            return None
        plans = [plan for plan in self._ranked_plans(carrier_id, cargo) if not self._blocks_own(carrier_id, plan)]
        if not plans:
            return None
        trucks = self.world.engine.trucks
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        best: int | None = None
        for plan in plans:
            trip = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
            if trip is None:
                continue
            truck = trucks[plan.truck_id]
            candidate = minimum_rate(trip, self._negotiated_margin(carrier_id, cargo, truck))
            for partner_rate, partner_cost, partner in self._partner_quotes(carrier_id, cargo, plan):
                if partner is not None and not self._fits_after(truck, plan, partner):
                    continue
                candidate = min(
                    candidate,
                    minimum_combined_rate(partner_rate, trip, partner_cost, threshold_pct=threshold),
                )
            best = candidate if best is None else min(best, candidate)
        return best

    def _round_pair(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        truck: TruckRuntime,
        plan: TripPlan,
    ) -> bool:
        """Ставка ниже порога машины, но пара с другим рейсом этой машины строго выше порога компании.

        Сначала деньги, потом план: неуспевающий по марже партнёр не требует расчёта рейса.
        """
        cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        if cost is None:
            return False
        threshold = self.world._company(carrier_id).tuning.round_trip_margin_pct
        for partner_rate, partner_cost, partner in self._partner_quotes(carrier_id, cargo, plan):
            if not combined_margin_clears(rate, partner_rate, cost, partner_cost, threshold_pct=threshold):
                continue
            if partner is None or self._fits_after(truck, plan, partner):
                return True
        return False

    def _partner_quotes(self, carrier_id: str, cargo: Cargo, plan: TripPlan) -> list[tuple[float, float, Cargo | None]]:
        """Пары (ставка, себестоимость, груз) рейса сразу перед планом или сразу после.

        Третий элемент None — уже взятый незавершённый рейс: окно проверил планировщик, ещё раз его
        не считаем. Для свободной машины груз ещё не взят, и успевание на погрузку проверяет вызывающий.
        Завершённый рейс в пару не входит. В себестоимость партнёра входит его порожний подгон.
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
            return [(float(deal.carrier_rate_rub), float(other_cost), None)]
        quotes: list[tuple[float, float, Cargo | None]] = []
        for partner, partner_rate in self._open_pair_rates(carrier_id, cargo):
            deadhead = self.world._empty_km(plan.dest_city, partner.origin)
            partner_cost = self.world._trip_cost(partner, carrier_id, deadhead)
            if partner_cost is None:
                continue
            quotes.append((partner_rate, float(partner_cost), partner))
        return quotes

    def _open_pair_rates(self, carrier_id: str, cargo: Cargo) -> list[tuple[Cargo, float]]:
        """Ещё не взятые грузы и ставка, которую ТК получит, если возьмёт их вместе с текущим."""
        quoted = self._quoted_rates(carrier_id)
        rates: list[tuple[Cargo, float]] = []
        for partner in self.world.cargos.values():
            if partner.cargo_id == cargo.cargo_id or partner.cargo_id in self.world.deals:
                continue
            if partner.state not in {"new", "searching"}:
                continue
            rate = quoted.get(partner.cargo_id)
            if rate is None:
                rate = self._posted_rate(carrier_id, partner)
            if rate is None:
                continue
            rates.append((partner, rate))
        return rates

    def _quoted_rates(self, carrier_id: str) -> dict[str, float]:
        """Максимальная живая ставка опроса этой ТК по каждому грузу. Кэш живёт, пока опросы не менялись."""
        epoch = self.world._offer_epoch
        cached = self._quoted_cache.get(carrier_id)
        if cached is not None and cached[0] == epoch:
            return cached[1]
        live = {"sent", *LIVE_STATES}
        best: dict[str, float] = {}
        for offer in self.world.offers.values():
            if offer.carrier_id != carrier_id or offer.state not in live or (offer.ask_price and offer.rate_rub <= 0):
                continue
            current = best.get(offer.cargo_id)
            if current is None or offer.rate_rub > current:
                best[offer.cargo_id] = offer.rate_rub
        self._quoted_cache[carrier_id] = (epoch, best)
        return best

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
        binding = Binding(
            cargo_id=first.cargo_id,
            origin=first.origin_city,
            dest=first.dest_city,
            start=first.depart_at,
            end=first.unload_end,
        )
        truck.bindings.append(binding)
        try:
            return plan_trip(self.world.engine, truck, second) is not None
        finally:
            truck.bindings.pop()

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
            counter = self._min_rate(offer.carrier_id, cargo) if cargo is not None else None
            if counter is not None:
                offer.counter_rate_rub = counter
                fields["min_rate_rub"] = counter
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
        диалог по той же машине. Если свободной машины нет только из-за выгодного соперника —
        ТК молчит до ``carrier_stall_max_min``; по истечении паузы решает здесь.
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
        """Другой живой диалог ТК по той же машине, ради которого здесь надо подождать или отказать."""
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
            other_cargo = self.world.cargos.get(other.cargo_id)
            if other_cargo is None or other_cargo.state not in {"new", "searching"}:
                continue
            truck = self.world.engine.trucks.get(truck_id)
            other_plan = None if truck is None else plan_trip(self.world.engine, truck, other_cargo)
            other_cost = (
                None
                if other_plan is None
                else self.world._trip_cost(other_cargo, other.carrier_id, other_plan.deadhead_km)
            )
            if other_cost is None:
                continue
            if other.rate_rub - other_cost > profit + 1e-6:
                return other
        return None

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
        reason, _plan = self._decide(offer.carrier_id, cargo, offer.rate_rub)
        if reason in {None, "late", "no_truck"} and self._taken_since_ready(offer):
            return "truck_busy"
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

    def _reply(self, offer: Offer, kind: str, fields: dict[str, Any], *, text: str | None = None) -> None:
        conversation_id = offer.conversation_id
        if conversation_id is None or not self.world._conversation_open(conversation_id):
            return
        envelope = {"run": self.world.engine.run_id, "type": kind, "offer_id": offer.offer_id, **fields}
        self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.carrier_id,
            recipient=offer.forwarder_id,
            text=render(text or _reply_text(offer, kind, fields), envelope),
            envelope=envelope,
        )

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
