"""Алгоритм ТК в переговорах с экспедитором: блоки, связи и числа одной компании.

Схема — входы и цепочки блоков от каждого. Три входа — ответ на ход экспедитора:

- «Экспедитор запросил ставку» — пришёл запрос цены без ставки экспедитора
  (сюда же решение возвращается, когда пришёл ответ по плечу круга);
- «Экспедитор назвал ставку» — пришёл опрос со ставкой;
- «Экспедитор предложил сделку» — пришло предложение сделки после «Готов».

Сразу после каждого из этих трёх входов — проверка «Груз ещё свободен?». «Нет» —
груз уже забрали или сняли: отказ «нет машины», диалог закрыт. «Да» — прежняя цепочка.
Окно сбора и пауза ради выгодного диалога стоят дальше и только на «да».

Прежде чем согласиться на прямой рейс, ТК смотрит, как машина уедет из города выгрузки:
проверка «Выезд из города выгрузки окупается?» стоит перед «Подтвердить рейс» и перед
«Везти своей машиной». «Нет» — средние ставки ATI оттуда ниже себестоимости: блок
«Искать обратный груз» — как только рейс назначен, ТК пишет экспедиторам запомненных грузов.

Два входа — диалог, который начинает сама ТК:

- «У ТК свой груз или общий лот» — груз ждёт машину; ТК может собрать его в круг с чужим грузом,
  которого сама прямо не видит и который экспедитор ей уже показывал, и сама спрашивает:
  «груз ещё в силе? какая ставка?», если ставка этого груза уже названа.
  Свой груз и общий лот на доске так не спрашиваются;
- «Экспедитор ответил на вопрос ТК» — пришёл ответ; ТК закрывает круг и сама предлагает сделку.

Отказ закрывает диалог, но у блока «Отказ» есть выход: за ним схема решает, что уйдёт
вместе с отказом. Проверка «Причина — низкая ставка?» и блок «Встречная „Готов от“»:
встречная прикладывается, только если решение дошло до этого блока.

Агент ТК (``tksim.agents.carrier``) идёт от входа по связям до блока-исхода. Проверка
выбирает выход «да» или «нет», ответ закрывает проход. Блок «Ожидание» останавливает
проход, а когда ждать больше нечего, решение идёт дальше по его выходу: что стоит после
ожидания, то и решает. Встроенная схема повторяет порядок шагов, который раньше был зашит в коде.
Вход «Экспедитор запросил ставку» необязателен: схема без него отвечает на запрос
цены по встроенной цепочке. Так же необязательны оба входа диалога от ТК.

Здесь только модель: разбор, проверка и запись в JSON. Файл с вариантами компаний и
правка живого прогона — в ``tksim.web.algorithm``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from functools import lru_cache
from typing import Any, cast

# 2 — в схеме есть вход «Экспедитор запросил ставку». Файл версии 1 его получает при чтении.
# 3 — встречная «Готов от» стоит на схеме блоком за отказом. Файл версии 1–2 получает эти блоки при чтении.
# 4 — на схеме стоят цепочки диалога, который начинает ТК. Файл версии 1–3 получает их при чтении.
# 5 — перед отказом по «нет» у «Ставка не ниже „Готов от“?» стоит круг этого тика. Файл версии 1–4 получает его при чтении.
# 6 — сразу после трёх входов экспедитора стоит «Груз ещё свободен?». «Нет» — отказ «нет машины».
#     Файл версии 1–5 получает ветку при чтении. «Да» ведёт туда, куда раньше вёл вход.
# 7 — перед «Второе плечо круга закрыто?» стоит «Второе плечо растит прибыль?».
#     Процент — настройка ТК, не число блока. Файл версии 1–6 получает проверку при чтении.
# 8 — перед «Подтвердить рейс» (кроме рейса круга) и перед «Везти своей машиной» стоит
#     «Выезд из города выгрузки окупается?». «Нет» — блок «Искать обратный груз», за ним прежний
#     исход. Файл версии 1–7 получает эти блоки при чтении.
VERSION = 8
MAX_NODES = 120
# «Груз ещё свободен?»: до двух блоков на каждый из трёх входов.
# «Второе плечо растит прибыль?»: до двух блоков на каждый уже лежащий блок
# (проверка и отказ, если у закрытия не подключён выход «нет»).
# Выезд из города выгрузки: два блока на каждый «Подтвердить рейс» и «Везти своей машиной».
# Файл, который уже умещался в MAX_NODES, после этого должен открываться.
_LOAD_HEADROOM = 2 * MAX_NODES + 6
# id блока входит в ключ числа, которым дневной агент называет его в ответе.
_ID_LIMIT = 40
NODE_ID = re.compile(rf"[A-Za-z0-9_]{{1,{_ID_LIMIT}}}")

ASK = "ask"
ARRIVAL = "arrival"
# Стадия без своего входа: в неё решение попадает по выходу ожидания опроса.
WINDOW = "window"
DEAL = "deal"
# Стадии за выходом блока «Отказ»: что уйдёт вместе с отказом. Вторая — причина уже «низкая ставка».
DECLINED = "declined"
LOW_RATE = "low_rate"
# Диалог, который начинает ТК: решение по своему грузу или общему лоту и разбор ответа экспедитора.
OWN = "own"
ANSWER = "answer"
STAGE_RU = {
    ASK: "после запроса ставки",
    ARRIVAL: "после ставки экспедитора",
    WINDOW: "после окна ожидания",
    DEAL: "после предложения сделки",
    DECLINED: "после отказа",
    LOW_RATE: "после отказа «низкая ставка»",
    OWN: "в решении по своему грузу",
    ANSWER: "после ответа на вопрос ТК",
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

# Пять чисел порога: агент ТК читает их из CarrierTuning компании. Со схемой они всегда совпадают.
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
    # Как число называется в журнале дневного агента и в его подсказке.
    name: str = ""

    @property
    def numeric(self) -> bool:
        return self.kind in {"number", "integer"}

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
    # entry — вход, check — проверка «да / нет», wait — ожидание с выходом «далее», answer — ответ экспедитору,
    # action — ход самой ТК в диалоге, который она начала.
    group: str
    hint: str
    ports: tuple[tuple[str, str], ...] = ()
    stages: tuple[str, ...] = (ARRIVAL, WINDOW, DEAL)
    params: tuple[ParamSpec, ...] = ()
    # Вход: стадия, которую он открывает.
    opens: str | None = None

    @property
    def flippable(self) -> bool:
        """Сторону выходов на рисунке можно менять: у проверки и у блока с выходом «далее», кроме входа."""
        return self.opens is None and len(self.ports) in (1, 2)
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
            # Выходы можно не подключать: за отказом пустой выход значит «диалог закрыт».
            "open": self.key == "decline" or set(self.stages) <= {DECLINED, LOW_RATE},
            "stages_by": None
            if self.stages_by is None
            else {"key": self.stages_by[0], "stages": {value: list(stages) for value, stages in self.stages_by[1]}},
        }


_YES_NO = (("yes", "да"), ("no", "нет"))
_NEXT = (("next", "далее"),)
_ANY_STAGE = (ASK, ARRIVAL, WINDOW, DEAL)

BLOCK_LIST: tuple[BlockType, ...] = (
    BlockType(
        "price_request",
        "Экспедитор запросил ставку",
        "entry",
        "Вход: экспедитор спросил цену и свою ставку не назвал. Сюда же решение возвращается, "
        "когда пришёл ответ по плечу круга.",
        ports=_NEXT,
        stages=(ASK,),
        opens=ASK,
    ),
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
        "cargo_free",
        "Груз ещё свободен?",
        "check",
        "«Да», если груз ещё можно везти: состояние new или searching и сделки по нему нет. "
        "«Нет» — груз уже забрали или сняли. Во встроенной схеме «нет» — отказ «нет машины», "
        "диалог закрыт. Стоит сразу после входа экспедитора, до окна сбора и до паузы.",
        ports=_YES_NO,
        stages=(ASK, ARRIVAL, DEAL),
    ),
    BlockType(
        "has_trucks",
        "Есть машины в парке?",
        "check",
        "«Да», если у ТК есть хотя бы одна машина.",
        ports=_YES_NO,
        stages=_ANY_STAGE,
    ),
    BlockType(
        "on_time",
        "Успевает к погрузке?",
        "check",
        "«Да», если хотя бы одна свободная машина встаёт под погрузку до снятия груза и не превышает "
        "лимит незавершённых рейсов. Свободная — не удержанная под свой груз ТК в городе, откуда она поедет.",
        ports=_YES_NO,
        stages=_ANY_STAGE,
    ),
    BlockType(
        "not_held",
        "Машина свободна от своего груза?",
        "check",
        "«Да», если среди успевающих машин есть не удержанная под свой груз ТК в городе, "
        "откуда она поедет. После «Успевает к погрузке?» всегда «да»: та проверка уже смотрит "
        "только свободные машины.",
        ports=_YES_NO,
        stages=_ANY_STAGE,
    ),
    BlockType(
        "poll_round_leg",
        "Переспросить плечо круга?",
        "check",
        "ТК ищет чужое запомненное предложение, которого сама прямо не видит и с которым ставка "
        "круга вышла бы ниже прямой, и спрашивает его экспедитора: «груз ещё в силе? какая ставка?». "
        "Свой груз, уже взятый рейс и общий лот на доске этой ТК не спрашиваются: ни «какая ставка?», "
        "ни «ещё в силе?». Память после запроса цены не делает видимый лот чужим плечом. Ставка "
        "экспедитора по нему не лучше начальной цены груза; цены нет — ноль не подставляется. "
        "Запрос без ставки по грузу, которого ТК прямо не видит, числом не оценивается. Если плечо "
        "с уже названной ставкой круг дешевле прямой не держит, по такому запросу один раз уходит "
        "тот же вопрос: экспедитор называет в ответе свою ставку, и плечо считается с ней. "
        "Ответ без числа ставку круга не создаёт. «Да» — вопрос ушёл или уже в пути. "
        "«Нет» — спрашивать некого или лучшее плечо уже известно. Вопрос один: самое выгодное плечо "
        "со ставкой, иначе один невидимый запрос без ставки; сделок он не открывает.",
        ports=_YES_NO,
        stages=(ASK,),
    ),
    BlockType(
        "covers_quote",
        "Ставка не ниже «Готов от»?",
        "check",
        "«Готов от» — меньшая из прямой ставки ближайшей машины и ставки круга. Ставка второго "
        "плеча даёт прибыль круга не меньше прибыли без него × (1 + прибавка ТК / 100); без "
        "этой прибавки плечо не котируется в ноль. «Нет» — ставка экспедитора ниже или назвать "
        "ставку нечем: нет доступной машины.",
        ports=_YES_NO,
    ),
    BlockType(
        "same_tick_round",
        "Круг этого тика уже держит ставку?",
        "check",
        "«Да», если свой груз или общий лот в этом же проходе уже собирает с только что пришедшей "
        "ставкой круг выше порога и второе плечо даёт прибавку прибыли круга. Пара закрывается "
        "сразу: отказа «низкая ставка», вопроса «ещё в силе?» и повтора той же ставки нет. "
        "«Нет» — такого плеча нет.",
        ports=_YES_NO,
        stages=(ARRIVAL,),
    ),
    BlockType(
        "close_same_tick",
        "Закрыть пару сразу",
        "answer",
        "Свой груз или общий лот уже держит эту ставку: оба рейса бронируются сразу. Отказа "
        "«низкая ставка», вопроса «ещё в силе?» и повтора той же ставки нет.",
        stages=(ARRIVAL,),
    ),
    BlockType(
        "exit_pays",
        "Выезд из города выгрузки окупается?",
        "check",
        "Прежде чем согласиться на прямой рейс, ТК смотрит средние ставки ATI из города выгрузки "
        "этого груза: по какой ставке и с каким доходом машина оттуда уедет. Ставка выезда — "
        "средняя ATI по направлениям из города; частое направление весит больше: вес — число "
        "грузов по месячной статистике. Себестоимость — гружёные ₽/км этой ТК × километры тех же "
        "направлений. Доход — ставка минус себестоимость. «Да» — ставка выезда не ниже "
        "себестоимости или средних ATI из города нет. «Нет» — ставки ниже себестоимости: без "
        "обратного груза машина там зависнет.",
        ports=_YES_NO,
        stages=(*_ANY_STAGE, OWN),
    ),
    BlockType(
        "seek_return",
        "Искать обратный груз",
        "action",
        "ТК решает сразу искать обратный груз для круга, чтобы машина не зависла в городе выгрузки. "
        "Как только этот рейс назначен, ТК пишет первой экспедиторам грузов из памяти с погрузкой "
        "в городе выгрузки, которых сама прямо не видит и которые та же машина успевает взять "
        "следом: «Ищу обратный груз после выгрузки в … Груз ещё в силе? Какая ставка?». Сначала "
        "груз, который ждёт дольше, не больше трёх вопросов на рейс. Груз, по которому у ТК уже идёт "
        "живой опрос или уже задан вопрос, не спрашивается, как и груз в другой город, откуда выезд "
        "тоже ниже себестоимости. Экспедитор называет ставку на этот момент, "
        "и с ответом решение идёт от входа «Экспедитор ответил на вопрос ТК»: ставка проходит порог "
        "машины или держит круг с уже взятым рейсом — ТК сама предлагает сделку по ней. Правила круга "
        "прежние. Рейс не назначен или взят в круг — вопросов нет. Свой груз и общий лот из города "
        "выгрузки ТК берёт сама, без вопроса. Решение идёт дальше по выходу блока.",
        ports=_NEXT,
        stages=(DEAL, OWN),
    ),
    BlockType(
        "covers_margin",
        "Покрывает маржу + запас?",
        "check",
        "Ставка ≥ себестоимость рейса × (1 + маржа машины + запас). Считается по машине, "
        "которую ТК назвала бы в ответе. У рейса в город, откуда выезд ниже себестоимости, "
        "из ставки сначала вычитается надбавка за выезд.",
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
                name="запас к марже",
            ),
        ),
    ),
    BlockType(
        "passes_threshold",
        "Проходит порог или круг?",
        "check",
        "«Да», если ставка проходит маржу хотя бы одной доступной машины или собирает с её "
        "другим рейсом круг: общая маржа выше порога и второе плечо даёт прибавку прибыли ТК. "
        "Прямой рейс в город, откуда выезд ниже себестоимости, проходит маржу вместе с надбавкой "
        "за выезд; на неё следующий рейс за таким рейсом может быть ниже своей себестоимости. "
        "Для ставки круга — если круг ещё собирается.",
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
        "«в круг» с прибавкой второго плеча. После вышедшего срока ожидания соперником считается только уже подтверждённая перевозка.",
        ports=_YES_NO,
        stages=(DEAL,),
    ),
    BlockType(
        "lifts_round_profit",
        "Второе плечо растит прибыль?",
        "check",
        "«Да», если второе плечо ещё можно закрыть и прибыль круга не меньше прибыли без него "
        "× (1 + прибавка этой ТК / 100). Прибыль второго плеча — его ставка минус гружёное плечо "
        "минус порожний пробег до его погрузки. Прибавка — настройка ТК, не число этого блока. "
        "«Нет» — прибавки нет или пары нет: второе плечо не берётся.",
        ports=_YES_NO,
        stages=(DEAL,),
    ),
    BlockType(
        "close_round_leg",
        "Второе плечо круга закрыто?",
        "check",
        "ТК проверяет, можно ли закрыть второе плечо круга с требуемой прибавкой прибыли. "
        "«Да» — пара исполнима, «нет» — пары нет, прибавки нет или ставка круга не называлась. "
        "Проверка не бронирует рейсы: сделка заключается только в блоке «Подтвердить рейс».",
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
                name="окно от",
            ),
            ParamSpec(
                "max",
                "До",
                "integer",
                None,
                unit="мин",
                inherit="carrier_offer_window_max",
                when=("mode", WAIT_WINDOW),
                name="окно до",
            ),
            ParamSpec(
                "limit",
                "Не дольше",
                "integer",
                None,
                unit="мин",
                inherit="carrier_stall_max_min",
                when=("mode", WAIT_RIVAL),
                name="пауза не дольше",
            ),
        ),
    ),
    BlockType(
        "await_leg",
        "Ждать ответ по плечу",
        "wait",
        "ТК молчит, пока экспедитор второго плеча не ответит, в силе ли его груз. С ответом решение "
        "идёт заново от входа «Экспедитор запросил ставку». Если вопроса в пути нет, ТК называет "
        "ставку сразу.",
        stages=(ASK,),
    ),
    BlockType(
        "quote",
        "Назвать ставку",
        "answer",
        "ТК отвечает «Готов от»: меньшая из прямой ставки ближайшей машины и ставки круга. "
        "Ставка второго плеча не в ноль: прибыль круга не меньше прибыли без него × (1 + прибавка "
        "ТК / 100). Дальше ход экспедитора: его ставка придёт на вход «Экспедитор назвал ставку». "
        "Назвать нечем — отказ по ситуации.",
        stages=(ASK,),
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
        "ТК отказывает и закрывает диалог. «По ситуации» — причина по фактам: нет машины, не успеть, "
        "машина занята или низкая ставка. Что уйдёт вместе с отказом, решают блоки за выходом: "
        "«Причина — низкая ставка?» и «Встречная „Готов от“». Выход пуст — отказ без встречной.",
        ports=_NEXT,
        stages=_ANY_STAGE,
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
    BlockType(
        "is_low_rate",
        "Причина — низкая ставка?",
        "check",
        "Стоит за блоком «Отказ». «Да», если причина отказа — низкая ставка: названная в блоке или "
        "вышедшая «по ситуации». Выход можно не подключать: тогда отказ уходит как есть.",
        ports=_YES_NO,
        stages=(DECLINED, LOW_RATE),
    ),
    BlockType(
        "counter",
        "Встречная «Готов от»",
        "answer",
        "К отказу «низкая ставка» ТК прикладывает встречную «Готов от»: меньшую из прямой ставки "
        "ближайшей машины и ставки круга. Ставка второго плеча включает ту же прибавку прибыли "
        "и в ноль не ставится. Назвать нечем — отказ уходит без неё. Работает только "
        "там, где причина уже известна: за отказом «низкая ставка» или за «да» проверки причины.",
        stages=(LOW_RATE,),
    ),
    BlockType(
        "own_cargo",
        "У ТК свой груз или общий лот",
        "entry",
        "Вход диалога от ТК: свой груз ТК или общий лот ждёт машину и сделки по нему ещё нет. ТК решает "
        "заново на каждом шаге прогона, пока по этому грузу не ждёт ответа экспедитора.",
        ports=_NEXT,
        stages=(OWN,),
        opens=OWN,
    ),
    BlockType(
        "leg_answer",
        "Экспедитор ответил на вопрос ТК",
        "entry",
        "Вход диалога от ТК: экспедитор ответил на вопрос «груз ещё в силе? какая ставка?», который ТК "
        "задала ради круга со своим грузом или общим лотом либо в поиске обратного груза после "
        "назначенного рейса.",
        ports=_NEXT,
        stages=(ANSWER,),
        opens=ANSWER,
    ),
    BlockType(
        "close_known_pair",
        "Круг по подтверждённой ставке закрыт?",
        "check",
        "ТК ищет в памяти груз, ставку которого экспедитор уже подтвердил ответом «в силе», и закрывает "
        "с ним круг без нового вопроса: предлагает сделку в диалоге того груза, оба рейса бронируются. "
        "Пара без прибавки второго плеча не закрывается. «Да» — круг закрыт. «Нет» — такого груза нет "
        "или пара на нём не собралась.",
        ports=_YES_NO,
        stages=(OWN,),
    ),
    BlockType(
        "ask_leg",
        "Спросить «ещё в силе?»",
        "check",
        "ТК ищет в памяти предложение экспедитора по грузу, которого сама прямо не видит и с которым "
        "этот груз собирает круг: одна машина, два рейса подряд, общая маржа пары выше порога круга "
        "и второе плечо даёт прибавку прибыли круга. Свой груз и общий лот на доске не спрашиваются: "
        "ставка экспедитора по ним не лучше начальной цены, а без цены ноль не берётся. Запрос без "
        "названной ставки этот круг не закрывает. Нашла — пишет экспедитору первой: «Груз ещё в силе? "
        "Какая ставка?». «Да» — вопрос ушёл или по тому же грузу уже ждёт ответа. «Нет» — пары нет "
        "или диалог открыть не удалось.",
        ports=_YES_NO,
        stages=(OWN,),
    ),
    BlockType(
        "leg_valid",
        "Груз ещё в силе?",
        "check",
        "«Да», если экспедитор ответил, что груз в силе, и назвал ставку.",
        ports=_YES_NO,
        stages=(ANSWER,),
    ),
    BlockType(
        "close_pair",
        "Круг закрыт?",
        "check",
        "ТК закрывает круг по названной ставке: сама предлагает сделку в диалоге запомненного груза, "
        "экспедитор подтверждает, оба рейса бронируются. Сначала машина из вопроса, затем другая машина "
        "ТК. Пара без прибавки второго плеча не закрывается. «Да» — обе сделки есть. «Нет» — пара не "
        "собралась или вопрос был об обратном грузе: рейс уже назначен, закрывать вдвоём нечего.",
        ports=_YES_NO,
        stages=(ANSWER,),
    ),
    BlockType(
        "await_answer",
        "Ждать ответ экспедитора",
        "wait",
        "ТК ждёт ответа на свой вопрос, груз пока никуда не едет. С ответом решение идёт от входа "
        "«Экспедитор ответил на вопрос ТК». Если вопроса в пути нет, груз решается заново на "
        "следующем шаге.",
        stages=(OWN,),
    ),
    BlockType(
        "propose_known",
        "Предложить сделки по подтверждённым ставкам",
        "action",
        "По другим запомненным грузам: если экспедитор уже подтвердил ставку и она проходит порог одного "
        "рейса, ТК сама предлагает сделку в диалоге того груза, не дожидаясь нового вопроса. Решение по "
        "этому грузу идёт дальше.",
        ports=_NEXT,
        stages=(OWN,),
    ),
    BlockType(
        "own_trip",
        "Везти своей машиной",
        "action",
        "Без круга: свой груз ТК ставит на лучшую свободную машину, на общий лот подаёт заявку — лот "
        "получает ТК с самой ранней подачей. Машины нет — груз ждёт следующего шага.",
        stages=(OWN,),
    ),
    BlockType(
        "propose_solo",
        "Предложить сделку одним рейсом",
        "action",
        "Круг не собрался, но названная ставка проходит порог одного рейса: ТК сама предлагает сделку по "
        "запомненному грузу. Так же берётся обратный груз: рейс уже назначен, и ставка проходит порог "
        "машины или держит круг с этим рейсом. Если реплики сделки по кругу уже ушли, второй раз не "
        "предлагает. Груз, которому искали пару, дальше идёт одним рейсом.",
        stages=(ANSWER,),
    ),
    BlockType(
        "done",
        "Закончить",
        "action",
        "ТК больше ничего не делает. Если круг не закрыт, груз, которому искали пару, дальше идёт "
        "одним рейсом.",
        stages=(OWN, ANSWER),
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
    # Доля убытка выезда из города выгрузки, которую ТК закладывает в порог прямого рейса. 0 — не закладывает.
    exit_loss_share_pct: float = 50.0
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
        name="маржа направления домой",
    ),
    ParamSpec(
        "out_direction_margin",
        "Выезд из дома",
        "number",
        12.0,
        unit="п.",
        group="Маржа машины: направление",
        hint="Погрузка в домашнем городе.",
        name="маржа выезда из дома",
    ),
    ParamSpec(
        "pass_direction_margin",
        "Плечо мимо дома",
        "number",
        10.0,
        unit="п.",
        group="Маржа машины: направление",
        hint="Ни погрузка, ни выгрузка не в домашнем городе.",
        name="маржа плеча мимо дома",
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
        name="скидка маржи за простой",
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
        name="шаг простоя",
    ),
    ParamSpec(
        "idle_discount_cap",
        "Потолок скидки",
        "number",
        8.0,
        unit="п.",
        group="Маржа машины: простой",
        hint="Больше этого простой маржу не снижает.",
        name="потолок скидки за простой",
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
        name="надбавка за цепочку не домой",
    ),
    ParamSpec(
        "chain_surcharge_cap",
        "Потолок надбавки",
        "number",
        9.0,
        unit="п.",
        group="Маржа машины: цепочка",
        name="потолок надбавки за цепочку",
    ),
    ParamSpec(
        "margin_min",
        "Маржа не ниже",
        "number",
        0.0,
        unit="п.",
        group="Маржа машины: границы",
        hint="Собранная маржа зажимается в эти границы до шага уступки.",
        name="маржа не ниже",
    ),
    ParamSpec(
        "margin_max",
        "Маржа не выше",
        "number",
        30.0,
        unit="п.",
        group="Маржа машины: границы",
        name="маржа не выше",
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
        name="шаг уступки",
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
        name="порог пары «в круг»",
    ),
    ParamSpec(
        "exit_loss_share_pct",
        "Надбавка за выезд",
        "number",
        50.0,
        unit="%",
        group="Выезд из города выгрузки",
        hint="Доля убытка выезда из города выгрузки, которую ТК добавляет к порогу и ставке прямого рейса туда. "
        "Убыток выезда — на сколько средняя ставка ATI из города ниже себестоимости ТК. Следующий рейс "
        "за таким рейсом может быть ниже своей себестоимости на эту надбавку, если сам ведёт в город, "
        "откуда выезд окупается. 0 — надбавки нет, и обратное плечо снова покрывает свою себестоимость.",
        name="надбавка за выезд из города выгрузки",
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
    # Только для рисунка. Проверка: «да» вниз и «нет» вправо, flip меняет выходы местами.
    # «Ожидание» и «Отказ»: выход «далее» у ожидания вниз, у отказа вправо, flip — в другую сторону.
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


def parse_params(raw: Any) -> AlgoParams:
    """Проверить «Параметры ТК» отдельно от схемы: страница настроек компании сохраняет их без узлов."""
    return _parse_params(raw)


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
            _counter_chain(nodes, edges, nodes[-1], taken)
    return nodes, edges


def _parse_nodes(raw: Any) -> tuple[Node, ...]:
    if not isinstance(raw, list) or not raw:
        raise AlgorithmError("В схеме нет блоков")
    if len(raw) > MAX_NODES + _LOAD_HEADROOM:
        raise AlgorithmError(f"Слишком много блоков: больше {MAX_NODES + _LOAD_HEADROOM}")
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
        if not isinstance(node_id, str) or NODE_ID.fullmatch(node_id) is None:
            raise AlgorithmError("Блок: id — до 40 латинских букв, цифр и знаков «_»")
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
                flip=flip and block.flippable,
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


def stage_after(node: Node, stage: str, port: str = "next") -> str:
    """Стадия за выходом ``port`` блока.

    Её меняют ожидание опроса (дальше — «после окна ожидания»), отказ (дальше — «после отказа»,
    а с причиной «низкая ставка» — сразу «после отказа „низкая ставка“») и проверка причины.
    """
    if node.type == WAIT and node.param("mode") == WAIT_WINDOW:
        return WINDOW
    if node.type == "decline":
        return LOW_RATE if node.param("reason") == "low_rate" else DECLINED
    if node.type == "is_low_rate":
        return LOW_RATE if port == "yes" else DECLINED
    return stage


def open_ended(node: Node) -> bool:
    """Выходы блока можно не подключать: за отказом пустой выход значит «диалог закрыт»."""
    return node.type == "decline" or set(node.block.stages) <= {DECLINED, LOW_RATE}


@lru_cache(maxsize=64)
def reachable(algorithm: Algorithm) -> frozenset[str]:
    """id блоков, до которых доходит решение хотя бы от одного входа."""
    found: set[str] = set()
    for node in algorithm.nodes:
        if node.block.opens is None:
            continue
        pending = [node]
        while pending:
            current = pending.pop()
            if current.node_id in found:
                continue
            found.add(current.node_id)
            for port, _label in current.block.ports:
                target = algorithm.follow(current, port)
                if target is not None:
                    pending.append(target)
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class Number:
    """Одно число схемы: его видит редактор, его же меняет дневной агент.

    ``key`` — имя числа в ответе агента и в журнале: ключ параметра ТК или
    ``<id блока>__<параметр>``. ``value`` — действующее значение: пустое число блока
    («как в настройках компании») уже заменено числом компании.
    """

    key: str
    label: str
    value: float
    unit: str
    integer: bool
    minimum: float | None
    positive: bool
    hint: str
    node_id: str | None
    param: str

    def bounds(self) -> str:
        """Ограничение словами, для подсказки модели. Пусто — любое число."""
        kind = "целое число" if self.integer else "число"
        if self.positive:
            return f"{kind} больше 0"
        if self.minimum is not None:
            return f"{kind} не меньше {self.minimum:g}"
        return "целое число" if self.integer else ""


def scheme_numbers(
    algorithm: Algorithm,
    inherited: Mapping[str, float],
    *,
    tuning: Mapping[str, float] | None = None,
) -> tuple[Number, ...]:
    """Все числа схемы: параметры ТК, затем числа блоков, до которых доходит решение.

    ``inherited`` — числа компании для пустых чисел блоков (окно и пауза).
    ``tuning`` — пять чисел порога из прогона, если их дали отдельно от схемы.
    """
    numbers: list[Number] = []
    for spec in PARAM_SPECS:
        if not spec.numeric:
            continue
        value = float(getattr(algorithm.params, spec.key))
        if tuning is not None and spec.key in tuning:
            value = float(tuning[spec.key])
        numbers.append(_number(spec.key, spec.name or spec.label, value, spec, None))
    live = reachable(algorithm)
    for node in algorithm.nodes:
        if node.node_id not in live:
            continue
        for spec in node.block.params:
            if not spec.numeric:
                continue
            if spec.when is not None and node.param(spec.when[0]) != spec.when[1]:
                continue
            raw = node.param(spec.key)
            value = float(inherited[cast(str, spec.inherit)]) if raw is None else float(cast(float, raw))
            numbers.append(
                _number(f"{node.node_id}__{spec.key}", f"«{node.label}»: {spec.name or spec.label}", value, spec, node)
            )
    return tuple(numbers)


def _number(key: str, label: str, value: float, spec: ParamSpec, node: Node | None) -> Number:
    return Number(
        key=key,
        label=f"{label}, {spec.unit}" if spec.unit and spec.unit != "п." else label,
        value=value,
        unit=spec.unit,
        integer=spec.kind == "integer",
        minimum=spec.minimum,
        positive=spec.positive,
        hint=spec.hint,
        node_id=None if node is None else node.node_id,
        param=spec.key,
    )


def with_numbers(algorithm: Algorithm, values: Mapping[str, float], inherited: Mapping[str, float]) -> Algorithm:
    """Та же схема с новыми числами. Блоки и связи не меняются, проверка — как при сохранении.

    ``values`` — по ключам ``scheme_numbers``. Пустое число блока остаётся пустым, пока новое
    значение совпадает с числом компании: блок и дальше идёт за настройками компании.
    """
    known = {number.key: number for number in scheme_numbers(algorithm, inherited)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise AlgorithmError(f"В схеме нет числа «{unknown[0]}»")
    params = algorithm.params
    nodes = {node.node_id: dict(node.params) for node in algorithm.nodes}
    for key, value in values.items():
        number = known[key]
        if number.node_id is None:
            checked = _value(value, _PARAM_SPEC[number.param], where="Параметры ТК")
            params = replace(params, **cast(dict[str, Any], {number.param: checked}))
            continue
        node = cast(Node, algorithm.node(number.node_id))
        spec = next(item for item in node.block.params if item.key == number.param)
        number_value = _value(value, spec, where=f"Блок «{node.label}»")
        current = nodes[node.node_id][spec.key]
        if current is None and spec.inherit is not None and number_value == inherited[spec.inherit]:
            continue
        nodes[node.node_id][spec.key] = number_value
    if params.margin_min > params.margin_max:
        raise AlgorithmError("Параметры ТК: «Маржа не ниже» больше, чем «Маржа не выше»")
    changed = replace(
        algorithm,
        params=params,
        nodes=tuple(replace(node, params=tuple(nodes[node.node_id].items())) for node in algorithm.nodes),
    )
    for node in changed.nodes:
        if node.type != WAIT or node.param("mode") != WAIT_WINDOW or node.node_id not in reachable(changed):
            continue
        low, high = node.param("min"), node.param("max")
        low = inherited["carrier_offer_window_min"] if low is None else low
        high = inherited["carrier_offer_window_max"] if high is None else high
        if cast(float, low) > cast(float, high):
            raise AlgorithmError(f"Блок «{node.label}»: «от» больше «до»")
    return changed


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
        for port, label in node.block.ports:
            target = algorithm.follow(node, port)
            if target is None:
                if open_ended(node):
                    continue
                raise AlgorithmError(f"У блока «{node.label}» не подключён выход «{label}»")
            visit(target, stage_after(node, stage, port))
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


def _counter_chain(
    nodes: list[Any],
    edges: list[Any],
    decline: dict[str, Any],
    taken: set[str],
) -> None:
    """Поставить за отказом то, что раньше делал код: «низкая ставка» — со встречной «Готов от».

    Причина «по ситуации» — через проверку причины, «низкая ставка» — сразу встречная, у остальных
    причин встречной не было. Блоки встают справа от отказа, на первое свободное место в его ряду.
    """
    params = decline.get("params")
    reason = params.get("reason", AUTO_REASON) if isinstance(params, dict) else AUTO_REASON
    if reason not in {AUTO_REASON, "low_rate"}:
        return

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def fresh(base: str) -> str:
        unique, index = base, 2
        while unique in taken:
            unique = f"{base[:36]}_{index}"
            index += 1
        taken.add(unique)
        return unique

    y = number(decline.get("y"))
    x = number(decline.get("x"))

    def place() -> float:
        nonlocal x
        for _ in range(MAX_NODES):
            x += 280
            if not any(
                isinstance(item, dict) and abs(number(item.get("x")) - x) < 240 and abs(number(item.get("y")) - y) < 90
                for item in nodes
            ):
                break
        return x

    source, port = str(decline["id"]), "next"
    if reason == AUTO_REASON:
        check = fresh(f"{source[:36]}_low")
        nodes.append({"id": check, "type": "is_low_rate", "x": place(), "y": y, "flip": True})
        edges.append({"from": source, "port": port, "to": check})
        source, port = check, "yes"
    counter = fresh(f"{str(decline['id'])[:35]}_from")
    nodes.append({"id": counter, "type": "counter", "x": place(), "y": y})
    edges.append({"from": source, "port": port, "to": counter})


# Ширина встроенной цепочки запроса ставки: четыре колонки блоков по 220 с шагом 280.
_ASK_BRANCH_WIDTH = 1060


def _ask_branch(left: int, top: int) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    """Встроенная цепочка от входа «Экспедитор запросил ставку»; левый верхний угол — (left, top)."""
    side = left + 280
    nodes = [
        _node("ask", "price_request", left, top),
        _node("ask_free", "cargo_free", side, top),
        _node("ask_free_no", "decline", side + 280, top, reason="no_truck"),
        _node("ask_time", "on_time", left, top + 120),
        _node("ask_time_no", "decline", side, top + 120, reason=AUTO_REASON),
        # Чужое невидимое плечо. Свой груз и общий лот на доске блок не спрашивает.
        _node("ask_poll", "poll_round_leg", left, top + 240, flip=True),
        _node("ask_wait", "await_leg", side, top + 240),
        # Ставка второго плеча не в ноль: прибыль круга растёт на прибавку ТК.
        _node("ask_quote", "quote", left, top + 360),
        # За отказом: причина — низкая ставка? да — встречная «Готов от».
        _node("ask_time_low", "is_low_rate", side + 280, top + 120, flip=True),
        _node("ask_time_from", "counter", side + 560, top + 120),
    ]
    links = [
        ("ask_time_no", "next", "ask_time_low"),
        ("ask_time_low", "yes", "ask_time_from"),
        ("ask", "next", "ask_free"),
        ("ask_free", "yes", "ask_time"),
        ("ask_free", "no", "ask_free_no"),
        ("ask_time", "yes", "ask_poll"),
        ("ask_time", "no", "ask_time_no"),
        ("ask_poll", "yes", "ask_wait"),
        ("ask_poll", "no", "ask_quote"),
    ]
    return nodes, links


# От левого края цепочки своего груза до цепочки ответа экспедитора: во встроенной схеме она встаёт под входом «Экспедитор назвал ставку».
_INITIATIVE_GAP = 1180


def _initiative_branches(left: int, top: int) -> tuple[list[dict[str, Any]], list[tuple[str, str, str]]]:
    """Встроенные цепочки диалога, который начинает ТК: свой груз и ответ экспедитора на её вопрос."""
    side = left + 280
    back = left + _INITIATIVE_GAP
    nodes = [
        # У ТК свой груз или общий лот.
        _node("own", "own_cargo", left, top),
        _node("own_known", "close_known_pair", left, top + 120, flip=True),
        _node("own_known_done", "done", side, top + 120),
        _node("own_solos", "propose_known", left, top + 240),
        _node("own_ask", "ask_leg", left, top + 360, flip=True),
        _node("own_wait", "await_answer", side, top + 360),
        # Прежде чем везти одним рейсом: как машина уедет из города выгрузки по средним ATI.
        _node("own_exit", "exit_pays", left, top + 480),
        # Ставки оттуда ниже себестоимости: сразу искать обратный груз, чтобы машина там не зависла.
        _node("own_seek", "seek_return", side, top + 480),
        _node("own_trip", "own_trip", left, top + 600),
        # Экспедитор ответил на вопрос ТК.
        _node("answer", "leg_answer", back, top),
        _node("answer_valid", "leg_valid", back, top + 120),
        _node("answer_gone", "done", back + 280, top + 120),
        _node("answer_pair", "close_pair", back, top + 240),
        _node("answer_solo", "propose_solo", back + 280, top + 240),
        _node("answer_done", "done", back, top + 360),
    ]
    links = [
        ("own", "next", "own_known"),
        ("own_known", "yes", "own_known_done"),
        ("own_known", "no", "own_solos"),
        ("own_solos", "next", "own_ask"),
        ("own_ask", "yes", "own_wait"),
        ("own_ask", "no", "own_exit"),
        ("own_exit", "yes", "own_trip"),
        ("own_exit", "no", "own_seek"),
        ("own_seek", "next", "own_trip"),
        ("answer", "next", "answer_valid"),
        ("answer_valid", "yes", "answer_pair"),
        ("answer_valid", "no", "answer_gone"),
        ("answer_pair", "yes", "answer_done"),
        ("answer_pair", "no", "answer_solo"),
    ]
    return nodes, links


def _splice_round_lift(nodes: list[Any], edges: list[Any], taken: set[str]) -> None:
    """Перед «Второе плечо круга закрыто?» — «Второе плечо растит прибыль?».

    «Да» ведёт к закрытию плеча. «Нет» — туда, куда раньше вёл отказ закрытия.
    Проверка, которая уже стоит прямо перед закрытием, не дублируется. Процент
    в блок не пишется. Блок встаёт слева от закрытия, на первое свободное место.
    """

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def occupied(x: float, y: float) -> bool:
        return any(
            isinstance(item, dict) and abs(number(item.get("x")) - x) < 240 and abs(number(item.get("y")) - y) < 90
            for item in nodes
        )

    def tagged(source: str, suffix: str) -> str:
        base = f"{source[: _ID_LIMIT - len(suffix)]}{suffix}"
        unique, index = base, 2
        while unique in taken:
            extra = f"_{index}"
            unique = f"{base[: _ID_LIMIT - len(extra)]}{extra}"
            index += 1
        taken.add(unique)
        return unique

    def place(x: float, y: float) -> tuple[float, float]:
        for _ in range(MAX_NODES):
            if not occupied(x, y):
                return x, y
            x += 280
        return x, y

    by_id = {item.get("id"): item for item in nodes if isinstance(item, dict)}
    closes = [item for item in nodes if isinstance(item, dict) and item.get("type") == "close_round_leg"]
    for close in closes:
        close_id = close.get("id")
        if not isinstance(close_id, str):
            continue
        incoming = [edge for edge in edges if isinstance(edge, dict) and edge.get("to") == close_id]
        if not incoming:
            continue
        if any(by_id.get(edge.get("from"), {}).get("type") == "lifts_round_profit" for edge in incoming):
            continue
        no_edge = next(
            (
                edge
                for edge in edges
                if isinstance(edge, dict) and edge.get("from") == close_id and edge.get("port") == "no"
            ),
            None,
        )
        no_target = no_edge.get("to") if isinstance(no_edge, dict) else None
        check_x, check_y = place(number(close.get("x")) - 280, number(close.get("y")))
        check_id = tagged(close_id, "_lift")
        check = {"id": check_id, "type": "lifts_round_profit", "x": check_x, "y": check_y, "flip": True}
        nodes.append(check)
        by_id[check_id] = check
        for edge in incoming:
            edge["to"] = check_id
        edges.append({"from": check_id, "port": "yes", "to": close_id})
        if isinstance(no_target, str):
            edges.append({"from": check_id, "port": "no", "to": no_target})
            continue
        no_id = tagged(close_id, "_nolift")
        no_x, no_y = place(check_x, check_y + 120)
        refusal = {"id": no_id, "type": "decline", "x": no_x, "y": no_y, "params": {"reason": "low_rate"}}
        nodes.append(refusal)
        by_id[no_id] = refusal
        edges.append({"from": check_id, "port": "no", "to": no_id})


def upgrade_document(payload: Any) -> Any:
    """Схема из файла прежней версии получает блоки, которых в ней ещё не было.

    Версия 1 — встроенную цепочку входа «Экспедитор запросил ставку»: она встаёт слева от блоков
    схемы.     Версии 1 и 2 — блоки за каждым отказом, которые повторяют прежнее поведение: к «низкой
    ставке» прикладывается встречная «Готов от». Версии 1–3 — цепочки диалога, который начинает ТК:
    они встают под блоками схемы. Версии 1–4 — перед отказом по «нет» у «Ставка не ниже „Готов от“?»
    проверка «Круг этого тика уже держит ставку?»: «да» закрывает пару сразу. Версии 1–5 — сразу
    после каждого входа экспедитора проверка «Груз ещё свободен?»: «нет» — отказ «нет машины»,
    «да» — прежнее продолжение входа. Версии 1–6 — перед «Второе плечо круга закрыто?» проверка
    «Второе плечо растит прибыль?»: «да» закрывает плечо, «нет» ведёт туда, куда раньше вёл отказ
    закрытия. Процент в блок не пишется: это настройка ТК. Версии 1–7 — перед «Подтвердить рейс»
    (кроме рейса круга) и перед «Везти своей машиной» проверка «Выезд из города выгрузки
    окупается?»: «да» — прежний исход, «нет» — «Искать обратный груз» и тот же исход. Встречная
    за отказом возвращается только файлам версии 1–2: файл версии 5, где её сняли, при чтении
    получает проверку груза, прибавку и выезд, не встречную. Документ нынешней версии не меняется:
    если входа, встречной или этих проверок в нём нет, их убрали намеренно.
    """
    if not isinstance(payload, dict):
        return payload
    data = cast(dict[str, Any], payload)
    version = data.get("version", 1)
    nodes = data.get("nodes")
    if isinstance(version, bool) or not isinstance(version, int) or version >= VERSION:
        return payload
    if not isinstance(nodes, list) or not all(isinstance(item, dict) for item in nodes):
        return payload
    upgraded = {**data, "version": VERSION}
    raw_edges = data.get("edges", [])
    all_nodes: list[Any] = list(nodes)
    all_edges: list[Any] = list(raw_edges) if isinstance(raw_edges, list) else []
    taken = {str(item.get("id")) for item in nodes}

    def number(item: dict[str, Any], key: str) -> float:
        value = item.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def add(added: list[dict[str, Any]], links: list[tuple[str, str, str]]) -> None:
        rename: dict[str, str] = {}
        for item in added:
            node_id = str(item["id"])
            unique = node_id
            index = 2
            while unique in taken:
                unique = f"{node_id}_{index}"
                index += 1
            taken.add(unique)
            rename[node_id] = unique
            item["id"] = unique
        all_nodes.extend(added)
        all_edges.extend({"from": rename[source], "port": port, "to": rename[target]} for source, port, target in links)

    if version < 2 and not any(item.get("type") == "price_request" for item in nodes):
        left = int(min((number(item, "x") for item in nodes), default=40.0)) - _ASK_BRANCH_WIDTH - 120
        top = int(min((number(item, "y") for item in nodes), default=40.0))
        add(*_ask_branch(left, top))

    if version < 4 and not any(item.get("type") in {"own_cargo", "leg_answer"} for item in nodes):
        # Отказы новых цепочек нет: блоки за отказом ниже их не трогают.
        left = int(min((number(item, "x") for item in all_nodes), default=40.0))
        top = int(max((number(item, "y") for item in all_nodes), default=40.0)) + 200
        add(*_initiative_branches(left, top))

    if version < 5:
        _splice_same_tick(all_nodes, all_edges, taken)
    if version < 6:
        _splice_cargo_free(all_nodes, all_edges, taken)
    if version < 7:
        _splice_round_lift(all_nodes, all_edges, taken)
    if version < 8:
        _splice_return_search(all_nodes, all_edges, taken)

    # Со версии 3 встречная — блок схемы. Снятую намеренно не возвращаем: иначе чтение файла 5
    # снова прикладывает «Готов от» к отказу, у которого выход пуст.
    if version < 3:
        wired = {edge.get("from") for edge in all_edges if isinstance(edge, dict)}
        for item in list(all_nodes):
            if item.get("type") == "decline" and isinstance(item.get("id"), str) and item["id"] not in wired:
                _counter_chain(all_nodes, all_edges, item, taken)
    upgraded["nodes"] = all_nodes
    upgraded["edges"] = all_edges
    return upgraded


def _reached_stages(nodes: list[Any], edges: list[Any]) -> dict[str, set[str]]:
    """Стадии, на которых блок достижим от входов. Кольцо обходится один раз."""
    by_id = {
        str(item["id"]): item
        for item in nodes
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    links: dict[tuple[str, str], str] = {}
    for edge in edges:
        if (
            isinstance(edge, dict)
            and isinstance(edge.get("from"), str)
            and isinstance(edge.get("port"), str)
            and isinstance(edge.get("to"), str)
        ):
            links[(edge["from"], edge["port"])] = edge["to"]
    found: dict[str, set[str]] = {}
    seen: set[tuple[str, str]] = set()

    def stage_after(node: dict[str, Any], stage: str, port: str) -> str:
        kind = node.get("type")
        raw_params = node.get("params")
        params = cast(dict[str, Any], raw_params) if isinstance(raw_params, dict) else {}
        if kind == WAIT and params.get("mode", WAIT_WINDOW) == WAIT_WINDOW:
            return WINDOW
        if kind == "decline":
            return LOW_RATE if params.get("reason", AUTO_REASON) == "low_rate" else DECLINED
        if kind == "is_low_rate":
            return LOW_RATE if port == "yes" else DECLINED
        return stage

    def visit(node_id: str, stage: str) -> None:
        if (node_id, stage) in seen:
            return
        node = by_id.get(node_id)
        if node is None:
            return
        seen.add((node_id, stage))
        found.setdefault(node_id, set()).add(stage)
        kind = node.get("type")
        block = BLOCKS.get(kind) if isinstance(kind, str) else None
        if block is None:
            return
        for port, _label in block.ports:
            target = links.get((node_id, port))
            if target is not None:
                visit(target, stage_after(node, stage, port))

    for node in by_id.values():
        kind = node.get("type")
        block = BLOCKS.get(kind) if isinstance(kind, str) else None
        if block is not None and block.opens is not None:
            visit(str(node["id"]), block.opens)
    return found


def _splice_same_tick(nodes: list[Any], edges: list[Any], taken: set[str]) -> None:
    """Перед отказом по «нет» у «Ставка не ниже „Готов от“?» — круг этого тика.

    «Да» закрывает пару сразу, «нет» ведёт туда, куда раньше вело «нет» проверки ставки.
    Только проверка, до которой решение доходит после ставки экспедитора: после окна
    ожидания блок круга этого тика стоять не может. Блоки встают на первое свободное
    место справа от проверки, закрытие — под ними.
    """
    if any(isinstance(item, dict) and item.get("type") == "same_tick_round" for item in nodes):
        return
    arrival_only = {
        node_id for node_id, stages in _reached_stages(nodes, edges).items() if stages == {ARRIVAL}
    }

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def occupied(x: float, y: float) -> bool:
        return any(
            isinstance(item, dict) and abs(number(item.get("x")) - x) < 240 and abs(number(item.get("y")) - y) < 90
            for item in nodes
        )

    def fresh(base: str) -> str:
        unique, index = base, 2
        while unique in taken:
            unique = f"{base[:36]}_{index}"
            index += 1
        taken.add(unique)
        return unique

    def place(x: float, y: float) -> tuple[float, float]:
        for _ in range(MAX_NODES):
            if not occupied(x, y):
                return x, y
            x += 280
        return x, y

    for edge in list(edges):
        if not isinstance(edge, dict) or edge.get("port") != "no":
            continue
        source_id = edge.get("from")
        source = next(
            (
                item
                for item in nodes
                if isinstance(item, dict) and item.get("id") == source_id and item.get("type") == "covers_quote"
            ),
            None,
        )
        if source is None or not isinstance(edge.get("to"), str) or source_id not in arrival_only:
            continue
        check_x, check_y = place(number(source.get("x")) + 280, number(source.get("y")))
        close_x, close_y = place(check_x, check_y + 120)
        check_id, close_id = fresh("quote_round"), fresh("quote_close")
        nodes.append({"id": check_id, "type": "same_tick_round", "x": check_x, "y": check_y})
        nodes.append({"id": close_id, "type": "close_same_tick", "x": close_x, "y": close_y})
        target = edge["to"]
        edge["to"] = check_id
        edges.append({"from": check_id, "port": "no", "to": target})
        edges.append({"from": check_id, "port": "yes", "to": close_id})


# Исходы, перед которыми ТК смотрит выезд из города выгрузки: согласие на прямой рейс.
_DIRECT_TRIPS = ("confirm", "own_trip")


def _splice_return_search(nodes: list[Any], edges: list[Any], taken: set[str]) -> None:
    """Перед согласием на прямой рейс — выезд из города выгрузки и поиск обратного груза.

    Согласие — «Подтвердить рейс» и «Везти своей машиной». «Да» проверки выезда ведёт к этому
    исходу, «нет» — к блоку «Искать обратный груз» и от него к тому же исходу. Подтверждение
    сразу за «Второе плечо круга закрыто?» — рейс круга: второе плечо у него уже есть, проверка
    не нужна. Исход, перед которым проверка выезда или поиск уже стоят, не меняется: так цепочка
    своего груза, которую файл версии 1–3 получил при этом же чтении, второй раз не дополняется.
    Блоки встают справа от исхода, на первое свободное место в его ряду.
    """

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def occupied(x: float, y: float) -> bool:
        return any(
            isinstance(item, dict) and abs(number(item.get("x")) - x) < 240 and abs(number(item.get("y")) - y) < 90
            for item in nodes
        )

    def tagged(source: str, suffix: str) -> str:
        base = f"{source[: _ID_LIMIT - len(suffix)]}{suffix}"
        unique, index = base, 2
        while unique in taken:
            extra = f"_{index}"
            unique = f"{base[: _ID_LIMIT - len(extra)]}{extra}"
            index += 1
        taken.add(unique)
        return unique

    def place(x: float, y: float) -> tuple[float, float]:
        for _ in range(MAX_NODES):
            if not occupied(x, y):
                return x, y
            x += 280
        return x, y

    by_id = {item.get("id"): item for item in nodes if isinstance(item, dict)}
    for target in [item for item in nodes if isinstance(item, dict) and item.get("type") in _DIRECT_TRIPS]:
        target_id = target.get("id")
        if not isinstance(target_id, str):
            continue
        incoming = [
            edge
            for edge in edges
            if isinstance(edge, dict)
            and edge.get("to") == target_id
            and not (
                by_id.get(edge.get("from"), {}).get("type") == "close_round_leg" and edge.get("port") == "yes"
            )
        ]
        if not incoming:
            continue
        if any(by_id.get(edge.get("from"), {}).get("type") in {"exit_pays", "seek_return"} for edge in incoming):
            continue
        check_x, check_y = place(number(target.get("x")) + 280, number(target.get("y")))
        check_id = tagged(target_id, "_exit")
        check = {"id": check_id, "type": "exit_pays", "x": check_x, "y": check_y}
        nodes.append(check)
        by_id[check_id] = check
        seek_x, seek_y = place(check_x + 280, check_y)
        seek_id = tagged(target_id, "_seek")
        seek = {"id": seek_id, "type": "seek_return", "x": seek_x, "y": seek_y}
        nodes.append(seek)
        by_id[seek_id] = seek
        for edge in incoming:
            edge["to"] = check_id
        edges.append({"from": check_id, "port": "yes", "to": target_id})
        edges.append({"from": check_id, "port": "no", "to": seek_id})
        edges.append({"from": seek_id, "port": "next", "to": target_id})


_CARGO_FREE_ENTRIES = ("price_request", "start", "proposal")


def _splice_cargo_free(nodes: list[Any], edges: list[Any], taken: set[str]) -> None:
    """Сразу после входа экспедитора — «Груз ещё свободен?».

    «Да» ведёт туда, куда раньше вёл вход. «Нет» — отказ «нет машины». Вход без выхода
    «далее» не трогаем: «да» было бы не к чему подключить. Проверка, которая уже стоит
    первой, не дублируется. Блоки встают справа от входа, на первое свободное место.
    """

    def number(value: Any) -> float:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def occupied(x: float, y: float) -> bool:
        return any(
            isinstance(item, dict) and abs(number(item.get("x")) - x) < 240 and abs(number(item.get("y")) - y) < 90
            for item in nodes
        )

    def tagged(source: str, suffix: str) -> str:
        """Суффикс входит в лимит id. Коллизия укорачивает основу, а не дописывает сверх 40."""
        base = f"{source[: _ID_LIMIT - len(suffix)]}{suffix}"
        unique, index = base, 2
        while unique in taken:
            extra = f"_{index}"
            unique = f"{base[: _ID_LIMIT - len(extra)]}{extra}"
            index += 1
        taken.add(unique)
        return unique

    def place(x: float, y: float) -> tuple[float, float]:
        for _ in range(MAX_NODES):
            if not occupied(x, y):
                return x, y
            x += 280
        return x, y

    by_id = {item.get("id"): item for item in nodes if isinstance(item, dict)}
    for edge in list(edges):
        if not isinstance(edge, dict) or edge.get("port") != "next":
            continue
        source_id = edge.get("from")
        source = by_id.get(source_id)
        if (
            not isinstance(source_id, str)
            or not isinstance(source, dict)
            or source.get("type") not in _CARGO_FREE_ENTRIES
        ):
            continue
        target_id = edge.get("to")
        target = by_id.get(target_id)
        if not isinstance(target_id, str) or (isinstance(target, dict) and target.get("type") == "cargo_free"):
            continue
        check_x, check_y = place(number(source.get("x")) + 280, number(source.get("y")))
        no_x, no_y = place(check_x + 280, check_y)
        check_id, no_id = tagged(source_id, "_free"), tagged(source_id, "_taken")
        check = {"id": check_id, "type": "cargo_free", "x": check_x, "y": check_y}
        refusal = {"id": no_id, "type": "decline", "x": no_x, "y": no_y, "params": {"reason": "no_truck"}}
        nodes.append(check)
        nodes.append(refusal)
        by_id[check_id] = check
        by_id[no_id] = refusal
        edge["to"] = check_id
        edges.append({"from": check_id, "port": "yes", "to": target_id})
        edges.append({"from": check_id, "port": "no", "to": no_id})


def default_document() -> dict[str, Any]:
    """Встроенная схема: тот же порядок шагов, что раньше был зашит в агенте ТК."""
    # «Переспросить плечо круга?» стоит там же. Видимый свой груз и общий лот он не спрашивает:
    # это подпись проверки в catalog(), файл схемы её не хранит.
    ask_nodes, ask_links = _ask_branch(40 - _ASK_BRANCH_WIDTH - 120, 40)
    deal = 1500
    own_nodes, own_links = _initiative_branches(40 - _ASK_BRANCH_WIDTH - 120, 1080)
    nodes = [
        # Экспедитор запросил ставку.
        *ask_nodes,
        # Экспедитор назвал ставку.
        _node("start", "start", 40, 40),
        _node("rate_free", "cargo_free", 320, 40),
        _node("rate_taken", "decline", 600, 40, reason="no_truck"),
        _node("quote", "covers_quote", 40, 160),
        # Ставка ниже «Готов от», но свой груз или общий лот этого тика уже держит круг.
        _node("quote_round", "same_tick_round", 320, 160),
        _node("quote_close", "close_same_tick", 320, 280),
        _node("quote_no", "decline", 600, 160, reason=AUTO_REASON),
        _node("quote_low", "is_low_rate", 880, 160, flip=True),
        _node("quote_from", "counter", 1160, 160),
        _node("instant", "covers_margin", 40, 280, extra=5.0),
        _node("ready", "ready", 40, 400),
        # Ставка не берётся сразу: ждём опрос дороже или круг, потом решаем заново.
        _node("wait", WAIT, 320, 400, mode=WAIT_WINDOW),
        _node("passes", "passes_threshold", 320, 520),
        _node("passes_no", "decline", 600, 520, reason=AUTO_REASON),
        _node("passes_low", "is_low_rate", 880, 520, flip=True),
        _node("passes_from", "counter", 1160, 520),
        _node("ready_late", "ready", 320, 640),
        # Экспедитор предложил сделку.
        _node("proposal", "proposal", deal, 40),
        _node("deal_free", "cargo_free", deal + 280, 40),
        _node("deal_taken", "decline", deal + 560, 40, reason="no_truck"),
        _node("round", "round_named", deal, 160, flip=True),
        # Второе плечо берётся, только если прибыль круга выросла на прибавку ТК. Процент — настройка, не число блока.
        _node("lift", "lifts_round_profit", deal + 280, 160, flip=True),
        _node("leg", "close_round_leg", deal + 560, 160, flip=True),
        _node("leg_yes", "confirm", deal + 840, 160),
        # Ставка круга без второго плеча — всегда «низкая ставка»: встречная стоит сразу за отказом.
        _node("leg_no", "decline", deal + 280, 280, reason="low_rate"),
        _node("leg_from", "counter", deal + 560, 280),
        _node("recheck", "passes_threshold", deal, 400),
        _node("recheck_no", "decline", deal + 280, 400, reason=AUTO_REASON),
        _node("recheck_low", "is_low_rate", deal + 560, 400, flip=True),
        _node("recheck_from", "counter", deal + 840, 400),
        # Пока по машине жив диалог выгоднее, ждём его исход; нет такого — блок проходится сразу.
        _node("stall", WAIT, deal, 520, mode=WAIT_RIVAL),
        _node("after", "passes_threshold", deal, 640),
        _node("after_no", "decline", deal + 280, 640, reason=AUTO_REASON),
        _node("after_low", "is_low_rate", deal + 560, 640, flip=True),
        _node("after_from", "counter", deal + 840, 640),
        # Прежде чем согласиться на прямой рейс: как машина уедет из города выгрузки по средним ATI.
        _node("deal_exit", "exit_pays", deal, 760),
        # Ставки оттуда ниже себестоимости: сразу искать обратный груз, чтобы машина там не зависла.
        _node("deal_seek", "seek_return", deal + 280, 760),
        _node("confirm", "confirm", deal, 880),
        # Диалог, который начинает ТК: свой груз или общий лот и ответ экспедитора на её вопрос.
        *own_nodes,
    ]
    links = [
        *ask_links,
        ("start", "next", "rate_free"),
        ("rate_free", "yes", "quote"),
        ("rate_free", "no", "rate_taken"),
        ("quote", "yes", "instant"),
        ("quote", "no", "quote_round"),
        ("quote_round", "yes", "quote_close"),
        ("quote_round", "no", "quote_no"),
        ("quote_no", "next", "quote_low"),
        ("quote_low", "yes", "quote_from"),
        ("instant", "yes", "ready"),
        ("instant", "no", "wait"),
        ("wait", "next", "passes"),
        ("passes", "yes", "ready_late"),
        ("passes", "no", "passes_no"),
        ("passes_no", "next", "passes_low"),
        ("passes_low", "yes", "passes_from"),
        ("proposal", "next", "deal_free"),
        ("deal_free", "yes", "round"),
        ("deal_free", "no", "deal_taken"),
        ("round", "yes", "lift"),
        ("round", "no", "recheck"),
        ("lift", "yes", "leg"),
        ("lift", "no", "leg_no"),
        ("leg", "yes", "leg_yes"),
        ("leg", "no", "leg_no"),
        ("leg_no", "next", "leg_from"),
        ("recheck", "yes", "stall"),
        ("recheck", "no", "recheck_no"),
        ("recheck_no", "next", "recheck_low"),
        ("recheck_low", "yes", "recheck_from"),
        ("stall", "next", "after"),
        ("after", "yes", "deal_exit"),
        ("after", "no", "after_no"),
        ("deal_exit", "yes", "confirm"),
        ("deal_exit", "no", "deal_seek"),
        ("deal_seek", "next", "confirm"),
        ("after_no", "next", "after_low"),
        ("after_low", "yes", "after_from"),
        *own_links,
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
