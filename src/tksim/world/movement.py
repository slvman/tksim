"""Рабочий день. Времени между концом и началом дня нет.

Часы симуляции идут только в окне [начало, конец): по умолчанию 08:00–18:00.
Момент ровно в конце дня — граница. Следующая секунда — начало следующего дня.
Движение, простой и паузы копят только эти рабочие секунды.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta


def clock_seconds(value: time) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


def _sod(moment: datetime) -> tuple[int, int]:
    return moment.hour * 3600 + moment.minute * 60 + moment.second, moment.microsecond


def day_length_seconds(day_start: time, day_end: time) -> int:
    start = clock_seconds(day_start)
    end = clock_seconds(day_end)
    if end <= start:
        raise ValueError("work day must end after it starts")
    return end - start


def _at(moment: datetime, value: time, *, days: int = 0) -> datetime:
    landed = moment.replace(hour=value.hour, minute=value.minute, second=value.second, microsecond=0)
    if days:
        landed += timedelta(days=days)
    return landed


def is_exact_end(moment: datetime, day_end: time) -> bool:
    seconds, micros = _sod(moment)
    return micros == 0 and seconds == clock_seconds(day_end)


def in_work(moment: datetime, day_start: time, day_end: time) -> bool:
    """Полуинтервал [начало, конец). Ровно конец дня уже не рабочее время."""
    seconds, _micros = _sod(moment)
    return clock_seconds(day_start) <= seconds < clock_seconds(day_end)


def snap_forward(moment: datetime, day_start: time, day_end: time) -> datetime:
    """Вынести момент из несуществующего интервала. Ровно конец дня остаётся границей."""
    if in_work(moment, day_start, day_end) or is_exact_end(moment, day_end):
        return moment
    seconds, _micros = _sod(moment)
    if seconds < clock_seconds(day_start):
        return _at(moment, day_start)
    return _at(moment, day_start, days=1)


def next_opening(moment: datetime, day_start: time, day_end: time) -> datetime:
    """Ближайшее начало дня строго после момента. С границы конца дня — следующее утро."""
    opening = _at(moment, day_start)
    if moment < opening:
        return opening
    return opening + timedelta(days=1)


def day_close(moment: datetime, day_start: time, day_end: time) -> datetime:
    """Ближайший конец дня: сегодня, если момент раньше конца, иначе завтра.

    Ровно на границе возвращает её же — обработчик ещё должен прервать диалоги.
    """
    close = _at(moment, day_end)
    if moment <= close:
        return close
    return close + timedelta(days=1)


def add_work(start: datetime, seconds: float, *, day_start: time, day_end: time) -> datetime:
    """Прибавить рабочие секунды. Конец дня с остатком перескакивает на следующее утро.

    Ноль секунд с границы конца дня оставляет границу. Любой положительный остаток
    начинается уже в следующее утро. Целые сутки прибавляются сразу, без шага по дням.
    """
    if seconds < 0:
        raise ValueError("work seconds must be >= 0")
    if is_exact_end(start, day_end):
        cursor = start
    else:
        cursor = snap_forward(start, day_start, day_end)
    if seconds == 0:
        return cursor
    if is_exact_end(cursor, day_end):
        cursor = next_opening(cursor, day_start, day_end)
    if seconds * 1_000_000 < 0.5:
        seconds = 1e-6
    close = _at(cursor, day_end)
    if close <= cursor:
        close += timedelta(days=1)
    room = (close - cursor).total_seconds()
    if seconds <= room:
        return cursor + timedelta(microseconds=round(seconds * 1_000_000))
    left = seconds - room
    morning = next_opening(close, day_start, day_end)
    day_len = float(day_length_seconds(day_start, day_end))
    whole = int(left // day_len)
    rem = left - whole * day_len
    if rem < 1e-6:
        if whole == 0:
            return close
        return _at(morning + timedelta(days=whole - 1), day_end)
    return morning + timedelta(days=whole, microseconds=round(rem * 1_000_000))


def subtract_work(moment: datetime, seconds: float, *, day_start: time, day_end: time) -> datetime:
    """Отступить на рабочие секунды назад. Утро с остатком — конец предыдущего дня."""
    if seconds < 0:
        raise ValueError("work seconds must be >= 0")
    if is_exact_end(moment, day_end):
        cursor = moment
    else:
        cursor = snap_forward(moment, day_start, day_end)
    if seconds == 0:
        return cursor
    left_us = int(round(seconds * 1_000_000))
    guard = 0
    while left_us > 0:
        guard += 1
        if guard > 100_000:
            raise RuntimeError("work time did not converge")
        opening = _at(cursor, day_start)
        if cursor < opening:
            cursor = opening - timedelta(days=1)
            cursor = _at(cursor, day_end)
            continue
        room_us = (cursor - opening) // timedelta(microseconds=1)
        if room_us <= 0:
            cursor = _at(opening - timedelta(days=1), day_end)
            continue
        step_us = min(left_us, room_us)
        cursor -= timedelta(microseconds=step_us)
        left_us -= step_us
        if left_us > 0 and cursor == opening:
            cursor = _at(opening - timedelta(days=1), day_end)
    return cursor


def work_between(start: datetime, end: datetime, *, day_start: time, day_end: time) -> int:
    """Рабочие секунды от start до end. Промежуток вне дня не считается."""
    if end <= start:
        return 0
    if is_exact_end(start, day_end):
        cursor = next_opening(start, day_start, day_end)
    elif not in_work(start, day_start, day_end):
        cursor = snap_forward(start, day_start, day_end)
    else:
        cursor = start
    if cursor >= end:
        return 0
    same_day = cursor.date() == end.date()
    if same_day and (in_work(end, day_start, day_end) or is_exact_end(end, day_end)):
        return int((end - cursor).total_seconds())
    if not (in_work(end, day_start, day_end) or is_exact_end(end, day_end)):
        return _work_between_slow(cursor, end, day_start, day_end)
    close = _at(cursor, day_end)
    if close <= cursor:
        close += timedelta(days=1)
    first = int((close - cursor).total_seconds())
    morning = _at(end, day_start)
    middle = (end.date() - close.date()).days - 1
    if middle < 0:
        middle = 0
    tail = int((end - morning).total_seconds()) if end >= morning else 0
    return first + middle * day_length_seconds(day_start, day_end) + tail


def _work_between_slow(cursor: datetime, end: datetime, day_start: time, day_end: time) -> int:
    total_us = 0
    guard = 0
    while cursor < end:
        guard += 1
        if guard > 100_000:
            raise RuntimeError("work time did not converge")
        close = _at(cursor, day_end)
        if close <= cursor:
            close += timedelta(days=1)
        stop = close if close < end else end
        if stop > cursor:
            total_us += (stop - cursor) // timedelta(microseconds=1)
        if stop >= end:
            break
        cursor = next_opening(close, day_start, day_end)
    return total_us // 1_000_000


def seconds_until_close(moment: datetime, day_start: time, day_end: time) -> int:
    """Сколько рабочих секунд осталось до конца дня. Вне дня и на границе — 0."""
    if not in_work(moment, day_start, day_end):
        return 0
    close = _at(moment, day_end)
    return max(0, (close - moment) // timedelta(seconds=1))


# Скорость машины, если в сценарии или в настройках поля ещё нет.
DEFAULT_TRUCK_SPEED_KMH = 70


def movement_seconds(km: int, speed_kmh: int) -> int:
    """Рабочие секунды пути: километры делятся на скорость, км/ч.

    Ноль километров — ноль секунд. Неположительная скорость не делится: берётся 70 км/ч.
    Длина рабочего дня на скорость не влияет: те же километры занимают те же рабочие часы.
    """
    if km < 0:
        raise ValueError("movement distance must be >= 0")
    if km == 0:
        return 0
    speed = speed_kmh if speed_kmh > 0 else DEFAULT_TRUCK_SPEED_KMH
    return (km * 3600 + speed // 2) // speed


def add_movement(start: datetime, seconds: int, *, day_start: time, day_end: time) -> datetime:
    """Прибытие: рабочие секунды пути, конец дня перескакивает на следующее утро."""
    return add_work(start, seconds, day_start=day_start, day_end=day_end)


def _ready(moment: datetime, day_start: time, day_end: time) -> datetime:
    if in_work(moment, day_start, day_end) or is_exact_end(moment, day_end):
        return moment
    return snap_forward(moment, day_start, day_end)


def _room_seconds(moment: datetime, day_start: time, day_end: time) -> float:
    """Рабочие секунды до конца этих суток. На границе дня и вне дня — 0."""
    if not in_work(moment, day_start, day_end):
        return 0.0
    return max(0.0, (_at(moment, day_end) - moment).total_seconds())


def _plus(moment: datetime, seconds: float) -> datetime:
    return moment + timedelta(microseconds=round(seconds * 1_000_000))


def _dwell_seconds(seconds: float) -> float:
    if seconds < 0:
        raise ValueError("work seconds must be >= 0")
    if seconds == 0:
        return 0.0
    if seconds * 1_000_000 < 0.5:
        return 1e-6
    return seconds


def same_day_load(
    start: datetime, seconds: float, *, day_start: time, day_end: time
) -> tuple[datetime, datetime]:
    """Начало и конец погрузки в одни рабочие сутки.

    Окна до конца дня не хватает — начало переносится на следующее утро, и стоянка
    целиком проходит там. Дольше рабочего дня она занимает сутки целиком и на утро
    не перетекает. Ноль секунд оставляет момент.
    """
    ready = _ready(start, day_start, day_end)
    need = _dwell_seconds(seconds)
    if need == 0:
        return ready, ready
    day_len = float(day_length_seconds(day_start, day_end))
    need = min(need, day_len)
    if _room_seconds(ready, day_start, day_end) + 1e-9 < need:
        ready = next_opening(ready, day_start, day_end)
    end = _plus(ready, need)
    close = _at(ready, day_end)
    return ready, close if end > close else end


def same_day_unload(start: datetime, seconds: float, *, day_start: time, day_end: time) -> datetime:
    """Конец разгрузки в те же рабочие сутки, что и приезд.

    Окно короче стоянки — конец на границе дня, хвост на следующее утро не переносится.
    Ровно на границе разгружать уже негде: стоянка кончается в этот момент, а не утром.
    Ноль секунд оставляет момент приезда.
    """
    ready = _ready(start, day_start, day_end)
    need = _dwell_seconds(seconds)
    if need == 0:
        return ready
    room = _room_seconds(ready, day_start, day_end)
    if room <= 0:
        return ready
    end = _plus(ready, min(need, room))
    close = _at(ready, day_end)
    return close if end > close else end
