"""Синхронный прогон: часы, генератор грузов, вызов агентов, сделки с движком.

Решения экспедитора — ``ForwarderAgent``, решения ТК — ``CarrierAgent``.
Panda и UI сюда не входят. Субподряд ТК→ТК не создаётся.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from heapq import heappop, heappush
from typing import Any

from tksim.agents.carrier import CarrierAgent
from tksim.agents.daily import DailyParameterAgent, ParameterDay, apply_scheme
from tksim.agents.forwarder import ForwarderAgent
from tksim.agents.rules import (
    PositionLane,
    PositionTable,
    deadline_seconds,
    expected_rate_factor,
    position_table,
)
from tksim.algorithm import Algorithm
from tksim.bus.local import BusMessage, LocalBus
from tksim.cargo.generator import CargoGenerator
from tksim.cargo.ladder import raise_step_pct
from tksim.cargo.model import Cargo, Claim
from tksim.ledger import LedgerEntry, ProfitLine, daily_fixed_rub, deal_profit_lines
from tksim.money import rubles
from tksim.rates.provider import RateProvider
from tksim.rates.quote import mean_spread
from tksim.scenario import Company, Scenario
from tksim.sim.planner import TripPlan
from tksim.sim.types import (
    LIVE_STATES,
    Board,
    Booking,
    Deal,
    Negotiation,
    Offer,
    PriceRaise,
    Rating,
    Summary,
    _money,
    _when,
)
from tksim.world.clock import MSK
from tksim.world.engine import Binding, TruckRuntime, WorldEngine
from tksim.world.movement import (
    add_work,
    day_close,
    is_exact_end,
    next_opening,
    seconds_until_close,
    subtract_work,
    work_between,
)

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


@dataclass
class _LadderProgress:
    step_pct: float
    base_rub: float
    steps: int = 0
    base_step: int = 0


# Нет наблюдённых сделок: доля ставки ещё не уточнялась. Тот же объект, чтобы не собирать кортеж на каждом вызове.
_NO_RATE_SEEN: tuple[int, float] = (0, 0.0)


class WorldSim:
    def __init__(
        self,
        engine: WorldEngine,
        provider: RateProvider,
        *,
        seed: int,
        daily_agent: DailyParameterAgent | None = None,
    ) -> None:
        if engine.bus_mode != "local":
            raise ValueError("phase 1 runs on the local bus only")
        self.engine = engine
        self.provider = provider
        self.seed = seed
        self.bus = LocalBus(dialog_limit=engine.scenario.policy.open_dialogs_max)
        self.bus.can_open = self._dialogs_allowed
        self.day_ends: list[datetime] = []
        self.closed_at: dict[str, datetime] = {}
        self.generator = CargoGenerator(engine.scenario, seed, provider, engine.clock.start)
        self.cargos: dict[str, Cargo] = {}
        self.offers: dict[str, Offer] = {}
        self.deals: dict[str, Deal] = {}
        self.plans: dict[str, TripPlan] = {}
        self.negotiations: dict[str, Negotiation] = {}
        self.ratings: dict[tuple[str, str], Rating] = {}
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
        self.daily_agent = daily_agent
        # Выключатель модели. По умолчанию выключено: конец дня без вызова, числа схемы не меняются.
        self.daily_enabled = False
        self.parameter_journal: list[ParameterDay] = []
        # Пока дневной агент ждёт сеть: {company_id, sim_date}. Снимок отдаёт это в браузер.
        self.daily_call: dict[str, str] | None = None
        self.during_daily_call: Callable[[Callable[[], str]], str] | None = None
        # Дневной агент применил новые числа схемы: страница записывает их в вариант компании.
        self.scheme_applied: Callable[[str, Algorithm], None] | None = None
        self.ledger: list[LedgerEntry] = []
        self._recognized: dict[str, list[LedgerEntry]] = {}
        self._ledger_seq = 0
        self._fixed_days: set[tuple[str, int, int, int]] = set()
        # Срок годности и следующий шаг лестницы. Иначе каждый тик заново считает рабочие часы по всем грузам.
        self._expire_at: dict[str, datetime] = {}
        self._ladder_due: dict[str, datetime] = {}
        # Пройденные ступени живут отдельно от очереди событий, которую забирает журнал.
        self._ladder_progress: dict[str, _LadderProgress] = {}
        self._schedule_stamp: tuple[object, ...] | None = None
        # Живые ставки опросов. Круг читает их пачкой; номер растёт при смене опроса.
        self._offer_epoch = 0
        # Направления между городами: (вес потока грузов, средняя ATI или None). За прогон не меняются.
        self._position_lanes: dict[tuple[str, str], tuple[int, float | None]] | None = None
        # Ценность городов по ТК и её ₽/км гружёного и порожнего: порог ставки читает её на каждой машине.
        # Рядом с таблицей пересчёта лежат готовые оценки: города без своей средней ATI из них убраны.
        # Последнее число ключа — доля средней ATI, которую ТК ждёт получить за рейс.
        self._position_cache: dict[tuple[str, float, float, float], tuple[PositionTable, dict[str, int]]] = {}
        # ТК → (сценарий, наблюдённые сделки, ключ таблицы или None, если ₽/км нет).
        # Пока сценарий и сделки те же, ₽/км и доля ставки не менялись: компанию и _rate_factor не читаем.
        self._position_hot: dict[
            str, tuple[Scenario, tuple[int, float], tuple[str, float, float, float] | None]
        ] = {}
        self._position_memo = True
        # ТК → (число сделок, сумма отношений «ставка ТК / средняя ATI направления»): по ним ТК
        # уточняет, какую долю средней она на самом деле получает.
        self._rate_seen: dict[str, tuple[int, float]] = {}
        # ТК → (число сделок, доля средней ATI): пересчёт только после новой сделки.
        self._rate_factors: dict[str, tuple[int, float]] = {}
        # Сценарий, по которому построен указатель компаний, и сам указатель.
        self._companies_of: Scenario | None = None
        self._companies_by_id: dict[str, Company] = {}
        # Город → его доля в числе грузов по направлениям (месячная статистика). За прогон не меняется.
        self._city_shares: dict[str, float] = {}
        # ТК → сколько сделок она заключила за прогон: по своим сделкам ТК судит о потоке грузов.
        self._carrier_deals: dict[str, int] = {}
        # Утро ещё не кончилось: постоянные расходы этого дня спишутся в его конце.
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
        if is_exact_end(moment, self.engine.scenario.day_end):
            if moment > self.engine.clock.now:
                self.engine.advance_to(moment)
            self._refresh()
            # Конец дня уже наступил: списание этого дня до того, как агент читает итог.
            self._accrue_fixed_costs()
            self._interrupt_dialogs(moment)
            # Настенные часы ждут ответ только в день вызова (раз в every_n_days).
            # Симулированное время стоит на конце дня; новые параметры — после прыжка на утро.
            agent = self.daily_agent
            pending = None
            if agent is not None and self.daily_enabled and agent.is_due(moment, self.engine.clock.start):
                pending = agent.propose(self, moment)
            self.engine.advance_to(self._next_morning(moment))
            if pending is not None and agent is not None:
                apply_scheme(self, agent.company_id, pending)
            self._accrue_fixed_costs()
            self._refresh()
            self._fire_agenda()
            self._settle()
            return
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
        loaded_s = deadhead_s = span = 0
        for truck in self.engine.trucks.values():
            truck_loaded, truck_deadhead, truck_span = self.truck_time(truck.truck_id)
            loaded_s += truck_loaded
            deadhead_s += truck_deadhead
            span += truck_span
        return Summary(
            created=created,
            delivered=delivered,
            expired=expired,
            open=created - delivered - expired,
            loaded_km=loaded,
            empty_km=empty,
            empty_share=(empty / moved) if moved else 0.0,
            utilization=loaded_s / span if span else 0.0,
            deadhead_time_share=deadhead_s / span if span else 0.0,
            idle_share=(span - loaded_s - deadhead_s) / span if span else 0.0,
        )

    def _next_time(self) -> datetime | None:
        now = self.engine.clock.now
        if self._dirty:
            return now
        times = [
            item for item in (self.generator.next_at(), self.engine.next_event_at(), self._next_price_at()) if item
        ]
        if self._agenda:
            times.append(self._agenda[0][0])
        for negotiation in self.negotiations.values():
            for moment in (negotiation.collect_until, negotiation.next_round_at, negotiation.deal_wait_until):
                if moment is not None and moment > now:
                    times.append(moment)
        close = self._day_close(now)
        if close >= now:
            times.append(close)
        return min(times) if times else None

    def _next_price_at(self) -> datetime | None:
        soon: datetime | None = None
        now = self.engine.clock.now
        self._schedules_current()
        for cargo in self.cargos.values():
            if cargo.state not in {"new", "searching"}:
                continue
            if cargo.cargo_id not in self._expire_at:
                self._arm_cargo(cargo)
            mark = self._expire_at.get(cargo.cargo_id)
            if mark is None:
                continue
            due = self._ladder_due.get(cargo.cargo_id)
            # Часы могли перескочить шаг, а _refresh ещё не сдвинул срок. Следующее событие — в будущем.
            if cargo.ladder is not None and (due is None or due <= now):
                step = self._ladder_step_seconds()
                hours = self._elapsed(cargo.created_at, now) // step
                due = self._later(cargo.created_at, (hours + 1) * step)
                if due <= now:
                    due = self._later(now, step)
            if due is not None and due < mark:
                mark = due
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
            # "seek" — срок следующего поиска продолжения для машины. Отдельного хода нет:
            # событие будит прогон, и ТК ищет в своём обычном ходе сразу за ним.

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
        # Ставка, услышанная в прошлом проходе, другую машину больше не держит.
        self.carrier._rate_just_heard.clear()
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
        self._schedules_current()
        step = self._ladder_step_seconds()
        for cargo in self.cargos.values():
            if cargo.state in {"new", "searching"} and cargo.cargo_id not in self._expire_at:
                self._arm_cargo(cargo)
            if cargo.ladder is not None and cargo.state in {"new", "searching"}:
                due = self._ladder_due.get(cargo.cargo_id)
                if due is not None and now >= due:
                    hours = self._elapsed(cargo.created_at, now) // step
                    self._apply_ladder(cargo, hours, now=now)
                    nxt = self._later(cargo.created_at, (hours + 1) * step)
                    self._ladder_due[cargo.cargo_id] = nxt if nxt > now else self._later(now, step)
            plan = self.plans.get(cargo.cargo_id)
            if plan is not None:
                if now >= plan.unload_end:
                    self._deliver(cargo, plan)
                elif now >= plan.load_end:
                    self._set_cargo_state(cargo, "in_transit", plan.load_end)
                elif now >= plan.load_start:
                    self._set_cargo_state(cargo, "loading", plan.load_start)
                elif cargo.state not in {"expired", "delivered"}:
                    self._set_cargo_state(cargo, "assigned", plan.depart_at)
                continue
            expire_at = self._expire_at.get(cargo.cargo_id)
            if cargo.state in {"new", "searching"} and expire_at is not None and now >= expire_at:
                self._set_cargo_state(cargo, "expired", expire_at)
                cargo.close_reason = "expired"
                self._release_others(cargo.cargo_id, keep=None)

    def _ladder_step_seconds(self) -> int:
        return self.engine.scenario.cargo.ladder_step_hours * 3600

    def _mark_cargo(self, cargo: Cargo, when: datetime | None = None) -> None:
        """Запомнить более поздний момент изменения. Более ранний штамп не затирает уже записанный."""
        moment = self.engine.clock.now if when is None else when
        current = cargo.updated_at or cargo.created_at
        if cargo.updated_at is None or moment > current:
            cargo.updated_at = moment

    def _set_cargo_state(self, cargo: Cargo, state: str, when: datetime) -> None:
        if cargo.state == state:
            return
        cargo.state = state
        self._mark_cargo(cargo, when)

    def _ati_price_ceiling(self, cargo: Cargo) -> int | None:
        """Потолок роста этого груза: соло — макс средних ATI плюс наценка из настроек, общий лот — средняя.

        Нет годной средней — None. Число не выдумывается, цена тогда не растёт.
        """
        return self.provider.quote(
            from_city_id=cargo.origin_city_id,
            to_city_id=cargo.dest_city_id,
            body_type=cargo.body_type,
            weight_t=cargo.weight_t,
        ).growth_ceiling_rub(
            shared=cargo.shared,
            ceiling_markup_pct=self.engine.scenario.cargo.solo_ceiling_markup_pct,
        )

    def _unclaimed_limits(self, cargo: Cargo) -> tuple[float, float]:
        """Процент шага и потолок в рублях. Соло и общий лот — разные потолки ATI.

        Средней нет — шаг 0: текущая цена остаётся, роста нет.
        """
        ladder = cargo.ladder
        if ladder is None:
            return 0.0, 0.0
        ceiling = self._ati_price_ceiling(cargo)
        if ceiling is None:
            held = ladder.start_rub if cargo.price_rub is None else cargo.price_rub
            return 0.0, float(held)
        step = raise_step_pct(ladder.step_pct, self.engine.scenario.cargo.unclaimed_raise_pct)
        return step, float(ceiling)

    def _apply_ladder(self, cargo: Cargo, hours: int, *, now: datetime) -> None:
        """Пройти только новые ступени; смена процента не пересчитывает прошлую цену."""
        ladder = cargo.ladder
        if ladder is None:
            return
        step_pct, ceiling = self._unclaimed_limits(cargo)
        progress = self._ladder_progress.get(cargo.cargo_id)
        if progress is None:
            progress = _LadderProgress(step_pct=step_pct, base_rub=ladder.start_rub)
            self._ladder_progress[cargo.cargo_id] = progress
        if cargo.price_rub is None:
            cargo.price_rub = ladder.start_rub
            self._mark_cargo(cargo, now)
        if progress.step_pct != step_pct:
            progress.base_step = progress.steps
            progress.base_rub = cargo.price_rub
            progress.step_pct = step_pct
        step_rub = ladder.average_rub * (step_pct / 100)
        for hour in range(progress.steps + 1, hours + 1):
            previous = cargo.price_rub
            # Округляем накопленный рост, как price_after, а не каждый рублёвый шаг отдельно.
            grown = progress.base_rub + step_rub * (hour - progress.base_step)
            price = max(previous, min(rubles(grown), ceiling))
            progress.steps = hour  # Нулевой шаг и время у потолка тоже уже пройдены.
            if price >= ceiling:
                progress.base_step = hour
                progress.base_rub = price
            cargo.price_rub = price
            if price <= previous:
                continue
            moment = self._later(cargo.created_at, hour * self._ladder_step_seconds())
            self.price_raises.append(
                PriceRaise(
                    cargo_id=cargo.cargo_id,
                    previous_rub=previous,
                    price_rub=price,
                    sim_at=moment,
                )
            )
            self._mark_cargo(cargo, moment)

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

    def _on_ask_price(self, carrier_id: str, envelope: dict[str, Any], conversation_id: str) -> bool:
        return self.carrier._on_ask_price(carrier_id, envelope, conversation_id)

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
        self,
        carrier_id: str,
        cargo: Cargo,
        rate: float,
        plans: list[TripPlan],
        *,
        negotiate: bool = True,
    ) -> list[TripPlan]:
        return self.carrier._rate_plans(carrier_id, cargo, rate, plans, negotiate=negotiate)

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

    def _send_ask_price(self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation) -> None:
        return self.forwarder._send_ask_price(forwarder_id, carrier_id, cargo, negotiation)

    def _send_offer(
        self, forwarder_id: str, carrier_id: str, cargo: Cargo, negotiation: Negotiation, rate: float
    ) -> None:
        return self.forwarder._send_offer(forwarder_id, carrier_id, cargo, negotiation, rate)

    def _previous_offer(self, conversation_id: str) -> dict[str, Any] | None:
        return self.forwarder._previous_offer(conversation_id)

    def _offer_text(self, conversation_id: str, cargo: Cargo, envelope: dict[str, Any]) -> str:
        return self.forwarder._offer_text(conversation_id, cargo, envelope)

    def _deal_rank(self, offer: Offer) -> tuple[object, ...]:
        return self.forwarder._deal_rank(offer)

    def _next_ready(self, negotiation: Negotiation) -> Offer | None:
        return self.forwarder._next_ready(negotiation)

    def _propose_deal(self, forwarder_id: str, negotiation: Negotiation, offer: Offer) -> None:
        return self.forwarder._propose_deal(forwarder_id, negotiation, offer)

    def _send_release(self, offer: Offer) -> None:
        return self.forwarder._send_release(offer)

    def _post_forwarder(self, offer: Offer, kind: str, fields: dict[str, Any], text: str) -> bool:
        return self.forwarder._post_forwarder(offer, kind, fields, text)

    def _reply(self, offer: Offer, kind: str, fields: dict[str, Any], *, text: str | None = None) -> None:
        return self.carrier._reply(offer, kind, fields, text=text)

    def _targets(self, forwarder_id: str, cargo: Cargo, *, limit: int | None = None) -> list[str]:
        return self.forwarder._targets(forwarder_id, cargo, limit=limit)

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
        pair_cargo_id: str | None = None,
    ) -> bool:
        return (
            self._try_commit(
                plan,
                kind=kind,
                customer=customer,
                rate=rate,
                offer_id=offer_id,
                pair_cargo_id=pair_cargo_id,
            )
            is None
        )

    def _try_commit(
        self,
        plan: TripPlan,
        *,
        kind: str,
        customer: str,
        rate: float | None,
        offer_id: str | None,
        pair_cargo_id: str | None = None,
    ) -> str | None:
        """Бронирует машину в движке и создаёт сделку; возвращает None при успехе либо причину отказа."""
        return self._try_commit_many([Booking(plan, kind, customer, rate, offer_id, pair_cargo_id)])

    def _try_commit_many(self, bookings: list[Booking]) -> str | None:
        if any(item.kind == "subcontract" for item in bookings) or self.engine.scenario.flags.subcontract:
            return "no_truck"
        ids = [item.plan.cargo_id for item in bookings]
        if len(ids) != len(set(ids)) or any(
            key in self.deals or self.cargos[key].state not in {"new", "searching"} for key in ids
        ):
            return "no_truck"
        # Оценки всех рейсов фиксируем до изменения очереди, доступных грузов и опыта ТК.
        # В деньги сделки они не входят. Неизвестную машину отклонит assign_many.
        shifts = {
            item.plan.cargo_id: self.carrier._leg_shift(
                self.engine.trucks[item.plan.truck_id].company_id, item.plan, booked=False
            )
            for item in bookings
            if item.plan.truck_id in self.engine.trucks
        }
        result = self.engine.assign_many(
            [
                (
                    item.plan.truck_id,
                    Binding(
                        item.plan.cargo_id,
                        item.plan.origin_city,
                        item.plan.dest_city,
                        item.plan.depart_at,
                        item.plan.unload_end,
                    ),
                )
                for item in bookings
            ]
        )
        if not result.ok:
            return "late" if result.reason in {"bad_window", "late"} else "no_truck"
        for item in bookings:
            plan = item.plan
            self.plans[plan.cargo_id] = plan
            cargo = self.cargos[plan.cargo_id]
            self._set_cargo_state(cargo, "assigned", self.engine.clock.now)
            self._store_deal(
                cargo,
                kind=item.kind,
                customer=item.customer,
                carrier=self.engine.trucks[plan.truck_id].company_id,
                truck_id=plan.truck_id,
                rate=item.rate,
                offer_id=item.offer_id,
                pair_cargo_id=item.pair_cargo_id,
            )
        for item in bookings:
            deal = self.deals[item.plan.cargo_id]
            deal.position_rub = shifts[item.plan.cargo_id]
        for item in bookings:
            if item.kind == "own_fleet":
                self.forwarder._release_others(item.plan.cargo_id, keep=None)
        return None

    def _link_pair(self, cargo_id: str, pair_cargo_id: str | None) -> None:
        """Связать две сделки, взятые одной парой. Вторую сделку дописывает, когда она уже есть.

        Груз входит только в один круг: сделку, у которой уже есть другая пара, не перевязываем.
        """
        if not pair_cargo_id:
            return
        deal = self.deals.get(cargo_id)
        if deal is None or deal.pair_cargo_id not in (None, pair_cargo_id):
            return
        other = self.deals.get(pair_cargo_id)
        if other is not None and other.pair_cargo_id not in (None, cargo_id):
            return
        deal.pair_cargo_id = pair_cargo_id
        if other is None:
            return
        deal.pair_deal_id = other.deal_id
        other.pair_cargo_id = cargo_id
        other.pair_deal_id = deal.deal_id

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
        pair_cargo_id: str | None = None,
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
        self._carrier_deals[carrier] = self._carrier_deals.get(carrier, 0) + 1
        self._note_deal_rate(self.deals[cargo.cargo_id], cargo)
        self._link_pair(cargo.cargo_id, pair_cargo_id)

    def _deliver(self, cargo: Cargo, plan: TripPlan) -> None:
        if cargo.state == "delivered":
            return
        cargo.state = "delivered"
        cargo.close_reason = None
        self._mark_cargo(cargo, plan.unload_end)
        self._recognize_profit(cargo)
        self._note_delivery(cargo.cargo_id)

    def _recognize_profit(self, cargo: Cargo) -> None:
        deal = self.deals.get(cargo.cargo_id)
        if deal is None:
            return
        if cargo.cargo_id in self._recognized:
            return
        plan = self.plans.get(cargo.cargo_id)
        deal.loaded_cost_rub = self._cost(cargo, deal.carrier_id) or 0
        deal.empty_cost_rub = self._empty_cost(deal.carrier_id, 0 if plan is None else plan.deadhead_km) or 0
        lines = deal_profit_lines(
            kind=deal.kind,
            customer_id=deal.customer_id,
            carrier_id=deal.carrier_id,
            customer_price_rub=deal.customer_price_rub,
            carrier_rate_rub=deal.carrier_rate_rub,
            run_cost_rub=deal.loaded_cost_rub + deal.empty_cost_rub,
        )
        now = self.engine.clock.now if plan is None else plan.unload_end
        entries: list[LedgerEntry] = []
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
            entries.append(entry)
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
        self._recognized[cargo.cargo_id] = entries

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
        """Списать дневную долю фиксированных расходов за каждый день, который уже кончился.

        День кончается в ``day_end``. Пока часы не дошли до конца дня, этот день не списан.
        Дни до старта часов не списываются. Уже записанный день не дублируется и не пересчитывается.
        Нулевая сумма проводок не пишет.
        """
        start = self.engine.clock.start.astimezone(MSK)
        now = self.engine.clock.now.astimezone(MSK)
        if now < start:
            now = start
        day_end = self.engine.scenario.day_end
        last = _last_closed_day(now, day_end)
        if last < start.date():
            return
        for day in _calendar_days(start.date(), last):
            for company in self.engine.scenario.companies:
                monthly = company.fixed_cost_rub_per_month
                key = (company.company_id, day.year, day.month, day.day)
                if key in self._fixed_days:
                    continue
                self._fixed_days.add(key)
                amount = daily_fixed_rub(monthly, day.year, day.month)
                if amount <= 0:
                    continue
                stamp = f"{day:%Y-%m-%d}"
                when = datetime.combine(day, day_end, tzinfo=MSK)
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
                    cost_kind="fixed_day",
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
        lines: Sequence[ProfitLine | LedgerEntry]
        if cargo_id in self._recognized:
            lines = self._recognized[cargo_id]
        else:
            lines = deal_profit_lines(
                kind=deal.kind,
                customer_id=deal.customer_id,
                carrier_id=deal.carrier_id,
                customer_price_rub=deal.customer_price_rub,
                carrier_rate_rub=deal.carrier_rate_rub,
                run_cost_rub=self._run_cost(cargo, deal.carrier_id),
            )
        rows = []
        for line in lines:
            row = {
                "company_id": line.company_id,
                "role": line.role,
                "revenue_rub": line.revenue_rub,
                "cost_rub": line.cost_rub,
                "profit_rub": line.profit_rub,
                "cost_kind": line.cost_kind,
                "recognized": recognized,
            }
            if line.role == "carrier" and line.cost_kind == "run_cost":
                km, rub, empty_from, empty_to = self._empty_charge(cargo_id, line.company_id)
                row["empty_km"] = km
                row["empty_cost_rub"] = rub
                row["empty_from"] = empty_from
                row["empty_to"] = empty_to
            rows.append(row)
        return rows

    def _empty_charge(self, cargo_id: str, carrier_id: str) -> tuple[int, int, str | None, str | None]:
        """Порожний, уже входящий в себестоимость этого груза: километры плана и рубли.

        Это ``deadhead_km`` плана данного груза, не соседнего. Ноль километров — нули.
        После доставки рубли те же, что зафиксированы в сделке. Города — откуда машина
        поехала порожняком и куда (город погрузки).
        """
        plan = self.plans.get(cargo_id)
        cargo = self.cargos.get(cargo_id)
        if plan is None or cargo is None or plan.deadhead_km <= 0:
            return 0, 0, None, None
        km = int(plan.deadhead_km)
        deal = self.deals.get(cargo_id)
        if deal is not None and cargo_id in self._recognized and deal.empty_cost_rub is not None:
            rub = int(deal.empty_cost_rub)
        else:
            cost = self._empty_cost(carrier_id, km)
            if cost is None:
                return 0, 0, None, None
            rub = int(cost)
        return km, rub, plan.origin_city, cargo.origin

    def round_trip_money(self, cargo_id: str) -> dict[str, Any] | None:
        """Доход ТК с круга: оба плеча одной машины, по строкам ТК из ``deal_money``.

        Маржа — как в правиле пары: (сумма ставок ТК − сумма себестоимостей) / сумма себестоимостей.
        Строки по времени хода: порожний — по выезду (``depart_at``), гружёное плечо — по началу
        погрузки (``load_start``). Раньше выше. Рубли порожнего остаются в себестоимости своего
        груза и на другое плечо не переносятся. ``None`` — рейс не в круге или одно плечо уже без сделки.
        """
        deal = self.deals.get(cargo_id)
        if deal is None or not deal.pair_cargo_id:
            return None
        pieces: list[tuple[datetime | None, str, int, dict[str, Any]]] = []
        revenue = 0
        cost = 0
        profit = 0
        recognized: list[bool] = []
        starts: list[datetime] = []
        ends: list[datetime] = []
        for leg_id in (cargo_id, deal.pair_cargo_id):
            cargo = self.cargos.get(leg_id)
            line = next((row for row in self.deal_money(leg_id) if row["role"] == "carrier"), None)
            if cargo is None or line is None:
                return None
            plan = self.plans.get(leg_id)
            depart_at = None if plan is None else plan.depart_at
            load_at = None if plan is None else plan.load_start
            if plan is not None and plan.depart_at is not None:
                starts.append(plan.depart_at)
            if plan is not None and plan.unload_end is not None:
                ends.append(plan.unload_end)
            empty_km = int(line.get("empty_km") or 0)
            empty_rub = int(line.get("empty_cost_rub") or 0)
            pieces.append(
                (
                    load_at,
                    leg_id,
                    1,
                    {
                        "kind": "loaded",
                        "cargo_id": leg_id,
                        "origin": cargo.origin,
                        "dest": cargo.dest,
                        "revenue_rub": line["revenue_rub"],
                        "cost_rub": int(line["cost_rub"]) - empty_rub,
                        "profit_rub": int(line["profit_rub"]) + empty_rub,
                        "recognized": line["recognized"],
                    },
                )
            )
            if empty_km > 0:
                pieces.append(
                    (
                        depart_at,
                        leg_id,
                        0,
                        {
                            "kind": "empty",
                            "cargo_id": leg_id,
                            "origin": line.get("empty_from"),
                            "dest": line.get("empty_to"),
                            "empty_km": empty_km,
                            "revenue_rub": 0,
                            "cost_rub": empty_rub,
                            "profit_rub": -empty_rub,
                            "recognized": line["recognized"],
                        },
                    )
                )
            revenue += int(line["revenue_rub"])
            cost += int(line["cost_rub"])
            profit += int(line["profit_rub"])
            recognized.append(bool(line["recognized"]))
        pieces.sort(key=lambda item: (item[0] is None, item[0] or datetime.min.replace(tzinfo=MSK), item[1], item[2]))
        return {
            "carrier_id": deal.carrier_id,
            "legs": [row for _, _, _, row in pieces],
            "revenue_rub": revenue,
            "cost_rub": cost,
            "profit_rub": profit,
            "margin_pct": None if cost <= 0 else 100.0 * profit / cost,
            "recognized": all(recognized),
            # Сутки карточки «₽/день»: от выезда первого плеча до конца выгрузки последнего.
            "depart_at": None if not starts else min(starts).isoformat(),
            "unload_end": None if not ends else max(ends).isoformat(),
        }

    def _run_cost(self, cargo: Cargo, carrier_id: str) -> int:
        """Себестоимость в прибыли: гружёное плечо и порожний подгон плана, по которому рейс забронирован.

        Километры порожнего — из плана. Рубли — по текущим ₽/км гружёного и ₽/км порожнего.
        """
        loaded = self._cost(cargo, carrier_id)
        if loaded is None:
            return 0
        plan = self.plans.get(cargo.cargo_id)
        deadhead = 0 if plan is None else plan.deadhead_km
        empty = self._empty_cost(carrier_id, deadhead)
        return loaded if empty is None else loaded + empty

    def _cost(self, cargo: Cargo, carrier_id: str) -> int | None:
        """Гружёное плечо: ₽/км той ТК, которая везёт, × километры направления сценария.

        Порожний подгон сюда не входит. Средняя ATI и коэффициент к ней не участвуют.
        У экспедитора ₽/км нет.
        """
        rate = self._company(carrier_id).cost_rub_per_km
        if rate is None:
            return None
        km = self.engine.scenario.lane(cargo.origin, cargo.dest).km
        return rubles(rate * km)

    def _empty_cost(self, carrier_id: str, deadhead_km: int) -> int | None:
        """Порожний пробег: empty_cost_rub_per_km этой ТК × километры. Ноль километров — 0 ₽.

        Ставка абсолютная у каждой ТК, не доля от её ₽/км гружёного.
        У экспедитора себестоимости рейса нет.
        """
        rate = self._company(carrier_id).empty_cost_rub_per_km
        if rate is None:
            return None
        if deadhead_km <= 0:
            return 0
        return rubles(rate * deadhead_km)

    def _trip_cost(self, cargo: Cargo, carrier_id: str, deadhead_km: int) -> int | None:
        """Гружёное плечо плюс порожний подгон. Каждая сумма округляется отдельно, затем они складываются."""
        loaded = self._cost(cargo, carrier_id)
        if loaded is None:
            return None
        empty = self._empty_cost(carrier_id, deadhead_km)
        if empty is None:
            return None
        return loaded + empty

    def _position_values(self, carrier_id: str) -> dict[str, int]:
        """Ценность каждого города для этой ТК: ожидаемая прибыль машины, которая в нём освободилась.

        Считается по средним ставкам ATI между городами сценария, по числу грузов на направлении
        (месячная статистика, та же, по которой генератор выбирает направление груза) и по ₽/км
        этой ТК — гружёному и порожнему. За прогон меняется, только если у ТК сменили ₽/км.
        Города, из которого нет ни одной средней ATI, в ответе нет: оценить его нечем.
        У компании без ₽/км ответа нет.
        """
        return self._position_table(carrier_id)[1]

    def _position_table(self, carrier_id: str) -> tuple[PositionTable, dict[str, int]]:
        """Пересчёт ценности городов этой ТК целиком и готовые оценки из него.

        Таблица держит число каждого города, в том числе города без своей средней ATI: в оценке
        соседей оно участвует. Второй элемент — то, что видит ТК в решениях: города без своей
        оценки убраны. У компании без ₽/км и таблица, и оценки пустые.

        Пока сценарий (₽/км и флаг доли ставки) и наблюдённые сделки не менялись, ответ уже
        посчитан: компанию и ``_rate_factor`` этот путь не читает. Сброс ``_position_cache``
        заставляет пересчитать таблицу заново.
        """
        scenario = self.engine.scenario
        seen = self._rate_seen.get(carrier_id, _NO_RATE_SEEN)
        if self._position_memo:
            hot = self._position_hot.get(carrier_id)
            if hot is not None and hot[0] is scenario and hot[1] == seen:
                key = hot[2]
                if key is None:
                    return PositionTable({}, frozenset()), {}
                cached = self._position_cache.get(key)
                if cached is not None:
                    return cached
        company = self._company(carrier_id)
        per_km = company.cost_rub_per_km
        empty_per_km = company.empty_cost_rub_per_km
        if per_km is None or empty_per_km is None:
            if self._position_memo:
                self._position_hot[carrier_id] = (scenario, seen, None)
            return PositionTable({}, frozenset()), {}
        factor = self._rate_factor(carrier_id)
        key = (carrier_id, float(per_km), float(empty_per_km), factor)
        cached = self._position_cache.get(key)
        if cached is None:
            lanes = {
                (origin, dest): PositionLane(
                    weight=float(weight),
                    rate=None if average is None else average * factor,
                    loaded_cost=float(rubles(per_km * scenario.lane(origin, dest).km)),
                    empty_cost=float(rubles(empty_per_km * scenario.lane(origin, dest).km)),
                )
                for (origin, dest), (weight, average) in self._lanes().items()
            }
            table = position_table([city.sim_code for city in scenario.cities], lanes)
            cached = (table, {city: value for city, value in table.values.items() if city in table.rated})
            self._position_cache[key] = cached
        if self._position_memo:
            self._position_hot[carrier_id] = (scenario, seen, key)
        return cached

    def _position_tables(self, carrier_id: str) -> tuple[dict[str, int], dict[str, int]]:
        """Ценность каждого города для этой ТК и его «запасной ход» — уехать порожняком сразу."""
        table, values = self._position_table(carrier_id)
        return values, table.aways

    def _rate_factor(self, carrier_id: str) -> float:
        """Какую долю средней ATI эта ТК ждёт получить за рейс; шаг — сотая.

        Средняя ATI — база цены груза, а не выручка ТК. Как устроена цена и сколько берёт
        экспедитор, ТК не знает. Она начинает с самой средней и уточняет долю по своим сделкам:
        отношение «ставка ТК / средняя ATI направления» (``expected_rate_factor``). Флаг схемы
        «Ценность города по ожидаемой ставке ТК» выключен — 1: ценность города считается по самой
        средней.
        """
        if not self._company(carrier_id).flow.params.position_expected_rate:
            return 1.0
        deals, ratio_sum = self._rate_seen.get(carrier_id, (0, 0.0))
        cached = self._rate_factors.get(carrier_id)
        if cached is not None and cached[0] == deals:
            return cached[1]
        factor = round(expected_rate_factor(deals, ratio_sum), 2)
        self._rate_factors[carrier_id] = (deals, factor)
        return factor

    def _note_deal_rate(self, deal: Deal, cargo: Cargo) -> None:
        """Сделка ТК — наблюдение для ожидаемой ставки: какую долю средней ATI она получила."""
        if deal.carrier_rate_rub is None:
            return
        average = self._lane_average(cargo.origin, cargo.dest)
        if average is None or average <= 0:
            return
        deals, ratio_sum = self._rate_seen.get(deal.carrier_id, (0, 0.0))
        self._rate_seen[deal.carrier_id] = (deals + 1, ratio_sum + float(deal.carrier_rate_rub) / average)

    def _lanes(self) -> dict[tuple[str, str], tuple[int, float | None]]:
        """Направления между городами сценария: (вес потока грузов, средняя ATI или None). За прогон не меняются."""
        if self._position_lanes is None:
            scenario = self.engine.scenario
            found: dict[tuple[str, str], tuple[int, float | None]] = {}
            for origin in scenario.cities:
                for dest in scenario.cities:
                    if origin.sim_code == dest.sim_code:
                        continue
                    average = self.provider.quote(
                        from_city_id=origin.city_id,
                        to_city_id=dest.city_id,
                        body_type="tent",
                        weight_t=scenario.cargo.weight_t,
                    ).usable_average()
                    found[(origin.sim_code, dest.sim_code)] = (
                        self.generator.directions.weight(origin.sim_code, dest.sim_code),
                        None if average is None else float(average),
                    )
            self._position_lanes = found
        return self._position_lanes

    def _lane_average(self, origin: str, dest: str) -> float | None:
        """Средняя ставка ATI по направлению между городами сценария. None — средней нет."""
        lane = self._lanes().get((origin, dest))
        return None if lane is None else lane[1]

    def _position_value(self, carrier_id: str, city: str) -> int | None:
        """Ценность города для этой ТК в рублях. None — оценить нечем."""
        return self._position_values(carrier_id).get(city)

    def _wait_limit(self, carrier_id: str, city: str) -> int:
        """Сколько машина этой ТК может потерять на ожидании груза в городе, ₽: ценность − запасной ход.

        Дороже ждать нет смысла — проще сразу уехать порожняком. Оценки города нет — 0.
        """
        values, aways = self._position_tables(carrier_id)
        if city not in values:
            return 0
        return max(0, values[city] - aways[city])

    def _city_share(self, city: str) -> float:
        """Доля города в числе грузов по направлениям — месячная статистика, та же, что в ценности города.

        Это публичные данные рынка: сколько грузов уходит из города среди всех направлений.
        Весов нет или города нет в статистике — 0.
        """
        cached = self._city_shares.get(city)
        if cached is None:
            directions = self.generator.directions
            total = sum(directions.weights)
            out = sum(
                weight
                for (origin, _dest), weight in zip(directions.pairs, directions.weights, strict=True)
                if origin == city
            )
            cached = out / total if total > 0 else 0.0
            self._city_shares[city] = cached
        return cached

    def _empty_km(self, origin: str, dest: str) -> int:
        if origin == dest:
            return 0
        return self.engine.scenario.lane(origin, dest).km

    def _visible(self, company_id: str) -> list[Cargo]:
        return [cargo for cargo in self.cargos.values() if company_id in cargo.visibility]

    def _carriers_companies(self) -> list[Company]:
        return [company for company in self.engine.scenario.companies if company.kind == "carrier"]

    def _company(self, company_id: str) -> Company:
        # Сценарий неизменяем и при правке заменяется целиком: указатель по имени строится один раз
        # на сценарий. Вызовов — миллионы за прогон, перебор списка на каждом был заметен.
        scenario = self.engine.scenario
        if self._companies_of is not scenario:
            self._companies_of = scenario
            self._companies_by_id = {company.company_id: company for company in scenario.companies}
        return self._companies_by_id[company_id]

    def _company_trucks(self, company_id: str) -> list[TruckRuntime]:
        return [truck for truck in self.engine.trucks.values() if truck.company_id == company_id]

    def _rating(self, observer_id: str, subject_id: str) -> Rating:
        key = (observer_id, subject_id)
        rating = self.ratings.get(key)
        if rating is None:
            rating = Rating()
            self.ratings[key] = rating
        return rating

    def _note_cancel(self, *, canceller: str, other: str, cargo_id: str) -> None:
        """Отмена предварительной сделки: рейтинг отменяющего падает в глазах другой стороны."""
        self._rating(other, canceller).cancels.add(cargo_id)

    def _note_delivery(self, cargo_id: str) -> None:
        """Завершённая перевозка между двумя фирмами учитывается в рейтинге у каждой стороны."""
        deal = self.deals.get(cargo_id)
        if deal is None or deal.customer_id == deal.carrier_id:
            return
        self._rating(deal.customer_id, deal.carrier_id).delivered.add(cargo_id)
        self._rating(deal.carrier_id, deal.customer_id).delivered.add(cargo_id)

    def _score(self, observer_id: str, subject_id: str) -> float:
        """Рейтинг: доля готовности со штрафом за отмены + приращение × доставки.

        Запросы и «Готов» копит экспедитор по ТК. Отмены предварительной сделки пишет
        пострадавшая сторона. Приращение за доставку берётся из настроек наблюдателя.
        Чужой наблюдатель этот счёт не видит.
        """
        rating = self._rating(observer_id, subject_id)
        policy = self._company(observer_id).policy
        delivery_bonus = policy.delivery_rating_increment * len(rating.delivered)
        if rating.requests == 0:
            return delivery_bonus
        effective = rating.accepted - policy.cancel_rating_penalty * len(rating.cancels)
        return max(0.0, effective / rating.requests) + delivery_bonus

    def _schedule_stamp_now(self) -> tuple[object, ...]:
        scenario = self.engine.scenario
        return (
            scenario.day_start,
            scenario.day_end,
            scenario.day_seconds,
            scenario.cargo.expire_days,
            scenario.cargo.ladder_step_hours,
        )

    def _schedules_current(self) -> None:
        stamp = self._schedule_stamp_now()
        if stamp == self._schedule_stamp:
            return
        old_stamp = self._schedule_stamp
        if old_stamp is not None and (stamp[:3] != old_stamp[:3] or stamp[4] != old_stamp[4]):
            # При новом расписании номера прошлых ступеней имеют другой смысл.
            for cargo in self.cargos.values():
                progress = self._ladder_progress.get(cargo.cargo_id)
                if progress is not None and cargo.price_rub is not None:
                    steps = self._elapsed(cargo.created_at, self.engine.clock.now) // self._ladder_step_seconds()
                    progress.steps = progress.base_step = steps
                    progress.base_rub = cargo.price_rub
        self._expire_at.clear()
        self._ladder_due.clear()
        self._schedule_stamp = stamp

    def _arm_cargo(self, cargo: Cargo) -> None:
        """Запомнить конец срока и ближайший будущий шаг лестницы. Повторно груз не вооружается."""
        if cargo.state not in {"new", "searching"} or cargo.cargo_id in self._expire_at:
            return
        now = self.engine.clock.now
        expire_after = self.engine.scenario.cargo.expire_days * self.engine.scenario.day_seconds
        self._expire_at[cargo.cargo_id] = self._later(cargo.created_at, expire_after)
        if cargo.ladder is None:
            return
        step = self._ladder_step_seconds()
        hours = self._elapsed(cargo.created_at, now) // step
        if hours > 0:
            self._apply_ladder(cargo, hours, now=now)
        due = self._later(cargo.created_at, (hours + 1) * step)
        self._ladder_due[cargo.cargo_id] = due if due > now else self._later(now, step)

    def _later(self, moment: datetime, seconds: float) -> datetime:
        day_start, day_end = self.engine.scenario.day_start, self.engine.scenario.day_end
        return add_work(moment, seconds, day_start=day_start, day_end=day_end)

    def _earlier(self, moment: datetime, seconds: float) -> datetime:
        """Момент на столько рабочих секунд раньше."""
        day_start, day_end = self.engine.scenario.day_start, self.engine.scenario.day_end
        return subtract_work(moment, seconds, day_start=day_start, day_end=day_end)

    def _elapsed(self, start: datetime, end: datetime) -> int:
        day_start, day_end = self.engine.scenario.day_start, self.engine.scenario.day_end
        return work_between(start, end, day_start=day_start, day_end=day_end)

    def _day_close(self, moment: datetime) -> datetime:
        day_start, day_end = self.engine.scenario.day_start, self.engine.scenario.day_end
        return day_close(moment, day_start, day_end)

    def _next_morning(self, moment: datetime) -> datetime:
        day_start, day_end = self.engine.scenario.day_start, self.engine.scenario.day_end
        return next_opening(moment, day_start, day_end)

    def _dialogs_allowed(self) -> bool:
        """Новый диалог можно открыть, пока до конца дня больше dialog_cutoff_min."""
        scenario = self.engine.scenario
        now = self.engine.clock.now
        quiet = scenario.dialog_cutoff_min * 60
        return seconds_until_close(now, scenario.day_start, scenario.day_end) > quiet

    def _interrupt_dialogs(self, at: datetime) -> None:
        """В конец дня все открытые диалоги закрываются, живые опросы снимаются."""
        self.day_ends.append(at)
        for offer in self.offers.values():
            if offer.state not in {"sent", "quoted", "ready", "proposed", "agreed"}:
                continue
            self._stop_stall(offer)
            offer.state = "released"
            self._offer_epoch += 1
            offer.reason = "day_end"
            self.closed_at[offer.offer_id] = at
            if offer.conversation_id:
                self.bus.close(offer.conversation_id)
        for conversation in self.bus.conversations.values():
            if conversation.open:
                self.bus.close(conversation.conversation_id)
        self.boards.clear()
        self.stalled.clear()
        morning = self._next_morning(at)
        for negotiation in self.negotiations.values():
            negotiation.collect_until = None
            negotiation.deal_wait_until = None
            negotiation.proposed.clear()
            if negotiation.next_round_at is not None and negotiation.next_round_at <= at:
                negotiation.next_round_at = morning
        self._dirty = True

    def truck_time(self, truck_id: str, now: datetime | None = None) -> tuple[int, int, int]:
        """Рабочие секунды машины со старта прогона до now: с грузом, порожним подгоном и всего.

        С грузом — от начала погрузки до конца выгрузки; подгон — от выезда до прибытия к погрузке
        (у машины, уже стоящей в городе погрузки, его нет). Остальное — простой, в том числе
        ожидание погрузки на месте. Рейсы снятых грузов не входят, будущий путь — тоже.
        """
        start = self.engine.clock.start
        end = self.engine.clock.now if now is None else now
        span = self._elapsed(start, end) if end > start else 0

        def clipped(left: datetime, right: datetime) -> int:
            left = max(left, start)
            right = min(right, end)
            return self._elapsed(left, right) if right > left else 0

        loaded = deadhead = 0
        for plan in self.plans.values():
            if plan.truck_id != truck_id:
                continue
            cargo = self.cargos.get(plan.cargo_id)
            if cargo is not None and cargo.state == "expired":
                continue
            loaded += clipped(plan.load_start, plan.unload_end)
            if plan.arrive_pickup > plan.depart_at:
                deadhead += clipped(plan.depart_at, plan.arrive_pickup)
        loaded = min(loaded, span)
        return loaded, min(deadhead, span - loaded), span


def _last_closed_day(now: datetime, day_end: time) -> date:
    """Последний календарный день МСК, чей конец уже наступил. Ровно ``day_end`` день закрывает."""
    now = now.astimezone(MSK)
    close = datetime.combine(now.date(), day_end, tzinfo=MSK)
    if now >= close:
        return now.date()
    return now.date() - timedelta(days=1)


def _calendar_days(start: date, end: date) -> list[date]:
    if end < start:
        end = start
    days: list[date] = []
    cursor = start
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days
