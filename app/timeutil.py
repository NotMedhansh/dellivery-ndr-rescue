"""Date rules live here, in plain code. The LLM never decides a date.

TMS rule (from the docs): re-attempt dates are today to 3 days ahead (IST), not Sunday.
Our extra rule: a slot that has already passed today is not offered (ENFORCE_SLOT_CUTOFF).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from .config import settings

IST = timezone(timedelta(hours=5, minutes=30), "IST")
SLOTS = ("morning", "afternoon", "evening")
# Last hour (IST) at which a same-day slot can still be booked.
SLOT_CUTOFF_HOUR = {"morning": 11, "afternoon": 15, "evening": 19}
MAX_DAYS_AHEAD = 3

_now_fn: Optional[Callable[[], datetime]] = None


def set_now(fn: Optional[Callable[[], datetime]]) -> None:
    """Tests and the eval harness freeze the clock with this."""
    global _now_fn
    _now_fn = fn


def now_ist() -> datetime:
    if _now_fn is not None:
        value = _now_fn()
        return value.astimezone(IST) if value.tzinfo else value.replace(tzinfo=IST)
    return datetime.now(IST)


def now_utc_iso() -> str:
    return now_ist().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def today_ist() -> date:
    return now_ist().date()


def check_bookable(d: date, slot: Optional[str] = None) -> Optional[str]:
    """Return None if (d, slot) can be booked, else a reason code:
    past | too_far | sunday | slot_passed."""
    now = now_ist()
    today = now.date()
    if d < today:
        return "past"
    if d > today + timedelta(days=MAX_DAYS_AHEAD):
        return "too_far"
    if d.weekday() == 6:
        return "sunday"
    if d == today and settings.enforce_slot_cutoff:
        if slot is not None:
            if now.hour >= SLOT_CUTOFF_HOUR[slot]:
                return "slot_passed"
        elif now.hour >= SLOT_CUTOFF_HOUR["evening"]:
            return "slot_passed"
    return None


def bookable_dates(slot: Optional[str] = None) -> list[date]:
    today = today_ist()
    return [
        today + timedelta(days=i)
        for i in range(MAX_DAYS_AHEAD + 1)
        if check_bookable(today + timedelta(days=i), slot) is None
    ]


def suggest_alternative(d: date, slot: Optional[str] = None) -> Optional[date]:
    """Nearest bookable date: first one on/after the requested date, else the latest one before it."""
    options = bookable_dates(slot)
    if not options:
        return None
    later = [x for x in options if x >= d]
    return later[0] if later else options[-1]


def resolve_day(
    day_offset: Optional[int] = None,
    weekday: Optional[int] = None,
    day_of_month: Optional[int] = None,
    month: Optional[int] = None,
) -> Optional[date]:
    """Turn what the customer said into a calendar date (no validity check here)."""
    today = today_ist()
    if day_offset is not None:
        if day_offset < 0 or day_offset > 60:
            return None
        return today + timedelta(days=day_offset)
    if weekday is not None and 0 <= weekday <= 6:
        # Naming today's own weekday ("Monday" said on a Monday) means next week; people say "today" for today.
        return today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
    if day_of_month is not None and 1 <= day_of_month <= 31:
        year, mon = today.year, month or today.month
        if month is None and day_of_month < today.day:
            mon += 1
        if mon > 12:
            mon, year = mon - 12, year + 1
        elif month is not None and (mon, day_of_month) < (today.month, today.day):
            year += 1
        try:
            return date(year, mon, day_of_month)
        except ValueError:
            return None
    return None


def parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
