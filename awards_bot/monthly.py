"""Classifica mensile, shortlist e votazione del messaggio del mese."""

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
from .ranking import load_month_candidates, select_shortlist
from .timeutil import (
    ITALIAN_MONTHS,
    ensure_utc,
    from_iso,
    month_bounds_utc,
    previous_month,
    to_iso,
)

logger = logging.getLogger(__name__)

NotifyAdmins = Callable[[str], Awaitable[None]]

MONTHLY_BACKFILL_DAYS = 10

_RUN_FIELDS = frozenset(
    {
        "status",
        "shortlist_json",
        "ranking_channel_message_id",
        "result_channel_message_id",
        "poll_id",
        "poll_message_id",
        "tiebreak_poll_id",
        "tiebreak_poll_message_id",
        "winner_chat_id",
        "winner_message_id",
        "results_json",
        "error_code",
        "updated_at_utc",
        "finalized_at_utc",
    }
)


class MonthlyService:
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
    def _get_run(self, run_id: int) -> sqlite3.Row | None:
        with self.db.read() as conn:
            return conn.execute(
                "SELECT * FROM monthly_runs WHERE id = ?", (run_id,)
            ).fetchone()

    def _update_run(self, run_id: int, **fields) -> None:
        invalid = set(fields) - _RUN_FIELDS
        if invalid:
            raise ValueError(f"Campi monthly_runs non ammessi: {sorted(invalid)}")
        if not fields:
            return
        assignments = ", ".join(f"{name} = ?" for name in fields)
        values = list(fields.values()) + [run_id]
        with self.db.transaction() as conn:
            conn.execute(
                f"UPDATE monthly_runs SET {assignments} WHERE id = ?", values
            )

    def _option_text(self, label: str, date_iso: str | None) -> str:
        if date_iso:
            try:
                local = from_iso(date_iso).astimezone(self.tz)
                return f"{label} · {local.strftime('%d/%m')}"
            except ValueError:
                pass
        return label

    # -------------------------------------------------------------------- tick
    async def tick(self, now: datetime) -> None:
        now = ensure_utc(now)
        local = now.astimezone(self.tz)
        if local.day <= MONTHLY_BACKFILL_DAYS:
            year, month = previous_month(local.year, local.month)
            await self.ensure_run(year, month, now)
        await self._progress_runs(now)
        await self._recover_stuck(now)
        await self._close_due_polls(now)

    async def ensure_run(self, year: int, month: int, now: datetime) -> int:
        now = ensure_utc(now)
        start, end = month_bounds_utc(year, month, self.tz)
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM monthly_runs WHERE year = ? AND month = ?",
                (year, month),
            ).fetchone()
            if existing is not None:
                return int(existing["id"])
            candidates = load_month_candidates(
                conn,
                self.settings.source_group_id,
                to_iso(start),
                to_iso(end),
            )
            shortlist = select_shortlist(
                candidates, self.settings.monthly_shortlist_size
            )
            data: list[dict] = []
            for idx, candidate in enumerate(shortlist):
                item = {
                    "chat_id": candidate.chat_id,
                    "message_id": candidate.message_id,
                    "date_iso": candidate.date_iso,
                    "reaction_total": candidate.reaction_total,
                    "reply_count": candidate.reply_count,
                    "label": chr(ord("A") + idx) if idx < 26 else f"C{idx}",
                }
                row = conn.execute(
                    """
                    SELECT archive_header_id, archive_candidate_id
                    FROM messages WHERE chat_id = ? AND message_id = ?
                    """,
                    (candidate.chat_id, candidate.message_id),
                ).fetchone()
                if row is not None:
                    item["archive_header_id"] = row["archive_header_id"]
                    item["archive_candidate_id"] = row["archive_candidate_id"]
                data.append(item)
            cur = conn.execute(
                """
                INSERT INTO monthly_runs
                    (year, month, status, shortlist_json, created_at_utc, updated_at_utc)
                VALUES (?, ?, 'publishing', ?, ?, ?)
                """,
                (year, month, json.dumps(data), to_iso(now), to_iso(now)),
            )
            run_id = int(cur.lastrowid)
        logger.info("Job mensile creato")
        return run_id

    # ---------------------------------------------------------------- progress
    async def _progress_runs(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT id, status FROM monthly_runs
                WHERE status IN ('publishing', 'tiebreak_pending')
                ORDER BY id
                """
            ).fetchall()
        for row in rows:
            try:
                await self._progress_run(int(row["id"]), now)
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore job mensile: %s", type(exc).__name__)

    async def _progress_run(self, run_id: int, now: datetime) -> None:
        run = self._get_run(run_id)
        if run is None:
            return
        if run["status"] == "publishing":
            await self._publish_ranking_and_poll(run_id, now)
        elif run["status"] == "tiebreak_pending":
            await self._create_tiebreak(run_id, now)

    def _ranking_text(self, run: sqlite3.Row, shortlist: list[dict]) -> str:
        year = int(run["year"])
        month = int(run["month"])
        month_name = ITALIAN_MONTHS[month - 1]
        lines = [f"Classifica {month_name} {year}"]
        if not shortlist:
            lines.append("Nessun candidato")
            return "\n".join(lines)

        with self.db.read() as conn:
            for idx, candidate in enumerate(shortlist, 1):
                label = str(candidate.get("label", "?"))
                date_text = "?"
                if candidate.get("date_iso"):
                    try:
                        date_text = from_iso(candidate["date_iso"]).astimezone(
                            self.tz
                        ).strftime("%d/%m")
                    except ValueError:
                        date_text = "?"
                row = conn.execute(
                    "SELECT archive_header_id FROM messages WHERE chat_id = ? AND message_id = ?",
                    (int(candidate["chat_id"]), int(candidate["message_id"])),
                ).fetchone()
                if row is not None and row["archive_header_id"] is not None:
                    link = channel_message_link(
                        self.settings.private_channel_id,
                        int(row["archive_header_id"]),
                    )
                    label_html = f'<a href="{link}">{label}</a>'
                else:
                    label_html = label
                lines.append(
                    f"{idx}. {label_html} — {date_text} · ⭐ {int(candidate.get('reaction_total', 0))}"
                    f" · 💬 {int(candidate.get('reply_count', 0))}"
                )
        if len(shortlist) < 2:
            lines.append("Servono almeno 2 candidati per il sondaggio")
        else:
            lines.append(
                f"{len(shortlist)} candidati · voto aperto {self.settings.monthly_vote_duration_hours}h"
            )
        return "\n".join(lines)

    async def _publish_ranking_and_poll(self, run_id: int, now: datetime) -> None:
        run = self._get_run(run_id)
        if run is None:
            return
        try:
            data = json.loads(run["shortlist_json"] or "[]")
        except (ValueError, TypeError):
            data = []
        if not isinstance(data, list):
            data = []
        channel_id = self.settings.private_channel_id

        if run["ranking_channel_message_id"] is None:
            text = self._ranking_text(run, data)
            try:
                channel_msg_id = await self.gateway.send_message(
                    channel_id, text, parse_mode="HTML"
                )
            except GatewayError as exc:
                logger.warning("Pubblicazione classifica fallita: codice=%s", exc.code)
                if exc.retryable:
                    return
                self._update_run(
                    run_id,
                    status="failed",
                    error_code=exc.code,
                    updated_at_utc=to_iso(now),
                )
                await self.notify_admins(
                    f"Classifica mensile {int(run['year'])}-{int(run['month']):02d} non pubblicabile (codice {exc.code})"
                )
                return
            self._update_run(
                run_id,
                ranking_channel_message_id=channel_msg_id,
                updated_at_utc=to_iso(now),
            )
            run = self._get_run(run_id)
            if run is None:
                return

        if len(data) < 2:
            self._update_run(
                run_id,
                status="no_poll",
                updated_at_utc=to_iso(now),
                finalized_at_utc=to_iso(now),
            )
            return

        # Creazione sondaggio: marca prima per evitare invii doppi dopo un riavvio.
        self._update_run(run_id, status="creating_poll", updated_at_utc=to_iso(now))
        month_name = ITALIAN_MONTHS[int(run["month"]) - 1]
        question = f"Messaggio del mese · {month_name} {int(run['year'])}"
        options_meta: list[dict] = []
        for candidate in data:
            label = str(candidate["label"])
            options_meta.append(
                {
                    "label": label,
                    "text": self._option_text(label, candidate.get("date_iso")),
                    "chat_id": int(candidate["chat_id"]),
                    "message_id": int(candidate["message_id"]),
                    "date_iso": candidate.get("date_iso"),
                }
            )
        option_texts = [meta["text"] for meta in options_meta]
        try:
            sent = await self.gateway.send_poll(channel_id, question, option_texts)
        except GatewayError as exc:
            logger.warning("Creazione sondaggio mensile fallita: codice=%s", exc.code)
            if exc.retryable:
                self._update_run(
                    run_id, status="publishing", updated_at_utc=to_iso(now)
                )
                return
            self._update_run(
                run_id,
                status="failed",
                error_code=exc.code,
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Impossibile creare il sondaggio mensile (codice {exc.code})"
            )
            return

        close_at = now + timedelta(hours=self.settings.monthly_vote_duration_hours)
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="monthly",
                ref_id=run_id,
                question=question,
                options_meta=options_meta,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE monthly_runs
                SET status = 'poll_open', poll_id = ?, poll_message_id = ?,
                    updated_at_utc = ?, error_code = NULL
                WHERE id = ?
                """,
                (sent.poll_id, sent.message_id, to_iso(now), run_id),
            )
        logger.info("Sondaggio mensile creato")

    # ------------------------------------------------------------- tiebreak
    async def _create_tiebreak(self, run_id: int, now: datetime) -> None:
        run = self._get_run(run_id)
        if run is None or run["status"] != "tiebreak_pending":
            return
        with self.db.read() as conn:
            poll_row = get_poll_by_poll_id(conn, str(run["poll_id"] or ""))
        if poll_row is None:
            self._update_run(
                run_id,
                status="awaiting_admin",
                error_code="missing_poll",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                "Spareggio mensile non avviabile: sondaggio originale mancante"
            )
            return
        options = get_options(poll_row)
        counts = get_counts(poll_row)
        if not options or not counts:
            self._update_run(
                run_id,
                status="awaiting_admin",
                error_code="missing_counts",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                "Spareggio mensile non avviabile: conteggi non disponibili"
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
            self._update_run(
                run_id, status="awaiting_admin", updated_at_utc=to_iso(now)
            )
            return

        self._update_run(
            run_id, status="creating_tiebreak", updated_at_utc=to_iso(now)
        )
        month_name = ITALIAN_MONTHS[int(run["month"]) - 1]
        question = f"Spareggio · Messaggio del mese {month_name} {int(run['year'])}"
        option_texts = [
            str(meta.get("text") or meta.get("label")) for meta in tied
        ]
        channel_id = self.settings.private_channel_id
        try:
            sent = await self.gateway.send_poll(channel_id, question, option_texts)
        except GatewayError as exc:
            logger.warning("Creazione spareggio mensile fallita: codice=%s", exc.code)
            if exc.retryable:
                self._update_run(
                    run_id, status="tiebreak_pending", updated_at_utc=to_iso(now)
                )
                return
            self._update_run(
                run_id,
                status="awaiting_admin",
                error_code=exc.code,
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                f"Impossibile creare lo spareggio mensile (codice {exc.code})"
            )
            return
        close_at = now + timedelta(hours=self.settings.tiebreak_vote_hours)
        with self.db.transaction() as conn:
            insert_poll(
                conn,
                sent=sent,
                chat_id=channel_id,
                kind="monthly_tiebreak",
                ref_id=run_id,
                question=question,
                options_meta=tied,
                created_at=now,
                close_at=close_at,
            )
            conn.execute(
                """
                UPDATE monthly_runs
                SET status = 'tiebreak_open', tiebreak_poll_id = ?,
                    tiebreak_poll_message_id = ?, updated_at_utc = ?, error_code = NULL
                WHERE id = ?
                """,
                (sent.poll_id, sent.message_id, to_iso(now), run_id),
            )

    # ---------------------------------------------------------- close / resolve
    async def _recover_stuck(self, now: datetime) -> None:
        with self.db.read() as conn:
            stuck = conn.execute(
                """
                SELECT * FROM monthly_runs
                WHERE (status = 'creating_poll' AND poll_id IS NULL)
                   OR (status = 'creating_tiebreak' AND tiebreak_poll_id IS NULL)
                """
            ).fetchall()
        for run in stuck:
            self._update_run(
                int(run["id"]),
                status="awaiting_admin",
                error_code="poll_creation_interrupted",
                updated_at_utc=to_iso(now),
            )
            await self.notify_admins(
                "Creazione sondaggio mensile interrotta da un riavvio: serve un admin"
            )

    async def _close_due_polls(self, now: datetime) -> None:
        with self.db.read() as conn:
            rows = due_open_polls(conn, to_iso(now))
        for poll_row in rows:
            try:
                await self._close_poll(poll_row, now)
            except Exception as exc:  # noqa: BLE001
                logger.error("Errore chiusura sondaggio: %s", type(exc).__name__)

    async def _close_poll(self, poll_row: sqlite3.Row, now: datetime) -> None:
        kind = str(poll_row["kind"])
        if kind not in ("monthly", "monthly_tiebreak"):
            return  # gestito dal servizio torneo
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
            logger.warning("Chiusura sondaggio fallita: codice=%s", exc.code)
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
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE polls SET status = 'error' WHERE id = ?",
                (int(poll_row["id"]),),
            )
            if str(poll_row["kind"]) in ("monthly", "monthly_tiebreak"):
                conn.execute(
                    """
                    UPDATE monthly_runs
                    SET status = 'awaiting_admin', error_code = ?, updated_at_utc = ?
                    WHERE id = ? AND status IN ('poll_open', 'tiebreak_open')
                    """,
                    (code, to_iso(now), int(poll_row["ref_id"])),
                )
        await self.notify_admins(
            f"Chiusura sondaggio mensile non riuscita (codice {code}): serve un admin"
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
        results.sort(key=lambda r: (-int(r["voter_count"]), str(r.get("label"))))
        if not results:
            return
        run_id = int(poll_row["ref_id"])
        await self._resolve_monthly(run_id, results, now, is_tiebreak=kind == "monthly_tiebreak")

    async def _resolve_monthly(
        self,
        run_id: int,
        results: list[dict],
        now: datetime,
        *,
        is_tiebreak: bool,
    ) -> None:
        with self.db.transaction() as conn:
            run = conn.execute(
                "SELECT * FROM monthly_runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run is None:
                return
            if run["status"] in ("resolved", "no_poll", "awaiting_admin", "failed"):
                return
            top = int(results[0]["voter_count"])
            tied = [r for r in results if int(r["voter_count"]) == top]

            if len(tied) > 1:
                if not is_tiebreak:
                    conn.execute(
                        """
                        UPDATE monthly_runs
                        SET status = 'tiebreak_pending', results_json = ?,
                            updated_at_utc = ?, error_code = NULL
                        WHERE id = ?
                        """,
                        (json.dumps(results), to_iso(now), run_id),
                    )
                    need_tiebreak = True
                    notify_text = None
                else:
                    # Conserva anche i candidati non arrivati allo spareggio per
                    # l'eventuale successiva risoluzione amministrativa.
                    try:
                        initial = json.loads(run["results_json"] or "[]")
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
                    combined_results = results + others
                    conn.execute(
                        """
                        UPDATE monthly_runs
                        SET status = 'awaiting_admin', results_json = ?,
                            updated_at_utc = ?, error_code = 'tiebreak_tie'
                        WHERE id = ?
                        """,
                        (json.dumps(combined_results), to_iso(now), run_id),
                    )
                    need_tiebreak = False
                    tied_sorted = sorted(
                        tied, key=lambda r: str(r.get("label"))
                    )
                    labels = ", ".join(
                        str(r.get("label")) for r in tied_sorted
                    )
                    first_label = str(tied_sorted[0].get("label"))
                    year = int(run["year"])
                    month = int(run["month"])
                    notify_text = (
                        f"Parità mensile {year:04d}-{month:02d}: {labels}. "
                        f"Risolvi con /risolvi mensile {year:04d}-{month:02d} {first_label}"
                    )
            else:
                winner = tied[0]
                if is_tiebreak:
                    try:
                        initial = json.loads(run["results_json"] or "[]")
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
                        key=lambda r: (-int(r.get("voter_count", 0)), str(r.get("label")))
                    )
                    final_results = results + others
                else:
                    final_results = results
                conn.execute(
                    """
                    UPDATE monthly_runs
                    SET status = 'resolved', winner_chat_id = ?, winner_message_id = ?,
                        results_json = ?, updated_at_utc = ?, finalized_at_utc = ?,
                        error_code = NULL
                    WHERE id = ?
                    """,
                    (
                        int(winner["chat_id"]),
                        int(winner["message_id"]),
                        json.dumps(final_results),
                        to_iso(now),
                        to_iso(now),
                        run_id,
                    ),
                )
                need_tiebreak = False
                notify_text = None
        if need_tiebreak:
            await self._create_tiebreak(run_id, now)
            return
        if notify_text:
            await self.notify_admins(notify_text)
            return
        await self._announce_winner(run_id, now)

    async def resolve_tie(
        self, year: int, month: int, label: str, now: datetime
    ) -> str:
        """Risolve una parità persistente mensile scegliendo l'etichetta indicata."""
        now = ensure_utc(now)
        wanted = label.strip().upper()
        with self.db.read() as conn:
            run = conn.execute(
                "SELECT * FROM monthly_runs WHERE year = ? AND month = ?",
                (year, month),
            ).fetchone()
        if run is None:
            return f"Votazione mensile {year:04d}-{month:02d} non trovata"
        if run["status"] == "resolved":
            return "Già risolta"
        if run["status"] != "awaiting_admin" or run["error_code"] != "tiebreak_tie":
            return (
                f"Votazione mensile {year:04d}-{month:02d} non in attesa "
                f"(stato: {run['status']})"
            )
        try:
            results = json.loads(run["results_json"] or "[]")
        except (ValueError, TypeError):
            results = []
        if not isinstance(results, list) or not results:
            return "Dati candidati mancanti"
        top = max(int(r.get("voter_count", 0)) for r in results if isinstance(r, dict))
        tied = [
            r
            for r in results
            if isinstance(r, dict) and int(r.get("voter_count", 0)) == top
        ]
        tied.sort(key=lambda r: str(r.get("label")))
        labels = [str(r.get("label")) for r in tied]
        if len(tied) < 2:
            return "Nessuna parità in attesa"
        if wanted not in labels:
            return f"Etichetta non valida: {' o '.join(labels)}"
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
                UPDATE monthly_runs
                SET status = 'resolved', winner_chat_id = ?, winner_message_id = ?,
                    results_json = ?, updated_at_utc = ?, finalized_at_utc = ?,
                    error_code = NULL
                WHERE id = ? AND status = 'awaiting_admin'
                """,
                (
                    int(chosen["chat_id"]),
                    int(chosen["message_id"]),
                    json.dumps(final_results),
                    to_iso(now),
                    to_iso(now),
                    int(run["id"]),
                ),
            )
            if cur.rowcount != 1:
                return "Già risolta"
        await self._announce_winner(int(run["id"]), now)
        return f"Fatto: vince {wanted}"

    async def _announce_winner(self, run_id: int, now: datetime) -> None:
        run = self._get_run(run_id)
        if run is None or run["winner_message_id"] is None:
            return
        try:
            results = json.loads(run["results_json"] or "[]")
        except (ValueError, TypeError):
            results = []
        winner = None
        for item in results:
            if isinstance(item, dict) and int(item.get("message_id", -1)) == int(
                run["winner_message_id"]
            ):
                winner = item
                break
        if winner is None:
            return
        month_name = ITALIAN_MONTHS[int(run["month"]) - 1]
        label = str(winner.get("label", "?"))
        archive_row = None
        with self.db.read() as conn:
            archive_row = conn.execute(
                "SELECT archive_header_id FROM messages WHERE chat_id = ? AND message_id = ?",
                (int(run["winner_chat_id"]), int(run["winner_message_id"])),
            ).fetchone()
        if archive_row is not None and archive_row["archive_header_id"] is not None:
            link = channel_message_link(
                self.settings.private_channel_id, int(archive_row["archive_header_id"])
            )
            label_html = f'<a href="{link}">{label}</a>'
        else:
            label_html = label
        text = (
            f"Messaggio del mese di {month_name} {int(run['year'])}: "
            f"{label_html} ({int(winner.get('voter_count', 0))} voti)"
        )
        try:
            msg_id = await self.gateway.send_message(
                self.settings.private_channel_id, text, parse_mode="HTML"
            )
            self._update_run(
                run_id,
                result_channel_message_id=msg_id,
                updated_at_utc=to_iso(now),
            )
        except GatewayError as exc:
            logger.warning("Annuncio vincitore non pubblicato: codice=%s", exc.code)
