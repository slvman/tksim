"""Дневной агент ТК1: раз в N симулированных суток подстраивает пять параметров.

Торги, бронирование, часы и себестоимость он не трогает. В 18:00 в день вызова
прогон ждёт ответ (настенные часы), затем прыжок на 08:00 идёт как раньше.
Новые числа действуют с этого утра. Чужие параметры, журналы и себестоимость
в запрос не попадают. Период — ``every_n_days`` (по умолчанию 1, каждый вечер).
"""

from __future__ import annotations

import json
import math
import os
import ssl
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast

import certifi

from tksim.agents.rules import away_tail
from tksim.ledger import daily_fixed_rub
from tksim.money import rubles
from tksim.scenario import TUNING_FIELDS, CarrierTuning, with_company_tuning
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

PARAMETER_LABELS: dict[str, str] = {
    "home_direction_margin": "маржа направления домой",
    "idle_margin_discount": "скидка маржи за простой",
    "chain_surcharge": "надбавка за цепочку не домой",
    "round_trip_margin_pct": "порог пары «в круг», %",
    "concession_step": "шаг уступки",
}

ISOLATION = (
    "Изоляция: ты видишь только компанию ТК1 — её сделки, маржу, порожние километры, "
    "простой, парк, деньги, текущие пять параметров, свои диалоги, историю своих дней "
    "и свои прошлые решения по параметрам. "
    "Параметров, журналов и себестоимости других компаний в этих данных нет. "
    "О других компаниях можно судить только по диалогам ТК1."
)

HISTORY_HINT = (
    "В данных — история последних дней ТК1: прибыль, выручка, гружёные и порожние километры, "
    "простой, число сделок и пять параметров на утро дня. "
    "Там же прошлые решения: было → стало и reasoning на русском, включая дни «без изменений». "
    "Опирайся на эту историю, когда ставишь новые числа."
)

_RESPONSE_KEYS = frozenset([*TUNING_FIELDS, "reasoning"])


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
    tuning: CarrierTuning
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
    before: CarrierTuning
    after: CarrierTuning
    reasoning: str
    unchanged: bool
    reason: str
    seen: DayFacts

    def title(self) -> str:
        if self.unchanged:
            return f"Параметры {self.company_id} на {self.sim_date}: без изменений. {self.reason}"
        return f"Параметры {self.company_id} на {self.sim_date}: {transitions(self.before, self.after)}"

    def detail(self) -> dict[str, Any]:
        outcome, outcome_label = parameter_outcome(self.unchanged, self.reason)
        return {
            "sim_date": self.sim_date,
            "unchanged": self.unchanged,
            "reason": self.reason,
            "reasoning": self.reasoning,
            "transitions": transitions(self.before, self.after),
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
            "changes": [
                {
                    "key": key,
                    "label": PARAMETER_LABELS[key],
                    "before": float(getattr(self.before, key)),
                    "after": float(getattr(self.after, key)),
                }
                for key in TUNING_FIELDS
            ],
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


def transitions(before: CarrierTuning, after: CarrierTuning) -> str:
    parts = [
        f"{PARAMETER_LABELS[key]} {format_param(float(getattr(before, key)))} → {format_param(float(getattr(after, key)))}"
        for key in TUNING_FIELDS
    ]
    return "; ".join(parts)


def parse_patch(text: str) -> ParsedPatch | str:
    """Патч либо русская причина отказа. Лишние и недостающие поля — неверная форма."""
    if not text or not text.strip():
        return "пустой ответ"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "неверная форма ответа"
    if not isinstance(data, dict) or set(data) != _RESPONSE_KEYS:
        return "неверная форма ответа"
    numbers: dict[str, float] = {}
    for key in TUNING_FIELDS:
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return "неверная форма ответа"
        number = float(value)
        if not math.isfinite(number):
            return "неверная форма ответа"
        numbers[key] = number
    reasoning = data["reasoning"]
    if not isinstance(reasoning, str) or not reasoning.strip():
        return "неверная форма ответа"
    return ParsedPatch(tuning=CarrierTuning(**numbers), reasoning=reasoning.strip())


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


def _params_at_start(day: date, journal: list[ParameterDay], live: CarrierTuning) -> dict[str, float]:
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
        return previous.after.as_dict()
    if same is not None:
        return same.before.as_dict()
    return live.as_dict()


def _decision_payload(row: ParameterDay) -> dict[str, Any]:
    return {
        "sim_date": row.sim_date,
        "unchanged": row.unchanged,
        "label": "без изменений" if row.unchanged else "изменены",
        "reasoning": row.reasoning,
        "changes": [
            {
                "key": key,
                "label": PARAMETER_LABELS[key],
                "before": float(getattr(row.before, key)),
                "after": float(getattr(row.after, key)),
            }
            for key in TUNING_FIELDS
        ],
    }


def daily_history(
    sim: WorldSim,
    closed_at: datetime,
    *,
    company_id: str = DAILY_COMPANY,
    history_days: int = DEFAULT_HISTORY_DAYS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Дни и прошлые решения только этой компании. Чужие поля не входят."""
    live = sim._company(company_id).tuning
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
                "parameters": _params_at_start(day, sim.parameter_journal, live),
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
    """Ряды для графика: значение после решения, ровный день и отметка ошибки API."""
    series: list[dict[str, Any]] = []
    for key in TUNING_FIELDS:
        points: list[dict[str, Any]] = []
        for row in rows:
            before = float(getattr(row.before, key))
            after = float(getattr(row.after, key))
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
        series.append({"key": key, "label": PARAMETER_LABELS[key], "points": points})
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
        "parameters": company.tuning.as_dict(),
        "money": {
            "earned_rub": sim.earned_profit(company_id),
            "expected_rub": sim.expected_profit(company_id),
            "day_revenue_rub": day_revenue,
            "day_cost_rub": day_cost,
            "day_profit_rub": day_profit,
            "fixed_day_rub": fixed_day,
            "fixed_month_rub": company.fixed_cost_rub_per_month,
            "cost_rub_per_km": company.cost_rub_per_km,
            "empty_cost_factor": sim.engine.scenario.empty_cost_factor,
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
    # Константы формулы — числа схемы этой компании: на странице алгоритма их можно менять.
    formula = sim._company(company_id).flow.params
    return (
        "Ты настраиваешь только пять параметров компании ТК1, чтобы максимизировать её прибыль: "
        "выручка минус себестоимость гружёного пробега минус себестоимость порожнего пробега "
        "минус дневная доля месячных фиксированных расходов.\n"
        "Ты не назначаешь ставки, не выбираешь машины и не двигаешь рейсы. "
        "Торги, бронирование, часы и себестоимость считает симуляция.\n"
        f"{ISOLATION}\n"
        f"{HISTORY_HINT}\n"
        "Верни JSON ровно с пятью числами и строкой reasoning на русском. "
        "Все пять чисел обязательны, даже если число не меняется. "
        "Ограничений min/max нет. reasoning объясняет всю логику целиком.\n"
        "Числа:\n"
        "- home_direction_margin — маржа направления домой, пункты;\n"
        f"- idle_margin_discount — скидка маржи за простой, пункты за каждые {formula.idle_step_hours:g} часа;\n"
        "- chain_surcharge — надбавка за каждый рейс не домой в хвосте цепочки, пункты;\n"
        "- round_trip_margin_pct — порог общей маржи пары «в круг», проценты, сравнение строгое;\n"
        "- concession_step — шаг уступки в торге, пункты маржи, которые ТК снимает со своего порога при чужом запросе.\n"
        "Формула маржи машины, пункты: направление − скидка простоя + надбавка цепочки, "
        f"затем зажим в {formula.margin_min:g}…{formula.margin_max:g}. "
        f"Направление: домой = home_direction_margin, выезд из дома = {formula.out_direction_margin:g}, "
        f"мимо дома = {formula.pass_direction_margin:g}. "
        f"Скидка простоя = min({formula.idle_discount_cap:g}, "
        f"часы простоя / {formula.idle_step_hours:g} × idle_margin_discount). "
        f"Надбавка цепочки = min({formula.chain_surcharge_cap:g}, рейсы не домой × chain_surcharge). "
        "Чужой запрос и встречная ставка берут эту маржу минус concession_step; шаг уступки не зажимается. "
        "Свой груз и общий лот шаг уступки не используют. "
        "Пара «в круг» проходит, если общая маржа строго больше round_trip_margin_pct. "
        "Исходящее плечо может быть ниже своей себестоимости. Обратное плечо свою покрывает. "
        "Плюсовый рейс убыточным обратным плечом не дополняется. "
        "Новая ставка ₽/км не задаётся: цена — лестница, себестоимость — cost_rub_per_km × километры.\n"
        "Новые числа начнут действовать в 08:00 следующих суток. "
        "Уже идущие рейсы и открытые диалоги не пересчитываются.\n"
        f"Данные ТК1:\n{payload}"
    )


def _response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "tk1_daily_parameters",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "home_direction_margin": {"type": "number"},
                    "idle_margin_discount": {"type": "number"},
                    "chain_surcharge": {"type": "number"},
                    "round_trip_margin_pct": {"type": "number"},
                    "concession_step": {"type": "number"},
                    "reasoning": {"type": "string"},
                },
                "required": [*TUNING_FIELDS, "reasoning"],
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

    def complete(self, prompt: str) -> str:
        key = os.environ.get(API_KEY_ENV, "").strip()
        if not key:
            raise DailyAgentError(f"нет ключа {API_KEY_ENV}")
        cfg = self.config()
        if not isinstance(cfg.model, str) or not cfg.model.strip():
            raise DailyAgentError("не задано имя модели")
        body = {
            "model": cfg.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_tokens,
            "response_format": _response_format(),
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

    def propose(self, sim: WorldSim, closed_at: datetime) -> CarrierTuning | None:
        """Спросить модель, записать строку журнала. Новые числа вернуть, не применяя их.

        ``None`` — параметры не менять. Вызов не длится дольше ``timeout_s``.
        """
        try:
            company = sim._company(self.company_id)
        except (KeyError, StopIteration):
            return None
        before = company.tuning
        facts = day_facts(sim, closed_at, self.company_id)
        if company.kind != "carrier":
            self._record(
                sim, closed_at, before, before, reasoning="дневной агент только у ТК", unchanged=True, seen=facts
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
                raw = _during_daily_call(sim, lambda: self._complete(prompt))
            except DailyAgentError as exc:
                self._record(sim, closed_at, before, before, reasoning=str(exc), unchanged=True, seen=facts)
                return None
        finally:
            sim.daily_call = None
        parsed = parse_patch(raw)
        if isinstance(parsed, str):
            self._record(sim, closed_at, before, before, reasoning=parsed, unchanged=True, seen=facts)
            return None
        self._record(
            sim,
            closed_at,
            before,
            parsed.tuning,
            reasoning=parsed.reasoning,
            unchanged=False,
            seen=facts,
        )
        return parsed.tuning

    def _complete(self, prompt: str) -> str:
        box: dict[str, str | BaseException] = {}

        def run() -> None:
            try:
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
        before: CarrierTuning,
        after: CarrierTuning,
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
            before=before,
            after=after,
            reasoning=reasoning,
            unchanged=unchanged,
            reason=reasoning if unchanged else "",
            seen=seen,
        )
        sim.parameter_journal.append(row)
        sim.engine._log("daily_parameters", {"company_id": self.company_id}, row.stored())


def apply_tuning(sim: WorldSim, company_id: str, tuning: CarrierTuning) -> None:
    """Подменить параметры компании в живом сценарии. Уже построенные рейсы не пересчитываются."""
    scenario = with_company_tuning(sim.engine.scenario, company_id, tuning)
    sim.engine.scenario = scenario
    sim.generator.scenario = scenario
