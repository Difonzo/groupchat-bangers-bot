"""Pulizia automatica dei metadati oltre la retention configurata."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Settings
from .db import Database
from .timeutil import add_months, to_iso

logger = logging.getLogger(__name__)

OPEN_TOURNAMENT_STATUSES = ("active", "awaiting_admin")
NON_TERMINAL_MONTHLY_STATUSES = (
    "building",
    "publishing",
    "creating_poll",
    "poll_open",
    "tiebreak_pending",
    "creating_tiebreak",
    "tiebreak_open",
    "awaiting_admin",
    "no_poll",  # verrà gestita sotto: no_poll è terminale ma innocuo
)


@dataclass(frozen=True)
class CleanupReport:
    messages_deleted: int = 0
    processed_updates_deleted: int = 0
    reminders_deleted: int = 0
    polls_deleted: int = 0
    monthly_runs_deleted: int = 0
    tournaments_deleted: int = 0
    manual_polls_deleted: int = 0


class RetentionService:
    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def _protected_message_ids(self, conn: sqlite3.Connection) -> set[tuple[int, int]]:
        protected: set[tuple[int, int]] = set()
        # Candidati di procedure mensili non concluse (inclusi casi in attesa admin).
        runs = conn.execute(
            """
            SELECT shortlist_json FROM monthly_runs
            WHERE status NOT IN ('resolved', 'no_poll', 'failed')
            """
        ).fetchall()
        for run in runs:
            try:
                data = json.loads(run["shortlist_json"] or "[]")
            except (ValueError, TypeError):
                data = []
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        try:
                            protected.add((int(item["chat_id"]), int(item["message_id"])))
                        except (KeyError, TypeError, ValueError):
                            pass
        # Partecipanti a tornei aperti o in attesa di amministratore.
        rows = conn.execute(
            """
            SELECT tp.chat_id, tp.message_id
            FROM tournament_participants tp
            JOIN tournaments t ON t.id = tp.tournament_id
            WHERE t.status IN ('active', 'awaiting_admin')
            """
        ).fetchall()
        for row in rows:
            protected.add((int(row["chat_id"]), int(row["message_id"])))
        # Candidati di sondaggi ancora aperti.
        polls = conn.execute("SELECT options_json FROM polls WHERE status = 'open'").fetchall()
        for poll in polls:
            try:
                options = json.loads(poll["options_json"] or "[]")
            except (ValueError, TypeError):
                options = []
            if isinstance(options, list):
                for item in options:
                    if isinstance(item, dict) and "chat_id" in item and "message_id" in item:
                        try:
                            protected.add((int(item["chat_id"]), int(item["message_id"])))
                        except (TypeError, ValueError):
                            pass
        # Candidati di sondaggi manuali non conclusi (inclusi quelli in attesa admin).
        manuals = conn.execute(
            """
            SELECT options_json FROM manual_polls
            WHERE status NOT IN ('resolved', 'failed')
            """
        ).fetchall()
        for manual in manuals:
            try:
                options = json.loads(manual["options_json"] or "[]")
            except (ValueError, TypeError):
                options = []
            if isinstance(options, list):
                for item in options:
                    if isinstance(item, dict) and "chat_id" in item and "message_id" in item:
                        try:
                            protected.add((int(item["chat_id"]), int(item["message_id"])))
                        except (TypeError, ValueError):
                            pass
        return protected

    def cleanup(self, now: datetime, *, processed_updates_days: int = 7) -> CleanupReport:
        now_iso = to_iso(now)
        cutoff_iso = to_iso(add_months(now, -self.settings.metadata_retention_months))
        updates_cutoff_iso = to_iso(now - timedelta(days=processed_updates_days))
        with self.db.transaction() as conn:
            protected = self._protected_message_ids(conn)
            candidates = conn.execute(
                """
                SELECT chat_id, message_id FROM messages
                WHERE COALESCE(date_utc, first_seen_at) < ?
                """,
                (cutoff_iso,),
            ).fetchall()
            delete_ids = [
                (int(r["chat_id"]), int(r["message_id"]))
                for r in candidates
                if (int(r["chat_id"]), int(r["message_id"])) not in protected
            ]
            for chat_id, message_id in delete_ids:
                conn.execute(
                    "DELETE FROM messages WHERE chat_id = ? AND message_id = ?",
                    (chat_id, message_id),
                )
            messages_deleted = len(delete_ids)

            cur = conn.execute(
                "DELETE FROM processed_updates WHERE processed_at < ?",
                (updates_cutoff_iso,),
            )
            processed_deleted = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM reminders
                WHERE status IN ('sent', 'cancelled', 'expired', 'failed')
                  AND COALESCE(sent_at_utc, cancelled_at_utc, due_at_utc) < ?
                """,
                (cutoff_iso,),
            )
            reminders_deleted = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM polls
                WHERE status IN ('closed', 'error') AND close_at_utc < ?
                """,
                (cutoff_iso,),
            )
            polls_deleted = cur.rowcount

            # Risultati mensili conclusi e non più necessari a tornei aperti.
            old_runs = conn.execute(
                """
                SELECT id, year FROM monthly_runs
                WHERE status IN ('resolved', 'no_poll', 'failed')
                  AND COALESCE(finalized_at_utc, updated_at_utc) < ?
                """,
                (cutoff_iso,),
            ).fetchall()
            runs_deleted = 0
            for run in old_runs:
                # Se esiste un torneo dello stesso anno ancora in corso, i
                # risultati mensili restano necessari.
                open_tournament = conn.execute(
                    """
                    SELECT 1 FROM tournaments
                    WHERE year = ? AND status IN ('active', 'awaiting_admin')
                    """,
                    (int(run["year"]),),
                ).fetchone()
                if open_tournament is not None:
                    continue
                conn.execute("DELETE FROM monthly_runs WHERE id = ?", (int(run["id"]),))
                runs_deleted += 1

            cur = conn.execute(
                """
                DELETE FROM tournaments
                WHERE status IN ('completed', 'not_held')
                  AND COALESCE(completed_at_utc, updated_at_utc) < ?
                """,
                (cutoff_iso,),
            )
            tournaments_deleted = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM manual_polls
                WHERE status IN ('resolved', 'failed')
                  AND COALESCE(finalized_at_utc, updated_at_utc) < ?
                """,
                (cutoff_iso,),
            )
            manual_polls_deleted = cur.rowcount

        logger.info(
            "Pulizia retention completata: messaggi=%s update=%s promemoria=%s sondaggi=%s run=%s tornei=%s manuali=%s",
            messages_deleted,
            processed_deleted,
            reminders_deleted,
            polls_deleted,
            runs_deleted,
            tournaments_deleted,
            manual_polls_deleted,
        )
        return CleanupReport(
            messages_deleted=messages_deleted,
            processed_updates_deleted=processed_deleted,
            reminders_deleted=reminders_deleted,
            polls_deleted=polls_deleted,
            monthly_runs_deleted=runs_deleted,
            tournaments_deleted=tournaments_deleted,
            manual_polls_deleted=manual_polls_deleted,
        )
