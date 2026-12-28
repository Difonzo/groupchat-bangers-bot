"""Quota mensile di /nomina per utente, senza salvare l'ID Telegram in chiaro."""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from .timeutil import ensure_utc, to_iso


def month_key(now: datetime, tz: ZoneInfo) -> str:
    local = ensure_utc(now).astimezone(tz)
    return f"{local.year:04d}-{local.month:02d}"


def quota_user_hash(secret: str, chat_id: int, user_id: int) -> str:
    """HMAC del nominatore, con chiave derivata dal token del bot."""
    key = hmac.new(
        secret.encode("utf-8"), b"nomination-quota-v1", hashlib.sha256
    ).digest()
    message = f"{chat_id}:{user_id}".encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def consume_nomination_quota(
    conn: sqlite3.Connection,
    *,
    secret: str,
    tz: ZoneInfo,
    chat_id: int,
    user_id: int,
    now: datetime,
    limit: int,
) -> tuple[bool, int]:
    """Consuma una nomina se disponibile.

    Restituisce (consentito, usato_dopo). Se il limite è già raggiunto non
    modifica il contatore. Da chiamare dentro la transazione dell'update.
    """
    key = month_key(now, tz)
    user_hash = quota_user_hash(secret, chat_id, user_id)
    row = conn.execute(
        "SELECT used FROM nomination_usage WHERE month_key = ? AND user_hash = ?",
        (key, user_hash),
    ).fetchone()
    used = int(row["used"]) if row is not None else 0
    if used >= limit:
        return False, used
    new_used = used + 1
    if row is None:
        conn.execute(
            """
            INSERT INTO nomination_usage (month_key, user_hash, used, updated_at_utc)
            VALUES (?, ?, ?, ?)
            """,
            (key, user_hash, new_used, to_iso(now)),
        )
    else:
        conn.execute(
            """
            UPDATE nomination_usage SET used = ?, updated_at_utc = ?
            WHERE month_key = ? AND user_hash = ?
            """,
            (new_used, to_iso(now), key, user_hash),
        )
    return True, new_used
