"""Persistenza comune dei sondaggi nativi Telegram.

Salva solo ID del sondaggio, opzioni/candidati associati e conteggi
aggregati. Non vengono mai salvati ID di votanti.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from .models import PollSnapshot, SentPoll
from .timeutil import to_iso


def insert_poll(
    conn: sqlite3.Connection,
    *,
    sent: SentPoll,
    chat_id: int,
    kind: str,
    ref_id: int,
    question: str,
    options_meta: list[dict],
    created_at: datetime,
    close_at: datetime,
) -> int:
    cur = conn.execute(
        """
        INSERT INTO polls
            (poll_id, chat_id, message_id, kind, ref_id, question, options_json,
             created_at_utc, close_at_utc, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open')
        """,
        (
            sent.poll_id,
            chat_id,
            sent.message_id,
            kind,
            ref_id,
            question,
            json.dumps(options_meta),
            to_iso(created_at),
            to_iso(close_at),
        ),
    )
    return int(cur.lastrowid)


def get_poll_by_poll_id(conn: sqlite3.Connection, poll_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM polls WHERE poll_id = ?", (poll_id,)
    ).fetchone()


def get_poll(conn: sqlite3.Connection, poll_row_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM polls WHERE id = ?", (poll_row_id,)).fetchone()


def get_options(poll_row: sqlite3.Row) -> list[dict[str, Any]]:
    try:
        raw = json.loads(poll_row["options_json"])
    except (ValueError, TypeError):
        return []
    return raw if isinstance(raw, list) else []


def _counts_payload(options: list[dict], option_counts: tuple[int, ...] | list[int]) -> list[dict]:
    counts: list[dict] = []
    for idx, meta in enumerate(options):
        value = int(option_counts[idx]) if idx < len(option_counts) else 0
        counts.append(
            {
                "label": str(meta.get("label", chr(ord("A") + idx))),
                "voter_count": max(0, value),
            }
        )
    return counts


def update_poll_snapshot(
    conn: sqlite3.Connection, poll_id: str, snapshot: PollSnapshot
) -> None:
    row = get_poll_by_poll_id(conn, poll_id)
    if row is None:
        return
    options = get_options(row)
    counts = _counts_payload(options, snapshot.option_counts)
    conn.execute(
        """
        UPDATE polls
        SET counts_json = ?, total_voters = ?, is_closed = ?
        WHERE poll_id = ?
        """,
        (
            json.dumps(counts),
            int(snapshot.total_voters),
            1 if snapshot.is_closed else 0,
            poll_id,
        ),
    )


def mark_poll_closed(
    conn: sqlite3.Connection,
    poll_row_id: int,
    option_counts: tuple[int, ...] | list[int],
    total_voters: int,
    closed_at: datetime,
) -> None:
    row = get_poll(conn, poll_row_id)
    if row is None:
        return
    options = get_options(row)
    counts = _counts_payload(options, option_counts)
    conn.execute(
        """
        UPDATE polls
        SET counts_json = ?, total_voters = ?, is_closed = 1,
            status = 'closed', closed_at_utc = ?
        WHERE id = ?
        """,
        (
            json.dumps(counts),
            int(total_voters),
            to_iso(closed_at),
            poll_row_id,
        ),
    )


def get_counts(poll_row: sqlite3.Row) -> list[dict]:
    """Conteggi aggregati allineati alle opzioni (zero se non ancora noti)."""
    options = get_options(poll_row)
    raw = poll_row["counts_json"]
    if raw:
        try:
            stored = json.loads(raw)
        except (ValueError, TypeError):
            stored = None
        if isinstance(stored, list):
            by_label = {
                str(item.get("label")): int(item.get("voter_count", 0))
                for item in stored
                if isinstance(item, dict)
            }
            result: list[dict] = []
            for idx, meta in enumerate(options):
                label = str(meta.get("label", chr(ord("A") + idx)))
                result.append(
                    {
                        "label": label,
                        "voter_count": max(0, by_label.get(label, 0)),
                    }
                )
            return result
    return _counts_payload(options, ())


def due_open_polls(conn: sqlite3.Connection, now_iso: str) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM polls
        WHERE status = 'open' AND (close_at_utc <= ? OR is_closed = 1)
        ORDER BY close_at_utc, id
        """,
        (now_iso,),
    ).fetchall()


def list_open_polls(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM polls WHERE status = 'open' ORDER BY close_at_utc, id"
    ).fetchall()


def list_recent_closed_polls(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT * FROM polls WHERE status = 'closed'
        ORDER BY closed_at_utc DESC, id DESC LIMIT ?
        """,
        (limit,),
    ).fetchall()
