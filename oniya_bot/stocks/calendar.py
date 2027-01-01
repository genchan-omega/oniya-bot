"""東証の営業日と、権利日程（権利付最終日・権利落ち日・逆日歩の日数）の計算。

DeepSeek に日付の計算をさせると間違えることがあるため、日付はすべてここで計算して渡す。
- 休業日: 土日、祝日（jpholiday）、年末年始（12/31〜1/3）
- 受渡しは約定日の2営業日後（T+2）
- 権利付最終日: 権利確定日（その日が休業日なら直前の営業日）の2営業日前
- 権利落ち日: 権利付最終日の翌営業日
- 権利付最終日に新規売建した分の逆日歩の日数: 権利付最終日の受渡日から、翌営業日の受渡日までの暦日数
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta

import jpholiday


def is_business_day(d: date) -> bool:
    if d.weekday() >= 5:
        return False
    if (d.month, d.day) in {(12, 31), (1, 1), (1, 2), (1, 3)}:
        return False
    return not jpholiday.is_holiday(d)


def shift_business_days(d: date, n: int) -> date:
    """d から n 営業日ずらした日（n が負なら前へ）。d 自体が休業日でも数え方は同じ（1営業日目は d の次の営業日）。"""
    step = 1 if n >= 0 else -1
    remaining = abs(n)
    cur = d
    while remaining:
        cur += timedelta(days=step)
        if is_business_day(cur):
            remaining -= 1
    return cur


def business_day_on_or_before(d: date) -> date:
    while not is_business_day(d):
        d -= timedelta(days=1)
    return d


def month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def rights_schedule(record_date: date) -> dict[str, str | int]:
    """権利確定日から、権利付最終日・権利落ち日・逆日歩の日数を出す。"""
    record_bd = business_day_on_or_before(record_date)
    last_cum = shift_business_days(record_bd, -2)
    ex_date = shift_business_days(last_cum, 1)
    settle_cum = shift_business_days(last_cum, 2)
    settle_ex = shift_business_days(ex_date, 2)
    return {
        "権利確定日": record_date.isoformat(),
        "権利付最終日": last_cum.isoformat(),
        "権利落ち日": ex_date.isoformat(),
        "権利付最終日の受渡日": settle_cum.isoformat(),
        "逆日歩の日数": (settle_ex - settle_cum).days,
    }


def month_end_schedule(year: int, month: int) -> dict[str, str | int]:
    return rights_schedule(month_end(year, month))
