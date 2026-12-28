"""Selezione del contesto di un messaggio candidato.

Usa esclusivamente metadati già osservati dal bot: vicini temporali nello
stesso topic, entro la finestra configurata, più la catena dei reply.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .config import Settings
from .store import MessageRecord, get_message, get_temporal_neighbors
from .timeutil import UTC


@dataclass(frozen=True)
class ContextItem:
    message_id: int
    date_iso: str | None
    topic_id: int | None
    is_candidate: bool

    @property
    def sort_key(self) -> tuple[datetime, int]:
        if self.date_iso is None:
            return (datetime.max.replace(tzinfo=UTC), self.message_id)
        from .timeutil import from_iso

        return (from_iso(self.date_iso), self.message_id)


@dataclass(frozen=True)
class ContextPlan:
    items: tuple[ContextItem, ...]
    incomplete: bool


def _same_topic(a: int | None, b: int | None) -> bool:
    return a == b


def build_context_plan(
    conn: sqlite3.Connection, candidate: MessageRecord, settings: Settings
) -> ContextPlan:
    chat_id = candidate.chat_id
    selected: dict[int, MessageRecord] = {candidate.message_id: candidate}
    incomplete = candidate.observed == 0

    before, after = get_temporal_neighbors(
        conn,
        chat_id,
        candidate,
        before=settings.context_messages_before,
        after=settings.context_messages_after,
        window_seconds=settings.context_window_minutes * 60,
    )
    for neighbor in before + after:
        if _same_topic(neighbor.topic_id, candidate.topic_id):
            selected.setdefault(neighbor.message_id, neighbor)

    # Catena dei messaggi a cui il candidato risponde, fino al massimo configurato.
    parent_id = candidate.reply_to_message_id
    depth = 0
    seen_chain: set[int] = {candidate.message_id}
    while parent_id is not None:
        if depth >= settings.max_reply_chain_depth:
            incomplete = True
            break
        parent = get_message(conn, chat_id, parent_id)
        if (
            parent is None
            or parent.observed != 1
            or parent.message_id in seen_chain
            or not _same_topic(parent.topic_id, candidate.topic_id)
        ):
            incomplete = True
            break
        seen_chain.add(parent.message_id)
        selected.setdefault(parent.message_id, parent)
        parent_id = parent.reply_to_message_id
        depth += 1

    items = [
        ContextItem(
            message_id=record.message_id,
            date_iso=record.date_utc,
            topic_id=record.topic_id,
            is_candidate=record.message_id == candidate.message_id,
        )
        for record in selected.values()
    ]
    items.sort(key=lambda item: item.sort_key)
    return ContextPlan(items=tuple(items), incomplete=incomplete)
