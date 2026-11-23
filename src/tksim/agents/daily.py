"""Дневной агент ТК1: раз в N симулированных суток подстраивает числа схемы своей компании.

Числа — те же, что на странице алгоритма ТК: параметры формулы маржи, шаг уступки,
порог круга и числа блоков схемы (запас к марже, окно ожидания, пауза). Набор берётся
из схемы компании (``tksim.algorithm.scheme_numbers``): добавили в схему блок с числом —
агент получил ещё одно число. Блоки и связи агент не меняет.

Торги, бронирование, часы и себестоимость он не трогает. В 18:00 в день вызова
прогон ждёт ответ (настенные часы), затем прыжок на 08:00 идёт как раньше.
Новые числа действуют с этого утра и записываются в схему компании. Чужие параметры,
журналы и себестоимость в запрос не попадают. Период — ``every_n_days`` (по умолчанию 1,
каждый вечер).
"""

from __future__ import annotations

import inspect
import json
import math
import os
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast

import certifi

from tksim.agents.rules import away_tail
from tksim.algorithm import (
    BLOCKS,
    DEFAULT_ALGORITHM,
    REASON_CHOICES,
    WAIT,
    WAIT_WINDOW,
    Algorithm,
    AlgorithmError,
    Node,
    Number,
    reachable,
    scheme_numbers,
    with_numbers,
)
from tksim.ledger import daily_fixed_rub
from tksim.money import rubles
from tksim.scenario import CarrierTuning, Company, with_company_algorithm, with_company_tuning
from tksim.sim.planner import idle_since
from tksim.world.clock import MSK, ensure_msk

if TYPE_CHECKING:
    from tksim.sim.runner import WorldSim

DAILY_COMPANY = "ТК1"
DEFAULT_MODEL = "gpt-4.1-mini"
DEFAULT_TEMPERATURE = 0.3
DEFAULT_TIMEOUT_S = 25.0
DEFAULT_MAX_TOKENS = 800
DEFAULT_RETRIES = 1
DEFAULT_HISTORY_DAYS = 7
DEFAULT_EVERY_N_DAYS = 1
API_URL = "https://api.openai.com/v1/chat/completions"
API_KEY_ENV = "OPENAI_API_KEY"
SYSTEM_PROMPT = "Отвечай только JSON по схеме. reasoning — по-русски."
# В запрос не кладём: поток, tools, vision, seed, top_p.
_OMITTED_REQUEST_KEYS = frozenset({"stream", "tools", "tool_choice", "seed", "top_p", "n"})

ISOLATION = (
    "Изоляция: ты видишь только компанию ТК1 — её сделки, маржу, порожние километры, "
    "простой, парк, деньги, текущие числа своей схемы, свои диалоги, историю своих дней "
    "и свои прошлые решения по параметрам. "
    "Параметров, журналов и себестоимости других компаний в этих данных нет. "
    "О других компаниях можно судить только по диалогам ТК1."
)

HISTORY_HINT = (
    "В данных — история последних дней ТК1: прибыль, выручка, гружёные и порожние километры, "
    "простой, число сделок и числа схемы на утро дня. "
    "Там же прошлые решения: было → стало и reasoning на русском, включая дни «без изменений». "
    "Опирайся на эту историю, когда ставишь новые числа."
)

# Числа компании, которыми блок пользуется, пока своё число в нём пусто.
DEFAULT_INHERITED: dict[str, float] = {
    "carrier_offer_window_min": 0.0,
    "carrier_offer_window_max": 20.0,
    "carrier_stall_max_min": 40.0,
}


def inherited_numbers(company: Company) -> dict[str, float]:
    policy = company.policy
    return {
        "carrier_offer_window_min": float(policy.carrier_offer_window_min),
        "carrier_offer_window_max": float(policy.carrier_offer_window_max),
        "carrier_stall_max_min": float(policy.carrier_stall_max_min),
    }


def company_numbers(company: Company) -> tuple[Number, ...]:
    """Числа схемы компании — те же, что на странице её алгоритма, с действующими значениями."""
    return scheme_numbers(company.flow, inherited_numbers(company), tuning=company.tuning.as_dict())


def number_values(company: Company) -> dict[str, float]:
    return {number.key: number.value for number in company_numbers(company)}


@dataclass(frozen=True, slots=True)
class DailyCallConfig:
    """Настройки одного вызова Chat Completions. Ключ в объект не входит."""

    model: str = DEFAULT_MODEL
    temperature: float = DEFAULT_TEMPERATURE
    timeout_s: float = DEFAULT_TIMEOUT_S
    max_tokens: int = DEFAULT_MAX_TOKENS
    retries: int = DEFAULT_RETRIES
    history_days: int = DEFAULT_HISTORY_DAYS

    def wait_s(self) -> float:
        """Сколько ждать настенные часы: попытка плюс повторы 429/5xx."""
        return self.timeout_s * (1 + max(0, self.retries))


class DailyAgentError(Exception):
    """Отказ вызова: параметры не меняются, в журнал пишется причина."""


class ParameterClient(Protocol):
    def complete(self, prompt: str) -> str:
        """Сырой текст ответа модели. Пустая строка и ошибка — отказ."""


@dataclass(frozen=True, slots=True)
class ParsedPatch:
    """Ответ модели: схема компании с новыми числами и сами числа по ключам."""

    algorithm: Algorithm
    values: dict[str, float]
    reasoning: str


@dataclass(frozen=True, slots=True)
class DayFacts:
    """Короткий день, который модель видела в запросе: прибыль, сделки, порожние км, простой."""

    profit_rub: int
    deals: int
    empty_km: int
    idle_hours: float

    def public(self) -> dict[str, Any]:
        return {
            "profit_rub": self.profit_rub,
            "deals": self.deals,
            "empty_km": self.empty_km,
            "idle_hours": self.idle_hours,
        }


def parameter_outcome(unchanged: bool, reason: str) -> tuple[str, str]:
    """Исход дня: применено, «без изменений» или ошибка API."""
    if not unchanged:
        return "applied", "применено"
    if reason.startswith("ошибка API") or reason.startswith("нет ключа"):
        return "api_error", "ошибка API"
    return "unchanged", "без изменений"


@dataclass(frozen=True, slots=True)
class ParameterDay:
    """Строка журнала одного симулированного дня. Пишется и когда числа не менялись."""

    entry_id: int
    company_id: str
    sim_at: datetime
    sim_date: str
    # Числа схемы по ключам: до решения и после. Подписи — на момент решения.
    before: dict[str, float]
    after: dict[str, float]
    labels: dict[str, str]
    reasoning: str
    unchanged: bool
    reason: str
    seen: DayFacts

    def title(self) -> str:
        if self.unchanged:
            return f"Параметры {self.company_id} на {self.sim_date}: без изменений. {self.reason}"
        return f"Параметры {self.company_id} на {self.sim_date}: {transitions(self.before, self.after, self.labels)}"

    def changes(self) -> list[dict[str, Any]]:
        return [
            {
                "key": key,
                "label": self.labels.get(key, key),
                "before": float(self.before.get(key, value)),
                "after": float(value),
            }
            for key, value in self.after.items()
        ]

    def detail(self) -> dict[str, Any]:
        outcome, outcome_label = parameter_outcome(self.unchanged, self.reason)
        return {
            "sim_date": self.sim_date,
            "unchanged": self.unchanged,
            "reason": self.reason,
            "reasoning": self.reasoning,
            "transitions": transitions(self.before, self.after, self.labels),
            "outcome": outcome,
            "outcome_label": outcome_label,
            "seen": self.seen.public(),
        }

    def public(self) -> dict[str, Any]:
        outcome, outcome_label = parameter_outcome(self.unchanged, self.reason)
        return {
            "id": self.entry_id,
            "sim_at": ensure_msk(self.sim_at).isoformat(),
            "sim_date": self.sim_date,
            "unchanged": self.unchanged,
            "reason": self.reason,
            "reasoning": self.reasoning,
            "outcome": outcome,
            "outcome_label": outcome_label,
            "seen": self.seen.public(),
            "changes": self.changes(),
        }

    def stored(self) -> dict[str, Any]:
        payload = self.public()
        payload["company_id"] = self.company_id
        payload["title"] = self.title()
        return payload


def format_param(value: float) -> str:
    if math.isfinite(value) and value == math.trunc(value) and abs(value) < 1e12:
        return str(int(value))
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def transitions(before: Mapping[str, float], after: Mapping[str, float], labels: Mapping[str, str]) -> str:
    """Только изменившиеся числа: «подпись было → стало». Ни одно не изменилось — «числа прежние»."""
    parts = [
        f"{labels.get(key, key)} {format_param(float(before.get(key, value)))} → {format_param(float(value))}"
        for key, value in after.items()
        if float(before.get(key, value)) != float(value)
    ]
    return "; ".join(parts) if parts else "числа прежние"


def parse_patch(text: str, company: Company) -> ParsedPatch | str:
    """Патч либо русская причина отказа.

    В ответе должны быть ровно числа схемы компании и ``reasoning``: лишнее или
    недостающее поле — неверная форма. Число вне своих границ — «неверное значение».
    """
    if not text or not text.strip():
        return "пустой ответ"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "неверная форма ответа"
    numbers = company_numbers(company)
    if not isinstance(data, dict) or set(data) != {*(number.key for number in numbers), "reasoning"}:
        return "неверная форма ответа"
    values: dict[str, float] = {}
    for number in numbers:
        value = data[number.key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "неверная форма ответа"
        if not math.isfinite(float(value)):
            return "неверная форма ответа"
        values[number.key] = float(value)
    reasoning = data["reasoning"]
    if not isinstance(reasoning, str) or not reasoning.strip():
        return "неверная форма ответа"
    try:
        algorithm = with_numbers(company.flow, values, inherited_numbers(company))
    except AlgorithmError as exc:
        return f"неверное значение: {exc}"
    return ParsedPatch(algorithm=algorithm, values=values, reasoning=reasoning.strip())


def _unwrap(value: Any) -> Any:
    return value() if callable(value) else value


def _sim_date(day: date) -> str:
    return day.strftime("%d.%m.%Y")


def _parse_sim_date(text: str) -> date:
    return datetime.strptime(text, "%d.%m.%Y").date()


def _history_dates(sim: WorldSim, closed_at: datetime, history_days: int) -> list[date]:
    end = ensure_msk(closed_at).date()
    start = sim.engine.clock.start.date()
    if history_days <= 0 or end < start:
        return []
    first = end - timedelta(days=history_days - 1)
    if first < start:
        first = start
    days: list[date] = []
    cursor = first
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _day_window(sim: WorldSim, day: date) -> tuple[datetime, datetime]:
    scenario = sim.engine.scenario
    opening = datetime.combine(day, scenario.day_start, tzinfo=MSK)
    close = datetime.combine(day, scenario.day_end, tzinfo=MSK)
    return opening, close


def _km_share(
    sim: WorldSim,
    start: datetime,
    end: datetime,
    opening: datetime,
    close: datetime,
    total_km: int,
) -> float:
    if total_km <= 0:
        return 0.0
    whole = sim._elapsed(start, end)
    left = start if start > opening else opening
    right = end if end < close else close
    part = sim._elapsed(left, right) if right > left else 0
    if whole <= 0:
        return float(total_km) if opening <= start < close else 0.0
    return total_km * part / whole


def _params_at_start(day: date, journal: list[ParameterDay], live: Mapping[str, float]) -> dict[str, float]:
    previous: ParameterDay | None = None
    same: ParameterDay | None = None
    for row in journal:
        try:
            row_day = _parse_sim_date(row.sim_date)
        except ValueError:
            continue
        if row_day < day:
            previous = row
        elif row_day == day and same is None:
            same = row
    if previous is not None:
        return dict(previous.after)
    if same is not None:
        return dict(same.before)
    return dict(live)


def _decision_payload(row: ParameterDay) -> dict[str, Any]:
    return {
        "sim_date": row.sim_date,
        "unchanged": row.unchanged,
        "label": "без изменений" if row.unchanged else "изменены",
        "reasoning": row.reasoning,
        "changes": row.changes(),
    }


def daily_history(
    sim: WorldSim,
    closed_at: datetime,
    *,
    company_id: str = DAILY_COMPANY,
    history_days: int = DEFAULT_HISTORY_DAYS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Дни и прошлые решения только этой компании. Чужие поля не входят."""
    live = number_values(sim._company(company_id))
    opening_days = _history_dates(sim, closed_at, history_days)
    window = {_sim_date(day) for day in opening_days}
    history: list[dict[str, Any]] = []
    for day in opening_days:
        opening, close = _day_window(sim, day)
        idle = 0.0
        for truck in (*sim.engine.trucks.values(), *sim.engine.retired_trucks.values()):
            if truck.company_id != company_id:
                continue
            day_len = sum(
                sim._elapsed(max(start, opening), min(end or close, close))
                for start, end in sim.engine.truck_periods[truck.truck_id]
                if max(start, opening) < min(end or close, close)
            )
            busy = 0
            for binding in truck.bindings:
                left = binding.start if binding.start > opening else opening
                right = binding.end if binding.end < close else close
                if right > left:
                    busy += sim._elapsed(left, right)
            idle += max(0, day_len - busy) / 3600
        loaded = 0.0
        empty = 0.0
        for plan in sim.plans.values():
            owner = sim.engine.trucks.get(plan.truck_id) or sim.engine.retired_trucks.get(plan.truck_id)
            if owner is None or owner.company_id != company_id:
                continue
            empty += _km_share(sim, plan.depart_at, plan.arrive_pickup, opening, close, plan.deadhead_km)
            loaded += _km_share(sim, plan.load_end, plan.arrive_dest, opening, close, plan.loaded_km)
        revenue = 0
        profit = 0
        for entry in sim.ledger:
            if entry.company_id != company_id or entry.sim_at is None:
                continue
            if ensure_msk(entry.sim_at).date() != day:
                continue
            revenue += entry.revenue_rub
            profit += entry.profit_rub
        deals = sum(
            1
            for deal in sim.deals.values()
            if deal.carrier_id == company_id and ensure_msk(deal.created_at).date() == day
        )
        history.append(
            {
                "sim_date": _sim_date(day),
                "profit_rub": profit,
                "revenue_rub": revenue,
                "loaded_km": int(round(loaded)),
                "empty_km": int(round(empty)),
                "idle_hours": round(idle, 3),
                "deals": deals,
                "parameters": _params_at_start(
                    day, [row for row in sim.parameter_journal if row.company_id == company_id], live
                ),
            }
        )
    decisions: list[dict[str, Any]] = []
    for row in sim.parameter_journal:
        if row.company_id != company_id or row.sim_date not in window:
            continue
        decisions.append(_decision_payload(row))
    return history, decisions


def day_facts(sim: WorldSim, closed_at: datetime, company_id: str = DAILY_COMPANY) -> DayFacts:
    """Факты закрываемого дня из той же истории, что уходит в запрос модели."""
    days, _decisions = daily_history(sim, closed_at, company_id=company_id, history_days=1)
    if not days:
        return DayFacts(profit_rub=0, deals=0, empty_km=0, idle_hours=0.0)
    day = days[-1]
    return DayFacts(
        profit_rub=int(day["profit_rub"]),
        deals=int(day["deals"]),
        empty_km=int(day["empty_km"]),
        idle_hours=float(day["idle_hours"]),
    )


def parameter_chart(rows: list[ParameterDay]) -> dict[str, Any]:
    """Ряды для графика: значение после решения, ровный день и отметка ошибки API.

    Ряд — число схемы. Если число появилось или пропало вместе с блоком схемы, в днях
    без него линия ровная: стоит ближайшее известное значение.
    """
    keys: list[str] = []
    labels: dict[str, str] = {}
    for row in reversed(rows):
        for key in row.after:
            if key not in labels:
                keys.append(key)
            labels.setdefault(key, row.labels.get(key, key))
    if rows:
        latest = list(rows[-1].after)
        keys.sort(key=lambda key: (key not in rows[-1].after, latest.index(key) if key in rows[-1].after else 0))
    series: list[dict[str, Any]] = []
    for key in keys:
        known = [(float(row.before.get(key, row.after[key])), float(row.after[key])) for row in rows if key in row.after]
        carried = known[0][0]
        points: list[dict[str, Any]] = []
        for row in rows:
            if key in row.after:
                before = float(row.before.get(key, row.after[key]))
                after = float(row.after[key])
            else:
                before = after = carried
            carried = after
            outcome, _label = parameter_outcome(row.unchanged, row.reason)
            points.append(
                {
                    "sim_date": row.sim_date,
                    "before": before,
                    "value": after,
                    "flat": before == after,
                    "error": outcome == "api_error",
                    "outcome": outcome,
                }
            )
        series.append({"key": key, "label": labels[key], "points": points})
    return {"dates": [row.sim_date for row in rows], "series": series}


def company_view(
    sim: WorldSim,
    closed_at: datetime,
    *,
    company_id: str = DAILY_COMPANY,
    history_days: int = DEFAULT_HISTORY_DAYS,
) -> dict[str, Any]:
    """Только то, что видит эта компания. Чужие параметры, журналы и себестоимость не входят."""
    company = sim._company(company_id)
    closed = ensure_msk(closed_at)
    dates = _history_dates(sim, closed, history_days)
    first = datetime.combine(dates[0] if dates else closed.date(), datetime.min.time(), tzinfo=MSK)
    now = sim.engine.clock.now
    deals: list[dict[str, Any]] = []
    empty_km = 0
    for plan in sim.plans.values():
        truck = sim.engine.trucks.get(plan.truck_id) or sim.engine.retired_trucks.get(plan.truck_id)
        if truck is None or truck.company_id != company_id:
            continue
        empty_km += plan.deadhead_km
    for deal in sorted(sim.deals.values(), key=lambda item: (item.created_at, item.deal_id)):
        if deal.carrier_id != company_id:
            continue
        cargo = sim.cargos.get(deal.cargo_id)
        if cargo is None:
            continue
        stored = sim.plans.get(deal.cargo_id)
        if deal.created_at > closed:
            continue
        if cargo.state == "delivered" and (stored is None or stored.unload_end < first) and deal.created_at < first:
            continue
        deadhead = 0 if stored is None else stored.deadhead_km
        loaded = deal.loaded_cost_rub if deal.loaded_cost_rub is not None else sim._cost(cargo, company_id)
        empty = deal.empty_cost_rub if deal.empty_cost_rub is not None else sim._empty_cost(company_id, deadhead)
        loaded_rub = 0 if loaded is None else loaded
        empty_rub = 0 if empty is None else empty
        if deal.kind == "own_fleet":
            revenue = rubles(deal.customer_price_rub or 0)
        else:
            revenue = rubles(deal.carrier_rate_rub or 0)
        total_cost = loaded_rub + empty_rub
        margin_pct = None if total_cost <= 0 else round((revenue - total_cost) / total_cost * 100, 2)
        deals.append(
            {
                "deal_id": deal.deal_id,
                "cargo_id": deal.cargo_id,
                "kind": deal.kind,
                "origin": cargo.origin,
                "dest": cargo.dest,
                "truck_id": deal.truck_id,
                "customer_id": deal.customer_id,
                "revenue_rub": revenue,
                "loaded_cost_rub": loaded_rub,
                "empty_cost_rub": empty_rub,
                "empty_km": deadhead,
                "margin_pct": margin_pct,
                "created_at": ensure_msk(deal.created_at).isoformat(),
                "recognized": cargo.state == "delivered",
            }
        )
    fleet: list[dict[str, Any]] = []
    idle_total = 0.0
    for truck in sorted(sim.engine.trucks.values(), key=lambda item: item.truck_id):
        if truck.company_id != company_id:
            continue
        since = idle_since(sim.engine, truck)
        hours = sim._elapsed(since, now) / 3600
        idle_total += hours
        ordered = sorted(truck.bindings, key=lambda binding: (binding.end, binding.cargo_id))
        fleet.append(
            {
                "truck_id": truck.truck_id,
                "state": truck.state,
                "city": truck.city,
                "idle_hours": round(hours, 3),
                "away_trips": away_tail([binding.dest for binding in ordered], company.home_city),
            }
        )
    dialogs: list[dict[str, Any]] = []
    for conversation in sim.bus.conversations.values():
        if company_id not in {conversation.forwarder_id, conversation.carrier_id}:
            continue
        messages = []
        for message in sim.bus.messages_in(conversation.conversation_id):
            if message.sim_at is not None and not first <= ensure_msk(message.sim_at) <= closed:
                continue
            messages.append(
                {
                    "sender": message.sender,
                    "text": message.text[:2000],
                    "text_truncated": len(message.text) > 2000,
                    "sim_at": None if message.sim_at is None else ensure_msk(message.sim_at).isoformat(),
                }
            )
        if not messages:
            continue
        dialogs.append(
            {
                "conversation_id": conversation.conversation_id,
                "cargo_id": conversation.cargo_id,
                "forwarder_id": conversation.forwarder_id,
                "carrier_id": conversation.carrier_id,
                "messages": messages[-20:],
                "omitted_messages": max(0, len(messages) - 20),
            }
        )
    dialogs.sort(key=lambda row: row["messages"][-1]["sim_at"] or "")
    day_revenue = 0
    day_cost = 0
    day_profit = 0
    for entry in sim.ledger:
        if entry.company_id != company_id or entry.sim_at is None:
            continue
        if ensure_msk(entry.sim_at).date() != closed.date():
            continue
        day_revenue += entry.revenue_rub
        day_cost += entry.cost_rub
        day_profit += entry.profit_rub
    fixed_day = daily_fixed_rub(company.fixed_cost_rub_per_month, closed.year, closed.month)
    days, decisions = daily_history(sim, closed_at, company_id=company_id, history_days=history_days)
    deals, omitted_deals = _bounded_details(deals, 20_000)
    dialogs, omitted_dialogs = _bounded_details(dialogs, 40_000)
    return {
        "company_id": company_id,
        "sim_date": closed.strftime("%d.%m.%Y"),
        "objective": (
            "Максимизировать прибыль ТК1: выручка минус себестоимость гружёного пробега "
            "минус себестоимость порожнего пробега минус дневная доля месячных фиксированных расходов."
        ),
        "isolation": ISOLATION,
        "history": days,
        "decisions": decisions,
        "parameters": number_values(company),
        "money": {
            "earned_rub": sim.earned_profit(company_id),
            "expected_rub": sim.expected_profit(company_id),
            "day_revenue_rub": day_revenue,
            "day_cost_rub": day_cost,
            "day_profit_rub": day_profit,
            "fixed_day_rub": fixed_day,
            "fixed_month_rub": company.fixed_cost_rub_per_month,
            "cost_rub_per_km": company.cost_rub_per_km,
            "empty_cost_rub_per_km": company.empty_cost_rub_per_km,
        },
        "fleet": fleet,
        "idle_hours_total": round(idle_total, 3),
        "empty_km": empty_km,
        "deals": deals,
        "dialogs": dialogs,
        "detail_window_start": first.isoformat(),
        "omitted": {"deals": omitted_deals, "dialogs": omitted_dialogs},
    }


MAX_PROMPT_DATA_CHARS = 100_000


def _bounded_details(rows: list[dict[str, Any]], budget: int) -> tuple[list[dict[str, Any]], int]:
    kept: list[dict[str, Any]] = []
    used = 0
    for row in reversed(rows):
        size = len(json.dumps(row, ensure_ascii=False))
        if used + size > budget:
            continue
        kept.append(row)
        used += size
    return list(reversed(kept)), len(rows) - len(kept)


def build_prompt(
    sim: WorldSim,
    closed_at: datetime,
    *,
    company_id: str = DAILY_COMPANY,
    history_days: int = DEFAULT_HISTORY_DAYS,
) -> str:
    data = company_view(sim, closed_at, company_id=company_id, history_days=history_days)
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    # Итоги и параметры сохраняются полностью. При огромной истории удаляем старые детали,
    # явно сообщая модели, сколько строк не вошло; бюджет не зависит от длины прогона.
    for key in ("dialogs", "deals", "decisions", "fleet", "history"):
        while len(payload) > MAX_PROMPT_DATA_CHARS and data[key]:
            count = max(1, len(data[key]) // 2)
            del data[key][:count]
            data["omitted"][key] = data["omitted"].get(key, 0) + count
            payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    company = sim._company(company_id)
    numbers = company_numbers(company)
    return (
        "Ты настраиваешь числа схемы, по которой компания ТК1 отвечает на ставки экспедиторов, "
        "и числа формулы маржи её машин, чтобы максимизировать её прибыль: "
        "выручка минус себестоимость гружёного пробега минус себестоимость порожнего пробега "
        "минус дневная доля месячных фиксированных расходов.\n"
        "Ты не назначаешь ставки, не выбираешь машины и не двигаешь рейсы. "
        "Блоки схемы и связи между ними ты тоже не меняешь — только числа. "
        "Торги, бронирование, часы и себестоимость считает симуляция.\n"
        f"{ISOLATION}\n"
        f"{HISTORY_HINT}\n"
        f"Верни JSON ровно с этими числами ({len(numbers)}) и строкой reasoning на русском. "
        "Все числа обязательны, даже если число не меняется. "
        "Число вне своих границ — отказ: в этот день не изменится ничего. "
        "reasoning объясняет всю логику целиком.\n"
        "Числа (ключ — что это; границы; сейчас):\n"
        f"{numbers_text(numbers)}"
        "Формула маржи машины, пункты: направление − скидка простоя + надбавка цепочки, "
        "затем зажим в margin_min…margin_max. "
        "Направление: домой = home_direction_margin, выезд из дома = out_direction_margin, "
        "мимо дома = pass_direction_margin. "
        "Скидка простоя = min(idle_discount_cap, часы простоя / idle_step_hours × idle_margin_discount). "
        "Надбавка цепочки = min(chain_surcharge_cap, рейсы не домой × chain_surcharge). "
        "Чужой запрос и встречная ставка берут эту маржу минус concession_step; шаг уступки не зажимается. "
        "Свой груз и общий лот шаг уступки не используют. "
        "У каждого города есть ценность: сколько в среднем заработает машина, которая в нём освободилась "
        "(по средним ставкам ATI, числу грузов на направлениях и ₽/км ТК). Поправка плеча = "
        "position_value_share_pct процентов разницы «ценность города выгрузки − ценность города, "
        "где машина стоит». Ставка плеча сравнивается с порогом вместе с поправкой, а названная ставка "
        "на поправку ниже: рейс в город хуже нынешнего дорожает, рейс в город лучше — дешевеет. "
        "0 — поправки нет. "
        "Поправка на скопление машин: из ценности города на момент, когда машина там окажется, "
        "вычитается стоимость ожидания груза — ожидаемые рабочие дни × wait_day_cost рублей, не "
        "больше разницы с «уехать порожняком сразу». Дни считаются по своим машинам без следующего "
        "рейса, которые будут в городе раньше, по известным ТК грузам из города и по темпу своих "
        "сделок, разложенному по городам статистикой направлений. "
        "Рейс в город, где уже ждут свои машины, дорожает, рейс оттуда дешевеет. 0 — очередь не считается. "
        "Ценность города считается по ставке, которую ТК ждёт получить, а не по самой средней ATI: "
        "средняя × доля, которая начинается с единицы и уточняется своими сделками (флаг схемы, не число). "
        "Машине без следующего рейса ТК сама ищет продолжение (блок «Искать продолжение»): называет "
        "экспедиторам свою ставку по запомненным грузам, которые машина успевает взять, если ставка "
        "ниже уже названной по этому грузу и не выше средней ATI больше чем на число блока; "
        "экспедитор запоминает её как встречную ТК. "
        "Пара «в круг» проходит, если общая маржа строго больше round_trip_margin_pct; "
        "ставки плеч входят в неё вместе с поправками. "
        "Кроме того, весь маршрут пары должен давать не меньше route_day_min рублей на машино-день: "
        "ставки двух рейсов минус себестоимость обоих гружёных плеч и обоих порожних подгонов, плюс "
        "поправка на ценность конечного города, делённые на сутки от момента, когда машина свободна, "
        "до конца выгрузки второго рейса. 0 — нормы нет. Норма полная у машины, которая только что "
        "освободилась или ещё в рейсе, и снижается линейно до нуля за route_day_wait_hours рабочих часов "
        "её простоя (0 — не снижается). Из нескольких вариантов круга ТК берёт тот, "
        "что даёт больше на машино-день, при близком результате — с меньшей долей порожнего пробега. "
        "Исходящее плечо может быть ниже своей себестоимости. Обратное плечо свою покрывает "
        "вместе с поправкой: из города хуже в город лучше оно может быть ниже себестоимости. "
        "Иначе плюсовый рейс убыточным обратным плечом не дополняется. "
        "Второе плечо сравнивается с альтернативами — остаться ждать другой груз в городе выгрузки "
        "первого плеча или уехать оттуда порожняком: его ставка с поправкой должна покрывать его "
        "себестоимость. Сверх этого действует second_leg_profit_lift_pct — дополнительное ограничение, "
        "по умолчанию 0: прибыль круга ≥ прибыль без плеча × (1 + процент/100). "
        "Это настройка компании рядом с себестоимостью, не число схемы. "
        "Новая ставка ₽/км не задаётся: цена — лестница, себестоимость — cost_rub_per_km × километры.\n"
        f"{scheme_outline(company)}"
        "Новые числа начнут действовать в 08:00 следующих суток и запишутся в схему компании. "
        "Уже идущие рейсы и открытые диалоги не пересчитываются.\n"
        f"Данные ТК1:\n{payload}"
    )


def numbers_text(numbers: Sequence[Number]) -> str:
    """Список чисел для подсказки: ключ, смысл, границы, текущее значение. Затем связи между числами."""
    lines: list[str] = []
    for number in numbers:
        parts = [f"- {number.key} — {number.label}."]
        if number.hint:
            parts.append(number.hint)
        bounds = number.bounds()
        if bounds:
            parts.append(f"{bounds[0].upper()}{bounds[1:]}.")
        parts.append(f"Сейчас {format_param(number.value)}.")
        lines.append(" ".join(parts))
    keys = {number.key for number in numbers}
    if {"margin_min", "margin_max"} <= keys:
        lines.append("- margin_min не больше margin_max.")
    for number in numbers:
        if number.node_id is not None and number.param == "min" and f"{number.node_id}__max" in keys:
            lines.append(f"- {number.key} не больше {number.node_id}__max.")
    return "".join(f"{line}\n" for line in lines)


_REASON_RU = dict(REASON_CHOICES)


def _number_keys(node: Node) -> list[str]:
    return [f"{node.node_id}__{spec.key}" for spec in node.block.params if spec.numeric]


def _named(node: Node) -> str:
    """Блок в тексте схемы. Своя подпись — вместе с типом блока, чтобы модель знала, что он делает."""
    if node.title:
        return f"«{node.title}» (блок «{node.block.title}»)"
    return f"«{node.block.title}»"


def _outcome(node: Node | None) -> str:
    if node is None:
        return "выход не подключён"
    kind = node.type
    if node.block.group == "check":
        return _named(node)
    if kind == "ready":
        return "ответ «Готов»"
    if kind == "confirm":
        return "подтверждение рейса"
    if kind == "decline":
        return f"отказ ({_REASON_RU.get(str(node.param('reason')), 'по ситуации')})"
    if kind == WAIT:
        if node.param("mode") == WAIT_WINDOW:
            return f"ждать окно от {node.node_id}__min до {node.node_id}__max минут"
        return f"пауза не дольше {node.node_id}__limit минут"
    return _named(node)


def scheme_outline(company: Company) -> str:
    """Схема ответа компании словами: входы, проверки с выходами «да / нет», исходы.

    Это та же схема, что на странице алгоритма. Модель видит, где стоит каждое число.
    """
    flow = company.flow
    live = reachable(flow)
    lines = ["Схема, по которой ТК1 отвечает на ставку экспедитора (её числа — в списке выше):"]
    for entry_type in ("price_request", "start", "proposal"):
        entry = flow.entry(entry_type)
        if entry is None:
            continue
        lines.append(f"Вход {_named(entry)}:")
        queue = [flow.follow(entry, "next")]
        seen: set[str] = set()
        while queue:
            node = queue.pop(0)
            if node is None or node.node_id in seen:
                continue
            seen.add(node.node_id)
            if node.type == WAIT:
                after = flow.follow(node, "next")
                lines.append(f"- {_outcome(node)}: далее → {_outcome(after)}.")
                queue = [after, *queue]
                continue
            if node.block.group == "action" and node.block.ports:
                # Действие с выходом «далее»: решение идёт дальше, как после ожидания.
                after = flow.follow(node, "next")
                lines.append(f"- {_named(node)}: далее → {_outcome(after)}.")
                queue = [after, *queue]
                continue
            if node.block.group != "check":
                if not seen - {node.node_id}:
                    lines.append(f"- сразу: {_outcome(node)}.")
                continue
            keys = _number_keys(node)
            number = f" (число {', '.join(keys)})" if keys else ""
            yes, no = flow.follow(node, "yes"), flow.follow(node, "no")
            lines.append(f"- {_named(node)}{number}: да → {_outcome(yes)}; нет → {_outcome(no)}.")
            queue = [yes, no, *queue]
    kinds: list[str] = []
    for node in flow.nodes:
        if node.node_id in live and node.block.opens is None and node.type not in kinds:
            kinds.append(node.type)
    if kinds:
        lines.append("Что делают блоки:")
        lines.extend(f"- «{flow_block.title}» — {flow_block.hint}" for flow_block in (BLOCKS[kind] for kind in kinds))
    return "".join(f"{line}\n" for line in lines)


def _response_format(numbers: Sequence[Number] | None = None) -> dict[str, Any]:
    """Строгая схема ответа: ровно числа схемы компании и reasoning. Без списка — числа встроенной схемы."""
    if numbers is None:
        numbers = scheme_numbers(DEFAULT_ALGORITHM, DEFAULT_INHERITED)
    properties: dict[str, Any] = {
        number.key: {"type": "integer" if number.integer else "number", "description": number.label}
        for number in numbers
    }
    properties["reasoning"] = {"type": "string"}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "tk1_daily_parameters",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": properties,
                "required": [*(number.key for number in numbers), "reasoning"],
            },
        },
    }


def _retriable(code: int) -> bool:
    return code == 429 or 500 <= code <= 599


class OpenAIParameterClient:
    """Chat Completions. Ключ только из окружения, в журнал и в репозиторий не пишется."""

    def __init__(
        self,
        *,
        config: DailyCallConfig | Callable[[], DailyCallConfig] | None = None,
        model: str | Callable[[], str] | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._config = config
        self._model = model
        self._timeout_s = timeout_s

    def config(self) -> DailyCallConfig:
        if self._config is not None:
            return cast(DailyCallConfig, _unwrap(self._config))
        model = DEFAULT_MODEL if self._model is None else cast(str, _unwrap(self._model))
        timeout_s = DEFAULT_TIMEOUT_S if self._timeout_s is None else self._timeout_s
        return DailyCallConfig(model=model, timeout_s=timeout_s)

    def complete(self, prompt: str, response_format: dict[str, Any] | None = None) -> str:
        """``response_format`` — строгая схема ответа под числа компании; без неё — под встроенную схему."""
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise DailyAgentError(f"нет ключа {API_KEY_ENV}")
        cfg = self.config()
        if not isinstance(cfg.model, str) or not cfg.model.strip():
            raise DailyAgentError("не задано имя модели")
        schema = _response_format() if response_format is None else response_format
        # Базовый бюджет рассчитан на встроенную схему. Длинные имена и новые
        # обязательные числа требуют места в JSON независимо от длины reasoning.
        def response_size(fmt: dict[str, Any]) -> int:
            keys = fmt.get("json_schema", {}).get("schema", {}).get("required", [])
            return len(json.dumps(dict.fromkeys(keys, 0), ensure_ascii=True))

        extra = max(0, response_size(schema) - response_size(_response_format()))
        body = {
            "model": cfg.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens + extra,
            "response_format": schema,
        }
        request = urllib.request.Request(
            API_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            method="POST",
        )
        attempts = 1 + max(0, cfg.retries)
        last: DailyAgentError | None = None
        # Системный store Python на macOS часто без корней CA; certifi уже в зависимостях.
        context = ssl.create_default_context(cafile=certifi.where())
        for attempt in range(attempts):
            try:
                with urllib.request.urlopen(request, timeout=cfg.timeout_s, context=context) as response:
                    return _message_text(response.read().decode("utf-8"))
            except TimeoutError as exc:
                raise DailyAgentError("таймаут") from exc
            except urllib.error.HTTPError as exc:
                try:
                    exc.read()
                except Exception:
                    pass
                last = DailyAgentError(f"ошибка API ({exc.code})")
                last.__cause__ = exc
                if _retriable(exc.code) and attempt + 1 < attempts:
                    continue
                raise last from exc
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, TimeoutError):
                    raise DailyAgentError("таймаут") from exc
                reason = str(exc.reason)
                if "CERTIFICATE_VERIFY_FAILED" in reason:
                    raise DailyAgentError("ошибка SSL") from exc
                raise DailyAgentError("ошибка API") from exc
        assert last is not None
        raise last


def _message_text(raw: str) -> str:
    if not raw.strip():
        raise DailyAgentError("пустой ответ")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DailyAgentError("ошибка API") from exc
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise DailyAgentError("пустой ответ")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise DailyAgentError("пустой ответ")
    content = message.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise DailyAgentError("пустой ответ")
    return content


def _during_daily_call(sim: WorldSim, run: Callable[[], str]) -> str:
    """Сеть снаружи замка сессии, если страница повесила крюк. Иначе вызов как есть."""
    hook = sim.during_daily_call
    if hook is None:
        return run()
    return hook(run)


class DailyParameterAgent:
    """Вызов в конец дня раз в ``every_n_days`` симулированных суток. По умолчанию — только ТК1."""

    def __init__(
        self,
        client: ParameterClient,
        *,
        company_id: str = DAILY_COMPANY,
        timeout_s: float | Callable[[], float] = DEFAULT_TIMEOUT_S,
        history_days: int | Callable[[], int] = DEFAULT_HISTORY_DAYS,
        every_n_days: int | Callable[[], int] = DEFAULT_EVERY_N_DAYS,
    ) -> None:
        self._client = client
        self.company_id = company_id
        self._timeout_s = timeout_s
        self._history_days = history_days
        self._every_n_days = every_n_days
        self._seq = 0
        # Клиенту с параметром response_format уходит схема ответа под числа компании.
        self._formatted = "response_format" in inspect.signature(client.complete).parameters

    @property
    def timeout_s(self) -> float:
        return float(_unwrap(self._timeout_s))

    @property
    def history_days(self) -> int:
        return int(_unwrap(self._history_days))

    @property
    def every_n_days(self) -> int:
        """Период вызова в симулированных сутках. Неположительное не хранится; здесь страхуем 1."""
        value = int(_unwrap(self._every_n_days))
        return value if value > 0 else DEFAULT_EVERY_N_DAYS

    def is_due(self, closed_at: datetime, start: datetime) -> bool:
        """Нужен ли вызов в этот конец дня: индекс суток от старта часов по модулю N."""
        n = self.every_n_days
        index = (ensure_msk(closed_at).date() - ensure_msk(start).date()).days
        if index < 0:
            return False
        return index % n == 0

    def propose(self, sim: WorldSim, closed_at: datetime) -> Algorithm | None:
        """Спросить модель, записать строку журнала. Схему с новыми числами вернуть, не применяя её.

        ``None`` — числа не менять. Вызов не длится дольше ``timeout_s``.
        """
        try:
            company = sim._company(self.company_id)
        except (KeyError, StopIteration):
            return None
        numbers = company_numbers(company)
        before = {number.key: number.value for number in numbers}
        labels = {number.key: number.label for number in numbers}
        facts = day_facts(sim, closed_at, self.company_id)
        if company.kind != "carrier":
            self._record(
                sim,
                closed_at,
                before,
                before,
                labels,
                reasoning="дневной агент только у ТК",
                unchanged=True,
                seen=facts,
            )
            return None
        prompt = build_prompt(
            sim,
            closed_at,
            company_id=self.company_id,
            history_days=self.history_days,
        )
        # Флаг жив только на время сети: снимок в этот момент показывает 18:00 и «модель считает».
        sim.daily_call = {
            "company_id": self.company_id,
            "sim_date": ensure_msk(closed_at).strftime("%d.%m.%Y"),
        }
        try:
            try:
                raw = _during_daily_call(sim, lambda: self._complete(prompt, _response_format(numbers)))
            except DailyAgentError as exc:
                self._record(sim, closed_at, before, before, labels, reasoning=str(exc), unchanged=True, seen=facts)
                return None
        finally:
            sim.daily_call = None
        parsed = parse_patch(raw, company)
        if isinstance(parsed, str):
            self._record(sim, closed_at, before, before, labels, reasoning=parsed, unchanged=True, seen=facts)
            return None
        self._record(
            sim,
            closed_at,
            before,
            parsed.values,
            labels,
            reasoning=parsed.reasoning,
            unchanged=False,
            seen=facts,
        )
        return parsed.algorithm

    def _complete(self, prompt: str, response_format: dict[str, Any]) -> str:
        box: dict[str, str | BaseException] = {}

        def run() -> None:
            try:
                if self._formatted:
                    box["value"] = cast(Any, self._client).complete(prompt, response_format)
                else:
                    box["value"] = self._client.complete(prompt)
            except Exception as exc:
                box["error"] = exc

        worker = threading.Thread(target=run, name="tk1-daily-agent", daemon=True)
        worker.start()
        worker.join(self.timeout_s)
        if worker.is_alive():
            raise DailyAgentError("таймаут")
        error = box.get("error")
        if isinstance(error, DailyAgentError):
            raise error
        if isinstance(error, BaseException):
            raise DailyAgentError("ошибка API") from error
        value = box.get("value")
        if not isinstance(value, str) or not value.strip():
            raise DailyAgentError("пустой ответ")
        return value

    def _record(
        self,
        sim: WorldSim,
        closed_at: datetime,
        before: dict[str, float],
        after: dict[str, float],
        labels: dict[str, str],
        *,
        reasoning: str,
        unchanged: bool,
        seen: DayFacts,
    ) -> None:
        self._seq += 1
        moment = ensure_msk(closed_at)
        row = ParameterDay(
            entry_id=self._seq,
            company_id=self.company_id,
            sim_at=moment,
            sim_date=moment.strftime("%d.%m.%Y"),
            before=dict(before),
            after=dict(after),
            labels=dict(labels),
            reasoning=reasoning,
            unchanged=unchanged,
            reason=reasoning if unchanged else "",
            seen=seen,
        )
        sim.parameter_journal.append(row)
        sim.engine._log("daily_parameters", {"company_id": self.company_id}, row.stored())


def apply_tuning(sim: WorldSim, company_id: str, tuning: CarrierTuning) -> None:
    """Подменить пять чисел порога компании в живом сценарии и в её схеме. Рейсы не пересчитываются."""
    scenario = with_company_tuning(sim.engine.scenario, company_id, tuning)
    sim.engine.scenario = scenario
    sim.generator.scenario = scenario


def apply_scheme(sim: WorldSim, company_id: str, algorithm: Algorithm) -> None:
    """Схема с новыми числами: в живой сценарий и, если прогон ведёт страница, в сохранённый вариант ТК.

    Уже построенные рейсы не пересчитываются.
    """
    scenario = with_company_algorithm(sim.engine.scenario, company_id, algorithm)
    sim.engine.scenario = scenario
    sim.generator.scenario = scenario
    if sim.scheme_applied is not None:
        sim.scheme_applied(company_id, algorithm)
