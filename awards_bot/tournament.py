"""Torneo annuale a eliminazione fra messaggi, votato nel canale privato."""

from __future__ import annotations

import json
import logging
import random
import sqlite3
from datetime import datetime, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .archive import ArchiveService
from .config import Settings
from .db import Database
from .gateway import Gateway
from .links import channel_message_link
from .models import GatewayError
from .polls import (
    due_open_polls,
    get_counts,
    get_options,
    get_poll_by_poll_id,
    insert_poll,
    mark_poll_closed,
)
from .store import total_reactions
from .timeutil import (
    ITALIAN_MONTHS,
    ensure_utc,
    format_local,
    from_iso,
    to_iso,
)

logger = logging.getLogger(__name__)

NotifyAdmins = Callable[[str], Awaitable[None]]

TERMINAL_DECEMBER_STATUSES = ("resolved", "no_poll", "awaiting_admin", "failed")

_MATCH_FIELDS = frozenset(
    {
        "status",
        "intro_channel_message_id",
        "poll_id",
        "poll_message_id",
        "tiebreak_poll_id",
        "tiebreak_poll_message_id",
        "winner_seed",
        "results_json",
        "error_code",
        "updated_at_utc",
    }
)


def round_name_for_matches(matches_in_round: int) -> str:
    if matches_in_round >= 8:
        return "Ottavi di finale"
    if matches_in_round == 4:
        return "Quarti di finale"
    if matches_in_round == 2:
        return "Semifinali"
    return "Finale"


def seed_order(bracket_size: int) -> list[int]:
    """Ordine di posizioni del tabellone per il seeding standard."""
    if bracket_size <= 1:
        return [1]
    if bracket_size == 2:
        return [1, 2]
    prev = seed_order(bracket_size // 2)
    result: list[int] = []
    for seed in prev:
        result.append(seed)
        result.append(bracket_size + 1 - seed)
    return result


class TournamentService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        gateway: Gateway,
        archive: ArchiveService,
        clock: Callable[[], datetime],
        notify_admins: NotifyAdmins,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.gateway = gateway
        self.archive = archive
        self.clock = clock
        self.notify_admins = notify_admins
        self.rng = rng or random.SystemRandom()
        self.tz = ZoneInfo(settings.timezone)

    # ------------------------------------------------------------------ helpers
    def _get_tournament(self, tournament_id: int) -> sqlite3.Row | None:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT * FROM tournaments WHERE id = ?", (tournament_id,)
            ).fetchone()

    def _get_match(self, match_id: int) -> sqlite3.Row | None:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT * FROM tournament_matches WHERE id = ?", (match_id,)
            ).fetchone()

    def _update_match(self, match_id: int, **fields) -> None:
        invalid = set(fields) - _MATCH_FIELDS
        if invalid:
            raise ValueError(f"Campi match non ammessi: {sorted(invalid)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = list(fields.values()) + [match_id]
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE tournament_matches SET {assignments} WHERE id = ?", values
            )

    def _participant(self, conn: sqlite3.Connection, tournament_id: int, seed: int | None) -> sqlite3.Row | None:
        if seed is None:
            return None
        return conn.execute(
            """
            SELECT * FROM tournament_participants
            WHERE tournament_id = ? AND seed = ?
            """,
            (tournament_id, seed),
        ).fetchone()

    def _option_text(self, label: str, date_iso: str | None) -> str:
        if date_iso:
            try:
                local = from_iso(date_iso).astimezone(self.tz)
                return f"{label} · {local.strftime('%d/%m')}"
            except ValueError:
                pass
        return label

    def _candidate_line(
        self, conn: sqlite3.Connection, tournament_id: int, seed: int | None, label: str
    ) -> str:
        participant = self._participant(conn, tournament_id, seed)
        if participant is None:
            return f"{label} — passaggio diretto"
        chat_id = int(participant["chat_id"])
        message_id = int(participant["message_id"])
        row = conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        date_text = "?"
        reactions = 0
        replies = 0
        header_id = None
        if row is not None:
            if row["date_utc"]:
                try:
                    date_text = from_iso(row["date_utc"]).astimezone(self.tz).strftime("%d/%m")
                except ValueError:
                    date_text = "?"
            reactions = total_reactions(conn, chat_id, message_id)
            replies = int(row["reply_count"])
            header_id = row["archive_header_id"]
        if header_id is not None:
            link = channel_message_link(self.settings.private_channel_id, int(header_id))
            archive_part = f' · <a href="{link}">archivio</a>'
        else:
            archive_part = ""
        return (
            f"{label} — {date_text} · ⭐ {reactions} · 💬 {replies}{archive_part}"
        )

    # -------------------------------------------------------------- annual tick
    async def tick(self, now: datetime) -> None:
        now = ensure_utc(now)
        await self._ensure_annual_tournament(now)
        await self._close_due_polls(now)
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT id FROM tournaments WHERE status = 'active' ORDER BY id"
            ).fetchall()
        for row in rows:
            try:
                await self._tick_tournament(int(row["id"]), now)
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore torneo: %s", type(exc).__name__)

    async def _ensure_annual_tournament(self, now: datetime) -> None:
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT year FROM monthly_runs
                WHERE month = 12 AND status IN (?, ?, ?, ?)
                ORDER BY year DESC LIMIT 1
                """,
                TERMINAL_DECEMBER_STATUSES,
            ).fetchone()
            if row is None:
                return
            year = int(row["year"])
            existing = conn.execute(
                "SELECT id FROM tournaments WHERE year = ?", (year,)
            ).fetchone()
        if existing is not None:
            return
        await self.ensure_annual_tournament(year, now)

    def _select_participants(self, conn: sqlite3.Connection, year: int) -> list[dict]:
        runs = conn.execute(
            """
            SELECT * FROM monthly_runs
            WHERE year = ? AND month BETWEEN 1 AND 12
            ORDER BY month
            """,
            (year,),
        ).fetchall()
        selected: list[dict] = []
        seen: set[tuple[int, int]] = set()

        for run in runs:
            if run["status"] != "resolved" or run["winner_message_id"] is None:
                continue
            key = (int(run["winner_chat_id"]), int(run["winner_message_id"]))
            if key in seen:
                continue
            seen.add(key)
            selected.append(
                {
                    "chat_id": key[0],
                    "message_id": key[1],
                    "source": "monthly_winner",
                    "source_month": int(run["month"]),
                }
            )

        limit = 16
        mode = self.settings.tournament_extra_finalists
        if mode == "runner_up" and len(selected) < limit:
            runners: list[dict] = []
            for run in runs:
                if run["status"] != "resolved" or run["winner_message_id"] is None:
                    continue
                try:
                    results = json.loads(run["results_json"] or "[]")
                except (ValueError, TypeError):
                    results = []
                if not isinstance(results, list) or len(results) < 2:
                    continue
                for candidate in results[1:]:
                    if not isinstance(candidate, dict):
                        continue
                    try:
                        key = (int(candidate["chat_id"]), int(candidate["message_id"]))
                        votes = int(candidate.get("voter_count", 0))
                    except (KeyError, TypeError, ValueError):
                        continue
                    if key == (int(run["winner_chat_id"]), int(run["winner_message_id"])):
                        continue
                    runners.append(
                        {
                            "chat_id": key[0],
                            "message_id": key[1],
                            "source": "runner_up",
                            "source_month": int(run["month"]),
                            "votes": votes,
                        }
                    )
                    break  # solo il secondo classificato del mese
            runners.sort(key=lambda r: (-int(r["votes"]), int(r["source_month"] or 0)))
            for candidate in runners:
                if len(selected) >= limit:
                    break
                key = (candidate["chat_id"], candidate["message_id"])
                if key in seen:
                    continue
                seen.add(key)
                selected.append(
                    {
                        "chat_id": candidate["chat_id"],
                        "message_id": candidate["message_id"],
                        "source": "runner_up",
                        "source_month": candidate["source_month"],
                    }
                )

        if mode == "top_ranked" and len(selected) < limit:
            start_local = datetime(year, 1, 1, tzinfo=self.tz)
            end_local = datetime(year + 1, 1, 1, tzinfo=self.tz)
            rows = conn.execute(
                """
                SELECT m.chat_id, m.message_id, m.date_utc, m.reply_count,
                       COALESCE((
                           SELECT SUM(r.count) FROM reaction_counts r
                           WHERE r.chat_id = m.chat_id AND r.message_id = m.message_id
                       ), 0) AS reaction_total
                FROM messages m
                WHERE m.chat_id = ? AND m.archive_state = 'archived'
                  AND m.date_utc IS NOT NULL
                  AND m.date_utc >= ? AND m.date_utc < ?
                ORDER BY reaction_total DESC, m.reply_count DESC,
                         m.date_utc ASC, m.message_id ASC
                """,
                (
                    self.settings.source_group_id,
                    to_iso(start_local),
                    to_iso(end_local),
                ),
            ).fetchall()
            for row in rows:
                if len(selected) >= limit:
                    break
                key = (int(row["chat_id"]), int(row["message_id"]))
                if key in seen:
                    continue
                seen.add(key)
                selected.append(
                    {
                        "chat_id": key[0],
                        "message_id": key[1],
                        "source": "top_ranked",
                        "source_month": None,
                    }
                )
        return selected[:limit]

    async def ensure_annual_tournament(self, year: int, now: datetime) -> int:
        now = ensure_utc(now)
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM tournaments WHERE year = ?", (year,)
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            participants = self._select_participants(conn, year)
            n = len(participants)
            if n < 2:
                cur = conn.execute(
                    """
                    INSERT INTO tournaments
                        (year, status, bracket_size, participant_count, note,
                         created_at_utc, updated_at_utc, completed_at_utc)
                    VALUES (?, 'not_held', 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        year,
                        n,
                        "candidati insufficienti",
                        to_iso(now),
                        to_iso(now),
                        to_iso(now),
                    ),
                )
                tournament_id = int(cur.lastrowid)
                not_held = True
            else:
                not_held = False
                bracket_size = 1 << (n - 1).bit_length()
                if self.settings.tournament_seeding == "random":
                    self.rng.shuffle(participants)
                cur = conn.execute(
                    """
                    INSERT INTO tournaments
                        (year, status, bracket_size, participant_count,
                         created_at_utc, updated_at_utc)
                    VALUES (?, 'active', ?, ?, ?, ?)
                    """,
                    (year, bracket_size, n, to_iso(now), to_iso(now)),
                )
                tournament_id = int(cur.lastrowid)
                for idx, p in enumerate(participants, 1):
                    conn.execute(
                        """
                        INSERT INTO tournament_participants
                            (tournament_id, seed, chat_id, message_id, source, source_month)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tournament_id,
                            idx,
                            int(p["chat_id"]),
                            int(p["message_id"]),
                            str(p["source"]),
                            p.get("source_month"),
                        ),
                    )
                positions = seed_order(bracket_size)
                seed_to_participant = {i: p for i, p in enumerate(participants, 1)}
                matches_count = bracket_size // 2
                round_name = round_name_for_matches(matches_count)
                conn.execute(
                    """
                    INSERT INTO tournament_rounds
                        (tournament_id, round_no, name, status)
                    VALUES (?, 1, ?, 'pending')
                    """,
                    (tournament_id, round_name),
                )
                for slot in range(1, matches_count + 1):
                    seed_a = positions[(slot - 1) * 2]
                    seed_b = positions[(slot - 1) * 2 + 1]
                    a = seed_to_participant.get(seed_a)
                    b = seed_to_participant.get(seed_b)
                    if a is None and b is None:
                        continue
                    if a is None or b is None:
                        status = "bye"
                        winner_seed = seed_a if a is not None else seed_b
                    else:
                        status = "pending"
                        winner_seed = None
                    conn.execute(
                        """
                        INSERT INTO tournament_matches
                            (tournament_id, round_no, slot, seed_a, seed_b, status,
                             winner_seed, created_at_utc, updated_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tournament_id,
                            1,
                            slot,
                            seed_a if a is not None else None,
                            seed_b if b is not None else None,
                            status,
                            winner_seed,
                            to_iso(now),
                            to_iso(now),
                        ),
                    )
        logger.info("Torneo annuale %s creato (partecipanti=%s)", year, n)
        if not_held:
            await self._post_not_held(year, n)
        else:
            await self._ensure_intro(tournament_id, now)
        return tournament_id

    async def _post_not_held(self, year: int, participants: int) -> None:
        text = (
            f"🏆 <b>Torneo annuale {year}</b>\n"
            f"Candidati sufficienti non disponibili ({participants}): il torneo non viene organizzato."
        )
        try:
            await self.gateway.send_message(
                self.settings.private_channel_id, text, parse_mode="HTML"
            )
        except GatewayError as exc:
            logger.warning("Avviso torneo non inviato: codice=%s", exc.code)

    async def _ensure_intro(self, tournament_id: int, now: datetime) -> bool:
        tournament = self._get_tournament(tournament_id)
        if tournament is None:
            return False
        if tournament["intro_channel_message_id"] is not None:
            return True
        year = int(tournament["year"])
        n = int(tournament["participant_count"])
        size = int(tournament["bracket_size"])
        total_rounds = size.bit_length() - 1
        lines = [
            f"🏆 <b>Torneo annuale {year}</b>",
            f"Partecipanti: {n} · Tabellone: {size} · Turni: {total_rounds}",
        ]
        if n < size:
            lines.append(
                f"Tabellone ridotto: {size - n} passaggi diretti al primo turno."
            )
        lines.append("Ogni sfida è un sondaggio anonimo a scelta singola; in caso di parità si va allo spareggio.")
        text = "\n".join(lines)
        try:
            msg_id = await self.gateway.send_message(
                self.settings.private_channel_id, text, parse_mode="HTML"
            )
        except GatewayError as exc:
            logger.warning("Introduzione torneo non pubblicata: codice=%s", exc.code)
            return False
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE tournaments
                SET intro_channel_message_id = ?, updated_at_utc = ?
                WHERE id = ?
                """,
                (msg_id, to_iso(now), tournament_id),
            )
        return True

    # ------------------------------------------------------------- tournament
    async def _tick_tournament(self, tournament_id: int, now: datetime) -> None:
        tournament = self._get_tournament(tournament_id)
        if tournament is None or tournament["status"] != "active":
            return
        if not await self._ensure_intro(tournament_id, now):
            return

        # Stati di creazione interrotti da un riavvio: non si duplicano i sondaggi.
        with self.db.read() as conn:
            stuck = conn.execute(
                """
                SELECT * FROM tournament_matches
                WHERE tournament_id = ?
                  AND ((status = 'creating_poll' AND poll_id IS NULL)
                    OR (status = 'creating_tiebreak' AND tiebreak_poll_id IS NULL))
                """,
                (tournament_id,),
            ).fetchall()
        for match in stuck:
            await self._set_awaiting_admin(
                tournament_id,
                int(match["round_no"]),
                int(match["id"]),
                "poll_creation_interrupted",
                now,
                "Creazione sondaggio del torneo interrotta da un riavvio: serve verifica manuale.",
            )
        if stuck:
            return

        total_rounds = int(tournament["bracket_size"]).bit_length() - 1
        for _ in range(total_rounds + 2):
            tournament = self._get_tournament(tournament_id)
            if tournament is None or tournament["status"] != "active":
                return
            with self.db.read() as conn:
                rnd = conn.execute(
                    """
                    SELECT * FROM tournament_rounds
                    WHERE tournament_id = ?
                    ORDER BY round_no DESC LIMIT 1
                    """,
                    (tournament_id,),
                ).fetchone()
                if rnd is None:
                    return
                round_no = int(rnd["round_no"])
                matches = conn.execute(
                    """
                    SELECT * FROM tournament_matches
                    WHERE tournament_id = ? AND round_no = ?
                    ORDER BY slot
                    """,
                    (tournament_id, round_no),
                ).fetchall()
            if rnd["status"] == "awaiting_admin" or tournament["status"] == "awaiting_admin":
                return

            if rnd["status"] in ("pending", "starting"):
                await self._start_round(tournament_id, round_no, now)
                with self.db.read() as conn:
                    refreshed = conn.execute(
                        "SELECT status FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                        (tournament_id, round_no),
                    ).fetchone()
                if refreshed is None or refreshed["status"] in ("pending", "starting"):
                    return

            # Fase di voto: gestisce spareggi in attesa e avanzamento.
            with self.db.read() as conn:
                matches = conn.execute(
                    """
                    SELECT * FROM tournament_matches
                    WHERE tournament_id = ? AND round_no = ?
                    ORDER BY slot
                    """,
                    (tournament_id, round_no),
                ).fetchall()
            for match in matches:
                if match["status"] == "tiebreak_pending":
                    await self._create_match_tiebreak(int(match["id"]), now)
            with self.db.read() as conn:
                matches = conn.execute(
                    """
                    SELECT * FROM tournament_matches
                    WHERE tournament_id = ? AND round_no = ?
                    ORDER BY slot
                    """,
                    (tournament_id, round_no),
                ).fetchall()
            statuses = [str(m["status"]) for m in matches]
            if "awaiting_admin" in statuses:
                await self._notify_once_awaiting(tournament, round_no, now)
                return
            if any(s in ("tiebreak_pending", "creating_tiebreak") for s in statuses):
                return
            if all(s in ("bye", "completed") for s in statuses):
                advanced = await self._complete_round(tournament_id, round_no, total_rounds, now)
                if not advanced:
                    return
                continue
            if any(s in ("poll_open", "tiebreak_open", "tiebreak_pending", "creating_poll") for s in statuses):
                new_round_status = (
                    "tiebreak_open"
                    if "tiebreak_open" in statuses
                    else "poll_open"
                )
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE tournament_rounds SET status = ?
                        WHERE tournament_id = ? AND round_no = ?
                          AND status NOT IN ('awaiting_admin', 'completed')
                        """,
                        (new_round_status, tournament_id, round_no),
                    )
                return
            return

    async def _start_round(self, tournament_id: int, round_no: int, now: datetime) -> None:
        with self.db.transaction() as conn:
            rnd = conn.execute(
                "SELECT * FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                (tournament_id, round_no),
            ).fetchone()
            if rnd is None or rnd["status"] not in ("pending", "starting"):
                return
            if rnd["close_at_utc"] is None:
                close_at = now + timedelta(hours=self.settings.tournament_round_hours)
                conn.execute(
                    """
                    UPDATE tournament_rounds
                    SET status = 'starting', started_at_utc = ?, close_at_utc = ?
                    WHERE tournament_id = ? AND round_no = ?
                    """,
                    (to_iso(now), to_iso(close_at), tournament_id, round_no),
                )
            rnd = conn.execute(
                "SELECT * FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                (tournament_id, round_no),
            ).fetchone()
            close_at = from_iso(rnd["close_at_utc"])
            matches = conn.execute(
                """
                SELECT * FROM tournament_matches
                WHERE tournament_id = ? AND round_no = ?
                ORDER BY slot
                """,
                (tournament_id, round_no),
            ).fetchall()
        round_name = str(rnd["name"])
        total_matches = len(matches)
        channel_id = self.settings.private_channel_id

        for match in matches:
            if match["status"] != "pending":
                continue
            match_id = int(match["id"])
            seed_a = match["seed_a"]
            seed_b = match["seed_b"]
            # Assicura l'archiviazione dei due candidati (di norma già archiviasti).
            for seed in (seed_a, seed_b):
                with self.db.read() as conn:
                    participant = self._participant(conn, tournament_id, seed)
                if participant is None:
                    continue
                outcome = await self.archive.archive_message(
                    int(participant["chat_id"]),
                    int(participant["message_id"]),
                    reason="tournament",
                )
                if outcome.status in ("pending", "in_progress"):
                    return
                if outcome.status not in ("archived", "already"):
                    await self._set_awaiting_admin(
                        tournament_id,
                        round_no,
                        match_id,
                        "archive_failed",
                        now,
                        "Torneo: archiviazione di un candidato non riuscita. Serve verifica manuale.",
                    )
                    return

            if match["intro_channel_message_id"] is None:
                with self.db.read() as conn:
                    line_a = self._candidate_line(conn, tournament_id, seed_a, "🅰️")
                    line_b = self._candidate_line(conn, tournament_id, seed_b, "🅱️")
                text = "\n".join(
                    [
                        f"🏆 <b>Torneo {int(self._get_tournament(tournament_id)['year'])} · {round_name} · Sfida {int(match['slot'])}/{total_matches}</b>",
                        line_a,
                        line_b,
                        "Sondaggio anonimo a scelta singola. In caso di parità si va allo spareggio.",
                    ]
                )
                try:
                    intro_id = await self.gateway.send_message(
                        channel_id, text, parse_mode="HTML"
                    )
                except GatewayError as exc:
                    logger.warning("Scheda sfida non pubblicata: codice=%s", exc.code)
                    if exc.retryable:
                        return
                    await self._set_awaiting_admin(
                        tournament_id,
                        round_no,
                        match_id,
                        exc.code,
                        now,
                        "Torneo: impossibile pubblicare una sfida. Serve verifica manuale.",
                    )
                    return
                self._update_match(
                    match_id,
                    intro_channel_message_id=intro_id,
                    updated_at_utc=to_iso(now),
                )

            # Segna la creazione del sondaggio per evitare duplicati dopo un riavvio.
            self._update_match(
                match_id, status="creating_poll", updated_at_utc=to_iso(now)
            )
            with self.db.read() as conn:
                pa = self._participant(conn, tournament_id, seed_a)
                pb = self._participant(conn, tournament_id, seed_b)
                ma = conn.execute(
                    "SELECT date_utc FROM messages WHERE chat_id = ? AND message_id = ?",
                    (int(pa["chat_id"]), int(pa["message_id"])),
                ).fetchone()
                mb = conn.execute(
                    "SELECT date_utc FROM messages WHERE chat_id = ? AND message_id = ?",
                    (int(pb["chat_id"]), int(pb["message_id"])),
                ).fetchone()
            date_a = ma["date_utc"] if ma is not None else None
            date_b = mb["date_utc"] if mb is not None else None
            options_meta = [
                {
                    "label": "A",
                    "text": self._option_text("A", date_a),
                    "seed": int(seed_a),
                    "chat_id": int(pa["chat_id"]),
                    "message_id": int(pa["message_id"]),
                    "date_iso": date_a,
                },
                {
                    "label": "B",
                    "text": self._option_text("B", date_b),
                    "seed": int(seed_b),
                    "chat_id": int(pb["chat_id"]),
                    "message_id": int(pb["message_id"]),
                    "date_iso": date_b,
                },
            ]
            tournament_row = self._get_tournament(tournament_id)
            assert tournament_row is not None
            question = (
                f"Torneo {int(tournament_row['year'])} · {round_name} · "
                f"Sfida {int(match['slot'])}: A o B?"
            )
            try:
                sent = await self.gateway.send_poll(
                    channel_id, question, [m["text"] for m in options_meta]
                )
            except GatewayError as exc:
                logger.warning("Sondaggio torneo non creato: codice=%s", exc.code)
                if exc.retryable:
                    self._update_match(
                        match_id, status="pending", updated_at_utc=to_iso(now)
                    )
                    return
                await self._set_awaiting_admin(
                    tournament_id,
                    round_no,
                    match_id,
                    exc.code,
                    now,
                    "Torneo: impossibile creare un sondaggio. Serve verifica manuale.",
                )
                return
            with self.db.transaction() as conn:
                insert_poll(
                    conn,
                    sent=sent,
                    chat_id=channel_id,
                    kind="tournament",
                    ref_id=match_id,
                    question=question,
                    options_meta=options_meta,
                    created_at=now,
                    close_at=close_at,
                )
                conn.execute(
                    """
                    UPDATE tournament_matches
                    SET status = 'poll_open', poll_id = ?, poll_message_id = ?,
                        updated_at_utc = ?, error_code = NULL
                    WHERE id = ?
                    """,
                    (sent.poll_id, sent.message_id, to_iso(now), match_id),
                )

        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT status FROM tournament_matches WHERE tournament_id = ? AND round_no = ?",
                (tournament_id, round_no),
            ).fetchall()
            statuses = [str(r["status"]) for r in rows]
            if "awaiting_admin" in statuses:
                pass
            elif all(s in ("bye", "completed", "poll_open") for s in statuses):
                conn.execute(
                    """
                    UPDATE tournament_rounds SET status = 'poll_open'
                    WHERE tournament_id = ? AND round_no = ?
                      AND status IN ('pending', 'starting')
                    """,
                    (tournament_id, round_no),
                )

    # ------------------------------------------------------- poll close/resolve
    async def _close_due_polls(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = due_open_polls(conn, to_iso(now))
        for poll_row in rows:
            if str(poll_row["kind"]) not in ("tournament", "tournament_tiebreak"):
                continue
            try:
                await self._close_poll(poll_row, now)
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore chiusura sondaggio torneo: %s", type(exc).__name__)

    async def _close_poll(self, poll_row: sqlite3.Row, now: datetime) -> None:
        kind = str(poll_row["kind"])
        if poll_row["is_closed"] and poll_row["counts_json"]:
            counts = get_counts(poll_row)
            option_counts = tuple(int(c["voter_count"]) for c in counts)
            total = int(poll_row["total_voters"] or sum(option_counts))
            with self.db.transaction() as conn:
                mark_poll_closed(conn, int(poll_row["id"]), option_counts, total, now)
            with self.db.read() as conn:
                refreshed = conn.execute(
                    "SELECT * FROM polls WHERE id = ?", (int(poll_row["id"]),)
                ).fetchone()
            if refreshed is not None:
                await self._resolve_poll(kind, refreshed, now)
            return
        try:
            snapshot = await self.gateway.stop_poll(
                int(poll_row["chat_id"]), int(poll_row["message_id"])
            )
        except GatewayError as exc:
            logger.warning("Chiusura sondaggio torneo fallita: codice=%s", exc.code)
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
                    await self._resolve_poll(kind, refreshed, now)
                return
            await self._fail_poll(poll_row, exc.code, now)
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
            await self._resolve_poll(kind, refreshed, now)

    async def _fail_poll(self, poll_row: sqlite3.Row, code: str, now: datetime) -> None:
        match = self._get_match(int(poll_row["ref_id"]))
        if match is None:
            return
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE polls SET status = 'error' WHERE id = ?", (int(poll_row["id"]),)
            )
        await self._set_awaiting_admin(
            int(match["tournament_id"]),
            int(match["round_no"]),
            int(match["id"]),
            code,
            now,
            f"Torneo: chiusura sondaggio non riuscita (codice {code}). Serve verifica manuale.",
        )

    async def _resolve_poll(self, kind: str, poll_row: sqlite3.Row, now: datetime) -> None:
        options = get_options(poll_row)
        counts = get_counts(poll_row)
        results: list[dict] = []
        for idx, meta in enumerate(options):
            item = dict(meta)
            item["voter_count"] = int(counts[idx]["voter_count"]) if idx < len(counts) else 0
            results.append(item)
        if not results:
            return
        results.sort(key=lambda r: (-int(r["voter_count"]), str(r.get("label"))))
        match_id = int(poll_row["ref_id"])
        match = self._get_match(match_id)
        if match is None:
            return
        tournament_id = int(match["tournament_id"])
        round_no = int(match["round_no"])
        top = int(results[0]["voter_count"])
        tied = [r for r in results if int(r["voter_count"]) == top]

        if kind == "tournament":
            if match["status"] != "poll_open":
                return
            if len(tied) == 1:
                self._update_match(
                    match_id,
                    status="completed",
                    winner_seed=int(tied[0]["seed"]),
                    results_json=json.dumps(results),
                    updated_at_utc=to_iso(now),
                )
            else:
                self._update_match(
                    match_id,
                    status="tiebreak_pending",
                    results_json=json.dumps(results),
                    updated_at_utc=to_iso(now),
                )
                await self._create_match_tiebreak(match_id, now)
            return

        # tournament_tiebreak
        if match["status"] != "tiebreak_open":
            return
        if len(tied) > 1:
            with self.db.read() as conn:
                tournament_row = conn.execute(
                    "SELECT year FROM tournaments WHERE id = ?", (tournament_id,)
                ).fetchone()
                round_row = conn.execute(
                    "SELECT name FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                    (tournament_id, round_no),
                ).fetchone()
            year = int(tournament_row["year"]) if tournament_row is not None else 0
            round_name = (
                str(round_row["name"]) if round_row is not None else f"turno {round_no}"
            )
            slot = int(match["slot"])
            tied_sorted = sorted(tied, key=lambda r: str(r.get("label")))
            labels = ", ".join(str(r.get("label")) for r in tied_sorted)
            first_label = str(tied_sorted[0].get("label"))
            await self._set_awaiting_admin(
                tournament_id,
                round_no,
                match_id,
                "tiebreak_tie",
                now,
                (
                    f"Torneo {year}: parità persistente nello spareggio "
                    f"({round_name}, sfida {slot}; candidati: {labels}). "
                    f"Nessun vincitore scelto. Usa: /risolvi torneo {year} "
                    f"{round_no} {slot} <ETICHETTA> "
                    f"(es. /risolvi torneo {year} {round_no} {slot} {first_label})."
                ),
            )
            return
        self._update_match(
            match_id,
            status="completed",
            winner_seed=int(tied[0]["seed"]),
            results_json=json.dumps(results),
            updated_at_utc=to_iso(now),
        )

    async def _create_match_tiebreak(self, match_id: int, now: datetime) -> None:
        match = self._get_match(match_id)
        if match is None or match["status"] != "tiebreak_pending":
            return
        tournament_id = int(match["tournament_id"])
        round_no = int(match["round_no"])
        with self.db.read() as conn:
            poll_row = get_poll_by_poll_id(conn, str(match["poll_id"] or ""))
            rnd = conn.execute(
                "SELECT * FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                (tournament_id, round_no),
            ).fetchone()
        if poll_row is None or rnd is None:
            await self._set_awaiting_admin(
                tournament_id,
                round_no,
                match_id,
                "missing_poll",
                now,
                "Torneo: spareggio non avviabile per dati mancanti. Serve verifica manuale.",
            )
            return
        options = get_options(poll_row)
        counts = get_counts(poll_row)
        if not options or not counts:
            await self._set_awaiting_admin(
                tournament_id,
                round_no,
                match_id,
                "missing_counts",
                now,
                "Torneo: spareggio non avviabile per conteggi mancanti. Serve verifica manuale.",
            )
            return
        top = max(int(c["voter_count"]) for c in counts)
        count_by_label = {str(c["label"]): int(c["voter_count"]) for c in counts}
        tied = sorted(
            [
                meta
                for meta in options
                if count_by_label.get(str(meta.get("label")), 0) == top
            ],
            key=lambda m: str(m.get("label")),
        )
        if len(tied) < 2:
            await self._set_awaiting_admin(
                tournament_id,
                round_no,
                match_id,
                "missing_tie",
                now,
                "Torneo: spareggio non determinabile. Serve verifica manuale.",
            )
            return
        self._update_match(
            match_id, status="creating_tiebreak", updated_at_utc=to_iso(now)
        )
        tournament = self._get_tournament(tournament_id)
        assert tournament is not None
        question = (
            f"Spareggio — Torneo {int(tournament['year'])} · {rnd['name']} · "
            f"Sfida {int(match['slot'])}"
        )
        option_texts = [str(meta.get("text") or meta.get("label")) for meta in tied]
        channel_id = self.settings.private_channel_id
        try:
            sent = await self.gateway.send_poll(channel_id, question, option_texts)
        except GatewayError as exc:
            logger.warning("Spareggio torneo non creato: codice=%s", exc.code)
            if exc.retryable:
                self._update_match(
                    match_id, status="tiebreak_pending", updated_at_utc=to_iso(now)
                )
                return
            await self._set_awaiting_admin(
                tournament_id,
                round_no,
                match_id,
                exc.code,
                now,
                f"Torneo: impossibile creare uno spareggio (codice {exc.code}). Serve verifica manuale.",
            )
            return
        close_at = now + timedelta(hours=self.settings.tiebreak_vote_hours)
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="tournament_tiebreak",
                ref_id=match_id,
                question=question,
                options_meta=tied,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE tournament_matches
                SET status = 'tiebreak_open', tiebreak_poll_id = ?,
                    tiebreak_poll_message_id = ?, updated_at_utc = ?, error_code = NULL
                WHERE id = ?
                """,
                (sent.poll_id, sent.message_id, to_iso(now), match_id),
            )
            conn.execute(
                """
                UPDATE tournament_rounds SET status = 'tiebreak_open'
                WHERE tournament_id = ? AND round_no = ?
                  AND status NOT IN ('awaiting_admin', 'completed')
                """,
                (tournament_id, round_no),
            )

    # ---------------------------------------------------------- round advance
    async def _complete_round(
        self, tournament_id: int, round_no: int, total_rounds: int, now: datetime
    ) -> bool:
        next_round_created = False
        finished = False
        champion: sqlite3.Row | None = None
        with self.db.transaction() as conn:
            matches = conn.execute(
                """
                SELECT * FROM tournament_matches
                WHERE tournament_id = ? AND round_no = ?
                ORDER BY slot
                """,
                (tournament_id, round_no),
            ).fetchall()
            if not matches or any(m["status"] not in ("bye", "completed") for m in matches):
                return False
            conn.execute(
                """
                UPDATE tournament_rounds SET status = 'completed'
                WHERE tournament_id = ? AND round_no = ?
                """,
                (tournament_id, round_no),
            )
            if round_no >= total_rounds:
                final = matches[-1]
                winner_seed = final["winner_seed"]
                champion = self._participant(conn, tournament_id, winner_seed)
                conn.execute(
                    """
                    UPDATE tournaments
                    SET status = 'completed', champion_chat_id = ?, champion_message_id = ?,
                        updated_at_utc = ?, completed_at_utc = ?
                    WHERE id = ?
                    """,
                    (
                        int(champion["chat_id"]) if champion is not None else None,
                        int(champion["message_id"]) if champion is not None else None,
                        to_iso(now),
                        to_iso(now),
                        tournament_id,
                    ),
                )
                finished = True
            else:
                existing = conn.execute(
                    "SELECT 1 FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                    (tournament_id, round_no + 1),
                ).fetchone()
                if existing is None:
                    winners = [int(m["winner_seed"]) for m in matches if m["winner_seed"] is not None]
                    next_matches = len(winners) // 2
                    name = round_name_for_matches(next_matches)
                    conn.execute(
                        """
                        INSERT INTO tournament_rounds
                            (tournament_id, round_no, name, status)
                        VALUES (?, ?, ?, 'pending')
                        """,
                        (tournament_id, round_no + 1, name),
                    )
                    for slot in range(1, next_matches + 1):
                        seed_a = winners[(slot - 1) * 2]
                        seed_b = winners[(slot - 1) * 2 + 1]
                        conn.execute(
                            """
                            INSERT INTO tournament_matches
                                (tournament_id, round_no, slot, seed_a, seed_b, status,
                                 created_at_utc, updated_at_utc)
                            VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                            """,
                            (
                                tournament_id,
                                round_no + 1,
                                slot,
                                seed_a,
                                seed_b,
                                to_iso(now),
                                to_iso(now),
                            ),
                        )
                    next_round_created = True
        if finished:
            if champion is not None:
                await self._announce_champion(tournament_id, now)
            return False
        return next_round_created

    async def resolve_tie(
        self,
        year: int,
        round_no: int,
        slot: int,
        label: str,
        now: datetime,
    ) -> str:
        """Risolve una parità persistente del torneo e fa ripartire il processo."""
        now = ensure_utc(now)
        wanted = label.strip().upper()
        with self.db.read() as conn:
            tournament = conn.execute(
                "SELECT * FROM tournaments WHERE year = ?", (year,)
            ).fetchone()
            if tournament is None:
                return f"❌ Nessun torneo trovato per l'anno {year}."
            tournament_id = int(tournament["id"])
            rnd = conn.execute(
                "SELECT * FROM tournament_rounds WHERE tournament_id = ? AND round_no = ?",
                (tournament_id, round_no),
            ).fetchone()
            match = conn.execute(
                """
                SELECT * FROM tournament_matches
                WHERE tournament_id = ? AND round_no = ? AND slot = ?
                """,
                (tournament_id, round_no, slot),
            ).fetchone()
            if rnd is None or match is None:
                return (
                    f"❌ Sfida {slot} del turno {round_no} non trovata per il torneo {year}."
                )
            if match["status"] != "awaiting_admin" or match["error_code"] != "tiebreak_tie":
                return (
                    f"ℹ️ La sfida {slot} del turno {round_no} ({rnd['name']}) non è "
                    f"in attesa di una parità da risolvere (stato: {match['status']})."
                )
            tb_poll = get_poll_by_poll_id(conn, str(match["tiebreak_poll_id"] or ""))
            options = get_options(tb_poll) if tb_poll is not None else []
            counts = get_counts(tb_poll) if tb_poll is not None else []

        results: list[dict] = []
        for idx, meta in enumerate(options):
            item = dict(meta)
            item["voter_count"] = (
                int(counts[idx]["voter_count"]) if idx < len(counts) else 0
            )
            results.append(item)
        if not results:
            try:
                parsed = json.loads(match["results_json"] or "[]")
            except (ValueError, TypeError):
                parsed = []
            if isinstance(parsed, list):
                results = [dict(r) for r in parsed if isinstance(r, dict)]
        if not results:
            return (
                "❌ Dati della sfida non disponibili: risoluzione manuale necessaria."
            )

        top = max(int(r.get("voter_count", 0)) for r in results)
        tied = [r for r in results if int(r.get("voter_count", 0)) == top]
        tied.sort(key=lambda r: str(r.get("label")))
        labels = [str(r.get("label")) for r in tied]
        if len(tied) < 2:
            return "ℹ️ La sfida non presenta una parità in attesa."
        if wanted not in labels:
            return (
                f"❌ Etichetta non valida. Candidati in parità: {', '.join(labels)}."
            )
        chosen = next(r for r in tied if str(r.get("label")) == wanted)
        try:
            chosen_seed = int(chosen["seed"])
        except (KeyError, TypeError, ValueError):
            return "❌ Impossibile determinare il candidato scelto: dati incompleti."
        rest = [
            r
            for r in results
            if r is not chosen
        ]
        rest.sort(
            key=lambda r: (-int(r.get("voter_count", 0)), str(r.get("label")))
        )
        final_results = [chosen] + rest
        now_iso = to_iso(now)
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE tournament_matches
                SET status = 'completed', winner_seed = ?, results_json = ?,
                    error_code = NULL, updated_at_utc = ?
                WHERE id = ? AND status = 'awaiting_admin'
                """,
                (
                    chosen_seed,
                    json.dumps(final_results),
                    now_iso,
                    int(match["id"]),
                ),
            )
            if cur.rowcount != 1:
                return "ℹ️ La sfida è già stata risolta."
            remaining = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM tournament_matches
                    WHERE tournament_id = ? AND status = 'awaiting_admin'
                    """,
                    (tournament_id,),
                ).fetchone()["n"]
            )
            if remaining == 0:
                conn.execute(
                    """
                    UPDATE tournaments SET status = 'active', updated_at_utc = ?
                    WHERE id = ? AND status = 'awaiting_admin'
                    """,
                    (now_iso, tournament_id),
                )
                conn.execute(
                    """
                    UPDATE tournament_rounds SET status = 'poll_open'
                    WHERE tournament_id = ? AND round_no = ? AND status = 'awaiting_admin'
                    """,
                    (tournament_id, round_no),
                )
        if remaining > 0:
            return (
                f"✅ Parità risolta nella sfida {slot} del turno {round_no} ({rnd['name']}): "
                f"vince {wanted}. Sfide ancora in attesa di amministratore: {remaining}."
            )
        await self.tick(now)
        after = self._get_tournament(tournament_id)
        suffix = (
            " Torneo concluso: campione annunciato nel canale."
            if after is not None and after["status"] == "completed"
            else " Torneo fatto ripartire."
        )
        return (
            f"✅ Parità risolta nella sfida {slot} del turno {round_no} ({rnd['name']}): "
            f"vince {wanted}.{suffix}"
        )

    async def _announce_champion(self, tournament_id: int, now: datetime) -> None:
        tournament = self._get_tournament(tournament_id)
        if tournament is None or tournament["champion_chat_id"] is None:
            return
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT date_utc, archive_header_id FROM messages WHERE chat_id = ? AND message_id = ?",
                (int(tournament["champion_chat_id"]), int(tournament["champion_message_id"])),
            ).fetchone()
        date_text = "?"
        link_part = ""
        if row is not None:
            if row["date_utc"]:
                try:
                    date_text = from_iso(row["date_utc"]).astimezone(self.tz).strftime("%d/%m/%Y")
                except ValueError:
                    pass
            if row["archive_header_id"] is not None:
                link = channel_message_link(
                    self.settings.private_channel_id, int(row["archive_header_id"])
                )
                link_part = f' · <a href="{link}">archivio</a>'
        text = (
            f"🏆 <b>Torneo annuale {int(tournament['year'])}</b> — Campione: "
            f"messaggio del {date_text}{link_part}"
        )
        try:
            await self.gateway.send_message(
                self.settings.private_channel_id, text, parse_mode="HTML"
            )
        except GatewayError as exc:
            logger.warning("Annuncio campione non pubblicato: codice=%s", exc.code)

    # --------------------------------------------------------------- awaiting
    async def _set_awaiting_admin(
        self,
        tournament_id: int,
        round_no: int,
        match_id: int,
        code: str,
        now: datetime,
        message: str,
    ) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE tournament_matches
                SET status = 'awaiting_admin', error_code = ?, updated_at_utc = ?
                WHERE id = ? AND status NOT IN ('completed', 'bye')
                """,
                (code, to_iso(now), match_id),
            )
            conn.execute(
                """
                UPDATE tournament_rounds SET status = 'awaiting_admin'
                WHERE tournament_id = ? AND round_no = ? AND status != 'completed'
                """,
                (tournament_id, round_no),
            )
            conn.execute(
                """
                UPDATE tournaments
                SET status = 'awaiting_admin', updated_at_utc = ?
                WHERE id = ? AND status = 'active'
                """,
                (to_iso(now), tournament_id),
            )
        logger.warning("Torneo in attesa di amministratore: codice=%s", code)
        await self.notify_admins(message)

    async def _notify_once_awaiting(
        self, tournament: sqlite3.Row, round_no: int, now: datetime
    ) -> None:
        # Notifica già inviata da _set_awaiting_admin; qui si sincronizza solo lo stato.
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE tournaments SET status = 'awaiting_admin', updated_at_utc = ? WHERE id = ? AND status = 'active'",
                (to_iso(now), int(tournament["id"])),
            )
            conn.execute(
                "UPDATE tournament_rounds SET status = 'awaiting_admin' WHERE tournament_id = ? AND round_no = ? AND status != 'completed'",
                (int(tournament["id"]), round_no),
            )
