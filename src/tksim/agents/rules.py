"""Правила экспедитора и ТК без торга. Чистые функции, их проверяют тесты."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from tksim.money import rubles

# Мгновенное «Готов» — та же проверка, что порог машины, плюс эти пункты.
INSTANT_MARGIN_EXTRA = 5.0
# Общая маржа двух рейсов одной машины. Сравнение строгое: ровно 5 % пару не открывает.
ROUND_COMBINED_MARGIN_PCT = 5.0
# Дополнительное ограничение второго плеча: на сколько процентов прибыли без него оно обязано
# поднять прибыль круга. Встроенное значение 0: достаточно, чтобы второе плечо было не хуже
# альтернатив — его ставка с поправкой покрывает его себестоимость. Поправка — разница ценности
# городов за вычетом ожидания, а ценность города, где машина осталась бы без этого плеча, уже
# учитывает другой груз оттуда, ожидание в очереди и порожний выезд. Прежние 20 % зависели от
# порядка плеч: пара с прибылью 10 и 1 тыс. ₽ отвергалась, пара 1 и 10 тыс. ₽ — принималась.
SECOND_LEG_PROFIT_LIFT_PCT = 0.0
# Ставка ТК строго выше ставки экспедитора на столько процентов — диалог закрыть без своей цены.
# Ровно на границе (carrier == forwarder × 1.10) обычный ответ ещё разрешён.
CARRIER_ASK_OVER_PCT = 10.0


def offer_rate(price_rub: float, margin_pct: float) -> int:
    return rubles(price_rub * (1 - margin_pct / 100))


def carrier_ask_too_high(
    carrier_ask: float,
    forwarder_rate: float,
    *,
    over_pct: float = CARRIER_ASK_OVER_PCT,
) -> bool:
    """True, если ставка ТК строго больше forwarder_rate × (1 + over_pct/100)."""
    return carrier_ask > forwarder_rate * (1 + over_pct / 100)


def starting_margin_pct(
    *,
    desired: float,
    lift_max: float,
    spread: float | None,
    mean_spread: float | None,
    roll: float,
) -> float:
    """Если разброс направления больше среднего, старт поднимается на 0…lift_max процентных пунктов."""
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    if spread is not None and mean_spread is not None and spread > mean_spread:
        return desired + roll * lift_max
    return desired


def reduce_margin(margin_pct: float, points: float, floor: float) -> float:
    return max(floor, margin_pct - points)


def collection_minutes(roll: float, low: float, high: float) -> float:
    if not 0 <= roll <= 1:
        raise ValueError("roll must be inside [0, 1]")
    return low + roll * (high - low)


def deadline_seconds(sim_minutes: int, *, bus_mode: str, accel: int, real_floor_seconds: int) -> int:
    """Срок в секундах симуляции. Реальный минимум — только для сети Panda: на локальной шине
    доставка мгновенна, и срок не должен зависеть от скорости."""
    if bus_mode == "local":
        return sim_minutes * 60
    return max(sim_minutes * 60, real_floor_seconds * accel)


def cost_rub(average_rub: float, factor: float) -> int:
    return rubles(average_rub * factor)


def direction_margin(
    origin: str,
    dest: str,
    home: str,
    *,
    home_margin: float = 4.0,
    out_margin: float = 12.0,
    pass_margin: float = 10.0,
) -> float:
    """Направление относительно дома ТК: домой — параметр (по умолчанию 4), выезд из дома 12, плечо мимо дома 10.

    Выезд и плечо мимо дома — числа схемы компании (``tksim.algorithm.AlgoParams``).
    """
    if dest == home and origin != home:
        return home_margin
    if origin == home:
        return out_margin
    return pass_margin


def idle_relief(
    hours: float,
    *,
    per_three_hours: float = 1.0,
    step_hours: float = 3.0,
    cap: float = 8.0,
) -> float:
    """Пункты за каждые 3 часа простоя, не больше 8. ``per_three_hours`` по умолчанию 1.

    Шаг часов и потолок — числа схемы компании; по умолчанию прежние 3 и 8.
    """
    if hours < 0:
        hours = 0.0
    return min(cap, hours / step_hours * per_three_hours)


def chain_margin(away_trips: int, *, per_trip: float = 3.0, cap: float = 9.0) -> float:
    """Пункты за рейс не домой в хвосте цепочки, не больше 9. ``per_trip`` по умолчанию 3."""
    if away_trips < 0:
        raise ValueError("away trips must be >= 0")
    return min(cap, away_trips * per_trip)


def away_tail(destinations: Sequence[str], home: str) -> int:
    """Хвост привязок с конца, пока пункт выгрузки не дом. Рейс домой обрывает цепочку."""
    count = 0
    for dest in reversed(tuple(destinations)):
        if dest == home:
            break
        count += 1
    return count


def carrier_margin(
    *,
    direction: float,
    idle_hours: float,
    away_trips: int,
    idle_discount: float = 1.0,
    chain_surcharge: float = 3.0,
    idle_step_hours: float = 3.0,
    idle_cap: float = 8.0,
    chain_cap: float = 9.0,
    margin_min: float = 0.0,
    margin_max: float = 30.0,
) -> float:
    """Маржа в процентных пунктах поверх себестоимости, зажатая в [0, 30].

    Скидка простоя и надбавка цепочки — параметры компании. По умолчанию это прежние 1 и 3.
    Шаг простоя, потолки и границы зажима — числа схемы компании; по умолчанию прежние константы.
    Шаг уступки сюда не входит: его вычитают позже и не зажимают.
    """
    raw = (
        direction
        - idle_relief(idle_hours, per_three_hours=idle_discount, step_hours=idle_step_hours, cap=idle_cap)
        + chain_margin(away_trips, per_trip=chain_surcharge, cap=chain_cap)
    )
    return min(margin_max, max(margin_min, raw))


def passes_margin(rate: float, cost: float, margin: float) -> bool:
    # Граница на двоичной дроби иначе оказывается чуть выше ровного числа.
    return rate + 1e-6 >= cost * (1 + margin / 100)


def combined_margin_clears(
    rate_a: float,
    rate_b: float,
    cost_a: float,
    cost_b: float,
    *,
    threshold_pct: float = ROUND_COMBINED_MARGIN_PCT,
) -> bool:
    """Пара проходит, когда общая маржа строго больше порога от суммы себестоимостей.

    Общая маржа = (ставка₁ + ставка₂ − себестоимость₁ − себестоимость₂) / (себестоимость₁ + себестоимость₂).
    Порог по умолчанию 5 %. Ровно порог не проходит. Обычный порог каждого плеча здесь не проверяется.
    Убыточное обратное плечо эта функция не отсекает: это делает ``round_pair_allowed``.
    """
    total_cost = cost_a + cost_b
    if total_cost <= 0:
        return False
    return (rate_a + rate_b) * 100 > total_cost * (100 + threshold_pct)


def leg_covers_cost(rate: float, cost: float) -> bool:
    """Плечо не убыточно: ставка не ниже своей себестоимости."""
    return rate + 1e-6 >= cost


def second_leg_lifts_profit(
    first_rate: float,
    second_rate: float,
    first_cost: float,
    second_cost: float,
    *,
    lift_pct: float = SECOND_LEG_PROFIT_LIFT_PCT,
) -> bool:
    """Прибыль круга не меньше прибыли без второго плеча × (1 + lift_pct/100).

    Прибыль без плеча — ставка первого минус его себестоимость.
    Прибыль круга — обе ставки минус обе себестоимости.
    Ровно на границе плечо ещё берётся. Отрицательная прибыль без плеча
    опускает порог ещё ниже: его тогда держит покрытие себестоимости второго.

    При ``lift_pct`` = 0 (встроенное значение) это сравнение с альтернативами: круг со вторым
    плечом не хуже, чем без него, — ставка второго плеча с поправкой покрывает его
    себестоимость. Процент больше нуля — дополнительное ограничение сверх этого.
    """
    without = first_rate - first_cost
    together = without + (second_rate - second_cost)
    return together + 1e-6 >= without * (1 + lift_pct / 100)


def round_pair_allowed(
    outbound_rate: float,
    return_rate: float,
    outbound_cost: float,
    return_cost: float,
    *,
    threshold_pct: float = ROUND_COMBINED_MARGIN_PCT,
    lift_pct: float = SECOND_LEG_PROFIT_LIFT_PCT,
) -> bool:
    """Круг в порядке хода машины: исходящее плечо, затем обратное.

    Исходящее может быть ниже своей себестоимости. Обратное — нет: оно сравнивается
    с альтернативами — остаться в городе выгрузки первого плеча ждать другой груз или уехать
    порожняком. Ставки передаются с поправкой на ценность города и ожидание, поэтому
    «покрывает себестоимость» и значит «не хуже альтернатив».
    Общая маржа пары строго выше порога. Ровно порог не проходит.
    ``lift_pct`` больше нуля — дополнительное ограничение: прибыль круга не меньше прибыли
    без обратного плеча × (1 + lift_pct/100).
    Новая ставка ₽/км здесь не задаётся: ставки — цены плеч, себестоимость —
    гружёные ₽/км ТК × километры плюс порожний подгон плеча.
    """
    if not leg_covers_cost(return_rate, return_cost):
        return False
    if not second_leg_lifts_profit(
        outbound_rate, return_rate, outbound_cost, return_cost, lift_pct=lift_pct
    ):
        return False
    return combined_margin_clears(
        outbound_rate, return_rate, outbound_cost, return_cost, threshold_pct=threshold_pct
    )


def minimum_combined_rate(
    partner_rate: float,
    cost: float,
    partner_cost: float,
    *,
    threshold_pct: float = ROUND_COMBINED_MARGIN_PCT,
) -> int:
    """Наименьшая целая ставка, с которой пара уже строго выше порога."""
    if cost < 0 or partner_cost < 0:
        raise ValueError("cost must be >= 0")
    need = (cost + partner_cost) * (100 + threshold_pct) - partner_rate * 100
    if need < 0:
        return 0
    candidate = int(need // 100) + 1
    if not combined_margin_clears(candidate, partner_rate, cost, partner_cost, threshold_pct=threshold_pct):
        candidate += 1
    while candidate > 0 and combined_margin_clears(
        candidate - 1, partner_rate, cost, partner_cost, threshold_pct=threshold_pct
    ):
        candidate -= 1
    return candidate


def minimum_second_leg_rate(
    first_rate: float,
    second_cost: float,
    first_cost: float,
    *,
    threshold_pct: float = ROUND_COMBINED_MARGIN_PCT,
    lift_pct: float = SECOND_LEG_PROFIT_LIFT_PCT,
) -> int:
    """Наименьшая целая ставка второго плеча.

    Не ниже своей себестоимости, пара строго выше порога круга, и прибыль круга
    не меньше прибыли без этого плеча × (1 + lift_pct/100). В ноль такая ставка
    не встаёт, если первое плечо уже в плюсе.
    """
    if second_cost < 0 or first_cost < 0:
        raise ValueError("cost must be >= 0")
    floors = [
        minimum_rate(second_cost, 0),
        minimum_combined_rate(first_rate, second_cost, first_cost, threshold_pct=threshold_pct),
    ]
    extra = (first_rate - first_cost) * (lift_pct / 100)
    # Огромный процент даёт inf: math.ceil от него падает, а конечной ставки всё равно нет.
    # Пол себестоимости и порога круга остаётся; вызывающий увидит, что прибавка не сошлась.
    if extra > 0 and math.isfinite(extra):
        raw = second_cost + extra
        if math.isfinite(raw):
            floors.append(max(0, math.ceil(raw - 1e-9)))
    candidate = max(floors)

    def ok(rate: float) -> bool:
        return round_pair_allowed(
            first_rate,
            rate,
            first_cost,
            second_cost,
            threshold_pct=threshold_pct,
            lift_pct=lift_pct,
        )

    if not ok(candidate):
        candidate += 1
    while candidate > 0 and ok(candidate - 1):
        candidate -= 1
    return candidate


# Горизонт ценности города: вес прибыли следующего рейса против прибыли нынешнего.
POSITION_HORIZON = 0.6
# Шагов пересчёта ценности: при горизонте 0,6 остаток после 60 шагов меньше рубля.
POSITION_ROUNDS = 60


@dataclass(frozen=True, slots=True)
class PositionLane:
    """Направление между двумя городами глазами одной ТК.

    ``weight`` — сколько грузов идёт по направлению (месячная статистика), ``rate`` — средняя
    ставка ATI или None, если средней нет, ``loaded_cost`` — себестоимость гружёного плеча,
    ``empty_cost`` — себестоимость того же пути порожняком.
    """

    weight: float
    rate: float | None
    loaded_cost: float
    empty_cost: float


@dataclass(frozen=True, slots=True)
class PositionTable:
    """Пересчёт ценности городов целиком: числа по всем городам и те, у кого есть своя оценка.

    ``values`` — ценность каждого города в целых рублях, в том числе города, из которого нет
    ни одной средней ATI: своей оценки у такого города нет, но его число участвует в оценке
    соседей — рейсом туда и порожним перегоном. ``rated`` — города хотя бы с одним направлением
    со средней: только их ценность ТК считает известной. ``aways`` — «запасной ход» тех же
    городов: ценность машины, которая груза ждать не стала и сразу уехала порожняком в лучший
    для себя город; не выше ценности города. Средних нет вообще — таблица пустая.
    """

    values: dict[str, int]
    rated: frozenset[str]
    aways: dict[str, int] = field(default_factory=dict)


def position_table(
    cities: Sequence[str],
    lanes: Mapping[tuple[str, str], PositionLane],
    *,
    horizon: float = POSITION_HORIZON,
    rounds: int = POSITION_ROUNDS,
) -> PositionTable:
    """Пересчёт ценности городов: то же, что ``position_values``, но со всеми числами расчёта.

    Нужна там, где показывают слагаемые оценки: ``position_values`` прячет города без своей
    оценки, а в расчёте соседей их числа участвуют.
    """
    names = list(cities)
    if not any(lane.rate is not None for lane in lanes.values()):
        return PositionTable({}, frozenset())
    outgoing: dict[str, float] = {city: 0.0 for city in names}
    incoming: dict[str, float] = {city: 0.0 for city in names}
    for (origin, dest), lane in lanes.items():
        if origin in outgoing and dest in incoming and lane.weight > 0:
            outgoing[origin] += lane.weight
            incoming[dest] += lane.weight
    chance = {
        city: 1.0 if incoming[city] <= 0 else min(1.0, outgoing[city] / incoming[city]) for city in names
    }
    loads: dict[str, list[tuple[float, str, float]]] = {}
    for city in names:
        rows = [
            (lane.weight, dest, float(lane.rate) - lane.loaded_cost)
            for (origin, dest), lane in lanes.items()
            if origin == city and dest in outgoing and lane.rate is not None
        ]
        if rows and not any(weight > 0 for weight, _dest, _profit in rows):
            rows = [(1.0, dest, profit) for _weight, dest, profit in rows]
        loads[city] = [row for row in rows if row[0] > 0]
    values = {city: 0.0 for city in names}
    aways = {city: 0.0 for city in names}
    for _ in range(max(1, rounds)):
        fresh: dict[str, float] = {}
        for city in names:
            moves = [
                -lane.empty_cost + horizon * values[dest]
                for (origin, dest), lane in lanes.items()
                if origin == city and dest in values
            ]
            # Ехать некуда — машина остаётся на месте: ни дохода, ни расхода.
            away = max(moves) if moves else 0.0
            aways[city] = away
            rows = loads[city]
            if not rows:
                fresh[city] = away
                continue
            total = sum(weight for weight, _dest, _profit in rows)
            loaded = sum(weight * max(profit + horizon * values[dest], away) for weight, dest, profit in rows) / total
            fresh[city] = chance[city] * loaded + (1 - chance[city]) * away
        values = fresh
    totals = {city: rubles(values[city]) for city in names}
    # Запасной ход считан по ценностям предпоследнего шага: к шестидесятому они уже не меняются.
    return PositionTable(
        totals,
        frozenset(city for city in names if loads[city]),
        {city: min(totals[city], rubles(aways[city])) for city in names if loads[city]},
    )


def position_values(
    cities: Sequence[str],
    lanes: Mapping[tuple[str, str], PositionLane],
    *,
    horizon: float = POSITION_HORIZON,
    rounds: int = POSITION_ROUNDS,
) -> dict[str, int]:
    """Ценность города: ожидаемая прибыль машины, которая в нём освободилась, целые рубли.

    С вероятностью ``p`` машина находит груз по средней ATI: прибыль рейса плюс ``horizon`` ×
    ценность города выгрузки. Иначе едет порожняком в лучший для себя город: минус порожний
    пробег плюс ``horizon`` × ценность того города. Груз, который хуже порожнего перегона,
    машина не берёт. ``p`` = min(1, вывоз / ввоз) по весам направлений: из города, куда грузов
    приходит больше, чем уходит, груз достаётся не каждой машине. Весов нет — ``p`` = 1.

    Направления из города взвешены числом грузов; если веса нет ни у одного направления со
    средней, они считаются поровну. Город, из которого нет ни одной средней ATI, в ответ
    не входит: оценить его нечем. Средних нет вообще — ответ пустой.
    """
    table = position_table(cities, lanes, horizon=horizon, rounds=rounds)
    return {city: value for city, value in table.values.items() if city in table.rated}


def position_tables(
    cities: Sequence[str],
    lanes: Mapping[tuple[str, str], PositionLane],
    *,
    horizon: float = POSITION_HORIZON,
    rounds: int = POSITION_ROUNDS,
) -> tuple[dict[str, int], dict[str, int]]:
    """Две таблицы по городам, целые рубли: ценность города и его «запасной ход».

    Ценность города — ожидаемая прибыль машины, которая в нём освободилась. Запасной ход —
    то же для машины, которая груза ждать не стала и сразу уехала порожняком в лучший для
    себя город: ценность никогда не ниже него. Разница двух чисел — всё, что машина может
    потерять на ожидании в этом городе сверх дней терпения. В обеих таблицах только города
    со своей оценкой, как в ``position_values``.
    """
    table = position_table(cities, lanes, horizon=horizon, rounds=rounds)
    return {city: value for city, value in table.values.items() if city in table.rated}, dict(table.aways)


def position_shift(start_value: int | None, dest_value: int | None, share_pct: float) -> int:
    """Поправка плеча на ценность города: доля разницы «город выгрузки − город, где машина стоит».

    Плюс — рейс ведёт в город лучше нынешнего, и ставка может быть ниже; минус — в город хуже,
    и ставка должна быть выше. Оценки нет хотя бы у одного города или доля не больше нуля — 0.
    """
    if start_value is None or dest_value is None or share_pct <= 0:
        return 0
    return rubles((dest_value - start_value) * share_pct / 100)


def expected_wait_days(queue: float, supply_now: float, flow_per_day: float, lead_days: float) -> float:
    """Сколько рабочих дней машина прождёт груз в городе, куда она приедет через ``lead_days``.

    ``queue`` — машины, которые окажутся там без следующего рейса раньше неё; ``supply_now`` —
    грузы из города, которые есть уже сейчас и доживут до её приезда; ``flow_per_day`` —
    сколько новых грузов из города ждать в рабочий день.

    Ожидание складывается из двух частей. Очередь: машинам впереди не хватает ``queue −
    supply_now`` грузов, поток закрывает их за это число, делённое на поток; пока машина едет,
    очередь расходится, и время в пути из этой части вычитается. Свой груз: когда очередь
    разошлась, машина ждёт следующий груз — в среднем один интервал потока, и дорога его не
    сокращает: груз, который появится раньше неё, заберут другие. Груз, оставшийся после
    очереди, это ожидание сокращает, целый — снимает.

    Потока нет, а груза не хватает — ``math.inf``: ждать нечего.
    """
    ahead = max(0.0, queue - supply_now)
    own = max(0.0, 1 - max(0.0, supply_now - queue))
    if ahead <= 0 and own <= 0:
        return 0.0
    if flow_per_day <= 0:
        return math.inf
    return max(0.0, ahead / flow_per_day - max(0.0, lead_days)) + own / flow_per_day


# Сколько рабочих дней машина ждёт груз, прежде чем ТК считает её потерянной для этого города
# и уводит порожняком. Уехать порожняком в ту же минуту машина не может: сначала она ждёт.
WAIT_PATIENCE_DAYS = 6.0


def wait_cost(days: float, day_cost: float, limit: float, *, patience_days: float = WAIT_PATIENCE_DAYS) -> int:
    """Стоимость ожидания груза в городе, целые рубли: дни × стоимость суток, с потолком.

    Потолок — машина прождала ``patience_days`` и уехала порожняком: стоимость этих дней плюс
    ``limit``, разница «ценность города − запасной ход». Без дней терпения потолок был бы одной
    этой разницей, а в городе-тупике она почти ноль: такой город и так оценён как «уехать
    порожняком», и очередь в нём ничего бы не стоила — хотя на деле машины там стоят.
    Стоимость суток не больше нуля или ждать не приходится — 0.
    """
    if day_cost <= 0 or days <= 0:
        return 0
    return rubles(min(days * day_cost, max(0.0, patience_days) * day_cost + max(0.0, limit)))


# Сколько сделок «весит» исходная оценка ожидаемой ставки — сама средняя ATI: после стольких
# своих сделок средняя и факт влияют поровну.
RATE_PRIOR_DEALS = 20.0


def expected_rate_factor(deals: int, ratio_sum: float, *, prior_deals: float = RATE_PRIOR_DEALS) -> float:
    """Ожидаемая ставка ТК как доля средней ATI: средняя, уточнённая своими сделками.

    ``ratio_sum`` — сумма отношений «ставка ТК / средняя ATI направления» по ``deals`` сделкам.
    Исходная оценка — сама средняя (доля 1): как устроена цена груза и сколько берёт
    экспедитор, ТК не знает. Средняя весит как ``prior_deals`` сделок: первые сделки долю
    почти не сдвигают, после сотни от исходной оценки мало что остаётся.
    """
    if deals <= 0:
        return 1.0
    return (prior_deals + ratio_sum) / (prior_deals + deals)


# Встроенный шаг сравнения маршрутов по результату на машино-день, ₽. В пределах одного шага
# маршруты равны, и выбирает доля порожнего пробега. У компании шаг — число схемы
# ``route_day_tie_rub``; эта константа — его встроенное значение и шаг вызова без компании.
ROUTE_DAY_STEP = 500
# Шаг сравнения по доле порожнего пробега: разница меньше пяти пунктов маршруты не различает.
ROUTE_EMPTY_STEP = 0.05


@dataclass(frozen=True, slots=True)
class RouteScore:
    """Оценка маршрута одной машины целиком: одно плечо или два подряд.

    ``money_rub`` — деньги: ставки плеч минус себестоимость гружёных плеч и всех порожних
    подгонов. ``position_rub`` — поправка на ценность города: доля разницы «город, где маршрут
    кончается − город, где машина стоит перед ним»; это оценка, не деньги. ``days`` — машино-дни,
    календарные сутки от момента, когда машина свободна под первое плечо, до конца выгрузки
    последнего: ожидание погрузки и ночи в пути входят. ``empty_km`` и ``loaded_km`` — весь
    порожний и весь гружёный пробег маршрута.
    """

    money_rub: float
    position_rub: float
    days: float
    empty_km: int
    loaded_km: int

    @property
    def result_rub(self) -> float:
        """Результат маршрута: деньги плюс то, насколько положение машины стало лучше или хуже."""
        return self.money_rub + self.position_rub

    @property
    def day_rub(self) -> float:
        """Результат на машино-день. У маршрута без длительности — весь результат."""
        return self.result_rub if self.days <= 0 else self.result_rub / self.days

    @property
    def empty_share(self) -> float:
        total = self.empty_km + self.loaded_km
        return 0.0 if total <= 0 else self.empty_km / total

    def clears(self, floor_rub_per_day: float) -> bool:
        """Маршрут даёт не меньше нормы на машино-день. Ровно норма проходит; норма не больше нуля выключена."""
        if floor_rub_per_day <= 0:
            return True
        return self.result_rub + 1e-6 >= floor_rub_per_day * self.days

    def rank(self, day_step: float = ROUTE_DAY_STEP) -> tuple[float, int]:
        """Ключ выбора: больше на машино-день (шагами ``day_step`` ₽), затем меньше доля порожнего
        (шагами ``ROUTE_EMPTY_STEP``).

        Шаг — допуск в рублях на машино-день, не процент от лучшего маршрута: ключ считается
        по каждому маршруту отдельно. В одном шаге маршруты равны по деньгам. Шаг не больше
        нуля — результат сравнивается точно, доля порожнего только при равенстве рублей.
        Маршруты, равные по обоим шагам, различает уже вызывающий.
        """
        empty = round(self.empty_share / ROUTE_EMPTY_STEP)
        if day_step <= 0:
            return (-self.day_rub, empty)
        return (float(-math.floor(self.day_rub / day_step)), empty)


def minimum_day_rate(cost: float, other_result: float, days: float, floor_rub_per_day: float) -> int:
    """Наименьшая ставка плеча, при которой маршрут даёт не меньше нормы на машино-день.

    Ставка — уже вместе с поправкой этого плеча на ценность города. ``cost`` — себестоимость
    плеча с его подгоном, ``other_result`` — результат остального маршрута: ставка другого плеча
    с его поправкой минус его себестоимость. Норма не больше нуля — ограничения нет.
    """
    if floor_rub_per_day <= 0:
        return 0
    return max(0, math.ceil(cost + floor_rub_per_day * days - other_result - 1e-9))


def minimum_rate(cost: float, margin: float) -> int:
    """Наименьшая целая ставка, которая проходит порог этой маржи."""
    if cost < 0:
        raise ValueError("cost must be >= 0")
    threshold = cost * (1 + margin / 100)
    candidate = max(0, math.ceil(threshold - 1e-6))
    if not passes_margin(candidate, cost, margin):
        candidate += 1
    while candidate > 0 and passes_margin(candidate - 1, cost, margin):
        candidate -= 1
    return candidate
