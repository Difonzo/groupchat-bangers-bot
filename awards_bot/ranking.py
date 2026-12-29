"""Regole di classifica mensile e selezione della shortlist."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .timeutil import from_iso


@dataclass(frozen=True)
class MonthlyCandidate:
    chat_id: int
    message_id: int
    date_iso: str
    reaction_total: int
    reply_count: int

    @property
    def sort_key(self) -> tuple:
        return (
            -self.reaction_total,
            -self.reply_count,
            from_iso(self.date_iso),
            self.message_id,
        )


def rank_key(candidate: MonthlyCandidate) -> tuple:
    return candidate.sort_key


def select_shortlist(
    archived: list[MonthlyCandidate],
    shortlist_size: int,
) -> list[MonthlyCandidate]:
    """Seleziona i finalisti tra i soli messaggi archiviati nel canale."""
    return sorted(archived, key=rank_key)[:shortlist_size]


def load_month_candidates(
    conn: sqlite3.Connection, chat_id: int, start_iso: str, end_iso: str
) -> list[MonthlyCandidate]:
    rows = conn.execute(
        """
        SELECT m.chat_id, m.message_id, m.date_utc, m.reply_count,
               COALESCE((
                   SELECT SUM(r.count) FROM reaction_counts r
                   WHERE r.chat_id = m.chat_id AND r.message_id = m.message_id
               ), 0) AS reaction_total
        FROM messages m
        WHERE m.chat_id = ? AND m.archive_state = 'archived'
          AND m.date_utc IS NOT NULL
          AND m.date_utc >= ? AND m.date_utc < ?
        """,
        (chat_id, start_iso, end_iso),
    ).fetchall()
    return [
        MonthlyCandidate(
            chat_id=int(row["chat_id"]),
            message_id=int(row["message_id"]),
            date_iso=str(row["date_utc"]),
            reaction_total=int(row["reaction_total"]),
            reply_count=int(row["reply_count"]),
        )
        for row in rows
    ]
