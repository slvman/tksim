"""Экспедитор: опрос, раунды, предложение сделки и бронь.

Сообщения уходят только от имени экспедитора. Отказ от имени ТК публикует CarrierAgent.
Ответы ТК читаются с общей записи предложения: отдельный конверт изменил бы порядок рассылки.

Первый раунд — запрос цены (`ask_price`): экспедитор сразу называет свою ставку
(цена × (1 − маржа переговоров), маржа уже с надбавкой за разброс) и может спросить
нескольких ТК. В том же диалоге эту сумму он больше не повторяет.
Дальше опрос со ставкой последовательный: одновременно живёт не больше одного offer
(sent/ready/proposed/agreed). Следующая ТК из очереди получает ставку только после отказа,
таймаута окна сбора или снятия. Так экспедитор реже снимает уже принятые предложения
и реже роняет рейтинг у ТК.

Отказ «не успеть к погрузке» (`late`) закрывает исходящие опросы этого груза этой ТК.
Рост цены заказчика их не возобновляет. Входящий запрос самой ТК экспедитор по-прежнему отвечает.

Порядок шагов — схема компании (``tksim.forwarder_algorithm``): новый груз, раунд, шаг переговоров,
подтверждение ТК и её вопрос «груз ещё в силе?» идут от своего входа по связям до блока без выхода.
Встроенная схема повторяет порядок, который раньше был зашит здесь. Любая правка этого порядка
сразу вносится в блоки и во встроенную схему, правка схемы — сюда.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from tksim.agents.rules import (
    CARRIER_ASK_OVER_PCT,
    carrier_ask_too_high,
    offer_rate,
    reduce_margin,
    starting_margin_pct,
)
from tksim.algorithm import Node
from tksim.bus.envelope import PREFIX, render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo
from tksim.forwarder_algorithm import ASKED, CARGO, CONFIRM, DEFAULT_ALGORITHM, ROUND, STEP
from tksim.money import rubles
from tksim.rates.quote import LADDER_TONNAGE_T
from tksim.sim.planner import TripPlan, load_deadline
from tksim.sim.types import LIVE_STATES, Negotiation, Offer, _money
from tksim.world.clock import MSK
from tksim.world.movement import seconds_until_close

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim


def _proposal_text(rate_rub: float) -> str:
    return f"Предлагаю заключить сделку по ставке {_money(rate_rub)} ₽."


def _visible_text(text: str) -> str:
    """Текст сообщения без служебной строки конверта."""
    return "\n".join(line for line in text.splitlines() if not line.startswith(PREFIX))


def _amount_written(text: str, amount: int) -> bool:
    """Сумма написана целиком, а не как хвост более длинного числа.

    ``11 200 ₽`` входит в ``111 200 ₽`` как подстрока. Перед суммой не должно быть цифры.
    """
    token = f"{_money(amount)} ₽"
    start = 0
    while True:
        index = text.find(token, start)
        if index < 0:
            return False
        if index == 0 or not text[index - 1].isdigit():
            return True
        start = index + 1


@dataclass
class _Step:
    """Один проход схемы экспедитора: от входа до блока без выхода."""

    forwarder_id: str
    stage: str
    cargo: Cargo | None = None
    negotiation: Negotiation | None = None
    # Запрос, по которому пришёл ход ТК: подтверждение перевозки или вопрос «ещё в силе?».
    offer: Offer | None = None
    envelope: dict[str, Any] | None = None
    # Что вернёт проход: мир изменился, шаг прогона стоит повторить.
    changed: bool = False
    # Раунд: приемлемые ставки ТК и ТК со ставкой выше потолка — как было до снятия прошлого раунда.
    facts: tuple[dict[str, int], set[str]] | None = None
    targets: list[str] | None = None
    # Машина, забронированная в этом проходе.
    plan: TripPlan | None = None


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

        Дальше — схема от входа «ТК подтвердила перевозку». Груз уже ушёл другому ТК — «Снимаю».
        Машина занята, не успевает или ставка больше не проходит — отказ публикует ТК,
        экспедитор идёт к следующему готовому.
        """
        offer = self.world.offers.get(str(envelope.get("offer_id")))
        if offer is None or offer.forwarder_id != forwarder_id or offer.state != "agreed":
            return False
        flow = _Step(
            forwarder_id,
            CONFIRM,
            cargo=self.world.cargos.get(offer.cargo_id),
            negotiation=self.world.negotiations.get(offer.cargo_id),
            offer=offer,
            envelope=envelope,
            changed=True,
        )
        return self._run(flow, "fw_confirm")

    def _booked(self, flow: _Step) -> bool:
        """Машина по этому предложению уже забронирована: ТК закрыла круг до разбора подтверждения."""
        offer = cast(Offer, flow.offer)
        existing = None if flow.cargo is None else self.world.deals.get(flow.cargo.cargo_id)
        return existing is not None and existing.offer_id == offer.offer_id

    def _cargo_open(self, cargo: Cargo | None) -> bool:
        return cargo is not None and cargo.cargo_id not in self.world.deals and cargo.state in {"new", "searching"}

    def _book_truck(self, flow: _Step) -> bool:
        """Бронь машины, которую назвала ТК. Отказ при неудаче публикует ТК."""
        offer = cast(Offer, flow.offer)
        if self._booked(flow):
            return True
        if not self._cargo_open(flow.cargo):
            # Схема не спросила «Груз ещё свободен?»: бронировать занятый груз нельзя.
            self._send_release(offer)
            return False
        plan = self.world.carrier.plan_for_booking(offer, (flow.envelope or {}).get("truck_id"))
        if plan is None:
            return False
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
            return False
        flow.plan = plan
        return True

    def _announce_scheduled(self, flow: _Step) -> None:
        """«Рейс назначен»: диалог закрыт, остальные запросы по грузу сняты."""
        offer = cast(Offer, flow.offer)
        cargo = flow.cargo
        if cargo is None or not self._booked(flow):
            # Сделки по этому предложению нет: назначать нечего.
            self._send_release(offer)
            return
        deal = self.world.deals[cargo.cargo_id]
        plan = flow.plan or self.world.plans.get(cargo.cargo_id)
        offer.state = "confirmed"
        self.world._offer_epoch += 1
        offer.truck_id = deal.truck_id if flow.plan is None else flow.plan.truck_id
        if plan is not None:
            offer.eta = plan.load_start
        negotiation = self.world.negotiations.get(cargo.cargo_id)
        if negotiation is not None:
            negotiation.chosen = offer.offer_id
            negotiation.deal_wait_until = None
            negotiation.queue.clear()
            negotiation.pending_rates.clear()
            negotiation.awaiting_counter.clear()
        fields: dict[str, Any] = {"deal_id": deal.deal_id, "truck_id": offer.truck_id}
        if plan is not None:
            fields["eta_pickup"] = plan.load_start.isoformat()
        self._post_forwarder(
            offer,
            "scheduled",
            fields,
            f"Рейс назначен, сделка {deal.deal_id}.",
        )
        if offer.conversation_id:
            self.world.bus.close(offer.conversation_id)
        self._release_others(cargo.cargo_id, keep=offer.offer_id)

    def _on_round_ask(self, forwarder_id: str, envelope: dict[str, Any]) -> bool:
        """В силе ли груз и какая ставка на этот момент. Схема от входа «ТК спросила „груз ещё в силе?“».

        Свою ставку экспедитор знает и называет её по текущей цене груза (``_asked_rate``):
        и по запросу цены, где её ещё не было, и вместо суммы, названной раньше. Сумма
        записывается за запросом. Исключение — опрос, по которому ТК ещё отвечает или уже
        ответила «Готов» (``sent``, ``ready``, ``proposed``, ``agreed``): там ставка в торге,
        и ответ её повторяет.

        Снятый запрос (новый раунд, таймаут окна) не значит, что груз ушёл. Пока экспедитор
        ведёт по нему переговоры, он называет ставку на этот момент, и запрос снова в силе
        для ТК. «Уже не предлагаю» — только если груз забран, снят или переговоров нет.
        """
        offer = self.world.offers.get(str(envelope.get("offer_id") or ""))
        if offer is None or not self.world._conversation_open(offer.conversation_id):
            return False
        flow = _Step(
            forwarder_id,
            ASKED,
            cargo=self.world.cargos.get(offer.cargo_id),
            negotiation=self.world.negotiations.get(offer.cargo_id),
            offer=offer,
            envelope=envelope,
            changed=True,
        )
        return self._run(flow, "fw_asked")

    def _still_offered(self, flow: _Step) -> bool:
        """Запрос этого экспедитора, рейс по нему не назначен, груз свободен."""
        offer = cast(Offer, flow.offer)
        return offer.forwarder_id == flow.forwarder_id and offer.state != "confirmed" and self._cargo_open(flow.cargo)

    @staticmethod
    def _rate_in_play(offer: Offer) -> bool:
        """ТК ещё отвечает на ставку или уже ответила «Готов»: ставка в торге, ответ её повторяет."""
        return not (offer.state in {"released", "declined", "quoted"} or (offer.ask_price and not offer.rate_rub))

    def _note_rate(self, flow: _Step) -> None:
        """ТК назвала в вопросе свою ставку: теперь это её последняя ставка в переговорах по грузу.

        Так ТК ищет продолжение для машины без следующего рейса. Ставка заменяет названную раньше
        и работает как любая встречная: не выше потолка — в ответе экспедитор называет ровно её.
        Отдельный опрос с тем же числом не уходит: предыдущее сообщение его уже назвало. Выше
        потолка — ждёт роста цены груза, а в раунд со ставкой ТК не входит, пока потолок её не
        покроет. Ставки в вопросе нет, переговоров по грузу этот экспедитор не ведёт или
        ставка сейчас в торге — ничего не меняется.
        """
        offer = cast(Offer, flow.offer)
        raw = (flow.envelope or {}).get("rate_rub")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
            return
        negotiation = flow.negotiation
        if negotiation is None or negotiation.forwarder_id != flow.forwarder_id or self._rate_in_play(offer):
            return
        rate = int(raw)
        negotiation.counters[offer.carrier_id] = rate
        offer.counter_rate_rub = rate
        # Запрос этого раунда той же ТК ждёт ответа на ставку: его встречная та же, иначе
        # следующий подсчёт встречных вернул бы прежнее число.
        current = self.world.offers.get(negotiation.offered.get(offer.carrier_id) or "")
        if current is not None and current is not offer and self._awaits_rate_answer(current):
            current.counter_rate_rub = rate
        self.world._offer_epoch += 1

    def _name_rate(self, flow: _Step) -> bool:
        """Ставка на этот момент записывается за запросом; снятый запрос снова в силе для ТК."""
        offer = cast(Offer, flow.offer)
        if not self._still_offered(flow) or flow.cargo is None:
            return False
        if self._rate_in_play(offer):
            # Ставка в торге уже названа: заменять её нельзя.
            return True
        asked = self._asked_rate(flow.forwarder_id, offer.carrier_id, flow.cargo)
        if not asked:
            return False
        stale = offer.state == "released"
        offer.rate_rub = float(asked)
        if stale:
            # Для ТК запрос снова в силе. В раунд экспедитора он не возвращается.
            offer.state = "quoted" if offer.ask_price else "declined"
        self.world._offer_epoch += 1
        return True

    def _reply_round_ask(self, flow: _Step, *, valid: bool) -> None:
        """Ответ на вопрос ТК. «В силе» — только пока груз предлагается и запрос не снят."""
        offer = cast(Offer, flow.offer)
        envelope = flow.envelope or {}
        valid = valid and self._still_offered(flow) and offer.state != "released"
        named: float | None = None
        # Запрос цены без переговоров или без цены груза: ноль из offer.rate_rub не ставка.
        if valid and (offer.rate_rub or not offer.ask_price):
            named = float(offer.rate_rub)
        cargo_id = str(envelope.get("cargo_id") or offer.cargo_id)
        # «Готов везти за X» — не новый вопрос. Ставку уже назвали ответом на поиск
        # продолжения или обратный груз: второе «в силе» с тем же числом не уходит.
        # Опрос ``rate:`` и вопрос без ставки сюда не попадают.
        if named is not None and self._rate_already_told(offer, envelope, named):
            return
        fields: dict[str, Any] = {
            "round_id": envelope.get("round_id"),
            "offer_id": offer.offer_id,
            "cargo_id": cargo_id,
            "valid": valid,
        }
        if named is not None:
            fields["rate_rub"] = named
            # Сумма уже была в этом диалоге — в ответе её не повторяем. В конверте она остаётся:
            # ТК записывает ставку плеча по числу, не по тексту.
            if self._rate_spoken(offer.conversation_id or "", flow.forwarder_id, int(named)):
                text = f"Да, груз {cargo_id} в силе."
            else:
                text = f"Да, груз {cargo_id} в силе, ставка {_money(named)} ₽."
        elif valid:
            text = f"Да, груз {cargo_id} в силе, ставка ещё не названа."
        else:
            text = f"Нет, груз {cargo_id} уже не предлагаю."
        answer = {"run": self.world.engine.run_id, "type": "round_answer", **fields}
        self.world._post_message(
            conversation_id=offer.conversation_id or "",
            sender=flow.forwarder_id,
            recipient=offer.carrier_id,
            text=render(text, answer),
            envelope=answer,
        )

    def _rate_already_told(self, offer: Offer, envelope: dict[str, Any], named: float) -> bool:
        """Эту ставку уже назвал ответ «в силе» на ``next:`` или ``return:``, а сейчас не вопрос.

        «Готов везти за X» несёт ставку ТК и не спрашивает «ещё в силе?» снова. Повтор того же
        числа — то же сообщение, что уже ушло. Вопрос без ставки ответ получает: это новый вопрос.
        Опрос ``rate:`` тоже не глушится: тот ответ сделку по опрошенному грузу не открывает.
        """
        raw = envelope.get("rate_rub")
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw <= 0:
            return False
        round_id = envelope.get("round_id")
        if not isinstance(round_id, str) or not round_id.startswith(("next:", "return:")):
            return False
        if not offer.conversation_id:
            return False
        for message in reversed(self.world.bus.messages_in(offer.conversation_id)):
            env = message.envelope
            if message.sender != offer.forwarder_id or env is None:
                continue
            if env.get("type") != "round_answer":
                return False
            prior_id = env.get("round_id")
            if not isinstance(prior_id, str) or not prior_id.startswith(("next:", "return:")):
                return False
            prior = env.get("rate_rub")
            if isinstance(prior, bool) or not isinstance(prior, (int, float)):
                return False
            return int(prior) == int(named)
        return False

    def _asked_rate(self, forwarder_id: str, carrier_id: str, cargo: Cargo) -> int | None:
        """Ставка экспедитора для этой ТК, пока в диалоге был только запрос цены.

        Та же сумма, что в раунде со ставкой: приемлемая встречная самой ТК — ровно она,
        иначе ставка раунда (``_round_rate``). Переговоры по грузу ведёт не этот экспедитор
        или у груза нет цены — называть нечего.
        """
        negotiation = self.world.negotiations.get(cargo.cargo_id)
        if negotiation is None or negotiation.forwarder_id != forwarder_id or cargo.price_rub is None:
            return None
        counters = self._counters(cargo, negotiation)
        return counters.get(carrier_id, self._round_rate(cargo, negotiation, counters))

    @staticmethod
    def _round_rate(cargo: Cargo, negotiation: Negotiation, counters: dict[str, int]) -> int:
        """Ставка раунда: цена × (1 − маржа), не выше самой дешёвой приемлемой встречной."""
        return min([offer_rate(cargo.price_rub or 0, negotiation.margin_pct), *counters.values()])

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

    # --- Схема компании: порядок шагов экспедитора ---

    def _run(self, flow: _Step, entry: str) -> bool:
        """Идти от входа по связям до блока без выхода. True — мир изменился."""
        algorithm = self.world._company(flow.forwarder_id).forwarder_flow
        node = algorithm.entry(entry)
        if node is None:
            # Входа в схеме компании нет: эту цепочку ведёт встроенная схема.
            algorithm = DEFAULT_ALGORITHM
            node = algorithm.entry(entry)
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or flow.stage not in node.stages:
                break
            block = node.block
            if block.opens is not None:
                node = algorithm.follow(node, "next")
            elif block.group == "check":
                node = algorithm.follow(node, "yes" if self._check(flow, node) else "no")
            elif block.ports:
                self._act(flow, node)
                node = algorithm.follow(node, "next")
            else:
                self._finish(flow, node)
                break
        return flow.changed

    def _number(self, flow: _Step, node: Node, key: str) -> float:
        """Число блока. Пустое — «как в настройках компании»."""
        value = node.param(key)
        if value is None:
            spec = next(item for item in node.block.params if item.key == key)
            value = getattr(self.world._company(flow.forwarder_id).policy, cast(str, spec.inherit))
        return float(cast(float, value))

    def _talks(self, flow: _Step) -> tuple[Cargo, Negotiation]:
        """Груз и переговоры прохода. По новому грузу переговоры создаются здесь, если схема не назначила маржу."""
        cargo = cast(Cargo, flow.cargo)
        if flow.negotiation is None:
            policy = self.world._company(flow.forwarder_id).policy
            flow.negotiation = self._new_negotiation(
                flow.forwarder_id, cargo, desired=policy.margin_pct, lift_max=policy.margin_lift_max_pct
            )
        return cargo, flow.negotiation

    def _check(self, flow: _Step, node: Node) -> bool:
        kind = node.type
        now = self.world.engine.clock.now
        if kind == "fw_dialogs_open":
            return self._may_open(flow.forwarder_id)
        if kind == "fw_booked":
            return self._booked(flow)
        if kind == "fw_cargo_open":
            return self._cargo_open(flow.cargo)
        if kind == "fw_book_truck":
            return self._book_truck(flow)
        if kind == "fw_still_offered":
            return self._still_offered(flow)
        if kind == "fw_rate_in_play":
            return self._rate_in_play(cast(Offer, flow.offer))
        if kind == "fw_name_rate":
            return self._name_rate(flow)
        if kind == "fw_was_released":
            return cast(Offer, flow.offer).state == "released"
        cargo, negotiation = self._talks(flow)
        forwarder_id = flow.forwarder_id
        if kind == "fw_has_targets":
            return bool(self._round_targets(flow))
        if kind == "fw_price_asked":
            return negotiation.price_asked
        if kind == "fw_paused":
            return negotiation.next_round_at is not None
        if kind == "fw_pause_over":
            return negotiation.next_round_at is None or now >= negotiation.next_round_at
        if kind == "fw_cut_due":
            return negotiation.pending_cut
        if kind == "fw_has_offers":
            sent = any(offer_id in self.world.offers for offer_id in negotiation.offered.values())
            return sent or bool(negotiation.queue)
        if kind == "fw_deal_pending":
            return any(
                offer_id in self.world.offers and self.world.offers[offer_id].state in {"proposed", "agreed"}
                for offer_id in negotiation.proposed
            )
        if kind == "fw_deal_wait_over":
            return negotiation.deal_wait_until is None or now >= negotiation.deal_wait_until
        if kind == "fw_collecting":
            if negotiation.collect_until is None or now >= negotiation.collect_until:
                return False
            unread = any(offer_id not in self.world.offers for offer_id in negotiation.offered.values())
            return unread or any(offer.state == "sent" for offer in self._live_offers(negotiation))
        if kind == "fw_next_queue":
            collect = int(self._number(flow, node, "collect"))
            sent = self._outreach_next(forwarder_id, cargo, negotiation, collect_min=collect)
            flow.changed |= sent
            return sent
        if kind == "fw_answer_counter":
            sent = self._send_counters(
                forwarder_id,
                cargo,
                negotiation,
                over_pct=self._number(flow, node, "over"),
                collect_min=int(self._number(flow, node, "collect")),
            )
            flow.changed |= sent
            return sent
        if kind == "fw_has_ready":
            return self._next_ready(negotiation) is not None
        if kind == "fw_queue_left":
            return bool(negotiation.queue)
        if kind == "fw_low_declined":
            floor = self.world._company(forwarder_id).policy.margin_floor_pct
            need = int(self.world._company(forwarder_id).forwarder_flow.params.low_rate_carriers)
            declined = {
                offer.carrier_id
                for offer_id in negotiation.offered.values()
                if (offer := self.world.offers.get(offer_id)) is not None
                and offer.state == "declined"
                and offer.reason == "low_rate"
            }
            return len(declined) >= need and negotiation.margin_pct > floor
        raise ValueError(f"unknown check block: {kind}")

    def _act(self, flow: _Step, node: Node) -> None:
        """Блок с выходом «далее»: действие, за которым решение идёт дальше."""
        kind = node.type
        cargo = cast(Cargo, flow.cargo)
        if kind == "fw_start_margin":
            if flow.negotiation is None:
                flow.negotiation = self._new_negotiation(
                    flow.forwarder_id,
                    cargo,
                    desired=self._number(flow, node, "desired"),
                    lift_max=self._number(flow, node, "lift"),
                )
            return
        if kind == "fw_note_rate":
            self._note_rate(flow)
            return
        cargo, negotiation = self._talks(flow)
        if kind == "fw_reset_round":
            self._reset_round(flow)
        elif kind == "fw_resume":
            negotiation.next_round_at = None
            negotiation.pending_cut = False
            flow.changed = True
        elif kind == "fw_reduce_margin":
            floor = self.world._company(flow.forwarder_id).policy.margin_floor_pct
            negotiation.margin_pct = reduce_margin(negotiation.margin_pct, self._number(flow, node, "step"), floor)
            negotiation.pending_cut = False
        elif kind == "fw_drop_silent":
            for offer in self._live_offers(negotiation):
                if offer.state == "sent":
                    self._timeout_sent(offer)
        else:
            raise ValueError(f"unknown action block: {kind}")

    def _finish(self, flow: _Step, node: Node) -> None:
        """Блок без выхода: последний ход прохода."""
        kind = node.type
        if kind == "fw_wait_step":
            return
        if kind == "fw_scheduled":
            self._announce_scheduled(flow)
            return
        if kind == "fw_release":
            self._send_release(cast(Offer, flow.offer))
            return
        if kind in {"fw_reply_valid", "fw_reply_gone"}:
            self._reply_round_ask(flow, valid=kind == "fw_reply_valid")
            return
        cargo, negotiation = self._talks(flow)
        forwarder_id = flow.forwarder_id
        now = self.world.engine.clock.now
        if kind == "fw_begin_round":
            negotiation.next_round_at = None
            self._send_round(forwarder_id, cargo, negotiation)
            flow.changed = True
        elif kind == "fw_postpone":
            negotiation.next_round_at = self.world._next_morning(now)
            negotiation.collect_until = None
        elif kind == "fw_plan_round":
            negotiation.next_round_at = self.world._later(now, self._number(flow, node, "hours") * 3600)
            flow.changed = True
        elif kind == "fw_plan_cut":
            negotiation.pending_cut = True
            negotiation.next_round_at = self.world._later(now, self._number(flow, node, "after") * 60)
            flow.changed = True
        elif kind == "fw_ask_prices":
            self._ask_prices(flow, int(self._number(flow, node, "collect")))
        elif kind == "fw_poll_queue":
            self._poll_queue(flow, int(self._number(flow, node, "collect")))
        elif kind == "fw_propose_deal":
            ready = self._next_ready(negotiation)
            if ready is not None:
                self._propose_deal(forwarder_id, negotiation, ready, wait_min=int(self._number(flow, node, "wait")))
                flow.changed = True
        else:
            raise ValueError(f"unknown outcome block: {kind}")

    def _new_negotiation(self, forwarder_id: str, cargo: Cargo, *, desired: float, lift_max: float) -> Negotiation:
        """Переговоры по грузу со стартовой маржой: желаемая плюс надбавка за разброс, не ниже пола."""
        company = self.world._company(forwarder_id)
        quote = self.world.provider.quote(
            from_city_id=cargo.origin_city_id,
            to_city_id=cargo.dest_city_id,
            body_type=cargo.body_type,
            weight_t=LADDER_TONNAGE_T,
        )
        margin = starting_margin_pct(
            desired=desired,
            lift_max=lift_max,
            spread=quote.spread_rub_per_km,
            mean_spread=self.world._mean_spread,
            roll=stream_rng(self.world.seed, f"margin:{cargo.cargo_id}").random(),
        )
        margin = max(company.policy.margin_floor_pct, margin)
        return Negotiation(forwarder_id=forwarder_id, margin_pct=margin)

    def _open_negotiation(self, forwarder_id: str, cargo: Cargo) -> Negotiation:
        """Новый груз: схема от входа «У экспедитора новый груз» — стартовая маржа и первый раунд."""
        flow = _Step(forwarder_id, CARGO, cargo=cargo)
        self._run(flow, "fw_cargo")
        return self._talks(flow)[1]

    def _advance_negotiation(self, forwarder_id: str, cargo: Cargo, negotiation: Negotiation) -> bool:
        """Запрос цены / опрос со ставкой → ответ → следующая из очереди → предложение сделки.

        Схема от входа «Шаг переговоров по грузу». Во встроенной схеме порядок такой.
        Пока предложение сделки ждёт ответа, новые опросы и встречные ставки не идут; по истечении
        срока ответа сделка предлагается следующему готовому без отзыва первого.
        Когда очередь пуста и живых предложений нет — раунды и снижение маржи.
        Встречная, ставшая приемлемой с ростом цены груза, уходит сразу, не дожидаясь раунда.
        В последние минуты дня новый раунд не начинается и живые предложения не снимаются:
        их закроет конец дня.
        """
        return self._run(_Step(forwarder_id, STEP, cargo=cargo, negotiation=negotiation), "fw_step")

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

    def _outreach_next(
        self,
        forwarder_id: str,
        cargo: Cargo,
        negotiation: Negotiation,
        *,
        collect_min: int | None = None,
    ) -> bool:
        """Уходит ровно один следующий offer со ставкой из очереди, если сейчас нет живого опроса.

        ``collect_min`` — окно сбора ответов из блока схемы; None — из настроек компании.
        """
        if self._live_offers(negotiation):
            return False
        if not self.world._dialogs_allowed():
            return False
        # Новый диалог в запасе не открываем, но и не глушим пакет: такая ТК ждёт следующего окна,
        # а ответ ищем дальше, у кого диалог уже открыт.
        deferred: list[str] = []
        while negotiation.queue:
            carrier_id = negotiation.queue[0]
            if not self._dialog_open(forwarder_id, carrier_id, cargo.cargo_id) and not self._may_open(forwarder_id):
                deferred.append(negotiation.queue.pop(0))
                continue
            negotiation.queue.pop(0)
            rate = negotiation.pending_rates.pop(
                carrier_id,
                float(offer_rate(cargo.price_rub or 0, negotiation.margin_pct)),
            )
            basis = negotiation.pending_basis.pop(carrier_id, "margin")
            # Очередь раунда тоже не повторяет сумму, которую только что назвал ответ «в силе».
            if self._same_rate_just_named(negotiation, carrier_id, int(rate), cargo.cargo_id):
                negotiation.awaiting_counter.discard(carrier_id)
                continue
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
            negotiation.collect_until = self._collect_until(forwarder_id, collect_min)
            negotiation.queue[:0] = deferred
            return True
        negotiation.queue[:0] = deferred
        return False

    def _collect_until(self, forwarder_id: str, collect_min: int | None) -> datetime:
        """Конец окна сбора ответов, считая от этого момента."""
        policy = self.world._company(forwarder_id).policy
        minutes = policy.forwarder_collect_min if collect_min is None else collect_min
        seconds = self.world._deadline(minutes, policy.forwarder_collect_floor_real_s)
        return self.world._later(self.world.engine.clock.now, seconds)

    def _send_counters(
        self,
        forwarder_id: str,
        cargo: Cargo,
        negotiation: Negotiation,
        *,
        over_pct: float = CARRIER_ASK_OVER_PCT,
        collect_min: int | None = None,
    ) -> bool:
        """Ответ на ставку ТК: приемлемую берём как ставку сделки; выше потолка — шлём максимум экспедитора.

        Приемлема встреча/ответ на запрос цены не выше потолка (пол маржи) по текущей цене груза.
        Потолок — наибольшая ставка, которую экспедитор готов платить; уходит один раз, в ``countered``
        не ставится, чтобы при росте цены встречная могла уйти позже. Опросы со ставкой — по одной.

        Если ставка ТК строго больше текущей ставки экспедитора более чем на ``over_pct`` (число блока
        схемы, по умолчанию ``CARRIER_ASK_OVER_PCT``), свою цену не называем: диалог закрывается.
        Встречная остаётся в ``counters`` — когда потолок дорастёт, уйдёт точный ``offer`` по ней.
        Повтор с тем же числом не уходит, только если предыдущее сообщение диалога — ответ
        «в силе» на поиск продолжения (``next:``) или обратный груз (``return:``): сделку
        по нему предлагает ТК. Раунд мог уже снять предложение этой ТК — смотрим диалог,
        не текущий ``offered``. Опрос ставки для круга (``rate:``) и освежение перед сделкой
        число только запоминают, принятие встречной — этот ``offer``.
        ``collect_min`` — окно сбора ответов из блока схемы; None — из настроек компании.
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
            # Ответ «в силе, ставка X» только что назвал X: «Моя ставка» и «Новая ставка» — повтор.
            if self._same_rate_just_named(negotiation, carrier_id, rate, cargo.cargo_id):
                continue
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
                offer.counter_rate_rub, self._gap_reference_rate(offer, ceiling), over_pct=over_pct
            ):
                self._close_high_ask_dialog(offer)
                continue
            if self._same_rate_just_named(negotiation, carrier_id, ceiling, cargo.cargo_id):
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
        if not self._outreach_next(forwarder_id, cargo, negotiation, collect_min=collect_min):
            negotiation.round -= 1
            for carrier_id, _rate in batch:
                if carrier_id in negotiation.queue:
                    negotiation.queue.remove(carrier_id)
                negotiation.pending_rates.pop(carrier_id, None)
                negotiation.pending_basis.pop(carrier_id, None)
                negotiation.awaiting_counter.discard(carrier_id)
            return False
        return True

    def _same_rate_just_named(self, negotiation: Negotiation, carrier_id: str, rate: int, cargo_id: str) -> bool:
        """Предыдущее сообщение диалога назвало эту ставку, и сделку по ответу предлагает ТК.

        Так у поиска продолжения (``next:``) и обратного груза (``return:``): следом
        «Моя ставка» или «Новая ставка» с тем же числом — повтор. Раунд мог уже снять
        предложение этой ТК, поэтому диалог ищется по экспедитору, ТК и грузу, а не по
        текущему ``offered``. Опрос ставки для круга (``rate:``) и освежение перед сделкой
        сделку по грузу не открывают. Там опрос и есть принятие встречной: если первое
        плечо уже недоступно, без него сделку некому начать.
        """
        conversation = self.world.bus.find(negotiation.forwarder_id, carrier_id, cargo_id)
        if conversation is None:
            return False
        messages = self.world.bus.messages_in(conversation.conversation_id)
        if not messages:
            return False
        last = messages[-1]
        envelope = last.envelope
        if last.sender != negotiation.forwarder_id or envelope is None or envelope.get("type") != "round_answer":
            return False
        round_id = envelope.get("round_id")
        if not isinstance(round_id, str) or not round_id.startswith(("next:", "return:")):
            return False
        named = envelope.get("rate_rub")
        if isinstance(named, bool) or not isinstance(named, (int, float)):
            return False
        return int(named) == int(rate)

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
        """Раунд: схема от входа «Экспедитор начинает раунд».

        Во встроенной схеме первый раунд — запрос цены у ТК без ставки экспедитора, дальше —
        ставка раунда по одной ТК. В конце дня раунд переносится на утро.
        """
        self._run(_Step(forwarder_id, ROUND, cargo=cargo, negotiation=negotiation), "fw_round")

    def _round_facts(self, flow: _Step) -> tuple[dict[str, int], set[str]]:
        """Приемлемые ставки ТК и ТК со ставкой выше потолка. Считаются один раз, до снятия прошлого раунда."""
        if flow.facts is None:
            cargo, negotiation = self._talks(flow)
            ask_first = not negotiation.price_asked
            counters = {} if ask_first else self._counters(cargo, negotiation)
            priced_out = set() if ask_first else set(negotiation.counters) - set(counters)
            flow.facts = (counters, priced_out)
        return flow.facts

    def _reset_round(self, flow: _Step) -> None:
        """Снять запросы прошлого раунда и обнулить его очередь. Названные ТК ставки остаются в памяти."""
        cargo, negotiation = self._talks(flow)
        self._round_facts(flow)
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
        negotiation.collect_until = self._collect_until(flow.forwarder_id, None)

    def _first_ask_cap(self, flow: _Step) -> int | None:
        """Сколько ТК взять в первый опрос. None — та же длина, что у очереди следующих раундов."""
        _cargo, negotiation = self._talks(flow)
        if negotiation.price_asked:
            return None
        limit = int(self.world._company(flow.forwarder_id).forwarder_flow.params.first_ask_limit)
        return limit if limit > 0 else None

    def _round_targets(self, flow: _Step) -> list[str]:
        """ТК этого раунда. Отбор сдвигает очередь ротации, поэтому делается один раз за проход.

        ТК, чья известная встречная выше потолка экспедитора, в раунд не попадает: её ответ заранее
        известен. Запрос ей уйдёт ровно по встречной, когда цена груза дорастёт до неё.
        Отказ «не успеть к погрузке» в раунд не попадает и ростом цены не снимается.
        """
        if flow.targets is None:
            cargo, _negotiation = self._talks(flow)
            _counters, priced_out = self._round_facts(flow)
            late = self._late_carriers(flow.forwarder_id, cargo.cargo_id)
            cap = self._first_ask_cap(flow)
            # Подмена ``WorldSim._targets`` в тестах принимает только экспедитора и груз.
            # Свой размер первого опроса считает сам агент, очередь дальше идёт через подмену.
            picked = (
                self._targets(flow.forwarder_id, cargo, limit=cap)
                if cap is not None
                else self.world._targets(flow.forwarder_id, cargo)
            )
            flow.targets = [
                carrier_id for carrier_id in picked if carrier_id not in priced_out and carrier_id not in late
            ]
        return flow.targets

    def _searching(self, flow: _Step) -> list[str]:
        """ТК раунда; груз переходит в «поиск». Писать некому — новый раунд позже, как у пустого раунда."""
        cargo, negotiation = self._talks(flow)
        targets = self._round_targets(flow)
        now = self.world.engine.clock.now
        if not targets:
            hours = self.world._company(flow.forwarder_id).policy.next_round_hours
            negotiation.next_round_at = self.world._later(now, hours * 3600)
            return []
        cargo.state = "searching"
        self.world._mark_cargo(cargo, now)
        return targets

    def _ask_prices(self, flow: _Step, collect_min: int) -> None:
        """Первый раунд: запрос цены у всех ТК раунда. В запросе — ставка экспедитора."""
        cargo, negotiation = self._talks(flow)
        targets = self._searching(flow)
        if not targets:
            return
        negotiation.price_asked = True
        negotiation.collect_until = self._collect_until(flow.forwarder_id, collect_min)
        for carrier_id in targets:
            self._send_ask_price(flow.forwarder_id, carrier_id, cargo, negotiation)

    def _poll_queue(self, flow: _Step, collect_min: int) -> None:
        """Ставка раунда по одной ТК: не выше самой дешёвой приемлемой встречной; ТК со встречной — ровно её."""
        cargo, negotiation = self._talks(flow)
        targets = self._searching(flow)
        if not targets:
            return
        counters, _priced_out = self._round_facts(flow)
        margin_rate = offer_rate(cargo.price_rub or 0, negotiation.margin_pct)
        rate = self._round_rate(cargo, negotiation, counters)
        negotiation.queue = list(targets)
        negotiation.pending_rates = {carrier_id: float(counters.get(carrier_id, rate)) for carrier_id in targets}
        negotiation.pending_basis = {
            carrier_id: ("counter" if carrier_id in counters or rate < margin_rate else "margin")
            for carrier_id in targets
        }
        self._outreach_next(flow.forwarder_id, cargo, negotiation, collect_min=collect_min)

    def _dialog_title(self, cargo: Cargo) -> str:
        return f"ETK {cargo.cargo_id} {self.world._route(cargo.origin, cargo.dest)}"

    def _dialog_open(self, forwarder_id: str, carrier_id: str, cargo_id: str) -> bool:
        """Диалог с этой ТК по этому грузу уже открыт: в нём можно ответить и в запас до конца дня."""
        existing = self.world.bus.find(forwarder_id, carrier_id, cargo_id)
        return existing is not None and existing.open

    def _may_open(self, forwarder_id: str) -> bool:
        """Новый диалог этого экспедитора.

        Системная тишина общая. Запас схемы добавляет свои минуты до конца дня и чужих компаний
        не касается. 0 — только системная тишина. Уже открытый диалог этим методом не закрывается.
        """
        if not self.world._dialogs_allowed():
            return False
        reserve = int(self.world._company(forwarder_id).forwarder_flow.params.reply_reserve_min)
        if reserve <= 0:
            return True
        scenario = self.world.engine.scenario
        left = seconds_until_close(self.world.engine.clock.now, scenario.day_start, scenario.day_end)
        return left > reserve * 60

    def _start_dialog(self, forwarder_id: str, carrier_id: str, cargo: Cargo) -> str | None:
        existing = self.world.bus.find(forwarder_id, carrier_id, cargo.cargo_id)
        if (existing is None or not existing.open) and not self._may_open(forwarder_id):
            return None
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

    def _opening_rate(self, cargo: Cargo, negotiation: Negotiation) -> int | None:
        """Ставка первого запроса: цена × (1 − маржа переговоров).

        Маржа уже назначена блоком «Назначить стартовую маржу»: желаемая и надбавка за разброс.
        Цены нет — называть нечего, ноль вместо ставки не пишется.
        """
        if not cargo.price_rub:
            return None
        return offer_rate(cargo.price_rub, negotiation.margin_pct)

    def _send_ask_price(self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        """Первое сообщение диалога: описание груза, ставка экспедитора и вопрос ТК.

        Ставка — та, что экспедитор уже посчитал для этих переговоров. В этом диалоге
        он её больше не повторяет. Запись запроса ставку в ``rate_rub`` не кладёт:
        ТК отвечает своей ценой, как на запрос без числа в карточке.
        """
        if carrier_id in self._late_carriers(forwarder_id, cargo.cargo_id):
            return
        self.world._offer_seq += 1
        offer_id = f"O-{cargo.cargo_id}-{negotiation.round}-{self.world._offer_seq}"
        conversation_id = self._start_dialog(forwarder_id, carrier_id, cargo)
        if conversation_id is None:
            return
        rate = self._opening_rate(cargo, negotiation)
        envelope: dict[str, Any] = {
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
        if rate is None:
            spoken = f"Груз {cargo.cargo_id} {route}, {load}, какая ставка на перевозку?"
        else:
            envelope["rate_rub"] = rate
            envelope.update(self._offer_rate_parts(cargo, negotiation, rate, "margin"))
            spoken = (
                f"Груз {cargo.cargo_id} {route}, {load}, моя ставка {_money(rate)} ₽. "
                "Какая ставка на перевозку?"
            )
        text = render(spoken, envelope)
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

    def _rate_spoken(self, conversation_id: str, speaker: str, amount: int) -> bool:
        """Эту сумму экспедитор уже написал в этом диалоге. Повтор в тексте не нужен.

        Совпадение — целая сумма: ``11 200`` не считается повтором ``111 200``.
        """
        for message in self.world.bus.messages_in(conversation_id):
            if message.sender == speaker and _amount_written(_visible_text(message.text), amount):
                return True
        return False

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict[str, Any]) -> str:
        """После запроса цены или прошлого опроса — только новая сумма; уже названную не повторяет."""
        rate_value = int(envelope["rate_rub"])
        rate = _money(rate_value)
        speaker = str(envelope.get("forwarder_id") or "")
        if self._rate_spoken(conversation_id, speaker, rate_value):
            return "Ставка уже названа."
        previous = self._previous_rate_message(conversation_id)
        if previous is not None:
            static = ("from", "to", "weight_t")
            if all(previous.get(key) == envelope.get(key) for key in static):
                if previous.get("type") == "ask_price" or "rate_rub" not in previous:
                    return f"Моя ставка {rate} ₽."
                previous_rate = previous.get("rate_rub")
                if isinstance(previous_rate, bool) or not isinstance(previous_rate, (int, float)):
                    return f"Моя ставка {rate} ₽."
                if int(previous_rate) == rate_value:
                    return f"Ставка прежняя: {rate} ₽."
                if self._rate_spoken(conversation_id, speaker, int(previous_rate)):
                    return f"Новая ставка {rate} ₽."
                return f"Новая ставка {rate} ₽ (было {_money(float(previous_rate))} ₽)."
        return f"Груз {cargo.cargo_id} {self.world._route(cargo.origin, cargo.dest)}, ставка {rate} ₽."

    def _deal_rank(self, offer: Offer) -> tuple[object, ...]:
        """Порядок готовых ТК. Первым идёт признак схемы, остальные два — в прежнем порядке.

        Встроенный порядок: раньше подача, выше рейтинг, дешевле ставка, затем код ТК.
        """
        order = self.world._company(offer.forwarder_id).forwarder_flow.params.ready_order
        eta = offer.eta or self.world.engine.clock.now
        rating = -self.world._score(offer.forwarder_id, offer.carrier_id)
        rate = offer.rate_rub
        tail = offer.carrier_id
        if order == "rating":
            return (rating, eta, rate, tail)
        if order == "rate":
            return (rate, eta, rating, tail)
        return (eta, rating, rate, tail)

    def _next_ready(self, negotiation: Negotiation) -> Offer | None:
        ready = [
            self.world.offers[offer_id]
            for offer_id in negotiation.offered.values()
            if offer_id in self.world.offers and self.world.offers[offer_id].state == "ready"
        ]
        return min(ready, key=self._deal_rank) if ready else None

    def _propose_deal(
        self,
        forwarder_id: str,
        negotiation: Negotiation,
        offer: Offer,
        *,
        wait_min: int | None = None,
    ) -> None:
        """Предложение сделки готовой ТК. ``wait_min`` — срок ответа из блока схемы; None — из настроек компании."""
        if not self.world._conversation_open(offer.conversation_id):
            offer.state = "released"
            self.world._offer_epoch += 1
            return
        policy = self.world._company(forwarder_id).policy
        offer.state = "proposed"
        self.world._offer_epoch += 1
        negotiation.proposed.append(offer.offer_id)
        minutes = policy.forwarder_deal_wait_min if wait_min is None else wait_min
        seconds = self.world._deadline(minutes, policy.forwarder_deal_wait_floor_real_s)
        negotiation.deal_wait_until = self.world._later(self.world.engine.clock.now, seconds)
        deal_rate = int(offer.rate_rub)
        proposal = _proposal_text(deal_rate)
        if offer.conversation_id and self._rate_spoken(offer.conversation_id, forwarder_id, deal_rate):
            proposal = "Предлагаю заключить сделку."
        self._post_forwarder(
            offer,
            "propose_deal",
            {"cargo_id": offer.cargo_id, "rate_rub": deal_rate, "truck_id": offer.truck_id},
            proposal,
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

        Запрос цены (``ask_price`` в ``sent`` или ``quoted``) опросом со ставкой не был.
        Диалог закрывается молча, как при новом раунде и в конце дня, даже если экспедитор
        успел назвать сумму в ответе на вопрос ТК: предложения по ней ТК не получала.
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

    def _targets(self, forwarder_id: str, cargo: Cargo, *, limit: int | None = None) -> list[str]:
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
        if limit is None:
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
