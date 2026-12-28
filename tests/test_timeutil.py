from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from awards_bot.timeutil import (
    add_months,
    month_bounds_utc,
    next_power_of_two,
    previous_month,
    to_iso,
)

UTC = timezone.utc


def test_month_bounds_rome_handles_dst():
    tz = ZoneInfo("Europe/Rome")
    start, end = month_bounds_utc(2026, 11, tz)
    # Novembre è ora solare (CET, UTC+1).
    assert to_iso(start) == "2026-10-31T23:00:00+00:00"
    assert to_iso(end) == "2026-11-30T23:00:00+00:00"
    start_july, end_july = month_bounds_utc(2026, 7, tz)
    # Luglio è ora legale (CEST, UTC+2).
    assert to_iso(start_july) == "2026-06-30T22:00:00+00:00"
    assert to_iso(end_july) == "2026-07-31T22:00:00+00:00"
    start_dec, end_dec = month_bounds_utc(2026, 12, tz)
    assert to_iso(start_dec) == "2026-11-30T23:00:00+00:00"
    assert to_iso(end_dec) == "2026-12-31T23:00:00+00:00"


def test_previous_month_and_power_of_two():
    assert previous_month(2026, 1) == (2025, 12)
    assert previous_month(2026, 11) == (2026, 10)
    assert next_power_of_two(1) == 1
    assert next_power_of_two(2) == 2
    assert next_power_of_two(3) == 4
    assert next_power_of_two(6) == 8
    assert next_power_of_two(16) == 16


def test_add_months_calendar():
    dt = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert add_months(dt, -13) == datetime(2025, 11, 15, 12, 0, tzinfo=UTC)
    assert add_months(datetime(2026, 3, 31, tzinfo=UTC), -1) == datetime(2026, 2, 28, tzinfo=UTC)
