"""Configurazione logging sicura: niente payload Telegram, niente segreti."""

from __future__ import annotations

import logging
from typing import Any, Iterable


def _scrub(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        result = value
        for secret in secrets:
            if secret:
                result = result.replace(secret, "[REDACTED]")
        return result
    if isinstance(value, dict):
        return {_scrub(k, secrets): _scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_scrub(v, secrets) for v in value)
    if isinstance(value, list):
        return [_scrub(v, secrets) for v in value]
    return value


class SecretRedactionFilter(logging.Filter):
    """Ultima barriera: sostituisce i segreti noti nei messaggi di log."""

    def __init__(self, secrets: Iterable[str]) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secrets:
            record.msg = _scrub(record.msg, self._secrets)
            record.args = _scrub(record.args, self._secrets)
        return True


NOISY_LOGGERS = (
    "httpx",
    "httpcore",
    "telegram",
    "telegram.ext",
    "apscheduler",
    "asyncio",
)


def configure_logging(level: str, secrets: Iterable[str]) -> None:
    """Configura il logger applicativo.

    I logger di librerie (python-telegram-bot, httpx) sono forzati a CRITICAL
    per evitare che payload o URL con token finiscano nei log, anche se
    LOG_LEVEL=DEBUG per il codice applicativo.
    """
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(numeric_level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    handler.addFilter(SecretRedactionFilter(secrets))
    root.addHandler(handler)
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.CRITICAL)
