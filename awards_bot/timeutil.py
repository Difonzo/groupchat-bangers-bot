"""Utility per date e fusi orari.

Tutti i timestamp persistiti sono ISO 8601 in UTC; la visualizzazione e i
confini di mese usano il fuso configurato (predefinito Europe/Rome).
"""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

ITALIAN_MONTHS = (
    "gennaio",
    "febbraio",
    "marzo",
    "aprile",
    "maggio",
    "giugno",
    "luglio",
    "agosto",
    "settembre",
    "ottobre",
    "novembre",
    "dicembre",
)


def now_utc() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def from_unix(ts: int | float) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def to_iso(dt: datetime) -> str:
    return ensure_utc(dt).isoformat(timespec="seconds")


def from_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    return ensure_utc(dt)


def to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    return ensure_utc(dt).astimezone(tz)


def format_local(dt: datetime | None, tz: ZoneInfo, fmt: str = "%d/%m/%Y %H:%M") -> str:
    if dt is None:
        return "non disponibile"
    return to_local(dt, tz).strftime(fmt)


def month_bounds_utc(year: int, month: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start_local = datetime(year, month, 1, tzinfo=tz)
    if month == 12:
        end_local = datetime(year + 1, 1, 1, tzinfo=tz)
    else:
        end_local = datetime(year, month + 1, 1, tzinfo=tz)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def previous_month(year: int, month: int) -> tuple[int, int]:
    if month == 1:
        return year - 1, 12
    return year, month - 1


def local_year_month(dt: datetime, tz: ZoneInfo) -> tuple[int, int]:
    local = ensure_utc(dt).astimezone(tz)
    return local.year, local.month


def local_date_iso(dt: datetime, tz: ZoneInfo) -> str:
    return ensure_utc(dt).astimezone(tz).strftime("%d/%m")


def next_power_of_two(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def add_months(dt: datetime, months: int) -> datetime:
    """Sottrae/aggiunge mesi di calendario mantenendo il fuso UTC."""
    year = dt.year
    month = dt.month + months
    while month > 12:
        month -= 12
        year += 1
    while month < 1:
        month += 12
        year -= 1
    day = dt.day
    while True:
        try:
            return dt.replace(year=year, month=month, day=day)
        except ValueError:
            day -= 1
