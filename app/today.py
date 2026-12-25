"""Today's weekday and date in the Solar Hijri, Gregorian and Lunar Hijri calendars."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from hijridate import Gregorian as HijriGregorian

from .formatting import TEHRAN
from .iran_hijri import gregorian_to_hijri

WEEKDAYS = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "جمعه",
    "شنبه",
    "یکشنبه",
)

JALALI_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)

GREGORIAN_MONTHS = (
    "ژانویه",
    "فوریه",
    "مارس",
    "آوریل",
    "مه",
    "ژوئن",
    "ژوئیه",
    "اوت",
    "سپتامبر",
    "اکتبر",
    "نوامبر",
    "دسامبر",
)

HIJRI_MONTHS = (
    "محرم",
    "صفر",
    "ربیع‌الاول",
    "ربیع‌الثانی",
    "جمادی‌الاول",
    "جمادی‌الثانی",
    "رجب",
    "شعبان",
    "رمضان",
    "شوال",
    "ذی‌القعده",
    "ذی‌الحجه",
)

# Days to the start of each Gregorian month in a non-leap year.
_GREGORIAN_MONTH_OFFSETS = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)


@dataclass(frozen=True)
class DateLabel:
    day: int
    month: str
    year: int


@dataclass(frozen=True)
class Today:
    weekday: str
    jalali: DateLabel
    gregorian: DateLabel
    lunar: DateLabel


def _gregorian_to_jalali(year: int, month: int, day: int) -> tuple[int, int, int]:
    """Convert a Gregorian date to the Solar Hijri calendar."""
    gy = year - 1600
    jy = 979
    gy2 = gy + 1 if month > 2 else gy
    days = (
        365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        - 80
        + day
        + _GREGORIAN_MONTH_OFFSETS[month - 1]
    )
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def read_today(moment: datetime | None = None) -> Today:
    """Return the Tehran weekday and date in all three calendars."""
    current = (moment or datetime.now(TEHRAN)).astimezone(TEHRAN)
    gregorian_date = current.date()

    jy, jm, jd = _gregorian_to_jalali(
        gregorian_date.year, gregorian_date.month, gregorian_date.day
    )
    iranian_hijri = gregorian_to_hijri(gregorian_date)
    if iranian_hijri is not None:
        h_year, h_month, h_day = iranian_hijri
    else:
        fallback = HijriGregorian(
            gregorian_date.year, gregorian_date.month, gregorian_date.day
        ).to_hijri()
        h_year, h_month, h_day = fallback.year, fallback.month, fallback.day

    return Today(
        weekday=WEEKDAYS[current.weekday()],
        jalali=DateLabel(day=jd, month=JALALI_MONTHS[jm - 1], year=jy),
        gregorian=DateLabel(
            day=gregorian_date.day,
            month=GREGORIAN_MONTHS[gregorian_date.month - 1],
            year=gregorian_date.year,
        ),
        lunar=DateLabel(
            day=h_day,
            month=HIJRI_MONTHS[h_month - 1],
            year=h_year,
        ),
    )
