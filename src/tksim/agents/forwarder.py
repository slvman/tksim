"""Экспедитор: опрос, раунды, предложение сделки и бронь.

Сообщения уходят только от имени экспедитора. Отказ от имени ТК публикует CarrierAgent.
Ответы ТК читаются с общей записи предложения: отдельный конверт изменил бы порядок рассылки.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from tksim.agents.rules import offer_rate, reduce_margin, starting_margin_pct
from tksim.bus.envelope import render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo
from tksim.rates.quote import LADDER_TONNAGE_T
from tksim.sim.planner import TripPlan
from tksim.sim.types import LIVE_STATES, Negotiation, Offer, _money

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim


class ForwarderAgent:
    """Решения экспедитора. Публикует только свои конверты: offer, propose_deal, release, scheduled, round_answer."""

    def __init__(self, world: WorldSim) -> None:
        self.world = world

    def _forwarders(self) -> bool:
        changed = False
        for company in self.world.engine.scenario.companies:
            if company.kind == "forwarder":
                changed |= self._forwarder_inbox(company.company_id)
        for company in self.world.engine.scenario.companies:
            if company.kind != "forwarder":
                continue
            for cargo in self.world._visible(company.company_id):
                if cargo.shared and self.world._carrier_can_see(cargo):
                    continue
                if cargo.owner_company_id not in {None, company.company_id}:
                    continue
                if (
                    cargo.state not in {"new", "searching"}
                    or cargo.price_rub is None
                    or cargo.cargo_id in self.world.deals
                ):
                    continue
                neg = self.world.negotiations.get(cargo.cargo_id)
                if neg is None:
                    self.world.negotiations[cargo.cargo_id] = self._open_negotiation(company.company_id, cargo)
                    changed = True
                    continue
                if neg.forwarder_id != company.company_id:
                    continue
                changed |= self._advance_negotiation(company.company_id, cargo, neg)
        return changed

    def _ack_forwarders(self) -> None:
        """Ответы ТК экспедитор разбирает по состоянию предложений; после прохода они считаются прочитанными."""
        for company in self.world.engine.scenario.companies:
            if company.kind != "forwarder":
                continue
            for message in list(self.world.bus.pending(company.company_id)):
                self.world.bus.ack(message.message_id)

    def _forwarder_inbox(self, forwarder_id: str) -> bool:
        """Подтверждения перевозки разбираются в порядке прихода: первое по свободному грузу бронирует машину.

        Гонка двух ТК в одном тике решается порядком сообщений на шине (ТК обходятся в порядке сценария).
        Остальные ответы экспедитор читает по состоянию предложений; их подтверждает _ack_forwarders.
        """
        changed = False
        for message in list(self.world.bus.pending(forwarder_id)):
            envelope = message.envelope
            if envelope is None or envelope.get("run") != self.world.engine.run_id:
                continue
            kind = envelope.get("type")
            if kind not in {"deal_confirm", "round_ask"}:
                continue
            self.world.bus.ack(message.message_id)
            if kind == "deal_confirm":
                changed |= self._on_deal_confirm(forwarder_id, envelope)
            else:
                changed |= self._on_round_ask(forwarder_id, envelope)
        return changed

    def _on_deal_confirm(self, forwarder_id: str, envelope: dict[str, Any]) -> bool:
        """Бронь и сделка — только здесь, после подтверждения перевозки ТК. «Рейс назначен» закрывает диалог.

        Груз уже ушёл другому ТК — «Снимаю». Машина занята, не успевает или ставка больше не проходит —
        отказ публикует ТК, экспедитор идёт к следующему готовому.
        """
        offer = self.world.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.forwarder_id != forwarder_id or offer.state != "agreed":
            return False
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.cargo_id in self.world.deals or cargo.state not in {"new", "searching"}:
            self._send_release(offer)
            return True
        plan = self.world.carrier.plan_for_booking(offer, envelope.get("truck_id"))
        if plan is None:
            return True
        partner = self.world.carrier.dependent_pair_cargo(offer.carrier_id, cargo, offer.rate_rub, plan, negotiate=True)
        reason = self.world._try_commit(
            plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=offer.rate_rub,
            offer_id=offer.offer_id,
            pair_cargo_id=partner,
        )
        if reason is not None:
            self.world.carrier.decline_unassigned(offer, reason)
            return True
        offer.state = "confirmed"
        self.world._offer_epoch += 1
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        deal = self.world.deals[cargo.cargo_id]
        negotiation = self.world.negotiations.get(cargo.cargo_id)
        if negotiation is not None:
            negotiation.chosen = offer.offer_id
            negotiation.deal_wait_until = None
        self._post_forwarder(
            offer,
            "scheduled",
            {"deal_id": deal.deal_id, "truck_id": plan.truck_id, "eta_pickup": plan.load_start.isoformat()},
            f"Рейс назначен, сделка {deal.deal_id}.",
        )
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)
        self._release_others(cargo.cargo_id, keep=offer.offer_id)
        return True

    def _on_round_ask(self, forwarder_id: str, envelope: dict[str, Any]) -> bool:
        """Ставка запомненного предложения: в силе ли груз и сколько экспедитор платит сейчас."""
        offer = self.world.offers.get(str(envelope.get("offer_id") or ""))
        cargo = None if offer is None else self.world.cargos.get(offer.cargo_id)
        valid = (
            offer is not None
            and offer.forwarder_id == forwarder_id
            and offer.state not in {"released", "confirmed"}
            and cargo is not None
            and cargo.state in {"new", "searching"}
            and cargo.cargo_id not in self.world.deals
        )
        if offer is None or not self.world._conversation_open(offer.conversation_id):
            return False
        rate = None if not valid else float(offer.rate_rub)
        cargo_id = str(envelope.get("cargo_id") or offer.cargo_id)
        fields: dict[str, Any] = {
            "round_id": envelope.get("round_id"),
            "offer_id": offer.offer_id,
            "cargo_id": cargo_id,
            "valid": valid,
        }
        if rate is not None:
            fields["rate_rub"] = rate
            text = f"Да, груз {cargo_id} в силе, ставка {_money(rate)} ₽."
        else:
            text = f"Нет, груз {cargo_id} уже не предлагаю."
        answer = {"run": self.world.engine.run_id, "type": "round_answer", **fields}
        self.world._post_message(
            conversation_id=offer.conversation_id or "",
            sender=forwarder_id,
            recipient=offer.carrier_id,
            text=render(text, answer),
            envelope=answer,
        )
        return True

    def announce_closed(self, offer: Offer, plan: TripPlan) -> None:
        """Пара закрыта вместе: «Рейс назначен» и снятие остальных запросов по этому грузу."""
        offer.state = "confirmed"
        self.world._offer_epoch += 1
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        negotiation = self.world.negotiations.get(offer.cargo_id)
        if negotiation is not None and negotiation.forwarder_id == offer.forwarder_id:
            negotiation.chosen = offer.offer_id
            negotiation.deal_wait_until = None
        self.world._rating(offer.forwarder_id, offer.carrier_id).ready.add(offer.cargo_id)
        if offer.conversation_id and not self.world._conversation_open(offer.conversation_id):
            cargo = self.world.cargos.get(offer.cargo_id)
            title = (
                offer.cargo_id
                if cargo is None
                else f"ETK {offer.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"
            )
            reopened = self.world.bus.start(
                forwarder_id=offer.forwarder_id,
                carrier_id=offer.carrier_id,
                cargo_id=offer.cargo_id,
                title=title,
            )
            if reopened is not None:
                offer.conversation_id = reopened.conversation_id
        deal = self.world.deals[offer.cargo_id]
        self._post_forwarder(
            offer,
            "scheduled",
            {"deal_id": deal.deal_id, "truck_id": plan.truck_id, "eta_pickup": plan.load_start.isoformat()},
            f"Рейс назначен, сделка {deal.deal_id}.",
        )
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)
        self._release_others(offer.cargo_id, keep=offer.offer_id)

    def _release_others(self, cargo_id: str, *, keep: str | None) -> None:
        for offer in list(self.world.offers.values()):
            if offer.cargo_id == cargo_id and offer.offer_id != keep and offer.state in {"sent"} | LIVE_STATES:
                self._send_release(offer)

    def _open_negotiation(self, forwarder_id: str, cargo: Cargo) -> Negotiation:
        company = self.world._company(forwarder_id)
        quote = self.world.provider.quote(
            from_city_id=cargo.origin_city_id,
            to_city_id=cargo.dest_city_id,
            body_type=cargo.body_type,
            weight_t=LADDER_TONNAGE_T,
        )
        margin = starting_margin_pct(
            desired=company.policy.margin_pct,
            lift_max=company.policy.margin_lift_max_pct,
            spread=quote.spread_rub_per_km,
            mean_spread=self.world._mean_spread,
            roll=stream_rng(self.world.seed, f"margin:{cargo.cargo_id}").random(),
        )
        margin = max(company.policy.margin_floor_pct, margin)
        negotiation = Negotiation(forwarder_id=forwarder_id, margin_pct=margin)
        self._send_round(forwarder_id, cargo, negotiation)
        return negotiation

    def _advance_negotiation(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Опрос → сбор готовых в окне → предложение сделки лучшему → следующему при отказе или таймауте.

        Пока предложение сделки ждёт ответа, новые опросы и встречные ставки не идут; по истечении
        ``forwarder_deal_wait_min`` сделка предлагается следующему готовому без отзыва первого.
        Когда очередь пуста и живых предложений нет — прежняя логика раундов и снижения маржи.
        Встречная, ставшая приемлемой с ростом цены груза, уходит сразу, не дожидаясь раунда.
        В последние минуты дня новый раунд не начинается и живые предложения не снимаются:
        их закроет конец дня.
        """
        now = self.world.engine.clock.now
        if negotiation.next_round_at is not None:
            if now < negotiation.next_round_at:
                if not self._send_counters(forwarder_id, cargo, negotiation):
                    return False
                negotiation.next_round_at = None
                negotiation.pending_cut = False
                return True
            if not self.world._dialogs_allowed():
                negotiation.collect_until = None
                negotiation.next_round_at = self.world._next_morning(now)
                return False
            negotiation.next_round_at = None
            if negotiation.pending_cut:
                policy = self.world._company(forwarder_id).policy
                negotiation.margin_pct = reduce_margin(
                    negotiation.margin_pct, policy.margin_cut_points, policy.margin_floor_pct
                )
                negotiation.pending_cut = False
            self._send_round(forwarder_id, cargo, negotiation)
            return True
        offers = [
            self.world.offers[offer_id] for offer_id in negotiation.offered.values() if offer_id in self.world.offers
        ]
        if not offers:
            return False
        waiting = [
            self.world.offers[offer_id]
            for offer_id in negotiation.proposed
            if offer_id in self.world.offers and self.world.offers[offer_id].state in {"proposed", "agreed"}
        ]
        if waiting:
            if negotiation.deal_wait_until is not None and now < negotiation.deal_wait_until:
                return False
            nxt = self._next_ready(negotiation)
            if nxt is None:
                return False
            self._propose_deal(forwarder_id, negotiation, nxt)
            return True
        unread = any(offer_id not in self.world.offers for offer_id in negotiation.offered.values())
        if unread and negotiation.collect_until is not None and now < negotiation.collect_until:
            return False
        if self._send_counters(forwarder_id, cargo, negotiation):
            return True
        pending = [offer for offer in offers if offer.state == "sent"]
        if pending and negotiation.collect_until is not None and now < negotiation.collect_until:
            return False
        nxt = self._next_ready(negotiation)
        if nxt is not None:
            self._propose_deal(forwarder_id, negotiation, nxt)
            return True
        policy = self.world._company(forwarder_id).policy
        if any(offer.reason == "low_rate" for offer in offers) and negotiation.margin_pct > policy.margin_floor_pct:
            negotiation.pending_cut = True
            negotiation.next_round_at = self.world._later(now, policy.margin_cut_after_min * 60)
            return True
        negotiation.next_round_at = self.world._later(now, policy.next_round_hours * 3600)
        return True

    def _send_counters(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Отказавшему по ставке ТК сразу уходит его встречная ставка, если она не выше потолка экспедитора."""
        policy = self.world._company(forwarder_id).policy
        counters = self._counters(cargo, negotiation)
        batch: list[tuple[str, int]] = []
        for carrier_id, rate in counters.items():
            if carrier_id in negotiation.countered:
                continue
            offer_id = negotiation.offered.get(carrier_id)
            if offer_id is not None:
                offer = self.world.offers.get(offer_id)
                if offer is None or offer.state != "declined" or offer.reason != "low_rate":
                    continue
            batch.append((carrier_id, rate))
        if not batch or not self.world._dialogs_allowed():
            return False
        before = dict(negotiation.offered)
        negotiation.round += 1
        for carrier_id, rate in batch:
            self._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate)
            if negotiation.offered.get(carrier_id) != before.get(carrier_id):
                negotiation.countered.add(carrier_id)
        if negotiation.offered == before:
            negotiation.round -= 1
            return False
        seconds = self.world._deadline(policy.forwarder_collect_min, policy.forwarder_collect_floor_real_s)
        negotiation.collect_until = self.world._later(self.world.engine.clock.now, seconds)
        return True

    def _counters(self, cargo: Cargo, negotiation: Negotiation) -> dict[str, int]:
        """Последние встречные ставки ТК в этих переговорах, которые не выше потолка экспедитора (пол маржи) по текущей цене груза.

        Состояние предложения, причина отказа и встречная читаются с общей записи: отдельный конверт изменил бы раунд.
        """
        for carrier_id, offer_id in negotiation.offered.items():
            offer = self.world.offers.get(offer_id)
            if offer is not None and offer.state == "declined" and offer.counter_rate_rub is not None:
                negotiation.counters[carrier_id] = offer.counter_rate_rub
        policy = self.world._company(negotiation.forwarder_id).policy
        ceiling = offer_rate(cargo.price_rub or 0, policy.margin_floor_pct)
        return {carrier_id: rate for carrier_id, rate in negotiation.counters.items() if rate <= ceiling}

    def _send_round(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        """Ставка раунда не выше самой дешёвой приемлемой встречной; ТК со встречной получает ровно её.

        ТК, чья известная встречная выше потолка экспедитора, в раунд не попадает: её ответ заранее
        известен. Запрос ей уйдёт ровно по встречной, когда цена груза дорастёт до неё.
        """
        now = self.world.engine.clock.now
        if not self.world._dialogs_allowed():
            negotiation.next_round_at = self.world._next_morning(now)
            negotiation.collect_until = None
            return
        counters = self._counters(cargo, negotiation)
        priced_out = set(negotiation.counters) - set(counters)
        for offer_id in list(negotiation.offered.values()):
            offer = self.world.offers.get(offer_id)
            if offer is None:
                continue
            if offer.state in {"sent", "ready", "proposed"}:
                self.world._stop_stall(offer)
                offer.state = "released"
                self.world._offer_epoch += 1
            if offer.conversation_id and offer.state in {"declined", "released"}:
                self.world.bus.close(offer.conversation_id)
        negotiation.round += 1
        negotiation.offered = {}
        negotiation.countered = set()
        negotiation.proposed = []
        negotiation.deal_wait_until = None
        rate = min([offer_rate(cargo.price_rub or 0, negotiation.margin_pct), *counters.values()])
        policy = self.world._company(forwarder_id).policy
        seconds = self.world._deadline(policy.forwarder_collect_min, policy.forwarder_collect_floor_real_s)
        negotiation.collect_until = self.world._later(now, seconds)
        targets = [
            carrier_id for carrier_id in self.world._targets(forwarder_id, cargo) if carrier_id not in priced_out
        ]
        if not targets:
            negotiation.next_round_at = self.world._later(now, policy.next_round_hours * 3600)
            return
        cargo.state = "searching"
        for carrier_id in targets:
            self._send_offer(forwarder_id, carrier_id, cargo, negotiation, counters.get(carrier_id, rate))

    def _send_offer(
        self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation, rate: float
    ) -> None:
        self.world._offer_seq += 1
        offer_id = f"O-{cargo.cargo_id}-{negotiation.round}-{self.world._offer_seq}"
        title = f"ETK {cargo.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"
        conversation = self.world.bus.start(
            forwarder_id=forwarder_id,
            carrier_id=carrier_id,
            cargo_id=cargo.cargo_id,
            title=title,
        )
        if conversation is None:
            return
        envelope = {
            "run": self.world.engine.run_id,
            "type": "offer",
            "offer_id": offer_id,
            "cargo_id": cargo.cargo_id,
            "forwarder_id": forwarder_id,
            "from": cargo.origin,
            "to": cargo.dest,
            "weight_t": cargo.weight_t,
            "load_from": cargo.load_from.isoformat(),
            "load_to": cargo.load_to.isoformat(),
            "rate_rub": int(rate),
            "round": negotiation.round,
        }
        text = render(self._offer_text(conversation.conversation_id, cargo, envelope), envelope)
        self.world._post_message(
            conversation_id=conversation.conversation_id,
            sender=forwarder_id,
            recipient=carrier_id,
            text=text,
            envelope=envelope,
        )
        negotiation.offered[carrier_id] = offer_id

    def _previous_offer(self, conversation_id: str) -> dict[str, Any] | None:
        for message in reversed(self.world.bus.messages_in(conversation_id)):
            if message.envelope is not None and message.envelope.get("type") == "offer":
                return message.envelope
        return None

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict[str, Any]) -> str:
        """Первое предложение в диалоге описывает груз целиком, следующие — только изменившееся."""
        rate = _money(envelope["rate_rub"])
        previous = self._previous_offer(conversation_id)
        if previous is not None:
            static = ("from", "to", "weight_t", "load_from", "load_to")
            if all(previous.get(key) == envelope.get(key) for key in static):
                if previous.get("rate_rub") == envelope["rate_rub"]:
                    return f"Ставка прежняя: {rate} ₽."
                return f"Новая ставка {rate} ₽ (было {_money(previous['rate_rub'])} ₽)."
        return f"Груз {cargo.cargo_id} {self.world._route(cargo.origin, cargo.dest)}, ставка {rate} ₽."

    def _deal_rank(self, offer: Offer) -> tuple[datetime, float, float, str]:
        """Порядок готовых ТК: раньше подача, выше рейтинг (_score), дешевле ставка (встречная обычно дороже), код ТК."""
        return (
            offer.eta or self.world.engine.clock.now,
            -self.world._score(offer.forwarder_id, offer.carrier_id),
            offer.rate_rub,
            offer.carrier_id,
        )

    def _next_ready(self, negotiation: Negotiation) -> Offer | None:
        ready = [
            self.world.offers[offer_id]
            for offer_id in negotiation.offered.values()
            if offer_id in self.world.offers and self.world.offers[offer_id].state == "ready"
        ]
        return min(ready, key=self._deal_rank) if ready else None

    def _propose_deal(self, forwarder_id: str, negotiation: Negotiation, offer: Offer) -> None:
        if not self.world._conversation_open(offer.conversation_id):
            offer.state = "released"
            self.world._offer_epoch += 1
            return
        policy = self.world._company(forwarder_id).policy
        offer.state = "proposed"
        self.world._offer_epoch += 1
        negotiation.proposed.append(offer.offer_id)
        seconds = self.world._deadline(policy.forwarder_deal_wait_min, policy.forwarder_deal_wait_floor_real_s)
        negotiation.deal_wait_until = self.world._later(self.world.engine.clock.now, seconds)
        self._post_forwarder(
            offer,
            "propose_deal",
            {"cargo_id": offer.cargo_id, "rate_rub": int(offer.rate_rub), "truck_id": offer.truck_id},
            f"Предлагаю заключить сделку по ставке {_money(offer.rate_rub)} ₽.",
        )

    def _send_release(self, offer: Offer) -> None:
        self.world._stop_stall(offer)
        offer.state = "released"
        self.world._offer_epoch += 1
        self._post_forwarder(offer, "release", {}, "Снимаю.")

    def _post_forwarder(self, offer: Offer, kind: str, fields: dict[str, Any], text: str) -> None:
        conversation_id = offer.conversation_id
        if conversation_id is None or not self.world._conversation_open(conversation_id):
            return
        envelope = {"run": self.world.engine.run_id, "type": kind, "offer_id": offer.offer_id, **fields}
        self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.forwarder_id,
            recipient=offer.carrier_id,
            text=render(text, envelope),
            envelope=envelope,
        )

    def _targets(self, forwarder_id: str, cargo: Cargo) -> list[str]:
        system = self.world.engine.scenario.policy
        own = self.world._company(forwarder_id).policy
        carriers = [company.company_id for company in self.world._carriers_companies()]
        carriers.sort(
            key=lambda carrier_id: (
                -self.world._score(forwarder_id, carrier_id),
                self.world._rating(forwarder_id, carrier_id).accepted,
                carrier_id,
            )
        )
        if not carriers:
            return []
        start = self.world.rotation % len(carriers)
        self.world.rotation += 1
        ordered = carriers[start:] + carriers[:start]
        slots = system.open_dialogs_max - self.world.bus.open_count(forwarder_id)
        limit = own.fanout_local
        chosen: list[str] = []
        for carrier_id in ordered:
            if len(chosen) >= limit or len(chosen) >= slots:
                break
            if self.world.bus.open_count(carrier_id) >= system.open_dialogs_max:
                continue
            chosen.append(carrier_id)
        return chosen
