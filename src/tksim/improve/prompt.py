"""Текст запроса к модели между месячными прогонами. Только ТК1, без чужих ₽/км."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from tksim.agents.daily import ISOLATION, company_numbers, format_param, numbers_text, scheme_outline
from tksim.scenario import Company
from tksim.world.clock import ensure_msk

_OBJECTIVE = (
    "Максимизировать признанную прибыль ТК1 за весь прогон: выручка минус себестоимость "
    "рейсов минус дневные доли фиксированных расходов. Сравнение прогонов — по этому итогу."
)


def build_improve_prompt(
    company: Company,
    *,
    actions: dict[str, Any],
    history: list[dict[str, Any]],
    sim_start: datetime,
    sim_end: datetime,
) -> str:
    """Запрос после прогона. Ответ — числа схемы и reasoning; ₽/км в ответ не входят."""
    numbers = company_numbers(company)
    data = {
        "company_id": company.company_id,
        "horizon": {
            "sim_start": ensure_msk(sim_start).isoformat(),
            "sim_end": ensure_msk(sim_end).isoformat(),
        },
        "objective": _OBJECTIVE,
        "isolation": ISOLATION,
        "given_cost": {
            "loaded_rub_per_km": company.cost_rub_per_km,
            "empty_rub_per_km": company.empty_cost_rub_per_km,
            "note": "Себестоимость этой ТК. В ответ не входит и между прогонами не меняется.",
        },
        "this_run": actions,
        "runs": history,
        "parameters": {number.key: number.value for number in numbers},
    }
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    loaded = "нет" if company.cost_rub_per_km is None else format_param(company.cost_rub_per_km)
    empty = "нет" if company.empty_cost_rub_per_km is None else format_param(company.empty_cost_rub_per_km)
    return (
        "Ты разбираешь законченный прогон и готовишь числа схемы ТК1 к следующему такому же прогону.\n"
        "Меняются только числа схемы: параметры ТК и числа блоков. Блоки, связи, парк, дом, "
        "фиксированные расходы и чужие компании не меняются. Ставки ATI не задаются. "
        f"₽/км не выдумываются: гружёный {loaded}, порожний {empty}. Эти числа в ответ не входят.\n"
        "Следующий прогон начнётся с нуля с тем же зерном и тем же горизонтом. "
        "Дневной агент внутри прогона выключен: числа не плывут по вечерам.\n"
        f"{ISOLATION}\n"
        f"{_OBJECTIVE}\n"
        "В runs — прошлые прогоны этого цикла и текущий: прибыль ТК1 и какая правка схемы его дала. "
        "Если правка не подняла прибыль, не повторяй её вслепую.\n"
        f"Верни JSON ровно с этими числами ({len(numbers)}) и строкой reasoning на русском. "
        "Все числа обязательны, даже если число не меняется. "
        "Число вне своих границ — отказ: не изменится ничего. "
        "reasoning объясняет, какие действия ТК1 в этом прогоне ведут к правке.\n"
        "Числа (ключ — что это; границы; сейчас):\n"
        f"{numbers_text(numbers)}"
        "Формула маржи машины, пункты: направление − скидка простоя + надбавка цепочки, "
        "затем зажим в margin_min…margin_max. Чужой запрос берёт эту маржу минус concession_step. "
        "Пара «в круг» — общая маржа строго больше round_trip_margin_pct; норма маршрута — "
        "route_day_min рублей на машино-день, она снижается за простой route_day_wait_hours. "
        "Учёт ценности города — position_value_share_pct, очередь своих машин — wait_day_cost. "
        "Новая ₽/км не задаётся: себестоимость считает симуляция из уже заданных ₽/км.\n"
        f"{scheme_outline(company)}"
        f"Данные прогона:\n{payload}"
    )
