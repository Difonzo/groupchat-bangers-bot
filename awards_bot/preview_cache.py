"""Anteprime brevi dei messaggi tenute solo in memoria (mai su disco o DB).

La cache è volatile: al riavvio si svuota. Serve solo a rendere leggibili le
opzioni dei sondaggi manuali; nessun testo viene salvato in modo persistente.
"""

from __future__ import annotations

from collections import OrderedDict


class PreviewCache:
    def __init__(self, max_entries: int = 2000, max_chars: int = 120) -> None:
        self._max_entries = max_entries
        self._max_chars = max_chars
        self._data: OrderedDict[tuple[int, int], str] = OrderedDict()

    def _normalize(self, text: str) -> str:
        cleaned = " ".join(str(text).split())
        if len(cleaned) > self._max_chars:
            cleaned = cleaned[: self._max_chars - 1].rstrip() + "…"
        return cleaned

    def put(self, chat_id: int, message_id: int, preview: str | None) -> None:
        if not preview:
            return
        cleaned = self._normalize(preview)
        if not cleaned:
            return
        key = (int(chat_id), int(message_id))
        self._data[key] = cleaned
        self._data.move_to_end(key)
        while len(self._data) > self._max_entries:
            self._data.popitem(last=False)

    def get(self, chat_id: int, message_id: int) -> str | None:
        key = (int(chat_id), int(message_id))
        value = self._data.get(key)
        if value is not None:
            self._data.move_to_end(key)
        return value
