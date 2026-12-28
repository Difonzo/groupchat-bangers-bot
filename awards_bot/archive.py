"""Archiviazione nel canale privato: intestazione, contesto e inoltri.

Il contenuto dei messaggi non viene mai salvato: si usa esclusivamente
forwardMessage di Telegram, in ordine cronologico, con un'intestazione
sintetica e un marcatore per il candidato. I riferimenti ai post creati
sono salvati per evitare duplicati e per collegare classifiche e torneo.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from .config import Settings
from .context import build_context_plan
from .db import Database
from .gateway import Gateway
from .models import GatewayError
from .store import (
    MessageRecord,
    get_message,
    pending_archive_messages,
    request_archive,
    total_reactions,
    update_archive_fields,
    ensure_placeholder,
)
from .timeutil import format_local, to_iso, to_local

logger = logging.getLogger(__name__)

HEADER_MARKER = "-" * 32  # linea di separazione prima del messaggio candidato
INCOMPLETE_NOTE = "⚠️ Contesto incompleto: alcuni messaggi non sono stati inoltrati."


@dataclass(frozen=True)
class ArchiveOutcome:
    status: str  # archived | already | pending | failed | in_progress
    complete: bool | None = None
    archived_now: bool = False


def _reason_label(reason: str, threshold: int) -> str:
    if reason == "auto":
        return f"soglia reaction raggiunta ({threshold})"
    if reason == "manual":
        return "nomina manuale"
    if reason == "monthly":
        return "selezione classifica mensile"
    if reason == "tournament":
        return "selezione torneo annuale"
    return "archiviazione"


class ArchiveService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        clock: Callable[[], datetime],
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.clock = clock

    # ------------------------------------------------------------------ utils
    def _tz(self):
        from zoneinfo import ZoneInfo

        return ZoneInfo(self.settings.timezone)

    def _build_header(self, header: dict) -> str:
        tz = self._tz()
        date_iso = header.get("date_iso")
        date_text = "non disponibile"
        if date_iso:
            from .timeutil import from_iso

            date_text = format_local(from_iso(date_iso), tz)
        total = int(header.get("total_reactions", 0))
        replies = int(header.get("reply_count", 0))
        reason = str(header.get("reason", ""))
        context_count = int(header.get("context_count", 0))
        lines = [
            "🗂 Archivio messaggio",
            f"Data: {date_text} ({self.settings.timezone})",
            f"Reaction: {total} · Risposte dirette: {replies}",
            f"Motivo: {_reason_label(reason, self.settings.auto_forward_reactions)}",
            f"Contesto: {context_count} messaggi in ordine cronologico",
            "Candidato: il messaggio subito sotto la linea di separazione",
        ]
        return "\n".join(lines)

    def _record_header(self, chat_id: int, message_id: int, channel_msg_id: int) -> None:
        with self.db.transaction() as conn:
            update_archive_fields(
                conn, chat_id, message_id, archive_header_id=channel_msg_id
            )

    def _record_marker(self, chat_id: int, message_id: int, channel_msg_id: int) -> None:
        with self.db.transaction() as conn:
            update_archive_fields(
                conn, chat_id, message_id, archive_marker_id=channel_msg_id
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

        I passi già registrati (intestazione, marcatore, inoltri) non vengono
        ripetuti; resta un caso ambiguo se il processo muore tra l'invio di un
        messaggio a Telegram e la registrazione del relativo ID.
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
            row = get_message(conn, chat_id, message_id)
            if row is None:
                ensure_placeholder(conn, chat_id, message_id, now_iso)
                row = get_message(conn, chat_id, message_id)
            assert row is not None
            if row.archive_state == "archived":
                return ArchiveOutcome(
                    status="already",
                    complete=bool(row.archive_context_complete),
                    archived_now=False,
                )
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
            if row.archive_state == "archived":
                return ArchiveOutcome(
                    status="already", complete=bool(row.archive_context_complete)
                )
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
                    "header": {
                        "date_iso": row.date_utc,
                        "total_reactions": total_reactions(conn, chat_id, message_id),
                        "reply_count": row.reply_count,
                        "reason": row.archive_reason or "auto",
                        "context_count": len(context_plan.items),
                    },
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
        marker_id = row.archive_marker_id
        posts = row.posts
        failed_items: set[int] = {int(x) for x in plan.get("failed_items", [])}
        incomplete = bool(plan.get("incomplete", False))

        # 1. Intestazione
        if header_id is None:
            try:
                header_id = await self.gateway.send_message(
                    channel_id, self._build_header(plan["header"])
                )
            except GatewayError as exc:
                self._handle_gateway_error(chat_id, message_id, exc, stage="header")
                if exc.retryable:
                    return ArchiveOutcome(status="pending")
                return ArchiveOutcome(status="failed")
            self._record_header(chat_id, message_id, header_id)

        # 2. Messaggi di contesto e candidato, in ordine cronologico
        items = plan.get("items", [])
        for position, item in enumerate(items):
            orig_id = int(item["message_id"])
            is_candidate = bool(item.get("is_candidate"))

            if orig_id in posts or orig_id in failed_items:
                # Il candidato potrebbe essere già stato inoltrato in un tentativo
                # precedente: assicura comunque la chiusura se seguono altri messaggi.
                pass
            else:
                if is_candidate and marker_id is None:
                    try:
                        marker_id = await self.gateway.send_message(
                            channel_id, HEADER_MARKER
                        )
                    except GatewayError as exc:
                        logger.warning(
                            "Invio marcatore candidato fallito: codice=%s", exc.code
                        )
                        if exc.retryable:
                            self._mark_retryable(chat_id, message_id, exc.code)
                            return ArchiveOutcome(status="pending")
                        self._mark_failed(chat_id, message_id, exc.code)
                        return ArchiveOutcome(status="failed")
                    self._record_marker(chat_id, message_id, marker_id)

                try:
                    result = await self.gateway.forward_message(
                        channel_id=channel_id,
                        from_chat_id=chat_id,
                        message_id=orig_id,
                    )
                except GatewayError as exc:
                    logger.warning(
                        "Inoltro non riuscito: messaggio=%s codice=%s",
                        orig_id,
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
                self._record_post(
                    chat_id,
                    message_id,
                    orig_id,
                    result.channel_message_id,
                    is_candidate=is_candidate,
                    original_date=result.original_date_utc,
                )

            # Se dopo il candidato ci sono altri messaggi di contesto, una seconda
            # linea di trattini chiude il blocco del candidato e lo separa da loro.
            if is_candidate and orig_id in posts and not plan.get("closing_marker_sent"):
                later_pending = any(
                    int(later["message_id"]) not in posts
                    and int(later["message_id"]) not in failed_items
                    for later in items[position + 1 :]
                )
                if later_pending:
                    try:
                        await self.gateway.send_message(channel_id, HEADER_MARKER)
                    except GatewayError as exc:
                        logger.warning(
                            "Invio separatore di chiusura fallito: codice=%s", exc.code
                        )
                        if exc.retryable:
                            self._mark_retryable(chat_id, message_id, exc.code)
                            return ArchiveOutcome(status="pending")
                    else:
                        plan["closing_marker_sent"] = True
                        self._save_plan(chat_id, message_id, plan)

        # 3. Nota di contesto incompleto
        if incomplete and not plan.get("note_sent"):
            try:
                await self.gateway.send_message(channel_id, INCOMPLETE_NOTE)
            except GatewayError as exc:
                logger.warning("Nota contesto incompleto non inviata: %s", exc.code)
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
            update_archive_fields(
                conn,
                chat_id,
                message_id,
                archive_state="archived",
                archived_at=final_iso,
                archive_context_complete=0 if incomplete else 1,
                archive_posts_json=json.dumps(final_posts),
                archive_plan_json=json.dumps(plan),
                archive_error_code=None,
            )
        return ArchiveOutcome(status="archived", complete=not incomplete, archived_now=True)

    def _handle_gateway_error(
        self, chat_id: int, message_id: int, exc: GatewayError, stage: str
    ) -> None:
        logger.warning("Archiviazione fallita in fase %s: codice=%s", stage, exc.code)
        if exc.retryable:
            self._mark_retryable(chat_id, message_id, exc.code)
        else:
            self._mark_failed(chat_id, message_id, exc.code)
