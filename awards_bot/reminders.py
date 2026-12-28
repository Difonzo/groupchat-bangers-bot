"""Promemoria temporizzati: parsing durate, cifratura e invio singolo."""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from .config import Settings
from .db import Database
from .gateway import Gateway
from .models import GatewayError
from .security import ReminderCryptoError, decrypt_text, encrypt_text, owner_hmac
from .timeutil import from_iso, to_iso

logger = logging.getLogger(__name__)

MAX_REMINDER_TEXT = 3000
LATE_TOLERANCE_SECONDS = 60
MAX_SEND_ATTEMPTS = 5

_UNIT_SECONDS = {"m": 60, "h": 3600, "g": 86400, "d": 86400}
_TOKEN_RE = re.compile(r"^(?:\d+(?:[mhgd]))+$", re.IGNORECASE)
_PART_RE = re.compile(r"(\d+)([mhgd])", re.IGNORECASE)


class ReminderParseError(ValueError):
    """Errore di sintassi del comando /ricorda, sicuro da mostrare al gruppo."""


def parse_duration(
    command_text: str, *, min_minutes: int, max_days: int
) -> tuple[timedelta, str]:
    """Interpreta ``<durata> <testo>`` dopo il comando.

    Unità: m = minuti, h = ore, g o d = giorni. Accetta durate composte
    (es. ``2h30m``, ``3g 4h``) e rifiuta formati ambigui o incompleti.
    """
    tokens = command_text.strip().split()
    if not tokens:
        raise ReminderParseError(
            "Uso: /ricorda <durata> <testo> (es. /ricorda 24h ricordati la partita)"
        )

    duration_tokens: list[str] = []
    index = 0
    while index < len(tokens) and _TOKEN_RE.fullmatch(tokens[index]):
        duration_tokens.append(tokens[index])
        index += 1

    if not duration_tokens:
        raise ReminderParseError(
            "Durata non valida o ambigua. Usa per esempio 24h, 2h30m oppure 3g 4h."
        )
    # Un numero senza unità subito dopo la durata è un formato ambiguo
    # (es. "2h 30 ..."): l'unità mancante renderebbe la durata incerta.
    if index < len(tokens) and re.fullmatch(r"\d+", tokens[index]):
        raise ReminderParseError(
            "Durata non valida o ambigua. Usa per esempio 24h, 2h30m oppure 3g 4h."
        )

    total_seconds = 0
    for token in duration_tokens:
        for number, unit in _PART_RE.findall(token):
            total_seconds += int(number) * _UNIT_SECONDS[unit.lower()]

    text = " ".join(tokens[index:]).strip()
    if not text:
        raise ReminderParseError("Manca il testo del promemoria.")
    if len(text) > MAX_REMINDER_TEXT:
        raise ReminderParseError("Il testo del promemoria è troppo lungo.")
    if total_seconds <= 0:
        raise ReminderParseError("La durata deve essere maggiore di zero.")

    duration = timedelta(seconds=total_seconds)
    if duration < timedelta(minutes=min_minutes):
        raise ReminderParseError(
            f"Durata troppo breve: minimo {min_minutes} minuti."
        )
    if duration > timedelta(days=max_days):
        raise ReminderParseError(f"Durata troppo lunga: massimo {max_days} giorni.")
    return duration, text


@dataclass(frozen=True)
class ReminderView:
    id: int
    due_at: datetime
    topic_id: int | None
    text: str


@dataclass(frozen=True)
class ReminderRecord:
    id: int
    chat_id: int
    topic_id: int | None
    owner_hmac: str
    text_ciphertext: str | None
    due_at: datetime
    status: str
    attempts: int


class ReminderService:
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

    # ------------------------------------------------------------- persistence
    def create(
        self,
        conn: sqlite3.Connection,
        *,
        chat_id: int,
        topic_id: int | None,
        user_id: int,
        text: str,
        due_at: datetime,
        created_at: datetime,
    ) -> int:
        ciphertext = encrypt_text(self.settings.reminder_encryption_key, text)
        hmac_value = owner_hmac(self.settings.owner_hmac_key, chat_id, user_id)
        cur = conn.execute(
            """
            INSERT INTO reminders
                (chat_id, topic_id, owner_hmac, text_ciphertext, due_at_utc, created_at_utc, status)
            VALUES (?, ?, ?, ?, ?, ?, 'pending')
            """,
            (
                chat_id,
                topic_id,
                hmac_value,
                ciphertext,
                to_iso(due_at),
                to_iso(created_at),
            ),
        )
        return int(cur.lastrowid)

    def _to_record(self, row: sqlite3.Row) -> ReminderRecord:
        return ReminderRecord(
            id=int(row["id"]),
            chat_id=int(row["chat_id"]),
            topic_id=row["topic_id"],
            owner_hmac=str(row["owner_hmac"]),
            text_ciphertext=row["text_ciphertext"],
            due_at=from_iso(row["due_at_utc"]),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
        )

    def get(self, chat_id: int, reminder_id: int) -> ReminderRecord | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ? AND chat_id = ?",
                (reminder_id, chat_id),
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def is_owner(self, record: ReminderRecord, user_id: int) -> bool:
        expected = owner_hmac(
            self.settings.owner_hmac_key, record.chat_id, user_id
        )
        return expected == record.owner_hmac

    def list_for_owner(self, chat_id: int, user_id: int) -> list[ReminderView]:
        hmac_value = owner_hmac(self.settings.owner_hmac_key, chat_id, user_id)
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM reminders
                WHERE chat_id = ? AND owner_hmac = ? AND status = 'pending'
                ORDER BY due_at_utc, id
                """,
                (chat_id, hmac_value),
            ).fetchall()
        views: list[ReminderView] = []
        for row in rows:
            record = self._to_record(row)
            if not record.text_ciphertext:
                continue
            try:
                text = decrypt_text(
                    self.settings.reminder_encryption_key, record.text_ciphertext
                )
            except ReminderCryptoError:
                logger.warning("Promemoria non decifrabile: id=%s", record.id)
                continue
            views.append(
                ReminderView(
                    id=record.id,
                    due_at=record.due_at,
                    topic_id=record.topic_id,
                    text=text,
                )
            )
        return views

    def cancel(self, reminder_id: int, now: datetime) -> bool:
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE reminders
                SET status = 'cancelled', text_ciphertext = NULL, cancelled_at_utc = ?
                WHERE id = ? AND status = 'pending'
                """,
                (to_iso(now), reminder_id),
            )
            return cur.rowcount == 1

    # ----------------------------------------------------------------- sending
    def recover_inflight(self) -> int:
        """Al riavvio: eventuali invii interrotti non vengono ripetuti."""
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE reminders
                SET status = 'failed', text_ciphertext = NULL
                WHERE status = 'sending'
                """
            )
            count = cur.rowcount
        if count:
            logger.warning(
                "Promemoria con invio interrotto da un riavvio: %s (non reinviati)",
                count,
            )
        return count

    async def send_due(self, now: datetime) -> int:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT id FROM reminders
                WHERE status = 'pending' AND due_at_utc <= ?
                ORDER BY due_at_utc, id
                """,
                (to_iso(now),),
            ).fetchall()
        sent = 0
        for row in rows:
            result = await self._send_one(int(row["id"]), now)
            if result == "sent":
                sent += 1
        return sent

    async def _send_one(self, reminder_id: int, now: datetime) -> str:
        max_late = timedelta(days=self.settings.reminder_max_late_days)
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
            ).fetchone()
            if row is None:
                return "skip"
            record = self._to_record(row)
            if record.status != "pending":
                return "skip"
            if now - record.due_at > max_late:
                conn.execute(
                    """
                    UPDATE reminders
                    SET status = 'expired', text_ciphertext = NULL
                    WHERE id = ? AND status = 'pending'
                    """,
                    (record.id,),
                )
                logger.info("Promemoria scaduto da troppo tempo: id=%s", record.id)
                return "expired"
            if not record.text_ciphertext:
                conn.execute(
                    "UPDATE reminders SET status = 'failed' WHERE id = ?",
                    (record.id,),
                )
                return "failed"
            try:
                text = decrypt_text(
                    self.settings.reminder_encryption_key, record.text_ciphertext
                )
            except ReminderCryptoError:
                conn.execute(
                    """
                    UPDATE reminders
                    SET status = 'failed', text_ciphertext = NULL
                    WHERE id = ?
                    """,
                    (record.id,),
                )
                logger.warning("Promemoria non decifrabile: id=%s", record.id)
                return "failed"
            conn.execute(
                "UPDATE reminders SET status = 'sending' WHERE id = ? AND status = 'pending'",
                (record.id,),
            )

        late = (now - record.due_at).total_seconds() > LATE_TOLERANCE_SECONDS
        prefix = "⏰ Promemoria (in ritardo): " if late else "⏰ Promemoria: "
        try:
            await self.gateway.send_message(
                record.chat_id,
                prefix + text,
                message_thread_id=record.topic_id,
            )
        except GatewayError as exc:
            logger.warning(
                "Invio promemoria fallito: id=%s codice=%s", record.id, exc.code
            )
            with self.db.transaction() as conn:
                attempts = record.attempts + 1
                if exc.retryable and attempts < MAX_SEND_ATTEMPTS:
                    conn.execute(
                        """
                        UPDATE reminders
                        SET status = 'pending', attempts = ?
                        WHERE id = ? AND status = 'sending'
                        """,
                        (attempts, record.id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE reminders
                        SET status = 'failed', attempts = ?, text_ciphertext = NULL
                        WHERE id = ? AND status = 'sending'
                        """,
                        (attempts, record.id),
                    )
            return "failed"

        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE reminders
                SET status = 'sent', sent_at_utc = ?, text_ciphertext = NULL,
                    attempts = attempts + 1
                WHERE id = ? AND status = 'sending'
                """,
                (to_iso(now), record.id),
            )
        return "sent"
