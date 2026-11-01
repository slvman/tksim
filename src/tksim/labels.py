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
    "accepted": "принято",
    "declined": "отказ",
    "confirmed": "подтверждено",
    "released": "снято",
    "own_fleet": "свой парк",
    "carriage": "перевозка",
    "paused": "пауза",
    "running": "идёт",
    "picked_up": "погрузка",
    "status": "статус",
    "profit": "прибыль",
    "carrier": "ТК",
    "forwarder": "экспедитор",
    "run_cost": "себестоимость",
    "carrier_rate": "ставка перевозчика",
    "earned": "заработано",
    "expected": "ожидается",
    "to_pickup": "подгон",
    "unloading": "выгрузка",
}

REASON_RU = {
    "no_truck": "нет машины",
    "late": "не успеть к погрузке",
    "low_rate": "низкая ставка",
    "reserved_own": "оставлена под свой груз",
    "hold_expired": "истекла бронь",
    "expired": "срок вышел",
}

ENVELOPE_RU = {
    "offer": "предложение",
    "accept": "принятие",
    "decline": "отказ",
    "scheduled": "назначение",
    "release": "снятие",
    "status": "статус",
    "picked_up": "погрузка",
    "delivered": "доставка",
}


def label(value: object | None) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    text = str(value)
    return STATUS_RU.get(text) or REASON_RU.get(text) or ENVELOPE_RU.get(text) or text
