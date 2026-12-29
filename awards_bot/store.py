"""Persistenza di metadati, reaction, risposte e stato di archiviazione.

Nessuna funzione di questo modulo riceve o salva testi, caption, nomi,
username o payload Telegram completi.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from .models import MessageEvent
from .timeutil import to_iso

ARCHIVE_FIELDS = frozenset(
    {
        "archive_state",
        "archive_reason",
        "archive_requested_at",
        "archive_started_at",
        "archive_plan_json",
        "archive_header_id",
        "archive_marker_id",
        "archive_candidate_id",
        "archive_posts_json",
        "archive_context_complete",
        "archive_error_code",
        "archived_at",
        "date_utc",
        "topic_id",
        "reply_to_message_id",
    }
)


@dataclass(frozen=True)
class MessageRecord:
    chat_id: int
    message_id: int
    date_utc: str | None
    topic_id: int | None
    reply_to_message_id: int | None
    reply_count: int
    observed: int
    first_seen_at: str
    archive_state: str
    archive_reason: str | None
    archive_requested_at: str | None
    archive_started_at: str | None
    archive_plan_json: str | None
    archive_header_id: int | None
    archive_marker_id: int | None
    archive_candidate_id: int | None
    archive_posts_json: str | None
    archive_context_complete: int | None
    archive_error_code: str | None
    archived_at: str | None

    @property
    def date(self) -> datetime | None:
        if not self.date_utc:
            return None
        from .timeutil import from_iso

        return from_iso(self.date_utc)

    @property
    def posts(self) -> dict[int, int]:
        if not self.archive_posts_json:
            return {}
        try:
            raw = json.loads(self.archive_posts_json)
        except (ValueError, TypeError):
            return {}
        if not isinstance(raw, dict):
            return {}
        result: dict[int, int] = {}
        for key, value in raw.items():
            try:
                result[int(key)] = int(value)
            except (TypeError, ValueError):
                continue
        return result


def _to_message(row: sqlite3.Row | None) -> MessageRecord | None:
    if row is None:
        return None
    return MessageRecord(**{key: row[key] for key in row.keys()})


def mark_update_processed(conn: sqlite3.Connection, update_id: int, now_iso: str) -> bool:
    """Registra l'update_id; restituisce False se era già stato elaborato."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO processed_updates (update_id, processed_at) VALUES (?, ?)",
        (update_id, now_iso),
    )
    return cur.rowcount == 1


def record_bot_message(
    conn: sqlite3.Connection, chat_id: int, message_id: int, now_iso: str
) -> None:
    """Ricorda un messaggio inviato dal bot, così reaction e nomine lo ignorano."""
    conn.execute(
        """
        INSERT OR IGNORE INTO bot_messages (chat_id, message_id, created_at_utc)
        VALUES (?, ?, ?)
        """,
        (int(chat_id), int(message_id), now_iso),
    )


def is_bot_message(conn: sqlite3.Connection, chat_id: int, message_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM bot_messages WHERE chat_id = ? AND message_id = ?",
        (int(chat_id), int(message_id)),
    ).fetchone()
    return row is not None


def get_message(
    conn: sqlite3.Connection, chat_id: int, message_id: int
) -> MessageRecord | None:
    row = conn.execute(
        "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    return _to_message(row)


def ensure_placeholder(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int,
    now_iso: str,
    *,
    date_utc: datetime | None = None,
    topic_id: int | None = None,
    reply_to_message_id: int | None = None,
) -> None:
    """Crea un segnaposto non osservato se il messaggio non è noto."""
    conn.execute(
        """
        INSERT OR IGNORE INTO messages
            (chat_id, message_id, date_utc, topic_id, reply_to_message_id, observed, first_seen_at)
        VALUES (?, ?, ?, ?, ?, 0, ?)
        """,
        (
            chat_id,
            message_id,
            to_iso(date_utc) if date_utc is not None else None,
            topic_id,
            reply_to_message_id,
            now_iso,
        ),
    )
    # Completa i metadati forniti dal payload corrente (es. /nomina) solo se mancanti.
    if date_utc is not None:
        conn.execute(
            """
            UPDATE messages SET date_utc = ?
            WHERE chat_id = ? AND message_id = ? AND date_utc IS NULL
            """,
            (to_iso(date_utc), chat_id, message_id),
        )
    if topic_id is not None:
        conn.execute(
            """
            UPDATE messages SET topic_id = ?
            WHERE chat_id = ? AND message_id = ? AND topic_id IS NULL
            """,
            (topic_id, chat_id, message_id),
        )
    if reply_to_message_id is not None:
        conn.execute(
            """
            UPDATE messages SET reply_to_message_id = ?
            WHERE chat_id = ? AND message_id = ? AND reply_to_message_id IS NULL
            """,
            (reply_to_message_id, chat_id, message_id),
        )


def upsert_observed_message(
    conn: sqlite3.Connection, event: MessageEvent, now_iso: str
) -> None:
    date_iso = to_iso(event.date_utc) if event.date_utc is not None else None
    conn.execute(
        """
        INSERT INTO messages
            (chat_id, message_id, date_utc, topic_id, reply_to_message_id, observed, first_seen_at)
        VALUES (?, ?, ?, ?, ?, 1, ?)
        ON CONFLICT(chat_id, message_id) DO UPDATE SET
            date_utc = COALESCE(messages.date_utc, excluded.date_utc),
            topic_id = COALESCE(excluded.topic_id, messages.topic_id),
            reply_to_message_id = COALESCE(messages.reply_to_message_id, excluded.reply_to_message_id),
            observed = 1
        """,
        (
            event.chat_id,
            event.message_id,
            date_iso,
            event.topic_id,
            event.reply_to_message_id,
            now_iso,
        ),
    )


def increment_reply_count(
    conn: sqlite3.Connection, chat_id: int, parent_message_id: int, now_iso: str
) -> None:
    ensure_placeholder(conn, chat_id, parent_message_id, now_iso)
    conn.execute(
        """
        UPDATE messages SET reply_count = reply_count + 1
        WHERE chat_id = ? AND message_id = ?
        """,
        (chat_id, parent_message_id),
    )


def apply_reaction_delta(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int,
    old_keys: Iterable[str],
    new_keys: Iterable[str],
) -> int:
    """Applica la differenza tra reaction precedenti e nuove di un utente."""
    old_counter = Counter(old_keys)
    new_counter = Counter(new_keys)
    for key in sorted(set(old_counter) | set(new_counter)):
        delta = new_counter.get(key, 0) - old_counter.get(key, 0)
        if delta == 0:
            continue
        row = conn.execute(
            """
            SELECT count FROM reaction_counts
            WHERE chat_id = ? AND message_id = ? AND emoji_key = ?
            """,
            (chat_id, message_id, key),
        ).fetchone()
        current = int(row["count"]) if row else 0
        updated = max(0, current + delta)
        if updated == 0:
            conn.execute(
                """
                DELETE FROM reaction_counts
                WHERE chat_id = ? AND message_id = ? AND emoji_key = ?
                """,
                (chat_id, message_id, key),
            )
        elif row is None:
            conn.execute(
                """
                INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count)
                VALUES (?, ?, ?, ?)
                """,
                (chat_id, message_id, key, updated),
            )
        else:
            conn.execute(
                """
                UPDATE reaction_counts SET count = ?
                WHERE chat_id = ? AND message_id = ? AND emoji_key = ?
                """,
                (updated, chat_id, message_id, key),
            )
    return total_reactions(conn, chat_id, message_id)


def replace_reaction_counts(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int,
    counts: Iterable[tuple[str, int]],
) -> int:
    """Sostituisce i conteggi con il valore aggregato ricevuto da Telegram."""
    aggregated: dict[str, int] = {}
    for key, count in counts:
        try:
            value = int(count)
        except (TypeError, ValueError):
            continue
        if value > 0:
            aggregated[key] = aggregated.get(key, 0) + value
    conn.execute(
        "DELETE FROM reaction_counts WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    )
    for key, value in aggregated.items():
        conn.execute(
            """
            INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count)
            VALUES (?, ?, ?, ?)
            """,
            (chat_id, message_id, key, value),
        )
    return sum(aggregated.values())


def total_reactions(conn: sqlite3.Connection, chat_id: int, message_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(count), 0) AS total FROM reaction_counts WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    return int(row["total"]) if row else 0


def request_archive(
    conn: sqlite3.Connection,
    chat_id: int,
    message_id: int,
    reason: str,
    now_iso: str,
    *,
    allow_failed: bool = True,
) -> str:
    """Imposta lo stato a pending se archiviabile; restituisce lo stato corrente."""
    row = conn.execute(
        "SELECT archive_state FROM messages WHERE chat_id = ? AND message_id = ?",
        (chat_id, message_id),
    ).fetchone()
    if row is None:
        ensure_placeholder(conn, chat_id, message_id, now_iso)
        state = "pending"
        conn.execute(
            """
            UPDATE messages
            SET archive_state = 'pending', archive_reason = ?,
                archive_requested_at = ?, archive_error_code = NULL
            WHERE chat_id = ? AND message_id = ?
            """,
            (reason, now_iso, chat_id, message_id),
        )
        return state
    state = str(row["archive_state"])
    if state == "pending":
        return state
    if state in ("archived", "voting", "rejected", "sending"):
        return state
    if state == "none":
        conn.execute(
            """
            UPDATE messages
            SET archive_state = 'pending', archive_reason = ?,
                archive_requested_at = ?, archive_error_code = NULL,
                archive_plan_json = NULL, archive_header_id = NULL,
                archive_marker_id = NULL, archive_candidate_id = NULL,
                archive_posts_json = NULL, archive_context_complete = NULL,
                archive_started_at = NULL, archived_at = NULL
            WHERE chat_id = ? AND message_id = ?
            """,
            (reason, now_iso, chat_id, message_id),
        )
        return "pending"
    if state == "failed" and allow_failed:
        # Conserva i passi già pubblicati nel canale (linea di apertura,
        # piano di contesto, inoltri parziali) per riprendere senza duplicati.
        conn.execute(
            """
            UPDATE messages
            SET archive_state = 'pending', archive_reason = ?,
                archive_requested_at = ?, archive_error_code = NULL,
                archived_at = NULL
            WHERE chat_id = ? AND message_id = ?
            """,
            (reason, now_iso, chat_id, message_id),
        )
        return "pending"
    return state


def update_archive_fields(
    conn: sqlite3.Connection, chat_id: int, message_id: int, **fields: Any
) -> None:
    invalid = set(fields) - ARCHIVE_FIELDS
    if invalid:
        raise ValueError(f"Campi archivio non ammessi: {sorted(invalid)}")
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = list(fields.values())
    values.extend([chat_id, message_id])
    conn.execute(
        f"UPDATE messages SET {assignments} WHERE chat_id = ? AND message_id = ?",
        values,
    )


def pending_archive_messages(
    conn: sqlite3.Connection, limit: int = 50
) -> list[tuple[int, int]]:
    rows = conn.execute(
        """
        SELECT chat_id, message_id FROM messages
        WHERE archive_state = 'pending'
        ORDER BY archive_requested_at, message_id
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [(int(r["chat_id"]), int(r["message_id"])) for r in rows]


def get_temporal_neighbors(
    conn: sqlite3.Connection,
    chat_id: int,
    candidate: MessageRecord,
    *,
    before: int,
    after: int,
    window_seconds: int,
) -> tuple[list[MessageRecord], list[MessageRecord]]:
    """Messaggi osservati vicini, nello stesso topic e nella finestra temporale."""
    if candidate.date is None:
        return [], []
    from datetime import timedelta

    from .timeutil import to_iso

    cand_date = candidate.date
    start = to_iso(cand_date - timedelta(seconds=window_seconds))
    end = to_iso(cand_date + timedelta(seconds=window_seconds))
    cand_iso = to_iso(cand_date)

    before_rows: list[sqlite3.Row] = []
    if before > 0:
        before_rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE chat_id = ? AND observed = 1 AND message_id != ?
              AND date_utc IS NOT NULL
              AND topic_id IS ?
              AND date_utc >= ? AND date_utc <= ?
              AND (date_utc < ? OR (date_utc = ? AND message_id < ?))
            ORDER BY date_utc DESC, message_id DESC
            LIMIT ?
            """,
            (
                chat_id,
                candidate.message_id,
                candidate.topic_id,
                start,
                end,
                cand_iso,
                cand_iso,
                candidate.message_id,
                before,
            ),
        ).fetchall()

    after_rows: list[sqlite3.Row] = []
    if after > 0:
        after_rows = conn.execute(
            """
            SELECT * FROM messages
            WHERE chat_id = ? AND observed = 1 AND message_id != ?
              AND date_utc IS NOT NULL
              AND topic_id IS ?
              AND date_utc >= ? AND date_utc <= ?
              AND (date_utc > ? OR (date_utc = ? AND message_id > ?))
            ORDER BY date_utc ASC, message_id ASC
            LIMIT ?
            """,
            (
                chat_id,
                candidate.message_id,
                candidate.topic_id,
                start,
                end,
                cand_iso,
                cand_iso,
                candidate.message_id,
                after,
            ),
        ).fetchall()

    before_msgs = [m for r in before_rows if (m := _to_message(r)) is not None]
    after_msgs = [m for r in after_rows if (m := _to_message(r)) is not None]
    return before_msgs, after_msgs
