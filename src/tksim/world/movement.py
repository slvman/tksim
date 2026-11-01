"""Движение только в дневном окне.

Ночь 22:00–06:00 МСК в симуляции движения пропускается: километры
копятся лишь между концом и началом ночи. Часы мира при этом идут,
и прибытие — это момент часов, когда километры набраны.
600 км — один полный дневной отрезок.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta

DAY_SECONDS = 24 * 60 * 60


def clock_seconds(value: time) -> int:
    return value.hour * 3600 + value.minute * 60 + value.second


def night_length_seconds(night_start: time, night_end: time) -> int:
    start = clock_seconds(night_start)
    end = clock_seconds(night_end)
    if start == end:
        raise ValueError("night window is empty")
    if start < end:
        return end - start
    return DAY_SECONDS - start + end


def day_length_seconds(night_start: time, night_end: time) -> int:
    return DAY_SECONDS - night_length_seconds(night_start, night_end)


def is_night(moment: datetime, night_start: time, night_end: time) -> bool:
    seconds = clock_seconds(moment.timetz().replace(tzinfo=None))
    start = clock_seconds(night_start)
    end = clock_seconds(night_end)
    if start < end:
        return start <= seconds < end
    return seconds >= start or seconds < end


def next_day_opening(moment: datetime, night_end: time) -> datetime:
    opening = moment.replace(
        hour=night_end.hour,
        minute=night_end.minute,
        second=night_end.second,
        microsecond=0,
    )
    if clock_seconds(moment.timetz().replace(tzinfo=None)) < clock_seconds(night_end):
        return opening
    return opening + timedelta(days=1)


def movement_seconds(km: int, km_per_day: int, day_seconds: int) -> int:
    if km < 0 or km_per_day <= 0 or day_seconds <= 0:
        raise ValueError("movement arguments must be positive")
    return (km * day_seconds + km_per_day // 2) // km_per_day


def add_movement(
    start: datetime,
    seconds: int,
    *,
    night_start: time,
    night_end: time,
) -> datetime:
    if seconds < 0:
        raise ValueError("movement seconds must be >= 0")
    if seconds == 0:
        return start
    cursor = start
    left_us = seconds * 1_000_000
    guard = 0
    while left_us > 0:
        guard += 1
        if guard > 100_000:
            raise RuntimeError("movement did not converge")
        if is_night(cursor, night_start, night_end):
            cursor = next_day_opening(cursor, night_end)
            continue
        day_end = cursor.replace(
            hour=night_start.hour,
            minute=night_start.minute,
            second=night_start.second,
            microsecond=0,
        )
        if day_end <= cursor:
            day_end += timedelta(days=1)
        room_us = (day_end - cursor) // timedelta(microseconds=1)
        if room_us <= 0:
            cursor = day_end
            continue
        step_us = min(left_us, room_us)
        cursor += timedelta(microseconds=step_us)
        left_us -= step_us
    return cursor


def movement_elapsed_seconds(
    start: datetime,
    end: datetime,
    *,
    night_start: time,
    night_end: time,
) -> float:
    """Сколько секунд движения между двумя моментами часов. Ночь не считается."""
    if end <= start:
        return 0.0
    cursor = start
    elapsed_us = 0
    guard = 0
    while cursor < end:
        guard += 1
        if guard > 100_000:
            raise RuntimeError("movement elapsed did not converge")
        if is_night(cursor, night_start, night_end):
            opening = next_day_opening(cursor, night_end)
            cursor = end if opening >= end else opening
            continue
        day_end = cursor.replace(
            hour=night_start.hour,
            minute=night_start.minute,
            second=night_start.second,
            microsecond=0,
        )
        if day_end <= cursor:
            day_end += timedelta(days=1)
        stop = end if day_end >= end else day_end
        elapsed_us += (stop - cursor) // timedelta(microseconds=1)
        cursor = stop
    return elapsed_us / 1_000_000
