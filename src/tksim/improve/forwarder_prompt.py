"""Запрос к модели между месячными прогонами экспедитора. Только его данные, без чужих ₽/км."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tksim.agents.daily import numbers_text
from tksim.algorithm import AlgorithmError, Number, reachable
from tksim.forwarder_algorithm import (
    BLOCKS,
    INHERITED,
    ForwarderAlgorithm,
    scheme_numbers,
    with_numbers,
)
from tksim.scenario import Company
from tksim.world.clock import ensure_msk

SCHEME_SYSTEM = (
    "Отвечай только JSON по схеме. reasoning — по-русски. "
    "Не выдумывай ставки ATI и ₽/км: в ответе только числа схемы Эксп1 и reasoning."
)
PROPOSAL_SYSTEM = (
    "Отвечай только JSON по переданной схеме. reasoning — по-русски. "
    "В ответе список предложений и reasoning, не числа схемы. "
    "Не выдумывай ставки ATI и ₽/км."
)


def inherited_numbers(company: Company) -> dict[str, float]:
    """Числа компании, которыми пустой блок заменяет своё. Пол маржи и очередь ТК сюда не входят."""
    return {key: float(getattr(company.policy, key)) for key in INHERITED}


def company_numbers(company: Company) -> tuple[Number, ...]:
    return scheme_numbers(company.forwarder_flow, inherited_numbers(company))


@dataclass(frozen=True, slots=True)
class ParsedScheme:
    """Ответ модели: схема экспедитора с новыми числами блоков и сами числа."""

    algorithm: ForwarderAlgorithm
    values: dict[str, float]
    reasoning: str


def parse_patch(text: str, company: Company) -> ParsedScheme | str:
    """Патч либо русская причина отказа. Лишнее поле и число вне границ — отказ целиком."""
    if not text or not text.strip():
        return "пустой ответ"
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "неверная форма ответа"
    numbers = company_numbers(company)
    if not isinstance(data, dict) or set(data) != {*(number.key for number in numbers), "reasoning"}:
        return "неверная форма ответа"
    values: dict[str, float] = {}
    for number in numbers:
        value = data[number.key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            return "неверная форма ответа"
        values[number.key] = float(value)
    reasoning = data["reasoning"]
    if not isinstance(reasoning, str) or not reasoning.strip():
        return "неверная форма ответа"
    try:
        algorithm = with_numbers(company.forwarder_flow, values, inherited_numbers(company))
    except AlgorithmError as exc:
        return f"неверное значение: {exc}"
    return ParsedScheme(algorithm=algorithm, values=values, reasoning=reasoning.strip())


def response_format(numbers: Sequence[Number]) -> dict[str, Any]:
    """Строгая схема ответа: ровно числа схемы экспедитора и reasoning."""
    properties: dict[str, Any] = {
        number.key: {"type": "integer" if number.integer else "number", "description": number.label}
        for number in numbers
    }
    properties["reasoning"] = {"type": "string"}
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "exp1_scheme_numbers",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": properties,
                "required": [*(number.key for number in numbers), "reasoning"],
            },
        },
    }


PROPOSAL_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "exp1_parameter_ideas",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "proposals": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "name": {"type": "string"},
                            "why": {"type": "string"},
                        },
                        "required": ["name", "why"],
                    },
                },
                "reasoning": {"type": "string"},
            },
            "required": ["proposals", "reasoning"],
        },
    },
}


def build_improve_prompt(
    company: Company,
    *,
    actions: dict[str, Any],
    history: list[dict[str, Any]],
    sim_start: datetime,
    sim_end: datetime,
) -> str:
    """Запрос после прогона. Ответ — числа блоков схемы и reasoning. ₽/км в ответ не входят."""
    name = company.company_id
    numbers = company_numbers(company)
    objective = (
        f"Максимизировать признанную прибыль {name} за весь прогон: цена груза минус ставка ТК "
        "минус дневные доли фиксированных расходов. Прибыль признаётся при доставке. "
        "Сравнение прогонов — по этой сумме: лучше только строго больше предыдущего прогона."
    )
    visible = (
        f"В данных только то, что видел {name}: его сделки, его диалоги и грузы, "
        "в чьей видимости он есть (свой груз и общий лот, который ему показали). "
        "Общей доски нет. Чужих журналов, чужих проводок, чужих схем и скрытых лотов нет. "
        f"Чужая реплика есть только из диалога, где {name} был стороной. "
        "₽/км перевозчиков в этих данных нет."
    )
    data = {
        "company_id": name,
        "horizon": {
            "sim_start": ensure_msk(sim_start).isoformat(),
            "sim_end": ensure_msk(sim_end).isoformat(),
        },
        "objective": objective,
        "isolation": visible,
        "this_run": actions,
        "runs": history,
        "parameters": {number.key: number.value for number in numbers},
    }
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True)
    return (
        f"Ты разбираешь законченный прогон и готовишь числа схемы {name} к следующему такому же прогону.\n"
        "Меняются только числа его схемы: общие числа и числа блоков. Порядок готовых ТК — выбор, "
        "не число, в этот ответ не входит. Блоки, связи, дом, фиксированные расходы, "
        "пол маржи, число ТК в раунде и чужие компании не меняются. "
        "Ставки ATI не задаются. ₽/км не выдумываются и в ответ не входят: "
        f"у {name} своих ₽/км нет, себестоимость рейса считает ТК, которая везёт.\n"
        "Следующий прогон начнётся с нуля с тем же зерном и тем же горизонтом. "
        "Дневной агент внутри прогона выключен: числа не плывут по вечерам.\n"
        f"{visible}\n"
        f"{objective}\n"
        f"В runs — прошлые прогоны этого цикла и текущий: признанная прибыль {name} "
        "и какая правка схемы его дала. Если правка не подняла прибыль, не повторяй её вслепую.\n"
        f"Верни JSON ровно с этими числами ({len(numbers)}) и строкой reasoning на русском. "
        "Все числа обязательны, даже если число не меняется. "
        "Число вне своих границ — отказ: не изменится ничего. "
        f"reasoning объясняет, какие действия {name} в этом прогоне ведут к правке.\n"
        "Пустое число блока — «как в настройках компании». Если вернуть то же значение, "
        "число останется пустым и блок дальше идёт за настройками компании.\n"
        "Числа (ключ — что это; границы; сейчас):\n"
        f"{numbers_text(numbers)}"
        "Стартовая маржа — желаемая маржа блока «Назначить стартовую маржу». "
        "Если разброс ставок ATI на направлении больше среднего, к ней добавляется случайная доля надбавки. "
        "Ниже пола маржи рабочая маржа не опускается: пол живёт в настройках компании, не в схеме. "
        "Ставка раунда — цена груза × (1 − маржа), не выше самой дешёвой приемлемой встречной. "
        "Окно сбора — сколько минут экспедитор ждёт ответ ТК, прежде чем снять молчаливый опрос. "
        "Разрыв ставки ТК — на сколько процентов ставка ТК должна быть выше ставки экспедитора, "
        "чтобы диалог закрылся без своей цены. "
        "Шаг и пауза снижения маржи включают следующий раунд после отказа «низкая ставка». "
        "Порог отказов low_rate_carriers — сколько разных ТК в раунде должны так отказать, "
        "прежде чем снижать маржу; 1 — достаточно одного. "
        "Запас до конца дня reply_reserve_min — свои новые диалоги раньше системной тишины; "
        "0 — только общая тишина, чужих компаний запас не касается. "
        "ТК в первом опросе first_ask_limit — сколько ТК сразу получают первый запрос со ставкой экспедитора; "
        "0 — столько же, сколько в очереди следующих раундов, длину очереди это не меняет. "
        "Новый раунд через — пауза в рабочих часах, когда снижать маржу нечего. "
        "Ожидание ответа на сделку — сколько минут ждать «Подтверждаю перевозку», "
        "прежде чем предложить сделку следующей готовой ТК.\n"
        f"{scheme_outline(company)}"
        f"Данные прогона:\n{payload}"
    )


def build_proposal_prompt(company: Company, *, actions: dict[str, Any]) -> str:
    """Второй запрос: какие ещё параметры стоит вынести в настройки. Числа не меняет."""
    name = company.company_id
    numbers = company_numbers(company)
    return (
        f"Ты смотришь схему {name} и предлагаешь, какие ещё параметры стоит вынести в настройки, "
        "чтобы ход компании можно было крутить точнее. Это список предложений, не правка.\n"
        "Не возвращай числа схемы и не предлагай менять ₽/км, ставки ATI, блоки и связи. "
        "Каждый пункт — короткое имя и зачем он. Если новых параметров не нужно, верни пустой список.\n"
        f"В данных только то, что видел {name}. Чужих журналов и чужих ₽/км нет.\n"
        "Числа, которые уже есть в схеме:\n"
        f"{numbers_text(numbers)}"
        f"{scheme_outline(company)}"
        f"Что {name} видел в прогоне:\n"
        f"{json.dumps(actions, ensure_ascii=False, sort_keys=True)}"
    )


def scheme_outline(company: Company) -> str:
    """Схема экспедитора словами: входы, проверки и где стоит каждое число."""
    flow = company.forwarder_flow
    name = company.company_id
    live = reachable(flow)
    lines = [f"Схема, по которой {name} ведёт переговоры с ТК (её числа — в списке выше):"]
    for entry_type in ("fw_cargo", "fw_round", "fw_step", "fw_confirm", "fw_asked"):
        entry = flow.entry(entry_type)
        if entry is None:
            continue
        lines.append(f"Вход «{entry.label}»:")
        queue = [flow.follow(entry, "next")]
        seen: set[str] = set()
        while queue:
            node = queue.pop(0)
            if node is None or node.node_id in seen:
                continue
            seen.add(node.node_id)
            keys = [f"{node.node_id}__{spec.key}" for spec in node.block.params if spec.numeric]
            number = f" (число {', '.join(keys)})" if keys else ""
            if node.block.group == "check":
                yes, no = flow.follow(node, "yes"), flow.follow(node, "no")
                lines.append(f"- «{node.label}»{number}: да → {_end(yes)}; нет → {_end(no)}.")
                queue[0:0] = [yes, no]
                continue
            if node.block.ports:
                after = flow.follow(node, "next")
                lines.append(f"- «{node.label}»{number}: далее → {_end(after)}.")
                queue.insert(0, after)
                continue
            lines.append(f"- «{node.label}»{number}.")
    kinds: list[str] = []
    for node in flow.nodes:
        if node.node_id in live and node.block.opens is None and node.type not in kinds:
            kinds.append(node.type)
    if kinds:
        lines.append("Что делают блоки:")
        lines.extend(f"- «{BLOCKS[kind].title}» — {BLOCKS[kind].hint}" for kind in kinds)
    return "".join(f"{line}\n" for line in lines)


def _end(node: Any) -> str:
    if node is None:
        return "выход не подключён"
    label = getattr(node, "label", None)
    return "выход не подключён" if not isinstance(label, str) else f"«{label}»"


def values_map(company: Company) -> dict[str, float]:
    return {number.key: number.value for number in company_numbers(company)}


def labels_map(company: Company) -> dict[str, str]:
    return {number.key: number.label for number in company_numbers(company)}
