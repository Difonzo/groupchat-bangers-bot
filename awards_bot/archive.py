"""Archiviazione nel canale privato: blocco aperto da una linea di separazione.

Il contenuto dei messaggi non viene mai salvato: si usa esclusivamente
forwardMessage di Telegram, in ordine cronologico. Ogni archivio inizia con
una linea di trattini cliccabile; i riferimenti ai post creati sono salvati
per evitare duplicati e per collegare classifiche e torneo.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Settings
from .context import build_context_plan
from .db import Database
from .gateway import Gateway
from .models import GatewayError
from .preview_cache import PreviewCache
from .store import (
    ensure_placeholder,
    get_message,
    is_bot_message,
    pending_archive_messages,
    request_archive,
    update_archive_fields,
)
from .links import message_link
from .timeutil import to_iso

logger = logging.getLogger(__name__)

SEPARATOR_HALF = "-" * 16
INCOMPLETE_NOTE = "Contesto incompleto"


@dataclass(frozen=True)
class ArchiveOutcome:
    status: str  # archived | already | pending | failed | in_progress
    complete: bool | None = None


class ArchiveService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        clock: Callable[[], datetime],
        preview_cache: PreviewCache | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.clock = clock
        self.preview_cache = preview_cache

    # ------------------------------------------------------------------ utils
    def _record_opening_separator(
        self, chat_id: int, message_id: int, channel_msg_id: int
    ) -> None:
        """Registra il post di apertura del blocco (usato nei link all'archivio)."""
        with self.db.transaction() as conn:
            update_archive_fields(
                conn, chat_id, message_id, archive_header_id=channel_msg_id
            )

    def _record_post(
        self,
        chat_id: int,
        message_id: int,
        original_id: int,
        channel_msg_id: int,
        *,
        is_candidate: bool,
        original_date: datetime | None,
    ) -> None:
        with self.db.transaction() as conn:
            row = get_message(conn, chat_id, message_id)
            if row is None:
                return
            posts = row.posts
            posts[original_id] = channel_msg_id
            fields: dict = {"archive_posts_json": json.dumps(posts)}
            if is_candidate:
                fields["archive_candidate_id"] = channel_msg_id
                if original_date is not None and row.date_utc is None:
                    fields["date_utc"] = to_iso(original_date)
            update_archive_fields(conn, chat_id, message_id, **fields)

    def _save_plan(self, chat_id: int, message_id: int, plan: dict) -> None:
        with self.db.transaction() as conn:
            update_archive_fields(
                conn, chat_id, message_id, archive_plan_json=json.dumps(plan)
            )

    def _mark_retryable(self, chat_id: int, message_id: int, code: str) -> None:
        with self.db.transaction() as conn:
            update_archive_fields(
                conn,
                chat_id,
                message_id,
                archive_state="pending",
                archive_error_code=code,
            )

    def _mark_failed(self, chat_id: int, message_id: int, code: str) -> None:
        with self.db.transaction() as conn:
            update_archive_fields(
                conn,
                chat_id,
                message_id,
                archive_state="failed",
                archive_error_code=code,
            )

    # ----------------------------------------------------------------- public
    def recover_inflight(self) -> int:
        """Al riavvio riprende le archiviazioni interrotte da un crash.

        I passi già registrati (linea di apertura, piano di contesto, inoltri
        parziali) non vengono ripetuti; resta un caso ambiguo se il processo
        muore tra l'invio di un messaggio a Telegram e la registrazione del
        relativo ID.
        """
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE messages
                SET archive_state = 'pending', archive_error_code = 'restart_interrupted'
                WHERE archive_state = 'sending'
                """
            )
            count = cur.rowcount
        if count:
            logger.warning(
                "Archiviazione interrotta da un riavvio: %s (ripresa senza duplicare i passi registrati)",
                count,
            )
        return count

    def enqueue_reached_thresholds(self, threshold: int) -> int:
        """Mette in coda i messaggi non ancora archiviati già oltre soglia.

        Serve dopo un riavvio o dopo aver abbassato AUTO_FORWARD_REACTIONS:
        l'archiviazione automatica non dipende solo dagli update di reaction.
        """
        now_iso = to_iso(self.clock())
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT m.chat_id, m.message_id
                FROM messages m
                WHERE m.archive_state = 'none'
                  AND NOT EXISTS (
                      SELECT 1 FROM bot_messages b
                      WHERE b.chat_id = m.chat_id AND b.message_id = m.message_id
                  )
                  AND COALESCE((
                      SELECT SUM(r.count) FROM reaction_counts r
                      WHERE r.chat_id = m.chat_id AND r.message_id = m.message_id
                  ), 0) >= ?
                ORDER BY m.message_id
                """,
                (int(threshold),),
            ).fetchall()
            for row in rows:
                request_archive(
                    conn, int(row["chat_id"]), int(row["message_id"]), "auto", now_iso
                )
            return len(rows)

    async def archive_message(
        self, chat_id: int, message_id: int, reason: str
    ) -> ArchiveOutcome:
        now_iso = to_iso(self.clock())
        with self.db.transaction() as conn:
            if is_bot_message(conn, chat_id, message_id):
                return ArchiveOutcome(status="failed")
            row = get_message(conn, chat_id, message_id)
            if row is None:
                ensure_placeholder(conn, chat_id, message_id, now_iso)
                row = get_message(conn, chat_id, message_id)
            assert row is not None
            if row.archive_state in ("archived", "voting"):
                return ArchiveOutcome(
                    status="already",
                    complete=bool(row.archive_context_complete),
                )
            if row.archive_state == "rejected":
                return ArchiveOutcome(status="failed")
            if row.archive_state == "sending":
                return ArchiveOutcome(status="in_progress")
            if row.archive_state != "pending":
                state = request_archive(
                    conn, chat_id, message_id, reason, now_iso, allow_failed=True
                )
                if state == "archived":
                    refreshed = get_message(conn, chat_id, message_id)
                    return ArchiveOutcome(
                        status="already",
                        complete=bool(refreshed and refreshed.archive_context_complete),
                    )
                if state == "sending":
                    return ArchiveOutcome(status="in_progress")
        return await self._process(chat_id, message_id)

    async def archive_pending(self, limit: int = 50) -> list[ArchiveOutcome]:
        with self.db.read() as conn:
            pending = pending_archive_messages(conn, limit)
        outcomes: list[ArchiveOutcome] = []
        for chat_id, message_id in pending:
            try:
                outcomes.append(await self._process(chat_id, message_id))
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore imprevisto in archiviazione: %s", type(exc).__name__
                )
        return outcomes

    # -------------------------------------------------------------- processing
    async def _process(self, chat_id: int, message_id: int) -> ArchiveOutcome:
        now_iso = to_iso(self.clock())
        with self.db.transaction() as conn:
            row = get_message(conn, chat_id, message_id)
            if row is None:
                return ArchiveOutcome(status="failed")
            if is_bot_message(conn, chat_id, message_id):
                update_archive_fields(
                    conn,
                    chat_id,
                    message_id,
                    archive_state="failed",
                    archive_error_code="bot_message",
                )
                return ArchiveOutcome(status="failed")
            if row.archive_state in ("archived", "voting"):
                return ArchiveOutcome(
                    status="already", complete=bool(row.archive_context_complete)
                )
            if row.archive_state == "rejected":
                return ArchiveOutcome(status="failed")
            if row.archive_state != "pending":
                return ArchiveOutcome(status="in_progress")

            if row.archive_plan_json:
                try:
                    plan = json.loads(row.archive_plan_json)
                except (ValueError, TypeError):
                    plan = None
            else:
                plan = None
            if not isinstance(plan, dict):
                context_plan = build_context_plan(conn, row, self.settings)
                plan = {
                    "items": [
                        {
                            "message_id": item.message_id,
                            "is_candidate": item.is_candidate,
                            "date_iso": item.date_iso,
                        }
                        for item in context_plan.items
                    ],
                    "incomplete": bool(context_plan.incomplete),
                    "failed_items": [],
                    "note_sent": False,
                }
                update_archive_fields(
                    conn,
                    chat_id,
                    message_id,
                    archive_state="sending",
                    archive_plan_json=json.dumps(plan),
                    archive_started_at=now_iso,
                    archive_error_code=None,
                )
                row = get_message(conn, chat_id, message_id)
                assert row is not None
            else:
                update_archive_fields(
                    conn,
                    chat_id,
                    message_id,
                    archive_state="sending",
                    archive_error_code=None,
                )
                row = get_message(conn, chat_id, message_id)
                assert row is not None

        channel_id = self.settings.private_channel_id
        header_id = row.archive_header_id
        posts = row.posts
        failed_items: set[int] = {int(x) for x in plan.get("failed_items", [])}
        incomplete = bool(plan.get("incomplete", False))

        # 1. Linea di apertura cliccabile del blocco (registrata come riferimento archivio)
        if header_id is None:
            items_for_link = plan.get("items", [])
            candidate_orig_id = next(
                (
                    int(item["message_id"])
                    for item in items_for_link
                    if item.get("is_candidate")
                ),
                int(message_id),
            )
            target_link = message_link(
                chat_id, candidate_orig_id, thread_id=row.topic_id
            )
            opening_text = (
                f'{SEPARATOR_HALF} <a href="{target_link}">🔗 Apri nel gruppo</a> {SEPARATOR_HALF}'
            )
            try:
                header_id = await self.gateway.send_message(
                    channel_id, opening_text, parse_mode="HTML"
                )
            except GatewayError as exc:
                self._handle_gateway_error(chat_id, message_id, exc, stage="separatore")
                if exc.retryable:
                    return ArchiveOutcome(status="pending")
                return ArchiveOutcome(status="failed")
            self._record_opening_separator(chat_id, message_id, header_id)

        # 2. Messaggi di contesto e candidato, in ordine cronologico
        items = plan.get("items", [])
        for item in items:
            orig_id = int(item["message_id"])
            is_candidate = bool(item.get("is_candidate"))
            if orig_id in posts or orig_id in failed_items:
                continue

            try:
                result = await self.gateway.forward_message(
                    channel_id=channel_id,
                    from_chat_id=chat_id,
                    message_id=orig_id,
                )
            except GatewayError as exc:
                logger.warning(
                    "Inoltro non riuscito: codice=%s",
                    exc.code,
                )
                if exc.retryable:
                    self._mark_retryable(chat_id, message_id, exc.code)
                    return ArchiveOutcome(status="pending")
                if is_candidate:
                    self._mark_failed(chat_id, message_id, exc.code)
                    return ArchiveOutcome(status="failed")
                failed_items.add(orig_id)
                incomplete = True
                plan["failed_items"] = sorted(failed_items)
                plan["incomplete"] = True
                self._save_plan(chat_id, message_id, plan)
                continue
            posts[orig_id] = result.channel_message_id
            if is_candidate and result.preview and self.preview_cache is not None:
                self.preview_cache.put(chat_id, orig_id, result.preview)
            self._record_post(
                chat_id,
                message_id,
                orig_id,
                result.channel_message_id,
                is_candidate=is_candidate,
                original_date=result.original_date_utc,
            )

        # 3. Nota di contesto incompleto (in coda al blocco)
        if incomplete and not plan.get("note_sent"):
            note_id: int | None = None
            try:
                note_id = await self.gateway.send_message(
                    channel_id, INCOMPLETE_NOTE
                )
            except GatewayError as exc:
                logger.warning("Nota contesto incompleto non inviata: %s", exc.code)
            if note_id is not None:
                plan["note_channel_message_id"] = int(note_id)
            plan["note_sent"] = True
            plan["incomplete"] = True
            self._save_plan(chat_id, message_id, plan)

        # 4. Finalizzazione
        final_iso = to_iso(self.clock())
        with self.db.transaction() as conn:
            row = get_message(conn, chat_id, message_id)
            if row is None:
                return ArchiveOutcome(status="failed")
            final_posts = row.posts
            final_posts.update(posts)
            final_state = (
                "voting"
                if row.archive_reason in ("auto", "manual")
                else "archived"
            )
            update_archive_fields(
                conn,
                chat_id,
                message_id,
                archive_state=final_state,
                archived_at=final_iso,
                archive_context_complete=0 if incomplete else 1,
                archive_posts_json=json.dumps(final_posts),
                archive_plan_json=json.dumps(plan),
                archive_error_code=None,
            )
        return ArchiveOutcome(status="archived", complete=not incomplete)

    def _handle_gateway_error(
        self, chat_id: int, message_id: int, exc: GatewayError, stage: str
    ) -> None:
        logger.warning("Archiviazione fallita in fase %s: codice=%s", stage, exc.code)
        if exc.retryable:
            self._mark_retryable(chat_id, message_id, exc.code)
        else:
            self._mark_failed(chat_id, message_id, exc.code)
