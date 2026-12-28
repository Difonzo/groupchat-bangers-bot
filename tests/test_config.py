from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from awards_bot.config import ConfigError, load_settings


def test_valid_configuration_with_defaults(base_env):
    base_env.pop("AUTO_FORWARD_REACTIONS")
    base_env.pop("MONTHLY_SHORTLIST_SIZE")
    base_env.pop("TIMEZONE")
    settings = load_settings(base_env)
    assert settings.timezone == "Europe/Rome"
    assert settings.auto_forward_reactions == 5
    assert settings.monthly_shortlist_size == 10
    assert settings.source_group_id == -1001111111111
    assert settings.private_channel_id == -1002222222222
    assert settings.admin_user_ids == (9001, 9002)
    assert settings.tournament_extra_finalists == "runner_up"
    assert settings.tournament_seeding == "standard"


def test_missing_required_variable_mentions_name_not_secrets(base_env):
    token = base_env.pop("TELEGRAM_BOT_TOKEN")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    message = str(excinfo.value)
    assert "TELEGRAM_BOT_TOKEN" in message
    assert token not in message
    assert base_env["REMINDER_ENCRYPTION_KEY"] not in message
    assert base_env["OWNER_HMAC_KEY"] not in message


def test_missing_each_required_variable(base_env):
    required = [
        "TELEGRAM_BOT_TOKEN",
        "SOURCE_GROUP_ID",
        "PRIVATE_CHANNEL_ID",
        "REMINDER_ENCRYPTION_KEY",
        "OWNER_HMAC_KEY",
    ]
    for name in required:
        env = dict(base_env)
        env.pop(name)
        with pytest.raises(ConfigError) as excinfo:
            load_settings(env)
        assert name in str(excinfo.value)


def test_invalid_numbers_do_not_include_secrets(base_env):
    base_env["AUTO_FORWARD_REACTIONS"] = "cinque"
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    message = str(excinfo.value)
    assert "AUTO_FORWARD_REACTIONS" in message
    assert base_env["TELEGRAM_BOT_TOKEN"] not in message
    assert base_env["REMINDER_ENCRYPTION_KEY"] not in message


@pytest.mark.parametrize(
    "name,value",
    [
        ("TIMEZONE", "Marte/Olympus"),
        ("AUTO_FORWARD_REACTIONS", "0"),
        ("MONTHLY_SHORTLIST_SIZE", "11"),
        ("MONTHLY_SHORTLIST_SIZE", "1"),
        ("CONTEXT_WINDOW_MINUTES", "-1"),
        ("MONTHLY_VOTE_DURATION_HOURS", "0"),
        ("REMINDER_MIN_MINUTES", "0"),
        ("REMINDER_MAX_LATE_DAYS", "-1"),
        ("METADATA_RETENTION_MONTHS", "0"),
        ("TOURNAMENT_EXTRA_FINALISTS", "casuale"),
        ("TOURNAMENT_SEEDING", "altro"),
        ("SOURCE_GROUP_ID", "12345"),
        ("PRIVATE_CHANNEL_ID", "-1001111111111"),
        ("ADMIN_USER_IDS", "9001,abc"),
    ],
)
def test_invalid_values(base_env, name, value):
    base_env[name] = value
    with pytest.raises(ConfigError):
        load_settings(base_env)


def test_bad_encryption_key_does_not_leak_key(base_env):
    bad_key = "chiave-segreta-non-valida-123456"
    base_env["REMINDER_ENCRYPTION_KEY"] = bad_key
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    message = str(excinfo.value)
    assert "REMINDER_ENCRYPTION_KEY" in message
    assert bad_key not in message


def test_hmac_key_constraints(base_env):
    base_env["OWNER_HMAC_KEY"] = "corta"
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    assert "corta" not in str(excinfo.value)

    base_env["OWNER_HMAC_KEY"] = base_env["REMINDER_ENCRYPTION_KEY"]
    with pytest.raises(ConfigError):
        load_settings(base_env)


def test_invalid_encryption_key_empty(base_env):
    base_env["REMINDER_ENCRYPTION_KEY"] = "   "
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    assert "REMINDER_ENCRYPTION_KEY" in str(excinfo.value)


def test_custom_valid_settings(base_env):
    base_env["REMINDER_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    base_env["TOURNAMENT_EXTRA_FINALISTS"] = "none"
    base_env["TOURNAMENT_SEEDING"] = "random"
    base_env["ADMIN_USER_IDS"] = ""
    settings = load_settings(base_env)
    assert settings.tournament_extra_finalists == "none"
    assert settings.tournament_seeding == "random"
    assert settings.admin_user_ids == ()
