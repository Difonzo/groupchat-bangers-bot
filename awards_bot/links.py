"""Collegamenti ai post del canale privato."""

from __future__ import annotations


def channel_message_link(channel_id: int, message_id: int) -> str:
    raw = str(channel_id)
    if raw.startswith("-100"):
        internal = raw[4:]
    elif raw.startswith("-"):
        internal = raw[1:]
    else:
        internal = raw
    return f"https://t.me/c/{internal}/{message_id}"
