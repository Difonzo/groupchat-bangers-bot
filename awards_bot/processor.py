"""Elaborazione degli update: messaggi, reaction, comandi e poll.

Ogni update è deduplicato tramite update_id nella stessa transazione che
modifica i contatori. I payload Telegram completi non vengono mai passati
oltre l'adattatore e i testi sono usati solo in memoria per i comandi.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .archive import ArchiveService
from .config import Settings
from .db import Database
from .gateway import Gateway
from .models import (
    GatewayError,
    MessageEvent,
    PollEvent,
    PollSnapshot,
    ReactionCountEvent,
    ReactionEvent,
)
from .polls import (
    get_counts,
    get_poll_by_poll_id,
    get_poll,
    list_open_polls,
    list_recent_closed_polls,
    update_poll_snapshot,
)
from .reminders import ReminderParseError, ReminderService, parse_duration
from .store import (
    apply_reaction_delta,
    ensure_placeholder,
    get_message,
    increment_reply_count,
    mark_update_processed,
    replace_reaction_counts,
    request_archive,
    upsert_observed_message,
)
from .timeutil import ensure_utc, format_local, from_iso, to_iso

logger = logging.getLogger(__name__)

ADMIN_PRIVATE_COMMANDS = ("stato", "votazioni", "aiuto")
ADMIN_GROUP_COMMANDS = ("stato", "votazioni")
HELP_TEXT = (
    "Comandi disponibili:\n"
    "/nomina (rispondendo a un messaggio) — archivia il messaggio nel canale privato\n"
    "/ricorda <durata> <testo> — es. 24h, 2h30m, 3g 4h (m=minuti, h=ore, g/d=giorni)\n"
    "/promemoria — elenca i tuoi promemoria attivi\n"
    "/annulla <id> — annulla un tuo promemoria\n"
    "Amministratori: /stato, /votazioni\n"
    "Nota: /ricorda e il suo testo sono visibili nel gruppo come qualsiasi altro messaggio. "
    "Il bot osserva i messaggi del gruppo mentre è attivo; quelli selezionati, con il "
    "contesto, sono inoltrati nel canale privato."
)


def parse_command(text: str) -> tuple[str, str] | None:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(None, 1)
    if not parts:
        return None
    command = parts[0][1:].split("@", 1)[0].lower()
    args = parts[1] if len(parts) > 1 else ""
    return command, args


@dataclass
class _Reply:
    chat_id: int
    text: str
    topic_id: int | None = None


class UpdateProcessor:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        archive: ArchiveService,
        reminders: ReminderService,
        clock: Callable[[], datetime],
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.archive = archive
        self.reminders = reminders
        self.clock = clock
        self.tz = ZoneInfo(settings.timezone)

    # =================================================================== messages
    async def handle_message(self, event: MessageEvent) -> None:
        now = ensure_utc(self.clock())
        now_iso = to_iso(now)
        replies: list[_Reply] = []
        nominate: tuple[int, str] | None = None  # (target_id, mode) mode=new|existing
        deferred_commands: list[tuple[str, str, MessageEvent]] = []

        with self.db.transaction() as conn:
            if not mark_update_processed(conn, event.update_id, now_iso):
                return

            if event.chat_id != self.settings.source_group_id:
                if (
                    event.chat_id > 0
                    and event.user_id is not None
                    and event.command_text
                ):
                    parsed = parse_command(event.command_text)
                    if parsed is not None:
                        cmd, args = parsed
                        if cmd in ADMIN_PRIVATE_COMMANDS:
                            if event.user_id in self.settings.admin_user_ids:
                                deferred_commands.append((cmd, args, event))
            elif event.is_bot or event.user_id is None:
                pass
            elif event.command_text is not None:
                parsed = parse_command(event.command_text)
                if parsed is not None:
                    cmd, args = parsed
                    if cmd == "nomina":
                        if event.reply_to_message_id is None:
                            replies.append(
                                _Reply(
                                    event.chat_id,
                                    "Rispondi al messaggio da nominare scrivendo /nomina come risposta.",
                                    event.topic_id,
                                )
                            )
                        else:
                            target_id = event.reply_to_message_id
                            ensure_placeholder(
                                conn,
                                event.chat_id,
                                target_id,
                                now_iso,
                                date_utc=event.reply_target_date_utc,
                                topic_id=event.reply_target_topic_id,
                                reply_to_message_id=event.reply_target_reply_to_id,
                            )
                            row = get_message(conn, event.chat_id, target_id)
                            assert row is not None
                            if row.archive_state == "archived":
                                replies.append(
                                    _Reply(
                                        event.chat_id,
                                        "ℹ️ Il messaggio è già archiviato nel canale.",
                                        event.topic_id,
                                    )
                                )
                            elif row.archive_state == "sending":
                                replies.append(
                                    _Reply(
                                        event.chat_id,
                                        "⏳ L'archiviazione del messaggio è già in corso.",
                                        event.topic_id,
                                    )
                                )
                            elif row.archive_state == "pending":
                                nominate = (target_id, "existing")
                            else:
                                request_archive(
                                    conn,
                                    event.chat_id,
                                    target_id,
                                    "manual",
                                    now_iso,
                                    allow_failed=True,
                                )
                                nominate = (target_id, "new")
                    elif cmd == "ricorda":
                        try:
                            duration, text = parse_duration(
                                args,
                                min_minutes=self.settings.reminder_min_minutes,
                                max_days=self.settings.reminder_max_days,
                            )
                        except ReminderParseError as exc:
                            replies.append(
                                _Reply(event.chat_id, str(exc), event.topic_id)
                            )
                        else:
                            base = event.date_utc or now
                            due = base + duration
                            reminder_id = self.reminders.create(
                                conn,
                                chat_id=event.chat_id,
                                topic_id=event.topic_id,
                                user_id=event.user_id,
                                text=text,
                                due_at=due,
                                created_at=base,
                            )
                            replies.append(
                                _Reply(
                                    event.chat_id,
                                    f"⏰ Promemoria #{reminder_id} impostato per "
                                    f"{format_local(due, self.tz)} ({self.settings.timezone}).",
                                    event.topic_id,
                                )
                            )
                    elif cmd in (
                        "promemoria",
                        "annulla",
                        "stato",
                        "votazioni",
                        "aiuto",
                    ):
                        deferred_commands.append((cmd, args, event))
            else:
                # Messaggio normale del gruppo: salva solo metadati.
                upsert_observed_message(conn, event, now_iso)
                if event.reply_to_message_id is not None:
                    increment_reply_count(
                        conn, event.chat_id, event.reply_to_message_id, now_iso
                    )

        # Azioni successive alla transazione (chiamate di rete, risposte).
        for reply in replies:
            await self._send(reply.chat_id, reply.text, reply.topic_id)

        if nominate is not None:
            target_id, mode = nominate
            if mode == "existing" and self._state_is_sending(event.chat_id, target_id):
                await self._send(
                    event.chat_id,
                    "⏳ L'archiviazione del messaggio è già in corso.",
                    event.topic_id,
                )
            else:
                try:
                    outcome = await self.archive.archive_message(
                        event.chat_id, target_id, "manual"
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "Errore imprevisto durante nomina: %s", type(exc).__name__
                    )
                    outcome = None
                if outcome is None:
                    text = "❌ Non è stato possibile archiviare il messaggio."
                elif outcome.status == "archived":
                    text = "✅ Messaggio archiviato nel canale."
                    if not outcome.complete:
                        text += " Contesto parziale: alcuni messaggi non sono disponibili."
                elif outcome.status == "already":
                    text = "ℹ️ Il messaggio è già archiviato nel canale."
                    if outcome.complete is False:
                        text += " Contesto parziale."
                elif outcome.status in ("pending", "in_progress"):
                    text = "⏳ Archiviazione in corso: verrà completata appena possibile."
                else:
                    text = (
                        "❌ Non è stato possibile archiviare il messaggio "
                        "(potrebbe essere stato cancellato o non essere inoltrabbile)."
                    )
                await self._send(event.chat_id, text, event.topic_id)

        for cmd, args, cmd_event in deferred_commands:
            await self._run_command(cmd, args, cmd_event, now)

    def _state_is_sending(self, chat_id: int, message_id: int) -> bool:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT archive_state FROM messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
        return row is not None and row["archive_state"] == "sending"

    async def _run_command(
        self, cmd: str, args: str, event: MessageEvent, now: datetime
    ) -> None:
        chat_id = event.chat_id
        is_private = chat_id > 0
        user_id = event.user_id or 0
        is_config_admin = user_id in self.settings.admin_user_ids
        topic_id = None if is_private else event.topic_id

        if cmd == "aiuto":
            if is_private and not is_config_admin:
                return
            await self._send(chat_id, HELP_TEXT, topic_id)
            return

        if cmd in ("stato", "votazioni"):
            if not is_config_admin:
                await self._send(
                    chat_id, "Comando riservato agli amministratori configurati.", topic_id
                )
                return
            text = (
                self._build_status_text(now)
                if cmd == "stato"
                else self._build_polls_text(now)
            )
            await self._send(chat_id, text, topic_id)
            return

        if cmd == "promemoria":
            views = self.reminders.list_for_owner(chat_id, user_id)
            if not views:
                await self._send(chat_id, "Nessun promemoria attivo.", topic_id)
                return
            lines = ["📋 I tuoi promemoria attivi:"]
            for view in views:
                short = view.text if len(view.text) <= 120 else view.text[:117] + "..."
                lines.append(
                    f"#{view.id} — {format_local(view.due_at, self.tz)} — {short}"
                )
            await self._send(chat_id, "\n".join(lines), topic_id)
            return

        if cmd == "annulla":
            raw = args.strip().lstrip("#")
            try:
                reminder_id = int(raw.split()[0], 10) if raw else -1
            except (ValueError, IndexError):
                reminder_id = -1
            if reminder_id <= 0:
                await self._send(chat_id, "Uso: /annulla <id>", topic_id)
                return
            record = self.reminders.get(chat_id, reminder_id)
            if record is None:
                await self._send(chat_id, f"Promemoria #{reminder_id} non trovato.", topic_id)
                return
            if record.status != "pending":
                await self._send(
                    chat_id, f"Il promemoria #{reminder_id} non è più attivo.", topic_id
                )
                return
            authorised = self.reminders.is_owner(record, user_id) or is_config_admin
            if not authorised and not is_private:
                try:
                    status = await self.gateway.get_chat_member_status(chat_id, user_id)
                except GatewayError as exc:
                    logger.warning(
                        "Verifica amministratore fallita: codice=%s", exc.code
                    )
                    status = "member"
                authorised = status in ("creator", "administrator")
            if not authorised:
                await self._send(
                    chat_id,
                    f"Non sei autorizzato ad annullare il promemoria #{reminder_id}.",
                    topic_id,
                )
                return
            if self.reminders.cancel(reminder_id, now):
                await self._send(chat_id, f"🗑 Promemoria #{reminder_id} annullato.", topic_id)
            else:
                await self._send(
                    chat_id, f"Il promemoria #{reminder_id} non è più attivo.", topic_id
                )
            return

    async def _send(self, chat_id: int, text: str, topic_id: int | None = None) -> None:
        try:
            await self.gateway.send_message(
                chat_id, text, message_thread_id=topic_id
            )
        except GatewayError as exc:
            logger.warning("Invio risposta fallito: codice=%s", exc.code)

    # ================================================================== reactions
    async def handle_reaction(self, event: ReactionEvent) -> None:
        if event.chat_id != self.settings.source_group_id:
            return
        now_iso = to_iso(ensure_utc(self.clock()))
        trigger = False
        with self.db.transaction() as conn:
            if not mark_update_processed(conn, event.update_id, now_iso):
                return
            ensure_placeholder(conn, event.chat_id, event.message_id, now_iso)
            total = apply_reaction_delta(
                conn,
                event.chat_id,
                event.message_id,
                event.old_keys,
                event.new_keys,
            )
            row = get_message(conn, event.chat_id, event.message_id)
            if (
                row is not None
                and row.archive_state == "none"
                and total >= self.settings.auto_forward_reactions
            ):
                request_archive(
                    conn, event.chat_id, event.message_id, "auto", now_iso
                )
                trigger = True
        if trigger:
            await self._archive_safe(event.chat_id, event.message_id)

    async def handle_reaction_count(self, event: ReactionCountEvent) -> None:
        if event.chat_id != self.settings.source_group_id:
            return
        now_iso = to_iso(ensure_utc(self.clock()))
        trigger = False
        with self.db.transaction() as conn:
            if not mark_update_processed(conn, event.update_id, now_iso):
                return
            ensure_placeholder(conn, event.chat_id, event.message_id, now_iso)
            total = replace_reaction_counts(
                conn, event.chat_id, event.message_id, event.counts
            )
            row = get_message(conn, event.chat_id, event.message_id)
            if (
                row is not None
                and row.archive_state == "none"
                and total >= self.settings.auto_forward_reactions
            ):
                request_archive(
                    conn, event.chat_id, event.message_id, "auto", now_iso
                )
                trigger = True
        if trigger:
            await self._archive_safe(event.chat_id, event.message_id)

    async def _archive_safe(self, chat_id: int, message_id: int) -> None:
        try:
            await self.archive.archive_message(chat_id, message_id, "auto")
        except Exception as exc:  # noqa: BLE001
            logger.error("Errore imprevisto in archiviazione: %s", type(exc).__name__)

    # ====================================================================== polls
    async def handle_poll(self, event: PollEvent) -> None:
        now_iso = to_iso(ensure_utc(self.clock()))
        with self.db.transaction() as conn:
            if not mark_update_processed(conn, event.update_id, now_iso):
                return
            row = get_poll_by_poll_id(conn, event.poll_id)
            if row is None:
                return
            snapshot = PollSnapshot(
                poll_id=event.poll_id,
                option_counts=event.option_counts,
                total_voters=event.total_voters,
                is_closed=event.is_closed,
            )
            update_poll_snapshot(conn, event.poll_id, snapshot)

    # =============================================================== admin texts
    def _build_status_text(self, now: datetime) -> str:
        with self.db.read() as conn:
            total = conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"]
            observed = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE observed = 1"
            ).fetchone()["n"]
            archived = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE archive_state = 'archived'"
            ).fetchone()["n"]
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE archive_state IN ('pending', 'sending')"
            ).fetchone()["n"]
            failed = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE archive_state = 'failed'"
            ).fetchone()["n"]
            open_polls = conn.execute(
                "SELECT COUNT(*) AS n FROM polls WHERE status = 'open'"
            ).fetchone()["n"]
            reminders = conn.execute(
                "SELECT COUNT(*) AS n FROM reminders WHERE status = 'pending'"
            ).fetchone()["n"]
            tournaments = conn.execute(
                "SELECT year, status FROM tournaments ORDER BY year DESC LIMIT 3"
            ).fetchall()
            monthly_open = conn.execute(
                """
                SELECT COUNT(*) AS n FROM monthly_runs
                WHERE status NOT IN ('resolved', 'no_poll', 'awaiting_admin', 'failed')
                """
            ).fetchone()["n"]
        lines = [
            "🤖 Stato bot",
            f"Ora locale: {format_local(now, self.tz)} ({self.settings.timezone})",
            f"Messaggi osservati: {observed} (totali in DB: {total})",
            f"Archiviati: {archived} · in attesa: {pending} · falliti: {failed}",
            f"Sondaggi aperti: {open_polls}",
            f"Procedure mensili in corso: {monthly_open}",
            f"Promemoria in attesa: {reminders}",
        ]
        if tournaments:
            lines.append(
                "Tornei recenti: "
                + ", ".join(f"{r['year']} ({r['status']})" for r in tournaments)
            )
        else:
            lines.append("Tornei recenti: nessuno")
        return "\n".join(lines)

    def _build_polls_text(self, now: datetime) -> str:
        kind_labels = {
            "monthly": "Mensile",
            "monthly_tiebreak": "Spareggio mensile",
            "tournament": "Torneo",
            "tournament_tiebreak": "Spareggio torneo",
        }
        with self.db.read() as conn:
            open_rows = list_open_polls(conn)
            closed_rows = list_recent_closed_polls(conn, limit=5)
        lines = ["🗳 Votazioni"]
        if not open_rows:
            lines.append("Nessun sondaggio aperto.")
        else:
            lines.append("Aperti:")
            for row in open_rows:
                counts = get_counts(row)
                count_text = ", ".join(
                    f"{c['label']}={c['voter_count']}" for c in counts
                )
                close_text = format_local(from_iso(row["close_at_utc"]), self.tz)
                lines.append(
                    f"- [{kind_labels.get(row['kind'], row['kind'])}] scade {close_text} · "
                    f"votanti {row['total_voters'] or 0} · {count_text or 'nessun voto'}"
                )
        if closed_rows:
            lines.append("Ultimi chiusi:")
            for row in closed_rows:
                counts = get_counts(row)
                count_text = ", ".join(
                    f"{c['label']}={c['voter_count']}" for c in counts
                )
                closed_text = format_local(
                    from_iso(row["closed_at_utc"]), self.tz
                ) if row["closed_at_utc"] else "?"
                lines.append(
                    f"- [{kind_labels.get(row['kind'], row['kind'])}] chiuso {closed_text} · "
                    f"votanti {row['total_voters'] or 0} · {count_text or 'nessun voto'}"
                )
        return "\n".join(lines)
