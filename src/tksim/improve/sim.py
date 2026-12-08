"""Один прогон цикла: мир с настройками каталога, без дневного агента, своя база."""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from tksim.rates.provider import RateProvider
from tksim.rates.snapshot import open_default_provider, rates_status
from tksim.scenario import Scenario, load_scenario
from tksim.sim.runner import WorldSim
from tksim.store.sqlite import Store
from tksim.web.algorithm import load_algorithm_overlay
from tksim.web.company_settings import load_company_overlay
from tksim.web.forwarder_algorithm import load_overlay as load_forwarder_overlay
from tksim.web.settings import apply_system_settings, load_system_settings
from tksim.world.clock import MSK, ensure_msk
from tksim.world.engine import WorldEngine
from tksim.world.movement import is_exact_end

COMPANY_ID = "ТК1"


@dataclass(frozen=True, slots=True)
class RunRequest:
    seed: int
    settings_dir: Path
    log_path: Path
    horizon: datetime
    run_id: str
    on_day: Callable[[datetime], None] | None = None
    company_id: str = COMPANY_ID


@dataclass(frozen=True, slots=True)
class RunResult:
    sim_start: datetime
    sim_end: datetime
    scenario_hash: str
    rates_label: str
    companies: dict[str, dict[str, int]]
    actions: dict[str, Any]
    # Грузы, которые компания видела, и её машины. Чужой журнал архив по ним вычищает.
    visible_cargo_ids: tuple[str, ...] = ()
    visible_truck_ids: tuple[str, ...] = ()
    other_companies: tuple[str, ...] = ()
    rates_path: Path | None = None


def max_local_accel(scenario: Scenario) -> int:
    """Верхний пресет скорости локальной шины. В сценарии это ×3600."""
    return max(scenario.speed.presets)


def scenario_at_max_speed(scenario: Scenario) -> Scenario:
    """Часы прогона цикла — на максимальном пресете. Файл настроек и дефолт дашборда не трогаем."""
    accel = max_local_accel(scenario)
    if scenario.speed.default_local == accel:
        return scenario
    return replace(scenario, speed=replace(scenario.speed, default_local=accel))


def scenario_with_settings(settings_dir: Path) -> Scenario:
    """Тот же порядок оверлеев, что у дашборда: система, компания, схема ТК, схема экспедитора."""
    scenario = load_scenario()
    system = load_system_settings(scenario, settings_dir / "system_settings.json")
    scenario = apply_system_settings(scenario, system)
    scenario = load_company_overlay(scenario, settings_dir / "company_settings.json")
    scenario = load_algorithm_overlay(scenario, settings_dir / "carrier_algorithms.json")
    return load_forwarder_overlay(scenario, settings_dir / "forwarder_algorithms.json")


def add_months(moment: datetime, months: int) -> datetime:
    """Сдвинуть момент на целое число календарных месяцев, время и пояс сохранить."""
    if months < 1:
        raise ValueError("months must be positive")
    moment = ensure_msk(moment)
    index = moment.month - 1 + months
    year = moment.year + index // 12
    month = index % 12 + 1
    # День, которого нет в целевом месяце, садится на последний день этого месяца.
    last = _month_length(year, month)
    day = min(moment.day, last)
    return moment.replace(year=year, month=month, day=day)


class MonthRunner:
    """Прогон до горизонта. Дневной агент не создаётся. База — только ``request.log_path``."""

    def __init__(self, provider: RateProvider | None = None) -> None:
        self.provider = open_default_provider() if provider is None else provider

    def run(self, request: RunRequest) -> tuple[RunResult, Store]:
        _reject_live_db(request.log_path, request.seed)
        scenario = scenario_at_max_speed(scenario_with_settings(request.settings_dir))
        request.log_path.parent.mkdir(parents=True, exist_ok=True)
        engine: WorldEngine | None = None
        try:
            engine = WorldEngine(
                scenario,
                seed=request.seed,
                db_path=request.log_path,
                bus_mode="local",
                run_id=request.run_id,
            )
            sim = WorldSim(engine, self.provider, seed=request.seed, daily_agent=None)
            sim.daily_enabled = False
            _run_until(sim, request.horizon, request.on_day)
            return collect(
                sim,
                rates_status(self.provider)["label"],
                _rates_path(self.provider),
                company_id=request.company_id,
            ), engine.store
        except Exception:
            if engine is not None:
                engine.store.close()
            raise


def _rates_path(provider: RateProvider) -> Path | None:
    raw = getattr(provider, "source_path", None)
    if isinstance(raw, Path):
        return raw
    if isinstance(raw, str) and raw:
        return Path(raw)
    return None


def collect(
    sim: WorldSim,
    rates_label: str,
    rates_path: Path | None = None,
    *,
    company_id: str = COMPANY_ID,
) -> RunResult:
    companies = _company_money(sim)
    kind = sim.engine.scenario.find_company(company_id).kind
    visible_cargos = tuple(
        sorted(cargo.cargo_id for cargo in sim.cargos.values() if company_id in cargo.visibility)
    )
    others = tuple(
        company.company_id for company in sim.engine.scenario.companies if company.company_id != company_id
    )
    return RunResult(
        sim_start=sim.engine.clock.start,
        sim_end=sim.engine.clock.now,
        scenario_hash=sim.engine.scenario.scenario_hash,
        rates_label=str(rates_label),
        companies=companies,
        actions=_company_actions(sim, companies.get(company_id, _zero()), company_id, kind=kind),
        visible_cargo_ids=visible_cargos,
        visible_truck_ids=_visible_trucks(sim, company_id, kind),
        other_companies=others,
        rates_path=rates_path,
    )


def _run_until(sim: WorldSim, horizon: datetime, on_day: Callable[[datetime], None] | None) -> None:
    """Сутки за вызов: лимит шагов одного ``run_until`` не съедает длинный горизонт.

    Число суток само по себе прогон не обрывает. Обрыв — часы после шага не сдвинулись.
    Ровно конец дня не отдаём в ``run_until``: тот переход сразу ставит следующее утро.
    Часы останавливаются на границе горизонта.
    """
    horizon = ensure_msk(horizon)
    while sim.engine.clock.now < horizon:
        now = ensure_msk(sim.engine.clock.now)
        if on_day is not None:
            on_day(now)
        next_morning = datetime.combine(now.date() + timedelta(days=1), sim.engine.scenario.day_start, tzinfo=MSK)
        target = horizon if next_morning > horizon else next_morning
        if target <= sim.engine.clock.now:
            target = horizon
        _advance_without_passing(sim, target)
        landed = ensure_msk(sim.engine.clock.now)
        if landed > horizon:
            raise RuntimeError("simulation passed the horizon")
        if landed <= now:
            raise RuntimeError("simulation did not reach the horizon")


def _advance_without_passing(sim: WorldSim, target: datetime) -> None:
    """Дойти до ``target``. Конец дня не перескакивает на следующее утро."""
    if is_exact_end(target, sim.engine.scenario.day_end):
        before = target - timedelta(microseconds=1)
        if before > sim.engine.clock.now:
            sim.run_until(before)
        if sim.engine.clock.now < target:
            sim.engine.advance_to(target)
        # То же, что конец дня до прыжка на утро: разгрузка на границе признаётся, диалоги обрываются.
        sim._refresh()
        sim._accrue_fixed_costs()
        sim._interrupt_dialogs(target)
        sim.engine.flush()
        return
    sim.run_until(target)


def _company_money(sim: WorldSim) -> dict[str, dict[str, int]]:
    totals = {company.company_id: _zero() for company in sim.engine.scenario.companies}
    for entry in sim.ledger:
        if not entry.recognized or entry.company_id not in totals:
            continue
        row = totals[entry.company_id]
        row["revenue_rub"] += entry.revenue_rub
        row["cost_rub"] += entry.cost_rub
        row["profit_rub"] += entry.profit_rub
    return totals


def _seen(cargo: Any, company_id: str) -> bool:
    """Груз виден компании: свой или общий лот, в чьей видимости она есть. Скрытый лот — нет."""
    visibility = getattr(cargo, "visibility", ())
    return company_id in visibility


def _tk1_actions(sim: WorldSim, money: dict[str, int]) -> dict[str, Any]:
    """Только то, что ТК1 могла видеть. Общей доски и чужих журналов нет."""
    return _company_actions(sim, money, COMPANY_ID, kind="carrier")


def _company_actions(sim: WorldSim, money: dict[str, int], company_id: str, *, kind: str) -> dict[str, Any]:
    """Только то, что компания могла видеть. Общей доски и чужих журналов нет.

    Чужое сообщение входит, только если компания сторона этого диалога и груз ей виден.
    У экспедитора своих километров нет: в сводку не кладутся нули вместо пробега.
    """
    scenario = sim.engine.scenario
    offers = []
    for offer in sim.offers.values():
        if kind == "forwarder":
            owns = getattr(offer, "forwarder_id", None) == company_id
        else:
            owns = offer.carrier_id == company_id
        if not owns:
            continue
        cargo = sim.cargos.get(offer.cargo_id)
        if cargo is None or not _seen(cargo, company_id):
            continue
        offers.append(offer)
    states: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for offer in offers:
        states[offer.state] = states.get(offer.state, 0) + 1
        if offer.reason:
            reasons[offer.reason] = reasons.get(offer.reason, 0) + 1
    samples: list[dict[str, Any]] = []
    for offer in sorted(offers, key=lambda item: item.offer_id)[:40]:
        cargo = sim.cargos[offer.cargo_id]
        samples.append(
            {
                "cargo_id": offer.cargo_id,
                "origin": _city_name(scenario, cargo.origin),
                "dest": _city_name(scenario, cargo.dest),
                "state": offer.state,
                "reason": offer.reason,
                "rate_rub": round(offer.rate_rub),
                "counter_rub": offer.counter_rate_rub,
                "counterparty": offer_counterparty(offer, company_id),
            }
        )
    loaded = 0
    empty = 0
    if kind != "forwarder":
        for plan in sim.plans.values():
            truck = sim.engine.trucks.get(plan.truck_id) or sim.engine.retired_trucks.get(plan.truck_id)
            if truck is None or truck.company_id != company_id:
                continue
            now = ensure_msk(sim.engine.clock.now)
            loaded += _km_within(sim, plan.load_end, plan.arrive_dest, plan.loaded_km, now)
            empty += _km_within(sim, plan.depart_at, plan.arrive_pickup, plan.deadhead_km, now)
    deals = []
    for deal in sim.deals.values():
        if kind == "forwarder":
            owns_deal = getattr(deal, "customer_id", None) == company_id
        else:
            owns_deal = deal.carrier_id == company_id or getattr(deal, "customer_id", None) == company_id
        if not owns_deal:
            continue
        cargo = sim.cargos.get(deal.cargo_id)
        if cargo is None or not _seen(cargo, company_id):
            continue
        deals.append(deal)
    messages: list[dict[str, Any]] = []
    for conversation in sim.bus.conversations.values():
        if company_id not in {conversation.forwarder_id, conversation.carrier_id}:
            continue
        cargo = sim.cargos.get(conversation.cargo_id)
        if cargo is None or not _seen(cargo, company_id):
            continue
        for message in sim.bus.messages_in(conversation.conversation_id):
            messages.append(
                {
                    "sim_at": None if message.sim_at is None else ensure_msk(message.sim_at).isoformat(),
                    "cargo_id": conversation.cargo_id,
                    "origin": _city_name(scenario, cargo.origin),
                    "dest": _city_name(scenario, cargo.dest),
                    "sender": message.sender,
                    "text": message.text[:180],
                }
            )
    messages.sort(key=lambda row: row["sim_at"] or "")
    omitted = max(0, len(messages) - 30)
    viewed: dict[str, Any] = {
        "profit_rub": money["profit_rub"],
        "revenue_rub": money["revenue_rub"],
        "cost_rub": money["cost_rub"],
        "deals": len(deals),
        "round_deals": sum(1 for deal in deals if deal.pair_cargo_id),
        "offer_states": states,
        "decline_reasons": reasons,
        "offer_samples": samples,
        "offer_samples_omitted": max(0, len(offers) - len(samples)),
        "messages": messages[-30:],
        "messages_omitted": omitted,
    }
    if kind != "forwarder":
        viewed["loaded_km"] = loaded
        viewed["empty_km"] = empty
    return viewed


def _visible_trucks(sim: WorldSim, company_id: str, kind: str) -> tuple[str, ...]:
    """Машины, которые компания видела. У экспедитора — только названные в его сделках и опросах."""
    if kind != "forwarder":
        trucks = (*sim.engine.trucks.values(), *sim.engine.retired_trucks.values())
        return tuple(sorted(truck.truck_id for truck in trucks if truck.company_id == company_id))
    named: set[str] = set()
    for offer in sim.offers.values():
        if getattr(offer, "forwarder_id", None) != company_id:
            continue
        cargo = sim.cargos.get(offer.cargo_id)
        if cargo is None or not _seen(cargo, company_id):
            continue
        truck_id = getattr(offer, "truck_id", None)
        if isinstance(truck_id, str) and truck_id:
            named.add(truck_id)
    for deal in sim.deals.values():
        if getattr(deal, "customer_id", None) != company_id:
            continue
        cargo = sim.cargos.get(deal.cargo_id)
        if cargo is None or not _seen(cargo, company_id):
            continue
        truck_id = getattr(deal, "truck_id", None)
        if isinstance(truck_id, str) and truck_id:
            named.add(truck_id)
    return tuple(sorted(named))


def _km_within(sim: WorldSim, start: datetime, end: datetime, total_km: int, now: datetime) -> int:
    """Километры отрезка плана, которые уже пройдены к ``now``. Хвост после горизонта не входит."""
    if total_km <= 0 or end <= start or now <= start:
        return 0
    if now >= end:
        return total_km
    whole = sim._elapsed(start, end)
    part = sim._elapsed(start, now)
    if whole <= 0:
        return 0
    return int(round(total_km * part / whole))


def offer_counterparty(offer: Any, company_id: str = COMPANY_ID) -> str | None:
    """Вторая сторона диалога компании. Чужой перевозчик сюда не попадает, если компания — ТК."""
    forwarder = getattr(offer, "forwarder_id", None)
    if forwarder == company_id:
        return getattr(offer, "carrier_id", None)
    return forwarder if isinstance(forwarder, str) else None


def _city_name(scenario: Scenario, code: str) -> str:
    try:
        return scenario.city(code).name
    except KeyError:
        return code


def _zero() -> dict[str, int]:
    return {"revenue_rub": 0, "cost_rub": 0, "profit_rub": 0}


def _month_length(year: int, month: int) -> int:
    if month == 12:
        nxt = datetime(year + 1, 1, 1)
    else:
        nxt = datetime(year, month + 1, 1)
    return (nxt - timedelta(days=1)).day


def _reject_live_db(path: Path, seed: int) -> None:
    """База дашборда с тем же зерном живёт в каталоге временных файлов и здесь не открывается."""
    live = Path(tempfile.gettempdir()) / f"tksim-{seed}.sqlite"
    if path.resolve() == live.resolve():
        raise RuntimeError("цикл не пишет в базу живого дашборда")
