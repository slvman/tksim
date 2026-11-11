"""Алгоритм ответа ТК на ставку экспедитора: блоки, связи и числа одной компании.

Схема — два входа и цепочки блоков от каждого:

- «Экспедитор назвал ставку» — пришёл опрос со ставкой;
- «Экспедитор предложил сделку» — пришло предложение сделки после «Готов».

Агент ТК (``tksim.agents.carrier``) идёт от входа по связям до блока-исхода. Проверка
выбирает выход «да» или «нет», ответ закрывает проход. Блок «Ожидание» останавливает
проход, а когда ждать больше нечего, решение идёт дальше по его выходу: что стоит после
ожидания, то и решает. Встроенная схема повторяет порядок шагов, который раньше был зашит в коде.

Здесь только модель: разбор, проверка и запись в JSON. Файл с вариантами компаний и
правка живого прогона — в ``tksim.web.algorithm``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from functools import lru_cache
from typing import Any, cast

VERSION = 1
MAX_NODES = 120

ARRIVAL = "arrival"
# Стадия без своего входа: в неё решение попадает по выходу ожидания опроса.
WINDOW = "window"
DEAL = "deal"
STAGE_RU = {
    ARRIVAL: "после ставки экспедитора",
    WINDOW: "после окна ожидания",
    DEAL: "после предложения сделки",
}

# Блок «Ожидание» один, а чего ТК ждёт — его настройка. От неё зависит, где блок может стоять.
WAIT = "wait"
WAIT_WINDOW = "window"
WAIT_RIVAL = "rival"
WAIT_CHOICES = (
    (WAIT_WINDOW, "опрос дороже или круг"),
    (WAIT_RIVAL, "исход выгодного диалога"),
)
WAIT_STAGES: dict[str, tuple[str, ...]] = {WAIT_WINDOW: (ARRIVAL,), WAIT_RIVAL: (DEAL,)}
# Прежние два блока ожидания: сохранённые схемы с ними читаются как «Ожидание» с настройкой.
_LEGACY_WAIT = {"wait_window": WAIT_WINDOW, "stall": WAIT_RIVAL}
# Прежний вход «Окно ожидания закрылось»: его цепочка теперь идёт от выхода блока «Ожидание».
_LEGACY_WINDOW_ENTRY = "window_closed"

REASONS = ("no_truck", "late", "low_rate", "truck_busy")
AUTO_REASON = "auto"
REASON_CHOICES = (
    (AUTO_REASON, "по ситуации"),
    ("low_rate", "низкая ставка"),
    ("no_truck", "нет машины"),
    ("late", "не успеть к погрузке"),
    ("truck_busy", "машина занята"),
)

# Поля, которые в прогоне живут в CarrierTuning: их по вечерам может менять дневной агент.
TUNING_KEYS = (
    "home_direction_margin",
    "idle_margin_discount",
    "chain_surcharge",
    "round_trip_margin_pct",
    "concession_step",
)

ParamValue = float | int | str | bool | None


class AlgorithmError(ValueError):
    """Схема не проходит проверку. Текст — для человека, на русском."""


@dataclass(frozen=True, slots=True)
class ParamSpec:
    key: str
    label: str
    kind: str  # number | integer | choice | flag
    default: ParamValue
    unit: str = ""
    hint: str = ""
    # None в значении — «как в настройках компании»: число берётся из этого поля политики.
    inherit: str | None = None
    minimum: float | None = 0.0
    positive: bool = False
    choices: tuple[tuple[str, str], ...] = ()
    group: str = ""
    # (ключ, значение): поле действует, только пока соседняя настройка блока стоит в этом значении.
    when: tuple[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "default": self.default,
            "unit": self.unit,
            "hint": self.hint,
            "inherit": self.inherit,
            "minimum": self.minimum,
            "positive": self.positive,
            "choices": [{"value": value, "label": label} for value, label in self.choices],
            "group": self.group,
            "when": None if self.when is None else {"key": self.when[0], "value": self.when[1]},
        }


@dataclass(frozen=True, slots=True)
class BlockType:
    key: str
    title: str
    # entry — вход, check — проверка «да / нет», wait — ожидание с выходом «далее», answer — ответ экспедитору.
    group: str
    hint: str
    ports: tuple[tuple[str, str], ...] = ()
    stages: tuple[str, ...] = (ARRIVAL, WINDOW, DEAL)
    params: tuple[ParamSpec, ...] = ()
    # Вход: стадия, которую он открывает.
    opens: str | None = None
    # (ключ настройки, значение → стадии): место блока зависит от его настройки.
    stages_by: tuple[str, tuple[tuple[str, tuple[str, ...]], ...]] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "title": self.title,
            "group": self.group,
            "hint": self.hint,
            "ports": [{"key": key, "label": label} for key, label in self.ports],
            "stages": list(self.stages),
            "params": [spec.to_dict() for spec in self.params],
            "entry": self.opens is not None,
            "stages_by": None
            if self.stages_by is None
            else {"key": self.stages_by[0], "stages": {value: list(stages) for value, stages in self.stages_by[1]}},
        }


_YES_NO = (("yes", "да"), ("no", "нет"))
_NEXT = (("next", "далее"),)

BLOCK_LIST: tuple[BlockType, ...] = (
    BlockType(
        "start",
        "Экспедитор назвал ставку",
        "entry",
        "Вход: экспедитор прислал опрос со своей ставкой. Отсюда начинается решение.",
        ports=_NEXT,
        stages=(ARRIVAL,),
        opens=ARRIVAL,
    ),
    BlockType(
        "proposal",
        "Экспедитор предложил сделку",
        "entry",
        "Вход: после «Готов» экспедитор предложил сделку.",
        ports=_NEXT,
        stages=(DEAL,),
        opens=DEAL,
    ),
    BlockType(
        "has_trucks",
        "Есть машины в парке?",
        "check",
        "«Да», если у ТК есть хотя бы одна машина.",
        ports=_YES_NO,
    ),
    BlockType(
        "on_time",
        "Успевает к погрузке?",
        "check",
        "«Да», если хотя бы одна машина встаёт под погрузку до снятия груза и не превышает "
        "лимит незавершённых рейсов.",
        ports=_YES_NO,
    ),
    BlockType(
        "not_held",
        "Машина свободна от своего груза?",
        "check",
        "«Да», если среди успевающих машин есть не удержанная под свой груз ТК в городе, "
        "откуда она поедет.",
        ports=_YES_NO,
    ),
    BlockType(
        "covers_quote",
        "Ставка не ниже «Готов от»?",
        "check",
        "«Готов от» — меньшая из прямой ставки ближайшей машины и ставки круга. «Нет» — "
        "ставка экспедитора ниже или назвать ставку нечем: нет доступной машины.",
        ports=_YES_NO,
    ),
    BlockType(
        "covers_margin",
        "Покрывает маржу + запас?",
        "check",
        "Ставка ≥ себестоимость рейса × (1 + маржа машины + запас). Считается по машине, "
        "которую ТК назвала бы в ответе.",
        ports=_YES_NO,
        params=(
            ParamSpec(
                "extra",
                "Запас к марже машины",
                "number",
                5.0,
                unit="п.",
                hint="Пункты поверх маржи машины. Меньше запас — чаще мгновенный ответ.",
                minimum=None,
            ),
        ),
    ),
    BlockType(
        "passes_threshold",
        "Проходит порог или круг?",
        "check",
        "«Да», если ставка проходит маржу хотя бы одной доступной машины или собирает с её "
        "другим рейсом круг. Для ставки круга — если круг ещё собирается.",
        ports=_YES_NO,
    ),
    BlockType(
        "round_named",
        "Названа ставка круга?",
        "check",
        "«Да», если ставка экспедитора ниже прямой и держится только вместе со вторым плечом.",
        ports=_YES_NO,
    ),
    BlockType(
        "candidate_taken",
        "Машину забрала другая сделка?",
        "check",
        "«Да», если машину, названную в «Готов», после этого забронировала другая сделка.",
        ports=_YES_NO,
        stages=(DEAL,),
    ),
    BlockType(
        "rival_better",
        "Есть диалог выгоднее?",
        "check",
        "«Да», если по каждой подходящей машине у ТК жив более выгодный диалог: соло или пара "
        "«в круг». После вышедшего срока ожидания соперником считается только уже подтверждённая перевозка.",
        ports=_YES_NO,
        stages=(DEAL,),
    ),
    BlockType(
        "close_round_leg",
        "Второе плечо круга закрыто?",
        "check",
        "ТК заключает сделку по второму плечу круга. «Да» — сделка есть, «нет» — не вышло "
        "или ставка круга не называлась.",
        ports=_YES_NO,
        stages=(DEAL,),
    ),
    BlockType(
        WAIT,
        "Ожидание",
        "wait",
        "ТК молчит, а потом решение идёт дальше по выходу блока. «Опрос дороже или круг» — после ставки "
        "экспедитора: срок случайный от–до, окно одно на ТК; когда оно закрылось, по каждому грузу остаётся "
        "самый дорогой опрос. «Исход выгодного диалога» — после предложения сделки: ТК ждёт, пока по машине "
        "жив диалог выгоднее, но не дольше срока; выгодного диалога нет — проходит без остановки.",
        ports=_NEXT,
        stages=(ARRIVAL, DEAL),
        stages_by=("mode", tuple(WAIT_STAGES.items())),
        params=(
            ParamSpec(
                "mode",
                "Чего ждать",
                "choice",
                WAIT_WINDOW,
                choices=WAIT_CHOICES,
            ),
            ParamSpec(
                "min",
                "От",
                "integer",
                None,
                unit="мин",
                inherit="carrier_offer_window_min",
                when=("mode", WAIT_WINDOW),
            ),
            ParamSpec(
                "max",
                "До",
                "integer",
                None,
                unit="мин",
                inherit="carrier_offer_window_max",
                when=("mode", WAIT_WINDOW),
            ),
            ParamSpec(
                "limit",
                "Не дольше",
                "integer",
                None,
                unit="мин",
                inherit="carrier_stall_max_min",
                when=("mode", WAIT_RIVAL),
            ),
        ),
    ),
    BlockType(
        "ready",
        "Ответить «Готов»",
        "answer",
        "ТК называет машину и время подачи. Машина не бронируется. Дальше ход экспедитора: "
        "предложение сделки.",
        stages=(ARRIVAL, WINDOW),
    ),
    BlockType(
        "confirm",
        "Подтвердить рейс",
        "answer",
        "ТК подтверждает перевозку, экспедитор бронирует машину.",
        stages=(DEAL,),
    ),
    BlockType(
        "decline",
        "Отказ",
        "answer",
        "ТК отказывает и закрывает диалог. К «низкой ставке» прикладывается встречная «Готов от». "
        "«По ситуации» — причина по фактам: нет машины, не успеть, машина занята или низкая ставка.",
        params=(
            ParamSpec(
                "reason",
                "Причина",
                "choice",
                AUTO_REASON,
                choices=REASON_CHOICES,
            ),
        ),
    ),
)
BLOCKS: dict[str, BlockType] = {block.key: block for block in BLOCK_LIST}
ENTRY_TYPES = tuple(block.key for block in BLOCK_LIST if block.opens is not None)


@dataclass(frozen=True, slots=True)
class AlgoParams:
    """Числа компании, общие для всех её решений: маржа машины, торг, свой груз.

    Значения по умолчанию — прежние константы формулы.
    """

    home_direction_margin: float = 4.0
    out_direction_margin: float = 12.0
    pass_direction_margin: float = 10.0
    idle_margin_discount: float = 1.0
    idle_step_hours: float = 3.0
    idle_discount_cap: float = 8.0
    chain_surcharge: float = 3.0
    chain_surcharge_cap: float = 9.0
    margin_min: float = 0.0
    margin_max: float = 30.0
    concession_step: float = 0.0
    round_trip_margin_pct: float = 5.0
    hold_for_own_cargo: bool = True

    def to_dict(self) -> dict[str, float | bool]:
        return {spec.name: getattr(self, spec.name) for spec in fields(self)}

    def tuning(self) -> dict[str, float]:
        return {key: float(getattr(self, key)) for key in TUNING_KEYS}


PARAM_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec(
        "home_direction_margin",
        "Рейс домой",
        "number",
        4.0,
        unit="п.",
        group="Маржа машины: направление",
        hint="Груз едет в домашний город ТК.",
        minimum=None,
    ),
    ParamSpec(
        "out_direction_margin",
        "Выезд из дома",
        "number",
        12.0,
        unit="п.",
        group="Маржа машины: направление",
        hint="Погрузка в домашнем городе.",
    ),
    ParamSpec(
        "pass_direction_margin",
        "Плечо мимо дома",
        "number",
        10.0,
        unit="п.",
        group="Маржа машины: направление",
        hint="Ни погрузка, ни выгрузка не в домашнем городе.",
    ),
    ParamSpec(
        "idle_margin_discount",
        "Скидка за простой",
        "number",
        1.0,
        unit="п.",
        group="Маржа машины: простой",
        hint="Столько пунктов снимается за каждый шаг простоя.",
        minimum=None,
    ),
    ParamSpec(
        "idle_step_hours",
        "Шаг простоя",
        "number",
        3.0,
        unit="ч",
        group="Маржа машины: простой",
        hint="Рабочие часы простоя, за которые даётся одна скидка.",
        positive=True,
    ),
    ParamSpec(
        "idle_discount_cap",
        "Потолок скидки",
        "number",
        8.0,
        unit="п.",
        group="Маржа машины: простой",
        hint="Больше этого простой маржу не снижает.",
    ),
    ParamSpec(
        "chain_surcharge",
        "Надбавка за рейс не домой",
        "number",
        3.0,
        unit="п.",
        group="Маржа машины: цепочка",
        hint="За каждый рейс вдали от дома в хвосте цепочки машины.",
        minimum=None,
    ),
    ParamSpec(
        "chain_surcharge_cap",
        "Потолок надбавки",
        "number",
        9.0,
        unit="п.",
        group="Маржа машины: цепочка",
    ),
    ParamSpec(
        "margin_min",
        "Маржа не ниже",
        "number",
        0.0,
        unit="п.",
        group="Маржа машины: границы",
        hint="Собранная маржа зажимается в эти границы до шага уступки.",
    ),
    ParamSpec(
        "margin_max",
        "Маржа не выше",
        "number",
        30.0,
        unit="п.",
        group="Маржа машины: границы",
    ),
    ParamSpec(
        "concession_step",
        "Шаг уступки",
        "number",
        0.0,
        unit="п.",
        group="Торг",
        hint="Вычитается из маржи машины, когда ТК решает чужой запрос. Свой груз и общий лот его не используют.",
        minimum=None,
    ),
    ParamSpec(
        "round_trip_margin_pct",
        "Порог круга",
        "number",
        5.0,
        unit="%",
        group="Торг",
        hint="Пара рейсов одной машины берётся, если общая маржа пары строго выше.",
        minimum=None,
    ),
    ParamSpec(
        "hold_for_own_cargo",
        "Держать машину под свой груз",
        "flag",
        True,
        group="Свой груз",
        hint="ТК не отдаёт машину, если в её городе ждёт свой груз ТК, а другой свободной машины там нет.",
    ),
)
_PARAM_SPEC = {spec.key: spec for spec in PARAM_SPECS}


@dataclass(frozen=True, slots=True)
class Node:
    node_id: str
    type: str
    x: float
    y: float
    title: str = ""
    # Проверка: «да» вниз и «нет» вправо. flip меняет выходы местами — только для рисунка.
    flip: bool = False
    params: tuple[tuple[str, ParamValue], ...] = ()

    @property
    def block(self) -> BlockType:
        return BLOCKS[self.type]

    @property
    def label(self) -> str:
        return self.title or self.block.title

    @property
    def stages(self) -> tuple[str, ...]:
        """Стадии, на которых блок работает. У «Ожидания» их выбирает настройка «Чего ждать»."""
        rule = self.block.stages_by
        if rule is None:
            return self.block.stages
        return dict(rule[1]).get(str(self.param(rule[0])), self.block.stages)

    def param(self, key: str) -> ParamValue:
        for name, value in self.params:
            if name == key:
                return value
        raise KeyError(key)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.node_id,
            "type": self.type,
            "x": self.x,
            "y": self.y,
        }
        if self.title:
            payload["title"] = self.title
        if self.flip:
            payload["flip"] = True
        if self.params:
            payload["params"] = dict(self.params)
        return payload


@dataclass(frozen=True, slots=True)
class Edge:
    source: str
    port: str
    target: str

    def to_dict(self) -> dict[str, str]:
        return {"from": self.source, "port": self.port, "to": self.target}


@dataclass(frozen=True, slots=True)
class Algorithm:
    params: AlgoParams
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "params": self.params.to_dict(),
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
        }

    def node(self, node_id: str) -> Node | None:
        return _index(self)[0].get(node_id)

    def entry(self, block_type: str) -> Node | None:
        """Вход этого типа. В проверенной схеме он не больше чем один."""
        return _index(self)[2].get(block_type)

    def follow(self, node: Node, port: str) -> Node | None:
        """Блок, в который ведёт выход ``port``; None — выход не подключён."""
        nodes, links, _entries = _index(self)
        target = links.get((node.node_id, port))
        return None if target is None else nodes.get(target)


@lru_cache(maxsize=64)
def _index(algorithm: Algorithm) -> tuple[dict[str, Node], dict[tuple[str, str], str], dict[str, Node]]:
    nodes = {node.node_id: node for node in algorithm.nodes}
    links = {(edge.source, edge.port): edge.target for edge in algorithm.edges}
    entries: dict[str, Node] = {}
    for node in algorithm.nodes:
        if node.block.opens is not None:
            entries.setdefault(node.type, node)
    return nodes, links, entries


def parse_algorithm(payload: Any) -> Algorithm:
    """Разобрать и проверить схему. Ошибка — ``AlgorithmError`` с понятным текстом."""
    if not isinstance(payload, dict):
        raise AlgorithmError("Ожидается объект JSON")
    data = cast(dict[str, Any], payload)
    unknown = sorted(set(data) - {"version", "params", "nodes", "edges"})
    if unknown:
        raise AlgorithmError(f"Неизвестное поле: {unknown[0]}")
    params = _parse_params(data.get("params", {}))
    raw_nodes, raw_edges = _upgrade(data.get("nodes"), data.get("edges", []))
    nodes = _parse_nodes(raw_nodes)
    edges = _parse_edges(raw_edges, {node.node_id: node for node in nodes})
    algorithm = Algorithm(params=params, nodes=nodes, edges=edges)
    _check_flow(algorithm)
    return algorithm


def _parse_params(raw: Any) -> AlgoParams:
    if not isinstance(raw, dict):
        raise AlgorithmError("Параметры ТК: ожидается объект")
    data = cast(dict[str, Any], raw)
    unknown = sorted(set(data) - set(_PARAM_SPEC))
    if unknown:
        raise AlgorithmError(f"Параметры ТК: неизвестное поле «{unknown[0]}»")
    values: dict[str, Any] = {}
    for spec in PARAM_SPECS:
        if spec.key not in data:
            continue
        value = _value(data[spec.key], spec, where="Параметры ТК")
        if value is None:
            raise AlgorithmError(f"Параметры ТК: «{spec.label}» — нужно значение")
        values[spec.key] = value
    params = AlgoParams(**values)
    if params.margin_min > params.margin_max:
        raise AlgorithmError("Параметры ТК: «Маржа не ниже» больше, чем «Маржа не выше»")
    return params


def _upgrade(raw_nodes: Any, raw_edges: Any) -> tuple[Any, Any]:
    """Схема, сохранённая до выхода у «Ожидания»: продолжение переезжает на этот выход.

    Раньше после окна решение шло от входа «Окно ожидания закрылось», а после паузы
    возвращалось ко входу «Экспедитор предложил сделку». Теперь цепочка прежнего входа
    подключается к выходу каждого ожидания опроса, а за паузой встаёт её прежний итог:
    порог ещё проходит — подтвердить, нет — отказ по ситуации.
    """
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        return raw_nodes, raw_edges
    # Битые блоки и связи остаются как есть: на них укажет обычная проверка.
    items = [item for item in raw_nodes if isinstance(item, dict) and isinstance(item.get("id"), str)]
    links = [edge for edge in raw_edges if isinstance(edge, dict) and isinstance(edge.get("from"), str)]
    kinds = {str(item.get("type")) for item in items}
    if not kinds & {_LEGACY_WINDOW_ENTRY, *_LEGACY_WAIT}:
        return raw_nodes, raw_edges
    gone = {item["id"] for item in items if item.get("type") == _LEGACY_WINDOW_ENTRY}
    nodes: list[Any] = [item for item in raw_nodes if not (item in items and item["id"] in gone)]
    edges: list[Any] = [edge for edge in raw_edges if not (edge in links and edge["from"] in gone)]
    after_window = next((edge.get("to") for edge in links if edge["from"] in gone), None)
    wired = {edge["from"] for edge in links}
    taken = {item["id"] for item in items}

    def fresh(base: str) -> str:
        index = 1
        while f"{base}{index}" in taken:
            index += 1
        taken.add(f"{base}{index}")
        return f"{base}{index}"

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    for item in items:
        kind, node_id = str(item.get("type")), item["id"]
        if node_id in wired:
            continue
        params = item.get("params")
        mode = _LEGACY_WAIT.get(kind) or (params.get("mode") if kind == WAIT and isinstance(params, dict) else None)
        if mode == WAIT_WINDOW and after_window is not None:
            edges.append({"from": node_id, "port": "next", "to": after_window})
        elif kind == "stall":
            x, y = number(item.get("x")), number(item.get("y"))
            check, yes, no = fresh("after"), fresh("after"), fresh("after")
            nodes += [
                {"id": check, "type": "passes_threshold", "x": x, "y": y + 120},
                {"id": yes, "type": "confirm", "x": x, "y": y + 240},
                {"id": no, "type": "decline", "x": x + 280, "y": y + 120, "params": {"reason": AUTO_REASON}},
            ]
            edges += [
                {"from": node_id, "port": "next", "to": check},
                {"from": check, "port": "yes", "to": yes},
                {"from": check, "port": "no", "to": no},
            ]
    return nodes, edges


def _parse_nodes(raw: Any) -> tuple[Node, ...]:
    if not isinstance(raw, list) or not raw:
        raise AlgorithmError("В схеме нет блоков")
    if len(raw) > MAX_NODES:
        raise AlgorithmError(f"Слишком много блоков: больше {MAX_NODES}")
    nodes: list[Node] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise AlgorithmError("Блок: ожидается объект")
        data = cast(dict[str, Any], item)
        unknown = sorted(set(data) - {"id", "type", "x", "y", "title", "flip", "params"})
        if unknown:
            raise AlgorithmError(f"Блок: неизвестное поле «{unknown[0]}»")
        node_id = data.get("id")
        if not isinstance(node_id, str) or not node_id or len(node_id) > 40:
            raise AlgorithmError("Блок: нужен короткий текстовый id")
        if node_id in seen:
            raise AlgorithmError(f"Два блока с одним id: {node_id}")
        seen.add(node_id)
        kind, raw_params = _legacy_wait(str(data.get("type")), data.get("params", {}))
        block = BLOCKS.get(kind)
        if block is None:
            raise AlgorithmError(f"Неизвестный тип блока: {data.get('type')}")
        title = data.get("title", "")
        if not isinstance(title, str) or len(title) > 80:
            raise AlgorithmError(f"Блок «{block.title}»: подпись — текст не длиннее 80 знаков")
        title = " ".join(title.split())
        flip = data.get("flip", False)
        if not isinstance(flip, bool):
            raise AlgorithmError(f"Блок «{title or block.title}»: flip — да или нет")
        nodes.append(
            Node(
                node_id=node_id,
                type=block.key,
                x=_coordinate(data.get("x"), title or block.title),
                y=_coordinate(data.get("y"), title or block.title),
                title="" if title == block.title else title,
                flip=flip and len(block.ports) == 2,
                params=_node_params(block, raw_params, title or block.title),
            )
        )
    return tuple(nodes)


def _legacy_wait(kind: str, raw: Any) -> tuple[str, Any]:
    """«Ждать окно» и «Пауза ради выгодного» из старых файлов — «Ожидание» с той же настройкой."""
    mode = _LEGACY_WAIT.get(kind)
    if mode is None or not isinstance(raw, dict):
        return (WAIT if mode else kind), raw
    params = dict(cast(dict[str, Any], raw))
    if mode == WAIT_RIVAL and "max_min" in params:
        params["limit"] = params.pop("max_min")
    params["mode"] = mode
    return WAIT, params


def _node_params(block: BlockType, raw: Any, label: str) -> tuple[tuple[str, ParamValue], ...]:
    if not isinstance(raw, dict):
        raise AlgorithmError(f"Блок «{label}»: параметры — объект")
    data = cast(dict[str, Any], raw)
    known = {spec.key for spec in block.params}
    unknown = sorted(set(data) - known)
    if unknown:
        raise AlgorithmError(f"Блок «{label}»: неизвестный параметр «{unknown[0]}»")
    found: dict[str, ParamValue] = {}
    for spec in block.params:
        # Поле не своей настройки не действует: его значение не хранится и не проверяется.
        if spec.when is not None and found.get(spec.when[0]) != spec.when[1]:
            found[spec.key] = spec.default
            continue
        found[spec.key] = _value(data.get(spec.key, spec.default), spec, where=f"Блок «{label}»")
    values = tuple(found.items())
    if block.key == WAIT:
        low, high = dict(values)["min"], dict(values)["max"]
        if isinstance(low, int) and isinstance(high, int) and low > high:
            raise AlgorithmError(f"Блок «{label}»: «от» больше «до»")
    return values


def _value(value: Any, spec: ParamSpec, *, where: str) -> ParamValue:
    if spec.kind == "flag":
        if not isinstance(value, bool):
            raise AlgorithmError(f"{where}: «{spec.label}» — да или нет")
        return value
    if spec.kind == "choice":
        allowed = {choice for choice, _label in spec.choices}
        if not isinstance(value, str) or value not in allowed:
            raise AlgorithmError(f"{where}: «{spec.label}» — нет такого варианта")
        return value
    if value is None:
        if spec.inherit is None:
            raise AlgorithmError(f"{where}: «{spec.label}» — нужно число")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise AlgorithmError(f"{where}: «{spec.label}» — нужно число")
    number = float(value)
    if spec.kind == "integer":
        if number != math.trunc(number):
            raise AlgorithmError(f"{where}: «{spec.label}» — нужно целое число")
        if spec.minimum is not None and number < spec.minimum:
            raise AlgorithmError(f"{where}: «{spec.label}» — нужно целое число ≥ {spec.minimum:g}")
        return int(number)
    if spec.positive and number <= 0:
        raise AlgorithmError(f"{where}: «{spec.label}» — нужно число больше 0")
    if spec.minimum is not None and number < spec.minimum:
        raise AlgorithmError(f"{where}: «{spec.label}» — нужно число ≥ {spec.minimum:g}")
    return number


def _coordinate(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise AlgorithmError(f"Блок «{label}»: нет места на схеме")
    return float(round(max(-20_000.0, min(20_000.0, float(value)))))


def _parse_edges(raw: Any, nodes: dict[str, Node]) -> tuple[Edge, ...]:
    if not isinstance(raw, list):
        raise AlgorithmError("Связи: ожидается список")
    edges: list[Edge] = []
    used: set[tuple[str, str]] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise AlgorithmError("Связь: ожидается объект")
        data = cast(dict[str, Any], item)
        source = nodes.get(str(data.get("from")))
        target = nodes.get(str(data.get("to")))
        if source is None or target is None:
            raise AlgorithmError("Связь ведёт к блоку, которого нет в схеме")
        port = data.get("port")
        labels = dict(source.block.ports)
        if not isinstance(port, str) or port not in labels:
            raise AlgorithmError(f"У блока «{source.label}» нет такого выхода")
        if (source.node_id, port) in used:
            raise AlgorithmError(f"Выход «{labels[port]}» блока «{source.label}» подключён дважды")
        if target.block.opens is not None:
            raise AlgorithmError(f"Во вход «{target.label}» связь вести нельзя: с него решение начинается")
        used.add((source.node_id, port))
        edges.append(Edge(source=source.node_id, port=port, target=target.node_id))
    return tuple(edges)


def _check_flow(algorithm: Algorithm) -> None:
    entries: dict[str, Node] = {}
    for node in algorithm.nodes:
        if node.block.opens is None:
            continue
        if node.type in entries:
            raise AlgorithmError(f"Вход «{node.block.title}» должен быть один")
        entries[node.type] = node
    if "start" not in entries:
        raise AlgorithmError(f"В схеме нет входа «{BLOCKS['start'].title}»")
    reached: set[str] = set()
    for entry in entries.values():
        stage = cast(str, entry.block.opens)
        reached |= _walk(algorithm, entry, stage)
    kinds = {cast(Node, algorithm.node(node_id)).type for node_id in reached}
    if "ready" in kinds and "proposal" not in entries:
        raise AlgorithmError(
            f"Есть блок «{BLOCKS['ready'].title}», но нет входа «{BLOCKS['proposal'].title}»: "
            "на предложение сделки ответить будет нечем"
        )


def stage_after(node: Node, stage: str) -> str:
    """Стадия за выходом блока. Её меняет только ожидание опроса: дальше — «после окна ожидания»."""
    if node.type == WAIT and node.param("mode") == WAIT_WINDOW:
        return WINDOW
    return stage


def _walk(algorithm: Algorithm, entry: Node, stage: str) -> set[str]:
    """Обойти цепочку от входа: стадии блоков, подключённые выходы, отсутствие колец."""
    done: set[tuple[str, str]] = set()
    path: list[str] = []

    def visit(node: Node, stage: str) -> None:
        if node.node_id in path:
            start = path.index(node.node_id)
            ring = " → ".join(f"«{cast(Node, algorithm.node(item)).label}»" for item in [*path[start:], node.node_id])
            raise AlgorithmError(f"Блоки замкнуты в кольцо: {ring}. Решение не должно возвращаться назад")
        if (node.node_id, stage) in done:
            return
        if stage not in node.stages:
            allowed = " или ".join(STAGE_RU[item] for item in node.stages)
            raise AlgorithmError(
                f"Блок «{node.label}» стоит {STAGE_RU[stage]}, а работает только {allowed}"
            )
        path.append(node.node_id)
        after = stage_after(node, stage)
        for port, label in node.block.ports:
            target = algorithm.follow(node, port)
            if target is None:
                raise AlgorithmError(f"У блока «{node.label}» не подключён выход «{label}»")
            visit(target, after)
        path.pop()
        done.add((node.node_id, stage))

    visit(entry, stage)
    return {node_id for node_id, _stage in done}


def _node(
    node_id: str,
    block: str,
    x: int,
    y: int,
    *,
    flip: bool = False,
    **params: ParamValue,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": node_id, "type": block, "x": x, "y": y}
    if flip:
        payload["flip"] = True
    if params:
        payload["params"] = params
    return payload


def default_document() -> dict[str, Any]:
    """Встроенная схема: тот же порядок шагов, что раньше был зашит в агенте ТК."""
    nodes = [
        # Экспедитор назвал ставку.
        _node("start", "start", 40, 40),
        _node("quote", "covers_quote", 40, 160),
        _node("quote_no", "decline", 320, 160, reason=AUTO_REASON),
        _node("instant", "covers_margin", 40, 280, extra=5.0),
        _node("ready", "ready", 40, 400),
        # Ставка не берётся сразу: ждём опрос дороже или круг, потом решаем заново.
        _node("wait", WAIT, 320, 280, mode=WAIT_WINDOW),
        _node("passes", "passes_threshold", 320, 400),
        _node("passes_no", "decline", 600, 400, reason=AUTO_REASON),
        _node("ready_late", "ready", 320, 520),
        # Экспедитор предложил сделку.
        _node("proposal", "proposal", 940, 40),
        _node("round", "round_named", 940, 160, flip=True),
        _node("leg", "close_round_leg", 1220, 160, flip=True),
        _node("leg_yes", "confirm", 1500, 160),
        _node("leg_no", "decline", 1220, 280, reason="low_rate"),
        _node("recheck", "passes_threshold", 940, 400),
        _node("recheck_no", "decline", 1220, 400, reason=AUTO_REASON),
        _node("rival", "rival_better", 940, 520, flip=True),
        _node("confirm", "confirm", 940, 640),
        # По машине жив диалог выгоднее: ждём его исход, потом решаем заново.
        _node("stall", WAIT, 1220, 520, mode=WAIT_RIVAL),
        _node("after", "passes_threshold", 1220, 640),
        _node("after_no", "decline", 1500, 640, reason=AUTO_REASON),
        _node("after_yes", "confirm", 1220, 760),
    ]
    links = [
        ("start", "next", "quote"),
        ("quote", "yes", "instant"),
        ("quote", "no", "quote_no"),
        ("instant", "yes", "ready"),
        ("instant", "no", "wait"),
        ("wait", "next", "passes"),
        ("passes", "yes", "ready_late"),
        ("passes", "no", "passes_no"),
        ("proposal", "next", "round"),
        ("round", "yes", "leg"),
        ("round", "no", "recheck"),
        ("leg", "yes", "leg_yes"),
        ("leg", "no", "leg_no"),
        ("recheck", "yes", "rival"),
        ("recheck", "no", "recheck_no"),
        ("rival", "yes", "stall"),
        ("rival", "no", "confirm"),
        ("stall", "next", "after"),
        ("after", "yes", "after_yes"),
        ("after", "no", "after_no"),
    ]
    return {
        "version": VERSION,
        "params": AlgoParams().to_dict(),
        "nodes": nodes,
        "edges": [{"from": source, "port": port, "to": target} for source, port, target in links],
    }


DEFAULT_ALGORITHM = parse_algorithm(default_document())


def catalog() -> dict[str, Any]:
    """Палитра для редактора: типы блоков, их выходы и числа, параметры ТК, причины отказа."""
    return {
        "blocks": [block.to_dict() for block in BLOCK_LIST],
        "params": [spec.to_dict() for spec in PARAM_SPECS],
        "stages": STAGE_RU,
        "tuning_keys": list(TUNING_KEYS),
    }
