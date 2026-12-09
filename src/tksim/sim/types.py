"""Общие записи прогона: предложение, переговоры, сделка, сводка."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from tksim.labels import label
from tksim.sim.planner import TripPlan
from tksim.world.clock import MSK

# Предложение живо, пока по нему не заключена сделка, не было отказа и снятия.
LIVE_STATES = frozenset({"ready", "proposed", "agreed"})


def _money(value: float) -> str:
    return f"{round(value):,}".replace(",", "\u00a0")


def _when(value: str | None) -> str | None:
    """Дата симуляции: «dd.mm hh:mm», московское время."""
    if not value:
        return None
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is not None:
        moment = moment.astimezone(MSK)
    return f"{moment:%d.%m %H:%M}"


def _reply_text(offer: Offer, kind: str, fields: dict[str, Any]) -> str:
    if kind == "ready":
        pickup = _when(fields.get("eta_pickup"))
        text = f"Готов, машина {fields.get('truck_id')}"
        return f"{text}, подача {pickup}." if pickup else f"{text}."
    if kind == "quote":
        rate = fields.get("rate_rub", fields.get("min_rate_rub"))
        return f"Готов от {_money(rate)} ₽." if rate is not None else "Готов назвать ставку."
    if kind == "propose_deal":
        rate = fields.get("rate_rub", offer.rate_rub)
        return f"Предлагаю заключить сделку по ставке {_money(rate)} ₽."
    if kind == "deal_confirm":
        return "Подтверждаю перевозку."
    if kind == "decline":
        text = f"Отказ: {label(fields.get('reason'))}."
        if fields.get("reason") == "low_rate" and fields.get("min_rate_rub") is not None:
            text += f" Готов от {_money(fields['min_rate_rub'])} ₽."
        return text
    if kind == "scheduled":
        return f"Рейс назначен, сделка {fields.get('deal_id')}."
    return kind


@dataclass
class Offer:
    """Опрос экспедитора и ответы ТК по одному грузу.

    Первый шаг диалога — ``ask_price``: экспедитор называет свою ставку в сообщении и спрашивает
    ставку ТК. ТК отвечает ``quoted`` со своей. В записи запроса ``rate_rub`` остаётся 0: объявленная
    сумма живёт в сообщении, решение ТК идёт как по запросу цены. Дальше: sent (опрос со ставкой) →
    ready (ТК готово, машина-кандидат без брони) →
    proposed (экспедитор предложил сделку) → agreed (ТК подтвердило перевозку) →
    confirmed (машина забронирована, сделка). Боковые исходы: declined, released.
    """

    offer_id: str
    cargo_id: str
    forwarder_id: str
    carrier_id: str
    round: int
    rate_rub: float
    state: str
    reason: str | None = None
    truck_id: str | None = None
    eta: datetime | None = None
    conversation_id: str | None = None
    counter_rate_rub: int | None = None
    ready_at: datetime | None = None
    stall_until: datetime | None = None
    # Блок «Ожидание» схемы ТК, на котором стоит предложение: решение пойдёт дальше по его выходу.
    stall_node: str | None = None
    ask_price: bool = False
    # После слишком высокой встречной ждём полного покрытия ставки, даже если разрыв сократился.
    high_ask_closed: bool = False
    # Ставка круга: второе плечо. Сделка по нему закрывается до согласия на этот груз.
    round_cargo_id: str | None = None
    round_offer_id: str | None = None
    round_partner_first: bool = False


@dataclass
class Negotiation:
    forwarder_id: str
    margin_pct: float
    round: int = 0
    collect_until: datetime | None = None
    offered: dict[str, str] = field(default_factory=dict)
    next_round_at: datetime | None = None
    chosen: str | None = None
    pending_cut: bool = False
    countered: set[str] = field(default_factory=set)
    counters: dict[str, int] = field(default_factory=dict)
    proposed: list[str] = field(default_factory=list)
    deal_wait_until: datetime | None = None
    # Первый раунд ещё не ушёл: запрос цены, в тексте которого экспедитор уже назвал свою ставку.
    price_asked: bool = False
    # Ставка круга: второе плечо, без которого эта ставка не держится. Сделка по нему — до согласия здесь.
    round_cargo_id: str | None = None
    round_offer_id: str | None = None
    round_partner_first: bool = False
    # Очередь последовательного опроса со ставкой: следующий offer — после отказа / таймаута / снятия.
    queue: list[str] = field(default_factory=list)
    pending_rates: dict[str, float] = field(default_factory=dict)
    # Откуда ставка в очереди: margin | counter | ceiling — для разбивки в карточке.
    pending_basis: dict[str, str] = field(default_factory=dict)
    awaiting_counter: set[str] = field(default_factory=set)


@dataclass
class Board:
    """Одно окно сбора на ТК. Длительность кидается с первым оффером пачки."""

    until: datetime
    offer_ids: list[str] = field(default_factory=list)
    # Оффер → блок «Ожидание» схемы ТК, который поставил его в окно.
    nodes: dict[str, str] = field(default_factory=dict)


@dataclass
class Deal:
    deal_id: str
    cargo_id: str
    kind: str
    customer_id: str
    carrier_id: str
    truck_id: str
    offer_id: str | None
    customer_price_rub: float | None
    carrier_rate_rub: float | None
    vat_basis: str
    created_at: datetime
    pair_cargo_id: str | None = None
    pair_deal_id: str | None = None
    # Фактическая себестоимость фиксируется при доставке вместе с проводками.
    loaded_cost_rub: int | None = None
    empty_cost_rub: int | None = None
    # Поправка за положение машины на момент бронирования: доля разницы ценности города выгрузки
    # и города, где машина стояла перед рейсом. Это оценка, а не деньги: в ставку, себестоимость
    # и прибыль сделки она не входит. Плюс — рейс вывел машину в город лучше, минус — в город хуже.
    # Решение о рейсе принималось по сумме «ставка + поправка».
    position_rub: int = 0


@dataclass(frozen=True)
class Booking:
    plan: TripPlan
    kind: str
    customer: str
    rate: float | None
    offer_id: str | None
    pair_cargo_id: str | None = None


@dataclass
class Rating:
    """Рейтинг, который наблюдатель держит о контрагенте: запросы, «Готов», отмены и доставки.

    Ключ в мире — (наблюдатель, субъект). Экспедитор копит запросу/«Готов» по ТК.
    Отмена предварительно заключенной сделки (`proposed` / `agreed`) пишет груз в
    ``cancels`` у пострадавшей стороны (рейтинг отменяющего в её глазах).
    Завершённая перевозка между двумя фирмами пишет груз в ``delivered`` у каждой
    стороны о другой: ``_score`` растёт на ``delivery_rating_increment`` из настроек
    наблюдателя за каждый такой груз. Свой парк не пишет.
    """

    asked: set[str] = field(default_factory=set)
    ready: set[str] = field(default_factory=set)
    cancels: set[str] = field(default_factory=set)
    delivered: set[str] = field(default_factory=set)

    @property
    def requests(self) -> int:
        return len(self.asked)

    @property
    def accepted(self) -> int:
        return len(self.ready)


@dataclass(frozen=True, slots=True)
class PriceRaise:
    cargo_id: str
    previous_rub: float
    price_rub: float
    sim_at: datetime


@dataclass(frozen=True, slots=True)
class Summary:
    created: int
    delivered: int
    expired: int
    open: int
    loaded_km: int
    empty_km: int
    empty_share: float
    # Доли рабочего времени парка со старта: с грузом (загрузка), порожний подгон, простой. В сумме — 1.
    utilization: float
    deadhead_time_share: float = 0.0
    idle_share: float = 0.0
