"""Детальный снимок одной компании для отдельной страницы дашборда."""

from __future__ import annotations

from typing import Any

from tksim.agents.daily import DAILY_COMPANY, parameter_chart
from tksim.cargo.model import Cargo
from tksim.labels import label
from tksim.ledger import fixed_day_label
from tksim.sim.runner import WorldSim
from tksim.sim.types import LIVE_STATES, Deal, Offer
from tksim.web.snapshot import _active_segments, build_snapshot

# Полный список за длинный прогон — тысячи DOM-узлов, страница рисует только заголовки.
COMPANY_OFFERS_LIMIT = 200
_TERMINAL_CARGO = frozenset({"delivered", "expired"})
# Актуальное предложение: переговоры по нему ещё идут — нет ни сделки, ни отказа, ни снятия.
_OPEN_OFFER = frozenset({"sent", "quoted"}) | LIVE_STATES


def build_company(sim: WorldSim, company_id: str) -> dict[str, Any] | None:
    scenario = sim.engine.scenario
    company = next((item for item in scenario.companies if item.company_id == company_id), None)
    if company is None:
        return None
    snap = build_snapshot(sim, pulse=None)
    head = next((row for row in snap["companies"] if row["id"] == company_id), None)
    if head is None:
        return None
    now = sim.engine.clock.now
    trucks = []
    for truck in sim.engine.trucks.values():
        if truck.company_id != company_id:
            continue
        trucks.append(
            {
                "id": truck.truck_id,
                "state": truck.state,
                "state_label": label(truck.state),
                "city": truck.city,
                "parked": truck.parked,
                "cargo_id": truck.cargo_id,
                "segments": _active_segments(sim, truck.truck_id, now),
            }
        )
    cargos = _company_cargos(
        [row for row in snap["cargos"] if company_id in row["visibility"] or row["owner"] == company_id]
    )
    deals = []
    for deal in sim.deals.values():
        if company_id not in {deal.customer_id, deal.carrier_id}:
            continue
        cargo = sim.cargos.get(deal.cargo_id)
        money = sim.deal_money(deal.cargo_id)
        mine = next((row for row in money if row["company_id"] == company_id), None)
        status = "expired"
        if cargo is not None:
            if cargo.state == "delivered":
                status = "earned"
            elif cargo.state != "expired":
                status = "expected"
        deals.append(
            {
                "id": deal.deal_id,
                "kind": deal.kind,
                "kind_label": label(deal.kind),
                "cargo_id": deal.cargo_id,
                "customer_id": deal.customer_id,
                "carrier_id": deal.carrier_id,
                "truck_id": deal.truck_id,
                "price_rub": deal.customer_price_rub,
                "rate_rub": deal.carrier_rate_rub,
                "status": status,
                "revenue_rub": None if mine is None else mine["revenue_rub"],
                "cost_rub": None if mine is None else mine["cost_rub"],
                "profit_rub": None if mine is None else mine["profit_rub"],
                "cost_kind": None if mine is None else mine["cost_kind"],
                "recognized": False if mine is None else mine["recognized"],
                "pair_cargo_id": deal.pair_cargo_id,
                "pair_deal_id": deal.pair_deal_id,
                "origin": None if cargo is None else cargo.origin,
                "dest": None if cargo is None else cargo.dest,
                "cargo_state": None if cargo is None else cargo.state,
                "created_at": deal.created_at.isoformat(),
                "dialog_id": _deal_dialog(sim, deal),
            }
        )
    deals.sort(key=lambda row: str(row["id"]), reverse=True)
    deals = _limit_rows(deals)
    offers = _company_offers(sim, company_id)
    ratings = _company_ratings(sim, company_id)
    earned = head["earned_rub"]
    expected = head["expected_rub"]
    history = _profit_history(sim, company_id)
    return {
        "company": head,
        "home_name": next(
            (city.name for city in scenario.cities if city.sim_code == company.home_city),
            company.home_city,
        ),
        "clock": snap["clock"],
        "cities": snap["cities"],
        "trucks": trucks,
        "cargos": cargos,
        "deals": deals,
        "ratings": ratings,
        "offers": offers,
        "money": {
            "earned_rub": earned,
            "expected_rub": expected,
            "total_rub": earned + expected,
            "fixed_cost_rub_per_month": company.fixed_cost_rub_per_month,
            "history": _limit_tail(history),
        },
        "trips": _company_trips(sim, snap["trips"], company_id),
        "daily_agent": company_id == DAILY_COMPANY,
        "daily_call": None if sim.daily_call is None else dict(sim.daily_call),
        "parameter_journal": [row.public() for row in sim.parameter_journal if row.company_id == company_id],
        "parameter_chart": parameter_chart([row for row in sim.parameter_journal if row.company_id == company_id])
        if company_id == DAILY_COMPANY
        else {"dates": [], "series": []},
        "labels": snap.get("labels", {}),
        "bus_mode": snap["bus_mode"],
        "rates_label": snap["rates_label"],
    }


def _limit_rows(rows: list[Any], *, limit: int = COMPANY_OFFERS_LIMIT) -> list[Any]:
    if len(rows) <= limit:
        return rows
    return rows[:limit]


def _limit_tail(rows: list[Any], *, limit: int = COMPANY_OFFERS_LIMIT) -> list[Any]:
    """Хвост хронологического списка: на странице нужны последние записи, не первые."""
    if len(rows) <= limit:
        return rows
    return rows[-limit:]


def _company_cargos(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Сначала живые грузы (свежий id сверху), затем закрытые. Не больше лимита страницы."""
    active = [row for row in rows if row.get("state") not in _TERMINAL_CARGO]
    done = [row for row in rows if row.get("state") in _TERMINAL_CARGO]
    active.sort(key=lambda row: row.get("id") or "", reverse=True)
    done.sort(key=lambda row: row.get("id") or "", reverse=True)
    return _limit_rows(active + done)


def _deal_dialog(sim: WorldSim, deal: Deal) -> str | None:
    """Диалог Эксп→ТК, которым закончилась сделка. Свой парк диалога не ведёт."""
    if deal.kind != "carriage":
        return None
    offer = sim.offers.get(deal.offer_id or "")
    if offer is not None and offer.conversation_id:
        return offer.conversation_id
    for conversation in sim.bus.conversations_for_cargo(deal.cargo_id):
        if conversation.carrier_id == deal.carrier_id and conversation.forwarder_id == deal.customer_id:
            return conversation.conversation_id
    return None


def _offer_updated(sim: WorldSim, offer: Offer, cargo: Cargo) -> str:
    """Время актуализации предложения — последняя реплика его диалога. Нет диалога — последнее изменение груза."""
    if offer.conversation_id:
        for message in reversed(sim.bus.messages_in(offer.conversation_id)):
            if message.sim_at is not None:
                return message.sim_at.isoformat()
    moment = offer.ready_at or cargo.updated_at or cargo.created_at
    return moment.isoformat()


def _company_offers(sim: WorldSim, company_id: str) -> list[dict[str, Any]]:
    """Актуальные предложения компании с параметрами груза: свежая актуализация сверху.

    Закрытые (сделка, отказ, снятие) страница не показывает: сделка видна в «Рейсах и сделках».
    """
    rows = []
    for offer in sim.offers.values():
        if company_id not in {offer.forwarder_id, offer.carrier_id}:
            continue
        if offer.state not in _OPEN_OFFER:
            continue
        cargo = sim.cargos.get(offer.cargo_id)
        if cargo is None or cargo.state not in {"new", "searching"} or cargo.cargo_id in sim.deals:
            continue
        rows.append(
            {
                "id": offer.offer_id,
                "cargo_id": offer.cargo_id,
                "forwarder_id": offer.forwarder_id,
                "carrier_id": offer.carrier_id,
                "state": offer.state,
                "state_label": label(offer.state),
                "rate_rub": offer.rate_rub,
                "counter_rate_rub": offer.counter_rate_rub,
                "ask_price": offer.ask_price,
                "truck_id": offer.truck_id,
                "round": offer.round,
                "conversation_id": offer.conversation_id,
                "origin": cargo.origin,
                "dest": cargo.dest,
                "weight_t": cargo.weight_t,
                "volume_m3": cargo.volume_m3,
                "updated_at": _offer_updated(sim, offer, cargo),
            }
        )
    rows.sort(key=lambda row: (row["updated_at"], row["id"]), reverse=True)
    return _limit_rows(rows)


def _company_ratings(sim: WorldSim, company_id: str) -> list[dict[str, Any]]:
    """Рейтинги, которые эта компания держит о контрагентах (то, что она сама знает)."""
    rows: list[dict[str, Any]] = []
    for (observer, subject), rating in sorted(sim.ratings.items()):
        if observer != company_id:
            continue
        if rating.requests == 0 and not rating.cancels and not rating.delivered:
            continue
        rows.append(
            {
                "company_id": subject,
                "requests": rating.requests,
                "accepted": rating.accepted,
                "cancels": len(rating.cancels),
                "delivered": len(rating.delivered),
                "score": sim._score(observer, subject),
            }
        )
    return rows


def _company_trips(sim: WorldSim, trips: list[dict[str, Any]], company_id: str) -> list[dict[str, Any]]:
    rows = []
    for row in trips:
        if row.get("company_id") == company_id:
            rows.append(row)
            continue
        deal = sim.deals.get(row["cargo_id"])
        if deal is not None and company_id in {deal.customer_id, deal.carrier_id}:
            rows.append(row)
            continue
        cargo = sim.cargos.get(row["cargo_id"])
        if cargo is not None and company_id in cargo.visibility:
            rows.append(row)
    return rows


def _profit_history(sim: WorldSim, company_id: str) -> list[dict[str, Any]]:
    rows = [
        entry
        for entry in sim.ledger
        if entry.company_id == company_id and entry.recognized and entry.sim_at is not None
    ]
    rows.sort(key=lambda entry: (entry.sim_at, entry.entry_id))
    cumulative = 0
    history = []
    for entry in rows:
        assert entry.sim_at is not None
        cumulative += entry.profit_rub
        history.append(
            {
                "sim_at": entry.sim_at.isoformat(),
                "cargo_id": entry.cargo_id,
                "deal_id": entry.deal_id,
                "profit_rub": entry.profit_rub,
                "cumulative_rub": cumulative,
                "cost_kind": entry.cost_kind,
                "title": fixed_day_label(entry.sim_at) if entry.cost_kind == "fixed_day" else entry.cargo_id,
            }
        )
    return history
