"""Modelli leggeri scambiati tra gateway Telegram, processore e servizi.

Non contengono testi dei messaggi del gruppo, nomi o username: solo i
metadati necessari all'elaborazione dell'update corrente (in memoria).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    pass


@dataclass(frozen=True)
class MessageEvent:
    update_id: int
    chat_id: int
    message_id: int
    date_utc: datetime | None
    topic_id: int | None
    reply_to_message_id: int | None
    user_id: int | None
    is_bot: bool
    # Testo solo per messaggi che sono comandi (transitorio, mai persistito).
    command_text: str | None = None
    # Metadati del messaggio a cui il comando /nomina risponde.
    reply_target_date_utc: datetime | None = None
    reply_target_topic_id: int | None = None
    reply_target_reply_to_id: int | None = None


@dataclass(frozen=True)
class ReactionEvent:
    update_id: int
    chat_id: int
    message_id: int
    old_keys: tuple[str, ...]
    new_keys: tuple[str, ...]


@dataclass(frozen=True)
class ReactionCountEvent:
    update_id: int
    chat_id: int
    message_id: int
    counts: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class PollEvent:
    update_id: int
    poll_id: str
    option_counts: tuple[int, ...]
    total_voters: int
    is_closed: bool


@dataclass(frozen=True)
class ForwardResult:
    channel_message_id: int
    original_date_utc: datetime | None


@dataclass(frozen=True)
class SentPoll:
    poll_id: str
    message_id: int


@dataclass(frozen=True)
class PollSnapshot:
    poll_id: str
    option_counts: tuple[int, ...]
    total_voters: int
    is_closed: bool


class GatewayError(Exception):
    """Errore sintetico del gateway Telegram, privo di contenuti dei messaggi."""

    def __init__(self, code: str, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable
