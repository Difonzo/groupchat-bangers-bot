"""Cifratura dei testi dei promemoria e pseudonimizzazione dei creatori."""

from __future__ import annotations

import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken


class ReminderCryptoError(ValueError):
    """Errore di cifratura/decifratura senza dettagli sul contenuto."""


def encrypt_text(key: str, plaintext: str) -> str:
    token = Fernet(key.encode("ascii")).encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_text(key: str, token: str) -> str:
    try:
        return Fernet(key.encode("ascii")).decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ReminderCryptoError("Impossibile decifrare il promemoria") from exc


def owner_hmac(key: str, chat_id: int, user_id: int) -> str:
    """HMAC-SHA256 stabile del creatore nel contesto della chat.

    È un dato pseudonimizzato, non anonimo: senza la chiave non è reversibile.
    """
    message = f"{chat_id}:{user_id}".encode("utf-8")
    return hmac.new(key.encode("utf-8"), message, hashlib.sha256).hexdigest()
