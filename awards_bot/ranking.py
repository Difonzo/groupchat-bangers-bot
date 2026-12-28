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
    archived: bool
    archive_reason: str | None = None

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
    fallback: list[MonthlyCandidate],
    shortlist_size: int,
) -> list[MonthlyCandidate]:
    """Seleziona i finalisti.

    - I messaggi archiviati (automaticamente o nominati) sono eleggibili.
    - Se non bastano, completa con i non archiviati: prima 4 reaction, poi
      3, 2 e infine 1; mai messaggi con zero reaction non nominati.
    - La lista finale è ordinata secondo la regola di classifica.
    """
    archived_sorted = sorted(archived, key=rank_key)
    if len(archived_sorted) >= shortlist_size:
        return archived_sorted[:shortlist_size]

    selected = list(archived_sorted)
    remaining = [c for c in fallback if c.reaction_total > 0 and not c.archived]
    buckets: list[list[MonthlyCandidate]] = [
        sorted([c for c in remaining if c.reaction_total >= 4], key=rank_key),
        sorted([c for c in remaining if c.reaction_total == 3], key=rank_key),
        sorted([c for c in remaining if c.reaction_total == 2], key=rank_key),
        sorted([c for c in remaining if c.reaction_total == 1], key=rank_key),
    ]
    for bucket in buckets:
        for candidate in bucket:
            if len(selected) >= shortlist_size:
                break
            selected.append(candidate)
        if len(selected) >= shortlist_size:
            break
    return sorted(selected, key=rank_key)


def load_month_candidates(
    conn: sqlite3.Connection, chat_id: int, start_iso: str, end_iso: str
) -> tuple[list[MonthlyCandidate], list[MonthlyCandidate]]:
    rows = conn.execute(
        """
        SELECT m.chat_id, m.message_id, m.date_utc, m.reply_count, m.archive_state,
               m.archive_reason,
               COALESCE((
                   SELECT SUM(r.count) FROM reaction_counts r
                   WHERE r.chat_id = m.chat_id AND r.message_id = m.message_id
               ), 0) AS reaction_total
        FROM messages m
        WHERE m.chat_id = ? AND m.date_utc IS NOT NULL
          AND m.date_utc >= ? AND m.date_utc < ?
        """,
        (chat_id, start_iso, end_iso),
    ).fetchall()
    archived: list[MonthlyCandidate] = []
    fallback: list[MonthlyCandidate] = []
    for row in rows:
        candidate = MonthlyCandidate(
            chat_id=int(row["chat_id"]),
            message_id=int(row["message_id"]),
            date_iso=str(row["date_utc"]),
            reaction_total=int(row["reaction_total"]),
            reply_count=int(row["reply_count"]),
            archived=row["archive_state"] == "archived",
            archive_reason=row["archive_reason"],
        )
        if candidate.archived:
            archived.append(candidate)
        elif candidate.reaction_total > 0:
            fallback.append(candidate)
    return archived, fallback
