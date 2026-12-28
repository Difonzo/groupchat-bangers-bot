"""Parsing di durate per i sondaggi manuali (m=minuti, h=ore, g/d=giorni)."""

from __future__ import annotations

import re
from datetime import timedelta

_UNIT_SECONDS = {"m": 60, "h": 3600, "g": 86400, "d": 86400}
_TOKEN_RE = re.compile(r"^(?:\d+(?:[mhgd]))+$", re.IGNORECASE)
_PART_RE = re.compile(r"(\d+)([mhgd])", re.IGNORECASE)


class DurationParseError(ValueError):
    """Durata non valida o ambigua, sicura da mostrare in chat."""


def parse_duration_value(
    text: str, *, min_minutes: int, max_days: int
) -> timedelta:
    tokens = text.strip().split()
    if not tokens or not all(_TOKEN_RE.fullmatch(token) for token in tokens):
        raise DurationParseError(
            "Durata non valida o ambigua. Usa per esempio 24h, 2h30m oppure 3g 4h."
        )
    total_seconds = 0
    for token in tokens:
        for number, unit in _PART_RE.findall(token):
            total_seconds += int(number) * _UNIT_SECONDS[unit.lower()]
    if total_seconds <= 0:
        raise DurationParseError("La durata deve essere maggiore di zero.")
    duration = timedelta(seconds=total_seconds)
    if duration < timedelta(minutes=min_minutes):
        raise DurationParseError(
            f"Durata troppo breve: minimo {min_minutes} minuti."
        )
    if duration > timedelta(days=max_days):
        raise DurationParseError(f"Durata troppo lunga: massimo {max_days} giorni.")
    return duration
