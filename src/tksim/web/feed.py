"""Лента диалогов и карточка груза. Координаты кадров сюда не входят."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from tksim.bus.envelope import PREFIX
from tksim.bus.local import BusMessage, Conversation
from tksim.cargo.model import Cargo
from tksim.labels import label
from tksim.sim.planner import TripPlan, load_deadline
from tksim.sim.runner import LIVE_STATES, Deal, WorldSim, _money, _when
from tksim.world.clock import MSK


def dialogs_seq(sim: WorldSim) -> int:
    return len(sim.bus.messages) + sim.bus.closed_count + len(sim.deals)


def _dialog_deal(sim: WorldSim, conversation: Conversation) -> Deal | None:
    """Сделка этого диалога: перевозка Эксп→ТК тех же сторон.

    Чужой свой парк и чужая перевозка на том же грузе диалог не помечают.
    Тот же отбор, что фильтр «Сделка» и счётчик «со сделкой».
    """
    deal = sim.deals.get(conversation.cargo_id)
    if deal is None or deal.kind != "carriage":
        return None
    if conversation.carrier_id != deal.carrier_id or conversation.forwarder_id != deal.customer_id:
        return None
    return deal


def list_dialogs(
    sim: WorldSim,
    *,
    company: str | None,
    cargo: str | None,
    with_deal: bool = False,
) -> list[dict[str, Any]]:
    rows = []
    candidates = sim.bus.conversations_for_cargo(cargo) if cargo else sim.bus.conversations.values()
    for conversation in candidates:
        if company and company not in {conversation.forwarder_id, conversation.carrier_id}:
            continue
        if cargo and conversation.cargo_id != cargo:
            continue
        # Подпись «сделка» и фильтр «Сделка» смотрят на одну и ту же сделку диалога.
        deal = _dialog_deal(sim, conversation)
        if with_deal and deal is None:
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


def dialog_detail(sim: WorldSim, conversation_id: str) -> dict[str, Any] | None:
    conversation = sim.bus.conversations.get(conversation_id)
    if conversation is None:
        return None
    messages = []
    for message in _messages(sim, conversation_id):
        sim_at = None if message.sim_at is None else message.sim_at.isoformat()
        card_date, card_time = ("", "") if sim_at is None else _card_clock(sim_at)
        messages.append(
            {
                "id": message.message_id,
                "sender": message.sender,
                "recipient": message.recipient,
                "sim_at": sim_at,
                "card_date": card_date,
                "card_time": card_time,
                "text": _human(message.text),
                "envelope": message.envelope,
                "acked": message.acked,
                "delivery": "доставлено" if message.acked else "ждёт",
            }
        )
    summary = list_dialogs(sim, company=None, cargo=conversation.cargo_id, with_deal=False)
    head = next((row for row in summary if row["id"] == conversation_id), None)
    return {"conversation": head, "messages": messages}


def cargo_card(sim: WorldSim, cargo_id: str, events: list[dict[str, Any]]) -> dict[str, Any] | None:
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
        # Окна погрузки нет: до этого момента груз ещё можно погрузить, дальше — снятие.
        "load_deadline": load_deadline(sim.engine, cargo).isoformat(),
        "weight_t": cargo.weight_t,
        "volume_m3": cargo.volume_m3,
        "price_rub": cargo.price_rub,
        # Начальная ставка лестницы. Журнал режется и может потерять первое повышение.
        "initial_price_rub": None if cargo.ladder is None else cargo.ladder.start_rub,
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
            "round_trip": sim.round_trip_money(cargo_id),
            **_pair_fields(deal),
        },
        "trip": None
        if plan is None
        else {
            "truck_id": plan.truck_id,
            "depart_at": plan.depart_at.isoformat(),
            "load_start": plan.load_start.isoformat(),
            "load_end": plan.load_end.isoformat(),
            "arrive_dest": plan.arrive_dest.isoformat(),
            "unload_end": plan.unload_end.isoformat(),
            "from_city": plan.origin_city,
            "deadhead_km": plan.deadhead_km,
            "loaded_km": plan.loaded_km,
            **_pair_fields(deal),
        },
        "dialogs": list_dialogs(sim, company=None, cargo=cargo_id, with_deal=False),
        "events": _card_events(sim, cargo, plan, events),
    }


def _pair_fields(deal: Deal | None) -> dict[str, Any]:
    """Связка «в круг»: другой груз и его сделка. Пусто, если рейс взят сам по себе."""
    if deal is None or not deal.pair_cargo_id:
        return {"pair_cargo_id": None, "pair_deal_id": None}
    return {"pair_cargo_id": deal.pair_cargo_id, "pair_deal_id": deal.pair_deal_id}


def _dedupe_consecutive_identical_truck_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Два подряд одинаковых «truck» при двойном _capture() за тик дают дубль «в рейсе» в карточке."""
    out: list[dict[str, Any]] = []
    for row in events:
        if (
            out
            and row["type"] == "truck"
            and out[-1]["type"] == "truck"
            and row["title"] == out[-1]["title"]
        ):
            continue
        out.append(row)
    return out


def _card_events(
    sim: WorldSim, cargo: Cargo, plan: TripPlan | None, events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Всё по грузу по времени. Переписка — по сообщениям шины: в общем журнале она схлопнута до строки на диалог."""
    messages = _cargo_messages(sim, cargo.cargo_id)
    first_message = messages[0]["sim_at"] if messages else None
    filtered = [row for row in events if row["type"] != "offer"]
    filtered = _dedupe_consecutive_identical_truck_rows(filtered)
    rows = [
        {**row, "sim_at": _card_moment(sim, row, cargo, plan, first_message), "card_title": _card_title(sim, row)}
        for row in filtered
    ]
    rows = sorted(rows + messages, key=lambda row: (datetime.fromisoformat(row["sim_at"]), _card_rank(row)))
    for row in rows:
        row["card_date"], row["card_time"] = _card_clock(row["sim_at"])
    return rows


def _card_clock(sim_at: str) -> tuple[str, str]:
    """Дата «dd.mm» и время «hh:mm» по Москве. Дата — серая строка журнала, время — на событии."""
    moment = datetime.fromisoformat(sim_at).astimezone(MSK)
    return f"{moment:%d.%m}", f"{moment:%H:%M}"


def _card_date(sim_at: str) -> str:
    return _card_clock(sim_at)[0]


def _card_time(sim_at: str, today: date) -> str:
    """Только «hh:mm». ``today`` оставлен, чтобы вызов не менять."""
    del today
    return _card_clock(sim_at)[1]


def _card_rank(row: dict[str, Any]) -> int:
    """В одну минуту: появление и поиск груза, затем переписка, затем то, к чему она привела."""
    if row["type"] == "cargo" and row["detail"].get("state") in {"new", "searching"}:
        return 0
    return 1 if row["type"] == "message" else 2


def _card_moment(
    sim: WorldSim, row: dict[str, Any], cargo: Cargo, plan: TripPlan | None, first_message: str | None
) -> str:
    """Журнал ловит смену состояния груза в конце тика; в карточке — момент из груза и плана рейса."""
    state = row["detail"].get("state") if row["type"] == "cargo" else None
    exact: datetime | None = {
        "new": cargo.created_at,
        "searching": datetime.fromisoformat(first_message) if first_message else None,
        "expired": sim._later(
            cargo.created_at,
            sim.engine.scenario.cargo.expire_days * sim.engine.scenario.day_seconds,
        ),
        "loading": None if plan is None else plan.load_start,
        "in_transit": None if plan is None else plan.load_end,
        "delivered": None if plan is None else plan.unload_end,
    }.get(state or "")
    logged = datetime.fromisoformat(row["sim_at"])
    moment: str = row["sim_at"]
    return min(logged, exact).isoformat() if exact is not None else moment


def _cargo_messages(sim: WorldSim, cargo_id: str) -> list[dict[str, Any]]:
    sent = [
        message
        for item in sim.bus.conversations_for_cargo(cargo_id)
        for message in sim.bus.messages_in(item.conversation_id)
    ]
    sent.sort(key=lambda message: message.seq)
    offered: set[str] = set()
    rows = []
    for message in sent:
        if message.sim_at is None:
            continue
        envelope = message.envelope or {}
        kind = envelope.get("type")
        text = _human(message.text)
        short = text
        if kind == "ask_price" and message.conversation_id not in offered:
            named = envelope.get("rate_rub")
            if isinstance(named, bool) or not isinstance(named, (int, float)):
                short = "Запрос цены."
            else:
                short = f"Запрос цены, моя ставка {_money(float(named))} ₽."
            offered.add(message.conversation_id)
        elif kind == "offer" and message.conversation_id not in offered:
            short = f"Ставка {_money(envelope['rate_rub'])} ₽."
            offered.add(message.conversation_id)
        elif kind == "round_ask":
            short = "Ещё в силе? Какая ставка?"
            if envelope.get("seek") == "return":
                # ТК едет в город с ценностью ниже нуля и ищет обратный груз.
                short = f"Ищу обратный груз. {short}"
            elif envelope.get("seek") == "next" and envelope.get("rate_rub"):
                # Ставка экспедитора порог машины не прошла: ТК называет свою.
                short = f"Готов везти за {_money(float(envelope['rate_rub']))} ₽."
        elif kind == "round_answer":
            rate = envelope.get("rate_rub")
            if not envelope.get("valid"):
                short = "Уже не предлагаю."
            elif rate is None:
                short = "В силе, ставка не названа."
            else:
                short = f"В силе, ставка {_money(float(rate))} ₽."
        short = _journal_short(short, envelope)
        offer = sim.offers.get(envelope.get("offer_id") or "")
        detail: dict[str, Any] = {
            "cargo_id": cargo_id,
            "kind": kind,
            "offer_id": envelope.get("offer_id"),
            "round": None if offer is None else offer.round,
            "sender": message.sender,
            "recipient": message.recipient,
            "conversation_id": message.conversation_id,
        }
        detail.update(_rate_breakdown_fields(envelope))
        rows.append(
            {
                "id": message.message_id,
                "sim_at": message.sim_at.isoformat(),
                "type": "message",
                "companies": [message.sender, message.recipient],
                "title": f"{message.sender} → {message.recipient}: {text}",
                "detail": detail,
                "card_title": f"{message.sender} → {message.recipient}: {short}",
            }
        )
    return _merge_replies(rows)


# Запрос экспедитора → ответ ТК, который закрывает обмен: на запрос цены — ставка или отказ, на ставку — отказ.
# «Готов» на ставку остаётся своей строкой: с него начинается сделка.
REPLIES = {"ask_price": {"quote", "decline"}, "offer": {"decline"}}


def _merge_replies(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Запрос и ответ ТК на него — одна строка карточки: «Эксп1 → ТК1: запрос цены — готов от 88 933 ₽».

    Ответ — следующее сообщение того же диалога от ТК. Строка стоит на месте запроса, в ``detail`` — текст
    и вид ответа. Запрос цены без ответа: «ждёт ответа», а если диалог ушёл дальше — «без ответа».
    Вопрос ТК «ещё в силе? какая ставка?» по этому же грузу и ответ экспедитора на него диалог
    дальше не уводят: ТК спрашивает плечо для круга другого груза, а ставка на запрос придёт следом.
    """
    merged: list[dict[str, Any]] = []
    asks: dict[str, dict[str, Any]] = {}
    for row in rows:
        detail = row["detail"]
        conversation = detail["conversation_id"]
        ask = asks.pop(conversation, None)
        if ask is not None:
            asked = ask["detail"]
            if detail["kind"] in REPLIES[asked["kind"]] and detail["sender"] == asked["recipient"]:
                _attach_reply(ask, row)
                continue
            if asked["kind"] == "ask_price" and detail["kind"] in {"round_ask", "round_answer"}:
                asks[conversation] = ask
                merged.append(row)
                continue
            if asked["kind"] == "ask_price":
                ask["card_title"] = f"{asked['sender']} → {asked['recipient']}: запрос цены — без ответа"
        if detail["kind"] in REPLIES:
            if detail["kind"] == "ask_price":
                row["card_title"] = f"{detail['sender']} → {detail['recipient']}: запрос цены — ждёт ответа"
            asks[conversation] = row
        merged.append(row)
    return merged


def _attach_reply(ask: dict[str, Any], reply_row: dict[str, Any]) -> None:
    asked = ask["detail"]
    request = "запрос цены" if asked["kind"] == "ask_price" else _lower_tail(ask["card_title"].split(": ", 1)[1])
    reply = reply_row["card_title"].split(": ", 1)[1]
    ask["card_title"] = f"{asked['sender']} → {asked['recipient']}: {request} — {_lower_tail(reply)}"
    ask["title"] = f"{ask['title']} · {reply_row['title']}"
    ask["reply_id"] = reply_row["id"]
    asked["reply"] = reply
    asked["reply_kind"] = reply_row["detail"]["kind"]
    # Разбивка ставки ответа («откуда ставка») — в окне события склеенной строки.
    # У опроса со ставкой поля запроса не перетираются. У запроса цены в конверте уже лежит
    # ставка экспедитора: разбивка ответа ТК — про его ставку, она встаёт вместо объявленной.
    for key, value in reply_row["detail"].items():
        if key not in _RATE_DETAIL_KEYS:
            continue
        if key not in asked or asked["kind"] == "ask_price":
            asked[key] = value
    if reply_row["sim_at"] != ask["sim_at"]:
        asked["reply_at"] = reply_row["sim_at"]


def _lower_tail(text: str) -> str:
    """«Отказ: низкая ставка.» → «отказ: низкая ставка»: кусок строки, а не отдельная фраза."""
    text = text.rstrip(".")
    return f"{text[:1].lower()}{text[1:]}"


_RATE_DETAIL_KEYS = (
    "rate_rub",
    "min_rate_rub",
    "price_rub",
    "loaded_cost_rub",
    "empty_km",
    "empty_cost_rub",
    "margin_pct",
    "margin_rub",
    "position_rub",
    "decision_rub",
    "route_day_rub",
    "route_days",
    "route_empty_pct",
    "rate_basis",
    "via_round",
    "truck_id",
)


def _rate_breakdown_fields(envelope: dict[str, Any]) -> dict[str, Any]:
    """Поля разбивки ставки из конверта сообщения — в detail карточки груза."""
    return {key: envelope[key] for key in _RATE_DETAIL_KEYS if key in envelope}


def _pct_label(value: object) -> str:
    """Два знака после запятой, хвостовые нули сняты: 12.8424 → «12.84%», 6 → «6%»."""
    if not isinstance(value, (int, float)):
        return "—"
    text = f"{round(float(value), 2):.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def _leg_margin_pct(envelope: dict[str, Any]) -> float | None:
    """Прибыль плеча к его себестоимости: рейс плюс порожний.

    У круга ``margin_pct`` в конверте — маржа машины, а ``margin_rub`` — насколько ставка
    выше себестоимости этого плеча. Это не одна дробь: 65 708 рядом с 15,03% машины не делится.
    """
    rub = envelope.get("margin_rub")
    if isinstance(rub, bool) or not isinstance(rub, (int, float)):
        return None
    cost = int(envelope.get("loaded_cost_rub") or 0) + int(envelope.get("empty_cost_rub") or 0)
    if cost <= 0:
        return None
    return 100.0 * float(rub) / cost


def _journal_margin(envelope: dict[str, Any]) -> str:
    pct = envelope.get("margin_pct")
    base = ""
    # Круг: в скобках доля прибыли этого плеча, её можно сверить с рейсом и порожним в той же строке.
    if envelope.get("via_round"):
        realized = _leg_margin_pct(envelope)
        if realized is not None:
            pct = realized
            base = " к себестоимости плеча"
    return f"маржа {_money(envelope['margin_rub'])} ({_pct_label(pct)}{base})"


def _rate_breakdown_note(envelope: dict[str, Any]) -> str | None:
    """Разбивка строки журнала без знака ₽: рейс и порожний у ТК, маржа у обеих сторон.

    Порожние километры — в скобках после рублей. «база» здесь «рейс». Цена груза и
    основание ставки (потолок, ставка ТК, своя маржа) в строку не входят. После денег, через
    точку с запятой, — поправка за положение машины и оценка, по которой принято решение.
    Прямой рейс: процент — маржа машины, от которой названа ставка. Круг: процент —
    прибыль этого плеча к его себестоимости, не маржа машины и не порог пары.
    """
    kind = envelope.get("type")
    if kind in {"quote", "decline"} and "loaded_cost_rub" in envelope and "margin_rub" in envelope:
        bits = [f"рейс {_money(envelope['loaded_cost_rub'])}"]
        empty_km = int(envelope.get("empty_km") or 0)
        if empty_km > 0:
            bits.append(f"порож. {_money(envelope.get('empty_cost_rub') or 0)} ({empty_km} км)")
        bits.append(_journal_margin(envelope))
        if envelope.get("via_round"):
            bits.append("круг")
        note = " + ".join(bits)
        position = int(envelope.get("position_rub") or 0)
        if position:
            # Поправка за положение машины — оценка, а не деньги: в сумму рейса, порожнего и
            # маржи она не входит и стоит отдельно. «Оценка» — ставка плюс поправка: по ней
            # ТК приняла решение.
            sign = "+" if position > 0 else "−"
            decision = int(envelope.get("decision_rub", int(envelope.get("rate_rub") or 0) + position))
            note += f"; положение {sign}{_money(abs(position))}, оценка {_money(decision)}"
        if envelope.get("via_round") and "route_day_rub" in envelope:
            # Оценка круга целиком при этой ставке: оба плеча, оба подгона, время и конечный город.
            day = int(envelope["route_day_rub"])
            lead = "−" if day < 0 else ""
            days = f"{float(envelope.get('route_days') or 0):g}".replace(".", ",")
            note += (
                f"; маршрут {days} сут., {lead}{_money(abs(day))} на машино-день, "
                f"порожний {int(envelope.get('route_empty_pct') or 0)}%"
            )
        return note
    if kind == "offer" and "margin_rub" in envelope:
        return _journal_margin(envelope)
    return None


def _offer_lead(text: str) -> str:
    """«Моя ставка 143 675 ₽.» → «Предлагаю 143 675». Без знака ₽."""
    bare = text.replace(" ₽", "").replace("₽", "").rstrip(".").strip()
    if bare.startswith("Моя ставка "):
        return "Предлагаю " + bare.removeprefix("Моя ставка ")
    if bare.startswith("Новая ставка "):
        return "Предлагаю " + bare.removeprefix("Новая ставка ")
    if bare.startswith("Ставка прежняя:"):
        return f"Предлагаю {bare.removeprefix('Ставка прежняя:').strip()} (прежняя)"
    if bare.startswith("Ставка "):
        return "Предлагаю " + bare.removeprefix("Ставка ")
    return bare


def _journal_short(text: str, envelope: dict[str, Any]) -> str:
    """Короткая реплика журнала карточки. Диалоговый текст сообщения не меняется."""
    kind = envelope.get("type")
    if kind not in {"offer", "quote", "decline"}:
        return text
    note = _rate_breakdown_note(envelope)
    if kind == "offer":
        lead = _offer_lead(text)
        return f"{lead} ({note}" if note else lead
    stripped = text.replace(" ₽", "").replace("₽", "")
    if not note:
        return stripped
    return f"{stripped.rstrip('.')} ({note}"


def _card_title(sim: WorldSim, row: dict[str, Any]) -> str:
    """Строка журнала в карточке: груз, маршрут и слово «груз» уже в шапке."""
    detail = row["detail"]
    if row["type"] == "cargo" and "previous_price_rub" in detail:
        return f"Ставка: {_money(detail['previous_price_rub'])} → {_money(detail['price_rub'])} ₽"
    if row["type"] == "cargo" and detail.get("state"):
        # Хвост после «Груз C-… Откуда → Куда: » — состояние и то, что запись к нему добавляет (например, прибыль).
        head = f"Груз {detail['cargo_id']} {sim._route(detail.get('origin'), detail.get('dest'))}: "
        text = row["title"][len(head) :] if row["title"].startswith(head) else label(detail["state"])
        return text[:1].upper() + text[1:]
    if row["type"] == "truck":
        text = f"{detail['truck_id']} {label(detail['state'])}"
        if detail.get("empty_from") and detail.get("origin"):
            text += f", порожний перегон {sim._route(detail['empty_from'], detail['origin'])}"
        if detail.get("pickup_at"):
            text += f", подача {_when(detail['pickup_at'])}"
        if detail["state"] == "free" and detail.get("city"):
            text += f" · {sim._city_name(detail['city'])}"
        return text
    if row["type"] == "deal" and detail.get("carrier_id"):
        if detail.get("kind") == "own_fleet":
            return f"Сделка {detail['deal_id']}: {detail['carrier_id']} своим парком, {_money(detail['customer_price_rub'])} ₽"
        return (
            f"Сделка {detail['deal_id']}: {detail['forwarder_id']} → {detail['carrier_id']}, "
            f"{_money(detail['carrier_rate_rub'])} ₽"
        )
    title: str = row["title"]
    return title


def _messages(sim: WorldSim, conversation_id: str) -> list[BusMessage]:
    return sim.bus.messages_in(conversation_id)


def _human(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[-1].startswith(PREFIX):
        lines = lines[:-1]
    return "\n".join(lines).strip()
