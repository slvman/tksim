"""Алгоритм экспедитора в переговорах с ТК: блоки, связи и числа одной компании.

Схема — входы и цепочки блоков от каждого. Три входа — ход самого экспедитора:

- «У экспедитора новый груз» — груз виден, цена есть, переговоров по нему ещё нет;
- «Экспедитор начинает раунд» — сюда решение приходит из блока «Начать раунд»:
  первый раунд — запрос у ТК, в нём сразу ставка экспедитора, дальше — своя ставка ТК по очереди;
- «Шаг переговоров по грузу» — на каждом шаге прогона, пока груз свободен: пауза до
  нового раунда, ответ на предложение сделки, окно сбора, очередь, встречные ставки ТК.

Два входа — ответ на ход ТК:

- «ТК подтвердила перевозку» — бронь машины и «Рейс назначен»;
- «ТК спросила „груз ещё в силе?“» — ответ со ставкой на этот момент.

Агент экспедитора (``tksim.agents.forwarder``) идёт от входа по связям до блока без выхода.
Проверка выбирает выход «да» или «нет»; часть проверок сама делает ход («Следующей ТК
ушла ставка?») и отвечает, удалось ли. Встроенная схема повторяет порядок шагов, который
раньше был зашит в коде. Обязателен только вход «Шаг переговоров по грузу»: схема без
остального входа идёт от него по встроенной цепочке.

Числа блоков по умолчанию пусты: блок берёт число из настроек компании. Маржа, пол и сроки
раунда живут в настройках компании. Четыре числа схемы — запас до конца дня, порог отказов
«низкая ставка», размер первого опроса и порядок готовых ТК — общие для всех решений
этого экспедитора.

Здесь только модель: разбор, проверка и запись в JSON. Общие части (блок, связь, проверка
цепочек) — в ``tksim.algorithm``. Файл с вариантами компаний — в ``tksim.web.algorithm``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, cast

from tksim.algorithm import (
    AlgorithmError,
    BlockType,
    Node,
    Number,
    ParamSpec,
    ParamValue,
    Scheme,
    _number,
    _parse_edges,
    _parse_nodes,
    _value,
    _walk,
    reachable,
    register_blocks,
)

# 1 — первая схема экспедитора. Новый шаг решения — блок в ``BLOCK_LIST`` и узлы в
# ``default_document()``, VERSION + 1 и дополнение сохранённых файлов в ``upgrade_document()``.
# 2 — после «Груз ещё предлагается?» в цепочке вопроса ТК стоит «Запомнить ставку ТК»: ТК может
#     назвать в вопросе свою ставку, и она становится её встречной в этих переговорах.
#     Файл версии 1 получает блок при чтении.
# 3 — четыре числа схемы: запас до конца дня (только новые диалоги этого экспедитора),
#     сколько разных ТК должны отказать «низкая ставка», сколько ТК спросить в первом опросе
#     и чем сравнивать готовых. Блоки те же. Файл версии 1–2 без этих чисел получает
#     встроенные значения: 0, 1, 0 и «ранняя подача» — прежнее поведение.
VERSION = 3

# Чем сравнивать несколько ТК, ответивших «Готов». Остальные два признака — запасные, в прежнем порядке.
READY_ORDERS = (
    ("eta", "ранняя подача"),
    ("rating", "высокий рейтинг"),
    ("rate", "низкая ставка"),
)
READY_ORDER_DEFAULT = "eta"

CARGO = "cargo"
ROUND = "round"
STEP = "step"
CONFIRM = "confirm"
ASKED = "asked"
STAGE_RU = {
    CARGO: "в цепочке нового груза",
    ROUND: "в цепочке раунда",
    STEP: "в шаге переговоров",
    CONFIRM: "после подтверждения ТК",
    ASKED: "после вопроса ТК",
}

# Подписи групп блоков в редакторе: (один блок, раздел палитры).
GROUPS = {
    "check": ("проверка", "Проверки"),
    "wait": ("ожидание", "Ожидание"),
    "answer": ("сообщение ТК", "Сообщения ТК"),
    "action": ("действие", "Действия"),
    "entry": ("вход", "Входы"),
}

# То же число, что ``tksim.agents.rules.CARRIER_ASK_OVER_PCT``: оттуда импорт замкнул бы сценарий на агентов.
ASK_OVER_PCT = 10.0

PARAM_SPECS: tuple[ParamSpec, ...] = (
    ParamSpec(
        "reply_reserve_min",
        "Запас до конца дня",
        "integer",
        0,
        unit="мин",
        group="Новые диалоги",
        hint="За сколько минут до конца рабочего дня этот экспедитор перестаёт открывать новые диалоги. "
        "Уже открытый диалог идёт до системной тишины и конца дня. 0 — только общая тишина системы, "
        "как раньше. Общую тишину для остальных компаний это число не меняет.",
        name="запас до конца дня",
    ),
    ParamSpec(
        "low_rate_carriers",
        "Порог отказов «низкая ставка»",
        "integer",
        1,
        unit="шт.",
        group="Маржа",
        hint="Сколько разных ТК в раунде должны отказать из-за низкой ставки, прежде чем снижать маржу. "
        "Это число компаний, не рубли. 1 — достаточно одного такого отказа, как раньше.",
        minimum=1,
        name="порог отказов «низкая ставка»",
    ),
    ParamSpec(
        "first_ask_limit",
        "ТК в первом опросе",
        "integer",
        0,
        unit="шт.",
        group="Опрос",
        hint="Сколько ТК сразу получают первый запрос. В запросе экспедитор называет свою ставку "
        "и в этом диалоге её больше не повторяет. Длина очереди в следующих раундах — по-прежнему "
        "«ТК в очереди раунда» в настройках компании. 0 — первый опрос берёт ту же длину, что очередь.",
        name="ТК в первом опросе",
    ),
    ParamSpec(
        "ready_order",
        "Порядок готовых ТК",
        "choice",
        READY_ORDER_DEFAULT,
        group="Сделка",
        hint="Когда несколько ТК ответили «Готов», по чему выбирать первой. Остальные два признака "
        "ломают равенство в прежнем порядке: ранняя подача, высокий рейтинг, низкая ставка. "
        "Встроенный порядок — ранняя подача.",
        choices=READY_ORDERS,
        minimum=None,
    ),
)
_PARAM_SPEC = {spec.key: spec for spec in PARAM_SPECS}

# Поля настроек компании, из которых блок берёт пустое число.
INHERITED = (
    "margin_pct",
    "margin_lift_max_pct",
    "margin_cut_points",
    "margin_cut_after_min",
    "next_round_hours",
    "forwarder_collect_min",
    "forwarder_deal_wait_min",
)

_YES_NO = (("yes", "да"), ("no", "нет"))
_NEXT = (("next", "далее"),)

_COLLECT = ParamSpec(
    "collect",
    "Ждать ответ ТК",
    "integer",
    None,
    unit="мин",
    hint="Окно сбора ответов: пока оно открыто, экспедитор не снимает опрос без ответа и не идёт дальше.",
    inherit="forwarder_collect_min",
    name="окно сбора",
)

BLOCK_LIST: tuple[BlockType, ...] = (
    # --- Новый груз ---
    BlockType(
        "fw_cargo",
        "У экспедитора новый груз",
        "entry",
        "Вход: груз экспедитора или общий лот виден, цена у него есть, сделки и переговоров по нему ещё нет.",
        ports=_NEXT,
        stages=(CARGO,),
        opens=CARGO,
    ),
    BlockType(
        "fw_start_margin",
        "Назначить стартовую маржу",
        "action",
        "Маржа, с которой экспедитор начинает торг: желаемая маржа компании. Если разброс ставок ATI на "
        "направлении больше среднего, она поднимается на случайную долю надбавки. Ниже пола маржи не опускается.",
        ports=_NEXT,
        stages=(CARGO,),
        params=(
            ParamSpec(
                "desired",
                "Желаемая маржа",
                "number",
                None,
                unit="%",
                inherit="margin_pct",
                name="желаемая маржа",
            ),
            ParamSpec(
                "lift",
                "Надбавка за разброс, до",
                "number",
                None,
                unit="п.",
                hint="На направлении с разбросом ставок выше среднего старт поднимается на 0…столько пунктов.",
                inherit="margin_lift_max_pct",
                name="надбавка за разброс",
            ),
        ),
    ),
    BlockType(
        "fw_begin_round",
        "Начать раунд",
        "action",
        "Экспедитор начинает новый раунд опроса: решение идёт от входа «Экспедитор начинает раунд». "
        "Пауза до раунда, если она была, снята.",
        stages=(CARGO, STEP),
    ),
    # --- Раунд ---
    BlockType(
        "fw_round",
        "Экспедитор начинает раунд",
        "entry",
        "Вход: сюда решение приходит из блока «Начать раунд» — по новому грузу и когда вышла пауза "
        "до нового раунда.",
        ports=_NEXT,
        stages=(ROUND,),
        opens=ROUND,
    ),
    BlockType(
        "fw_dialogs_open",
        "Диалоги ещё открыты?",
        "check",
        "«Да», пока до конца рабочего дня больше минут, чем тишина системы и запас схемы этого "
        "экспедитора. Запас 0 — только общая тишина. «Нет» — новый диалог сегодня уже не открыть. "
        "Уже открытый диалог и чужие компании запас не трогает.",
        ports=_YES_NO,
        stages=(ROUND, STEP),
    ),
    BlockType(
        "fw_postpone",
        "Отложить до утра",
        "action",
        "Раунд переносится на начало следующего рабочего дня. Живые предложения не снимаются: их закроет "
        "конец дня.",
        stages=(ROUND, STEP),
    ),
    BlockType(
        "fw_reset_round",
        "Закрыть прошлый раунд",
        "action",
        "Экспедитор снимает запросы прошлого раунда, на которые ТК не ответила отказом: опросы без ответа, "
        "ответы «Готов», предложения сделки и запросы цены. Снятое предложение сделки — отмена для рейтинга. "
        "Диалоги с отказом и снятые закрываются. Очередь и встречные раунда обнуляются, номер раунда растёт. "
        "Ставки, которые ТК уже назвали, экспедитор помнит.",
        ports=_NEXT,
        stages=(ROUND,),
    ),
    BlockType(
        "fw_has_targets",
        "Есть подходящие ТК?",
        "check",
        "Экспедитор отбирает ТК раунда: по рейтингу, по кругу, не больше «ТК в раунде» и свободных диалогов. "
        "В раунд не попадает ТК, которая отказала «не успеть к погрузке», и ТК, чья названная ставка выше "
        "потолка экспедитора (цена груза минус пол маржи). «Нет» — писать некому.",
        ports=_YES_NO,
        stages=(ROUND,),
    ),
    BlockType(
        "fw_price_asked",
        "Ставки у ТК уже запрашивали?",
        "check",
        "«Нет» — это первый раунд по грузу: экспедитор ещё не спрашивал у ТК цену.",
        ports=_YES_NO,
        stages=(ROUND,),
    ),
    BlockType(
        "fw_ask_prices",
        "Запросить ставки у ТК",
        "answer",
        "Первый раунд: отобранным ТК сразу уходит описание груза, ставка экспедитора и вопрос "
        "«какая ставка на перевозку?». Ставка — цена груза × (1 − маржа переговоров): её уже "
        "назначил блок «Назначить стартовую маржу», с надбавкой за разброс. В этом диалоге "
        "экспедитор эту сумму больше не повторяет. Сколько ТК — число схемы «ТК в первом опросе»; "
        "0 — столько же, сколько в очереди следующих раундов. Груз переходит в «поиск».",
        stages=(ROUND,),
        params=(_COLLECT,),
    ),
    BlockType(
        "fw_poll_queue",
        "Опросить ТК по очереди",
        "answer",
        "Отобранные ТК встают в очередь, первой уходит ставка раунда: цена груза × (1 − маржа), но не выше "
        "самой дешёвой приемлемой встречной. ТК, которая уже называла приемлемую ставку, получает ровно её. "
        "Если предыдущее сообщение диалога уже назвало эту сумму ответом «в силе» на поиск продолжения "
        "или обратный груз, этой ТК ставка не уходит: сделку предлагает она. Ответ на опрос ставки для круга "
        "такую ставку не отменяет. Живой опрос со ставкой один: следующая ТК получит ставку после отказа, "
        "таймаута или снятия. Груз переходит в «поиск».",
        stages=(ROUND,),
        params=(_COLLECT,),
    ),
    BlockType(
        "fw_plan_round",
        "Назначить новый раунд",
        "action",
        "Экспедитор ставит паузу: новый раунд начнётся через столько рабочих часов. Маржа прежняя.",
        stages=(ROUND, STEP),
        params=(
            ParamSpec(
                "hours",
                "Новый раунд через",
                "integer",
                None,
                unit="ч",
                inherit="next_round_hours",
                name="новый раунд через",
            ),
        ),
    ),
    # --- Шаг переговоров ---
    BlockType(
        "fw_step",
        "Шаг переговоров по грузу",
        "entry",
        "Вход: на каждом шаге прогона, пока груз свободен и переговоры по нему ведёт этот экспедитор. "
        "Ответы ТК читаются с состояния предложений.",
        ports=_NEXT,
        stages=(STEP,),
        opens=STEP,
    ),
    BlockType(
        "fw_paused",
        "Стоит пауза до нового раунда?",
        "check",
        "«Да», если экспедитор назначил время нового раунда: после снижения маржи, пустого раунда "
        "или переноса на утро.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_pause_over",
        "Пауза вышла?",
        "check",
        "«Да», если время нового раунда наступило.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_resume",
        "Снять паузу",
        "action",
        "Ответ на ставку ТК ушёл раньше нового раунда: пауза снята, назначенное снижение маржи отменено.",
        ports=_NEXT,
        stages=(STEP,),
    ),
    BlockType(
        "fw_cut_due",
        "Назначено снижение маржи?",
        "check",
        "«Да», если пауза ставилась блоком «Назначить снижение маржи».",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_reduce_margin",
        "Снизить маржу",
        "action",
        "Маржа экспедитора по этому грузу падает на шаг, но не ниже пола маржи компании. "
        "Ставка следующего раунда вырастет.",
        ports=_NEXT,
        stages=(STEP,),
        params=(
            ParamSpec(
                "step",
                "Шаг снижения",
                "number",
                None,
                unit="п.",
                inherit="margin_cut_points",
                name="шаг снижения маржи",
            ),
        ),
    ),
    BlockType(
        "fw_has_offers",
        "В раунде есть запросы или очередь?",
        "check",
        "«Да», если хотя бы одна ТК получила запрос в этом раунде или ждёт в очереди. «Нет» — раунд пуст.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_deal_pending",
        "Предложение сделки ждёт ответа?",
        "check",
        "«Да», если экспедитор предложил сделку, а ТК ещё не подтвердила перевозку и не отказала. "
        "Пока так, новые опросы и ответы на ставки ТК не идут.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_deal_wait_over",
        "Срок ответа на сделку вышел?",
        "check",
        "«Да», если ТК молчит дольше срока, названного в блоке «Предложить сделку». Первое предложение "
        "не отзывается.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_collecting",
        "Окно сбора ответов открыто?",
        "check",
        "«Да», если есть запрос, на который ТК ещё не ответила, и окно сбора не вышло. Длину окна задаёт "
        "блок, который отправил запрос.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_drop_silent",
        "Снять опросы без ответа",
        "action",
        "Окно сбора вышло: опросы со ставкой, на которые ТК не ответила, снимаются, диалоги закрываются. "
        "Рейтинг ТК за это не падает. Таких опросов нет — блок проходится без действия.",
        ports=_NEXT,
        stages=(STEP,),
    ),
    BlockType(
        "fw_next_queue",
        "Следующей ТК ушла ставка?",
        "check",
        "Если живого опроса нет и диалоги ещё открыты, экспедитор берёт следующую ТК из очереди раунда и "
        "шлёт ей ставку. Ставка не уходит, если предыдущее сообщение уже назвало ту же сумму ответом "
        "«в силе» на поиск продолжения или обратный груз. «Да» — ставка ушла. «Нет» — очередь пуста, "
        "опрос ещё жив, число уже названо таким ответом или день кончается.",
        ports=_YES_NO,
        stages=(STEP,),
        params=(_COLLECT,),
    ),
    BlockType(
        "fw_answer_counter",
        "Ушёл ответ на ставку ТК?",
        "check",
        "Экспедитор отвечает ТК, которые назвали свою ставку: в ответе на запрос цены или встречной «Готов от». "
        "Ставка не выше потолка (цена груза минус пол маржи) принимается ровно ею. Ставка выше потолка — "
        "экспедитор один раз называет потолок. Ставка выше ставки экспедитора больше чем на процент блока — "
        "диалог закрывается без ответа; если цена груза дорастёт, ТК получит ровно свою ставку. Ответы идут "
        "отдельным раундом, по одной ТК. Повтор с тем же числом не уходит, только если предыдущее "
        "сообщение диалога — ответ «в силе» на поиск продолжения или обратный груз: сделку предлагает ТК. "
        "Так и когда раунд уже снял предложение этой ТК. Ответ на опрос ставки для круга повтор не отменяет. "
        "«Да» — ответ ушёл. «Нет» — отвечать некому, ставка уже названа таким ответом или живой опрос ещё идёт.",
        ports=_YES_NO,
        stages=(STEP,),
        params=(
            ParamSpec(
                "over",
                "Закрыть диалог, если ставка ТК выше на",
                "number",
                ASK_OVER_PCT,
                unit="%",
                hint="Сравнение со ставкой, которую экспедитор уже назвал в диалоге, иначе с потолком.",
                name="разрыв ставки ТК",
            ),
            _COLLECT,
        ),
    ),
    BlockType(
        "fw_has_ready",
        "Есть ТК с ответом «Готов»?",
        "check",
        "«Да», если хотя бы одна ТК раунда ответила «Готов» и сделку ей ещё не предлагали.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_propose_deal",
        "Предложить сделку",
        "answer",
        "Экспедитор предлагает сделку лучшей готовой ТК. Чем сравнивать первой — число схемы "
        "«Порядок готовых ТК»: ранняя подача, высокий рейтинг или низкая ставка. Остальные два "
        "признака ломают равенство. Сумму, которую экспедитор уже назвал в этом диалоге, текст "
        "сделки не повторяет. Машина ещё не бронируется: ждём «Подтверждаю перевозку». "
        "Срок ответа — число блока.",
        stages=(STEP,),
        params=(
            ParamSpec(
                "wait",
                "Ждать ответ не дольше",
                "integer",
                None,
                unit="мин",
                hint="После срока сделка предлагается следующей готовой ТК.",
                inherit="forwarder_deal_wait_min",
                name="ожидание ответа на сделку",
            ),
        ),
    ),
    BlockType(
        "fw_queue_left",
        "В очереди раунда ещё есть ТК?",
        "check",
        "«Да», если не все ТК раунда получили ставку.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_low_declined",
        "Отказ «низкая ставка» и маржа выше пола?",
        "check",
        "«Да», если в раунде из-за низкой ставки отказало не меньше разных ТК, чем порог схемы, "
        "а маржу экспедитора ещё есть куда снижать. Порог 1 — достаточно одного отказа.",
        ports=_YES_NO,
        stages=(STEP,),
    ),
    BlockType(
        "fw_plan_cut",
        "Назначить снижение маржи",
        "action",
        "Экспедитор ставит паузу: через столько рабочих минут маржа снизится и начнётся новый раунд. "
        "Если раньше станет приемлемой ставка ТК, ответ уйдёт сразу и пауза снимется.",
        stages=(STEP,),
        params=(
            ParamSpec(
                "after",
                "Снизить маржу через",
                "integer",
                None,
                unit="мин",
                inherit="margin_cut_after_min",
                name="пауза до снижения маржи",
            ),
        ),
    ),
    BlockType(
        "fw_wait_step",
        "Ждать",
        "wait",
        "Экспедитор больше ничего не делает до следующего шага прогона или до ответа ТК.",
        stages=(STEP, CONFIRM),
    ),
    # --- ТК подтвердила перевозку ---
    BlockType(
        "fw_confirm",
        "ТК подтвердила перевозку",
        "entry",
        "Вход: в ответ на предложение сделки ТК написала «Подтверждаю перевозку». Подтверждения "
        "разбираются в порядке прихода.",
        ports=_NEXT,
        stages=(CONFIRM,),
        opens=CONFIRM,
    ),
    BlockType(
        "fw_booked",
        "Рейс по этой сделке уже забронирован?",
        "check",
        "«Да», если машина по этому предложению уже забронирована: ТК закрыла круг и оба рейса "
        "назначены до разбора подтверждения.",
        ports=_YES_NO,
        stages=(CONFIRM,),
    ),
    BlockType(
        "fw_cargo_open",
        "Груз ещё свободен?",
        "check",
        "«Да», если груз в состоянии «новый» или «поиск» и сделки по нему нет. «Нет» — груз уже ушёл "
        "другой ТК или снят.",
        ports=_YES_NO,
        stages=(CONFIRM,),
    ),
    BlockType(
        "fw_book_truck",
        "Машина забронирована?",
        "check",
        "Экспедитор бронирует машину, которую назвала ТК, и заключает сделку. «Да» — бронь есть. "
        "«Нет» — машина занята, не успевает или ставка больше не проходит: отказ публикует ТК, "
        "экспедитор идёт к следующей готовой.",
        ports=_YES_NO,
        stages=(CONFIRM,),
    ),
    BlockType(
        "fw_scheduled",
        "Сообщить «Рейс назначен»",
        "answer",
        "Экспедитор пишет ТК «Рейс назначен» с номером сделки, диалог закрывается, остальные запросы "
        "по этому грузу снимаются. Сделки по этому предложению нет — запрос снимается.",
        stages=(CONFIRM,),
    ),
    BlockType(
        "fw_release",
        "Снять запрос",
        "answer",
        "Экспедитор пишет ТК «Снимаю». Снятое предложение сделки — отмена для рейтинга.",
        stages=(CONFIRM,),
    ),
    # --- ТК спросила «груз ещё в силе?» ---
    BlockType(
        "fw_asked",
        "ТК спросила «груз ещё в силе?»",
        "entry",
        "Вход: ТК сама написала экспедитору «Груз ещё в силе? Какая ставка?» — ради круга или "
        "обратного груза — либо «Готов везти груз … за X ₽.» — в поиске продолжения "
        "для машины без следующего рейса.",
        ports=_NEXT,
        stages=(ASKED,),
        opens=ASKED,
    ),
    BlockType(
        "fw_still_offered",
        "Груз ещё предлагается?",
        "check",
        "«Да», если запрос этот экспедитор отправлял сам, рейс по нему ещё не назначен, груз свободен "
        "и сделки по нему нет.",
        ports=_YES_NO,
        stages=(ASKED,),
    ),
    BlockType(
        "fw_note_rate",
        "Запомнить ставку ТК",
        "action",
        "ТК может назвать в вопросе свою ставку: «Готов везти груз … за X ₽.» — так она "
        "ищет продолжение для машины без следующего рейса. Экспедитор запоминает X как последнюю ставку "
        "этой ТК в переговорах по грузу, вместо названной раньше. Дальше она работает как любая встречная: "
        "не выше потолка — экспедитор называет в ответе ровно её. Это ответ на поиск продолжения, "
        "и ТК сама предлагает сделку: отдельный опрос с тем же числом не уходит. На опрос ставки "
        "для круга опрос уходит — тот ответ сделку не открывает. Выше потолка повторного «в силе» "
        "с уже названной ставкой нет: «Готов везти» — не новый вопрос. Ставка ждёт роста цены "
        "груза, а ТК в раунд со ставкой не входит. Когда потолок дорастёт, ставка уйдёт обычным "
        "опросом: в диалоге её ещё не было. Ставки в вопросе нет или "
        "переговоров по грузу экспедитор не ведёт — блок ничего не меняет.",
        ports=_NEXT,
        stages=(ASKED,),
    ),
    BlockType(
        "fw_rate_in_play",
        "Ставка сейчас в торге?",
        "check",
        "«Да», если по этому запросу ТК ещё отвечает на ставку экспедитора или уже ответила «Готов»: "
        "ставка в торге, и ответ её повторит. «Нет» — был только запрос цены, отказ или запрос снят.",
        ports=_YES_NO,
        stages=(ASKED,),
    ),
    BlockType(
        "fw_name_rate",
        "Есть ставка на этот момент?",
        "check",
        "Экспедитор считает ставку для этой ТК по нынешней цене груза: приемлемая ставка самой ТК — "
        "ровно она, иначе ставка раунда. «Да» — ставка есть: она записывается за запросом, снятый запрос "
        "снова в силе для ТК. «Нет» — экспедитор не ведёт переговоры по грузу или у груза нет цены.",
        ports=_YES_NO,
        stages=(ASKED,),
    ),
    BlockType(
        "fw_was_released",
        "Запрос был снят?",
        "check",
        "«Да», если экспедитор уже снял этот запрос: новым раундом или по таймауту окна сбора.",
        ports=_YES_NO,
        stages=(ASKED,),
    ),
    BlockType(
        "fw_reply_valid",
        "Ответить «в силе»",
        "answer",
        "«Да, груз в силе, ставка …». Сумма, которую экспедитор уже назвал в этом диалоге, "
        "в ответе не повторяется: «Да, груз в силе.» Ставки по запросу ещё нет — «ставка ещё не названа». "
        "Груз уже не предлагается или запрос снят — ответ «уже не предлагаю». "
        "«Готов везти за X» с той же ставкой, которую уже назвал ответ на поиск продолжения "
        "или обратный груз, сообщение не повторяет: нового вопроса не было. Опрос ставки для круга "
        "этот запрет не включает.",
        stages=(ASKED,),
    ),
    BlockType(
        "fw_reply_gone",
        "Ответить «уже не предлагаю»",
        "answer",
        "«Нет, груз уже не предлагаю»: груз забран, снят или переговоров по нему нет.",
        stages=(ASKED,),
    ),
)
BLOCKS: dict[str, BlockType] = {block.key: block for block in BLOCK_LIST}
register_blocks(BLOCKS)
ENTRY_TYPES = tuple(block.key for block in BLOCK_LIST if block.opens is not None)
# Вход, без которого схема не сохраняется. Остальные при отсутствии идут по встроенной цепочке.
REQUIRED_ENTRY = "fw_step"


@dataclass(frozen=True, slots=True)
class ForwarderParams:
    """Числа экспедитора, общие для всех его решений. Значения по умолчанию — прежнее поведение."""

    reply_reserve_min: int = 0
    low_rate_carriers: int = 1
    first_ask_limit: int = 0
    ready_order: str = READY_ORDER_DEFAULT

    def to_dict(self) -> dict[str, int | str]:
        return {spec.key: getattr(self, spec.key) for spec in PARAM_SPECS}


@dataclass(frozen=True, slots=True)
class ForwarderAlgorithm(Scheme):
    """Схема экспедитора: блоки, связи и четыре общих числа."""

    params: ForwarderParams = field(default_factory=ForwarderParams)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": VERSION,
            "params": self.params.to_dict(),
            "nodes": [node.to_dict() for node in self.nodes],
            "edges": [edge.to_dict() for edge in self.edges],
        }


def parse_algorithm(payload: Any) -> ForwarderAlgorithm:
    """Разобрать и проверить схему экспедитора. Ошибка — ``AlgorithmError`` с понятным текстом."""
    if not isinstance(payload, dict):
        raise AlgorithmError("Ожидается объект JSON")
    data = cast(dict[str, Any], payload)
    unknown = sorted(set(data) - {"version", "params", "nodes", "edges"})
    if unknown:
        raise AlgorithmError(f"Неизвестное поле: {unknown[0]}")
    params = _parse_params(data.get("params", {}))
    nodes = _parse_nodes(data.get("nodes"), BLOCKS)
    edges = _parse_edges(data.get("edges", []), {node.node_id: node for node in nodes})
    algorithm = ForwarderAlgorithm(params=params, nodes=nodes, edges=edges)
    _check_flow(algorithm)
    return algorithm


def _parse_params(raw: Any) -> ForwarderParams:
    if not isinstance(raw, dict):
        raise AlgorithmError("Параметры экспедитора: ожидается объект")
    data = cast(dict[str, Any], raw)
    unknown = sorted(set(data) - set(_PARAM_SPEC))
    if unknown:
        raise AlgorithmError(f"Параметры экспедитора: неизвестное поле «{unknown[0]}»")
    values: dict[str, Any] = {}
    for spec in PARAM_SPECS:
        if spec.key not in data:
            continue
        value = _value(data[spec.key], spec, where="Параметры экспедитора")
        if value is None:
            raise AlgorithmError(f"Параметры экспедитора: «{spec.label}» — нужно значение")
        values[spec.key] = value
    return ForwarderParams(**values)


def _check_flow(algorithm: ForwarderAlgorithm) -> None:
    entries: dict[str, Node] = {}
    for node in algorithm.nodes:
        if node.block.opens is None:
            continue
        if node.type in entries:
            raise AlgorithmError(f"Вход «{node.block.title}» должен быть один")
        entries[node.type] = node
    if REQUIRED_ENTRY not in entries:
        raise AlgorithmError(f"В схеме нет входа «{BLOCKS[REQUIRED_ENTRY].title}»")
    for entry in entries.values():
        _walk(algorithm, entry, cast(str, entry.block.opens), STAGE_RU)


def upgrade_document(payload: Any) -> Any:
    """Схема из файла прежней версии получает блоки, которых в ней ещё не было.

    Версия 1 — после каждого «Груз ещё предлагается?» по выходу «да» встаёт «Запомнить ставку ТК»,
    за ним — прежнее продолжение. Версии 1–2 — в числа схемы записываются запас до конца дня,
    порог отказов «низкая ставка», размер первого опроса и порядок готовых ТК, встроенные
    значения. Документ нынешней версии не меняется: если блока в нём нет, его убрали намеренно.
    """
    if not isinstance(payload, dict):
        return payload
    data = cast(dict[str, Any], payload)
    version = data.get("version", 1)
    nodes = data.get("nodes")
    edges = data.get("edges", [])
    if isinstance(version, bool) or not isinstance(version, int) or version >= VERSION:
        return payload
    if not isinstance(nodes, list) or not all(isinstance(item, dict) for item in nodes):
        return payload
    if not isinstance(edges, list) or not all(isinstance(item, dict) for item in edges):
        return payload
    all_nodes = [dict(item) for item in nodes]
    all_edges = [dict(item) for item in edges]
    if version < 2:
        _splice_note_rate(all_nodes, all_edges)
    params = _search_params(data.get("params"))
    return {**data, "version": VERSION, "params": params, "nodes": all_nodes, "edges": all_edges}


def _search_params(raw: Any) -> dict[str, Any]:
    """Файл версии 1–2: четыре числа схемы записываются явно, встроенными значениями."""
    params = dict(raw) if isinstance(raw, dict) else {}
    if "reply_reserve_min" not in params:
        params["reply_reserve_min"] = 0
    if "low_rate_carriers" not in params:
        params["low_rate_carriers"] = 1
    if "first_ask_limit" not in params:
        params["first_ask_limit"] = 0
    if "ready_order" not in params:
        params["ready_order"] = READY_ORDER_DEFAULT
    return params


def upgrade_notes(payload: Any) -> list[str]:
    """Что чтение файла прежней версии меняет в стратегии экспедитора.

    Встроенные значения четырёх чисел повторяют прежний ход, поэтому заметка только называет
    ручки. Файл нынешней версии ничего не меняет.
    """
    if not isinstance(payload, dict):
        return []
    version = payload.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version >= VERSION:
        return []
    raw = payload.get("params")
    params = raw if isinstance(raw, dict) else {}
    pieces: list[str] = []
    if "reply_reserve_min" not in params:
        pieces.append("«Запас до конца дня» 0 мин — только общая тишина системы")
    if "low_rate_carriers" not in params:
        pieces.append("«Порог отказов «низкая ставка»» 1 — достаточно одного отказа")
    if "first_ask_limit" not in params:
        pieces.append("«ТК в первом опросе» 0 — столько же, сколько в очереди дальше")
    if "ready_order" not in params:
        pieces.append("«Порядок готовых ТК» — ранняя подача, затем рейтинг и ставка")
    if not pieces:
        return []
    return [
        "Добавлены числа схемы экспедитора. Встроенные значения повторяют прежнее поведение: "
        + "; ".join(pieces)
        + "."
    ]


def _splice_note_rate(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> None:
    """За «да» у «Груз ещё предлагается?» — «Запомнить ставку ТК», дальше прежняя связь."""
    kinds = {str(item.get("id")): item.get("type") for item in nodes}
    taken = set(kinds)
    spots = {(item.get("x"), item.get("y")) for item in nodes}
    for check in [item for item in nodes if item.get("type") == "fw_still_offered"]:
        for edge in edges:
            if edge.get("from") != check.get("id") or edge.get("port") != "yes":
                continue
            target = str(edge.get("to"))
            if kinds.get(target) == "fw_note_rate":
                continue
            node_id = f"{str(check.get('id'))[:30]}_note"
            index = 2
            while node_id in taken:
                node_id = f"{str(check.get('id'))[:30]}_note{index}"
                index += 1
            taken.add(node_id)
            x = float(check.get("x") or 0) - 280
            y = float(check.get("y") or 0) + 120
            while (x, y) in spots:
                x -= 280
            spots.add((x, y))
            nodes.append({"id": node_id, "type": "fw_note_rate", "x": x, "y": y})
            kinds[node_id] = "fw_note_rate"
            edges.append({"from": node_id, "port": "next", "to": target})
            edge["to"] = node_id


def _node(node_id: str, block: str, x: int, y: int, *, flip: bool = False, **params: ParamValue) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": node_id, "type": block, "x": x, "y": y}
    if flip:
        payload["flip"] = True
    if params:
        payload["params"] = params
    return payload


def default_document() -> dict[str, Any]:
    """Встроенная схема: тот же порядок шагов, что раньше был зашит в агенте экспедитора.

    Слева — новый груз и раунд, в середине — шаг переговоров, справа от него — пауза до
    нового раунда, под ней — подтверждение ТК и её вопрос «груз ещё в силе?».
    """
    side = 320
    step, step_b, step_c, step_d = 700, 980, 1260, 1540
    pause, pause_b, pause_c, pause_d = 1820, 2100, 2380, 2660
    # Ходы ТК стоят под паузой: схема остаётся в ширину шага переговоров и паузы.
    answers = 760
    confirm, asked = pause, pause_c
    nodes = [
        # У экспедитора новый груз.
        _node("cargo", "fw_cargo", 40, 40),
        _node("cargo_margin", "fw_start_margin", 40, 160),
        _node("cargo_round", "fw_begin_round", 40, 280),
        # Экспедитор начинает раунд.
        _node("round", "fw_round", 40, 480),
        _node("round_open", "fw_dialogs_open", 40, 600),
        _node("round_night", "fw_postpone", side, 600),
        _node("round_reset", "fw_reset_round", 40, 720),
        _node("round_targets", "fw_has_targets", 40, 840),
        _node("round_empty", "fw_plan_round", side, 840),
        # Первый раунд — запрос цены у всех ТК, дальше — своя ставка по очереди.
        _node("round_asked", "fw_price_asked", 40, 960),
        _node("round_ask", "fw_ask_prices", side, 960),
        _node("round_poll", "fw_poll_queue", 40, 1080),
        # Шаг переговоров по грузу.
        _node("step", "fw_step", step, 40),
        _node("step_paused", "fw_paused", step, 160, flip=True),
        _node("step_live", "fw_has_offers", step, 280),
        _node("step_idle", "fw_wait_step", step_b, 280),
        # Предложение сделки ждёт ответа: новые опросы не идут; срок вышел — следующей готовой ТК.
        _node("step_deal", "fw_deal_pending", step, 400, flip=True),
        _node("deal_over", "fw_deal_wait_over", step_b, 400, flip=True),
        _node("deal_wait", "fw_wait_step", step_b, 520),
        _node("deal_ready", "fw_has_ready", step_c, 400),
        _node("deal_none", "fw_wait_step", step_d, 400),
        _node("deal_next", "fw_propose_deal", step_c, 520),
        _node("step_collect", "fw_collecting", step, 640, flip=True),
        _node("collect_wait", "fw_wait_step", step_b, 640),
        _node("step_drop", "fw_drop_silent", step, 760),
        # Сначала оставшиеся ТК раунда той же ставкой, потом ответы на ставки ТК отдельным раундом.
        _node("step_next", "fw_next_queue", step, 880, flip=True),
        _node("next_wait", "fw_wait_step", step_b, 880),
        _node("step_counter", "fw_answer_counter", step, 1000, flip=True),
        _node("counter_wait", "fw_wait_step", step_b, 1000),
        _node("step_ready", "fw_has_ready", step, 1120, flip=True),
        _node("step_propose", "fw_propose_deal", step_b, 1120),
        _node("step_queue", "fw_queue_left", step, 1240, flip=True),
        _node("queue_wait", "fw_wait_step", step_b, 1240),
        # Раунд исчерпан: после отказа «низкая ставка» — снижение маржи, иначе новый раунд позже.
        _node("step_low", "fw_low_declined", step, 1360),
        _node("step_later", "fw_plan_round", step_b, 1360),
        _node("step_cut", "fw_plan_cut", step, 1480),
        # Пауза до нового раунда.
        _node("pause_over", "fw_pause_over", pause, 160, flip=True),
        # Пауза ещё идёт: встречная ТК, ставшая приемлемой с ростом цены груза, уходит сразу.
        _node("pause_counter", "fw_answer_counter", pause, 280),
        _node("pause_wait", "fw_wait_step", pause_b, 280),
        _node("pause_resume", "fw_resume", pause, 400),
        _node("pause_resumed", "fw_wait_step", pause, 520),
        # Пауза вышла: в конце дня раунд не начинается, иначе — снижение маржи и новый раунд.
        _node("pause_open", "fw_dialogs_open", pause_c, 160),
        _node("pause_night", "fw_postpone", pause_d, 160),
        _node("pause_cut", "fw_cut_due", pause_c, 280, flip=True),
        _node("pause_reduce", "fw_reduce_margin", pause_d, 280),
        _node("pause_round", "fw_begin_round", pause_c, 400),
        # ТК подтвердила перевозку.
        _node("confirm", "fw_confirm", confirm, answers),
        _node("confirm_booked", "fw_booked", confirm, answers + 120, flip=True),
        _node("confirm_known", "fw_scheduled", confirm + 280, answers + 120),
        _node("confirm_open", "fw_cargo_open", confirm, answers + 240),
        _node("confirm_gone", "fw_release", confirm + 280, answers + 240),
        _node("confirm_book", "fw_book_truck", confirm, answers + 360),
        _node("confirm_miss", "fw_wait_step", confirm + 280, answers + 360),
        _node("confirm_done", "fw_scheduled", confirm, answers + 480),
        # ТК спросила «груз ещё в силе?».
        _node("asked", "fw_asked", asked, answers),
        _node("asked_offered", "fw_still_offered", asked, answers + 120),
        _node("asked_gone", "fw_reply_gone", asked + 280, answers + 120),
        # ТК назвала в вопросе свою ставку — она становится её встречной в этих переговорах.
        _node("asked_note", "fw_note_rate", asked, answers + 240),
        _node("asked_play", "fw_rate_in_play", asked, answers + 360, flip=True),
        _node("asked_repeat", "fw_reply_valid", asked + 280, answers + 360),
        _node("asked_rate", "fw_name_rate", asked, answers + 480, flip=True),
        _node("asked_named", "fw_reply_valid", asked + 280, answers + 480),
        _node("asked_stale", "fw_was_released", asked, answers + 600, flip=True),
        _node("asked_stale_gone", "fw_reply_gone", asked + 280, answers + 600),
        _node("asked_valid", "fw_reply_valid", asked, answers + 720),
    ]
    links = [
        ("cargo", "next", "cargo_margin"),
        ("cargo_margin", "next", "cargo_round"),
        ("round", "next", "round_open"),
        ("round_open", "yes", "round_reset"),
        ("round_open", "no", "round_night"),
        ("round_reset", "next", "round_targets"),
        ("round_targets", "yes", "round_asked"),
        ("round_targets", "no", "round_empty"),
        ("round_asked", "yes", "round_poll"),
        ("round_asked", "no", "round_ask"),
        ("step", "next", "step_paused"),
        ("step_paused", "yes", "pause_over"),
        ("step_paused", "no", "step_live"),
        ("step_live", "yes", "step_deal"),
        ("step_live", "no", "step_idle"),
        ("step_deal", "yes", "deal_over"),
        ("step_deal", "no", "step_collect"),
        ("deal_over", "yes", "deal_ready"),
        ("deal_over", "no", "deal_wait"),
        ("deal_ready", "yes", "deal_next"),
        ("deal_ready", "no", "deal_none"),
        ("step_collect", "yes", "collect_wait"),
        ("step_collect", "no", "step_drop"),
        ("step_drop", "next", "step_next"),
        ("step_next", "yes", "next_wait"),
        ("step_next", "no", "step_counter"),
        ("step_counter", "yes", "counter_wait"),
        ("step_counter", "no", "step_ready"),
        ("step_ready", "yes", "step_propose"),
        ("step_ready", "no", "step_queue"),
        ("step_queue", "yes", "queue_wait"),
        ("step_queue", "no", "step_low"),
        ("step_low", "yes", "step_cut"),
        ("step_low", "no", "step_later"),
        ("pause_over", "yes", "pause_open"),
        ("pause_over", "no", "pause_counter"),
        ("pause_counter", "yes", "pause_resume"),
        ("pause_counter", "no", "pause_wait"),
        ("pause_resume", "next", "pause_resumed"),
        ("pause_open", "yes", "pause_cut"),
        ("pause_open", "no", "pause_night"),
        ("pause_cut", "yes", "pause_reduce"),
        ("pause_cut", "no", "pause_round"),
        ("pause_reduce", "next", "pause_round"),
        ("confirm", "next", "confirm_booked"),
        ("confirm_booked", "yes", "confirm_known"),
        ("confirm_booked", "no", "confirm_open"),
        ("confirm_open", "yes", "confirm_book"),
        ("confirm_open", "no", "confirm_gone"),
        ("confirm_book", "yes", "confirm_done"),
        ("confirm_book", "no", "confirm_miss"),
        ("asked", "next", "asked_offered"),
        ("asked_offered", "yes", "asked_note"),
        ("asked_note", "next", "asked_play"),
        ("asked_offered", "no", "asked_gone"),
        ("asked_play", "yes", "asked_repeat"),
        ("asked_play", "no", "asked_rate"),
        ("asked_rate", "yes", "asked_named"),
        ("asked_rate", "no", "asked_stale"),
        ("asked_stale", "yes", "asked_stale_gone"),
        ("asked_stale", "no", "asked_valid"),
    ]
    return {
        "version": VERSION,
        "params": ForwarderParams().to_dict(),
        "nodes": nodes,
        "edges": [{"from": source, "port": port, "to": target} for source, port, target in links],
    }


DEFAULT_ALGORITHM = parse_algorithm(default_document())


def scheme_numbers(algorithm: ForwarderAlgorithm, inherited: Mapping[str, float]) -> tuple[Number, ...]:
    """Числа схемы: общие параметры, затем числа блоков, до которых доходит решение.

    Пустое число блока уже заменено настройкой компании. Пол маржи, очередь ТК и фиксированные
    расходы сюда не входят. Ключ числа блока — ``<id блока>__<параметр>``.
    """
    numbers: list[Number] = []
    for spec in PARAM_SPECS:
        if not spec.numeric:
            continue
        numbers.append(
            _number(spec.key, spec.name or spec.label, float(getattr(algorithm.params, spec.key)), spec, None)
        )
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
            if raw is None:
                if spec.inherit is None:
                    continue
                value = float(inherited[spec.inherit])
            else:
                value = float(cast(float, raw))
            numbers.append(
                _number(
                    f"{node.node_id}__{spec.key}",
                    f"«{node.label}»: {spec.name or spec.label}",
                    value,
                    spec,
                    node,
                )
            )
    return tuple(numbers)


def with_numbers(
    algorithm: ForwarderAlgorithm,
    values: Mapping[str, float],
    inherited: Mapping[str, float],
) -> ForwarderAlgorithm:
    """Та же схема с новыми числами блоков. Блоки и связи не меняются.

    Пустое число остаётся пустым, пока новое значение совпадает с настройкой компании:
    блок и дальше идёт за ней. Число вне границ — ``AlgorithmError``, схема не меняется.
    """
    known = {number.key: number for number in scheme_numbers(algorithm, inherited)}
    unknown = sorted(set(values) - set(known))
    if unknown:
        raise AlgorithmError(f"В схеме нет числа «{unknown[0]}»")
    params: dict[str, Any] = dict(algorithm.params.to_dict())
    nodes: dict[str, dict[str, ParamValue]] = {node.node_id: dict(node.params) for node in algorithm.nodes}
    for key, value in values.items():
        number = known[key]
        if number.node_id is None:
            spec = _PARAM_SPEC[key]
            params[key] = _value(value, spec, where="Параметры экспедитора")
            continue
        node = cast(Node, algorithm.node(number.node_id))
        spec = next(item for item in node.block.params if item.key == number.param)
        checked = _value(value, spec, where=f"Блок «{node.label}»")
        current = nodes[node.node_id][spec.key]
        if current is None and spec.inherit is not None and checked == inherited[spec.inherit]:
            continue
        nodes[node.node_id][spec.key] = checked
    changed = replace(
        algorithm,
        params=ForwarderParams(**params),
        nodes=tuple(replace(node, params=tuple(nodes[node.node_id].items())) for node in algorithm.nodes),
    )
    _check_flow(changed)
    return changed


def catalog() -> dict[str, Any]:
    """Палитра для редактора: типы блоков, их выходы и числа, подписи групп и стадий."""
    return {
        "blocks": [block.to_dict() for block in BLOCK_LIST],
        "params": [spec.to_dict() for spec in PARAM_SPECS],
        "stages": STAGE_RU,
        "tuning_keys": [],
        "groups": {key: {"one": one, "many": many} for key, (one, many) in GROUPS.items()},
        "required_entry": REQUIRED_ENTRY,
    }
