"""Sondaggi manuali avviati da un amministratore sugli ultimi messaggi archiviati.

La Bot API non permette di leggere la cronologia del canale: i candidati sono
gli ultimi N messaggi archiviati nel canale, di cui il bot conserva solo i
metadati e i riferimenti ai post. L'esito viene salvato come per gli altri
sondaggi (conteggi aggregati, eventuale spareggio, vincitore).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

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
from .timeutil import ensure_utc, format_local, from_iso, to_iso

logger = logging.getLogger(__name__)

NotifyAdmins = Callable[[str], Awaitable[None]]

_MANUAL_FIELDS = frozenset(
    {
        "status",
        "listing_channel_message_id",
        "result_channel_message_id",
        "poll_id",
        "poll_message_id",
        "tiebreak_poll_id",
        "tiebreak_poll_message_id",
        "winner_chat_id",
        "winner_message_id",
        "winner_label",
        "results_json",
        "error_code",
        "updated_at_utc",
        "finalized_at_utc",
    }
)

MANUAL_POLL_MIN_CANDIDATES = 2
MANUAL_POLL_MAX_CANDIDATES = 10
MANUAL_POLL_DEFAULT_CANDIDATES = 5


def format_duration_short(seconds: int) -> str:
    total = int(seconds)
    if 0 < total <= 86400 and total % 86400 == 0:
        # 24 ore si leggono meglio come "24h" che come "1g".
        return f"{total // 3600}h"
    parts: list[str] = []
    days, remaining = divmod(total, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes = remaining // 60
    if days:
        parts.append(f"{days}g")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    return " ".join(parts) or "0m"


class ManualPollService:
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
        self.tz = ZoneInfo(settings.timezone)

    # ------------------------------------------------------------------ helpers
    def _get(self, manual_id: int) -> sqlite3.Row | None:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT * FROM manual_polls WHERE id = ?", (manual_id,)
            ).fetchone()

    def _update(self, manual_id: int, **fields) -> None:
        invalid = set(fields) - _MANUAL_FIELDS
        if invalid:
            raise ValueError(f"Campi manual_polls non ammessi: {sorted(invalid)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = list(fields.values()) + [manual_id]
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE manual_polls SET {assignments} WHERE id = ?", values
            )

    def _option_text(self, label: str, date_iso: str | None) -> str:
        if date_iso:
            try:
                local = from_iso(date_iso).astimezone(self.tz)
                return f"{label} · {local.strftime('%d/%m')}"
            except ValueError:
                pass
        return label

    def _select_candidates(
        self, conn: sqlite3.Connection, count: int
    ) -> list[dict]:
        rows = conn.execute(
            """
            SELECT m.chat_id, m.message_id, m.date_utc, m.reply_count,
                   m.archive_header_id,
                   COALESCE((
                       SELECT SUM(r.count) FROM reaction_counts r
                       WHERE r.chat_id = m.chat_id AND r.message_id = m.message_id
                   ), 0) AS reaction_total
            FROM messages m
            WHERE m.chat_id = ? AND m.archive_state = 'archived'
              AND m.date_utc IS NOT NULL
            ORDER BY COALESCE(m.archived_at, m.date_utc) DESC,
                     m.date_utc DESC, m.message_id DESC
            LIMIT ?
            """,
            (self.settings.source_group_id, count),
        ).fetchall()
        candidates: list[dict] = []
        for idx, row in enumerate(rows):
            label = chr(ord("A") + idx) if idx < 26 else f"C{idx}"
            date_iso = str(row["date_utc"])
            candidates.append(
                {
                    "label": label,
                    "text": self._option_text(label, date_iso),
                    "chat_id": int(row["chat_id"]),
                    "message_id": int(row["message_id"]),
                    "date_iso": date_iso,
                    "reaction_total": int(row["reaction_total"]),
                    "reply_count": int(row["reply_count"]),
                    "archive_header_id": row["archive_header_id"],
                }
            )
        return candidates

    def _listing_text(self, row: sqlite3.Row, data: list[dict]) -> str:
        lines = [f"🗳 <b>{row['question']}</b> ({self.settings.timezone})"]
        for idx, candidate in enumerate(data, 1):
            label = str(candidate.get("label", "?"))
            date_text = "?"
            if candidate.get("date_iso"):
                try:
                    date_text = from_iso(candidate["date_iso"]).astimezone(
                        self.tz
                    ).strftime("%d/%m")
                except ValueError:
                    date_text = "?"
            header_id = candidate.get("archive_header_id")
            if header_id is not None:
                link = channel_message_link(
                    self.settings.private_channel_id, int(header_id)
                )
                label_html = f'<a href="{link}">{label}</a>'
            else:
                label_html = label
            lines.append(
                f"{idx}. {label_html} — {date_text} · ⭐ {int(candidate.get('reaction_total', 0))}"
                f" · 💬 {int(candidate.get('reply_count', 0))}"
            )
        lines.append(
            f"Candidati: {len(data)} · durata {format_duration_short(int(row['duration_seconds']))} · "
            "sondaggio anonimo a scelta singola"
        )
        return "\n".join(lines)

    # ------------------------------------------------------------------ start
    async def start(
        self, count: int, duration: timedelta, now: datetime
    ) -> str:
        now = ensure_utc(now)
        seconds = int(duration.total_seconds())
        if seconds <= 0:
            return "❌ Durata del sondaggio non valida."
        with self.db.transaction() as conn:
            candidates = self._select_candidates(conn, count)
            if len(candidates) < MANUAL_POLL_MIN_CANDIDATES:
                return (
                    "❌ Servono almeno 2 messaggi archiviati per creare un sondaggio "
                    f"manuale (disponibili: {len(candidates)})."
                )
            question = (
                "Sondaggio manuale — "
                + now.astimezone(self.tz).strftime("%d/%m/%Y %H:%M")
            )
            cur = conn.execute(
                """
                INSERT INTO manual_polls
                    (status, question, duration_seconds, options_json,
                     created_at_utc, updated_at_utc)
                VALUES ('publishing', ?, ?, ?, ?, ?)
                """,
                (
                    question,
                    seconds,
                    json.dumps(candidates),
                    to_iso(now),
                    to_iso(now),
                ),
            )
            manual_id = int(cur.lastrowid)
        status = await self._process_pending(manual_id, now)
        row = self._get(manual_id)
        if status == "poll_open" and row is not None and row["poll_id"]:
            with self.db.read() as conn:
                poll_row = get_poll_by_poll_id(conn, str(row["poll_id"]))
            close_text = (
                format_local(from_iso(poll_row["close_at_utc"]), self.tz)
                if poll_row is not None
                else "?"
            )
            return (
                f"✅ Sondaggio manuale #{manual_id} avviato nel canale con "
                f"{len(candidates)} candidati. Si chiude il {close_text} "
                f"({self.settings.timezone})."
            )
        if status == "pending":
            return (
                f"⏳ Sondaggio manuale #{manual_id} in preparazione: "
                "verrà pubblicato appena possibile."
            )
        code = row["error_code"] if row is not None and row["error_code"] else "errore"
        return f"❌ Impossibile pubblicare il sondaggio manuale (codice {code})."

    async def _process_pending(self, manual_id: int, now: datetime) -> str:
        row = self._get(manual_id)
        if row is None:
            return "failed"
        if row["status"] != "publishing":
            return str(row["status"])
        channel_id = self.settings.private_channel_id
        try:
            data = json.loads(row["options_json"] or "[]")
        except (ValueError, TypeError):
            data = []
        if not isinstance(data, list):
            data = []

        if row["listing_channel_message_id"] is None:
            text = self._listing_text(row, data)
            try:
                listing_id = await self.gateway.send_message(
                    channel_id, text, parse_mode="HTML"
                )
            except GatewayError as exc:
                logger.warning(
                    "Pubblicazione elenco sondaggio manuale fallita: codice=%s",
                    exc.code,
                )
                if exc.retryable:
                    return "pending"
                self._update(
                    manual_id,
                    status="failed",
                    error_code=exc.code,
                    updated_at_utc=to_iso(now),
                )
                await self.notify_admins(
                    f"Sondaggio manuale #{manual_id} non pubblicabile (codice {exc.code})."
                )
                return "failed"
            self._update(
                manual_id,
                listing_channel_message_id=listing_id,
                updated_at_utc=to_iso(now),
            )

        self._update(
            manual_id, status="creating_poll", updated_at_utc=to_iso(now)
        )
        question = str(row["question"])
        option_texts = [str(meta.get("text") or meta.get("label")) for meta in data]
        try:
            sent = await self.gateway.send_poll(channel_id, question, option_texts)
        except GatewayError as exc:
            logger.warning(
                "Creazione sondaggio manuale fallita: codice=%s", exc.code
            )
            if exc.retryable:
                self._update(
                    manual_id,
                    status="publishing",
                    updated_at_utc=to_iso(now),
                )
                return "pending"
            self._update(
                manual_id,
                status="failed",
                error_code=exc.code,
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Impossibile creare il sondaggio manuale #{manual_id} (codice {exc.code})."
            )
            return "failed"
        close_at = now + timedelta(seconds=int(row["duration_seconds"]))
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="manual",
                ref_id=manual_id,
                question=question,
                options_meta=data,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE manual_polls
                SET status = 'poll_open', poll_id = ?, poll_message_id = ?,
                    updated_at_utc = ?, error_code = NULL
                WHERE id = ?
                """,
                (sent.poll_id, sent.message_id, to_iso(now), manual_id),
            )
        logger.info("Sondaggio manuale creato: id=%s", manual_id)
        return "poll_open"

    # ------------------------------------------------------------------ tick
    async def tick(self, now: datetime) -> None:
        now = ensure_utc(now)
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT id FROM manual_polls
                WHERE status IN ('publishing', 'tiebreak_pending')
                ORDER BY id
                """
            ).fetchall()
        for row in rows:
            manual_id = int(row["id"])
            try:
                current = self._get(manual_id)
                if current is None:
                    continue
                if current["status"] == "publishing":
                    await self._process_pending(manual_id, now)
                elif current["status"] == "tiebreak_pending":
                    await self._create_tiebreak(manual_id, now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore sondaggio manuale: %s", type(exc).__name__
                )
        await self._recover_stuck(now)
        await self._close_due_polls(now)

    async def _recover_stuck(self, now: datetime) -> None:
        with self.db.read() as conn:
            stuck = conn.execute(
                """
                SELECT * FROM manual_polls
                WHERE (status = 'creating_poll' AND poll_id IS NULL)
                   OR (status = 'creating_tiebreak' AND tiebreak_poll_id IS NULL)
                """
            ).fetchall()
        for row in stuck:
            manual_id = int(row["id"])
            self._update(
                manual_id,
                status="awaiting_admin",
                error_code="poll_creation_interrupted",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Sondaggio manuale #{manual_id}: creazione interrotta da un riavvio: serve verifica manuale."
            )

    # ------------------------------------------------------------- tiebreak
    async def _create_tiebreak(self, manual_id: int, now: datetime) -> None:
        row = self._get(manual_id)
        if row is None or row["status"] != "tiebreak_pending":
            return
        with self.db.read() as conn:
            poll_row = get_poll_by_poll_id(conn, str(row["poll_id"] or ""))
        if poll_row is None:
            self._update(
                manual_id,
                status="awaiting_admin",
                error_code="missing_poll",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Sondaggio manuale #{manual_id}: sondaggio originale mancante per lo spareggio."
            )
            return
        options = get_options(poll_row)
        counts = get_counts(poll_row)
        if not options or not counts:
            self._update(
                manual_id,
                status="awaiting_admin",
                error_code="missing_counts",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Sondaggio manuale #{manual_id}: conteggi non disponibili per lo spareggio."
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
            self._update(
                manual_id,
                status="awaiting_admin",
                error_code="missing_tie",
                updated_at_utc=to_iso(now),
            )
            return
        self._update(
            manual_id, status="creating_tiebreak", updated_at_utc=to_iso(now)
        )
        question = f"Spareggio — {row['question']}"
        option_texts = [str(meta.get("text") or meta.get("label")) for meta in tied]
        channel_id = self.settings.private_channel_id
        try:
            sent = await self.gateway.send_poll(channel_id, question, option_texts)
        except GatewayError as exc:
            logger.warning(
                "Creazione spareggio sondaggio manuale fallita: codice=%s", exc.code
            )
            if exc.retryable:
                self._update(
                    manual_id,
                    status="tiebreak_pending",
                    updated_at_utc=to_iso(now),
                )
                return
            self._update(
                manual_id,
                status="awaiting_admin",
                error_code=exc.code,
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Impossibile creare lo spareggio del sondaggio manuale #{manual_id} (codice {exc.code})."
            )
            return
        close_at = now + timedelta(hours=self.settings.tiebreak_vote_hours)
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="manual_tiebreak",
                ref_id=manual_id,
                question=question,
                options_meta=tied,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE manual_polls
                SET status = 'tiebreak_open', tiebreak_poll_id = ?,
                    tiebreak_poll_message_id = ?, updated_at_utc = ?, error_code = NULL
                WHERE id = ?
                """,
                (sent.poll_id, sent.message_id, to_iso(now), manual_id),
            )

    # ---------------------------------------------------------- close / resolve
    async def _close_due_polls(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = due_open_polls(conn, to_iso(now))
        for poll_row in rows:
            if str(poll_row["kind"]) not in ("manual", "manual_tiebreak"):
                continue
            try:
                await self._close_poll(poll_row, now)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "Errore chiusura sondaggio manuale: %s", type(exc).__name__
                )

    async def _close_poll(self, poll_row: sqlite3.Row, now: datetime) -> None:
        kind = str(poll_row["kind"])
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
                await self._resolve_poll(kind, refreshed, now)
            return
        try:
            snapshot = await self.gateway.stop_poll(
                int(poll_row["chat_id"]), int(poll_row["message_id"])
            )
        except GatewayError as exc:
            logger.warning(
                "Chiusura sondaggio manuale fallita: codice=%s", exc.code
            )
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

    async def _fail_poll(
        self, poll_row: sqlite3.Row, code: str, now: datetime
    ) -> None:
        manual_id = int(poll_row["ref_id"])
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE polls SET status = 'error' WHERE id = ?",
                (int(poll_row["id"]),),
            )
            conn.execute(
                """
                UPDATE manual_polls
                SET status = 'awaiting_admin', error_code = ?, updated_at_utc = ?
                WHERE id = ? AND status IN ('poll_open', 'tiebreak_open')
                """,
                (code, to_iso(now), manual_id),
            )
        await self.notify_admins(
            f"Sondaggio manuale #{manual_id}: chiusura non riuscita (codice {code}): serve verifica manuale."
        )

    async def _resolve_poll(
        self, kind: str, poll_row: sqlite3.Row, now: datetime
    ) -> None:
        options = get_options(poll_row)
        counts = get_counts(poll_row)
        results: list[dict] = []
        for idx, meta in enumerate(options):
            item = dict(meta)
            item["voter_count"] = (
                int(counts[idx]["voter_count"]) if idx < len(counts) else 0
            )
            results.append(item)
        if not results:
            return
        results.sort(key=lambda r: (-int(r["voter_count"]), str(r.get("label"))))
        manual_id = int(poll_row["ref_id"])
        await self._resolve(
            manual_id, results, now, is_tiebreak=kind == "manual_tiebreak"
        )

    async def _resolve(
        self,
        manual_id: int,
        results: list[dict],
        now: datetime,
        *,
        is_tiebreak: bool,
    ) -> None:
        need_tiebreak = False
        notify_text: str | None = None
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM manual_polls WHERE id = ?", (manual_id,)
            ).fetchone()
            if row is None:
                return
            if row["status"] in ("resolved", "failed", "awaiting_admin"):
                return
            top = int(results[0]["voter_count"])
            tied = [r for r in results if int(r["voter_count"]) == top]
            if len(tied) > 1:
                if not is_tiebreak:
                    conn.execute(
                        """
                        UPDATE manual_polls
                        SET status = 'tiebreak_pending', results_json = ?,
                            updated_at_utc = ?, error_code = NULL
                        WHERE id = ?
                        """,
                        (json.dumps(results), to_iso(now), manual_id),
                    )
                    need_tiebreak = True
                else:
                    try:
                        initial = json.loads(row["results_json"] or "[]")
                    except (ValueError, TypeError):
                        initial = []
                    tiebreak_labels = {str(r.get("label")) for r in results}
                    others = [
                        r
                        for r in initial
                        if isinstance(r, dict)
                        and str(r.get("label")) not in tiebreak_labels
                    ]
                    others.sort(
                        key=lambda r: (
                            -int(r.get("voter_count", 0)),
                            str(r.get("label")),
                        )
                    )
                    combined = results + others
                    conn.execute(
                        """
                        UPDATE manual_polls
                        SET status = 'awaiting_admin', results_json = ?,
                            updated_at_utc = ?, error_code = 'tiebreak_tie'
                        WHERE id = ?
                        """,
                        (json.dumps(combined), to_iso(now), manual_id),
                    )
                    tied_sorted = sorted(tied, key=lambda r: str(r.get("label")))
                    labels = ", ".join(str(r.get("label")) for r in tied_sorted)
                    first_label = str(tied_sorted[0].get("label"))
                    notify_text = (
                        f"Parità persistente nel sondaggio manuale #{manual_id} "
                        f"(candidati: {labels}). Nessun vincitore scelto. "
                        f"Usa: /risolvi sondaggio {manual_id} <ETICHETTA> "
                        f"(es. /risolvi sondaggio {manual_id} {first_label})."
                    )
            else:
                winner = tied[0]
                if is_tiebreak:
                    try:
                        initial = json.loads(row["results_json"] or "[]")
                    except (ValueError, TypeError):
                        initial = []
                    tiebreak_labels = {str(r.get("label")) for r in results}
                    others = [
                        r
                        for r in initial
                        if isinstance(r, dict)
                        and str(r.get("label")) not in tiebreak_labels
                    ]
                    others.sort(
                        key=lambda r: (
                            -int(r.get("voter_count", 0)),
                            str(r.get("label")),
                        )
                    )
                    final_results = results + others
                else:
                    final_results = results
                conn.execute(
                    """
                    UPDATE manual_polls
                    SET status = 'resolved', winner_chat_id = ?, winner_message_id = ?,
                        winner_label = ?, results_json = ?, updated_at_utc = ?,
                        finalized_at_utc = ?, error_code = NULL
                    WHERE id = ?
                    """,
                    (
                        int(winner["chat_id"]),
                        int(winner["message_id"]),
                        str(winner.get("label")),
                        json.dumps(final_results),
                        to_iso(now),
                        to_iso(now),
                        manual_id,
                    ),
                )
        if need_tiebreak:
            await self._create_tiebreak(manual_id, now)
            return
        if notify_text:
            await self.notify_admins(notify_text)
            return
        await self._announce_winner(manual_id, now)

    async def resolve_tie(
        self, manual_id: int, label: str, now: datetime
    ) -> str:
        now = ensure_utc(now)
        wanted = label.strip().upper()
        row = self._get(manual_id)
        if row is None:
            return f"❌ Nessun sondaggio manuale trovato con ID #{manual_id}."
        if row["status"] != "awaiting_admin" or row["error_code"] != "tiebreak_tie":
            return (
                f"ℹ️ Il sondaggio manuale #{manual_id} non è in attesa di una "
                f"parità da risolvere (stato: {row['status']})."
            )
        try:
            results = json.loads(row["results_json"] or "[]")
        except (ValueError, TypeError):
            results = []
        if not isinstance(results, list) or not results:
            return "❌ Dati dei candidati non disponibili: risoluzione manuale necessaria."
        top = max(int(r.get("voter_count", 0)) for r in results if isinstance(r, dict))
        tied = [
            r
            for r in results
            if isinstance(r, dict) and int(r.get("voter_count", 0)) == top
        ]
        tied.sort(key=lambda r: str(r.get("label")))
        labels = [str(r.get("label")) for r in tied]
        if len(tied) < 2:
            return f"ℹ️ Il sondaggio manuale #{manual_id} non presenta una parità in attesa."
        if wanted not in labels:
            return f"❌ Etichetta non valida. Candidati in parità: {', '.join(labels)}."
        chosen = next(r for r in tied if str(r.get("label")) == wanted)
        rest = [
            r
            for r in results
            if isinstance(r, dict) and str(r.get("label")) != wanted
        ]
        rest.sort(
            key=lambda r: (-int(r.get("voter_count", 0)), str(r.get("label")))
        )
        final_results = [chosen] + rest
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE manual_polls
                SET status = 'resolved', winner_chat_id = ?, winner_message_id = ?,
                    winner_label = ?, results_json = ?, updated_at_utc = ?,
                    finalized_at_utc = ?, error_code = NULL
                WHERE id = ? AND status = 'awaiting_admin'
                """,
                (
                    int(chosen["chat_id"]),
                    int(chosen["message_id"]),
                    wanted,
                    json.dumps(final_results),
                    to_iso(now),
                    to_iso(now),
                    manual_id,
                ),
            )
            if cur.rowcount != 1:
                return f"ℹ️ Il sondaggio manuale #{manual_id} è già stato risolto."
        await self._announce_winner(manual_id, now)
        return (
            f"✅ Parità del sondaggio manuale #{manual_id} risolta: vince {wanted}. "
            "Vincitore annunciato nel canale."
        )

    async def _announce_winner(self, manual_id: int, now: datetime) -> None:
        row = self._get(manual_id)
        if row is None or row["winner_message_id"] is None:
            return
        try:
            results = json.loads(row["results_json"] or "[]")
        except (ValueError, TypeError):
            results = []
        winner = None
        for item in results:
            if not isinstance(item, dict):
                continue
            if row["winner_label"] is not None and str(item.get("label")) == str(
                row["winner_label"]
            ):
                winner = item
                break
        if winner is None:
            return
        label = str(winner.get("label", "?"))
        archive_row = None
        with self.db.read() as conn:
            archive_row = conn.execute(
                "SELECT archive_header_id FROM messages WHERE chat_id = ? AND message_id = ?",
                (int(row["winner_chat_id"]), int(row["winner_message_id"])),
            ).fetchone()
        if archive_row is not None and archive_row["archive_header_id"] is not None:
            link = channel_message_link(
                self.settings.private_channel_id, int(archive_row["archive_header_id"])
            )
            label_html = f'<a href="{link}">{label}</a>'
        else:
            label_html = label
        text = (
            f"🏆 <b>{row['question']}</b> — Vince {label_html} "
            f"con {int(winner.get('voter_count', 0))} voti"
        )
        try:
            msg_id = await self.gateway.send_message(
                self.settings.private_channel_id, text, parse_mode="HTML"
            )
            self._update(
                manual_id,
                result_channel_message_id=msg_id,
                updated_at_utc=to_iso(now),
            )
        except GatewayError as exc:
            logger.warning(
                "Annuncio vincitore sondaggio manuale non pubblicato: codice=%s",
                exc.code,
            )
