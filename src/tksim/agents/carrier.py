"""ТК: свой парк, ответы на опрос, пауза и отказ.

Сообщения этого агента уходят только с отправителем ТК. Цену своего груза и общего
лота агент читает с груза: отдельного конверта на них нет.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeGuard, cast

from tksim.agents.rules import (
    SECOND_LEG_PROFIT_LIFT_PCT,
    WAIT_PATIENCE_DAYS,
    RouteScore,
    away_tail,
    carrier_margin,
    collection_minutes,
    direction_margin,
    expected_wait_days,
    leg_covers_cost,
    minimum_combined_rate,
    minimum_day_rate,
    minimum_rate,
    minimum_second_leg_rate,
    passes_margin,
    position_shift,
    round_pair_allowed,
    second_leg_lifts_profit,
    wait_cost,
)
from tksim.algorithm import (
    ANSWER,
    ARRIVAL,
    ASK,
    AUTO_REASON,
    DEAL,
    DEFAULT_ALGORITHM,
    OWN,
    WAIT,
    WAIT_RIVAL,
    WAIT_WINDOW,
    WINDOW,
    Algorithm,
    Node,
)
from tksim.bus.envelope import parse, render
from tksim.cargo.generator import stream_rng
from tksim.cargo.model import Cargo, Claim, claim_winner
from tksim.money import rubles
from tksim.sim.planner import TripPlan, idle_since, load_deadline, plan_trip
from tksim.sim.types import LIVE_STATES, Board, Booking, Offer, _money, _reply_text
from tksim.world.engine import Binding, TruckRuntime
from tksim.world.movement import seconds_until_close

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim

# Сколько экспедиторов ТК спрашивает об обратном грузе на один назначенный рейс.
RETURN_ASK_LIMIT = 3


# Сколько своих сделок нужно ТК, чтобы судить по ним о потоке грузов. Меньше — поправки на
# скопление машин нет: темп из трёх сделок — случайное число.
WAIT_MIN_DEALS = 10


def _binding_end(binding: Binding) -> datetime:
    return binding.end


@dataclass(frozen=True, slots=True)
class RememberedOffer:
    """Груз, который экспедитор уже показывал этой ТК, и ставка, если она названа.

    Запрос цены пишет те же поля, но ``rate_rub`` пустой: ставки экспедитора ещё нет.
    Она появляется, когда экспедитор называет её в ответе на вопрос «ещё в силе? какая ставка?».
    """

    cargo_id: str
    forwarder_id: str
    offer_id: str
    rate_rub: float | None
    conversation_id: str | None
    epoch: int


@dataclass(frozen=True, slots=True)
class _RatePoll:
    """Опрос «ещё в силе?» только ради ставки. Сделок по нему нет."""

    round_id: str
    carrier_id: str
    priced_offer_id: str
    partner_offer_id: str
    partner_cargo_id: str


@dataclass(frozen=True, slots=True)
class _RateLeg:
    """Одно плечо круга. ``known`` — свой груз, уже взятый рейс или подтверждённая ставка.

    ``needs_rate`` — запомненный запрос цены по грузу, которого ТК прямо не видит:
    ставки экспедитора ещё нет. Свой груз и общий лот на доске сюда не входят.
    """

    key: tuple[object, ...]
    known: bool
    beats_direct: bool
    partner_cargo_id: str
    partner_offer_id: str | None
    needs_rate: bool = False


def _rate_leg_rank(leg: _RateLeg) -> tuple[object, ...]:
    """Ключ выгоды. При полном равенстве известное плечо раньше неподтверждённого."""
    return (*leg.key, 0 if leg.known else 1)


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
    # Поиск обратного груза: рейс ``new_cargo_id`` уже назначен, запомненный груз встаёт следом за ним.
    seek_return: bool = False
    # Поиск продолжения: ставка ТК для машины из вопроса. Ставка экспедитора порог не прошла —
    # ТК называет эту. Ноль — своей ставки у вопроса нет или она уже названа.
    own_rate: int = 0


@dataclass(slots=True)
class _Flow:
    """Один проход схемы компании по предложению экспедитора.

    Стадия — от какого входа идёт решение и было ли уже окно ожидания. Остальное — то, что блоки уже посчитали
    в этом проходе: два блока подряд видят одну и ту же машину и одну и ту же ставку.
    """

    offer: Offer
    cargo: Cargo
    stage: str
    # Пока ТК «терпелива», соперником считается любой более выгодный живой диалог.
    patient: bool = True
    # План из расчёта ставки круга. Есть только в проходе от ставки экспедитора.
    forced: TripPlan | None = None
    detail: dict[str, Any] | None = None
    detail_known: bool = False
    ranked: list[TripPlan] | None = None
    unheld: list[TripPlan] | None = None
    deal_plans: list[TripPlan] | None = None
    candidate: TripPlan | None = None
    candidate_known: bool = False
    # Машина, которую выбрала проверка: её берёт блок «Подтвердить рейс».
    plan: TripPlan | None = None
    # Плечо, которое проверка «Круг этого тика уже держит ставку?» уже нашла.
    same_tick: _RoundInquiry | None = None


@dataclass(slots=True)
class _Initiative:
    """Один проход схемы по диалогу, который начинает сама ТК.

    Стадия «свой груз» — решение по своему грузу или общему лоту: закрыть круг, спросить экспедитора
    «ещё в силе?» или везти своей машиной. Стадия «ответ» — разбор ответа экспедитора на этот вопрос.
    """

    carrier_id: str
    stage: str
    # Свой груз или общий лот, которому ищут пару. В проходе по ответу не нужен.
    cargo: Cargo | None = None
    inquiry: _RoundInquiry | None = None
    # Ответ экспедитора: груз в силе и ставка названа.
    valid: bool = False
    rate: float = 0.0
    # Чем кончилось закрытие круга: closed / voiced / miss / stale. Пусто — круг не закрывали.
    status: str = ""
    changed: bool = False
    # Проход дошёл до блока «Везти своей машиной».
    carry: bool = False


class CarrierAgent:
    """Решения перевозчика. Публикует: quote, ready, decline, propose_deal, deal_confirm, round_ask.

    Ответ на запрос цены и на ставку экспедитора идёт по схеме компании (``tksim.algorithm``):
    от входа по связям до блока-исхода. По той же схеме идёт диалог, который ТК начинает сама:
    свой груз или общий лот в круг с запомненным предложением и разбор ответа экспедитора.
    Как ищется пара в памяти и как она бронируется — в коде.
    """

    def __init__(self, world: WorldSim) -> None:
        self.world = world
        self.memory: dict[str, dict[str, RememberedOffer]] = {}
        self._pending: dict[str, _RoundInquiry] = {}
        self._rate_polls: dict[str, _RatePoll] = {}
        # Предложение экспедитора, которое не спрашивает повторно: ждёт уже заданный вопрос по тому же грузу.
        self._waiting_offers: list[str] = []
        # Ответ «груз в силе» по номеру запроса: (подтверждён, ставка). Пока запрос и ставка те же, второй круг не нужен.
        self._answered: dict[tuple[str, str], tuple[bool, float]] = {}
        # (ТК, груз), по которому ставка пришла в этом проходе. Другая машина ту же цену сразу не спрашивает.
        self._rate_just_heard: set[tuple[str, str]] = set()
        # Когда по этому запросу ставка была названа. Нет метки — опрос считается свежим.
        self._rate_at: dict[tuple[str, str], datetime] = {}
        # Повторный запрос ставки перед созревшей сделкой: round_id → (ТК, запрос). Сделку по старой цифре не открывает.
        self._refresh: dict[str, tuple[str, str]] = {}
        # (ТК, запрос) → грузы, которым искали пару. Пока ответ не пришёл, своим рейсом они не уезжают.
        self._refresh_hold: dict[tuple[str, str], set[str]] = {}
        # В этот момент по запросу уже пробовали спросить заново. Пока часы не сдвинулись, второй запрос не уходит.
        self._refresh_tried: dict[tuple[str, str], datetime] = {}
        # Ответ опроса ставки. В отличие от `_answered`, сам по себе сделку не открывает.
        # Второе поле пустое — груз в силе, но экспедитор ставку ещё не назвал.
        self._rate_answers: dict[tuple[str, str], tuple[bool, float | None]] = {}
        self._solo_only: set[tuple[str, str]] = set()
        self._memory_epoch: dict[str, int] = {}
        # Груз уже сверен с памятью до этого номера и с этой ставкой. Повторный тик его не пересчитывает:
        # новое предложение экспедитора или новая цена запускают проверку снова.
        self._pair_scanned: dict[tuple[str, str], tuple[int, float, datetime]] = {}
        self._pair_context: dict[str, tuple[object, ...]] = {}
        # Один проход «круг этого тика» на предложение: схема читает его и до опроса, и в цепочке.
        self._same_tick_cache: dict[str, _RoundInquiry | None] = {}
        # (ТК, груз): схема решила искать обратный груз. Вопросы уходят, когда рейс назначен.
        self._return_wanted: set[tuple[str, str]] = set()
        # (ТК, груз): рейс назначен, вопросы об обратном грузе уйдут в ближайший ход этой ТК.
        self._return_due: list[tuple[str, str]] = []
        # (ТК, груз рейса, запомненный груз): об этом грузе после этого рейса уже спрашивали.
        self._return_asked: set[tuple[str, str, str]] = set()
        # Вопрос об обратном грузе → диалог, который ТК открыла этим вопросом. Сделки нет — ТК его закроет.
        self._return_dialogs: dict[str, str] = {}
        # (ТК, груз рейса): вопрос не ушёл из-за занятого лимита диалогов — поиск повторится в следующий ход.
        self._return_retry: set[tuple[str, str]] = set()
        # (ТК, груз): последняя ставка, которую ТК сама назвала экспедитору по этому грузу —
        # в ответе на запрос цены, во встречной или в поиске продолжения.
        self._named: dict[tuple[str, str], int] = {}
        # Машина → когда ТК снова ищет ей продолжение, если та всё ещё без следующего рейса.
        self._next_search: dict[str, datetime] = {}
        # Машина в рейсе → момент, на который уже запланировано начало её поиска.
        self._search_opens: dict[str, datetime] = {}
        # Машина → (число законченных рейсов, грузы незаконченных): сменилось — поиск сразу.
        self._search_seen: dict[str, tuple[object, ...]] = {}
        # ТК → (метка состояния, город погрузки → [(до какого момента груз можно погрузить, вес)]):
        # грузы, которые ТК знает и может взять. Пересчитывается, когда сдвинулись часы или сделки.
        self._wait_supply_cache: dict[str, tuple[tuple[object, ...], dict[str, list[tuple[datetime, float]]]]] = {}
        # ТК → (метка состояния, [(машина, город без следующего рейса, когда)]).
        self._fleet_free_cache: dict[str, tuple[tuple[object, ...], list[tuple[str, str, datetime | None]]]] = {}
        # ТК → грузы, о которых она когда-либо узнала: свои, лоты на её доске, предложения экспедиторов.
        self._seen_cargos: dict[str, set[str]] = {}
        # (момент часов, рабочие дни от начала прогона до него).
        self._since_start: tuple[datetime, float] | None = None
        # Рабочие дни от нынешнего момента до момента приезда: момент часов и таблица для него.
        self._lead_now: datetime | None = None
        self._lead_cache: dict[datetime, float] = {}
        # Повтор проверки маржи пары: слот машины, грузы, ставки и порог. Сценарий или таблица
        # ценности города сменились — память этой ТК сбрасывается. Ссылки на сценарий и таблицу
        # держатся, чтобы новый объект не совпал по адресу со старым.
        self._margin_cache: dict[str, dict[tuple[object, ...], bool]] = {}
        self._margin_held: dict[str, tuple[object, object]] = {}
        self._margin_memo = True
        self._next_seq = 0

    def _own_and_shared(self) -> bool:
        self._drop_dead_refreshes()
        changed = False
        for company in self.world._carriers_companies():
            for cargo in self.world._visible(company.company_id):
                if cargo.shared or cargo.owner_company_id != company.company_id:
                    continue
                if cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
                    continue
                if self._pair_waiting(company.company_id, cargo.cargo_id):
                    continue
                moved, carry = self._own_initiative(company.company_id, cargo)
                changed |= moved
                if not carry:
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
                moved, carry = self._own_initiative(company.company_id, cargo)
                changed |= moved
                if not carry:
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
            reason = self.world._try_commit(
                plan, kind=kind, customer=customer, rate=rate,
                offer_id=offer_id, pair_cargo_id=partner_id,
            )
            if reason is None:
                self._trip_booked(carrier_id, cargo, plan, round_trip=partner_id is not None)
            return reason
        partner = self.world.cargos[partner_id]
        if partner.shared or partner.owner_company_id != carrier_id:
            return "low_rate"
        second = self._second_plan(truck, plan, partner)
        if second is None:
            return "late"
        reason = self.world._try_commit_many([
            booking, Booking(second, "own_fleet", carrier_id, None, None, cargo.cargo_id),
        ])
        if reason is None:
            self._trip_booked(carrier_id, cargo, plan, round_trip=True)
        return reason

    def _carriers(self) -> bool:
        changed = False
        for company in self.world._carriers_companies():
            changed |= self._read_inbox(company.company_id)
            changed |= self._resolve_stalls(company.company_id)
            changed |= self._seek_return_cargo(company.company_id)
            changed |= self._seek_next(company.company_id)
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
        if not self._question_open(carrier_id):
            changed |= self._release_waiting_offers(carrier_id)
        changed |= self._finish_silent_own_rates(carrier_id)
        return changed

    def _finish_silent_own_rates(self, carrier_id: str) -> bool:
        """«Готов везти» экспедитор прочитал и ту же ставку не повторил: вопрос закрыт.

        Реплики нет, потому что число уже было в ответе на ``next:`` или ``return:``.
        Пока письмо не прочитано, ждём: экспедитор может принять ставку и назвать её.
        Груз уже ушёл — ожидание снимается без второго «в силе».
        """
        changed = False
        for inquiry in list(self._pending.values()):
            if inquiry.carrier_id != carrier_id or not inquiry.round_id.endswith(":own"):
                continue
            if not self._own_ask_left_unanswered(inquiry):
                continue
            rate = self._rate_told_before_own_ask(inquiry)
            cargo = self.world.cargos.get(inquiry.memory_cargo_id)
            if rate is None or not self._cargo_free(cargo, self.world.deals):
                self._pending.pop(inquiry.round_id, None)
                self._close_return_dialog(inquiry)
                changed = True
                continue
            changed = True
            self._on_round_answer(
                carrier_id,
                {"round_id": inquiry.round_id, "valid": True, "rate_rub": rate},
            )
        return changed

    def _own_ask_left_unanswered(self, inquiry: _RoundInquiry) -> bool:
        """Последняя реплика диалога — это «Готов везти», и экспедитор его уже прочитал."""
        offer = self.world.offers.get(inquiry.memory_offer_id)
        if offer is None or not offer.conversation_id:
            return False
        messages = self.world.bus.messages_in(offer.conversation_id)
        if not messages:
            return False
        last = messages[-1]
        envelope = last.envelope
        if envelope is None or envelope.get("type") != "round_ask" or envelope.get("round_id") != inquiry.round_id:
            return False
        return bool(last.acked)

    def _rate_told_before_own_ask(self, inquiry: _RoundInquiry) -> float | None:
        """Ставка из предыдущего ответа «в силе» на ``next:`` или ``return:``."""
        offer = self.world.offers.get(inquiry.memory_offer_id)
        if offer is None or not offer.conversation_id:
            return None
        for message in reversed(self.world.bus.messages_in(offer.conversation_id)):
            envelope = message.envelope
            if message.sender != offer.forwarder_id or envelope is None:
                continue
            if envelope.get("type") != "round_answer":
                return None
            round_id = envelope.get("round_id")
            if not isinstance(round_id, str) or not round_id.startswith(("next:", "return:")):
                return None
            rate = envelope.get("rate_rub")
            if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                return None
            return float(rate)
        return None

    @staticmethod
    def _cargo_free(cargo: Cargo | None, deals: Mapping[str, object]) -> TypeGuard[Cargo]:
        """Груз ещё можно везти: не забран и не снят."""
        return cargo is not None and cargo.state in {"new", "searching"} and cargo.cargo_id not in deals

    def _on_ask_price(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        """Запрос цены без ставки экспедитора.

        Груз уже забран или снят — отказ «нет машины», схема не начинается: экспедитор
        ждёт ответ, и диалог нельзя оставлять пустым до конца дня. Иначе схема компании
        от входа «Экспедитор запросил ставку». Встроенная цепочка: нет машины или она не
        успевает — отказ; есть чужое плечо круга, которое стоит переспросить, — вопрос и
        ожидание ответа; иначе ТК называет меньшее из прямой ставки и круга.
        """
        offer_id = str(envelope["offer_id"])
        if offer_id in self.world.offers:
            return False
        cargo_id = str(envelope["cargo_id"])
        cargo = self.world.cargos.get(cargo_id)
        offer = Offer(
            offer_id=offer_id,
            cargo_id=cargo_id,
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
        if cargo is not None:
            self.world._rating(offer.forwarder_id, carrier_id).asked.add(cargo.cargo_id)
            self._remember(offer)
        return self._settle_priced(offer)

    def _on_offer(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        offer_id = str(envelope["offer_id"])
        if offer_id in self.world.offers:
            return False
        cargo = self.world.cargos.get(str(envelope["cargo_id"]))
        rate = float(envelope["rate_rub"])
        if cargo is None:
            offer = Offer(
                offer_id=offer_id,
                cargo_id=str(envelope["cargo_id"]),
                forwarder_id=str(envelope["forwarder_id"]),
                carrier_id=carrier_id,
                round=int(envelope.get("round") or 1),
                rate_rub=rate,
                state="sent",
                conversation_id=conversation_id,
            )
            self.world.offers[offer_id] = offer
            self.world._offer_epoch += 1
            self._decline(offer, "no_truck")
            return True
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
        if not self._cargo_free(cargo, self.world.deals):
            self._decline(offer, "no_truck")
            return True
        # Схема «по умолчанию»: свой или общий груз этого тика уже держит ставку — пара
        # закрывается до отказа и до вопроса «ещё в силе?».
        if self._close_same_tick_by_scheme(offer, cargo):
            return True
        if self._defer_rate_polls(offer):
            return True
        return self._settle_priced(offer)

    def _finish_single(self, offer: Offer) -> bool:
        """Предложение идёт одним рейсом: схема компании от входа «Экспедитор назвал ставку».

        Вопрос по плечу уже закрыт. Груз за это время забрали или сняли, а ответа на ставку
        ещё не было — отказ, не тишина до конца дня.
        """
        cargo = self.world.cargos.get(offer.cargo_id)
        if not self._cargo_free(cargo, self.world.deals):
            if offer.state == "sent":
                self._decline(offer, "no_truck")
                return True
            return False
        if offer.state != "sent":
            return False
        return self._begin(offer, cargo)

    def _close_board(self, carrier_id: str) -> None:
        """По каждому грузу ТК оставляет самый дорогой опрос и решает дальше по выходу его блока «Ожидание».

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
            if not self._cargo_free(cargo, self.world.deals):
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
            algorithm, node = self._waited_at(offer.carrier_id, board.nodes.get(offer.offer_id), WAIT_WINDOW)
            self._walk_on(_Flow(offer, cargo, WINDOW), algorithm, algorithm.follow(node, "next"))

    # --- Схема компании: ответ на запрос цены и на ставку экспедитора ---

    def _begin(self, offer: Offer, cargo: Cargo) -> bool:
        """Ставка экспедитора пришла: решить, прямой это рейс или круг, и пройти схему от входа.

        Круг — когда ставка не ниже названной ТК, но ниже прямой: такую ставку держит только
        второе плечо. Его запоминает предложение, а план из расчёта ставки идёт в этот проход.
        """
        carrier_id = offer.carrier_id
        if self.world._cost(cargo, carrier_id) is None:
            self._decline(offer, "low_rate")
            return True
        if offer.state != "sent":
            return False
        detail = self._named_rate_detail(carrier_id, cargo)
        offer.round_cargo_id = None
        offer.round_offer_id = None
        offer.round_partner_first = False
        forced: TripPlan | None = None
        if detail is not None:
            named = float(detail["rate_rub"])
            direct = float("inf") if detail["direct_rate"] is None else float(detail["direct_rate"])
            # Ставка 2 — только когда прямой рейс этой ставкой не берётся.
            if offer.rate_rub + 1e-6 >= named and named < direct and offer.rate_rub + 1e-6 < direct:
                self._stamp_round(offer, detail)
                forced = detail["offer_plan"]
        flow = _Flow(offer, cargo, ARRIVAL, forced=forced, detail=detail, detail_known=True)
        return self._walk(flow, "start")

    def _walk(self, flow: _Flow, entry: str) -> bool:
        """Идти от входа по связям до блока-исхода. True — предложение или мир изменились."""
        algorithm = self.world._company(flow.offer.carrier_id).flow
        node = algorithm.entry(entry)
        if node is None:
            # Вход убрали из схемы, а предложение уже в пути: его доводит встроенная схема.
            algorithm = DEFAULT_ALGORITHM
            node = algorithm.entry(entry)
        return self._walk_on(flow, algorithm, node)

    def _walk_on(self, flow: _Flow, algorithm: Algorithm, node: Node | None) -> bool:
        """Идти по связям от блока ``node``: до ответа или до ожидания, которому ещё есть чего ждать."""
        for _ in range(len(algorithm.nodes) + 1):
            if node is None:
                break
            block = node.block
            if flow.stage not in node.stages:
                break
            if block.opens is not None:
                node = algorithm.follow(node, "next")
            elif block.group == "check":
                node = algorithm.follow(node, "yes" if self._check(flow, node) else "no")
            elif node.type == WAIT:
                parked = self._wait(flow, node)
                if parked is not None:
                    return parked
                node = algorithm.follow(node, "next")
            elif node.type == "seek_return":
                self._want_return(flow.offer.carrier_id, flow.cargo)
                node = algorithm.follow(node, "next")
            else:
                return self._finish(flow, algorithm, node)
        # Оборванная цепочка: молчать нельзя, экспедитор ждёт ответа.
        self._decline(flow.offer, self._auto_reason(flow))
        return True

    def _waited_at(self, carrier_id: str, node_id: str | None, mode: str) -> tuple[Algorithm, Node]:
        """Блок «Ожидание», на котором стоит предложение, в нынешней схеме компании.

        Схему могли поправить, пока предложение ждало. Блока больше нет или он ждёт другого —
        продолжение берётся из встроенной схемы.
        """
        algorithm = self.world._company(carrier_id).flow
        node = None if node_id is None else algorithm.node(node_id)
        if node is not None and node.type == WAIT and node.param("mode") == mode:
            return algorithm, node
        return DEFAULT_ALGORITHM, cast(Node, DEFAULT_ALGORITHM.node("wait" if mode == WAIT_WINDOW else "stall"))

    def _check(self, flow: _Flow, node: Node) -> bool:
        offer = flow.offer
        carrier_id = offer.carrier_id
        kind = node.type
        if kind == "cargo_free":
            # Ветка схемы. Занятый груз до неё уже получает тот же отказ: сюда приходим, когда груз свободен.
            return self._cargo_free(flow.cargo, self.world.deals)
        if kind == "has_trucks":
            return bool(self.world._company_trucks(carrier_id))
        if kind == "on_time":
            # Успевает свободная машина: удержанная под свой груз ТК не считается.
            return bool(self._flow_unheld(flow))
        if kind == "not_held":
            return bool(self._flow_unheld(flow))
        if kind == "poll_round_leg":
            return self._defer_rate_polls(offer)
        if kind == "covers_quote":
            detail = self._flow_detail(flow)
            return detail is not None and offer.rate_rub + 1e-6 >= float(detail["rate_rub"])
        if kind == "same_tick_round":
            flow.same_tick = self._same_tick_inquiry(offer)
            return flow.same_tick is not None
        if kind == "exit_pays":
            return self._exit_pays(carrier_id, flow.cargo)
        if kind == "covers_margin":
            plan = self._flow_candidate(flow)
            if plan is None:
                return False
            cost = self.world._trip_cost(flow.cargo, carrier_id, plan.deadhead_km)
            if cost is None:
                return False
            margin = self._negotiated_margin(carrier_id, flow.cargo, self.world.engine.trucks[plan.truck_id])
            extra = node.param("extra")
            shift = self._leg_shift(carrier_id, plan)
            return passes_margin(offer.rate_rub + shift, cost, margin + float(cast(float, extra)))
        if kind == "passes_threshold":
            return self._flow_candidate(flow) is not None
        if kind == "round_named":
            return bool(offer.round_cargo_id)
        if kind == "candidate_taken":
            return self._taken_since_ready(offer)
        if kind == "rival_better":
            return self._rival_better(flow)
        if kind == "lifts_round_profit":
            return self._second_leg_lifts(offer)
        if kind == "close_round_leg":
            leg = self._executable_round(offer)
            flow.plan = None if leg is None else leg[0]
            return flow.plan is not None
        raise ValueError(f"unknown check block: {kind}")

    def _rival_better(self, flow: _Flow) -> bool:
        """По каждой подходящей машине жив диалог выгоднее. Нет — машину без соперника запоминает проход."""
        offer = flow.offer
        plans = self._flow_deal_plans(flow)
        for plan in plans:
            trip = self.world._trip_cost(flow.cargo, offer.carrier_id, plan.deadhead_km)
            # Выгода диалога — результат рейса на машино-день: длинный рейс должен дать больше короткого.
            profit = self._route_score(
                offer.carrier_id,
                [(plan, offer.rate_rub, 0.0 if trip is None else float(trip))],
                since=self._free_at(self.world.engine.trucks[plan.truck_id]),
            ).day_rub
            if self._rival(offer, plan.truck_id, profit, patient=flow.patient) is None:
                flow.plan = plan
                return False
        return bool(plans)

    def _wait(self, flow: _Flow, node: Node) -> bool | None:
        """Блок «Ожидание». None — ждать нечего, решение идёт дальше по выходу; иначе проход остановлен."""
        if node.param("mode") == WAIT_RIVAL:
            return self._pause(flow, node)
        if not self._join_window(flow, node):
            return None
        return True

    def _finish(self, flow: _Flow, algorithm: Algorithm, node: Node) -> bool:
        offer = flow.offer
        kind = node.type
        if kind == "await_leg":
            if any(poll.priced_offer_id == offer.offer_id for poll in self._rate_polls.values()):
                return True
            # Вопроса в пути нет: молчать нельзя, экспедитор ждёт ставку.
            return self._quote(flow)
        if kind == "quote":
            return self._quote(flow)
        if kind == "ready":
            plan = self._flow_candidate(flow)
            if plan is None:
                self._decline(offer, self._auto_reason(flow))
                return True
            return self._ready(offer, plan)
        if kind == "decline":
            reason = str(node.param("reason"))
            if reason == AUTO_REASON:
                reason = self._auto_reason(flow)
            self._decline(offer, reason, counter=self._names_counter(algorithm, node, reason))
            return True
        if kind == "close_same_tick":
            inquiry = flow.same_tick if flow.same_tick is not None else self._same_tick_inquiry(offer)
            if inquiry is None:
                self._decline(offer, self._auto_reason(flow))
                return True
            rate = float(offer.rate_rub)
            status = self._close_answered_pair(inquiry, rate)
            if status == "stale":
                # Старая цифра в сделку не идёт. Предложение ждёт ответ и не получает отказ «низкая ставка».
                self._defer_offer(offer.offer_id)
                return True
            if status == "miss":
                self._decline(offer, "low_rate")
                return True
            self._answered[(offer.carrier_id, offer.offer_id)] = (True, rate)
            self._stamp_rate(offer.carrier_id, offer.offer_id)
            if inquiry.memory_offer_id:
                self._stamp_rate(inquiry.carrier_id, inquiry.memory_offer_id)
            return True
        if kind == "confirm":
            plan = self._lock_complement(offer) if offer.round_cargo_id else flow.plan or self._unchecked_plan(flow)
            if plan is None:
                self._decline(offer, self._auto_reason(flow))
            else:
                self._confirm_carriage(offer, plan)
            return True
        raise ValueError(f"unknown outcome block: {kind}")

    def _exit_pays(self, carrier_id: str, cargo: Cargo) -> bool:
        """Город выгрузки — не тупик: машина, которая там освободится, в среднем заработает, а не потеряет.

        Мерка — ценность города для этой ТК (``WorldSim._position_value``): не ниже нуля — «да».
        Оценить нечем (средних ATI из города нет) — «да»: сказать, что город убыточный, нельзя.
        """
        value = self.world._position_value(carrier_id, cargo.dest)
        return value is None or value >= 0

    def _shift(self, carrier_id: str, start: str, dest: str) -> int:
        """Поправка плеча на ценность города: доля разницы «город выгрузки − город, где машина стоит».

        Доля — число схемы ``position_value_share_pct``. Плюс — рейс ведёт в город лучше нынешнего:
        ставка с поправкой выше названной, и рейс проходит порог раньше. Минус — в город хуже:
        ставка должна быть выше на эту сумму. Ноль доли, тот же город или города без оценки — 0.
        """
        share = self.world._company(carrier_id).flow.params.position_value_share_pct
        if share <= 0 or start == dest:
            return 0
        return position_shift(
            self.world._position_value(carrier_id, start),
            self.world._position_value(carrier_id, dest),
            share,
        )

    def _leg_shift(self, carrier_id: str, plan: TripPlan, *, booked: bool | None = None) -> int:
        """Поправка рейса по плану: от города, где машина стоит перед рейсом, до города выгрузки.

        Две части: разница ценности городов (``_shift``) и разница ожидания груза в них на момент,
        когда машина там окажется (``_wait_shift``). У уже взятого рейса (``booked``; по умолчанию —
        по грузу уже есть сделка) ожидание не считается: решение принято, очередь в городе
        выезда на него больше не влияет.
        """
        static = self._shift(carrier_id, plan.origin_city, plan.dest_city)
        if booked is None:
            booked = plan.cargo_id in self.world.deals
        return static if booked else static + self._wait_shift(carrier_id, plan)

    def _wait_shift(self, carrier_id: str, plan: TripPlan) -> int:
        """Поправка плеча на скопление машин: доля × (ожидание в городе стоянки − ожидание в городе выгрузки).

        Ожидание — стоимость простоя машины без следующего рейса (``_wait_cost``): в городе стоянки
        на момент выезда, в городе выгрузки на конец выгрузки, даже если это тот же город.
        Плюс — машина уезжает из очереди, минус — встаёт в неё. Доля та же, что у ценности города.
        У круга ожидание в промежуточном городе входит в оба плеча с разным знаком и сокращается.
        Нет оценки хотя бы одного города, доля или стоимость суток не больше нуля — 0.
        """
        params = self.world._company(carrier_id).flow.params
        share = params.position_value_share_pct
        if share <= 0 or params.wait_day_cost <= 0:
            return 0
        values = self.world._position_values(carrier_id)
        if plan.origin_city not in values or plan.dest_city not in values:
            return 0
        start = self._wait_cost(carrier_id, plan.origin_city, plan.depart_at, plan.truck_id)
        end = self._wait_cost(carrier_id, plan.dest_city, plan.unload_end, plan.truck_id)
        return rubles((start - end) * share / 100)

    def _wait_cost(self, carrier_id: str, city: str, at: datetime, truck_id: str) -> int:
        """Во что ТК оценивает ожидание груза машиной, которая в момент ``at`` окажется в городе без рейса, ₽.

        Перед ней — свои машины без следующего рейса, которые будут в городе не позже неё: чужих
        машин ТК не видит. Им и ей достаются грузы из города, которые ТК знает и которые доживут
        до ``at`` (``_wait_supply``), и новые грузы по потоку из этого города (``_cargo_flow``).
        Ожидаемые рабочие дни (``expected_wait_days``) × число схемы ``wait_day_cost``, но не больше
        дней терпения по той же цене плюс разница «ценность города − уехать порожняком сразу»
        (``wait_cost``). Число схемы не больше нуля, города нет в оценке или своих сделок ещё
        мало, чтобы судить о потоке, — 0.
        """
        day_cost = float(self.world._company(carrier_id).flow.params.wait_day_cost)
        if day_cost <= 0:
            return 0
        if self.world._position_value(carrier_id, city) is None:
            return 0
        limit = self.world._wait_limit(carrier_id, city)
        flow = self._cargo_flow(carrier_id, city)
        if flow is None:
            return 0
        now = self.world.engine.clock.now
        at = max(at, now)
        queue = sum(
            1
            for other_id, free_city, free_at in self._fleet_free(carrier_id)
            if other_id != truck_id and free_city == city and (free_at is None or free_at <= at)
        )
        supply = sum(weight for alive_until, weight in self._wait_supply(carrier_id).get(city, ()) if alive_until >= at)
        days = expected_wait_days(queue, supply, flow, self._lead_days(now, at))
        return wait_cost(days, day_cost, limit)

    def _cargo_flow(self, carrier_id: str, city: str) -> float | None:
        """Сколько новых грузов из города эта ТК может ждать себе в рабочий день. None — судить пока не по чему.

        ТК не знает, сколько грузов появляется на рынке и сколько машин у других ТК. Она знает
        свой опыт: сколько сделок заключила за рабочий день — столько грузов ей достаётся.
        Окно схемы ``deal_pace_days`` берёт только последние рабочие дни; 0 — с начала прогона.
        На города этот темп раскладывается по публичной статистике направлений
        (``WorldSim._city_share``). Пока своих сделок в окне меньше ``WAIT_MIN_DEALS``, темп —
        случайное число, и оценки нет.
        """
        pace = self._deal_pace(carrier_id)
        if pace is None:
            return None
        deals, days = pace
        if deals < WAIT_MIN_DEALS or days <= 0:
            return None
        return deals / days * self.world._city_share(city)

    def _deal_pace(self, carrier_id: str) -> tuple[int, float] | None:
        """Сколько своих сделок и за сколько рабочих дней брать темп потока.

        Окно схемы не длиннее уже прожитого прогона. 0 — все сделки с начала прогона, как раньше:
        их число лежит в ``WorldSim._carrier_deals``, тесты логики подставляют его напрямую.
        Положительное окно считает сделки по их времени, не этот счётчик.
        """
        world = self.world
        elapsed = self._lead_days_since_start()
        if elapsed <= 0:
            return None
        window = float(world._company(carrier_id).flow.params.deal_pace_days)
        if window <= 0:
            return world._carrier_deals.get(carrier_id, 0), elapsed
        span = min(window, elapsed)
        since = world._earlier(world.engine.clock.now, span * world.engine.scenario.day_seconds)
        deals = sum(
            1
            for deal in world.deals.values()
            if deal.carrier_id == carrier_id and deal.created_at >= since
        )
        return deals, span

    def _lead_days_since_start(self) -> float:
        """Рабочие дни от начала прогона до нынешнего момента: за столько ТК копила свои сделки."""
        world = self.world
        now = world.engine.clock.now
        if self._since_start is None or self._since_start[0] != now:
            days = world._elapsed(world.engine.clock.start, now) / world.engine.scenario.day_seconds
            self._since_start = (now, days)
        return self._since_start[1]

    def _win_share(self, carrier_id: str) -> float:
        """Какая доля грузов, о которых ТК узнала, досталась ей: её сделки к числу увиденных грузов.

        Груз экспедитора и общий лот видят и другие ТК, сколько их — ТК не знает. Свой опыт
        говорит ей, как часто такой груз достаётся именно ей. Увиденных грузов нет — 0.
        """
        seen = len(self._seen_cargos.get(carrier_id, ()))
        if seen <= 0:
            return 0.0
        return min(1.0, self.world._carrier_deals.get(carrier_id, 0) / seen)

    def _fleet_free(self, carrier_id: str) -> list[tuple[str, str, datetime | None]]:
        """Машины ТК: (машина, город, где она окажется без следующего рейса, когда — None, если уже там).

        Город и момент — конец последнего незаконченного рейса машины; у свободной — её стоянка.
        Пересчитывается, когда сдвинулись часы, сделки или число рейсов у машин ТК.
        """
        world = self.world
        now = world.engine.clock.now
        trucks = world._company_trucks(carrier_id)
        stamp = (now, len(world.deals), sum(len(truck.bindings) for truck in trucks))
        cached = self._fleet_free_cache.get(carrier_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        rows: list[tuple[str, str, datetime | None]] = []
        for truck in trucks:
            last = max((binding for binding in truck.bindings if binding.end > now), key=_binding_end, default=None)
            rows.append((truck.truck_id, truck.city if last is None else last.dest, None if last is None else last.end))
        self._fleet_free_cache[carrier_id] = (stamp, rows)
        return rows

    def _lead_days(self, now: datetime, at: datetime) -> float:
        """Рабочие дни от ``now`` до ``at``. Один и тот же момент спрашивают много раз за ход."""
        if self._lead_now != now:
            self._lead_now = now
            self._lead_cache = {}
        days = self._lead_cache.get(at)
        if days is None:
            days = self.world._elapsed(now, at) / self.world.engine.scenario.day_seconds
            self._lead_cache[at] = days
        return days

    def _wait_supply(self, carrier_id: str) -> dict[str, list[tuple[datetime, float]]]:
        """Грузы, которые ТК знает и считает доступными, по городам погрузки: (срок погрузки, вес).

        Только то, что ТК видит сама. Свой груз и общий лот на её доске: пока они ищут машину,
        ТК видит это прямо. Груз из памяти предложений экспедиторов: ТК знает о нём из запроса,
        срок погрузки назван там же («погрузка до…»). Забрал ли его кто-то другой, ей не сообщают:
        груз считается доступным до срока погрузки, если ТК не взяла его сама.

        Свой груз достаётся ТК целиком — вес 1. Лот и груз экспедитора видят и другие ТК — вес
        равен доле увиденных грузов, которая по опыту достаётся ей (``_win_share``).
        """
        world = self.world
        remembered = self.memory.get(carrier_id, {})
        seen = self._seen_cargos.setdefault(carrier_id, set())
        stamp = (world.engine.clock.now, len(world.deals), len(world.cargos), len(remembered), len(seen))
        cached = self._wait_supply_cache.get(carrier_id)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        rows: list[tuple[str, datetime, bool]] = []
        for cargo in world.cargos.values():
            direct = self._seen_directly(carrier_id, cargo)
            if not direct and cargo.cargo_id not in remembered:
                continue
            seen.add(cargo.cargo_id)
            if direct:
                # Свой груз и лот на своей доске: ищет ли он ещё машину, ТК видит сама.
                if not self._cargo_free(cargo, world.deals):
                    continue
            else:
                deal = world.deals.get(cargo.cargo_id)
                if deal is not None and deal.carrier_id == carrier_id:
                    continue
            rows.append((cargo.origin, load_deadline(world.engine, cargo), direct and not cargo.shared))
        share = self._win_share(carrier_id)
        found: dict[str, list[tuple[datetime, float]]] = {}
        for origin, alive_until, own in rows:
            found.setdefault(origin, []).append((alive_until, 1.0 if own else share))
        self._wait_supply_cache[carrier_id] = (
            (world.engine.clock.now, len(world.deals), len(world.cargos), len(remembered), len(seen)),
            found,
        )
        return found

    def _wait_gain_limit(self, carrier_id: str, city: str) -> int:
        """Наибольшая прибавка к поправке плеча из этого города за счёт ожидания: для отсева до плана."""
        params = self.world._company(carrier_id).flow.params
        if params.position_value_share_pct <= 0 or params.wait_day_cost <= 0:
            return 0
        if self.world._position_value(carrier_id, city) is None:
            return 0
        highest = WAIT_PATIENCE_DAYS * params.wait_day_cost + self.world._wait_limit(carrier_id, city)
        return rubles(highest * params.position_value_share_pct / 100)

    def _best_start_shift(self, carrier_id: str, dest: str) -> int:
        """Наибольшая поправка первого плеча в ``dest`` среди машин ТК: для отсева до выбора машины.

        Ожидание в городе стоянки берётся наибольшим возможным, в городе выгрузки — нулевым:
        точная поправка плеча не выше этой.
        """
        shifts = [
            self._shift(carrier_id, city, dest) + self._wait_gain_limit(carrier_id, city)
            for city in {self._free_city(truck) for truck in self.world._company_trucks(carrier_id)}
        ]
        return max(shifts, default=0)

    def _route_rank(self, carrier_id: str, score: RouteScore) -> tuple[float, int]:
        """Ключ маршрута с допуском схемы: ₽ на машино-день, внутри шага — меньше доля порожнего.

        Шаг — ``route_day_tie_rub``. Ноль сравнивает результат точно. Процент от лучшего круга
        здесь не используется: ключ считается по маршруту отдельно, до того как выбран сосед.
        """
        return score.rank(float(self.world._company(carrier_id).flow.params.route_day_tie_rub))

    def _fit_wait_seconds(self, carrier_id: str, now: datetime, seconds: float) -> float:
        """Укоротить открываемую паузу, чтобы после неё до конца дня остался запас схемы.

        Запас 0 или пауза, которая и так кончается раньше, — длина прежняя. Днём запас паузу
        не ускоряет. Порог ставки здесь не считается. Уже открытое окно этот метод не трогает:
        его зовут только когда паузу ставят.
        """
        reserve = float(self.world._company(carrier_id).flow.params.reply_reserve_min)
        if reserve <= 0 or seconds <= 0:
            return seconds
        scenario = self.world.engine.scenario
        left = seconds_until_close(now, scenario.day_start, scenario.day_end)
        room = left - reserve * 60
        if room <= 0:
            return 0.0
        return min(seconds, float(room))

    def _day_min(self, carrier_id: str, truck: TruckRuntime) -> float:
        """Норма круга на машино-день для этой машины, ₽. Не больше нуля — нормы нет.

        Число схемы ``route_day_min`` — норма машины, которая только что освободилась или ещё
        в рейсе. Ожидание — тоже выбор, и чем дольше машина стоит, тем меньше от него толку:
        норма снижается линейно с рабочими часами простоя и за ``route_day_wait_hours`` доходит
        до нуля. Ноль часов — норма от простоя не зависит.
        """
        params = self.world._company(carrier_id).flow.params
        norm = float(params.route_day_min)
        wait = float(params.route_day_wait_hours)
        now = self.world.engine.clock.now
        if norm <= 0 or wait <= 0 or any(binding.end > now for binding in truck.bindings):
            return norm
        idle = self.world._elapsed(idle_since(self.world.engine, truck), now) / 3600
        return norm * max(0.0, 1 - idle / wait)

    def _free_at(self, truck: TruckRuntime) -> datetime:
        """Когда машина свободна под следующий рейс: сейчас или в конце её последнего незаконченного рейса."""
        now = self.world.engine.clock.now
        ends = [binding.end for binding in truck.bindings if binding.end > now]
        return max(ends) if ends else now

    def _route_score(
        self,
        carrier_id: str,
        legs: Sequence[tuple[TripPlan, float, float]],
        *,
        since: datetime,
    ) -> RouteScore:
        """Оценка маршрута целиком: плечи по порядку хода — (план, ставка, себестоимость с подгоном).

        Деньги — ставки минус себестоимость всех плеч и подгонов. Поправка — сумма поправок плеч
        на ценность города: доля разницы «город, где маршрут кончается − город, где машина стоит».
        Машино-дни — от ``since``, когда машина свободна под первое плечо, до конца выгрузки
        последнего.
        """
        last = legs[-1][0]
        return RouteScore(
            money_rub=sum(rate - cost for _plan, rate, cost in legs),
            position_rub=float(sum(self._leg_shift(carrier_id, plan) for plan, _rate, _cost in legs)),
            days=max(0.0, (last.unload_end - since).total_seconds() / 86400),
            empty_km=sum(plan.deadhead_km for plan, _rate, _cost in legs),
            loaded_km=sum(plan.loaded_km for plan, _rate, _cost in legs),
        )

    def _with_day_floor(
        self,
        carrier_id: str,
        truck: TruckRuntime,
        rate: int,
        cost: float,
        other_result: float,
        days: float,
        shift: int,
    ) -> int:
        """Ставка плеча круга не ниже той, с которой весь маршрут даёт норму на машино-день.

        ``other_result`` — результат другого плеча: его ставка с поправкой минус его себестоимость.
        ``shift`` — поправка этого плеча: в норму она входит, в названную ставку — нет.
        """
        return max(rate, minimum_day_rate(cost, other_result, days, self._day_min(carrier_id, truck)) - shift)

    def _leads_out(self, carrier_id: str, city: str, dest: str) -> bool:
        """Рейс из ``city`` в ``dest`` выводит машину в город лучше: ценность ``dest`` выше.

        Оценки нет хотя бы у одного города — «да»: сказать, что там хуже, нельзя.
        """
        here = self.world._position_value(carrier_id, city)
        there = self.world._position_value(carrier_id, dest)
        return here is None or there is None or there > here

    def _want_return(self, carrier_id: str, cargo: Cargo) -> None:
        """Блок «Искать обратный груз»: ТК решила искать. Вопросы уходят, когда рейс назначен.

        До брони рейса ещё нет: общий лот может достаться другой ТК, экспедитор может снять груз.
        И ставку на обратный груз ТК назовёт уже с учётом взятого рейса.
        """
        self._return_wanted.add((carrier_id, cargo.cargo_id))

    def _trip_booked(
        self, carrier_id: str, cargo: Cargo, plan: TripPlan, *, round_trip: bool
    ) -> None:
        """Рейс назначен. Схема решила искать обратный груз и рейс не в круге — вопросы экспедиторам.

        Сами вопросы уходят в ближайший ход этой ТК: бронь ставит и экспедитор, разбирая
        подтверждение, а письмо, отправленное посреди его хода, он в этом проходе уже не прочтёт.
        """
        key = (carrier_id, cargo.cargo_id)
        wanted = key in self._return_wanted
        # Груз, который уже забрали или сняли, обратного груза не ждёт.
        self._return_wanted = {
            item
            for item in self._return_wanted
            if item != key and self._cargo_free(self.world.cargos.get(item[1]), self.world.deals)
        }
        if wanted and not round_trip and key not in self._return_due:
            self._return_due.append(key)

    def _seek_return_cargo(self, carrier_id: str) -> bool:
        """Ход ТК: по назначенным рейсам, где схема решила искать обратный груз, уходят вопросы.

        Пока новые диалоги не открываются (конец дня), поиск ждёт следующего хода.
        """
        mine = [key for key in self._return_due if key[0] == carrier_id]
        if not mine or not self.world._dialogs_allowed():
            return False
        self._return_due = [key for key in self._return_due if key[0] != carrier_id]
        sent = 0
        for _carrier, cargo_id in mine:
            cargo = self.world.cargos.get(cargo_id)
            deal = self.world.deals.get(cargo_id)
            plan = self.world.plans.get(cargo_id)
            if cargo is None or deal is None or plan is None:
                continue
            if deal.carrier_id != carrier_id or deal.pair_cargo_id is not None:
                # Рейс за это время взят в круг: второе плечо уже есть.
                continue
            sent += self._ask_return_cargo(carrier_id, cargo, plan)
            if (carrier_id, cargo_id) in self._return_retry:
                # Слот диалога занят временно: рейс остаётся в очереди поиска.
                self._return_due.append((carrier_id, cargo_id))
        return sent > 0

    def _ask_return_cargo(self, carrier_id: str, cargo: Cargo, plan: TripPlan) -> int:
        """Спросить экспедиторов запомненных грузов из города выгрузки, которые машина успевает взять следом.

        Обратный груз грузится там же, где машина выгружается: порожнего пробега к нему нет.
        Груз из другого города машину из этого города не вывозит, а подгон к нему ставку только
        поднимает. Свой груз и общий лот на доске ТК берёт сама. Груз, по которому у ТК идёт
        живой опрос, уже в торге; груз, о котором она уже спросила и ждёт ответ, второй раз
        не спрашивается. Сначала груз, который ждёт дольше: его цена по лестнице выше.
        Ответ экспедитора разбирает схема от входа «Экспедитор ответил на вопрос ТК».
        Возвращает число отправленных вопросов.
        """
        truck = self.world.engine.trucks.get(plan.truck_id)
        deal = self.world.deals.get(cargo.cargo_id)
        if truck is None or deal is None:
            return 0
        polled = {poll.partner_cargo_id for poll in self._rate_polls.values() if poll.carrier_id == carrier_id}
        found: list[tuple[tuple[datetime, str], Offer]] = []
        for cargo_id, remembered in self.memory.get(carrier_id, {}).items():
            if cargo_id == cargo.cargo_id or (carrier_id, cargo.cargo_id, cargo_id) in self._return_asked:
                continue
            partner = self.world.cargos.get(cargo_id)
            if not self._cargo_free(partner, self.world.deals) or self._seen_directly(carrier_id, partner):
                continue
            if partner.origin != cargo.dest:
                continue
            if not self._leads_out(carrier_id, cargo.dest, partner.dest):
                # В город не лучше этого: машина зависнет уже там.
                continue
            offer = self.world.offers.get(remembered.offer_id)
            if offer is None or offer.state in {"sent"} | LIVE_STATES:
                continue
            if cargo_id in polled or self._remembered_ask_open(carrier_id, cargo_id):
                continue
            follow = plan_trip(self.world.engine, truck, partner)
            if follow is None or follow.origin_city != plan.dest_city or follow.depart_at < plan.unload_end:
                continue
            found.append(((partner.created_at, cargo_id), offer))
        found.sort(key=lambda item: item[0])
        # Лимит вопросов — на рейс, а не на один проход: повтор после занятого лимита диалогов его не обнуляет.
        # Число схемы отдельно от «Вопросов за один поиск» у машины без следующего рейса.
        asked = sum(1 for key in self._return_asked if key[:2] == (carrier_id, cargo.cargo_id))
        limit = int(self.world._company(carrier_id).flow.params.return_ask_limit)
        self._return_retry.discard((carrier_id, cargo.cargo_id))
        sent = 0
        for (_created, cargo_id), offer in found:
            if asked + sent >= limit:
                break
            round_id = f"return:{carrier_id}:{cargo.cargo_id}:{cargo_id}"
            if not self._send_return_ask(carrier_id, cargo, offer, round_id):
                # Диалог не открылся: занят лимит. Груз подходит, поэтому поиск повторится.
                self._return_retry.add((carrier_id, cargo.cargo_id))
                continue
            self._return_asked.add((carrier_id, cargo.cargo_id, cargo_id))
            self._pending[round_id] = _RoundInquiry(
                round_id=round_id,
                carrier_id=carrier_id,
                new_cargo_id=cargo.cargo_id,
                new_rate=float(deal.carrier_rate_rub or 0),
                kind=deal.kind,
                customer=deal.customer_id,
                offer_id=None,
                memory_cargo_id=cargo_id,
                memory_offer_id=offer.offer_id,
                memory_forwarder_id=offer.forwarder_id,
                truck_id=plan.truck_id,
                memory_first=False,
                seek_return=True,
            )
            sent += 1
        return sent

    def _send_return_ask(self, carrier_id: str, cargo: Cargo, offer: Offer, round_id: str) -> bool:
        """«Ищу обратный груз после выгрузки в … Груз ещё в силе? Какая ставка?» — в диалог запомненного груза."""
        reopened = not self.world._conversation_open(offer.conversation_id)
        conversation_id = self._reopen(offer)
        if conversation_id is None:
            return False
        if reopened:
            self._return_dialogs[round_id] = conversation_id
        envelope: dict[str, Any] = {
            "run": self.world.engine.run_id,
            "type": "round_ask",
            "round_id": round_id,
            "offer_id": offer.offer_id,
            "cargo_id": offer.cargo_id,
            "with_cargo_id": cargo.cargo_id,
            "seek": "return",
            "exit_city": cargo.dest,
        }
        value = self.world._position_value(carrier_id, cargo.dest)
        if value is not None:
            envelope["exit_value_rub"] = value
        try:
            city = self.world.engine.scenario.city(cargo.dest)
            place = f"в {city.name_in}" if city.name_in else f"({city.name})"
        except KeyError:
            place = f"({cargo.dest})"
        text = f"Ищу обратный груз после выгрузки {place}. Груз {offer.cargo_id} ещё в силе? Какая ставка?"
        self.world._post_message(
            conversation_id=conversation_id,
            sender=carrier_id,
            recipient=offer.forwarder_id,
            text=render(text, envelope),
            envelope=envelope,
        )
        return True

    def _seek_next(self, carrier_id: str) -> bool:
        """Ход ТК: машинам без следующего рейса ТК ищет продолжение — схема от входа «Машина остаётся без рейса».

        Входа в схеме компании нет — поиска нет: его убрали намеренно. Машина ищет сразу, как только
        освободилась или у неё сменился последний рейс, и затем через паузу блока, пока стоит без рейса.
        Пока новые диалоги не открываются (конец дня), поиск ждёт следующего хода.
        """
        algorithm = self.world._company(carrier_id).flow
        node = algorithm.entry("idle_truck")
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or node.type == "seek_next":
                break
            node = algorithm.follow(node, "next") if node.block.opens is not None else None
        if node is None or not self.world._dialogs_allowed():
            return False
        limit = int(cast(float, node.param("limit")))
        pause = float(cast(float, node.param("pause"))) * 60
        ahead = float(cast(float, node.param("ahead"))) * 3600
        over = float(cast(float, node.param("over")))
        step = float(cast(float, node.param("step")))
        empty_km = int(self.world._company(carrier_id).flow.params.search_empty_km)
        now = self.world.engine.clock.now
        promised = self._promised_trucks(carrier_id)
        sent = 0
        for truck in self.world._company_trucks(carrier_id):
            if truck.truck_id in promised:
                continue
            if not self._awaits_work(truck, ahead):
                # До конца последнего рейса ещё далеко. Момент, с которого машине пора искать
                # следующий, — событие прогона: иначе в тихие часы поиск начался бы только
                # с её освобождением.
                opens = self._search_opens_at(truck, ahead)
                if opens is not None and self._search_opens.get(truck.truck_id) != opens:
                    self._search_opens[truck.truck_id] = opens
                    self.world._schedule(opens, "seek", truck.truck_id)
                continue
            live = sorted(binding.cargo_id for binding in truck.bindings if binding.end > now)
            seen = (len(truck.bindings) - len(live), *live)
            if self._search_seen.get(truck.truck_id) != seen:
                # Машина освободилась или у неё сменился последний рейс: поиск не ждёт паузы.
                self._search_seen[truck.truck_id] = seen
                self._next_search.pop(truck.truck_id, None)
            due = self._next_search.get(truck.truck_id)
            if due is not None and now < due:
                continue
            due = self.world._later(now, pause)
            self._next_search[truck.truck_id] = due
            # Срок следующего поиска — событие прогона: иначе в тихие часы поиск ждал бы чужого события.
            self.world._schedule(due, "seek", truck.truck_id)
            sent += self._ask_next(
                carrier_id, truck, limit=limit, over_pct=over, step_pct=step, empty_km=empty_km
            )
        return sent > 0

    def _awaits_work(self, truck: TruckRuntime, ahead_seconds: float) -> bool:
        """У машины нет рейса после нынешнего, и следующий ей уже пора искать.

        Свободная машина — да. Машина в рейсе — когда до конца её последнего назначенного рейса
        осталось не больше ``ahead_seconds`` рабочего времени и ещё один незаконченный рейс ей можно
        назначить. Последний рейс круга считается так же, как одиночный.
        """
        now = self.world.engine.clock.now
        live = [binding for binding in truck.bindings if binding.end > now]
        if not live:
            return True
        if len(live) >= self.world._company(truck.company_id).policy.max_open_trips:
            return False
        last = max(live, key=lambda binding: binding.end)
        return self.world._elapsed(now, last.end) <= ahead_seconds

    def _search_opens_at(self, truck: TruckRuntime, ahead_seconds: float) -> datetime | None:
        """Когда машине в рейсе пора искать следующий: за ``ahead_seconds`` рабочего времени до конца
        её последнего назначенного рейса. None — ещё один рейс ей пока не назначить, она свободна
        или этот момент уже наступил."""
        now = self.world.engine.clock.now
        live = [binding for binding in truck.bindings if binding.end > now]
        if not live or len(live) >= self.world._company(truck.company_id).policy.max_open_trips:
            return None
        last = max(live, key=lambda binding: binding.end)
        opens = self.world._earlier(last.end, ahead_seconds)
        return opens if opens > now else None

    def _ask_next(
        self,
        carrier_id: str,
        truck: TruckRuntime,
        *,
        limit: int,
        over_pct: float,
        step_pct: float,
        empty_km: int,
    ) -> int:
        """Спросить экспедиторов о запомненных грузах, которые эта машина может взять следом.

        Вопрос — «ещё в силе? какая ставка?», без своей ставки: проходит ставка экспедитора — ТК
        берёт груз по ней. Не проходит — ТК называет свою (блок «Назвать свою ставку»): она
        посчитана здесь же и едет с вопросом.

        Груз — из любого города, пока порожний подгон не дальше ``empty_km``: 0 — предела нет.
        Подгон входит в ставку. Этот предел только у поиска, который начинает сама ТК: входящий
        запрос экспедитора его не смотрит. Ставка — та, что проходит порог
        именно этой машины: себестоимость с её подгоном, её маржа и поправка на ценность города.
        Спрашивается груз, по которому эта ставка не выше средней ATI больше чем на ``over_pct``
        процентов и ниже той, что ТК по этому грузу уже называла, не меньше чем на ``step_pct``
        процентов. Сначала грузы, рейс по которым по средней ATI даёт больше на машино-день —
        с подгоном, длительностью и поправкой на ценность города, так что город лучше нынешнего
        поднимает груз в очереди, но не обязателен; при близком результате — меньше доля порожнего,
        затем ниже ставка ТК относительно средней ATI, затем груз, который ждёт дольше.
        Возвращает число отправленных вопросов.
        """
        start = self._free_city(truck)
        free_at = self._free_at(truck)
        polled = {poll.partner_cargo_id for poll in self._rate_polls.values() if poll.carrier_id == carrier_id}
        found: list[tuple[tuple[object, ...], Offer, int]] = []
        for cargo_id, remembered in self.memory.get(carrier_id, {}).items():
            partner = self.world.cargos.get(cargo_id)
            if not self._cargo_free(partner, self.world.deals) or self._seen_directly(carrier_id, partner):
                continue
            offer = self.world.offers.get(remembered.offer_id)
            if offer is None or offer.state in {"sent"} | LIVE_STATES:
                continue
            if cargo_id in polled or self._remembered_ask_open(carrier_id, cargo_id):
                continue
            if (carrier_id, cargo_id) in self._rate_just_heard:
                # Эту цену только что назвали другой машине. Сразу её не переспрашиваем.
                continue
            average = self.world._lane_average(partner.origin, partner.dest)
            if average is None or average <= 0:
                continue
            plan = plan_trip(self.world.engine, truck, partner)
            if plan is None or self._blocks_own(carrier_id, plan):
                continue
            if empty_km > 0 and plan.deadhead_km > empty_km:
                # Дальше предела своего поиска груз не спрашивается. Ровно предел ещё берётся.
                continue
            cost = self.world._trip_cost(partner, carrier_id, plan.deadhead_km)
            if cost is None:
                continue
            margin = self._negotiated_margin(carrier_id, partner, truck)
            # Поправка на ценность города может покрыть себестоимость с маржой целиком: тогда машине
            # подходит любая ставка экспедитора. Такой груз спрашивается, своя ставка у вопроса — ноль.
            rate = max(0, minimum_rate(cost, margin) - self._leg_shift(carrier_id, plan))
            if rate > average * (1 + over_pct / 100):
                continue
            named = self._named.get((carrier_id, cargo_id))
            if named is not None and (named <= 0 or rate > named * (1 - step_pct / 100)):
                # С этой или почти такой же ставкой экспедитор уже знаком: новый вопрос ничего не меняет.
                # Ноль — о грузе уже спрашивали без своей ставки: ниже называть нечего.
                continue
            # Ожидаемый результат рейса по средней ATI на машино-день: деньги, поправка на ценность
            # города и время с подгоном. Город лучше нынешнего поднимает оценку, но не обязателен.
            expected = self._route_score(carrier_id, [(plan, average, float(cost))], since=free_at)
            found.append(
                ((*self._route_rank(carrier_id, expected), rate / average, partner.created_at, cargo_id), offer, rate)
            )
        found.sort(key=lambda item: item[0])
        now = self.world.engine.clock.now
        live = [binding for binding in truck.bindings if binding.end > now]
        last = max(live, key=lambda binding: binding.end).cargo_id if live else ""
        sent = 0
        for _key, offer, rate in found:
            if sent >= limit:
                break
            self._next_seq += 1
            round_id = f"next:{carrier_id}:{truck.truck_id}:{offer.cargo_id}:{self._next_seq}"
            if not self._send_next_ask(carrier_id, offer, round_id, start, after=last):
                # Диалог не открылся: занят лимит. Следующий поиск — после паузы.
                break
            if rate <= 0:
                # Своей ставки нет: машине подходит любая. Вопрос повторять незачем.
                self._named[(carrier_id, offer.cargo_id)] = 0
            self._pending[round_id] = _RoundInquiry(
                round_id=round_id,
                carrier_id=carrier_id,
                # Рейс, за которым встанет груз. У свободной машины его нет.
                new_cargo_id=last,
                new_rate=0.0,
                kind="carriage",
                customer=offer.forwarder_id,
                offer_id=None,
                memory_cargo_id=offer.cargo_id,
                memory_offer_id=offer.offer_id,
                memory_forwarder_id=offer.forwarder_id,
                truck_id=truck.truck_id,
                memory_first=False,
                seek_return=True,
                own_rate=rate,
            )
            sent += 1
        return sent

    def _name_own_rate(self, flow: _Initiative) -> None:
        """Блок «Назвать свою ставку»: ставка экспедитора порог не прошла — ТК называет свою.

        Только по вопросу из поиска продолжения и только один раз на вопрос. Экспедитор
        запоминает ставку как встречную этой ТК: приемлема — отвечает ею, и ТК предлагает сделку
        от того же входа схемы; выше потолка — сделки нет, ставка ждёт роста цены груза.
        """
        inquiry = flow.inquiry
        if inquiry is None or inquiry.own_rate <= 0 or not flow.valid:
            return
        if flow.rate + 1e-6 >= inquiry.own_rate:
            # Ставка экспедитора не ниже своей: сделку сорвала не цена, называть нечего.
            return
        cargo = self.world.cargos.get(inquiry.memory_cargo_id)
        offer = self.world.offers.get(inquiry.memory_offer_id)
        if offer is None or not self._cargo_free(cargo, self.world.deals):
            return
        if offer.state in {"sent"} | LIVE_STATES or not self.world._dialogs_allowed():
            return
        round_id = f"{inquiry.round_id}:own"
        truck = self.world.engine.trucks.get(inquiry.truck_id)
        start = "" if truck is None else self._free_city(truck)
        opened = self._return_dialogs.pop(inquiry.round_id, None)
        if not self._send_next_ask(
            inquiry.carrier_id, offer, round_id, start, after=inquiry.new_cargo_id, rate=inquiry.own_rate
        ):
            if opened is not None:
                self._return_dialogs[inquiry.round_id] = opened
            return
        if opened is not None:
            # Диалог открыт первым вопросом: закрывать его теперь будет ответ на этот.
            self._return_dialogs[round_id] = opened
        self._named[(inquiry.carrier_id, inquiry.memory_cargo_id)] = inquiry.own_rate
        self._pending[round_id] = replace(inquiry, round_id=round_id, own_rate=0)
        flow.changed = True

    def _send_next_ask(
        self,
        carrier_id: str,
        offer: Offer,
        round_id: str,
        start: str,
        *,
        after: str,
        rate: int | None = None,
    ) -> bool:
        """Вопрос ТК в диалог запомненного груза — в поиске продолжения для машины без рейса.

        Без ставки: «Груз … ещё в силе? Какая ставка?». Со ставкой:
        «Готов везти груз … за X ₽.» — цену только что назвали, второй раз «ещё в силе?» не спрашивается.
        Экспедитор запоминает ставку как встречную. Приемлемую называет в ответе. Ту же ставку,
        которую уже сказал ответом на ``next:`` или ``return:``, второй раз не пишет.
        """
        reopened = not self.world._conversation_open(offer.conversation_id)
        conversation_id = self._reopen(offer)
        if conversation_id is None:
            return False
        if reopened:
            self._return_dialogs[round_id] = conversation_id
        envelope: dict[str, Any] = {
            "run": self.world.engine.run_id,
            "type": "round_ask",
            "round_id": round_id,
            "offer_id": offer.offer_id,
            "cargo_id": offer.cargo_id,
            "seek": "next",
        }
        if start:
            envelope["from_city"] = start
        if after:
            envelope["with_cargo_id"] = after
        if rate is None:
            text = f"Груз {offer.cargo_id} ещё в силе? Какая ставка?"
        else:
            envelope["rate_rub"] = rate
            text = f"Готов везти груз {offer.cargo_id} за {_money(rate)} ₽."
        self.world._post_message(
            conversation_id=conversation_id,
            sender=carrier_id,
            recipient=offer.forwarder_id,
            text=render(text, envelope),
            envelope=envelope,
        )
        return True

    @staticmethod
    def _names_counter(algorithm: Algorithm, decline: Node, reason: str) -> bool:
        """Доходит ли решение за блоком «Отказ» до блока «Встречная „Готов от“».

        За отказом стоят только проверка причины и встречная. Пустой выход — диалог закрыт без неё.
        """
        low = reason == "low_rate"
        node = algorithm.follow(decline, "next")
        for _ in range(len(algorithm.nodes)):
            if node is None or node.type != "is_low_rate":
                break
            node = algorithm.follow(node, "yes" if low else "no")
        return low and node is not None and node.type == "counter"

    def _quote(self, flow: _Flow) -> bool:
        """«Готов от»: меньшая из прямой ставки и ставки круга. Назвать нечем — отказ по ситуации."""
        offer = flow.offer
        detail = self._named_rate_detail(offer.carrier_id, flow.cargo)
        if detail is None:
            self._decline(offer, self._auto_reason(flow))
            return True
        self._stamp_round(offer, detail)
        offer.counter_rate_rub = int(detail["rate_rub"])
        self._named[(offer.carrier_id, offer.cargo_id)] = int(detail["rate_rub"])
        offer.state = "quoted"
        self.world._offer_epoch += 1
        self._reply(offer, "quote", self._public_rate(detail))
        return True

    def _flow_ranked(self, flow: _Flow) -> list[TripPlan]:
        if flow.ranked is None:
            flow.ranked = self._ranked_plans(flow.offer.carrier_id, flow.cargo)
        return flow.ranked

    def _flow_unheld(self, flow: _Flow) -> list[TripPlan]:
        if flow.unheld is None:
            carrier_id = flow.offer.carrier_id
            flow.unheld = [plan for plan in self._flow_ranked(flow) if not self._blocks_own(carrier_id, plan)]
        return flow.unheld

    def _flow_detail(self, flow: _Flow) -> dict[str, Any] | None:
        if not flow.detail_known:
            flow.detail = self._named_rate_detail(flow.offer.carrier_id, flow.cargo)
            flow.detail_known = True
        return flow.detail

    def _flow_deal_plans(self, flow: _Flow) -> list[TripPlan]:
        """После предложения сделки: планы, где ставка всё ещё проходит. Машина из «Готов» — первой."""
        if flow.deal_plans is None:
            offer = flow.offer
            carrier_id = offer.carrier_id
            plans = [
                plan
                for plan in self._rate_plans(
                    carrier_id, flow.cargo, offer.rate_rub, self._flow_ranked(flow), negotiate=True
                )
                if not self._blocks_own(carrier_id, plan)
            ]
            plans.sort(key=lambda plan: plan.truck_id != offer.truck_id)
            flow.deal_plans = plans
        return flow.deal_plans

    def _flow_candidate(self, flow: _Flow) -> TripPlan | None:
        """Машина, с которой ТК отвечает: план круга, либо первая подходящая и ещё не названная."""
        if flow.candidate_known:
            return flow.candidate
        offer = flow.offer
        carrier_id = offer.carrier_id
        plan: TripPlan | None
        if flow.forced is not None:
            plan = flow.forced
        elif offer.round_cargo_id:
            leg = self._executable_round(offer)
            plan = None if leg is None else leg[0]
        elif flow.stage == DEAL:
            plans = self._flow_deal_plans(flow)
            plan = plans[0] if plans else None
        else:
            plan = self._decide(carrier_id, flow.cargo, offer.rate_rub, avoid=self._promised_trucks(carrier_id))[1]
        flow.candidate = plan
        flow.candidate_known = True
        return plan

    def _unchecked_plan(self, flow: _Flow) -> TripPlan | None:
        """«Подтвердить рейс» без проверки перед ним: круг закрывает второе плечо, прямой рейс берёт свободную машину."""
        offer = flow.offer
        if offer.round_cargo_id:
            return self._lock_complement(offer)
        plans = self._flow_deal_plans(flow)
        for plan in plans:
            if self._rival(offer, plan.truck_id, 0.0, patient=False) is None:
                return plan
        return plans[0] if plans else None

    def _auto_reason(self, flow: _Flow) -> str:
        """Причина отказа «по ситуации»: нет машины, не успеть, машина занята, иначе низкая ставка."""
        offer = flow.offer
        if flow.stage == ASK:
            # Ставки экспедитора ещё нет: причина — только машина. Есть чем везти — «низкая ставка» со встречной.
            return self._decide(offer.carrier_id, flow.cargo, 0.0)[0] or "low_rate"
        if offer.round_cargo_id:
            return "low_rate"
        if flow.stage == DEAL:
            # Кандидата из «Готов» уже забрала другая сделка — это «машина занята», даже если
            # на другой машине ставка просто не проходит порог (без окна погрузки так бывает чаще).
            if self._taken_since_ready(offer):
                return "truck_busy"
            if self._flow_unheld(flow):
                return "low_rate"
            return self._refusal(offer, flow.cargo)
        carrier_id = offer.carrier_id
        reason = self._decide(carrier_id, flow.cargo, offer.rate_rub, avoid=self._promised_trucks(carrier_id))[0]
        return reason or "low_rate"

    def _join_window(self, flow: _Flow, node: Node) -> bool:
        """Окно одно на ТК. Длину кидает блок, который его открыл; следующие опросы ждут в том же окне.

        False — до конца дня не осталось запаса схемы, ждать нечего: решение идёт дальше сразу.
        Уже открытое окно запас не укорачивает.
        """
        offer = flow.offer
        carrier_id = offer.carrier_id
        policy = self.world._company(carrier_id).policy
        low, high = node.param("min"), node.param("max")
        now = self.world.engine.clock.now
        board = self.world.boards.get(carrier_id)
        if board is None or board.until < now:
            minutes = collection_minutes(
                stream_rng(self.world.seed, f"collect:{carrier_id}:{offer.offer_id}").random(),
                policy.carrier_offer_window_min if low is None else float(cast(int, low)),
                policy.carrier_offer_window_max if high is None else float(cast(int, high)),
            )
            span = self._fit_wait_seconds(carrier_id, now, minutes * 60)
            if span <= 0:
                return False
            board = Board(until=self.world._later(now, span))
            self.world.boards[carrier_id] = board
            self.world._schedule(board.until, "collect", carrier_id)
        board.offer_ids.append(offer.offer_id)
        board.nodes[offer.offer_id] = node.node_id
        return True

    def _pause(self, flow: _Flow, node: Node) -> bool | None:
        """ТК молчит, пока по каждой подходящей машине жив диалог выгоднее, но не дольше срока блока.

        Срок ставится один раз. Когда он вышел, соперником остаётся только перевозка, которую
        ТК уже подтвердила: её бронь решится без нас. Ждать нечего — None: решение идёт дальше.
        """
        offer = flow.offer
        now = self.world.engine.clock.now
        if offer.stall_until is not None and now >= offer.stall_until:
            flow.patient = False
        if not self._rival_better(flow):
            self._stop_stall(offer)
            return None
        offer.stall_node = node.node_id
        if offer.stall_until is not None:
            return False
        policy = self.world._company(offer.carrier_id).policy
        limit = node.param("limit")
        minutes = policy.carrier_stall_max_min if limit is None else int(cast(int, limit))
        seconds = self._fit_wait_seconds(
            offer.carrier_id, now, float(self.world._deadline(minutes, policy.carrier_stall_floor_real_s))
        )
        if seconds <= 0:
            # Запаса на паузу нет: соперником остаётся только уже подтверждённая перевозка.
            flow.patient = False
            if not self._rival_better(flow):
                self._stop_stall(offer)
                return None
            offer.stall_until = now
            self.world.stalled.add(offer.offer_id)
            return False
        offer.stall_until = self.world._later(now, seconds)
        self.world.stalled.add(offer.offer_id)
        self.world._schedule(offer.stall_until, "stall", offer.offer_id)
        return True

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
        params = company.flow.params
        now = self.world.engine.clock.now
        since = idle_since(self.world.engine, truck)
        hours = self.world._elapsed(since, now) / 3600
        ordered = sorted(truck.bindings, key=lambda binding: (binding.end, binding.cargo_id))
        away = away_tail([binding.dest for binding in ordered], company.home_city)
        return carrier_margin(
            direction=direction_margin(
                cargo.origin,
                cargo.dest,
                company.home_city,
                home_margin=tuning.home_direction_margin,
                out_margin=params.out_direction_margin,
                pass_margin=params.pass_direction_margin,
            ),
            idle_hours=hours,
            away_trips=away,
            idle_discount=tuning.idle_margin_discount,
            chain_surcharge=tuning.chain_surcharge,
            idle_step_hours=params.idle_step_hours,
            idle_cap=params.idle_discount_cap,
            chain_cap=params.chain_surcharge_cap,
            margin_min=params.margin_min,
            margin_max=params.margin_max,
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
            # Ставка сравнивается с порогом вместе с поправкой на ценность города: рейс в город
            # хуже нынешнего должен стоить дороже, в город лучше — может стоить дешевле.
            if passes_margin(rate + self._leg_shift(carrier_id, plan), cost, margin):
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
        """Меньшее из ставки 1 и ставки 2. В конверт попадают только поля ставки."""
        detail = self._named_rate_detail(carrier_id, cargo)
        if detail is None:
            return None
        return self._public_rate(detail)

    def _public_rate(self, detail: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "rate_rub",
            "min_rate_rub",
            "truck_id",
            "loaded_cost_rub",
            "empty_km",
            "empty_cost_rub",
            "margin_pct",
            "margin_rub",
            "via_round",
        )
        public = {key: detail[key] for key in keys}
        for key in ("route_day_rub", "route_days", "route_empty_pct"):
            if key in detail:
                public[key] = detail[key]
        if detail.get("position_rub"):
            # Поправка за положение машины — оценка, не деньги: плюс — рейс ведёт в город лучше.
            # «Оценка» — сумма, по которой принято решение: ставка плюс поправка.
            public["position_rub"] = detail["position_rub"]
            public["decision_rub"] = int(detail["rate_rub"]) + int(detail["position_rub"])
        return public

    def _named_rate_detail(self, carrier_id: str, cargo: Cargo) -> dict[str, Any] | None:
        """Ставка 1 — прямая перевозка ближайшей машиной. Ставка 2 — круг.

        Ставка 2 берёт одно плечо: с самой большой прибылью на километр гружёного пробега.
        Чужое предложение входит только после ответа «в силе». Свой груз и уже взятый рейс — сразу.
        Экспедитору называется меньшая из двух. Шаг уступки снижает только ставку 1.
        """
        direct = self._direct_rate_detail(carrier_id, cargo)
        choice = self._best_round_choice(carrier_id, cargo, None if direct is None else int(direct["rate_rub"]))
        if choice is None or (direct is not None and int(choice["rate_rub"]) >= int(direct["rate_rub"])):
            return direct
        return choice

    def _direct_rate_detail(self, carrier_id: str, cargo: Cargo) -> dict[str, Any] | None:
        """Себестоимость с подачей ближайшей свободной машины плюс маржа этой машины."""
        loaded = self.world._cost(cargo, carrier_id)
        if loaded is None:
            return None
        plans = [plan for plan in self._ranked_plans(carrier_id, cargo) if not self._blocks_own(carrier_id, plan)]
        if not plans:
            return None
        plan = plans[0]
        empty = self.world._empty_cost(carrier_id, plan.deadhead_km)
        trip = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        if empty is None or trip is None:
            return None
        truck = self.world.engine.trucks[plan.truck_id]
        margin = self._negotiated_margin(carrier_id, cargo, truck)
        base = minimum_rate(trip, margin)
        # Поправка на ценность города: рейс в город лучше нынешнего ТК называет дешевле, в город
        # хуже — дороже. Ниже нуля ставка не опускается.
        shift = self._leg_shift(carrier_id, plan)
        rate = max(0, base - shift)
        return {
            "rate_rub": int(rate),
            "min_rate_rub": int(rate),
            "truck_id": plan.truck_id,
            "loaded_cost_rub": int(loaded),
            "empty_km": int(plan.deadhead_km),
            "empty_cost_rub": int(empty),
            "margin_pct": float(margin),
            # Маржа машины отдельно от поправки на город: в строке журнала это два слагаемых.
            "margin_rub": int(base) - int(trip),
            "position_rub": shift,
            "via_round": False,
            "direct_rate": int(rate),
            "partner_cargo_id": None,
            "partner_offer_id": None,
            "partner_first": False,
            "offer_plan": plan,
        }

    def _best_round_choice(self, carrier_id: str, cargo: Cargo, direct_rate: int | None) -> dict[str, Any] | None:
        """Плечо, с которым маршрут целиком даёт больше на машино-день, и ставка на этот груз, чтобы круг прошёл.

        Если груз встаёт вторым, ставка поднимает прибыль круга не меньше чем на прибавку ТК.
        """
        loaded = self.world._cost(cargo, carrier_id)
        if loaded is None:
            return None
        partners: list[tuple[Cargo, float, str | None]] = []
        seen: set[str] = set()
        for partner, rate in self._open_pair_rates(carrier_id, cargo):
            partners.append((partner, rate, None))
            seen.add(partner.cargo_id)
        for cargo_id in sorted(self.memory.get(carrier_id, {})):
            if cargo_id == cargo.cargo_id or cargo_id in seen or cargo_id in self.world.deals:
                continue
            remembered = self.memory[carrier_id][cargo_id]
            held = self._known_rate(carrier_id, remembered.offer_id)
            stored = self.world.cargos.get(cargo_id)
            if held is None or stored is None:
                continue
            partners.append((stored, held, remembered.offer_id))
            seen.add(cargo_id)
        best_key: tuple[object, ...] | None = None
        best: dict[str, Any] | None = None
        for partner, rate, offer_id in partners:
            for option in self._round_options(carrier_id, cargo, partner, rate, offer_id):
                key = option[0]
                if best_key is not None and key >= best_key:
                    continue
                best_key = key
                best = self._round_detail(carrier_id, cargo, loaded, direct_rate, option[1])
        for option in self._booked_round_options(carrier_id, cargo):
            key = option[0]
            if best_key is not None and key >= best_key:
                continue
            best_key = key
            best = self._round_detail(carrier_id, cargo, loaded, direct_rate, option[1])
        return best

    def _round_options(
        self,
        carrier_id: str,
        cargo: Cargo,
        partner: Cargo,
        partner_rate: float,
        partner_offer_id: str | None,
    ) -> list[tuple[tuple[object, ...], dict[str, Any]]]:
        """Оба порядка на свободных машинах. Ключ — оценка маршрута целиком, затем ниже ставка.

        Маршруты сравниваются при одной и той же ставке на этот груз — его гружёной себестоимости:
        больше результат на машино-день (деньги обоих плеч минус оба порожних подгона, плюс поправка
        на ценность конечного города), при близком результате — меньше доля порожнего пробега.
        Ставка — наименьшая, с которой маршрут проходит правила круга и норму на машино-день.
        """
        reference = float(self.world._cost(cargo, carrier_id) or 0)
        threshold, lift = self._pair_limits(carrier_id)
        found: list[tuple[tuple[object, ...], dict[str, Any]]] = []
        now = self.world.engine.clock.now
        for truck in self.world._company_trucks(carrier_id):
            if any(binding.end > now for binding in truck.bindings):
                continue
            for partner_first in (False, True):
                first_cargo = partner if partner_first else cargo
                second_cargo = cargo if partner_first else partner
                first = plan_trip(self.world.engine, truck, first_cargo)
                if first is None or self._blocks_pair(carrier_id, first, {cargo.cargo_id, partner.cargo_id}):
                    continue
                second = self._second_plan(truck, first, second_cargo)
                if second is None:
                    continue
                first_cost = self.world._trip_cost(first_cargo, carrier_id, first.deadhead_km)
                second_cost = self.world._trip_cost(second_cargo, carrier_id, second.deadhead_km)
                if first_cost is None or second_cost is None:
                    continue
                # Машино-дни маршрута: машина свободна сейчас, маршрут кончается выгрузкой второго плеча.
                days = max(0.0, (second.unload_end - now).total_seconds() / 86400)
                # Ставка каждого плеча входит в правила круга вместе с поправкой на ценность города.
                # Названная ставка — наименьшая по правилам минус поправка этого плеча, не ниже нуля.
                if partner_first:
                    offer_plan, offer_cost = second, float(second_cost)
                    partner_plan, partner_cost = first, float(first_cost)
                    offer_shift = self._leg_shift(carrier_id, offer_plan)
                    felt_partner = partner_rate + self._leg_shift(carrier_id, partner_plan)
                    rate2 = max(
                        0,
                        minimum_second_leg_rate(
                            felt_partner,
                            offer_cost,
                            partner_cost,
                            threshold_pct=threshold,
                            lift_pct=lift,
                        )
                        - offer_shift,
                    )
                    rate2 = self._with_day_floor(
                        carrier_id, truck, rate2, offer_cost, felt_partner - partner_cost, days, offer_shift
                    )
                    if not round_pair_allowed(
                        felt_partner,
                        float(rate2) + offer_shift,
                        partner_cost,
                        offer_cost,
                        threshold_pct=threshold,
                        lift_pct=lift,
                    ):
                        continue
                else:
                    offer_plan, offer_cost = first, float(first_cost)
                    partner_plan, partner_cost = second, float(second_cost)
                    offer_shift = self._leg_shift(carrier_id, offer_plan)
                    felt_partner = partner_rate + self._leg_shift(carrier_id, partner_plan)
                    if not leg_covers_cost(felt_partner, partner_cost):
                        continue
                    rate2 = max(
                        0,
                        minimum_combined_rate(felt_partner, offer_cost, partner_cost, threshold_pct=threshold)
                        - offer_shift,
                    )
                    rate2 = self._with_day_floor(
                        carrier_id, truck, rate2, offer_cost, felt_partner - partner_cost, days, offer_shift
                    )
                    if not round_pair_allowed(
                        float(rate2) + offer_shift,
                        felt_partner,
                        offer_cost,
                        partner_cost,
                        threshold_pct=threshold,
                        lift_pct=lift,
                    ):
                        continue
                if partner_plan.loaded_km <= 0:
                    continue
                rates = (partner_rate, float(rate2)) if partner_first else (float(rate2), partner_rate)
                score = self._route_score(
                    carrier_id,
                    [(first, rates[0], float(first_cost)), (second, rates[1], float(second_cost))],
                    since=now,
                )
                compared = replace(score, money_rub=score.money_rub - float(rate2) + reference)
                body = {
                    "rate2": int(rate2),
                    "offer_plan": offer_plan,
                    "offer_cost": offer_cost,
                    "partner_cargo_id": partner.cargo_id,
                    "partner_offer_id": partner_offer_id,
                    "partner_first": partner_first,
                    "partner_plan": partner_plan,
                    "partner_rate": partner_rate,
                    "route": score,
                }
                found.append(
                    (
                        (
                            *self._route_rank(carrier_id, compared),
                            int(rate2),
                            truck.truck_id,
                            partner.cargo_id,
                            partner_first,
                        ),
                        body,
                    )
                )
        return found

    def _booked_round_options(
        self, carrier_id: str, cargo: Cargo
    ) -> list[tuple[tuple[object, ...], dict[str, Any]]]:
        """Уже взятый рейс — исходящее плечо. Новый груз за ним поднимает прибыль круга на прибавку ТК.

        Ключ тот же, что у свободных машин: оценка маршрута при ставке на этот груз, равной его
        гружёной себестоимости, затем ниже ставка.
        """
        reference = float(self.world._cost(cargo, carrier_id) or 0)
        threshold, lift = self._pair_limits(carrier_id)
        now = self.world.engine.clock.now
        found: list[tuple[tuple[object, ...], dict[str, Any]]] = []
        for truck in self.world._company_trucks(carrier_id):
            live = [binding for binding in truck.bindings if binding.end > now]
            if not live:
                continue
            last = max(live, key=lambda binding: (binding.end, binding.cargo_id))
            if last.cargo_id == cargo.cargo_id:
                continue
            partner = self.world.cargos.get(last.cargo_id)
            deal = self.world.deals.get(last.cargo_id)
            stored = self.world.plans.get(last.cargo_id)
            if partner is None or deal is None or deal.carrier_rate_rub is None or stored is None:
                continue
            if deal.pair_cargo_id:
                # Рейс уже в круге: второй круг с ним не собирается.
                continue
            offer_plan = plan_trip(self.world.engine, truck, cargo)
            if offer_plan is None or self._blocks_own(carrier_id, offer_plan):
                continue
            partner_cost = self.world._trip_cost(partner, carrier_id, stored.deadhead_km)
            offer_cost = self.world._trip_cost(cargo, carrier_id, offer_plan.deadhead_km)
            if partner_cost is None or offer_cost is None or stored.loaded_km <= 0:
                continue
            partner_rate = float(deal.carrier_rate_rub)
            # Поправки на ценность города: взятый рейс в город хуже прежнего входит в круг дешевле,
            # новое плечо из этого города в город лучше — дороже, и поэтому может быть ниже своей
            # себестоимости. Названная ставка — наименьшая по правилам минус поправка этого плеча.
            felt_partner = partner_rate + self._shift(carrier_id, stored.origin_city, partner.dest)
            offer_shift = self._leg_shift(carrier_id, offer_plan)
            rate2 = max(
                0,
                minimum_second_leg_rate(
                    felt_partner,
                    float(offer_cost),
                    float(partner_cost),
                    threshold_pct=threshold,
                    lift_pct=lift,
                )
                - offer_shift,
            )
            # Маршрут — взятый рейс и новое плечо: от выезда на взятый рейс до конца выгрузки нового.
            days = max(0.0, (offer_plan.unload_end - stored.depart_at).total_seconds() / 86400)
            rate2 = self._with_day_floor(
                carrier_id, truck, rate2, float(offer_cost), felt_partner - float(partner_cost), days, offer_shift
            )
            if not round_pair_allowed(
                felt_partner,
                float(rate2) + offer_shift,
                float(partner_cost),
                float(offer_cost),
                threshold_pct=threshold,
                lift_pct=lift,
            ):
                continue
            score = self._route_score(
                carrier_id,
                [(stored, partner_rate, float(partner_cost)), (offer_plan, float(rate2), float(offer_cost))],
                since=stored.depart_at,
            )
            compared = replace(score, money_rub=score.money_rub - float(rate2) + reference)
            body = {
                "rate2": int(rate2),
                "offer_plan": offer_plan,
                "offer_cost": float(offer_cost),
                "partner_cargo_id": partner.cargo_id,
                "partner_offer_id": None,
                "partner_first": True,
                "partner_plan": stored,
                "partner_rate": partner_rate,
                "route": score,
            }
            found.append(
                (
                    (
                        *self._route_rank(carrier_id, compared),
                        int(rate2),
                        truck.truck_id,
                        partner.cargo_id,
                        True,
                    ),
                    body,
                )
            )
        return found

    def _round_detail(
        self,
        carrier_id: str,
        cargo: Cargo,
        loaded: int,
        direct_rate: int | None,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        offer_plan: TripPlan = body["offer_plan"]
        empty = self.world._empty_cost(carrier_id, offer_plan.deadhead_km)
        truck = self.world.engine.trucks[offer_plan.truck_id]
        margin = self._negotiated_margin(carrier_id, cargo, truck)
        rate2 = int(body["rate2"])
        offer_cost = int(body["offer_cost"])
        route: RouteScore = body["route"]
        return {
            "rate_rub": rate2,
            "min_rate_rub": rate2,
            "truck_id": offer_plan.truck_id,
            "loaded_cost_rub": int(loaded),
            "empty_km": int(offer_plan.deadhead_km),
            "empty_cost_rub": 0 if empty is None else int(empty),
            "margin_pct": float(margin),
            "margin_rub": rate2 - offer_cost,
            # У плеча круга поправка за положение тоже показывается отдельно от денег плеча.
            "position_rub": self._leg_shift(carrier_id, offer_plan),
            # Оценка всего маршрута при этой ставке: по ней круг принят.
            "route_day_rub": int(round(route.day_rub)),
            "route_days": round(route.days, 1),
            "route_empty_pct": round(100 * route.empty_share),
            "via_round": True,
            "direct_rate": direct_rate,
            "partner_cargo_id": body["partner_cargo_id"],
            "partner_offer_id": body["partner_offer_id"],
            "partner_first": bool(body["partner_first"]),
            "offer_plan": offer_plan,
        }

    def _settle_priced(self, offer: Offer) -> bool:
        """Пройти схему компании: запрос цены — от входа «Экспедитор запросил ставку», опрос со ставкой — от «Экспедитор назвал ставку»."""
        cargo = self.world.cargos.get(offer.cargo_id)
        if not self._cargo_free(cargo, self.world.deals):
            if offer.state == "sent":
                self._decline(offer, "no_truck")
                return True
            return False
        if not offer.ask_price:
            return self._begin(offer, cargo)
        if offer.state != "sent":
            return False
        return self._walk(_Flow(offer, cargo, ASK), "price_request")

    def _stamp_round(self, offer: Offer, detail: dict[str, Any]) -> None:
        """Запомнить второе плечо, только если названа ставка круга, а не прямая."""
        named = int(detail["rate_rub"])
        direct = detail["direct_rate"]
        partner = detail.get("partner_cargo_id")
        if detail.get("via_round") and (direct is None or named < direct) and isinstance(partner, str):
            offer.round_cargo_id = partner
            raw_offer = detail.get("partner_offer_id")
            offer.round_offer_id = raw_offer if isinstance(raw_offer, str) else None
            offer.round_partner_first = bool(detail.get("partner_first"))
            return
        offer.round_cargo_id = None
        offer.round_offer_id = None
        offer.round_partner_first = False

    def _defer_rate_polls(self, offer: Offer) -> bool:
        """Спросить одно чужое плечо — самое выгодное. Следующее только если это уже не в силе.

        Свой груз, уже взятый рейс, общий лот на доске этой ТК и подтверждённая ставка
        не опрашиваются. Память после запроса цены видимый лот чужим плечом не делает.
        Если лучшее оставшееся плечо уже известно, вопросов нет. По одному оцениваемому
        запросу одновременно в полёте один ``round_ask``, и сделок здесь нет.

        Запрос цены без ставки по грузу, которого ТК прямо не видит, тоже виден.
        Числом он не оценивается: ноль вместо ставки не подставляется. Если плечо
        с уже названной ставкой круг дешевле прямой не держит, по такому запросу
        один раз уходит тот же вопрос. Экспедитор называет в ответе свою ставку,
        и дальше плечо считается как названное.
        """
        if any(item.priced_offer_id == offer.offer_id for item in self._rate_polls.values()):
            return True
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None:
            return False
        direct = self._direct_rate_detail(offer.carrier_id, cargo)
        if direct is None:
            return False
        direct_rate = int(direct["rate_rub"])
        legs = self._ranked_rate_legs(offer.carrier_id, cargo, direct_rate)
        if not any(leg.beats_direct or leg.needs_rate for leg in legs):
            return False
        for index, leg in enumerate(legs):
            if leg.needs_rate:
                continue
            if leg.known:
                return False
            later = [other for other in legs[index + 1 :] if not other.needs_rate]
            if not leg.beats_direct and not any(other.beats_direct for other in later):
                break
            remembered = self.memory.get(offer.carrier_id, {}).get(leg.partner_cargo_id)
            if remembered is None or remembered.rate_rub is None:
                continue
            if self._send_rate_poll(offer, remembered):
                return True
        for leg in legs:
            if not leg.needs_rate:
                continue
            remembered = self.memory.get(offer.carrier_id, {}).get(leg.partner_cargo_id)
            if remembered is None or remembered.rate_rub is not None:
                continue
            if self._send_rate_poll(offer, remembered):
                return True
        return False

    def _pair_reaches(self, carrier_id: str, cargo: Cargo, partner: Cargo) -> bool:
        """Машина успевает свезти оба груза подряд. Деньги не считаются: ставки может ещё не быть."""
        now = self.world.engine.clock.now
        leg_ids = {cargo.cargo_id, partner.cargo_id}
        for truck in self.world._company_trucks(carrier_id):
            if any(binding.end > now for binding in truck.bindings):
                continue
            for partner_first in (False, True):
                first_cargo = partner if partner_first else cargo
                second_cargo = cargo if partner_first else partner
                first = plan_trip(self.world.engine, truck, first_cargo)
                if first is None or self._blocks_pair(carrier_id, first, leg_ids):
                    continue
                if self._second_plan(truck, first, second_cargo) is not None:
                    return True
        return False

    def _ranked_rate_legs(self, carrier_id: str, cargo: Cargo, direct_rate: int) -> list[_RateLeg]:
        """Плечи круга по убыванию выгоды. Один груз — один раз, в своём лучшем варианте.

        Неподтверждённое предложение входит по запомненной ставке. Известное плечо при том же
        ключе стоит раньше. Запрос без ставки по грузу, которого ТК прямо не видит, в прибыль
        не подставляется: его видно отдельно, пока по нему ещё не спрашивали. Свой груз и
        общий лот на доске из памяти в этот список не входят.
        """
        found: dict[str, _RateLeg] = {}

        def consider(
            options: list[tuple[tuple[object, ...], dict[str, Any]]],
            *,
            known: bool,
            cargo_id: str,
            offer_id: str | None,
        ) -> None:
            if not options:
                return
            key = min(option[0] for option in options)
            leg = _RateLeg(
                key=key,
                known=known,
                beats_direct=any(int(option[1]["rate2"]) < direct_rate for option in options),
                partner_cargo_id=cargo_id,
                partner_offer_id=offer_id,
            )
            current = found.get(cargo_id)
            if current is None or _rate_leg_rank(leg) < _rate_leg_rank(current):
                found[cargo_id] = leg

        for partner, rate in self._open_pair_rates(carrier_id, cargo):
            consider(
                self._round_options(carrier_id, cargo, partner, rate, None),
                known=True,
                cargo_id=partner.cargo_id,
                offer_id=None,
            )
        for cargo_id in sorted(self.memory.get(carrier_id, {})):
            if cargo_id == cargo.cargo_id or cargo_id in self.world.deals:
                continue
            remembered = self.memory[carrier_id][cargo_id]
            partner_offer = self.world.offers.get(remembered.offer_id)
            partner_cargo = self.world.cargos.get(cargo_id)
            if partner_offer is None or partner_cargo is None or partner_cargo.state not in {"new", "searching"}:
                continue
            if self._seen_directly(carrier_id, partner_cargo):
                # Свой груз и общий лот на доске. Ставка экспедитора не лучше начальной цены,
                # а цены нет — это не ноль. Память запроса такой груз чужим плечом не делает.
                continue
            held = self._known_rate(carrier_id, remembered.offer_id)
            if held is not None:
                consider(
                    self._round_options(carrier_id, cargo, partner_cargo, held, remembered.offer_id),
                    known=True,
                    cargo_id=cargo_id,
                    offer_id=remembered.offer_id,
                )
                continue
            record = self._rate_answers.get((carrier_id, remembered.offer_id))
            if remembered.rate_rub is None:
                # Ставки ещё нет, и груз ТК прямо не видит. Пока не спрашивали — плечо видно кругу.
                # Ответ без числа и отказ вопрос не повторяют и в расчёт не входят.
                # Ноль вместо ставки не пишется.
                if record is None and self._pair_reaches(carrier_id, cargo, partner_cargo):
                    found[cargo_id] = _RateLeg(
                        # Оценки маршрута ещё нет: плечо стоит после всех, у которых круг в плюсе.
                        # Поля ключа — тех же типов, что у плеча со ставкой.
                        key=(1, 0, 0, "", cargo_id, False),
                        known=False,
                        beats_direct=False,
                        partner_cargo_id=cargo_id,
                        partner_offer_id=remembered.offer_id,
                        needs_rate=True,
                    )
                continue
            if (
                record is not None
                and not record[0]
                and float(partner_offer.rate_rub) == float(remembered.rate_rub)
            ):
                continue
            consider(
                self._round_options(
                    carrier_id, cargo, partner_cargo, float(remembered.rate_rub), remembered.offer_id
                ),
                known=False,
                cargo_id=cargo_id,
                offer_id=remembered.offer_id,
            )
        booked: dict[str, list[tuple[tuple[object, ...], dict[str, Any]]]] = {}
        for option in self._booked_round_options(carrier_id, cargo):
            booked.setdefault(str(option[1]["partner_cargo_id"]), []).append(option)
        for cargo_id, options in booked.items():
            consider(options, known=True, cargo_id=cargo_id, offer_id=None)
        return sorted(found.values(), key=_rate_leg_rank)

    def _send_rate_poll(self, offer: Offer, remembered: RememberedOffer) -> bool:
        partner_offer = self.world.offers.get(remembered.offer_id)
        if partner_offer is None:
            return False
        round_id = f"rate:{offer.offer_id}:{remembered.cargo_id}"
        if round_id in self._rate_polls:
            return True
        conversation_id = self._reopen(partner_offer)
        if conversation_id is None:
            return False
        envelope = {
            "run": self.world.engine.run_id,
            "type": "round_ask",
            "round_id": round_id,
            "offer_id": partner_offer.offer_id,
            "cargo_id": partner_offer.cargo_id,
            "with_cargo_id": offer.cargo_id,
        }
        self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.carrier_id,
            recipient=partner_offer.forwarder_id,
            text=render(f"Груз {partner_offer.cargo_id} ещё в силе? Какая ставка?", envelope),
            envelope=envelope,
        )
        self._rate_polls[round_id] = _RatePoll(
            round_id=round_id,
            carrier_id=offer.carrier_id,
            priced_offer_id=offer.offer_id,
            partner_offer_id=partner_offer.offer_id,
            partner_cargo_id=remembered.cargo_id,
        )
        return True

    def _executable_round(self, offer: Offer) -> tuple[TripPlan, TripPlan, bool, float] | None:
        """План пары на текущий момент, если ставка этого груза всё ещё держит круг."""
        cargo = self.world.cargos.get(offer.cargo_id)
        partner = None if offer.round_cargo_id is None else self.world.cargos.get(offer.round_cargo_id)
        if cargo is None or partner is None:
            return None
        if partner.cargo_id in self.world.deals:
            deal = self.world.deals[partner.cargo_id]
            if deal.carrier_id != offer.carrier_id or deal.pair_cargo_id not in (None, cargo.cargo_id):
                return None
            truck_id = deal.truck_id
            truck = self.world.engine.trucks.get(truck_id)
            if truck is None or truck.company_id != offer.carrier_id:
                return None
            plan = plan_trip(self.world.engine, truck, cargo)
            if plan is None or not self._round_pair(offer.carrier_id, cargo, offer.rate_rub, truck, plan):
                return None
            return (plan, plan, True, 0.0)
        if partner.state not in {"new", "searching"}:
            return None
        partner_rate = self._complement_rate(offer, partner)
        if partner_rate is None:
            return None
        threshold, lift = self._pair_limits(offer.carrier_id)
        best_key: tuple[object, ...] | None = None
        best: tuple[TripPlan, TripPlan, bool, float] | None = None
        now = self.world.engine.clock.now
        for truck in self.world._company_trucks(offer.carrier_id):
            if any(binding.end > now for binding in truck.bindings):
                continue
            for partner_first in (offer.round_partner_first, not offer.round_partner_first):
                first_cargo = partner if partner_first else cargo
                second_cargo = cargo if partner_first else partner
                first = plan_trip(self.world.engine, truck, first_cargo)
                if first is None or self._blocks_pair(
                    offer.carrier_id, first, {cargo.cargo_id, partner.cargo_id}
                ):
                    continue
                second = self._second_plan(truck, first, second_cargo)
                if second is None:
                    continue
                first_cost = self.world._trip_cost(first_cargo, offer.carrier_id, first.deadhead_km)
                second_cost = self.world._trip_cost(second_cargo, offer.carrier_id, second.deadhead_km)
                if first_cost is None or second_cost is None:
                    continue
                first_shift = self._leg_shift(offer.carrier_id, first)
                second_shift = self._leg_shift(offer.carrier_id, second)
                if partner_first:
                    ok = round_pair_allowed(
                        partner_rate + first_shift,
                        offer.rate_rub + second_shift,
                        float(first_cost),
                        float(second_cost),
                        threshold_pct=threshold,
                        lift_pct=lift,
                    )
                    offer_plan, partner_plan = second, first
                else:
                    ok = round_pair_allowed(
                        offer.rate_rub + first_shift,
                        partner_rate + second_shift,
                        float(first_cost),
                        float(second_cost),
                        threshold_pct=threshold,
                        lift_pct=lift,
                    )
                    offer_plan, partner_plan = first, second
                if not ok:
                    continue
                rates = (partner_rate, offer.rate_rub) if partner_first else (offer.rate_rub, partner_rate)
                score = self._route_score(
                    offer.carrier_id,
                    [(first, rates[0], float(first_cost)), (second, rates[1], float(second_cost))],
                    since=now,
                )
                if not score.clears(self._day_min(offer.carrier_id, truck)):
                    # Правила круга выполнены, но маршрут не даёт нормы на машино-день.
                    continue
                # Лучший маршрут — больше на машино-день, в пределах допуска схемы — меньше порожнего.
                key = (
                    *self._route_rank(offer.carrier_id, score),
                    first.deadhead_km,
                    second.deadhead_km,
                    idle_since(self.world.engine, truck),
                    truck.truck_id,
                    partner_first != offer.round_partner_first,
                )
                if best_key is not None and key >= best_key:
                    continue
                best_key = key
                best = (offer_plan, partner_plan, partner_first, partner_rate)
        return best

    def _complement_rate(self, offer: Offer, partner: Cargo) -> float | None:
        if offer.round_offer_id:
            return self._known_rate(offer.carrier_id, offer.round_offer_id)
        return self._posted_rate(offer.carrier_id, partner)

    def _second_leg_lifts(self, offer: Offer) -> bool:
        """Второе плечо не хуже альтернатив: круг с ним не хуже, чем без него.

        Ставка второго плеча с поправкой покрывает его себестоимость. Поправка — разница ценности
        городов за вычетом ожидания груза, а ценность города, где машина осталась бы без этого
        плеча, уже учитывает другой груз оттуда, ожидание в очереди своих машин и порожний выезд.
        Прибавка больше нуля (настройка ТК, по умолчанию 0) — дополнительное ограничение: прибыль
        круга не меньше прибыли без плеча × (1 + прибавка / 100). Плана пары нет — плечо не берётся.
        Проверки не ставят бронь: её ставит только окончательное подтверждение.
        """
        leg = self._executable_round(offer)
        if leg is None:
            return False
        offer_plan, partner_plan, partner_first, partner_rate = leg
        if offer_plan is partner_plan:
            # Уже взятое плечо: ставка партнёра в кортеже не лежит, прибавку проверил план.
            return True
        cargo = self.world.cargos.get(offer.cargo_id)
        partner = None if offer.round_cargo_id is None else self.world.cargos.get(offer.round_cargo_id)
        if cargo is None or partner is None:
            return False
        offer_cost = self.world._trip_cost(cargo, offer.carrier_id, offer_plan.deadhead_km)
        partner_cost = self.world._trip_cost(partner, offer.carrier_id, partner_plan.deadhead_km)
        if offer_cost is None or partner_cost is None:
            return False
        _threshold, lift = self._pair_limits(offer.carrier_id)
        felt_offer = offer.rate_rub + self._leg_shift(offer.carrier_id, offer_plan)
        felt_partner = partner_rate + self._leg_shift(offer.carrier_id, partner_plan)
        if partner_first:
            return second_leg_lifts_profit(
                felt_partner, felt_offer, float(partner_cost), float(offer_cost), lift_pct=lift
            )
        return second_leg_lifts_profit(
            felt_offer, felt_partner, float(offer_cost), float(partner_cost), lift_pct=lift
        )

    def _lock_complement(self, offer: Offer) -> TripPlan | None:
        """Сначала сделка по второму плечу. Не вышла — эту перевозку не подтверждаем."""
        leg = self._executable_round(offer)
        if leg is None:
            return None
        offer_plan, partner_plan, partner_first, partner_rate = leg
        partner = self.world.cargos.get(offer.round_cargo_id or "")
        cargo = self.world.cargos.get(offer.cargo_id)
        if partner is None or cargo is None:
            return None
        if partner.cargo_id in self.world.deals:
            return offer_plan
        partner_offer = self.world.offers.get(offer.round_offer_id) if offer.round_offer_id else None
        if offer.round_offer_id and (
            partner_offer is None or partner_offer.state in {"released", "confirmed"}
        ):
            return None
        if partner_offer is not None:
            partner_offer.rate_rub = partner_rate
            self._voice_pair_leg(partner_offer, partner_plan)
            if self._proposal_count(partner_offer) == 0:
                return None
        offer_booking = Booking(
            offer_plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=offer.rate_rub,
            offer_id=offer.offer_id,
            pair_cargo_id=partner.cargo_id,
        )
        if partner_offer is not None:
            partner_booking = Booking(
                partner_plan,
                kind="carriage",
                customer=partner_offer.forwarder_id,
                rate=partner_rate,
                offer_id=partner_offer.offer_id,
                pair_cargo_id=cargo.cargo_id,
            )
        else:
            partner_booking = Booking(
                partner_plan,
                kind="own_fleet",
                customer=offer.carrier_id,
                rate=None,
                offer_id=None,
                pair_cargo_id=cargo.cargo_id,
            )
        bookings = [partner_booking, offer_booking] if partner_first else [offer_booking, partner_booking]
        if self.world._try_commit_many(bookings) is not None:
            return None
        if partner_offer is not None:
            self.world.forwarder.announce_closed(partner_offer, partner_plan)
        return offer_plan

    def _pair_limits(self, carrier_id: str) -> tuple[float, float]:
        """Порог общей маржи круга и дополнительная прибавка прибыли второго плеча, в процентах.

        Прибавка — настройка ТК, по умолчанию 0: второе плечо тогда проверяется только сравнением
        с альтернативами (его ставка с поправкой покрывает его себестоимость).
        """
        company = self.world._company(carrier_id)
        lift = company.second_leg_profit_lift_pct
        return company.tuning.round_trip_margin_pct, SECOND_LEG_PROFIT_LIFT_PCT if lift is None else float(lift)

    def _travel_pair_allowed(
        self,
        new_rate: float,
        new_cost: float,
        partner_rate: float,
        partner_cost: float,
        *,
        booked: bool,
        threshold: float,
        lift: float,
        new_shift: float = 0.0,
        partner_shift: float = 0.0,
    ) -> bool:
        """Порядок — ход машины. Уже взятый рейс исходящий, новый груз — обратный.

        Свободная машина сначала везёт новый груз: он может быть ниже себестоимости.
        Обратное плечо поднимает прибыль круга на ``lift`` процентов. ``new_shift`` и
        ``partner_shift`` — поправки плеч на ценность города: ставка каждого плеча входит
        в правила круга вместе со своей поправкой. Рейс в город хуже нынешнего от этого
        дешевеет для круга, рейс из такого города в город лучше — дорожает, и поэтому
        обратное плечо из тупика может быть ниже своей себестоимости.
        """
        if booked:
            return round_pair_allowed(
                partner_rate + partner_shift,
                new_rate + new_shift,
                partner_cost,
                new_cost,
                threshold_pct=threshold,
                lift_pct=lift,
            )
        return round_pair_allowed(
            new_rate + new_shift,
            partner_rate + partner_shift,
            new_cost,
            partner_cost,
            threshold_pct=threshold,
            lift_pct=lift,
        )

    def _margin_read(self, carrier_id: str, key: tuple[object, ...]) -> bool | None:
        """Запомненный ответ проверки маржи. None — считать заново.

        Память живёт, пока сценарий и таблица ценности этой ТК те же. Часы сами по себе
        ответ не меняют: город, где машина свободна, уже входит в ключ.
        """
        table, _values = self.world._position_table(carrier_id)
        scenario = self.world.engine.scenario
        held = self._margin_held.get(carrier_id)
        if held is None or held[0] is not scenario or held[1] is not table:
            self._margin_held[carrier_id] = (scenario, table)
            self._margin_cache[carrier_id] = {}
            return None
        cache = self._margin_cache[carrier_id]
        if key not in cache:
            return None
        return cache[key]

    def _margin_write(self, carrier_id: str, key: tuple[object, ...], value: bool) -> None:
        self._margin_cache[carrier_id][key] = value

    def _either_order_allowed(
        self,
        carrier_id: str,
        new_cargo: Cargo,
        new_rate: float,
        new_cost: float,
        partner: Cargo,
        partner_rate: float,
        partner_cost: float,
        *,
        threshold: float,
    ) -> bool:
        """Грубый отсев до плана: какое плечо первое, ещё неизвестно.

        Порожний подгон только увеличивает себестоимость. Общая маржа и покрытие
        себестоимости обратного от этого только хуже: если ни один порядок не
        проходит без подгона, с ним тоже не пройдёт.

        Прибавка прибыли здесь не проверяется. Подгон первого плеча уменьшает его
        прибыль и может сделать прибавку выполнимой, хотя на одном гружёном пробеге
        она не сходилась. Её считают уже по полной себестоимости.

        Поправка второго плеча на ценность города от машины не зависит: это путь между
        городами выгрузки двух грузов. Поправка первого зависит от того, где машина стоит;
        здесь берётся наибольшая среди машин ТК, чтобы не отсечь пару, которая с ней проходит.
        Поправка на скопление машин до плана неизвестна: у каждого плеча берётся наибольшая
        возможная прибавка за выезд из города, где оно начинается.

        Повтор с тем же набором городов стоянки, концами грузов, ставками и порогом
        отдаёт тот же ответ. ``_margin_memo = False`` считает заново.
        """
        key: tuple[object, ...] | None = None
        if self._margin_memo:
            cities = tuple(
                sorted({self._free_city(truck) for truck in self.world._company_trucks(carrier_id)})
            )
            key = (
                "either",
                cities,
                new_cargo.dest,
                partner.dest,
                new_rate,
                new_cost,
                partner_rate,
                partner_cost,
                threshold,
            )
            cached = self._margin_read(carrier_id, key)
            if cached is not None:
                return cached
        allowed = self._travel_pair_allowed(
            new_rate,
            new_cost,
            partner_rate,
            partner_cost,
            booked=False,
            threshold=threshold,
            lift=0,
            new_shift=self._best_start_shift(carrier_id, new_cargo.dest),
            partner_shift=self._shift(carrier_id, new_cargo.dest, partner.dest)
            + self._wait_gain_limit(carrier_id, new_cargo.dest),
        ) or self._travel_pair_allowed(
            partner_rate,
            partner_cost,
            new_rate,
            new_cost,
            booked=False,
            threshold=threshold,
            lift=0,
            new_shift=self._best_start_shift(carrier_id, partner.dest),
            partner_shift=self._shift(carrier_id, partner.dest, new_cargo.dest)
            + self._wait_gain_limit(carrier_id, partner.dest),
        )
        if key is not None:
            self._margin_write(carrier_id, key, allowed)
        return allowed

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
        убыточным следующим плечом не дополняется, и без прибавки прибыли круга тоже.
        Сначала деньги, потом план: неуспевающий по марже партнёр не требует расчёта рейса.
        """
        cost = self.world._trip_cost(cargo, carrier_id, plan.deadhead_km)
        if cost is None:
            return False
        return any(True for _pair in self._passing_pairs(carrier_id, cargo, rate, truck, plan, float(cost)))

    def _passing_pairs(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        truck: TruckRuntime,
        plan: TripPlan,
        cost: float,
    ) -> Iterator[tuple[Cargo, RouteScore]]:
        """Пары этого рейса с другим рейсом той же машины, которые ТК берёт: (партнёр, оценка маршрута).

        Пара проходит правила круга (ставки плеч — с поправкой на ценность города), второе плечо
        успевает к погрузке, и весь маршрут даёт не меньше нормы на машино-день. Маршрут со взятым
        рейсом считается от выезда на него, маршрут свободной машины — от момента, когда она свободна.
        """
        threshold, lift = self._pair_limits(carrier_id)
        new_shift = self._leg_shift(carrier_id, plan)
        floor = self._day_min(carrier_id, truck)
        for partner_rate, partner_cost, partner, booked, partner_shift in self._partner_quotes(carrier_id, cargo, plan):
            # У ещё не взятого партнёра поправка на скопление машин известна только с его планом.
            # До плана — наибольшая возможная и без прибавки прибыли: так отсев не теряет пару.
            gain = 0 if booked else self._wait_gain_limit(carrier_id, plan.dest_city)
            if not self._travel_pair_allowed(
                rate,
                cost,
                partner_rate,
                partner_cost,
                booked=booked,
                threshold=threshold,
                lift=0 if gain else lift,
                new_shift=new_shift,
                partner_shift=partner_shift + gain,
            ):
                continue
            if booked:
                stored = self.world.plans.get(partner.cargo_id)
                legs = [(plan, rate, cost)] if stored is None else [(stored, partner_rate, partner_cost), (plan, rate, cost)]
                since = plan.depart_at if stored is None else stored.depart_at
            else:
                second = self._second_plan(truck, plan, partner)
                if second is None:
                    continue
                if gain and not self._travel_pair_allowed(
                    rate,
                    cost,
                    partner_rate,
                    partner_cost,
                    booked=False,
                    threshold=threshold,
                    lift=lift,
                    new_shift=new_shift,
                    partner_shift=self._leg_shift(carrier_id, second),
                ):
                    continue
                legs = [(plan, rate, cost), (second, partner_rate, partner_cost)]
                since = self._free_at(truck)
            score = self._route_score(carrier_id, legs, since=since)
            if score.clears(floor):
                yield partner, score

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
        if passes_margin(rate + self._leg_shift(carrier_id, plan), cost, margin):
            return None
        for partner, _score in self._passing_pairs(carrier_id, cargo, rate, truck, plan, float(cost)):
            return partner.cargo_id
        return None

    def _partner_quotes(
        self, carrier_id: str, cargo: Cargo, plan: TripPlan
    ) -> list[tuple[float, float, Cargo, bool, int]]:
        """Пары (ставка, себестоимость, груз, уже взят, поправка) рейса сразу перед планом или сразу после.

        Поправка — поправка плеча партнёра на ценность города: у взятого рейса от города, где
        машина стояла перед ним, до его выгрузки; у ещё не взятого — от выгрузки плана до его выгрузки.

        Четвёртый элемент True — уже взятый незавершённый рейс: окно проверил планировщик, ещё раз его
        не считаем. Для свободной машины груз ещё не взят, и успевание на погрузку проверяет вызывающий.
        Завершённый рейс в пару не входит, рейс из уже собранного круга — тоже: груз входит только
        в один круг. В себестоимость партнёра входит его порожний подгон.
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
            if deal.pair_cargo_id:
                # Рейс уже в круге: второй круг с ним не собирается.
                return []
            stored = self.world.plans.get(last.cargo_id)
            deadhead = 0 if stored is None else stored.deadhead_km
            other_cost = self.world._trip_cost(other, carrier_id, deadhead)
            if other_cost is None:
                return []
            start = last.origin if stored is None else stored.origin_city
            return [
                (float(deal.carrier_rate_rub), float(other_cost), other, True, self._shift(carrier_id, start, other.dest))
            ]
        quotes: list[tuple[float, float, Cargo, bool, int]] = []
        for partner, partner_rate in self._open_pair_rates(carrier_id, cargo):
            deadhead = self.world._empty_km(plan.dest_city, partner.origin)
            partner_cost = self.world._trip_cost(partner, carrier_id, deadhead)
            if partner_cost is None:
                continue
            quotes.append(
                (partner_rate, float(partner_cost), partner, False, self._shift(carrier_id, plan.dest_city, partner.dest))
            )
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

    def _seen_directly(self, carrier_id: str, cargo: Cargo) -> bool:
        """Свой груз или общий лот на доске этой ТК.

        Экспедитора по нему не спрашивают: ни «какая ставка?», ни «ещё в силе?».
        Его ставка не лучше начальной цены груза. Цены нет — это не ноль.
        """
        if carrier_id not in cargo.visibility:
            return False
        return cargo.shared or cargo.owner_company_id == carrier_id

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
            rate_rub=self._named_by_forwarder(offer),
            conversation_id=offer.conversation_id,
            epoch=epoch,
        )

    @staticmethod
    def _named_by_forwarder(offer: Offer) -> float | None:
        """Ставка экспедитора по запросу. У запроса цены её нет, пока экспедитор не назвал её в ответе."""
        if offer.ask_price and not offer.rate_rub:
            return None
        return float(offer.rate_rub)

    def _note_named_rate(self, carrier_id: str, offer_id: str) -> None:
        """Экспедитор назвал в ответе ставку, которой в памяти нет: плечо запоминается с ней.

        Это запрос цены или снятый запрос, по которому названа ставка на этот момент.
        Память пишется заново, как при новом предложении: свой груз и общий лот, которые
        это плечо уже просмотрели, увидят его снова. Память уже про другой запрос этого
        груза или сумма в ней та же — ничего не меняется.
        """
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.carrier_id != carrier_id or self._named_by_forwarder(offer) is None:
            return
        remembered = self.memory.get(carrier_id, {}).get(offer.cargo_id)
        if remembered is None or remembered.offer_id != offer_id:
            return
        if remembered.rate_rub == self._named_by_forwarder(offer):
            return
        self._remember(offer)

    def _pair_waiting(self, carrier_id: str, cargo_id: str) -> bool:
        if self._cargo_on_refresh_hold(carrier_id, cargo_id):
            return True
        return any(item.carrier_id == carrier_id and item.new_cargo_id == cargo_id for item in self._pending.values())

    def _remembered_ask_open(self, carrier_id: str, memory_cargo_id: str) -> bool:
        """По этому запомненному грузу у этой ТК уже висит вопрос без ответа.

        Ключ — груз, о котором спрашивают, а не новое плечо: иначе один проход
        шлёт одинаковый ``round_ask`` на каждое подходящее плечо.
        """
        self._drop_dead_refreshes(carrier_id)
        if any(
            item.carrier_id == carrier_id and item.memory_cargo_id == memory_cargo_id for item in self._pending.values()
        ):
            return True
        for item_carrier, offer_id in self._refresh.values():
            if item_carrier != carrier_id:
                continue
            offer = self.world.offers.get(offer_id)
            if offer is not None and offer.cargo_id == memory_cargo_id:
                return True
        return False

    def _question_open(self, carrier_id: str) -> bool:
        """По этой ТК ещё нет ответа: отложенные предложения ждут и его, и повторный опрос перед сделкой."""
        self._drop_dead_refreshes(carrier_id)
        if any(item.carrier_id == carrier_id for item in self._pending.values()):
            return True
        return any(item_carrier == carrier_id for item_carrier, _offer_id in self._refresh.values())

    def _hold_for_refresh(self, carrier_id: str, offer_id: str, cargo_id: str) -> None:
        key = (carrier_id, offer_id)
        # Лимит диалогов мог не дать отправить запрос: тогда ждать нечего, следующий ход попробует снова.
        if key in self._refresh.values():
            self._refresh_hold.setdefault(key, set()).add(cargo_id)

    def _cargo_on_refresh_hold(self, carrier_id: str, cargo_id: str) -> bool:
        return any(
            item_carrier == carrier_id and cargo_id in cargos
            for (item_carrier, _offer_id), cargos in self._refresh_hold.items()
        )

    def _refresh_alive(self, carrier_id: str, offer_id: str) -> bool:
        """Ответ ещё может прийти. Закрытый диалог и ушедший груз ожидание не держат."""
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.carrier_id != carrier_id:
            return False
        cargo = self.world.cargos.get(offer.cargo_id)
        if not self._cargo_free(cargo, self.world.deals):
            return False
        return bool(offer.conversation_id) and self.world._conversation_open(offer.conversation_id)

    def _drop_dead_refreshes(self, carrier_id: str | None = None) -> None:
        """Снять повторный опрос, на который ответа уже не будет.

        Иначе ожидание остаётся навсегда и держит отложенные предложения всей ТК.
        """
        dead = [
            round_id
            for round_id, (item_carrier, offer_id) in self._refresh.items()
            if (carrier_id is None or item_carrier == carrier_id) and not self._refresh_alive(item_carrier, offer_id)
        ]
        for round_id in dead:
            item_carrier, offer_id = self._refresh.pop(round_id)
            self._refresh_hold.pop((item_carrier, offer_id), None)

    def _defer_offer(self, offer_id: str | None) -> None:
        if offer_id is None or offer_id in self._waiting_offers:
            return
        self._waiting_offers.append(offer_id)

    def _release_waiting_offers(self, carrier_id: str) -> bool:
        """Вопрос закрыт: отложенные предложения берут тот же ответ или идут одним рейсом."""
        mine: list[Offer] = []
        rest: list[str] = []
        for offer_id in self._waiting_offers:
            offer = self.world.offers.get(offer_id)
            if offer is None or offer.state != "sent":
                continue
            if offer.carrier_id == carrier_id:
                mine.append(offer)
            else:
                rest.append(offer_id)
        self._waiting_offers = rest
        changed = False
        for offer in mine:
            cargo = self.world.cargos.get(offer.cargo_id)
            if not self._cargo_free(cargo, self.world.deals):
                # Вопрос, из-за которого предложение ждало, уже закрыт. Ответа на ставку нет.
                self._decline(offer, "no_truck")
                changed = True
                continue
            if self._ask_memory_pair(
                carrier_id,
                cargo,
                offer.rate_rub,
                kind="carriage",
                customer=offer.forwarder_id,
                offer_id=offer.offer_id,
            ):
                changed = True
                continue
            changed |= self._finish_single(offer)
        return changed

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
            scenario.load_unload_hours,
            now.date(),
            fleet,
        )
        if self._pair_context.get(carrier_id) == context:
            return
        self._pair_context[carrier_id] = context
        self._pair_scanned = {key: value for key, value in self._pair_scanned.items() if key[0] != carrier_id}
        self._solo_only = {key for key in self._solo_only if key[0] != carrier_id}

    # --- Схема компании: диалог, который начинает ТК ---

    def _initiative_entry(self, carrier_id: str, entry: str) -> tuple[Algorithm, Node | None]:
        """Вход диалога от ТК в схеме компании. Входа в ней нет — цепочка берётся из встроенной схемы."""
        algorithm = self.world._company(carrier_id).flow
        node = algorithm.entry(entry)
        if node is None:
            algorithm = DEFAULT_ALGORITHM
            node = algorithm.entry(entry)
        return algorithm, node

    def _own_initiative(self, carrier_id: str, cargo: Cargo) -> tuple[bool, bool]:
        """Свой груз или общий лот: схема компании от входа «У ТК свой груз или общий лот».

        Первое — изменился ли мир: круг закрыт или вопрос экспедитору ушёл. Второе — груз идёт
        дальше без круга: своей машиной либо заявкой на общий лот.
        """
        flow = _Initiative(carrier_id, OWN, cargo=cargo)
        algorithm, node = self._initiative_entry(carrier_id, "own_cargo")
        if not self._walk_initiative(flow, algorithm, node):
            # Оборванная цепочка: груз не должен зависнуть — он едет своей машиной.
            # Исключение — ждём свежую ставку круга: своим рейсом он пока не уезжает.
            if not self._cargo_on_refresh_hold(carrier_id, cargo.cargo_id):
                flow.carry = True
        return flow.changed, flow.carry

    def _walk_initiative(self, flow: _Initiative, algorithm: Algorithm, node: Node | None) -> bool:
        """Идти по связям до блока-исхода. False — цепочка оборвалась, исхода нет."""
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or flow.stage not in node.stages:
                return False
            kind = node.type
            if node.block.opens is not None:
                node = algorithm.follow(node, "next")
            elif node.block.group == "check":
                node = algorithm.follow(node, "yes" if self._initiative_check(flow, kind) else "no")
            elif kind == "propose_known":
                self._propose_confirmed_solos(
                    flow.carrier_id, except_cargo=None if flow.cargo is None else flow.cargo.cargo_id
                )
                node = algorithm.follow(node, "next")
            elif kind == "seek_return":
                if flow.cargo is not None:
                    self._want_return(flow.carrier_id, flow.cargo)
                node = algorithm.follow(node, "next")
            else:
                if kind == "own_trip":
                    cargo = flow.cargo
                    if cargo is None or not self._cargo_on_refresh_hold(flow.carrier_id, cargo.cargo_id):
                        flow.carry = True
                elif kind == "refresh_rate" and flow.inquiry is not None:
                    # «Нет» у свежести. Свежий опрос этот блок не предлагает: сделку ставит propose_solo.
                    if not self._rate_is_fresh(flow.carrier_id, flow.inquiry.memory_offer_id):
                        self._propose_confirmed_solo(
                            flow.carrier_id, flow.inquiry.memory_offer_id, flow.rate, allow_released=True
                        )
                elif kind == "propose_solo":
                    if flow.valid and flow.status != "voiced" and flow.inquiry is not None:
                        # Реплики сделки по кругу уже ушли — второй раз в тот же диалог ТК не предлагает.
                        self._propose_confirmed_solo(
                            flow.carrier_id, flow.inquiry.memory_offer_id, flow.rate, allow_released=True
                        )
                    # Сделка не вышла — решение идёт дальше: в поиске продолжения ТК называет свою ставку.
                    node = algorithm.follow(node, "next")
                    if node is not None:
                        continue
                elif kind == "name_rate":
                    self._name_own_rate(flow)
                return True
        return False

    def _initiative_check(self, flow: _Initiative, kind: str) -> bool:
        carrier_id = flow.carrier_id
        if kind in {"close_known_pair", "ask_leg"}:
            cargo = cast(Cargo, flow.cargo)
            rate = None if cargo.price_rub is None else float(cargo.price_rub)
            step = self._close_known_pair if kind == "close_known_pair" else self._ask_leg
            done = step(carrier_id, cargo, rate, kind="own_fleet", customer=carrier_id, offer_id=None)
            flow.changed |= done
            return done
        if kind == "exit_pays":
            return self._exit_pays(carrier_id, cast(Cargo, flow.cargo))
        inquiry = cast(_RoundInquiry, flow.inquiry)
        if kind == "leg_valid":
            return flow.valid
        if kind == "rate_fresh":
            if flow.inquiry is None:
                return False
            return self._rate_is_fresh(inquiry.carrier_id, inquiry.memory_offer_id)
        if kind == "close_pair":
            if not flow.valid:
                return False
            flow.status = self._close_answered_pair(inquiry, flow.rate)
            return flow.status == "closed"
        raise ValueError(f"unknown check block: {kind}")

    def _close_same_tick_by_scheme(self, offer: Offer, cargo: Cargo) -> bool:
        """Пройти проверки от входа «Экспедитор назвал ставку» до «Закрыть пару сразу».

        Идут все проверки, которые схема поставила перед этим блоком, а не только
        «Готов от». Ожидание, отказ и прочие ответы остаются полному проходу: до них
        опрос чужого плеча ещё может уйти. Блок снят — этот короткий путь не срабатывает.
        """
        algorithm = self.world._company(offer.carrier_id).flow
        node = algorithm.entry("start")
        if node is None:
            algorithm = DEFAULT_ALGORITHM
            node = algorithm.entry("start")
        flow = _Flow(offer, cargo, ARRIVAL)
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or ARRIVAL not in node.stages:
                return False
            if node.block.opens is not None:
                node = algorithm.follow(node, "next")
                continue
            if node.block.group == "check":
                node = algorithm.follow(node, "yes" if self._check(flow, node) else "no")
                continue
            if node.type == "close_same_tick":
                return self._finish(flow, algorithm, node)
            return False
        return False

    def _same_tick_inquiry(self, offer: Offer) -> _RoundInquiry | None:
        """Плечо, с которым только что пришедшая ставка уже закрывает круг в этом проходе.

        Общий лот до победы в розыгрыше не входит в названный минимум. Здесь он учитывается
        только как плечо, которое ``_own_and_shared`` закрыл бы в этом же ``_settle``.
        Ставка не ниже «Готов от», «нет машины» и «не успеть» сюда не попадают.
        """
        if offer.ask_price or offer.state != "sent":
            return None
        if offer.offer_id in self._same_tick_cache:
            return self._same_tick_cache[offer.offer_id]
        cargo = self.world.cargos.get(offer.cargo_id)
        inquiry: _RoundInquiry | None = None
        if cargo is not None:
            carrier_id = offer.carrier_id
            detail = self._named_rate_detail(carrier_id, cargo)
            if detail is None or offer.rate_rub + 1e-6 < float(detail["rate_rub"]):
                if self._decide(carrier_id, cargo, offer.rate_rub)[0] == "low_rate":
                    inquiry = self._same_tick_complement(offer)
        self._same_tick_cache[offer.offer_id] = inquiry
        return inquiry

    def _same_tick_complement(self, offer: Offer) -> _RoundInquiry | None:
        """Плечо, которое этот проход закрыл бы с только что запомненным предложением.

        Порядок как у ``_own_and_shared``: сначала свой груз, затем общий лот.
        Чужое уже подтверждённое плечо этот груз не отнимает.
        """
        carrier_id = offer.carrier_id
        if not self._answer_scheme_closes(carrier_id):
            return None
        own: list[Cargo] = []
        shared: list[Cargo] = []
        for cargo in self.world._visible(carrier_id):
            if cargo.cargo_id == offer.cargo_id or cargo.cargo_id in self.world.deals:
                continue
            if cargo.state not in {"new", "searching"}:
                continue
            if not cargo.shared and cargo.owner_company_id == carrier_id:
                own.append(cargo)
            elif cargo.shared:
                shared.append(cargo)
        for cargo in (*own, *shared):
            if self._pair_waiting(carrier_id, cargo.cargo_id):
                continue
            inquiry = self._same_tick_own_flow(offer, cargo)
            if inquiry is not None:
                return inquiry
        return None

    def _same_tick_own_flow(self, offer: Offer, cargo: Cargo) -> _RoundInquiry | None:
        """Схема своего груза доходит до «ещё в силе?», а не увозит груз без круга.

        Блок «круг по подтверждённой ставке» исполняется как в обычном проходе: если он
        закрыл другую пару, до вопроса эта схема не доходит.
        """
        carrier_id = offer.carrier_id
        algorithm, node = self._initiative_entry(carrier_id, "own_cargo")
        price = None if cargo.price_rub is None else float(cargo.price_rub)
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or OWN not in node.stages:
                break
            kind = node.type
            if node.block.opens is not None:
                node = algorithm.follow(node, "next")
                continue
            if kind == "close_known_pair":
                closed = self._close_known_pair(
                    carrier_id,
                    cargo,
                    price,
                    kind="own_fleet",
                    customer=carrier_id,
                    offer_id=None,
                )
                node = algorithm.follow(node, "yes" if closed else "no")
                continue
            if kind == "propose_known":
                self._propose_confirmed_solos(carrier_id, except_cargo=cargo.cargo_id)
                node = algorithm.follow(node, "next")
                continue
            if kind == "ask_leg":
                inquiry = self._best_memory_pair(
                    carrier_id, cargo, price, kind="own_fleet", customer=carrier_id, offer_id=None
                )
                if inquiry is not None:
                    return inquiry if inquiry.memory_offer_id == offer.offer_id else None
                node = algorithm.follow(node, "no")
                continue
            if kind == "exit_pays":
                node = algorithm.follow(node, "yes" if self._exit_pays(carrier_id, cargo) else "no")
                continue
            if kind == "seek_return":
                self._want_return(carrier_id, cargo)
                node = algorithm.follow(node, "next")
                continue
            if kind != "own_trip":
                return None
            break
        # Более ранний свой груз доходит до одиночного рейса раньше следующего
        # кандидата в круг. Общие лоты разыгрываются позже, после заявок всех ТК.
        # Устаревшая ставка круга уже запрошена заново: этот короткий проход груз не увозит.
        if (
            not cargo.shared
            and cargo.cargo_id not in self.world.deals
            and not self._cargo_on_refresh_hold(carrier_id, cargo.cargo_id)
        ):
            plan = self.world._best_plan(carrier_id, cargo, external=False)
            if plan is not None:
                self.book_plan(
                    plan, kind="own_fleet", customer=carrier_id, rate=None, offer_id=None, negotiate=False
                )
        return None

    def _answer_scheme_closes(self, carrier_id: str) -> bool:
        """Ответ «в силе» по схеме компании закрывает круг, а не откладывает его."""
        algorithm, node = self._initiative_entry(carrier_id, "leg_answer")
        for _ in range(len(algorithm.nodes) + 1):
            if node is None or ANSWER not in node.stages:
                return False
            kind = node.type
            if node.block.opens is not None:
                node = algorithm.follow(node, "next")
                continue
            if kind == "leg_valid":
                node = algorithm.follow(node, "yes")
                continue
            return kind == "close_pair"
        return False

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
        """Пара по памяти. True — плечо в круге: вопрос ушёл, пара закрыта или ждёт уже заданный вопрос.

        Те же шаги, что во встроенной цепочке «У ТК свой груз или общий лот», но для предложения
        экспедитора, которое ждало чужой вопрос: его схема не ведёт.
        """
        if self._close_known_pair(carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id):
            return True
        if self._cargo_on_refresh_hold(carrier_id, cargo.cargo_id):
            # Ставка запрошена заново. Предложение ждёт ответ и одним рейсом не уходит.
            self._defer_offer(offer_id)
            return True
        self._propose_confirmed_solos(carrier_id, except_cargo=cargo.cargo_id)
        return self._ask_leg(carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id)

    def _close_known_pair(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float | None,
        *,
        kind: str,
        customer: str,
        offer_id: str | None,
    ) -> bool:
        """Свежая подтверждённая ставка повторно не спрашивается: пара закрывается сразу.

        Опрос старше порога — ставка запрашивается заново, круг в этом решении не закрывается.
        """
        confirmed = self._best_memory_pair(
            carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id, confirmed_only=True,
        )
        if confirmed is None:
            return False
        stored = self._held_rate(confirmed.carrier_id, confirmed.memory_offer_id)
        if stored is None:
            return False
        status = self._close_answered_pair(confirmed, stored)
        if status == "stale":
            # Пара собралась, но цифра старая. Груз ждёт ответ и своим рейсом не уезжает.
            self._hold_for_refresh(carrier_id, confirmed.memory_offer_id, confirmed.new_cargo_id)
            return False
        return status in {"closed", "voiced"}

    def _ask_leg(
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float | None,
        *,
        kind: str,
        customer: str,
        offer_id: str | None,
    ) -> bool:
        """Вопрос «ещё в силе?» по лучшей паре из памяти. True — вопрос ушёл или ждёт уже заданный.

        По одному запомненному грузу у этой ТК один вопрос. Пока ответ не пришёл,
        следующее плечо тот же груз не переспрашивает.
        """
        inquiry = self._best_memory_pair(carrier_id, cargo, rate, kind=kind, customer=customer, offer_id=offer_id)
        if inquiry is None:
            return False
        if self._remembered_ask_open(carrier_id, inquiry.memory_cargo_id):
            self._defer_offer(offer_id)
            return True
        if not self._send_round_ask(inquiry):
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
        threshold, lift = self._pair_limits(carrier_id)
        for cargo_id in sorted(self.memory.get(carrier_id, {})):
            if cargo_id == cargo.cargo_id or cargo_id in self.world.deals:
                continue
            remembered = self.memory[carrier_id][cargo_id]
            if not confirmed_only and remembered.epoch <= from_epoch:
                continue
            partner = self.world.cargos.get(cargo_id)
            if partner is None or partner.state not in {"new", "searching"}:
                continue
            if self._seen_directly(carrier_id, partner):
                # Видимый груз не переспрашиваем и его цену ставкой экспедитора не подставляем.
                continue
            remembered_offer = self.world.offers.get(remembered.offer_id)
            if remembered_offer is None:
                continue
            if remembered_offer.round_cargo_id:
                # Ставка круга уже названа. Сделка ждёт предложения экспедитора, а не этот вопрос.
                continue
            held = self._held_rate(carrier_id, remembered.offer_id)
            if confirmed_only:
                if held is None:
                    continue
                partner_rate = held
            elif held is not None:
                # Экспедитор эту ставку уже назвал. Второй круг по тому же запросу не нужен.
                continue
            elif remembered.rate_rub is None:
                # Запрос цены виден, но закрывать пару нечем: ставки ещё нет, ноль не подставляем.
                continue
            else:
                partner_rate = float(remembered.rate_rub)
            # Порожний только ухудшает маржу и покрытие себестоимости. Прибавку он может
            # облегчить, поэтому здесь её не отсекаем: её посчитает полная себестоимость.
            loaded_partner = None if loaded_new is None else self.world._cost(partner, carrier_id)
            if loaded_new is None or loaded_partner is None:
                continue
            if not self._either_order_allowed(
                carrier_id, cargo, rate, loaded_new, partner, partner_rate, loaded_partner, threshold=threshold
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
                        lift=lift,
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
                    first, second, score = planned
                    # Лучший маршрут — больше на машино-день, в пределах допуска схемы — меньше порожнего.
                    key = (
                        *self._route_rank(carrier_id, score),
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
        lift: float,
    ) -> bool:
        """Грубая маржа до плана: порожний от города освобождения и от выгрузки первого плеча.

        Километры совпадают с планом. Срок снятия груза здесь не проверяется. Поправка на скопление
        машин до плана неизвестна: пока она включена, у каждого плеча берётся наибольшая возможная
        прибавка за выезд из его города, а прибавка прибыли второго плеча не проверяется — точный
        расчёт делает ``_plan_memory_pair``. Повтор с тем же городом освобождения, грузами,
        ставками и порогом отдаёт тот же ответ.
        """
        start = self._free_city(truck)
        key: tuple[object, ...] | None = None
        if self._margin_memo:
            key = (
                "money",
                start,
                new_cargo.origin,
                new_cargo.dest,
                memory_cargo.origin,
                memory_cargo.dest,
                new_rate,
                memory_rate,
                memory_first,
                loaded_new,
                loaded_partner,
                threshold,
                lift,
            )
            cached = self._margin_read(carrier_id, key)
            if cached is not None:
                return cached
        first_origin = memory_cargo.origin if memory_first else new_cargo.origin
        first_dest = memory_cargo.dest if memory_first else new_cargo.dest
        second_origin = new_cargo.origin if memory_first else memory_cargo.origin
        second_dest = new_cargo.dest if memory_first else memory_cargo.dest
        first_loaded = loaded_partner if memory_first else loaded_new
        second_loaded = loaded_new if memory_first else loaded_partner
        first_rate = memory_rate if memory_first else new_rate
        second_rate = new_rate if memory_first else memory_rate
        first_empty = self.world._empty_cost(carrier_id, self._deadhead_km(start, first_origin))
        second_empty = self.world._empty_cost(carrier_id, self._deadhead_km(first_dest, second_origin))
        if first_empty is None or second_empty is None:
            allowed = False
        else:
            first_gain = self._wait_gain_limit(carrier_id, start)
            second_gain = self._wait_gain_limit(carrier_id, first_dest)
            allowed = round_pair_allowed(
                first_rate + self._shift(carrier_id, start, first_dest) + first_gain,
                second_rate + self._shift(carrier_id, first_dest, second_dest) + second_gain,
                first_loaded + first_empty,
                second_loaded + second_empty,
                threshold_pct=threshold,
                lift_pct=0 if first_gain or second_gain else lift,
            )
        if key is not None:
            self._margin_write(carrier_id, key, allowed)
        return allowed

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
    ) -> tuple[TripPlan, TripPlan, RouteScore] | None:
        """План пары на этой машине и оценка маршрута целиком. None — пара не проходит правила круга,
        норму на машино-день или не успевает."""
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
        threshold, lift = self._pair_limits(carrier_id)
        if not round_pair_allowed(
            first_rate + self._leg_shift(carrier_id, first),
            second_rate + self._leg_shift(carrier_id, second),
            first_cost,
            second_cost,
            threshold_pct=threshold,
            lift_pct=lift,
        ):
            return None
        score = self._route_score(
            carrier_id,
            [(first, first_rate, float(first_cost)), (second, second_rate, float(second_cost))],
            since=self._free_at(truck),
        )
        if not score.clears(self._day_min(carrier_id, truck)):
            # Маршрут не даёт нормы на машино-день: пара не берётся.
            return None
        return first, second, score

    def _blocks_pair(self, carrier_id: str, plan: TripPlan, leg_ids: set[str]) -> bool:
        """Как удержание под свой груз, но плечи самой пары машину не удерживают."""
        if not self.world._company(carrier_id).flow.params.hold_for_own_cargo:
            return False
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
        round_id = str(envelope.get("round_id"))
        refresh = self._refresh.get(round_id)
        if refresh is not None and refresh[0] == carrier_id:
            return self._finish_refresh(carrier_id, refresh[1], round_id, envelope)
        poll = self._rate_polls.get(round_id)
        if poll is not None and poll.carrier_id == carrier_id:
            return self._finish_rate_poll(poll, envelope)
        inquiry = self._pending.get(str(envelope.get("round_id")))
        if inquiry is None or inquiry.carrier_id != carrier_id:
            return False
        self._pending.pop(inquiry.round_id, None)
        raw = envelope.get("rate_rub")
        flow = _Initiative(carrier_id, ANSWER, inquiry=inquiry)
        if envelope.get("valid") and not isinstance(raw, bool) and isinstance(raw, (int, float)):
            flow.valid = True
            flow.rate = float(raw)
            # Экспедитор уже назвал ставку. Пока запрос тот же, второй round_ask не нужен.
            self._answered[(carrier_id, inquiry.memory_offer_id)] = (True, flow.rate)
            self._stamp_rate(carrier_id, inquiry.memory_offer_id)
            self._hear_cargo_rate(carrier_id, inquiry.memory_cargo_id)
        # Схема компании от входа «Экспедитор ответил на вопрос ТК». Во встроенной цепочке: груз в силе —
        # закрыть круг; пара не собралась, но та же ставка проходит порог одного рейса — сделка
        # предлагается, даже если новый раунд уже успел снять запрос.
        algorithm, node = self._initiative_entry(carrier_id, "leg_answer")
        self._walk_initiative(flow, algorithm, node)
        # Ставка запрошена заново: пару не бросаем, ответ соберёт её следующим созревшим решением.
        if flow.status not in {"closed", "stale"}:
            self._give_up(inquiry)
        if inquiry.seek_return:
            self._close_return_dialog(inquiry)
        return True

    def _close_return_dialog(self, inquiry: _RoundInquiry) -> None:
        """Обратный груз не взят: диалог, который ТК открыла своим вопросом, слот не занимает."""
        conversation_id = self._return_dialogs.pop(inquiry.round_id, None)
        if conversation_id is None or inquiry.memory_cargo_id in self.world.deals:
            return
        offer = self.world.offers.get(inquiry.memory_offer_id)
        if offer is not None and offer.state in {"sent"} | LIVE_STATES:
            return
        if self.world._conversation_open(conversation_id):
            self.world.bus.close(conversation_id)

    def _finish_rate_poll(self, poll: _RatePoll, envelope: dict[str, Any]) -> bool:
        """Ответ на опрос ставки. В ``_rate_answers``, не в ``_answered``: сделок этот опрос не открывает.

        Недействительное плечо выпадает. Дальше тот же проход: если теперь первое другое
        неподтверждённое плечо — один следующий вопрос, иначе называется ставка.
        """
        self._rate_polls.pop(poll.round_id, None)
        raw = envelope.get("rate_rub")
        if envelope.get("valid") and not isinstance(raw, bool) and isinstance(raw, (int, float)):
            self._rate_answers[(poll.carrier_id, poll.partner_offer_id)] = (True, float(raw))
            self._hear_cargo_rate(poll.carrier_id, poll.partner_cargo_id)
            # Экспедитор мог назвать ставку этим ответом: по запросу цены или по снятому запросу.
            self._note_named_rate(poll.carrier_id, poll.partner_offer_id)
        elif envelope.get("valid"):
            # Груз в силе, ставки в ответе нет. Ноль сюда не пишется и сделку не открывает.
            self._rate_answers[(poll.carrier_id, poll.partner_offer_id)] = (True, None)
        else:
            self._rate_answers[(poll.carrier_id, poll.partner_offer_id)] = (False, 0.0)
        offer = self.world.offers.get(poll.priced_offer_id)
        if offer is None or offer.carrier_id != poll.carrier_id:
            return True
        if offer.ask_price:
            # Запрос цены: решение заново от входа схемы, следующий вопрос задаёт её блок.
            self._settle_priced(offer)
            return True
        if self._defer_rate_polls(offer):
            return True
        return self._settle_priced(offer)

    def _known_rate(self, carrier_id: str, offer_id: str) -> float | None:
        """Ставка из опроса цены или из закрытия пары, если запрос и число не менялись."""
        for store in (self._rate_answers, self._answered):
            record = store.get((carrier_id, offer_id))
            if record is None or not record[0] or record[1] is None:
                continue
            rate = self._usable_rate(offer_id, record[1])
            if rate is not None:
                return rate
        return None

    def _held_rate(self, carrier_id: str, offer_id: str) -> float | None:
        """Ставка из ответа на закрытие пары. Опрос цены сюда не входит: он сделок не открывает."""
        record = self._answered.get((carrier_id, offer_id))
        if record is None or not record[0]:
            return None
        return self._usable_rate(offer_id, record[1])

    def _usable_rate(self, offer_id: str, rate: float) -> float | None:
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.state in {"released", "confirmed"}:
            return None
        # Запрос цены держит ставку, только если экспедитор назвал её в ответе на вопрос ТК.
        if self._named_by_forwarder(offer) != rate:
            return None
        cargo = self.world.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in self.world.deals:
            return None
        return rate

    def _close_answered_pair(self, inquiry: _RoundInquiry, memory_rate: float) -> str:
        """Закрыть пару по ответу. Сначала машина из вопроса, затем другая машина этой ТК.

        ``closed`` — обе сделки есть. ``voiced`` — реплики уже ушли, бронь не встала.
        ``miss`` — плана пары нет. ``stale`` — пара собралась, но опрос старше порога:
        ставка запрошена заново, сделка по старой цифре не предлагается. Груз, которому
        искали пару, уже в сделке (так всегда у обратного груза: рейс назначен до вопроса) —
        закрывать вдвоём нечего, тоже ``miss``.
        """
        if inquiry.new_cargo_id in self.world.deals:
            return "miss"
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
        threshold, lift = self._pair_limits(inquiry.carrier_id)
        if not self._either_order_allowed(
            inquiry.carrier_id,
            new_cargo,
            inquiry.new_rate,
            loaded_new,
            memory_cargo,
            memory_rate,
            loaded_partner,
            threshold=threshold,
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
                    lift=lift,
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
                first, second, score = planned
                alt = replace(inquiry, truck_id=truck.truck_id, memory_first=memory_first)
                found.append(
                    (
                        (
                            *self._route_rank(inquiry.carrier_id, score),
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

    def _rate_refresh_hours(self, carrier_id: str) -> float:
        hours = self.world._company(carrier_id).rate_refresh_hours
        return 1.0 if hours is None else float(hours)

    def _rate_is_fresh(self, carrier_id: str, offer_id: str) -> bool:
        """Опрос не старше порога. Метки нет — свежий: старые тесты и ставка этого же прохода.

        Сравнение строгое: прошло больше порога — уже нет. Ровно порог ещё свежий.
        Ноль: свежим остаётся только опрос этого же момента.
        """
        asked = self._rate_at.get((carrier_id, offer_id))
        if asked is None:
            return True
        elapsed = (self.world.engine.clock.now - asked).total_seconds()
        return elapsed <= self._rate_refresh_hours(carrier_id) * 3600 + 1e-9

    def _stamp_rate(self, carrier_id: str, offer_id: str) -> None:
        self._rate_at[(carrier_id, offer_id)] = self.world.engine.clock.now

    def _deal_rate_stale(self, carrier_id: str, offer_id: str) -> bool:
        """Сделка созрела. True — по этой цифре её не предлагать.

        Опрос старше порога: уходит запрос ставки. Пока ответ не пришёл и в тот же момент
        повторно не спрашиваем. Свежий опрос сделку не задерживает.
        """
        if self._rate_is_fresh(carrier_id, offer_id):
            return False
        offer = self.world.offers.get(offer_id)
        if offer is None or offer.carrier_id != carrier_id:
            return True
        if self._remembered_ask_open(carrier_id, offer.cargo_id):
            return True
        now = self.world.engine.clock.now
        key = (carrier_id, offer_id)
        if self._refresh_tried.get(key) == now:
            return True
        self._send_refresh(offer)
        return True

    def _send_refresh(self, offer: Offer) -> bool:
        """«Груз ещё в силе? Какая ставка?» перед сделкой. Метку свежести не ставит: старая цифра не оживает."""
        now = self.world.engine.clock.now
        key = (offer.carrier_id, offer.offer_id)
        conversation_id = self._reopen(offer)
        if conversation_id is None:
            self._refresh_tried[key] = now
            return False
        round_id = f"refresh:{offer.offer_id}"
        index = 2
        while round_id in self._refresh or round_id in self._pending or round_id in self._rate_polls:
            round_id = f"refresh:{offer.offer_id}:{index}"
            index += 1
        envelope = {
            "run": self.world.engine.run_id,
            "type": "round_ask",
            "round_id": round_id,
            "offer_id": offer.offer_id,
            "cargo_id": offer.cargo_id,
        }
        self.world._post_message(
            conversation_id=conversation_id,
            sender=offer.carrier_id,
            recipient=offer.forwarder_id,
            text=render(f"Груз {offer.cargo_id} ещё в силе? Какая ставка?", envelope),
            envelope=envelope,
        )
        self._refresh[round_id] = key
        self._refresh_tried[key] = now
        return True

    def _finish_refresh(self, carrier_id: str, offer_id: str, round_id: str, envelope: dict[str, Any]) -> bool:
        """Ответ на запрос перед сделкой. Ставку обновляет и больше ничего: сделку откроет следующее решение."""
        self._refresh.pop(round_id, None)
        self._refresh_hold.pop((carrier_id, offer_id), None)
        raw = envelope.get("rate_rub")
        if envelope.get("valid") and not isinstance(raw, bool) and isinstance(raw, (int, float)):
            self._answered[(carrier_id, offer_id)] = (True, float(raw))
            self._stamp_rate(carrier_id, offer_id)
            self._note_named_rate(carrier_id, offer_id)
            offer = self.world.offers.get(offer_id)
            if offer is not None:
                self._hear_cargo_rate(carrier_id, offer.cargo_id)
        return True

    def _hear_cargo_rate(self, carrier_id: str, cargo_id: str) -> None:
        """Ставка груза только что пришла. До конца прохода другая машина её не переспрашивает."""
        self._rate_just_heard.add((carrier_id, cargo_id))

    def _propose_confirmed_solos(self, carrier_id: str, *, except_cargo: str | None = None) -> None:
        """Подтверждённая свежая ставка, которая уже проходит порог одного рейса, не ждёт нового вопроса."""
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
        # Сделка созрела. Опрос старше порога — сначала ставка, по старой цифре не предлагаем.
        if self._deal_rate_stale(carrier_id, offer_id):
            return False
        self._voice_pair_leg(offer, plan)
        if self._proposal_count(offer) == 0:
            return False
        if self.book_plan(
            plan,
            kind="carriage",
            customer=offer.forwarder_id,
            rate=rate,
            offer_id=offer.offer_id,
            negotiate=True,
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
        """``closed`` / ``voiced`` / ``miss`` / ``stale``. См. ``_close_answered_pair``."""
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
        first, second, _score = planned
        order = (
            (memory_cargo, first, new_cargo, second)
            if inquiry.memory_first
            else (new_cargo, first, memory_cargo, second)
        )
        first_cargo, first_plan, second_cargo, second_plan = order
        legs = ((first_cargo, first_plan), (second_cargo, second_plan))
        # Пара собралась. Старая ставка в реплики не идёт: сначала опрос по каждому плечу диалога.
        stale = False
        for cargo, _plan in legs:
            offer = self._pair_dialog_offer(inquiry, cargo.cargo_id)
            if offer is not None and self._deal_rate_stale(offer.carrier_id, offer.offer_id):
                stale = True
        if stale:
            return "stale"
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

    def _decline(self, offer: Offer, reason: str, *, counter: bool | None = None) -> None:
        """Отказ закрывает диалог. ``counter`` — приложить ли встречную «Готов от».

        Отказ по блоку схемы передаёт то, что решили блоки за ним. None — отказ вне схемы
        (оборванная цепочка, машину забрали, ставка ниже уже названной): к «низкой ставке»
        встречная прикладывается всегда.
        """
        if offer.state not in {"sent", "quoted"} | LIVE_STATES:
            return
        self._stop_stall(offer)
        offer.state = "declined"
        self.world._offer_epoch += 1
        offer.reason = reason
        fields: dict[str, Any] = {"reason": reason}
        if reason == "low_rate" and counter is not False:
            cargo = self.world.cargos.get(offer.cargo_id)
            detail = self._min_rate_detail(offer.carrier_id, cargo) if cargo is not None else None
            if detail is not None:
                offer.counter_rate_rub = int(detail["rate_rub"])
                self._named[(offer.carrier_id, offer.cargo_id)] = int(detail["rate_rub"])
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
        """Решение ТК по предложению сделки: схема компании от входа «Экспедитор предложил сделку».

        Предложение, которое стоит на блоке «Ожидание», ко входу не возвращается: оно заново
        спрашивает свой блок, и если ждать больше нечего, решение идёт дальше по его выходу.
        План каждый раз пересчитывается на текущий момент. Пока ``patient``, соперником считается
        любой более выгодный живой диалог по той же машине; после вышедшего срока ожидания —
        только уже подтверждённая перевозка.
        """
        cargo = self.world.cargos.get(offer.cargo_id)
        if not self._cargo_free(cargo, self.world.deals):
            # Предложение сделки уже прочитано. Пауза ради выгодного диалога сюда не входит:
            # её блок стоит дальше и молчит, только пока груз ещё свободен.
            self._decline(offer, "no_truck")
            return True
        if self.world._cost(cargo, offer.carrier_id) is None:
            self._decline(offer, "low_rate")
            return True
        flow = _Flow(offer, cargo, DEAL, patient=patient)
        if offer.stall_until is None:
            return self._walk(flow, "proposal")
        algorithm, node = self._waited_at(offer.carrier_id, offer.stall_node, WAIT_RIVAL)
        return self._walk_on(flow, algorithm, node)

    def _rival(self, offer: Offer, truck_id: str, profit: float, *, patient: bool) -> Offer | None:
        """Другой живой диалог ТК по той же машине, ради которого здесь надо подождать или отказать.

        Для обоих предложений сравнивается максимум из соло и исполнимой пары
        «в круг» с уже взятым рейсом / своим грузом, в ₽ на машино-день. Соперник должен
        быть выгоднее на порог схемы ``rival_edge_rub``; ноль — любой строгий выигрыш.
        Пауза — ``carrier_stall_max_min``, к концу дня её режет запас схемы.
        """
        own_profit = self._rival_profit(offer, truck_id)
        if own_profit is not None:
            profit = own_profit
        edge = max(0.0, float(self.world._company(offer.carrier_id).flow.params.rival_edge_rub))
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
            if rival_profit is not None and rival_profit > profit + edge + 1e-6:
                return other
        return None

    def _rival_profit(self, other: Offer, truck_id: str) -> float | None:
        """Выгода диалога на машино-день: лучшее из одного рейса и пары «в круг», если пара берётся.

        Сравниваются маршруты целиком: деньги, поправка на ценность города и длительность.
        Длинный рейс или круг выигрывает у короткого, только если даёт больше на машино-день.
        """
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
        # Выгода считается вместе с поправкой на ценность города: рейс в тупик не выигрывает
        # у рейса в хороший город только потому, что рублей в нём больше.
        best = self._route_score(
            other.carrier_id, [(other_plan, other.rate_rub, float(other_cost))], since=self._free_at(truck)
        ).day_rub
        for _partner, score in self._passing_pairs(
            other.carrier_id, other_cargo, other.rate_rub, truck, other_plan, float(other_cost)
        ):
            best = max(best, score.day_rub)
        return best

    def _resolve_stalls(self, carrier_id: str) -> bool:
        """ТК на ожидании идёт дальше по выходу блока, когда выгодный соперник решился или срок вышел."""
        changed = False
        for offer_id in sorted(self.world.stalled):
            offer = self.world.offers.get(offer_id)
            if offer is None or offer.state != "proposed":
                self.world.stalled.discard(offer_id)
                continue
            if offer.carrier_id != carrier_id:
                continue
            changed |= self._answer_proposal(offer, patient=True)
        return changed

    def _stop_stall(self, offer: Offer) -> None:
        offer.stall_until = None
        offer.stall_node = None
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
        if not self.world._company(carrier_id).flow.params.hold_for_own_cargo:
            return False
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
