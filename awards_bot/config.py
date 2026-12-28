"""Configurazione centralizzata tramite variabili d'ambiente.

I messaggi d'errore non includono mai il valore di token o chiavi: citano
soltanto il nome della variabile non valida.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet


class ConfigError(ValueError):
    """Errore di configurazione sicuro da mostrare all'avvio."""


DEFAULT_TIMEZONE = "Europe/Rome"

EXTRA_FINALISTS_CHOICES = ("runner_up", "none", "top_ranked")
SEEDING_CHOICES = ("standard", "random")
LOG_LEVEL_CHOICES = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    source_group_id: int
    private_channel_id: int
    timezone: str = DEFAULT_TIMEZONE
    auto_forward_reactions: int = 5
    monthly_shortlist_size: int = 10
    context_messages_before: int = 3
    context_messages_after: int = 3
    context_window_minutes: int = 5
    max_reply_chain_depth: int = 10
    monthly_vote_duration_hours: int = 24
    tournament_round_hours: int = 24
    tiebreak_vote_hours: int = 12
    reminder_min_minutes: int = 1
    reminder_max_days: int = 365
    reminder_max_late_days: int = 7
    metadata_retention_months: int = 13
    reminder_encryption_key: str = ""
    owner_hmac_key: str = ""
    # Impostazioni aggiuntive documentate
    database_path: str = "data/awards_bot.sqlite3"
    admin_user_ids: tuple[int, ...] = ()
    tournament_extra_finalists: str = "runner_up"
    tournament_seeding: str = "standard"
    log_level: str = "INFO"
    scheduler_interval_seconds: int = 5

    def secret_values(self) -> tuple[str, ...]:
        return tuple(
            v
            for v in (
                self.telegram_bot_token,
                self.reminder_encryption_key,
                self.owner_hmac_key,
            )
            if v
        )


def _get(env: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    raw = env.get(name)
    if raw is None:
        return default
    value = raw.strip()
    if value == "":
        return default
    return value


def _required(env: Mapping[str, str], name: str) -> str:
    value = _get(env, name)
    if value is None:
        raise ConfigError(f"Variabile d'ambiente obbligatoria mancante: {name}")
    return value


def _parse_int(env: Mapping[str, str], name: str, default: int | None = None) -> int:
    raw = _get(env, name)
    if raw is None:
        if default is None:
            raise ConfigError(f"Variabile d'ambiente obbligatoria mancante: {name}")
        return default
    try:
        return int(raw, 10)
    except ValueError as exc:
        raise ConfigError(f"{name} deve essere un numero intero") from exc


def _parse_int_list(env: Mapping[str, str], name: str) -> tuple[int, ...]:
    raw = _get(env, name)
    if raw is None:
        return ()
    result: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            result.append(int(part, 10))
        except ValueError as exc:
            raise ConfigError(
                f"{name} deve contenere ID numerici separati da virgola"
            ) from exc
    return tuple(dict.fromkeys(result))


def _parse_choice(env: Mapping[str, str], name: str, default: str, choices: tuple[str, ...]) -> str:
    value = _get(env, name, default)
    assert value is not None
    for choice in choices:
        if value.lower() == choice.lower():
            return choice
    raise ConfigError(f"{name} non valida: valori ammessi {', '.join(choices)}")


def _check_range(name: str, value: int, minimum: int, maximum: int | None = None) -> int:
    if value < minimum or (maximum is not None and value > maximum):
        if maximum is None:
            raise ConfigError(f"{name} deve essere almeno {minimum}")
        raise ConfigError(f"{name} deve essere tra {minimum} e {maximum}")
    return value


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Legge e valida la configurazione. Non stampa mai i valori dei segreti."""
    if env is None:
        env = os.environ

    token = _required(env, "TELEGRAM_BOT_TOKEN")
    source_group_id = _parse_int(env, "SOURCE_GROUP_ID")
    private_channel_id = _parse_int(env, "PRIVATE_CHANNEL_ID")
    if source_group_id >= 0:
        raise ConfigError("SOURCE_GROUP_ID deve essere un ID negativo di gruppo/supergruppo")
    if private_channel_id >= 0:
        raise ConfigError("PRIVATE_CHANNEL_ID deve essere un ID negativo di canale")
    if source_group_id == private_channel_id:
        raise ConfigError("SOURCE_GROUP_ID e PRIVATE_CHANNEL_ID devono essere diversi")

    timezone = _get(env, "TIMEZONE", DEFAULT_TIMEZONE)
    assert timezone is not None
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError("TIMEZONE non valido (esempio: Europe/Rome)") from exc

    auto_forward = _check_range(
        "AUTO_FORWARD_REACTIONS", _parse_int(env, "AUTO_FORWARD_REACTIONS", 5), 1
    )
    shortlist = _check_range(
        "MONTHLY_SHORTLIST_SIZE", _parse_int(env, "MONTHLY_SHORTLIST_SIZE", 10), 2, 10
    )
    context_before = _check_range(
        "CONTEXT_MESSAGES_BEFORE", _parse_int(env, "CONTEXT_MESSAGES_BEFORE", 3), 0, 50
    )
    context_after = _check_range(
        "CONTEXT_MESSAGES_AFTER", _parse_int(env, "CONTEXT_MESSAGES_AFTER", 3), 0, 50
    )
    context_window = _check_range(
        "CONTEXT_WINDOW_MINUTES", _parse_int(env, "CONTEXT_WINDOW_MINUTES", 5), 0, 1440
    )
    chain_depth = _check_range(
        "MAX_REPLY_CHAIN_DEPTH", _parse_int(env, "MAX_REPLY_CHAIN_DEPTH", 10), 0, 100
    )
    monthly_hours = _check_range(
        "MONTHLY_VOTE_DURATION_HOURS",
        _parse_int(env, "MONTHLY_VOTE_DURATION_HOURS", 24),
        1,
        24 * 60,
    )
    round_hours = _check_range(
        "TOURNAMENT_ROUND_HOURS", _parse_int(env, "TOURNAMENT_ROUND_HOURS", 24), 1, 24 * 60
    )
    tiebreak_hours = _check_range(
        "TIEBREAK_VOTE_HOURS", _parse_int(env, "TIEBREAK_VOTE_HOURS", 12), 1, 24 * 60
    )
    reminder_min = _check_range(
        "REMINDER_MIN_MINUTES", _parse_int(env, "REMINDER_MIN_MINUTES", 1), 1, 24 * 60
    )
    reminder_max_days = _check_range(
        "REMINDER_MAX_DAYS", _parse_int(env, "REMINDER_MAX_DAYS", 365), 1, 36500
    )
    late_days = _check_range(
        "REMINDER_MAX_LATE_DAYS", _parse_int(env, "REMINDER_MAX_LATE_DAYS", 7), 0, 36500
    )
    retention_months = _check_range(
        "METADATA_RETENTION_MONTHS", _parse_int(env, "METADATA_RETENTION_MONTHS", 13), 1, 1200
    )

    encryption_key = _required(env, "REMINDER_ENCRYPTION_KEY")
    try:
        Fernet(encryption_key.encode("ascii"))
    except Exception as exc:  # noqa: BLE001 - il dettaglio potrebbe contenere la chiave
        raise ConfigError(
            "REMINDER_ENCRYPTION_KEY non valida: serve una chiave Fernet "
            "(generare con: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\")"
        ) from exc

    hmac_key = _required(env, "OWNER_HMAC_KEY")
    if len(hmac_key) < 16:
        raise ConfigError("OWNER_HMAC_KEY deve avere almeno 16 caratteri")
    if hmac_key == encryption_key:
        raise ConfigError("OWNER_HMAC_KEY deve essere diversa da REMINDER_ENCRYPTION_KEY")

    admin_ids = _parse_int_list(env, "ADMIN_USER_IDS")
    extra_finalists = _parse_choice(
        env, "TOURNAMENT_EXTRA_FINALISTS", "runner_up", EXTRA_FINALISTS_CHOICES
    )
    seeding = _parse_choice(env, "TOURNAMENT_SEEDING", "standard", SEEDING_CHOICES)
    log_level = _parse_choice(env, "LOG_LEVEL", "INFO", LOG_LEVEL_CHOICES)
    scheduler_interval = _check_range(
        "SCHEDULER_INTERVAL_SECONDS",
        _parse_int(env, "SCHEDULER_INTERVAL_SECONDS", 5),
        1,
        3600,
    )

    database_path = _get(env, "DATABASE_PATH", "data/awards_bot.sqlite3")
    assert database_path is not None
    if database_path == ":memory:":
        db_path = database_path
    else:
        db_path = str(Path(database_path).expanduser())

    return Settings(
        telegram_bot_token=token,
        source_group_id=source_group_id,
        private_channel_id=private_channel_id,
        timezone=timezone,
        auto_forward_reactions=auto_forward,
        monthly_shortlist_size=shortlist,
        context_messages_before=context_before,
        context_messages_after=context_after,
        context_window_minutes=context_window,
        max_reply_chain_depth=chain_depth,
        monthly_vote_duration_hours=monthly_hours,
        tournament_round_hours=round_hours,
        tiebreak_vote_hours=tiebreak_hours,
        reminder_min_minutes=reminder_min,
        reminder_max_days=reminder_max_days,
        reminder_max_late_days=late_days,
        metadata_retention_months=retention_months,
        reminder_encryption_key=encryption_key,
        owner_hmac_key=hmac_key,
        database_path=db_path,
        admin_user_ids=admin_ids,
        tournament_extra_finalists=extra_finalists,
        tournament_seeding=seeding,
        log_level=log_level,
        scheduler_interval_seconds=scheduler_interval,
    )
