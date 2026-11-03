"""Русские подписи статусов, причин и типов конверта для журнала и диалогов."""

from __future__ import annotations

STATUS_RU = {
    "free": "свободна",
    "held": "бронь",
    "in_transit": "в рейсе",
    "new": "новый",
    "searching": "поиск",
    "assigned": "назначен",
    "loading": "погрузка",
    "delivered": "доставлен",
    "expired": "снят",
    "sent": "отправлено",
    "ready": "готов",
    "quoted": "ставка ТК",
    "proposed": "предложение сделки",
    "agreed": "подтверждение перевозки",
    "declined": "отказ",
    "confirmed": "подтверждено",
    "released": "снято",
    "own_fleet": "свой парк",
    "carriage": "перевозка",
    "paused": "пауза",
    "running": "идёт",
    "profit": "прибыль",
    "carrier": "ТК",
    "forwarder": "экспедитор",
    "run_cost": "себестоимость",
    "carrier_rate": "ставка перевозчика",
    "fixed": "фиксированные расходы",
    "fixed_day": "фиксированные расходы",
    "earned": "заработано",
    "expected": "ожидается",
    "to_pickup": "подгон",
    "unloading": "выгрузка",
}

REASON_RU = {
    "no_truck": "нет машины",
    "late": "не успеть к погрузке",
    "low_rate": "низкая ставка",
    "truck_busy": "машина занята",
    "expired": "срок вышел",
    "day_end": "конец дня",
}

ENVELOPE_RU = {
    "ask_price": "запрос цены",
    "quote": "ставка ТК",
    "offer": "предложение",
    "propose_deal": "предложение сделки",
    "deal_confirm": "подтверждение перевозки",
    "decline": "отказ",
    "scheduled": "назначение",
    "release": "снятие",
    "round_ask": "проверка круга",
    "round_answer": "ответ по кругу",
}


def labels_payload() -> dict[str, str]:
    """Один словарь подписей для журнала и обеих страниц."""
    merged = dict(STATUS_RU)
    merged.update(REASON_RU)
    merged.update(ENVELOPE_RU)
    return merged


def label(value: object | None) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    text = str(value)
    return STATUS_RU.get(text) or REASON_RU.get(text) or ENVELOPE_RU.get(text) or text


def truck_title(
    truck_id: str,
    state: str,
    *,
    city: str,
    city_in: str = "",
    origin: str | None = None,
    dest: str | None = None,
    empty_from: str | None = None,
    cargo_id: str | None = None,
    pickup: str | None = None,
) -> str:
    """Запись о машине в журнале. Города — русские названия, city_in — город стоянки в предложном падеже."""
    if state == "free":
        return f"{truck_id} свободна в {city_in}" if city_in else f"{truck_id} свободна: {city}"
    if not (origin and dest):
        tail = f", груз {cargo_id}" if cargo_id else ""
        return f"{truck_id} {label(state)}: {city}{tail}"
    route = f"{origin} → {dest}"
    if empty_from and empty_from != origin:
        route = f"{empty_from} → {origin} порожний, далее {route}"
    text = f"{truck_id} {label(state)}: {route}"
    if cargo_id:
        text += f", груз {cargo_id}"
    if pickup and state == "held":
        text += f", подача {pickup}"
    return text
