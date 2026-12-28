"""Collegamenti ai post di canale e gruppo (funzionano solo per i membri)."""

from __future__ import annotations


def message_link(chat_id: int, message_id: int, *, thread_id: int | None = None) -> str:
    """Link privato t.me/c/... a un messaggio di supergruppo o canale."""
    raw = str(chat_id)
    if raw.startswith("-100"):
        internal = raw[4:]
    elif raw.startswith("-"):
        internal = raw[1:]
    else:
        internal = raw
    if thread_id is not None:
        return f"https://t.me/c/{internal}/{thread_id}/{message_id}"
    return f"https://t.me/c/{internal}/{message_id}"


def channel_message_link(channel_id: int, message_id: int) -> str:
    return message_link(channel_id, message_id)
