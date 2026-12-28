from __future__ import annotations

from datetime import timedelta

import pytest

from awards_bot.durations import DurationParseError, parse_duration_value


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("24h", timedelta(hours=24)),
        ("2h30m", timedelta(hours=2, minutes=30)),
        ("3g 4h", timedelta(days=3, hours=4)),
        ("45m", timedelta(minutes=45)),
        ("1d", timedelta(days=1)),
        ("1g 2h 3m 4h", timedelta(days=1, hours=6, minutes=3)),
    ],
)
def test_parse_valid_durations(raw, expected):
    assert parse_duration_value(raw, min_minutes=1, max_days=365) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "24",
        "2h30",
        "0m",
        "30s",
        "0.5h",
        "-2h",
        "2h 30",
        "2h30m testo",
    ],
)
def test_parse_invalid_or_ambiguous_durations(raw):
    with pytest.raises(DurationParseError):
        parse_duration_value(raw, min_minutes=1, max_days=365)


def test_duration_limits():
    with pytest.raises(DurationParseError):
        parse_duration_value("30m", min_minutes=60, max_days=365)
    with pytest.raises(DurationParseError):
        parse_duration_value("10g", min_minutes=1, max_days=7)
    assert parse_duration_value("60m", min_minutes=60, max_days=1) == timedelta(hours=1)
