"""Voto segreto nel canale per confermare i candidati banger automatici."""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Awaitable, Callable

from .config import Settings
from .db import Database
from .gateway import Gateway
from .models import GatewayError
from .polls import (
    due_open_polls,
    get_counts,
    get_poll_by_poll_id,
    insert_poll,
    mark_poll_closed,
)
from .store import get_message, update_archive_fields
from .timeutil import ensure_utc, to_iso

logger = logging.getLogger(__name__)

NotifyAdmins = Callable[[str], Awaitable[None]]

BANGER_QUESTION = "È un banger?"
BANGER_OPTIONS = ("Sì", "No")

_VOTE_FIELDS = frozenset(
    {
        "status",
        "poll_id",
        "poll_message_id",
        "updated_at_utc",
        "finalized_at_utc",
        "error_code",
    }
)


class BangerVoteService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        clock: Callable[[], datetime],
        notify_admins: NotifyAdmins,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.clock = clock
        self.notify_admins = notify_admins

    # ------------------------------------------------------------------ helpers
    def _get_vote(self, vote_id: int) -> sqlite3.Row | None:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT * FROM banger_votes WHERE id = ?", (vote_id,)
            ).fetchone()

    def _update(self, vote_id: int, **fields) -> None:
        invalid = set(fields) - _VOTE_FIELDS
        if invalid:
            raise ValueError(f"Campi banger_votes non ammessi: {sorted(invalid)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = list(fields.values()) + [vote_id]
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE banger_votes SET {assignments} WHERE id = ?", values
            )

    # -------------------------------------------------------------------- tick
    async def tick(self, now: datetime) -> None:
        now = ensure_utc(now)
        await self._ensure_pending(now)
        await self._recover_stuck(now)
        await self._process_pending(now)
        await self._check_early_approvals(now)
        await self._close_due_polls(now)
        await self._retry_rejections(now)
        await self._cleanup_approved_polls(now)

    async def _ensure_pending(self, now: datetime) -> None:
        now_iso = to_iso(now)
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT m.chat_id, m.message_id
                FROM messages m
                LEFT JOIN banger_votes v
                  ON v.chat_id = m.chat_id AND v.message_id = m.message_id
                WHERE m.archive_state = 'voting' AND v.id IS NULL
                ORDER BY m.message_id
                """
            ).fetchall()
            for row in rows:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO banger_votes
                        (chat_id, message_id, status, created_at_utc, updated_at_utc)
                    VALUES (?, ?, 'publishing', ?, ?)
                    """,
                    (
                        int(row["chat_id"]),
                        int(row["message_id"]),
                        now_iso,
                        now_iso,
                    ),
                )

    async def _recover_stuck(self, now: datetime) -> None:
        now_iso = to_iso(now)
        stuck_ids: list[int] = []
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT id FROM banger_votes
                WHERE status = 'creating_poll' AND poll_id IS NULL
                ORDER BY id
                """
            ).fetchall()
            for row in rows:
                vote_id = int(row["id"])
                conn.execute(
                    """
                    UPDATE banger_votes
                    SET status = 'failed', error_code = 'poll_creation_interrupted',
                        updated_at_utc = ?
                    WHERE id = ?
                    """,
                    (now_iso, vote_id),
                )
                stuck_ids.append(vote_id)
        for vote_id in stuck_ids:
            await self.notify_admins(
                f"Voto banger #{vote_id}: creazione interrotta da un riavvio: serve un admin"
            )

    async def _process_pending(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM banger_votes WHERE status = 'publishing' ORDER BY id"
            ).fetchall()
        for row in rows:
            vote_id = int(row["id"])
            try:
                await self._create_poll(vote_id, now)
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore voto banger: %s", type(exc).__name__)

    async def _create_poll(self, vote_id: int, now: datetime) -> None:
        vote = self._get_vote(vote_id)
        if vote is None or vote["status"] != "publishing":
            return
        now_iso = to_iso(now)
        self._update(vote_id, status="creating_poll", updated_at_utc=now_iso)
        channel_id = self.settings.private_channel_id
        try:
            sent = await self.gateway.send_poll(
                channel_id, BANGER_QUESTION, list(BANGER_OPTIONS)
            )
        except GatewayError as exc:
            logger.warning("Creazione voto banger fallita: codice=%s", exc.code)
            if exc.retryable:
                self._update(
                    vote_id, status="publishing", updated_at_utc=now_iso
                )
                return
            self._update(
                vote_id,
                status="failed",
                error_code=exc.code,
                updated_at_utc=now_iso,
            )
            await self.notify_admins(
                f"Voto banger #{vote_id} non pubblicato (codice {exc.code}): serve un admin"
            )
            return
        close_at = now + timedelta(hours=self.settings.banger_vote_hours)
        options_meta = [{"label": label} for label in BANGER_OPTIONS]
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="banger",
                ref_id=vote_id,
                question=BANGER_QUESTION,
                options_meta=options_meta,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE banger_votes
                SET status = 'poll_open', poll_id = ?, poll_message_id = ?,
                    updated_at_utc = ?, error_code = NULL
                WHERE id = ? AND status = 'creating_poll'
                """,
                (sent.poll_id, sent.message_id, now_iso, vote_id),
            )
        logger.info("Voto banger creato")

    # ------------------------------------------------------------ close / decide
    async def on_poll_update(self, poll_id: str, now: datetime) -> None:
        now = ensure_utc(now)
        with self.db.read() as conn:
            poll_row = get_poll_by_poll_id(conn, poll_id)
        if (
            poll_row is None
            or str(poll_row["kind"]) != "banger"
            or poll_row["status"] != "open"
            or poll_row["is_closed"]
        ):
            return
        if not self._has_early_decision(poll_row):
            return
        try:
            await self._close_poll(poll_row, now)
            await self._retry_rejections(now)
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Errore decisione anticipata voto banger: %s",
                type(exc).__name__,
            )

    def _has_early_decision(self, poll_row: sqlite3.Row) -> bool:
        counts = get_counts(poll_row)
        by_label = {
            str(item["label"]): int(item["voter_count"]) for item in counts
        }
        return (
            by_label.get("Sì", 0) >= self.settings.banger_approval_votes
            or by_label.get("No", 0) >= self.settings.banger_rejection_votes
        )

    async def _check_early_approvals(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM polls
                WHERE kind = 'banger' AND status = 'open'
                ORDER BY close_at_utc, id
                """
            ).fetchall()
        for poll_row in rows:
            if not self._has_early_decision(poll_row):
                continue
            try:
                await self._close_poll(poll_row, now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore decisione anticipata voto banger: %s",
                    type(exc).__name__,
                )

    async def _close_due_polls(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = due_open_polls(conn, to_iso(now))
        for poll_row in rows:
            if str(poll_row["kind"]) != "banger":
                continue
            try:
                await self._close_poll(poll_row, now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore chiusura voto banger: %s", type(exc).__name__
                )

    async def _close_poll(self, poll_row: sqlite3.Row, now: datetime) -> None:
        if poll_row["is_closed"] and poll_row["counts_json"]:
            counts = get_counts(poll_row)
            option_counts = tuple(int(c["voter_count"]) for c in counts)
            total = int(poll_row["total_voters"] or sum(option_counts))
            with self.db.transaction() as conn:
                mark_poll_closed(
                    conn, int(poll_row["id"]), option_counts, total, now
                )
            with self.db.read() as conn:
                refreshed = conn.execute(
                    "SELECT * FROM polls WHERE id = ?", (int(poll_row["id"]),)
                ).fetchone()
            if refreshed is not None:
                await self._decide(refreshed, now)
            return

        try:
            snapshot = await self.gateway.stop_poll(
                int(poll_row["chat_id"]), int(poll_row["message_id"])
            )
        except GatewayError as exc:
            logger.warning("Chiusura voto banger fallita: codice=%s", exc.code)
            if exc.retryable:
                return
            if exc.code == "already_closed" and poll_row["counts_json"]:
                counts = get_counts(poll_row)
                option_counts = tuple(int(c["voter_count"]) for c in counts)
                total = int(poll_row["total_voters"] or sum(option_counts))
                with self.db.transaction() as conn:
                    mark_poll_closed(
                        conn, int(poll_row["id"]), option_counts, total, now
                    )
                with self.db.read() as conn:
                    refreshed = conn.execute(
                        "SELECT * FROM polls WHERE id = ?", (int(poll_row["id"]),)
                    ).fetchone()
                if refreshed is not None:
                    await self._decide(refreshed, now)
                return
            await self._fail_vote(
                int(poll_row["id"]), int(poll_row["ref_id"]), exc.code, now
            )
            return

        with self.db.transaction() as conn:
            mark_poll_closed(
                conn,
                int(poll_row["id"]),
                snapshot.option_counts,
                snapshot.total_voters,
                now,
            )
        with self.db.read() as conn:
            refreshed = conn.execute(
                "SELECT * FROM polls WHERE id = ?", (int(poll_row["id"]),)
            ).fetchone()
        if refreshed is not None:
            await self._decide(refreshed, now)

    async def _fail_vote(
        self, poll_row_id: int, vote_id: int, code: str, now: datetime
    ) -> None:
        now_iso = to_iso(now)
        with self.db.transaction() as conn:
            vote = conn.execute(
                "SELECT status, error_code FROM banger_votes WHERE id = ?",
                (vote_id,),
            ).fetchone()
            already_failed = (
                vote is not None
                and vote["status"] == "failed"
                and vote["error_code"] == code
            )
            conn.execute(
                "UPDATE polls SET status = 'error' WHERE id = ?",
                (poll_row_id,),
            )
            if not already_failed:
                conn.execute(
                    """
                    UPDATE banger_votes
                    SET status = 'failed', error_code = ?, updated_at_utc = ?
                    WHERE id = ?
                    """,
                    (code, now_iso, vote_id),
                )
        if not already_failed:
            await self.notify_admins(
                f"Voto banger #{vote_id}: chiusura non riuscita (codice {code}): serve un admin"
            )

    async def _decide(self, poll_row: sqlite3.Row, now: datetime) -> None:
        vote_id = int(poll_row["ref_id"])
        vote = self._get_vote(vote_id)
        if vote is None or vote["status"] != "poll_open":
            return
        counts = get_counts(poll_row)
        by_label = {
            str(item["label"]): int(item["voter_count"]) for item in counts
        }
        approved = by_label.get("Sì", 0) > by_label.get("No", 0)
        now_iso = to_iso(now)
        if approved:
            approved_now = False
            with self.db.transaction() as conn:
                cur = conn.execute(
                    """
                    UPDATE banger_votes
                    SET status = 'approved', updated_at_utc = ?,
                        finalized_at_utc = ?, error_code = NULL
                    WHERE id = ? AND status = 'poll_open'
                    """,
                    (now_iso, now_iso, vote_id),
                )
                if cur.rowcount == 1:
                    update_archive_fields(
                        conn,
                        int(vote["chat_id"]),
                        int(vote["message_id"]),
                        archive_state="archived",
                    )
                    approved_now = True
            if approved_now:
                logger.info("Voto banger approvato")
                await self._delete_approved_poll(vote_id, now)
            return
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE banger_votes
                SET status = 'rejecting', updated_at_utc = ?
                WHERE id = ? AND status = 'poll_open'
                """,
                (now_iso, vote_id),
            )

    # ------------------------------------------------------ poll cleanup (approved)
    async def _cleanup_approved_polls(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT id FROM banger_votes
                WHERE status = 'approved' AND poll_message_id IS NOT NULL
                ORDER BY id
                """
            ).fetchall()
        for row in rows:
            try:
                await self._delete_approved_poll(int(row["id"]), now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore eliminazione sondaggio banger: %s",
                    type(exc).__name__,
                )

    async def _delete_approved_poll(self, vote_id: int, now: datetime) -> None:
        vote = self._get_vote(vote_id)
        if (
            vote is None
            or vote["status"] != "approved"
            or vote["poll_message_id"] is None
        ):
            return
        now_iso = to_iso(now)
        channel_id = self.settings.private_channel_id
        try:
            await self.gateway.delete_message(
                channel_id, int(vote["poll_message_id"])
            )
        except GatewayError as exc:
            if exc.code == "message_not_found":
                self._update(
                    vote_id, poll_message_id=None, updated_at_utc=now_iso
                )
                return
            if exc.retryable:
                logger.warning(
                    "Eliminazione sondaggio banger rimandata: codice=%s",
                    exc.code,
                )
                self._update(vote_id, updated_at_utc=now_iso)
                return
            logger.warning(
                "Eliminazione sondaggio banger non riuscita: codice=%s",
                exc.code,
            )
            self._update(vote_id, poll_message_id=None, updated_at_utc=now_iso)
            await self.notify_admins(
                f"Eliminazione sondaggio banger #{vote_id} non riuscita "
                f"(codice {exc.code}): serve un admin"
            )
            return
        self._update(vote_id, poll_message_id=None, updated_at_utc=now_iso)

    # ---------------------------------------------------------------- rejection
    async def _retry_rejections(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM banger_votes WHERE status = 'rejecting' ORDER BY id"
            ).fetchall()
        for row in rows:
            try:
                await self._delete_rejected(int(row["id"]), now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore eliminazione voto banger: %s", type(exc).__name__
                )

    async def _delete_rejected(self, vote_id: int, now: datetime) -> None:
        vote = self._get_vote(vote_id)
        if vote is None or vote["status"] != "rejecting":
            return
        chat_id = int(vote["chat_id"])
        message_id = int(vote["message_id"])
        with self.db.read() as conn:
            message = get_message(conn, chat_id, message_id)
        ids: list[int] = []

        def add_id(value: int | None) -> None:
            if value is None:
                return
            candidate = int(value)
            if candidate not in ids:
                ids.append(candidate)

        add_id(vote["poll_message_id"])
        if message is not None:
            plan: dict = {}
            if message.archive_plan_json:
                try:
                    loaded = json.loads(message.archive_plan_json)
                except (ValueError, TypeError):
                    loaded = None
                if isinstance(loaded, dict):
                    plan = loaded
            add_id(plan.get("note_channel_message_id"))
            for post_id in message.posts.values():
                add_id(post_id)
            add_id(message.archive_header_id)

        channel_id = self.settings.private_channel_id
        failed_codes: list[str] = []
        for channel_msg_id in ids:
            try:
                await self.gateway.delete_message(channel_id, channel_msg_id)
            except GatewayError as exc:
                if exc.code == "message_not_found":
                    continue
                if exc.retryable:
                    self._update(vote_id, updated_at_utc=to_iso(now))
                    return
                failed_codes.append(exc.code)

        now_iso = to_iso(now)
        error_code = failed_codes[0] if failed_codes else None
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE banger_votes
                SET status = 'rejected', updated_at_utc = ?,
                    finalized_at_utc = ?, error_code = ?
                WHERE id = ? AND status = 'rejecting'
                """,
                (now_iso, now_iso, error_code, vote_id),
            )
            update_archive_fields(
                conn, chat_id, message_id, archive_state="rejected"
            )
        if error_code is not None:
            logger.warning(
                "Eliminazione blocco banger incompleta: codice=%s", error_code
            )
            await self.notify_admins(
                f"Eliminazione blocco banger #{vote_id} incompleta "
                f"(codice {error_code}): serve un admin"
            )
        else:
            logger.info("Voto banger respinto")
