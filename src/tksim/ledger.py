"""Прибыль по сделкам: ТК = цена − себестоимость, экспедитор = ставка заказчика − ставка ТК.

Прибыль признаётся при доставке. Суммы — целые рубли (половина вверх).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from tksim.money import rubles


@dataclass(frozen=True, slots=True)
class ProfitLine:
    """Одна сторона сделки: выручка, себестоимость или ставка перевозчика, итог."""

    company_id: str
    role: str  # carrier | forwarder
    revenue_rub: int
    cost_rub: int
    profit_rub: int
    cost_kind: str  # run_cost | carrier_rate


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    entry_id: str
    company_id: str
    deal_id: str
    cargo_id: str
    role: str
    revenue_rub: int
    cost_rub: int
    profit_rub: int
    cost_kind: str
    recognized: bool
    sim_at: datetime | None


_MONTHS_RU = (
    "",
    "январь",
    "февраль",
    "март",
    "апрель",
    "май",
    "июнь",
    "июль",
    "август",
    "сентябрь",
    "октябрь",
    "ноябрь",
    "декабрь",
)


def fixed_month_label(moment: datetime) -> str:
    """Подпись проводки фиксированных расходов: месяц симуляции, МСК."""
    return f"фиксированные расходы, {_MONTHS_RU[moment.month]} {moment.year}"


def deal_profit_lines(
    *,
    kind: str,
    customer_id: str,
    carrier_id: str,
    customer_price_rub: float | None,
    carrier_rate_rub: float | None,
    run_cost_rub: int,
) -> list[ProfitLine]:
    """Ожидаемая или фактическая прибыль по сторонам сделки. Сорванные грузы сюда не попадают."""
    customer = rubles(customer_price_rub or 0)
    carrier_rate = rubles(carrier_rate_rub if carrier_rate_rub is not None else (customer_price_rub or 0))
    run_cost = run_cost_rub
    lines: list[ProfitLine] = []
    if kind == "own_fleet":
        # ТК везёт напрямую: цена = то, что платит заказчик; себестоимость — правило симулятора.
        lines.append(
            ProfitLine(
                company_id=carrier_id,
                role="carrier",
                revenue_rub=customer,
                cost_rub=run_cost,
                profit_rub=customer - run_cost,
                cost_kind="run_cost",
            )
        )
        return lines
    # Эксп → ТК: у экспедитора разница ставок, у ТК ставка минус себестоимость.
    if customer_id != carrier_id:
        lines.append(
            ProfitLine(
                company_id=customer_id,
                role="forwarder",
                revenue_rub=customer,
                cost_rub=carrier_rate,
                profit_rub=customer - carrier_rate,
                cost_kind="carrier_rate",
            )
        )
    lines.append(
        ProfitLine(
            company_id=carrier_id,
            role="carrier",
            revenue_rub=carrier_rate,
            cost_rub=run_cost,
            profit_rub=carrier_rate - run_cost,
            cost_kind="run_cost",
        )
    )
    return lines
