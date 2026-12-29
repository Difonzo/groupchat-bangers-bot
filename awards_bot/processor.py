"""Elaborazione degli update: messaggi, reaction, comandi e poll.

Ogni update è deduplicato tramite update_id nella stessa transazione che
modifica i contatori. I payload Telegram completi non vengono mai passati
oltre l'adattatore e i testi sono usati solo in memoria per i comandi.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from .archive import ArchiveService
from .banger_votes import BangerVoteService
from .config import Settings
from .db import Database
from .durations import DurationParseError, parse_duration_value
from .gateway import Gateway
from .manual_polls import (
    MANUAL_POLL_DEFAULT_CANDIDATES,
    MANUAL_POLL_MAX_CANDIDATES,
    MANUAL_POLL_MIN_CANDIDATES,
    ManualPollService,
)
from .monthly import MonthlyService
from .nomination_quota import consume_nomination_quota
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
    get_options,
    get_poll_by_poll_id,
    list_open_polls,
    list_recent_closed_polls,
    update_poll_snapshot,
)
from .store import (
    apply_reaction_delta,
    ensure_placeholder,
    get_message,
    increment_reply_count,
    is_bot_message,
    mark_update_processed,
    record_bot_message,
    replace_reaction_counts,
    request_archive,
    upsert_observed_message,
)
from .timeutil import ensure_utc, format_local, from_iso, to_iso
from .tournament import TournamentService, short_round_name

logger = logging.getLogger(__name__)

ADMIN_PRIVATE_COMMANDS = ("stato", "votazioni", "risolvi", "sondaggio")
HELP_TEXT = (
    "Comandi:\n"
    "/nomina — rispondi a un messaggio per archiviarlo nel canale\n"
    "Admin: /stato /votazioni /risolvi /sondaggio\n"
    "Il bot legge solo i metadati; i messaggi scelti finiscono nel canale privato. "
    "I testi non vengono salvati."
)


def parse_command(
    text: str, bot_username: str | None = None
) -> tuple[str, str] | None:
    """Interpreta un comando; se ha @username deve essere quello di questo bot.

    Senza username noto, i comandi con @ vengono ignorati per non eseguire
    comandi destinati ad altri bot presenti nel gruppo.
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    parts = stripped.split(None, 1)
    if not parts:
        return None
    token = parts[0][1:]
    if "@" in token:
        command, target = token.split("@", 1)
        if not bot_username or target.lower() != bot_username.lower():
            return None
    else:
        command = token
    if not command:
        return None
    args = parts[1] if len(parts) > 1 else ""
    return command.lower(), args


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
        clock: Callable[[], datetime],
        monthly: MonthlyService | None = None,
        tournament: TournamentService | None = None,
        manual_polls: ManualPollService | None = None,
        banger_votes: BangerVoteService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.archive = archive
        self.clock = clock
        self.monthly = monthly
        self.tournament = tournament
        self.manual_polls = manual_polls
        self.banger_votes = banger_votes
        self.tz = ZoneInfo(settings.timezone)
        self.bot_username: str | None = None

    def set_bot_username(self, username: str | None) -> None:
        self.bot_username = username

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
                    parsed = parse_command(event.command_text, self.bot_username)
                    if parsed is not None:
                        cmd, args = parsed
                        if cmd in ("help", "aiuto"):
                            deferred_commands.append((cmd, args, event))
                        elif cmd in ADMIN_PRIVATE_COMMANDS:
                            if event.user_id in self.settings.admin_user_ids:
                                deferred_commands.append((cmd, args, event))
            elif event.is_bot or event.user_id is None:
                pass
            elif event.command_text is not None:
                parsed = parse_command(event.command_text, self.bot_username)
                if parsed is not None:
                    cmd, args = parsed
                    if cmd == "nomina":
                        if event.reply_to_message_id is None:
                            replies.append(
                                _Reply(
                                    event.chat_id,
                                    "Rispondi a un messaggio con /nomina",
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
                            if row.archive_state in ("archived", "voting"):
                                replies.append(
                                    _Reply(
                                        event.chat_id,
                                        "Già archiviato",
                                        event.topic_id,
                                    )
                                )
                            elif row.archive_state == "rejected":
                                replies.append(
                                    _Reply(
                                        event.chat_id,
                                        "Già bocciato",
                                        event.topic_id,
                                    )
                                )
                            elif row.archive_state in ("pending", "sending"):
                                # Nessun messaggio provvisorio in chat: si risponde
                                # solo con un esito definitivo.
                                nominate = (target_id, "existing")
                            else:
                                allowed, _used = consume_nomination_quota(
                                    conn,
                                    secret=self.settings.telegram_bot_token,
                                    tz=self.tz,
                                    chat_id=event.chat_id,
                                    user_id=event.user_id,
                                    now=now,
                                    limit=self.settings.monthly_nomination_limit,
                                )
                                if not allowed:
                                    replies.append(
                                        _Reply(
                                            event.chat_id,
                                            f"Nomine del mese finite ({self.settings.monthly_nomination_limit}/{self.settings.monthly_nomination_limit}). "
                                            "Si riparte il mese prossimo",
                                            event.topic_id,
                                        )
                                    )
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
                    elif cmd in (
                        "stato",
                        "votazioni",
                        "aiuto",
                        "help",
                        "risolvi",
                        "sondaggio",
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
            target_id, _mode = nominate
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
                text = "Archiviazione fallita"
            elif outcome.status == "archived":
                text = "Banger totale, inoltrato nel canale"
            elif outcome.status == "already":
                text = "Già archiviato"
            elif outcome.status in ("pending", "in_progress"):
                # In attesa di retry o già in corso: nessun messaggio provvisorio
                # destinato a restare appeso nella chat del gruppo.
                text = ""
            else:
                text = "Non riesco a inoltrarlo: cancellato o non inoltrabile"
            if text:
                await self._send(event.chat_id, text, event.topic_id)

        for cmd, args, cmd_event in deferred_commands:
            await self._run_command(cmd, args, cmd_event, now)

    async def _run_command(
        self, cmd: str, args: str, event: MessageEvent, now: datetime
    ) -> None:
        chat_id = event.chat_id
        is_private = chat_id > 0
        user_id = event.user_id or 0
        is_config_admin = user_id in self.settings.admin_user_ids
        topic_id = None if is_private else event.topic_id

        if cmd in ("aiuto", "help"):
            await self._send(chat_id, HELP_TEXT, topic_id)
            return

        if cmd in ("stato", "votazioni"):
            if not is_config_admin:
                await self._send(
                    chat_id, "Solo admin", topic_id
                )
                return
            text = (
                self._build_status_text(now)
                if cmd == "stato"
                else self._build_polls_text(now)
            )
            await self._send(chat_id, text, topic_id)
            return

        if cmd == "risolvi":
            if not is_config_admin:
                await self._send(
                    chat_id,
                    "Solo admin",
                    topic_id,
                )
                return
            text = await self._handle_risolvi(args, now)
            await self._send(chat_id, text, topic_id)
            return

        if cmd == "sondaggio":
            if not is_config_admin:
                await self._send(
                    chat_id,
                    "Solo admin",
                    topic_id,
                )
                return
            text = await self._handle_sondaggio(args, now)
            await self._send(chat_id, text, topic_id)
            return

    # ------------------------------------------------------------------ risolvi
    @staticmethod
    def _tied_labels(results: list[dict]) -> list[str]:
        if not results:
            return []
        try:
            top = max(int(r.get("voter_count", 0)) for r in results)
        except (TypeError, ValueError):
            return []
        labels = [
            str(r.get("label"))
            for r in results
            if int(r.get("voter_count", 0) or 0) == top
        ]
        return sorted(labels)

    def _build_ties_text(self) -> str:
        lines: list[str] = []
        with self.db.read() as conn:
            monthly_rows = conn.execute(
                """
                SELECT * FROM monthly_runs
                WHERE status = 'awaiting_admin' AND error_code = 'tiebreak_tie'
                ORDER BY year, month
                """
            ).fetchall()
            for run in monthly_rows:
                try:
                    results = json.loads(run["results_json"] or "[]")
                except (ValueError, TypeError):
                    results = []
                if not isinstance(results, list):
                    results = []
                labels = self._tied_labels(
                    [r for r in results if isinstance(r, dict)]
                )
                year = int(run["year"])
                month = int(run["month"])
                first = labels[0] if labels else "A"
                lines.append(
                    f"- Mensile {year:04d}-{month:02d}: {', '.join(labels) or '?'} "
                    f"→ /risolvi mensile {year:04d}-{month:02d} {first}"
                )

            match_rows = conn.execute(
                """
                SELECT m.*, t.year AS tournament_year, r.name AS round_name
                FROM tournament_matches m
                JOIN tournaments t ON t.id = m.tournament_id
                JOIN tournament_rounds r
                  ON r.tournament_id = m.tournament_id AND r.round_no = m.round_no
                WHERE m.status = 'awaiting_admin' AND m.error_code = 'tiebreak_tie'
                ORDER BY t.year, m.round_no, m.slot
                """
            ).fetchall()
            for match in match_rows:
                tb_poll = get_poll_by_poll_id(
                    conn, str(match["tiebreak_poll_id"] or "")
                )
                results: list[dict] = []
                if tb_poll is not None:
                    options = get_options(tb_poll)
                    counts = get_counts(tb_poll)
                    for idx, meta in enumerate(options):
                        item = dict(meta)
                        item["voter_count"] = (
                            int(counts[idx]["voter_count"])
                            if idx < len(counts)
                            else 0
                        )
                        results.append(item)
                if not results:
                    try:
                        parsed = json.loads(match["results_json"] or "[]")
                    except (ValueError, TypeError):
                        parsed = []
                    if isinstance(parsed, list):
                        results = [r for r in parsed if isinstance(r, dict)]
                labels = self._tied_labels(results)
                year = int(match["tournament_year"])
                round_no = int(match["round_no"])
                slot = int(match["slot"])
                first = labels[0] if labels else "A"
                lines.append(
                    f"- Torneo {year} · {short_round_name(str(match['round_name']))} "
                    f"· Sfida {slot}: {', '.join(labels) or '?'} "
                    f"→ /risolvi torneo {year} {round_no} {slot} {first}"
                )

            manual_rows = conn.execute(
                """
                SELECT * FROM manual_polls
                WHERE status = 'awaiting_admin' AND error_code = 'tiebreak_tie'
                ORDER BY id
                """
            ).fetchall()
            for manual in manual_rows:
                try:
                    results = json.loads(manual["results_json"] or "[]")
                except (ValueError, TypeError):
                    results = []
                if not isinstance(results, list):
                    results = []
                labels = self._tied_labels(
                    [r for r in results if isinstance(r, dict)]
                )
                manual_id = int(manual["id"])
                first = labels[0] if labels else "A"
                lines.append(
                    f"- Sondaggio #{manual_id}: {', '.join(labels) or '?'} "
                    f"→ /risolvi sondaggio {manual_id} {first}"
                )
        if not lines:
            return "Nessuna parità in attesa"
        return "Parità in attesa:\n" + "\n".join(lines)

    async def _handle_sondaggio(self, args: str, now: datetime) -> str:
        if self.manual_polls is None:
            return "Servizio non disponibile"
        usage = (
            "Uso: /sondaggio [N] [durata] · es. /sondaggio 5 24h"
        )
        tokens = args.split()
        if len(tokens) > 2:
            return usage
        count = MANUAL_POLL_DEFAULT_CANDIDATES
        duration = timedelta(hours=self.settings.monthly_vote_duration_hours)
        duration_token: str | None = None
        if tokens:
            first = tokens[0]
            if re.fullmatch(r"-?\d+", first):
                count = int(first, 10)
                if len(tokens) == 2:
                    duration_token = tokens[1]
            elif len(tokens) == 1:
                duration_token = first
            else:
                return usage
        if not (MANUAL_POLL_MIN_CANDIDATES <= count <= MANUAL_POLL_MAX_CANDIDATES):
            return "Candidati: numero tra 2 e 10"
        if duration_token is not None:
            try:
                duration = parse_duration_value(
                    duration_token,
                    min_minutes=self.settings.manual_poll_min_minutes,
                    max_days=self.settings.manual_poll_max_days,
                )
            except DurationParseError as exc:
                return str(exc)
        return await self.manual_polls.start(count, duration, now)

    async def _handle_risolvi(self, args: str, now: datetime) -> str:
        if self.monthly is None or self.tournament is None:
            return "Servizio non disponibile"
        tokens = args.split()
        usage = (
            "Uso: /risolvi per l'elenco · /risolvi mensile 2026-11 B · "
            "/risolvi torneo 2026 2 1 A · /risolvi sondaggio 1 B"
        )
        if not tokens:
            return self._build_ties_text()
        kind = tokens[0].lower()
        if kind == "mensile":
            if len(tokens) != 3:
                return usage
            parts = tokens[1].split("-")
            if len(parts) != 2:
                return usage
            try:
                year = int(parts[0], 10)
                month = int(parts[1], 10)
            except ValueError:
                return usage
            if not (1 <= month <= 12):
                return "Mese non valido (AAAA-MM)"
            return await self.monthly.resolve_tie(year, month, tokens[2], now)
        if kind == "torneo":
            if len(tokens) != 5:
                return usage
            try:
                year = int(tokens[1], 10)
                round_no = int(tokens[2], 10)
                slot = int(tokens[3], 10)
            except ValueError:
                return usage
            if round_no < 1 or slot < 1:
                return usage
            return await self.tournament.resolve_tie(
                year, round_no, slot, tokens[4], now
            )
        if kind == "sondaggio":
            if self.manual_polls is None:
                return "Servizio non disponibile"
            if len(tokens) != 3:
                return usage
            try:
                manual_id = int(tokens[1], 10)
            except ValueError:
                return usage
            if manual_id < 1:
                return usage
            return await self.manual_polls.resolve_tie(
                manual_id, tokens[2], now
            )
        return usage

    async def _send(self, chat_id: int, text: str, topic_id: int | None = None) -> None:
        try:
            sent_id = await self.gateway.send_message(
                chat_id, text, message_thread_id=topic_id
            )
        except GatewayError as exc:
            logger.warning("Invio risposta fallito: codice=%s", exc.code)
            return
        if chat_id == self.settings.source_group_id:
            with self.db.transaction() as conn:
                record_bot_message(
                    conn,
                    chat_id,
                    sent_id,
                    to_iso(ensure_utc(self.clock())),
                )

    # ================================================================== reactions
    async def handle_reaction(self, event: ReactionEvent) -> None:
        if event.chat_id != self.settings.source_group_id:
            return
        now_iso = to_iso(ensure_utc(self.clock()))
        trigger = False
        with self.db.transaction() as conn:
            if not mark_update_processed(conn, event.update_id, now_iso):
                return
            if is_bot_message(conn, event.chat_id, event.message_id):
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
            if is_bot_message(conn, event.chat_id, event.message_id):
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
        now = ensure_utc(self.clock())
        now_iso = to_iso(now)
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
        if self.banger_votes is not None:
            await self.banger_votes.on_poll_update(event.poll_id, now)

    # =============================================================== admin texts
    def _build_status_text(self, now: datetime) -> str:
        with self.db.read() as conn:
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
            voting = conn.execute(
                "SELECT COUNT(*) AS n FROM messages WHERE archive_state = 'voting'"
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
            "Stato",
            f"Ora: {format_local(now, self.tz, '%d/%m %H:%M')}",
            f"Messaggi: {observed} · archiviati {archived} · in coda {pending} · falliti {failed}",
            f"Sondaggi aperti: {open_polls}",
            f"In votazione: {voting}",
            f"Mensili in corso: {monthly_open}",
        ]
        if tournaments:
            lines.append(
                "Tornei: "
                + ", ".join(f"{r['year']} ({r['status']})" for r in tournaments)
            )
        else:
            lines.append("Tornei: nessuno")
        return "\n".join(lines)

    def _build_polls_text(self, now: datetime) -> str:
        kind_labels = {
            "monthly": "Mensile",
            "monthly_tiebreak": "Spareggio mensile",
            "tournament": "Torneo",
            "tournament_tiebreak": "Spareggio torneo",
            "manual": "Sondaggio manuale",
            "manual_tiebreak": "Spareggio sondaggio manuale",
            "banger": "Voto banger",
        }
        with self.db.read() as conn:
            open_rows = list_open_polls(conn)
            closed_rows = list_recent_closed_polls(conn, limit=5)
        lines = ["Sondaggi"]
        if not open_rows:
            lines.append("Nessun sondaggio aperto")
        else:
            lines.append("Aperti:")
            for row in open_rows:
                counts = get_counts(row)
                count_text = " ".join(
                    f"{c['label']}={c['voter_count']}" for c in counts
                )
                close_text = format_local(
                    from_iso(row["close_at_utc"]), self.tz, "%d/%m %H:%M"
                )
                lines.append(
                    f"- {kind_labels.get(row['kind'], row['kind'])} · chiude {close_text} · "
                    f"{row['total_voters'] or 0} voti · {count_text or 'nessun voto'}"
                )
        if closed_rows:
            lines.append("Ultimi chiusi:")
            for row in closed_rows:
                counts = get_counts(row)
                count_text = " ".join(
                    f"{c['label']}={c['voter_count']}" for c in counts
                )
                closed_text = format_local(
                    from_iso(row["closed_at_utc"]), self.tz, "%d/%m %H:%M"
                ) if row["closed_at_utc"] else "?"
                lines.append(
                    f"- {kind_labels.get(row['kind'], row['kind'])} · chiuso {closed_text} · "
                    f"{row['total_voters'] or 0} voti · {count_text or 'nessun voto'}"
                )
        return "\n".join(lines)
