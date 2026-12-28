from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from awards_bot.bot import (
    ADMIN_BOT_COMMANDS,
    ALLOWED_UPDATES,
    PUBLIC_BOT_COMMANDS,
    build_message_event,
    build_poll_event,
    build_reaction_count_event,
    build_reaction_event,
    configure_bot_commands,
    create_application,
)
from awards_bot.config import load_settings
from awards_bot.models import GatewayError
from awards_bot.store import get_message

from conftest import dash_lines, make_event

UTC = timezone.utc


def test_application_wires_handlers_and_allowed_updates(base_env, tmp_path):
    base_env["DATABASE_PATH"] = ":memory:"
    settings = load_settings(base_env)
    app = create_application(settings)
    total_handlers = sum(len(handlers) for handlers in app.handlers.values())
    assert total_handlers == 3
    assert "message" in ALLOWED_UPDATES
    assert "message_reaction" in ALLOWED_UPDATES
    assert "message_reaction_count" in ALLOWED_UPDATES


def test_build_message_event_only_passes_command_text():
    date = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    normal = SimpleNamespace(
        update_id=1,
        message=SimpleNamespace(
            chat_id=-1001,
            message_id=10,
            date=date,
            is_topic_message=True,
            message_thread_id=55,
            reply_to_message=SimpleNamespace(
                message_id=9,
                date=date - timedelta(minutes=1),
                is_topic_message=True,
                message_thread_id=55,
                reply_to_message=None,
            ),
            from_user=SimpleNamespace(id=501, is_bot=False),
            text="testo riservato che non deve essere passato",
        ),
    )
    event = build_message_event(normal)
    assert event is not None
    assert event.command_text is None
    assert event.topic_id == 55
    assert event.reply_to_message_id == 9
    assert event.reply_target_date_utc == date - timedelta(minutes=1)
    assert not hasattr(event, "text")

    command = SimpleNamespace(
        update_id=2,
        message=SimpleNamespace(
            chat_id=-1001,
            message_id=11,
            date=date,
            is_topic_message=False,
            message_thread_id=None,
            reply_to_message=SimpleNamespace(
                message_id=9,
                date=date - timedelta(minutes=1),
                is_topic_message=False,
                message_thread_id=None,
                reply_to_message=SimpleNamespace(message_id=5),
            ),
            from_user=SimpleNamespace(id=501, is_bot=False),
            text="/nomina@MyBot",
        ),
    )
    event2 = build_message_event(command)
    assert event2.command_text == "/nomina@MyBot"
    assert event2.topic_id is None
    assert event2.reply_target_reply_to_id == 5


def test_build_reaction_events_maps_emoji_custom_and_paid():
    from telegram import ReactionCount, ReactionTypeCustomEmoji, ReactionTypeEmoji, ReactionTypePaid

    heart = ReactionTypeEmoji(emoji="❤")
    custom = ReactionTypeCustomEmoji(custom_emoji_id="999")
    paid = ReactionTypePaid()
    update = SimpleNamespace(
        update_id=7,
        message_reaction=SimpleNamespace(
            chat=SimpleNamespace(id=-1001),
            message_id=10,
            old_reaction=(heart,),
            new_reaction=(ReactionTypeEmoji(emoji="🔥"), custom),
            user=SimpleNamespace(id=501),
        ),
    )
    event = build_reaction_event(update)
    assert event.chat_id == -1001
    assert event.message_id == 10
    assert event.old_keys == ("emoji:❤",)
    assert event.new_keys == ("emoji:🔥", "custom")
    assert not hasattr(event, "user")

    count_update = SimpleNamespace(
        update_id=8,
        message_reaction_count=SimpleNamespace(
            chat=SimpleNamespace(id=-1001),
            message_id=10,
            reactions=(
                ReactionCount(type=heart, total_count=3),
                ReactionCount(type=ReactionTypeCustomEmoji(custom_emoji_id="1"), total_count=1),
                ReactionCount(type=ReactionTypeCustomEmoji(custom_emoji_id="2"), total_count=2),
                ReactionCount(type=paid, total_count=1),
            ),
        ),
    )
    count_event = build_reaction_count_event(count_update)
    assert count_event.counts == (("custom", 3), ("emoji:❤", 3), ("paid", 1))


def test_bot_command_lists_public_two_and_admin_all_english():
    assert [name for name, _ in PUBLIC_BOT_COMMANDS] == ["nomina", "help"]
    assert len(ADMIN_BOT_COMMANDS) == 6
    for name, description in PUBLIC_BOT_COMMANDS + ADMIN_BOT_COMMANDS:
        assert name == name.lower()
        assert description
        # Descrizioni in inglese (niente accenti italiani tipici).
        assert all(ord(ch) < 128 for ch in description)
    assert {name for name, _ in ADMIN_BOT_COMMANDS} == {
        "nomina",
        "help",
        "stato",
        "votazioni",
        "risolvi",
        "sondaggio",
    }


async def test_configure_bot_commands_sets_public_and_admin_scopes(settings):
    class FakeBot:
        def __init__(self):
            self.calls = []

        async def set_my_commands(self, commands, scope=None):
            self.calls.append((scope, [c.command for c in commands]))

    bot = FakeBot()
    await configure_bot_commands(bot, settings)
    # default pubblico + chat privata admin + gruppo per admin (2 admin nei settings di test)
    assert len(bot.calls) == 1 + 2 * len(settings.admin_user_ids)
    default_scope, default_cmds = bot.calls[0]
    assert type(default_scope).__name__ == "BotCommandScopeDefault"
    assert default_cmds == ["nomina", "help"]
    for scope, cmds in bot.calls[1:]:
        assert cmds == ["nomina", "help", "stato", "votazioni", "risolvi", "sondaggio"]
        assert type(scope).__name__ in ("BotCommandScopeChat", "BotCommandScopeChatMember")


async def test_configure_bot_commands_survives_failures(settings):
    class FailingBot:
        def __init__(self):
            self.calls = 0

        async def set_my_commands(self, commands, scope=None):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("boom")

    bot = FailingBot()
    await configure_bot_commands(bot, settings)
    # Tenta default + scope admin senza propagare l'eccezione.
    assert bot.calls == 1 + 2 * len(settings.admin_user_ids)


async def test_help_alias_responds_in_english(runtime, gateway, clock):
    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=clock.now,
            user_id=501,
            command_text="/help",
        )
    )
    reply = gateway.sent_to(group)[-1].text
    assert "Available commands" in reply
    assert "/nomina" in reply
    # Anche un utente normale in privato può usare /help.
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=501,
            message_id=11,
            date=clock.now,
            user_id=501,
            command_text="/help",
        )
    )
    assert "Available commands" in gateway.sent_to(501)[-1].text


def test_build_poll_event():
    update = SimpleNamespace(
        update_id=9,
        poll=SimpleNamespace(
            id="poll-1",
            options=(
                SimpleNamespace(voter_count=2),
                SimpleNamespace(voter_count=3),
            ),
            total_voter_count=5,
            is_closed=True,
        ),
    )
    event = build_poll_event(update)
    assert event.poll_id == "poll-1"
    assert event.option_counts == (2, 3)
    assert event.total_voters == 5
    assert event.is_closed is True


async def test_privacy_database_and_logs_do_not_contain_text_or_user_ids(
    runtime, gateway, clock, caplog
):
    caplog.set_level(logging.DEBUG)
    secret = "TESTO-ASSOLUTAMENTE-SEGRETO-4242"
    user_id = 777123
    group = runtime.settings.source_group_id
    # Messaggio normale: il testo non è nemmeno nel DTO.
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=clock.now,
            user_id=user_id,
            topic_id=None,
        )
    )
    # Comando con testo contenente il segreto: transitorio, mai persistito.
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group,
            message_id=11,
            date=clock.now,
            user_id=user_id,
            command_text=f"/sondaggio {secret}",
        )
    )
    # Archivia il messaggio normale.
    await runtime.archive.archive_message(group, 10, "manual")

    with runtime.db.read() as conn:
        tables = [
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        ]
        dump_parts: list[str] = []
        for table in tables:
            rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            for row in rows:
                dump_parts.append("|".join(str(v) for v in tuple(row)))
    dump = "\n".join(dump_parts)
    assert secret not in dump
    assert str(user_id) not in dump
    assert runtime.settings.telegram_bot_token not in dump
    assert secret not in caplog.text
    assert str(user_id) not in caplog.text


async def test_startup_recovers_inflight_archive_without_duplicate_header(
    runtime, gateway, clock, db
):
    from awards_bot.app_core import BotRuntime

    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=clock.now,
            user_id=501,
        )
    )
    # Simula un crash dopo la linea di apertura ma prima dell'inoltro.
    gateway.fail_next("forward", 10, GatewayError("network", retryable=True))
    await runtime.archive.archive_message(group, 10, "manual")
    with db.transaction() as conn:
        conn.execute("UPDATE messages SET archive_state = 'sending' WHERE message_id = 10")
    separators_before = len(dash_lines(gateway.channel_texts()))
    assert separators_before == 1  # linea di apertura già inviata
    restarted = BotRuntime(runtime.settings, db, gateway, clock)
    await restarted.recover_startup()
    with db.read() as conn:
        row = get_message(conn, group, 10)
        assert row.archive_state == "archived"
    assert len(dash_lines(gateway.channel_texts())) == 2  # apertura + chiusura, senza duplicati
    assert gateway.forwarded_ids() == [10]
