"""Ряды и счётчики для графиков дашборда: плитки вкладки «Сейчас», диаграмма парка, вкладка «Итоги».

Ряды идут по календарным дням МСК от старта часов до текущего дня включительно.
Последний день не закончен: страница помечает его сама.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time, timedelta
from typing import Any

from tksim.bus.local import Conversation
from tksim.cargo.ladder import raise_ceiling_rub, unclaimed_max_raise_pct
from tksim.sim.planner import TripPlan
from tksim.sim.runner import WorldSim
from tksim.sim.types import Offer
from tksim.world.clock import MSK
from tksim.world.movement import work_between

# Окно диаграммы парка с запасом: страница рисует 3 дня назад и 2 вперёд от своих часов.
FLEET_BACK = timedelta(days=4)
FLEET_AHEAD = timedelta(days=3)
# Опрос ещё идёт: ТК не ответило или стороны не закончили сделку.
_OPEN_OFFER = frozenset({"ask_price", "quoted", "sent", "ready", "proposed", "agreed"})
# Причины отказа ТК, которые панель «Итоги» показывает отдельно. Остальные причины в эти три не входят.
_REFUSAL_REASONS = ("low_rate", "late", "no_truck")


def build_stats(sim: WorldSim, now: datetime) -> dict[str, Any]:
    start = sim.engine.clock.start.astimezone(MSK)
    days = _days(start.date(), now.astimezone(MSK).date())
    index = {day: position for position, day in enumerate(days)}
    return {
        "start": start.isoformat(),
        "days": [day.isoformat() for day in days],
        "cargos": _cargo_series(sim, index, len(days)),
        "companies": _company_series(sim, index, len(days)),
        "fixed_ref_rub": _fixed_reference(sim, index, len(days)),
        "offers": _offer_outcomes(sim),
        "ratings": _ratings(sim),
        "ladder": _ladder(sim),
        "dialogs": _dialog_stats(sim),
        "fleet": _fleet(sim, now),
    }


def _days(first: date, last: date) -> list[date]:
    if last < first:
        last = first
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def _slot(index: dict[date, int], moment: datetime | None) -> int | None:
    if moment is None:
        return None
    return index.get(moment.astimezone(MSK).date())


def _cargo_series(sim: WorldSim, index: dict[date, int], size: int) -> dict[str, list[int]]:
    """Сколько грузов появилось, доставлено и снято в каждый день. Доставка — конец выгрузки по плану."""
    created = [0] * size
    delivered = [0] * size
    expired = [0] * size
    for cargo in sim.cargos.values():
        slot = _slot(index, cargo.created_at)
        if slot is not None:
            created[slot] += 1
        if cargo.state == "delivered":
            plan = sim.plans.get(cargo.cargo_id)
            slot = _slot(index, plan.unload_end if plan is not None else cargo.updated_at)
            if slot is not None:
                delivered[slot] += 1
        elif cargo.state == "expired":
            slot = _slot(index, cargo.updated_at)
            if slot is not None:
                expired[slot] += 1
    return {"created": created, "delivered": delivered, "expired": expired}


def _company_series(sim: WorldSim, index: dict[date, int], size: int) -> list[dict[str, Any]]:
    """Накопленный итог на конец дня и разбивка признанной прибыли: выручка, себестоимость, постоянные."""
    rows = []
    for company in sim.engine.scenario.companies:
        # earned_profit дописывает постоянные за уже кончившиеся дни — ряд с ним сходится.
        earned = sim.earned_profit(company.company_id)
        daily = [0] * size
        revenue = cost = fixed = 0
        for entry in sim.ledger:
            if entry.company_id != company.company_id or not entry.recognized:
                continue
            slot = _slot(index, entry.sim_at)
            if slot is not None:
                daily[slot] += entry.profit_rub
            if entry.cost_kind == "fixed_day":
                fixed += entry.cost_rub
            else:
                revenue += entry.revenue_rub
                cost += entry.cost_rub
        cumulative = []
        running = 0
        for value in daily:
            running += value
            cumulative.append(running)
        rows.append(
            {
                "id": company.company_id,
                "earned_rub": earned,
                "revenue_rub": revenue,
                "cost_rub": cost,
                "fixed_rub": fixed,
                "margin_rub": revenue - cost,
                "cum_rub": cumulative,
            }
        )
    return rows


def _fixed_reference(sim: WorldSim, index: dict[date, int], size: int) -> list[int] | None:
    """Только списанные постоянные расходы. Общая линия есть лишь при одинаковой истории компаний."""
    # Проводка появляется в конце дня; незакрытый день в линии не падает. Настройки прошлые дни не меняют.
    daily = {company.company_id: [0] * size for company in sim.engine.scenario.companies}
    for entry in sim.ledger:
        if not entry.recognized or entry.cost_kind != "fixed_day" or entry.company_id not in daily:
            continue
        slot = _slot(index, entry.sim_at)
        if slot is not None:
            daily[entry.company_id][slot] -= entry.cost_rub
    common = next(iter(daily.values()), None)
    if common is None or any(series != common for series in daily.values()):
        return None
    line = []
    running = 0
    for value in common:
        running += value
        line.append(running)
    return line


def _offer_outcomes(sim: WorldSim) -> dict[str, dict[str, int]]:
    """Исход каждого опроса экспедитора: причина отказа, подтверждение, снятие или «ещё идёт»."""
    outcomes: dict[str, Counter[str]] = {}
    for offer in sim.offers.values():
        if offer.state == "declined":
            key = offer.reason or "declined"
        elif offer.state in _OPEN_OFFER:
            key = "open"
        else:
            key = offer.state
        outcomes.setdefault(offer.forwarder_id, Counter())[key] += 1
    return {company: dict(counts) for company, counts in sorted(outcomes.items())}


def _dialog_stats(sim: WorldSim) -> dict[str, Any]:
    """Диалоги шины: сколько всего, открытых и закрытых, со сделкой и без, отказы, реплики.

    Со сделкой — диалог экспедитора и ТК, которые заключили перевозку этого груза
    (тот же отбор, что фильтр «Сделка» в панели диалогов). Свой парк диалог не ведёт.
    Закрыты без сделки — остальные закрытые, в том числе чужая пара по грузу со сделкой.
    Причина отказа — у закрытого диалога без этой сделки, если опрос закрыт отказом
    ``low_rate``, ``late`` или ``no_truck``. Несколько разных причин у одного диалога
    не выбираются. Реплики — сохранённые сообщения; среднего нет, пока диалогов нет.
    """
    by_conversation: dict[str, list[Offer]] = {}
    for offer in sim.offers.values():
        if offer.conversation_id:
            by_conversation.setdefault(offer.conversation_id, []).append(offer)
    total = open_count = closed = with_deal = closed_without = messages = 0
    refusals = {reason: 0 for reason in _REFUSAL_REASONS}
    for conversation in sim.bus.conversations.values():
        total += 1
        dealt = _conversation_has_deal(sim, conversation)
        thread = len(sim.bus.messages_in(conversation.conversation_id))
        messages += thread
        if conversation.open:
            open_count += 1
        else:
            closed += 1
            if not dealt:
                closed_without += 1
                linked = by_conversation.get(conversation.conversation_id)
                reason = _conversation_refusal(linked) if linked else None
                if reason is not None:
                    refusals[reason] += 1
        if dealt:
            with_deal += 1
    return {
        "total": total,
        "open": open_count,
        "closed": closed,
        "with_deal": with_deal,
        "closed_without_deal": closed_without,
        "refusals": refusals,
        "messages": messages,
        "avg_replies": (messages / total) if total else None,
    }


def _conversation_has_deal(sim: WorldSim, conversation: Conversation) -> bool:
    deal = sim.deals.get(conversation.cargo_id)
    if deal is None or deal.kind != "carriage":
        return False
    return conversation.carrier_id == deal.carrier_id and conversation.forwarder_id == deal.customer_id


def _conversation_refusal(offers: list[Offer]) -> str | None:
    reasons = {offer.reason for offer in offers if offer.state == "declined" and offer.reason in _REFUSAL_REASONS}
    if len(reasons) == 1:
        return next(iter(reasons))
    return None


def _ratings(sim: WorldSim) -> list[dict[str, Any]]:
    rows = []
    for (observer, subject), rating in sorted(sim.ratings.items()):
        if rating.requests == 0 and not rating.cancels and not rating.delivered:
            continue
        rows.append(
            {
                "observer": observer,
                "subject": subject,
                "requests": rating.requests,
                "accepted": rating.accepted,
                "cancels": len(rating.cancels),
                "delivered": len(rating.delivered),
                "score": sim._score(observer, subject),
            }
        )
    return rows


def _ladder(sim: WorldSim) -> dict[str, int | float]:
    """Живые грузы на лестнице ставки и сколько из них уже упёрлись в свой потолок."""
    params = sim.engine.scenario.cargo
    climbing = 0
    ceiling = 0
    for cargo in sim.cargos.values():
        if cargo.state not in {"new", "searching"} or cargo.ladder is None or cargo.price_rub is None:
            continue
        climbing += 1
        cap_pct = unclaimed_max_raise_pct(
            shared=cargo.shared,
            owner_kind=sim._owner_kind(cargo),
            carrier_pct=params.unclaimed_raise_max_carrier_pct,
            group_pct=params.unclaimed_raise_max_group_pct,
        )
        cap = raise_ceiling_rub(cargo.ladder.average_rub, cap_pct)
        if cargo.price_rub >= cap - 1:
            ceiling += 1
    return {
        "live": climbing,
        "at_ceiling": ceiling,
        "max_raise_carrier_pct": params.unclaimed_raise_max_carrier_pct,
        "max_raise_group_pct": params.unclaimed_raise_max_group_pct,
    }


def _fleet(sim: WorldSim, now: datetime) -> dict[str, Any]:
    """Рейсы каждой машины в окне вокруг «сейчас», загрузка и доля гружёного пробега.

    Загрузка — рабочее время с грузом (от начала погрузки до конца выгрузки) к рабочему времени
    со старта; порожний подгон и простой (в том числе ожидание погрузки) — отдельными долями,
    втроём 100 %. Считает WorldSim.truck_time, как сводка прогона.
    «С грузом» — уже пройденные гружёные километры к сумме гружёных и порожних.
    Простой в эту долю не входит. Если машина ещё не ехала, доля 0.
    Машина уже в городе погрузки выезжает в начале погрузки: arrive_pickup у неё раньше depart_at.
    У плеча кругорейса — ``pair_cargo_id`` и общий отрезок пары ``round_from``–``round_to``;
    отрезок целый, даже если второе плечо вне окна.
    """
    window_from = now - FLEET_BACK
    window_to = now + FLEET_AHEAD
    scenario = sim.engine.scenario
    start = sim.engine.clock.start
    day_start, day_end = scenario.day_start, scenario.day_end
    trips: dict[str, list[dict[str, Any]]] = {}
    mileage: dict[str, list[TripPlan]] = {}
    for cargo_id, plan in sim.plans.items():
        cargo = sim.cargos.get(cargo_id)
        if cargo is not None and cargo.state == "expired":
            continue
        mileage.setdefault(plan.truck_id, []).append(plan)
        if cargo is None:
            continue
        if plan.unload_end < window_from or plan.depart_at > window_to:
            continue
        # Кругорейс: второе плечо той же машины и общий отрезок пары — рамка на диаграмме.
        deal = sim.deals.get(cargo_id)
        pair_id = None if deal is None else deal.pair_cargo_id
        pair_plan = sim.plans.get(pair_id) if pair_id else None
        if pair_plan is not None and pair_plan.truck_id != plan.truck_id:
            pair_plan = None
        trips.setdefault(plan.truck_id, []).append(
            {
                "cargo_id": cargo_id,
                "pair_cargo_id": None if pair_plan is None else pair_id,
                "round_from": None if pair_plan is None else min(plan.depart_at, pair_plan.depart_at).isoformat(),
                "round_to": None if pair_plan is None else max(plan.unload_end, pair_plan.unload_end).isoformat(),
                "origin": cargo.origin,
                "dest": cargo.dest,
                "from_city": plan.origin_city,
                "state": cargo.state,
                "depart_at": plan.depart_at.isoformat(),
                "arrive_pickup": plan.arrive_pickup.isoformat(),
                "load_start": plan.load_start.isoformat(),
                "load_end": plan.load_end.isoformat(),
                "arrive_dest": plan.arrive_dest.isoformat(),
                "unload_end": plan.unload_end.isoformat(),
                "deadhead_km": plan.deadhead_km,
                "loaded_km": plan.loaded_km,
            }
        )
    trucks: list[dict[str, Any]] = []
    for truck in sim.engine.trucks.values():
        loaded_s, deadhead_s, span = sim.truck_time(truck.truck_id, now)
        loaded_km = 0.0
        deadhead_km = 0.0
        for plan in mileage.get(truck.truck_id, ()):
            loaded_km += _driven_km(
                plan.load_end, plan.arrive_dest, start, now, plan.loaded_km, day_start=day_start, day_end=day_end
            )
            deadhead_km += _driven_km(
                plan.depart_at, plan.arrive_pickup, start, now, plan.deadhead_km, day_start=day_start, day_end=day_end
            )
        driven = loaded_km + deadhead_km
        rows = trips.get(truck.truck_id, [])
        rows.sort(key=lambda row: row["depart_at"])
        trucks.append(
            {
                "id": truck.truck_id,
                "company_id": truck.company_id,
                "city": truck.city,
                "state": truck.state,
                "utilization_pct": 100.0 * loaded_s / span if span > 0 else 0.0,
                "deadhead_time_pct": 100.0 * deadhead_s / span if span > 0 else 0.0,
                "idle_pct": 100.0 * (span - loaded_s - deadhead_s) / span if span > 0 else 0.0,
                "loaded_share_pct": 100.0 * loaded_km / driven if driven > 0 else 0.0,
                "trips": rows,
            }
        )
    trucks.sort(key=lambda row: (row["company_id"], _truck_order(row["id"])))
    return {"from": window_from.isoformat(), "to": window_to.isoformat(), "trucks": trucks}


def _overlap_work(
    start: datetime,
    end: datetime,
    left: datetime,
    right: datetime,
    *,
    day_start: time,
    day_end: time,
) -> int:
    """Рабочие секунды отрезка [start, end), попавшие в окно [left, right)."""
    a = start if start > left else left
    b = end if end < right else right
    if b <= a:
        return 0
    return work_between(a, b, day_start=day_start, day_end=day_end)


def _driven_km(
    start: datetime,
    end: datetime,
    left: datetime,
    right: datetime,
    total_km: int,
    *,
    day_start: time,
    day_end: time,
) -> float:
    """Километры плеча, уже пройденные к правому краю окна. Будущий путь не считается."""
    if total_km <= 0:
        return 0.0
    whole = work_between(start, end, day_start=day_start, day_end=day_end)
    part = _overlap_work(start, end, left, right, day_start=day_start, day_end=day_end)
    if whole <= 0:
        return float(total_km) if left <= start < right else 0.0
    return total_km * part / whole


def _truck_order(truck_id: str) -> tuple[str, int]:
    """«ТК1-10» после «ТК1-9»: номер машины сравнивается как число."""
    head, _, tail = truck_id.rpartition("-")
    return (head, int(tail)) if tail.isdigit() else (truck_id, 0)
