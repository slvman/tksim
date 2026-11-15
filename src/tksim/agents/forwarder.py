"""Экспедитор: опрос, раунды, предложение сделки и бронь.

Сообщения уходят только от имени экспедитора. Отказ от имени ТК публикует CarrierAgent.
Ответы ТК читаются с общей записи предложения: отдельный конверт изменил бы порядок рассылки.

Первый раунд — запрос цены (`ask_price`) без ставки экспедитора (может уйти нескольким ТК).
Дальше опрос со ставкой последовательный: одновременно живёт не больше одного offer
(sent/ready/proposed/agreed). Следующая ТК из очереди получает ставку только после отказа,
таймаута окна сбора или снятия. Так экспедитор реже снимает уже принятые предложения
и реже роняет рейтинг у ТК.

Отказ «не успеть к погрузке» (`late`) закрывает исходящие опросы этого груза этой ТК.
Рост цены заказчика их не возобновляет. Входящий запрос самой ТК экспедитор по-прежнему отвечает.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from tksim.agents.rules import carrier_ask_too_high, offer_rate, reduce_margin, starting_margin_pct
from tksim.bus.envelope import render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo
from tksim.money import rubles
from tksim.rates.quote import LADDER_TONNAGE_T
from tksim.sim.planner import TripPlan, load_deadline
from tksim.sim.types import LIVE_STATES, Negotiation, Offer, _money
from tksim.world.clock import MSK

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim


def _proposal_text(rate_rub: float) -> str:
    return f"Предлагаю заключить сделку по ставке {_money(rate_rub)} ₽."


class ForwarderAgent:
    """Решения экспедитора. Публикует: ask_price, offer, propose_deal, deal_confirm, release, scheduled, round_answer."""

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
                # Общий лот ведёт экспедитор из видимости, даже если его видит и ТК.
                # ТК может забрать лот своим парком раньше в этом же проходе; сама видимость опрос не глушит.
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
        existing = None if cargo is None else self.world.deals.get(cargo.cargo_id)
        if cargo is not None and existing is not None and existing.offer_id == offer.offer_id:
            plan = self.world.plans.get(cargo.cargo_id)
            offer.state = "confirmed"
            self.world._offer_epoch += 1
            offer.truck_id = existing.truck_id
            if plan is not None:
                offer.eta = plan.load_start
            negotiation = self.world.negotiations.get(cargo.cargo_id)
            if negotiation is not None:
                negotiation.chosen = offer.offer_id
                negotiation.deal_wait_until = None
                negotiation.queue.clear()
                negotiation.pending_rates.clear()
                negotiation.awaiting_counter.clear()
            fields: dict[str, Any] = {"deal_id": existing.deal_id, "truck_id": existing.truck_id}
            if plan is not None:
                fields["eta_pickup"] = plan.load_start.isoformat()
            self._post_forwarder(
                offer,
                "scheduled",
                fields,
                f"Рейс назначен, сделка {existing.deal_id}.",
            )
            if offer.conversation_id:
                self.world.bus.close(offer.conversation_id)
            self._release_others(cargo.cargo_id, keep=offer.offer_id)
            return True
        if cargo is None or cargo.cargo_id in self.world.deals or cargo.state not in {"new", "searching"}:
            self._send_release(offer)
            return True
        plan = self.world.carrier.plan_for_booking(offer, envelope.get("truck_id"))
        if plan is None:
            return True
        reason = self.world.carrier.book_plan(
            plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=offer.rate_rub,
            offer_id=offer.offer_id,
            negotiate=True,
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
            negotiation.queue.clear()
            negotiation.pending_rates.clear()
            negotiation.awaiting_counter.clear()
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
        """В силе ли груз и какая ставка уже названа. Запрос цены новую сумму не получает.

        ТК, которая ищет обратный груз (``seek: return``), спрашивает о самом грузе, а не о прежнем
        запросе: груз в силе, пока он ищет машину, даже если тот запрос уже снят. Ставку по снятому
        запросу экспедитор не повторяет, а заново спрашивает ставку ТК: её прежняя ставка считалась
        с другой подачей.
        """
        offer = self.world.offers.get(str(envelope.get("offer_id") or ""))
        cargo = None if offer is None else self.world.cargos.get(offer.cargo_id)
        seeking = envelope.get("seek") == "return"
        withdrawn = offer is not None and offer.state in {"released", "confirmed"}
        valid = (
            offer is not None
            and offer.forwarder_id == forwarder_id
            and (seeking or not withdrawn)
            and cargo is not None
            and cargo.state in {"new", "searching"}
            and cargo.cargo_id not in self.world.deals
        )
        if offer is None or not self.world._conversation_open(offer.conversation_id):
            return False
        # Запрос цены ставки не содержит. Ноль из offer.rate_rub здесь не ставка.
        named = None if not valid or offer.ask_price or withdrawn else float(offer.rate_rub)
        cargo_id = str(envelope.get("cargo_id") or offer.cargo_id)
        fields: dict[str, Any] = {
            "round_id": envelope.get("round_id"),
            "offer_id": offer.offer_id,
            "cargo_id": cargo_id,
            "valid": valid,
        }
        if named is not None:
            fields["rate_rub"] = named
            text = f"Да, груз {cargo_id} в силе, ставка {_money(named)} ₽."
        elif valid:
            text = f"Да, груз {cargo_id} в силе, ставка ещё не названа."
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
        if seeking and not (valid and cargo is not None and self._ask_price_again(forwarder_id, offer, cargo)):
            # Продолжать нечем. Диалог, который ТК открыла этим вопросом, слот не занимает.
            if envelope.get("reopened") is True and offer.state not in {"sent"} | LIVE_STATES:
                self.world.bus.close(offer.conversation_id or "")
        return True

    def _ask_price_again(self, forwarder_id: str, asked: Offer, cargo: Cargo) -> bool:
        """ТК ищет обратный груз: экспедитор заново спрашивает её ставку по этому грузу.

        Запрос цены в переговорах один, но прежняя ставка ТК считалась с другой подачей машины,
        и из-за неё ТК могла выпасть из раундов. Новая ставка заменяет прежнюю, дальше обычные
        правила: приемлема — опрос ровно по ней, выше потолка — максимум или закрытый диалог.
        Запрос не уходит, если переговоров по грузу нет, диалоги уже не открываются, ТК стоит
        в очереди раунда, по ней идёт живой опрос или она отказывала «не успеть к погрузке».
        """
        negotiation = self.world.negotiations.get(cargo.cargo_id)
        if negotiation is None or negotiation.forwarder_id != forwarder_id or not negotiation.price_asked:
            return False
        if not self.world._dialogs_allowed():
            return False
        carrier_id = asked.carrier_id
        if carrier_id in negotiation.queue:
            return False
        current_id = negotiation.offered.get(carrier_id)
        current = None if current_id is None else self.world.offers.get(current_id)
        if current_id is not None and (current is None or current.state in {"sent"} | LIVE_STATES):
            return False
        self._send_ask_price(forwarder_id, carrier_id, cargo, negotiation)
        if negotiation.offered.get(carrier_id) == current_id:
            return False
        if current is not None and current.ask_price and current.state == "quoted":
            current.state = "released"
            self.world._offer_epoch += 1
        # Новая ставка ТК получает свой ответ, даже если на прежнюю в этом раунде уже отвечали.
        negotiation.countered.discard(carrier_id)
        negotiation.awaiting_counter.discard(carrier_id)
        negotiation.reask_at = self.world.engine.clock.now
        return True

    def announce_closed(self, offer: Offer, plan: TripPlan) -> None:
        """Пара уже подтверждена в диалоге: «Рейс назначен» и снятие остальных запросов по этому грузу."""
        offer.state = "confirmed"
        self.world._offer_epoch += 1
        offer.truck_id = plan.truck_id
        offer.eta = plan.load_start
        negotiation = self.world.negotiations.get(offer.cargo_id)
        if negotiation is not None and negotiation.forwarder_id == offer.forwarder_id:
            negotiation.chosen = offer.offer_id
            negotiation.deal_wait_until = None
        self.world._rating(offer.forwarder_id, offer.carrier_id).ready.add(offer.cargo_id)
        self._ensure_dialog(offer)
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
            if offer.cargo_id == cargo_id and offer.offer_id != keep and offer.state in {"sent", "quoted"} | LIVE_STATES:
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
        """Запрос цены / опрос со ставкой → ответ → следующая из очереди → предложение сделки.

        Пока предложение сделки ждёт ответа, новые опросы и встречные ставки не идут; по истечении
        ``forwarder_deal_wait_min`` сделка предлагается следующему готовому без отзыва первого.
        Когда очередь пуста и живых предложений нет — прежняя логика раундов и снижения маржи.
        Встречная, ставшая приемлемой с ростом цены груза, уходит сразу, не дожидаясь раунда.
        В последние минуты дня новый раунд не начинается и живые предложения не снимаются:
        их закроет конец дня.
        """
        now = self.world.engine.clock.now
        if negotiation.reask_at is not None:
            # ТК, которая ищет обратный груз, только что получила новый запрос цены. Её ставка придёт
            # в этом же проходе шины: новый раунд и ответ на прежнюю ставку её не опережают.
            if negotiation.reask_at == now and any(
                offer_id not in self.world.offers for offer_id in negotiation.offered.values()
            ):
                return False
            negotiation.reask_at = None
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
        if not offers and not negotiation.queue:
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
        live = self._live_offers(negotiation)
        pending = [offer for offer in live if offer.state == "sent"]
        if pending and negotiation.collect_until is not None and now < negotiation.collect_until:
            return False
        if pending:
            for offer in pending:
                self._timeout_sent(offer)
            if self._outreach_next(forwarder_id, cargo, negotiation):
                return True
        # Сначала оставшиеся ТК раунда той же ставкой, потом ответы на ставки ТК отдельным раундом.
        if self._outreach_next(forwarder_id, cargo, negotiation):
            return True
        if self._send_counters(forwarder_id, cargo, negotiation):
            return True
        nxt = self._next_ready(negotiation)
        if nxt is not None:
            self._propose_deal(forwarder_id, negotiation, nxt)
            return True
        if negotiation.queue:
            return False
        policy = self.world._company(forwarder_id).policy
        if any(
            offer.reason == "low_rate" for offer in offers if offer.state == "declined"
        ) and negotiation.margin_pct > policy.margin_floor_pct:
            negotiation.pending_cut = True
            negotiation.next_round_at = self.world._later(now, policy.margin_cut_after_min * 60)
            return True
        negotiation.next_round_at = self.world._later(now, policy.next_round_hours * 3600)
        return True

    def _live_offers(self, negotiation: Negotiation) -> list[Offer]:
        return [
            self.world.offers[offer_id]
            for offer_id in negotiation.offered.values()
            if offer_id in self.world.offers and self.world.offers[offer_id].state in {"sent"} | LIVE_STATES
        ]

    def _timeout_sent(self, offer: Offer) -> None:
        """Окно сбора вышло, ответа нет — снимаем опрос без штрафа рейтинга (это не предварительная сделка)."""
        if offer.state != "sent":
            return
        self.world._stop_stall(offer)
        offer.state = "released"
        self.world._offer_epoch += 1
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)

    def _outreach_next(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Уходит ровно один следующий offer со ставкой из очереди, если сейчас нет живого опроса."""
        if self._live_offers(negotiation):
            return False
        if not self.world._dialogs_allowed():
            return False
        while negotiation.queue:
            carrier_id = negotiation.queue.pop(0)
            rate = negotiation.pending_rates.pop(
                carrier_id,
                float(offer_rate(cargo.price_rub or 0, negotiation.margin_pct)),
            )
            basis = negotiation.pending_basis.pop(carrier_id, "margin")
            previous_id = negotiation.offered.get(carrier_id)
            previous = None if previous_id is None else self.world.offers.get(previous_id)
            self._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate, basis=basis)
            if negotiation.offered.get(carrier_id) == previous_id:
                continue
            if previous is not None and previous.ask_price and previous.state == "quoted":
                previous.state = "released"
                self.world._offer_epoch += 1
            if carrier_id in negotiation.awaiting_counter:
                negotiation.countered.add(carrier_id)
                negotiation.awaiting_counter.discard(carrier_id)
            policy = self.world._company(forwarder_id).policy
            seconds = self.world._deadline(policy.forwarder_collect_min, policy.forwarder_collect_floor_real_s)
            negotiation.collect_until = self.world._later(self.world.engine.clock.now, seconds)
            return True
        return False

    def _send_counters(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Ответ на ставку ТК: приемлемую берём как ставку сделки; выше потолка — шлём максимум экспедитора.

        Приемлема встреча/ответ на запрос цены не выше потолка (пол маржи) по текущей цене груза.
        Потолок — наибольшая ставка, которую экспедитор готов платить; уходит один раз, в ``countered``
        не ставится, чтобы при росте цены встречная могла уйти позже. Опросы со ставкой — по одной.

        Если ставка ТК строго больше текущей ставки экспедитора более чем на ``CARRIER_ASK_OVER_PCT``,
        свою цену не называем: диалог закрывается. Встречная остаётся в ``counters`` — когда потолок
        дорастёт, уйдёт точный ``offer`` по ней.
        """
        policy = self.world._company(forwarder_id).policy
        ceiling = offer_rate(cargo.price_rub or 0, policy.margin_floor_pct)
        late = self._late_carriers(forwarder_id, cargo.cargo_id)
        counters = self._counters(cargo, negotiation)
        batch: list[tuple[str, int]] = []
        exact: set[str] = set()
        for carrier_id, rate in counters.items():
            if carrier_id in late:
                continue
            if carrier_id in negotiation.countered or carrier_id in negotiation.awaiting_counter:
                continue
            if carrier_id in negotiation.queue:
                continue
            offer_id = negotiation.offered.get(carrier_id)
            offer = None if offer_id is None else self.world.offers.get(offer_id)
            if offer_id is not None:
                if offer is None or not self._awaits_rate_answer(offer):
                    continue
            # _counters уже оставил только доступные встречные: прежняя ставка
            # отклонённого предложения больше не ограничивает точное принятие.
            batch.append((carrier_id, rate))
            exact.add(carrier_id)
        for carrier_id, offer_id in negotiation.offered.items():
            if carrier_id in late or carrier_id in negotiation.countered or carrier_id in exact:
                continue
            if carrier_id in negotiation.queue or carrier_id in negotiation.awaiting_counter:
                continue
            offer = self.world.offers.get(offer_id)
            if (
                offer is None
                or not offer.ask_price
                or offer.state != "quoted"
                or offer.counter_rate_rub is None
                or offer.counter_rate_rub <= ceiling
            ):
                continue
            if offer.high_ask_closed or carrier_ask_too_high(
                offer.counter_rate_rub, self._gap_reference_rate(offer, ceiling)
            ):
                self._close_high_ask_dialog(offer)
                continue
            batch.append((carrier_id, ceiling))
        if not batch or not self.world._dialogs_allowed():
            return False
        if self._live_offers(negotiation):
            return False
        negotiation.round += 1
        for carrier_id, rate in batch:
            negotiation.queue.append(carrier_id)
            negotiation.pending_rates[carrier_id] = rate
            negotiation.pending_basis[carrier_id] = "counter" if carrier_id in exact else "ceiling"
            if carrier_id in exact:
                negotiation.awaiting_counter.add(carrier_id)
        if not self._outreach_next(forwarder_id, cargo, negotiation):
            negotiation.round -= 1
            for carrier_id, _rate in batch:
                if carrier_id in negotiation.queue:
                    negotiation.queue.remove(carrier_id)
                negotiation.pending_rates.pop(carrier_id, None)
                negotiation.pending_basis.pop(carrier_id, None)
                negotiation.awaiting_counter.discard(carrier_id)
            return False
        return True

    @staticmethod
    def _gap_reference_rate(offer: Offer, ceiling: int) -> int:
        """Ставка экспедитора для порога 10%: уже названная в диалоге, иначе потолок."""
        if offer.ask_price or not offer.rate_rub:
            return ceiling
        return int(offer.rate_rub)

    def _close_high_ask_dialog(self, offer: Offer) -> None:
        """Ставка ТК слишком выше ставки экспедитора — свою цену не предлагаем, диалог закрываем."""
        offer.high_ask_closed = True
        if offer.conversation_id and self.world._conversation_open(offer.conversation_id):
            self.world.bus.close(offer.conversation_id)

    @staticmethod
    def _awaits_rate_answer(offer: Offer) -> bool:
        """ТК назвала ставку: ответ на запрос цены или отказ «низкая ставка» со встречной."""
        if offer.state == "quoted" and offer.counter_rate_rub is not None:
            return True
        return offer.state == "declined" and offer.reason == "low_rate" and offer.counter_rate_rub is not None

    def _counters(self, cargo: Cargo, negotiation: Negotiation) -> dict[str, int]:
        """Последние ставки ТК в этих переговорах, которые не выше потолка экспедитора (пол маржи) по текущей цене груза.

        Состояние предложения, причина отказа и встречная читаются с общей записи: отдельный конверт изменил бы раунд.
        """
        for carrier_id, offer_id in negotiation.offered.items():
            offer = self.world.offers.get(offer_id)
            if offer is not None and offer.counter_rate_rub is not None and self._awaits_rate_answer(offer):
                negotiation.counters[carrier_id] = offer.counter_rate_rub
        policy = self.world._company(negotiation.forwarder_id).policy
        ceiling = offer_rate(cargo.price_rub or 0, policy.margin_floor_pct)
        return {carrier_id: rate for carrier_id, rate in negotiation.counters.items() if rate <= ceiling}

    def _send_round(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        """Первый раунд — запрос цены у ТК без ставки экспедитора. Дальше — ставка раунда по одной ТК.

        Ставка раунда не выше самой дешёвой приемлемой встречной; ТК со встречной получает ровно её.
        ТК, чья известная встречная выше потолка экспедитора, в раунд не попадает: её ответ заранее
        известен. Запрос ей уйдёт ровно по встречной, когда цена груза дорастёт до неё.
        Отказ «не успеть к погрузке» в очередь не попадает и ростом цены не снимается.
        """
        now = self.world.engine.clock.now
        if not self.world._dialogs_allowed():
            negotiation.next_round_at = self.world._next_morning(now)
            negotiation.collect_until = None
            return
        ask_first = not negotiation.price_asked
        counters = {} if ask_first else self._counters(cargo, negotiation)
        priced_out = set() if ask_first else set(negotiation.counters) - set(counters)
        for offer_id in list(negotiation.offered.values()):
            offer = self.world.offers.get(offer_id)
            if offer is None:
                continue
            if offer.state in {"sent", "ready", "proposed", "quoted"}:
                prior = offer.state
                self.world._stop_stall(offer)
                offer.state = "released"
                self.world._offer_epoch += 1
                if prior == "proposed":
                    self.world._note_cancel(
                        canceller=offer.forwarder_id,
                        other=offer.carrier_id,
                        cargo_id=offer.cargo_id,
                    )
            if offer.conversation_id and offer.state in {"declined", "released"}:
                self.world.bus.close(offer.conversation_id)
        negotiation.round += 1
        negotiation.offered = {}
        negotiation.countered = set()
        negotiation.awaiting_counter = set()
        negotiation.proposed = []
        negotiation.deal_wait_until = None
        negotiation.queue = []
        negotiation.pending_rates = {}
        negotiation.pending_basis = {}
        policy = self.world._company(forwarder_id).policy
        seconds = self.world._deadline(policy.forwarder_collect_min, policy.forwarder_collect_floor_real_s)
        negotiation.collect_until = self.world._later(now, seconds)
        late = self._late_carriers(forwarder_id, cargo.cargo_id)
        targets = [
            carrier_id
            for carrier_id in self.world._targets(forwarder_id, cargo)
            if carrier_id not in priced_out and carrier_id not in late
        ]
        if not targets:
            negotiation.next_round_at = self.world._later(now, policy.next_round_hours * 3600)
            return
        cargo.state = "searching"
        self.world._mark_cargo(cargo, now)
        if ask_first:
            negotiation.price_asked = True
            for carrier_id in targets:
                self._send_ask_price(forwarder_id, carrier_id, cargo, negotiation)
            return
        margin_rate = offer_rate(cargo.price_rub or 0, negotiation.margin_pct)
        rate = min([margin_rate, *counters.values()])
        negotiation.queue = list(targets)
        negotiation.pending_rates = {carrier_id: float(counters.get(carrier_id, rate)) for carrier_id in targets}
        negotiation.pending_basis = {
            carrier_id: ("counter" if carrier_id in counters or rate < margin_rate else "margin")
            for carrier_id in targets
        }
        self._outreach_next(forwarder_id, cargo, negotiation)

    def _dialog_title(self, cargo: Cargo) -> str:
        return f"ETK {cargo.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"

    def _start_dialog(self, forwarder_id: str, carrier_id: str, cargo: Cargo) -> str | None:
        conversation = self.world.bus.start(
            forwarder_id=forwarder_id,
            carrier_id=carrier_id,
            cargo_id=cargo.cargo_id,
            title=self._dialog_title(cargo),
        )
        return None if conversation is None else conversation.conversation_id

    def _late_carriers(self, forwarder_id: str, cargo_id: str) -> set[str]:
        """ТК, которым этот груз экспедитор больше не предлагает.

        Повод — уже полученный отказ ``late`` («не успеть к погрузке»). Рост цены заказчика
        отказ не снимает. Другой груз и другая причина отказа здесь не учитываются.
        Входящий запрос самой ТК (она пишет первой) этот набор не пополняет и не стирает.
        """
        return {
            offer.carrier_id
            for offer in self.world.offers.values()
            if offer.forwarder_id == forwarder_id
            and offer.cargo_id == cargo_id
            and offer.state == "declined"
            and offer.reason == "late"
        }

    def _send_ask_price(self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        """Первое сообщение диалога: описание груза и запрос ставки ТК, без ставки экспедитора."""
        if carrier_id in self._late_carriers(forwarder_id, cargo.cargo_id):
            return
        self.world._offer_seq += 1
        offer_id = f"O-{cargo.cargo_id}-{negotiation.round}-{self.world._offer_seq}"
        conversation_id = self._start_dialog(forwarder_id, carrier_id, cargo)
        if conversation_id is None:
            return
        envelope = {
            "run": self.world.engine.run_id,
            "type": "ask_price",
            "offer_id": offer_id,
            "cargo_id": cargo.cargo_id,
            "forwarder_id": forwarder_id,
            "from": cargo.origin,
            "to": cargo.dest,
            "weight_t": cargo.weight_t,
            "round": negotiation.round,
        }
        route = self.world._route(cargo.origin, cargo.dest)
        # Те же «даты погрузки», что в шапке карточки груза: окна нет — «погрузка до» срока снятия.
        load = f"погрузка до {load_deadline(self.world.engine, cargo).astimezone(MSK):%d.%m}"
        text = render(f"Груз {cargo.cargo_id} {route}, {load}, какая ставка на перевозку?", envelope)
        self.world._post_message(
            conversation_id=conversation_id,
            sender=forwarder_id,
            recipient=carrier_id,
            text=text,
            envelope=envelope,
        )
        negotiation.offered[carrier_id] = offer_id

    def _send_offer(
        self,
        forwarder_id: str,
        carrier_id: str,
        cargo: Cargo,
        negotiation: Negotiation,
        rate: float,
        *,
        basis: str = "margin",
    ) -> None:
        if carrier_id in self._late_carriers(forwarder_id, cargo.cargo_id):
            return
        self.world._offer_seq += 1
        offer_id = f"O-{cargo.cargo_id}-{negotiation.round}-{self.world._offer_seq}"
        conversation_id = self._start_dialog(forwarder_id, carrier_id, cargo)
        if conversation_id is None:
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
            "rate_rub": int(rate),
            "round": negotiation.round,
            **self._offer_rate_parts(cargo, negotiation, int(rate), basis),
        }
        text = render(self._offer_text(conversation_id, cargo, envelope), envelope)
        self.world._post_message(
            conversation_id=conversation_id,
            sender=forwarder_id,
            recipient=carrier_id,
            text=text,
            envelope=envelope,
        )
        negotiation.offered[carrier_id] = offer_id

    def _offer_rate_parts(
        self,
        cargo: Cargo,
        negotiation: Negotiation,
        rate: int,
        basis: str,
    ) -> dict[str, Any]:
        """Разбивка ставки экспедитора: цена груза, маржа и основание (своя / встречная ТК / потолок)."""
        price = rubles(cargo.price_rub or 0)
        policy = self.world._company(negotiation.forwarder_id).policy
        if basis == "ceiling":
            margin_pct = float(policy.margin_floor_pct)
        elif basis == "counter":
            margin_pct = round((price - rate) / price * 100, 1) if price else 0.0
        else:
            margin_pct = float(negotiation.margin_pct)
            basis = "margin"
        return {
            "price_rub": price,
            "margin_pct": margin_pct,
            "margin_rub": price - rate,
            "rate_basis": basis,
        }

    def _previous_rate_message(self, conversation_id: str) -> dict[str, Any] | None:
        for message in reversed(self.world.bus.messages_in(conversation_id)):
            if message.envelope is None:
                continue
            if message.envelope.get("type") == "offer" and "rate_rub" in message.envelope:
                return message.envelope
            if message.envelope.get("type") == "ask_price":
                return message.envelope
        return None

    def _previous_offer(self, conversation_id: str) -> dict[str, Any] | None:
        return self._previous_rate_message(conversation_id)

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict[str, Any]) -> str:
        """После запроса цены или прошлого опроса со ставкой — только изменение ставки; иначе груз целиком."""
        rate = _money(envelope["rate_rub"])
        previous = self._previous_rate_message(conversation_id)
        if previous is not None:
            static = ("from", "to", "weight_t")
            if all(previous.get(key) == envelope.get(key) for key in static):
                if previous.get("type") == "ask_price" or "rate_rub" not in previous:
                    return f"Моя ставка {rate} ₽."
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
            _proposal_text(offer.rate_rub),
        )

    def post_deal_confirm(self, offer: Offer, *, truck_id: str | None, eta_pickup: str) -> bool:
        """«Подтверждаю перевозку.» после предложения ТК по ответу «в силе». False — диалог закрыт.

        Реплика сразу снята с ящика ТК: закрытие круга само бронирует дальше,
        а не ждёт разбора подтверждения как обычного шага.
        """
        return self._post_forwarder(
            offer,
            "deal_confirm",
            {"truck_id": truck_id, "eta_pickup": eta_pickup},
            "Подтверждаю перевозку.",
            ack=True,
        )

    def _ensure_dialog(self, offer: Offer) -> bool:
        if self.world._conversation_open(offer.conversation_id):
            return True
        if not offer.conversation_id:
            return False
        cargo = self.world.cargos.get(offer.cargo_id)
        title = (
            offer.cargo_id if cargo is None else f"ETK {offer.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"
        )
        reopened = self.world.bus.start(
            forwarder_id=offer.forwarder_id,
            carrier_id=offer.carrier_id,
            cargo_id=offer.cargo_id,
            title=title,
        )
        if reopened is None:
            return False
        offer.conversation_id = reopened.conversation_id
        return True

    def _send_release(self, offer: Offer) -> None:
        """Снимает запрос. «Снимаю.» — только если экспедитор уже назвал ставку.

        Запрос цены (``ask_price`` в ``sent`` или ``quoted``) ставки экспедитора не содержит.
        Диалог закрывается молча, как при новом раунде и в конце дня.
        """
        prior = offer.state
        self.world._stop_stall(offer)
        offer.state = "released"
        self.world._offer_epoch += 1
        if prior in {"proposed", "agreed"}:
            self.world._note_cancel(
                canceller=offer.forwarder_id,
                other=offer.carrier_id,
                cargo_id=offer.cargo_id,
            )
        if offer.ask_price and prior in {"sent", "quoted"}:
            if offer.conversation_id:
                self.world.bus.close(offer.conversation_id)
            return
        self._post_forwarder(offer, "release", {}, "Снимаю.")

    def _post_forwarder(
        self,
        offer: Offer,
        kind: str,
        fields: dict[str, Any],
        text: str,
        *,
        ack: bool = False,
    ) -> bool:
        conversation_id = offer.conversation_id
        if conversation_id is None or not self.world._conversation_open(conversation_id):
            return False
        envelope = {"run": self.world.engine.run_id, "type": kind, "offer_id": offer.offer_id, **fields}
        message = self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.forwarder_id,
            recipient=offer.carrier_id,
            text=render(text, envelope),
            envelope=envelope,
        )
        if ack:
            self.world.bus.ack(message.message_id)
        return True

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
        # Без груза отказ не к чему привязать: отбор только по рейтингу и свободным диалогам.
        late: set[str] = set()
        if cargo is not None:
            late = self._late_carriers(forwarder_id, cargo.cargo_id)
        chosen: list[str] = []
        for carrier_id in ordered:
            if len(chosen) >= limit or len(chosen) >= slots:
                break
            if carrier_id in late:
                continue
            if self.world.bus.open_count(carrier_id) >= system.open_dialogs_max:
                continue
            chosen.append(carrier_id)
        return chosen
