"""توابع تقویم شمسی (بدون نیاز به کتابخانهٔ اضافه)."""
from datetime import date, datetime, timedelta, timezone

# ساعت ایران (بدون ساعت تابستانی، چون از ۱۴۰۱ لغو شده)
IRAN_TZ = timezone(timedelta(hours=3, minutes=30))

MONTHS = [
    "فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
    "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند",
]
WEEKDAYS = ["ش", "ی", "د", "س", "چ", "پ", "ج"]  # از شنبه تا جمعه

_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(n) -> str:
    """عدد را با رقم‌های فارسی برمی‌گرداند."""
    return str(n).translate(_DIGITS)


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400
        - 80 + gd + g_d_m[gm - 1]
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


def today_jalali() -> tuple[int, int, int]:
    now = datetime.now(IRAN_TZ)
    return gregorian_to_jalali(now.year, now.month, now.day)


def new_year_date(jy: int) -> date:
    """تاریخ میلادیِ اول فروردین سال jy."""
    d = date(jy + 621, 3, 19)
    for _ in range(10):
        if gregorian_to_jalali(d.year, d.month, d.day) == (jy, 1, 1):
            return d
        d += timedelta(days=1)
    raise ValueError("تاریخ سال نو پیدا نشد")


def month_length(jy: int, jm: int) -> int:
    if jm <= 6:
        return 31
    if jm <= 11:
        return 30
    return (new_year_date(jy + 1) - new_year_date(jy)).days - 336  # ۲۹ یا ۳۰


def first_weekday(jy: int, jm: int) -> int:
    """روز هفتهٔ اول ماه: شنبه = 0 ... جمعه = 6"""
    offset = (jm - 1) * 31 if jm <= 7 else 186 + (jm - 7) * 30
    first = new_year_date(jy) + timedelta(days=offset)
    return (first.weekday() + 2) % 7


def jalali_to_gregorian(jy: int, jm: int, jd: int) -> date:
    offset = (jm - 1) * 31 if jm <= 7 else 186 + (jm - 7) * 30
    return new_year_date(jy) + timedelta(days=offset + jd - 1)


def jalali_to_date(jy: int, jm: int, jd: int) -> date:
    """تاریخ میلادیِ یک روز شمسی."""
    offset = (jm - 1) * 31 if jm <= 7 else 186 + (jm - 7) * 30
    return new_year_date(jy) + timedelta(days=offset + jd - 1)
