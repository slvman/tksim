"""Лента диалогов и карточка груза. Координаты кадров сюда не входят."""

from __future__ import annotations

from tksim.bus.envelope import PREFIX
from tksim.labels import label
from tksim.sim.runner import LIVE_STATES, WorldSim, _money


def dialogs_seq(sim: WorldSim) -> int:
    closed = sum(1 for item in sim.bus.conversations.values() if not item.open)
    return len(sim.bus.messages) + closed + len(sim.deals)


def list_dialogs(
    sim: WorldSim,
    *,
    company: str | None,
    cargo: str | None,
    with_deal: bool = False,
) -> list[dict]:
    rows = []
    for conversation in sim.bus.conversations.values():
        if company and company not in {conversation.forwarder_id, conversation.carrier_id}:
            continue
        if cargo and conversation.cargo_id != cargo:
            continue
        deal = sim.deals.get(conversation.cargo_id)
        if with_deal:
            # Только диалоги, закончившиеся сделкой Эксп→ТК (свой парк A2A не ведёт).
            if deal is None or deal.kind != "carriage":
                continue
            if conversation.carrier_id != deal.carrier_id or conversation.forwarder_id != deal.customer_id:
                continue
        messages = _messages(sim, conversation.conversation_id)
        last = messages[-1] if messages else None
        pending = sum(1 for message in messages if not message.acked)
        rows.append(
            {
                "id": conversation.conversation_id,
                "title": conversation.title,
                "cargo_id": conversation.cargo_id,
                "forwarder_id": conversation.forwarder_id,
                "carrier_id": conversation.carrier_id,
                "open": conversation.open,
                "status": "открыт" if conversation.open else "закрыт",
                "last_type": None if last is None or last.envelope is None else last.envelope.get("type"),
                "sim_at": None if last is None or last.sim_at is None else last.sim_at.isoformat(),
                "bus": sim.engine.bus_mode,
                "delivery": "доставлено" if pending == 0 else "ждёт",
                "messages": len(messages),
                "has_deal": deal is not None,
                "deal_id": None if deal is None else deal.deal_id,
                "deal_kind": None if deal is None else deal.kind,
            }
        )
    rows.sort(key=lambda row: row["sim_at"] or "", reverse=True)
    return rows


def dialog_detail(sim: WorldSim, conversation_id: str) -> dict | None:
    conversation = sim.bus.conversations.get(conversation_id)
    if conversation is None:
        return None
    messages = []
    for message in _messages(sim, conversation_id):
        messages.append(
            {
                "id": message.message_id,
                "sender": message.sender,
                "recipient": message.recipient,
                "sim_at": None if message.sim_at is None else message.sim_at.isoformat(),
                "text": _human(message.text),
                "envelope": message.envelope,
                "acked": message.acked,
                "delivery": "доставлено" if message.acked else "ждёт",
            }
        )
    summary = list_dialogs(sim, company=None, cargo=conversation.cargo_id, with_deal=False)
    head = next((row for row in summary if row["id"] == conversation_id), None)
    return {"conversation": head, "messages": messages}


def cargo_card(sim: WorldSim, cargo_id: str, events: list[dict]) -> dict | None:
    cargo = sim.cargos.get(cargo_id)
    if cargo is None:
        return None
    offers = [
        {
            "id": offer.offer_id,
            "forwarder_id": offer.forwarder_id,
            "carrier_id": offer.carrier_id,
            "state": offer.state,
            "reason": offer.reason,
            "rate_rub": offer.rate_rub,
            "truck_id": offer.truck_id,
            "round": offer.round,
            "conversation_id": offer.conversation_id,
        }
        for offer in sim.offers.values()
        if offer.cargo_id == cargo_id
    ]
    # Машины-кандидаты готовых ТК: до подтверждения перевозки это не бронь.
    ready = [
        {
            "offer_id": offer.offer_id,
            "carrier_id": offer.carrier_id,
            "truck_id": offer.truck_id,
            "state": offer.state,
            "eta_pickup": None if offer.eta is None else offer.eta.isoformat(),
        }
        for offer in sim.offers.values()
        if offer.cargo_id == cargo_id and offer.state in LIVE_STATES
    ]
    deal = sim.deals.get(cargo_id)
    plan = sim.plans.get(cargo_id)
    return {
        "id": cargo.cargo_id,
        "origin": cargo.origin,
        "dest": cargo.dest,
        "state": cargo.state,
        "close_reason": cargo.close_reason,
        "owner": cargo.owner_company_id,
        "visibility": list(cargo.visibility),
        "shared": cargo.shared,
        "created_at": cargo.created_at.isoformat(),
        "weight_t": cargo.weight_t,
        "volume_m3": cargo.volume_m3,
        "price_rub": cargo.price_rub,
        "load_from": cargo.load_from.isoformat(),
        "load_to": cargo.load_to.isoformat(),
        "offers": offers,
        "ready": ready,
        "claims": [
            {
                "company_id": claim.company_id,
                "ready_at": claim.ready_at.isoformat(),
            }
            for claim in cargo.claims
        ],
        "deal": None
        if deal is None
        else {
            "id": deal.deal_id,
            "kind": deal.kind,
            "customer_id": deal.customer_id,
            "carrier_id": deal.carrier_id,
            "truck_id": deal.truck_id,
            "price_rub": deal.customer_price_rub,
            "rate_rub": deal.carrier_rate_rub,
            "money": sim.deal_money(cargo_id),
        },
        "trip": None
        if plan is None
        else {
            "truck_id": plan.truck_id,
            "depart_at": plan.depart_at.isoformat(),
            "load_end": plan.load_end.isoformat(),
            "arrive_dest": plan.arrive_dest.isoformat(),
            "unload_end": plan.unload_end.isoformat(),
            "deadhead_km": plan.deadhead_km,
            "loaded_km": plan.loaded_km,
        },
        "dialogs": list_dialogs(sim, company=None, cargo=cargo_id, with_deal=False),
        "events": [{**row, "card_title": _card_title(row)} for row in events],
    }


def _card_title(row: dict) -> str:
    """Строка журнала в карточке: груз, маршрут и слово «груз» уже в шапке."""
    detail = row["detail"]
    if row["type"] == "cargo" and "previous_price_rub" in detail:
        return f"Цена: {_money(detail['previous_price_rub'])} → {_money(detail['price_rub'])} ₽"
    if row["type"] == "cargo" and detail.get("state"):
        return label(detail["state"]).capitalize()
    if row["type"] == "offer":
        rate = f" · {_money(detail['rate_rub'])} ₽" if detail.get("rate_rub") is not None else ""
        reason = f" ({label(detail['reason'])})" if detail.get("reason") else ""
        return f"{detail['forwarder_id']} → {detail['carrier_id']}{rate}: {label(detail['state'])}{reason}"
    if row["type"] == "profit":
        return f"Прибыль {detail['company_id']}: {detail['profit_rub']} ₽"
    return row["title"]


def _messages(sim: WorldSim, conversation_id: str):
    return [message for message in sim.bus.messages.values() if message.conversation_id == conversation_id]


def _human(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[-1].startswith(PREFIX):
        lines = lines[:-1]
    return "\n".join(lines).strip()
