"""Gateway verso Telegram: protocollo astratto e implementazione PTB.

Il core del bot dipende solo dal protocollo, così i test usano un gateway
finto senza rete. Nel gateway reale gli errori sono tradotti in codici
sintetici, senza descrizioni che possano contenere contenuti o segreti.
"""

from __future__ import annotations

from typing import Any, Protocol, Sequence

from .models import (
    ForwardResult,
    GatewayError,
    PollSnapshot,
    SentPoll,
)
from .timeutil import ensure_utc


class Gateway(Protocol):
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
    ) -> int: ...

    async def forward_message(
        self, channel_id: int, from_chat_id: int, message_id: int
    ) -> ForwardResult: ...

    async def send_poll(
        self,
        chat_id: int,
        question: str,
        options: Sequence[str],
        *,
        message_thread_id: int | None = None,
        buttons: Any | None = None,
    ) -> SentPoll: ...

    async def stop_poll(self, chat_id: int, message_id: int) -> PollSnapshot: ...

    async def delete_message(self, chat_id: int, message_id: int) -> None: ...


def _to_url_keyboard(buttons: Any) -> Any | None:
    if not buttons:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    rows = [
        [InlineKeyboardButton(text=text, url=url) for text, url in row]
        for row in buttons
    ]
    return InlineKeyboardMarkup(rows)


def _message_preview(message: Any) -> str | None:
    text = getattr(message, "text", None) or getattr(message, "caption", None)
    if isinstance(text, str) and text.strip():
        return text
    for attr, label in (
        ("animation", "GIF"),
        ("video", "Video"),
        ("photo", "Foto"),
        ("sticker", "Sticker"),
        ("voice", "Vocale"),
        ("audio", "Audio"),
        ("document", "Documento"),
        ("video_note", "Video nota"),
        ("poll", "Sondaggio"),
        ("location", "Posizione"),
        ("contact", "Contatto"),
    ):
        if getattr(message, attr, None) is not None:
            return f"[{label}]"
    return None


def _map_error(exc: Exception) -> GatewayError:
    from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

    # Attenzione: in python-telegram-bot BadRequest deriva da NetworkError,
    # quindi gli errori API vanno classificati PRIMA di NetworkError/TimedOut.
    if isinstance(exc, RetryAfter):
        return GatewayError("retry_after", retryable=True)
    if isinstance(exc, Forbidden):
        return GatewayError("forbidden", retryable=False)
    if isinstance(exc, BadRequest):
        description = str(exc).lower()
        if "poll has already been closed" in description or "poll is closed" in description:
            return GatewayError("already_closed", retryable=False)
        if "message to forward not found" in description or "message_id_invalid" in description:
            return GatewayError("not_forwardable", retryable=False)
        if "message can't be forwarded" in description or "can't be forwarded" in description:
            return GatewayError("not_forwardable", retryable=False)
        return GatewayError("bad_request", retryable=False)
    if isinstance(exc, (TimedOut, NetworkError)):
        return GatewayError("network", retryable=True)
    return GatewayError("telegram_error", retryable=False)


class TelegramBotGateway:
    """Adattatore asincrono basato su python-telegram-bot."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        parse_mode: str | None = None,
    ) -> int:
        kwargs: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        try:
            message = await self._bot.send_message(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _map_error(exc) from None
        return int(message.message_id)

    async def forward_message(
        self, channel_id: int, from_chat_id: int, message_id: int
    ) -> ForwardResult:
        try:
            message = await self._bot.forward_message(
                chat_id=channel_id, from_chat_id=from_chat_id, message_id=message_id
            )
        except Exception as exc:  # noqa: BLE001
            raise _map_error(exc) from None
        original_date = None
        origin = getattr(message, "forward_origin", None)
        origin_date = getattr(origin, "date", None)
        if origin_date is not None:
            original_date = ensure_utc(origin_date)
        return ForwardResult(
            channel_message_id=int(message.message_id),
            original_date_utc=original_date,
            preview=_message_preview(message),
        )

    async def send_poll(
        self,
        chat_id: int,
        question: str,
        options: Sequence[str],
        *,
        message_thread_id: int | None = None,
        buttons: Any | None = None,
    ) -> SentPoll:
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "question": question,
            "options": list(options),
            "is_anonymous": True,
            "allows_multiple_answers": False,
            "allows_revoting": True,
        }
        if message_thread_id is not None:
            kwargs["message_thread_id"] = message_thread_id
        keyboard = _to_url_keyboard(buttons)
        if keyboard is not None:
            kwargs["reply_markup"] = keyboard
        try:
            message = await self._bot.send_poll(**kwargs)
        except Exception as exc:  # noqa: BLE001
            raise _map_error(exc) from None
        poll = message.poll
        if poll is None:
            raise GatewayError("poll_missing", retryable=False)
        return SentPoll(poll_id=str(poll.id), message_id=int(message.message_id))

    async def stop_poll(self, chat_id: int, message_id: int) -> PollSnapshot:
        try:
            poll = await self._bot.stop_poll(chat_id=chat_id, message_id=message_id)
        except Exception as exc:  # noqa: BLE001
            raise _map_error(exc) from None
        return PollSnapshot(
            poll_id=str(poll.id),
            option_counts=tuple(int(opt.voter_count) for opt in poll.options),
            total_voters=int(poll.total_voter_count or 0),
            is_closed=bool(poll.is_closed),
        )

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        from telegram.error import BadRequest

        try:
            await self._bot.delete_message(
                chat_id=chat_id, message_id=message_id
            )
        except BadRequest as exc:
            description = str(exc).lower()
            if (
                "message to delete not found" in description
                or "message not found" in description
                or "message_id_invalid" in description
            ):
                raise GatewayError("message_not_found", retryable=False) from None
            raise _map_error(exc) from None
        except Exception as exc:  # noqa: BLE001
            raise _map_error(exc) from None
