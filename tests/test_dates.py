from datetime import date, datetime

from app import timeutil
from app.timeutil import IST


def test_window_is_today_to_three_days_and_never_sunday(env):
    # Monday 21 Dec 2026 10:00 IST
    assert timeutil.bookable_dates() == [date(2026, 12, 21), date(2026, 12, 22), date(2026, 12, 23), date(2026, 12, 24)]
    env.now = datetime(2026, 12, 25, 10, 0, tzinfo=IST)            # Friday: Sunday 27th must be skipped
    assert timeutil.bookable_dates() == [date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 28)]
    assert timeutil.check_bookable(date(2026, 12, 27), "morning") == "sunday"
    assert timeutil.check_bookable(date(2026, 12, 29), "morning") == "too_far"
    assert timeutil.check_bookable(date(2026, 12, 24), "morning") == "past"


def test_ist_not_utc_decides_today(env):
    # 23:30 UTC on the 21st is already 05:00 on the 22nd in India
    env.now = datetime.fromisoformat("2026-12-21T23:30:00+00:00")
    assert timeutil.today_ist() == date(2026, 12, 22)


def test_slot_that_already_passed_today_is_not_offered(env):
    env.now = datetime(2026, 12, 21, 16, 0, tzinfo=IST)
    assert timeutil.check_bookable(date(2026, 12, 21), "morning") == "slot_passed"
    assert timeutil.check_bookable(date(2026, 12, 21), "evening") is None
    assert timeutil.suggest_alternative(date(2026, 12, 21), "morning") == date(2026, 12, 22)


def test_sunday_request_moves_to_monday_and_far_request_to_last_valid_day(env):
    env.now = datetime(2026, 12, 26, 9, 0, tzinfo=IST)             # Saturday
    assert timeutil.suggest_alternative(date(2026, 12, 27), "evening") == date(2026, 12, 28)
    assert timeutil.suggest_alternative(date(2027, 1, 5), "evening") == date(2026, 12, 29)


def test_resolve_day_from_offset_weekday_and_day_of_month(env):
    assert timeutil.resolve_day(day_offset=2) == date(2026, 12, 23)
    assert timeutil.resolve_day(weekday=3) == date(2026, 12, 24)   # Thursday
    assert timeutil.resolve_day(weekday=0) == date(2026, 12, 28)   # "Monday" said on a Monday = next week
    assert timeutil.resolve_day(day_of_month=23) == date(2026, 12, 23)
    assert timeutil.resolve_day(day_of_month=2) == date(2027, 1, 2)
    assert timeutil.resolve_day(day_of_month=31, month=2) is None
