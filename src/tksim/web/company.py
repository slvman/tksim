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
# Живой торг. Сделка и отказ сюда не входят.
_OPEN_OFFER = frozenset({"sent", "quoted"}) | LIVE_STATES
# Снятый запрос экспедитор ещё не закрыл ответом «уже не предлагаю»: ТК на него рассчитывает.
_LISTED_OFFER = _OPEN_OFFER | frozenset({"released"})
# Настоящий отказ ТК. ``declined`` без этих причин — пометка «в силе, в раунд не возвращать».
_CARRIER_REFUSAL = frozenset({"low_rate", "no_truck", "truck_busy", "late"})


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
        "stats": _company_stats(sim, snap, company_id, company.kind),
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


def _company_stats(sim: WorldSim, snap: dict[str, Any], company_id: str, kind: str) -> dict[str, Any]:
    """Сводка за весь прогон для плиток вверху страницы: рейсы, пробег, деньги, грузы, парк.

    Рейс считается своим, если компания получает по нему деньги: ТК — как перевозчик, экспедитор — как заказчик.
    Снятые грузы в рейсы не входят. Маржа — как в правилах: у экспедитора от выручки, у ТК от себестоимости.
    """
    freight = snap["freight"]["trips"]
    rows = [*freight["in_transit_rows"], *freight["waiting_rows"], *freight["completed_rows"]]
    mine = [row for row in rows if any(line["company_id"] == company_id for line in row["money"])]
    lines = [line for row in mine for line in row["money"] if line["company_id"] == company_id]
    revenue = sum(int(line["revenue_rub"]) for line in lines)
    cost = sum(int(line["cost_rub"]) for line in lines)
    profit = sum(int(line["profit_rub"]) for line in lines)
    loaded = sum(int(row["loaded_km"]) for row in mine)
    # Порожний пробег — расход ТК. У экспедитора машин нет, и чужой подгон ему не приписывается.
    empty = sum(int(row["deadhead_km"]) for row in mine) if kind == "carrier" else 0
    completed = sum(1 for row in mine if row["phase"] == "completed")
    rounds = {
        frozenset(leg["cargo_id"] for leg in row["round_trip"]["legs"]) for row in mine if row["round_trip"] is not None
    }
    cargos = [row for row in snap["cargos"] if company_id in row["visibility"] or row["owner"] == company_id]
    delivered = sum(1 for row in cargos if row["state"] == "delivered")
    expired = sum(1 for row in cargos if row["state"] == "expired")
    series = next((row for row in snap["stats"]["companies"] if row["id"] == company_id), None)
    carrier = next((row for row in freight["carriers"] if row["id"] == company_id), None)
    head = next(row for row in snap["companies"] if row["id"] == company_id)
    return {
        "trips": {
            "total": len(mine),
            "active": len(mine) - completed,
            "completed": completed,
            "rounds": len(rounds),
        },
        "km": {
            "loaded": loaded,
            "empty": empty,
            "total": loaded + empty,
            "empty_share_pct": None if loaded + empty == 0 else 100.0 * empty / (loaded + empty),
            "avg_loaded": None if not mine else loaded / len(mine),
        },
        "money": {
            "revenue_rub": revenue,
            "cost_rub": cost,
            "profit_rub": profit,
            "margin_pct": _margin_pct(profit, cost if kind == "carrier" else revenue),
            "rub_per_km": None if loaded + empty == 0 else revenue / (loaded + empty),
            "earned_rub": head["earned_rub"],
            "expected_rub": head["expected_rub"],
            "fixed_rub": 0 if series is None else series["fixed_rub"],
            "days": snap["stats"]["days"],
            "cum_rub": [] if series is None else series["cum_rub"],
        },
        "cargos": {
            "total": len(cargos),
            "delivered": delivered,
            "expired": expired,
            "live": len(cargos) - delivered - expired,
        },
        "fleet": None
        if carrier is None
        else {
            "trucks": head["counts"]["trucks"],
            "free": head["counts"]["free"],
            "utilization_pct": carrier["utilization_pct"],
            "idle_pct": carrier["idle_pct"],
        },
    }


def _margin_pct(profit: int, base: int) -> float | None:
    return None if base <= 0 else 100.0 * profit / base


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


def _offer_rank(offer: Offer) -> tuple[int, int]:
    """Порядок раунда: номер раунда, затем хвост id. Новый оффер экспедитора больше старого."""
    tail = offer.offer_id.rsplit("-", 1)[-1]
    seq = int(tail) if tail.isdigit() else 0
    return (offer.round, seq)


def _latest_round_answer(sim: WorldSim) -> dict[tuple[str, str, str], tuple[bool, tuple[int, int]]]:
    """Последний ответ на «ещё в силе?» по паре (груз, экспедитор, перевозчик) и ранг оффера.

    Вопрос ТК идёт в последний оффер и покрывает предыдущие раунды той же пары: новый раунд
    уже перевёл их в ``released`` и выдал им новые id. Ответ новее этой границы их не касается.
    """
    latest: dict[tuple[str, str, str], tuple[str, int, bool, tuple[int, int]]] = {}
    for message in sim.bus.messages.values():
        envelope = message.envelope
        if not envelope or envelope.get("type") != "round_answer":
            continue
        offer_id = envelope.get("offer_id")
        offer = sim.offers.get(offer_id) if isinstance(offer_id, str) else None
        if offer is not None:
            key = (offer.cargo_id, offer.forwarder_id, offer.carrier_id)
            rank = _offer_rank(offer)
        else:
            cargo_id = envelope.get("cargo_id")
            conversation = sim.bus.conversations.get(message.conversation_id)
            if not isinstance(cargo_id, str) or conversation is None:
                continue
            key = (cargo_id, conversation.forwarder_id, conversation.carrier_id)
            rank = (10**9, 10**9)
        moment = "" if message.sim_at is None else message.sim_at.isoformat()
        stamp = (moment, message.seq, bool(envelope.get("valid")), rank)
        previous = latest.get(key)
        if previous is None or stamp[:2] >= previous[:2]:
            latest[key] = stamp
    return {key: (stamp[2], stamp[3]) for key, stamp in latest.items()}


def _offer_counts(offer: Offer, answer: tuple[bool, tuple[int, int]] | None) -> bool:
    """Груз ещё можно брать в круг или прямой рейс.

    «Уже не предлагаю» снимает этот раунд и более ранние. Пока такого ответа нет, снятие
    запроса, конец дня и закрытый груз строку не убирают. ``declined`` после «в силе» на
    снятом опросе со ставкой — не отказ ТК: экспедитор подтвердил груз и назвал ставку.
    """
    rank = _offer_rank(offer)
    if answer is not None and not answer[0] and rank <= answer[1]:
        return False
    if offer.state in _LISTED_OFFER:
        return True
    return (
        offer.state == "declined"
        and offer.reason not in _CARRIER_REFUSAL
        and answer is not None
        and answer[0]
        and rank <= answer[1]
    )


def _listed_label(offer: Offer) -> str:
    """В списке снятый запрос не называется «снято», а подтверждённый — «отказ»."""
    if offer.state == "declined":
        return "в силе"
    if offer.state != "released":
        return label(offer.state)
    if offer.counter_rate_rub is not None:
        return label("quoted")
    if offer.ask_price:
        return "запрос цены"
    return label("sent")


def _company_offers(sim: WorldSim, company_id: str) -> list[dict[str, Any]]:
    """Предложения, на которые компания ещё может рассчитывать: свежая актуализация сверху.

    Груз уходит из списка только после ответа экспедитора «уже не предлагаю» на вопрос
    «ещё в силе?». До этого снятый запрос остаётся: по нему строят круг или прямой рейс.
    Ответ «в силе» по снятому опросу со ставкой оставляет строку, хотя состояние становится
    ``declined``. Отказ ТК и подтверждённая сделка в список не идут — сделка видна в «Рейсах».
    """
    answers = _latest_round_answer(sim)
    rows = []
    for offer in sim.offers.values():
        if company_id not in {offer.forwarder_id, offer.carrier_id}:
            continue
        if not _offer_counts(offer, answers.get((offer.cargo_id, offer.forwarder_id, offer.carrier_id))):
            continue
        cargo = sim.cargos.get(offer.cargo_id)
        if cargo is None:
            continue
        rows.append(
            {
                "id": offer.offer_id,
                "cargo_id": offer.cargo_id,
                "forwarder_id": offer.forwarder_id,
                "carrier_id": offer.carrier_id,
                "state": offer.state,
                "state_label": _listed_label(offer),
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
