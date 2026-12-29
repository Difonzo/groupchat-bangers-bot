"""Connessione SQLite, schema e transazioni.

Un solo processo usa il database; le transazioni sono esplicite
(BEGIN IMMEDIATE / COMMIT) e serializzate da un lock rientrante.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_updates (
    update_id INTEGER PRIMARY KEY,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    date_utc TEXT,
    topic_id INTEGER,
    reply_to_message_id INTEGER,
    reply_count INTEGER NOT NULL DEFAULT 0,
    observed INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT NOT NULL,
    archive_state TEXT NOT NULL DEFAULT 'none',
    archive_reason TEXT,
    archive_requested_at TEXT,
    archive_started_at TEXT,
    archive_plan_json TEXT,
    archive_header_id INTEGER,
    archive_marker_id INTEGER,
    archive_candidate_id INTEGER,
    archive_posts_json TEXT,
    archive_context_complete INTEGER,
    archive_error_code TEXT,
    archived_at TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_date ON messages(date_utc);
CREATE INDEX IF NOT EXISTS idx_messages_archive_state ON messages(archive_state);

CREATE TABLE IF NOT EXISTS reaction_counts (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    emoji_key TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (count > 0),
    PRIMARY KEY (chat_id, message_id, emoji_key),
    FOREIGN KEY (chat_id, message_id) REFERENCES messages (chat_id, message_id)
        ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS bot_messages (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    created_at_utc TEXT NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE TABLE IF NOT EXISTS banger_votes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    poll_id TEXT,
    poll_message_id INTEGER,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    finalized_at_utc TEXT,
    error_code TEXT,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_banger_votes_status ON banger_votes(status);

CREATE TABLE IF NOT EXISTS nomination_usage (
    month_key TEXT NOT NULL,
    user_hash TEXT NOT NULL,
    used INTEGER NOT NULL CHECK (used >= 0),
    updated_at_utc TEXT NOT NULL,
    PRIMARY KEY (month_key, user_hash)
);

CREATE TABLE IF NOT EXISTS monthly_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    status TEXT NOT NULL,
    shortlist_json TEXT,
    ranking_channel_message_id INTEGER,
    result_channel_message_id INTEGER,
    poll_id TEXT,
    poll_message_id INTEGER,
    tiebreak_poll_id TEXT,
    tiebreak_poll_message_id INTEGER,
    winner_chat_id INTEGER,
    winner_message_id INTEGER,
    results_json TEXT,
    error_code TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    finalized_at_utc TEXT,
    UNIQUE (year, month)
);

CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_id TEXT NOT NULL UNIQUE,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL,
    question TEXT NOT NULL,
    options_json TEXT NOT NULL,
    created_at_utc TEXT NOT NULL,
    close_at_utc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    counts_json TEXT,
    total_voters INTEGER,
    is_closed INTEGER NOT NULL DEFAULT 0,
    closed_at_utc TEXT
);
CREATE INDEX IF NOT EXISTS idx_polls_status_close ON polls(status, close_at_utc);
CREATE INDEX IF NOT EXISTS idx_polls_ref ON polls(kind, ref_id);

CREATE TABLE IF NOT EXISTS manual_polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    question TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL,
    options_json TEXT NOT NULL,
    listing_channel_message_id INTEGER,
    result_channel_message_id INTEGER,
    poll_id TEXT,
    poll_message_id INTEGER,
    tiebreak_poll_id TEXT,
    tiebreak_poll_message_id INTEGER,
    winner_chat_id INTEGER,
    winner_message_id INTEGER,
    winner_label TEXT,
    results_json TEXT,
    error_code TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    finalized_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS tournaments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    year INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL,
    bracket_size INTEGER NOT NULL DEFAULT 0,
    participant_count INTEGER NOT NULL DEFAULT 0,
    intro_channel_message_id INTEGER,
    champion_chat_id INTEGER,
    champion_message_id INTEGER,
    note TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    completed_at_utc TEXT
);

CREATE TABLE IF NOT EXISTS tournament_participants (
    tournament_id INTEGER NOT NULL,
    seed INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    source_month INTEGER,
    PRIMARY KEY (tournament_id, seed),
    UNIQUE (tournament_id, chat_id, message_id),
    FOREIGN KEY (tournament_id) REFERENCES tournaments (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tournament_rounds (
    tournament_id INTEGER NOT NULL,
    round_no INTEGER NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at_utc TEXT,
    close_at_utc TEXT,
    PRIMARY KEY (tournament_id, round_no),
    FOREIGN KEY (tournament_id) REFERENCES tournaments (id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS tournament_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tournament_id INTEGER NOT NULL,
    round_no INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    seed_a INTEGER,
    seed_b INTEGER,
    status TEXT NOT NULL,
    intro_channel_message_id INTEGER,
    poll_id TEXT,
    poll_message_id INTEGER,
    tiebreak_poll_id TEXT,
    tiebreak_poll_message_id INTEGER,
    winner_seed INTEGER,
    results_json TEXT,
    error_code TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL,
    UNIQUE (tournament_id, round_no, slot),
    FOREIGN KEY (tournament_id) REFERENCES tournaments (id) ON DELETE CASCADE
);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            self.path, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA busy_timeout = 5000")
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
        self._conn.executescript(SCHEMA)
        # Migrazioni di pulizia: funzioni/anteprime rimosse dalle versioni precedenti.
        self._conn.execute("DROP TABLE IF EXISTS reminders")
        self._conn.execute("DROP TABLE IF EXISTS message_previews")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Transazione esplicita; in caso di errore esegue rollback."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Accesso in lettura serializzato (nessuna transazione esplicita)."""
        with self._lock:
            yield self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()
