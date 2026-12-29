from __future__ import annotations

import pytest

from awards_bot.config import ConfigError, load_settings


def test_valid_configuration_with_defaults(base_env):
    base_env.pop("AUTO_FORWARD_REACTIONS")
    base_env.pop("MONTHLY_SHORTLIST_SIZE")
    base_env.pop("TIMEZONE")
    settings = load_settings(base_env)
    assert settings.timezone == "Europe/Rome"
    assert settings.auto_forward_reactions == 5
    assert settings.banger_vote_hours == 24
    assert settings.banger_approval_votes == 5
    assert settings.banger_rejection_votes == 5
    assert settings.monthly_shortlist_size == 10
    assert settings.source_group_id == -1001111111111
    assert settings.private_channel_id == -1002222222222
    assert settings.admin_user_ids == (9001, 9002)
    assert settings.tournament_extra_finalists == "runner_up"
    assert settings.tournament_seeding == "standard"
    assert settings.manual_poll_min_minutes == 1
    assert settings.manual_poll_max_days == 365
    assert settings.monthly_nomination_limit == 5


def test_missing_required_variable_mentions_name_not_secrets(base_env):
    token = base_env.pop("TELEGRAM_BOT_TOKEN")
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    message = str(excinfo.value)
    assert "TELEGRAM_BOT_TOKEN" in message
    assert token not in message


def test_missing_each_required_variable(base_env):
    required = [
        "TELEGRAM_BOT_TOKEN",
        "SOURCE_GROUP_ID",
        "PRIVATE_CHANNEL_ID",
    ]
    for name in required:
        env = dict(base_env)
        env.pop(name)
        with pytest.raises(ConfigError) as excinfo:
            load_settings(env)
        assert name in str(excinfo.value)


def test_invalid_numbers_do_not_include_token(base_env):
    base_env["AUTO_FORWARD_REACTIONS"] = "cinque"
    with pytest.raises(ConfigError) as excinfo:
        load_settings(base_env)
    message = str(excinfo.value)
    assert "AUTO_FORWARD_REACTIONS" in message
    assert base_env["TELEGRAM_BOT_TOKEN"] not in message


def test_removed_reminder_variables_are_not_required(base_env):
    # Le vecchie variabili della funzione promemoria sono ignorate.
    assert "REMINDER_ENCRYPTION_KEY" not in base_env
    assert "OWNER_HMAC_KEY" not in base_env
    settings = load_settings(base_env)
    assert not hasattr(settings, "reminder_encryption_key")
    assert not hasattr(settings, "owner_hmac_key")


@pytest.mark.parametrize(
    "name,value",
    [
        ("TIMEZONE", "Marte/Olympus"),
        ("AUTO_FORWARD_REACTIONS", "0"),
        ("BANGER_VOTE_HOURS", "0"),
        ("BANGER_VOTE_HOURS", "48"),
        ("BANGER_APPROVAL_VOTES", "0"),
        ("BANGER_APPROVAL_VOTES", "1001"),
        ("BANGER_REJECTION_VOTES", "0"),
        ("BANGER_REJECTION_VOTES", "1001"),
        ("MONTHLY_SHORTLIST_SIZE", "11"),
        ("MONTHLY_SHORTLIST_SIZE", "1"),
        ("MONTHLY_NOMINATION_LIMIT", "-1"),
        ("CONTEXT_WINDOW_MINUTES", "-1"),
        ("MONTHLY_VOTE_DURATION_HOURS", "0"),
        ("MANUAL_POLL_MIN_MINUTES", "0"),
        ("MANUAL_POLL_MAX_DAYS", "0"),
        ("METADATA_RETENTION_MONTHS", "0"),
        ("TOURNAMENT_EXTRA_FINALISTS", "casuale"),
        ("TOURNAMENT_SEEDING", "altro"),
        ("SOURCE_GROUP_ID", "12345"),
        ("PRIVATE_CHANNEL_ID", "-1001111111111"),
        ("ADMIN_USER_IDS", "9001,abc"),
        ("ADMIN_USER_IDS", "0"),
        ("ADMIN_USER_IDS", "-100123"),
    ],
)
def test_invalid_values(base_env, name, value):
    base_env[name] = value
    with pytest.raises(ConfigError):
        load_settings(base_env)


def test_custom_valid_settings(base_env):
    base_env["TOURNAMENT_EXTRA_FINALISTS"] = "none"
    base_env["TOURNAMENT_SEEDING"] = "random"
    base_env["ADMIN_USER_IDS"] = ""
    settings = load_settings(base_env)
    assert settings.tournament_extra_finalists == "none"
    assert settings.tournament_seeding == "random"
    assert settings.admin_user_ids == ()
