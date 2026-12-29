from __future__ import annotations

from datetime import datetime, timedelta, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.models import PollEvent, ReactionCountEvent, ReactionEvent
from awards_bot.polls import get_poll_by_poll_id, insert_poll
from awards_bot.models import SentPoll
from awards_bot.processor import parse_command
from awards_bot.store import get_message, total_reactions
from awards_bot.timeutil import to_iso

from conftest import dash_lines, make_event

UTC = timezone.utc
GROUP = -1001111111111
CHANNEL = -1002222222222


async def observe(runtime, update_id, message_id, *, date=None, topic=None, reply_to=None, user=501, is_bot=False, chat_id=None):
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id,
            chat_id=chat_id or runtime.settings.source_group_id,
            message_id=message_id,
            date=date,
            topic_id=topic,
            reply_to=reply_to,
            user_id=user,
            is_bot=is_bot,
        )
    )


async def test_individual_reactions_threshold_archive_once(runtime, gateway, clock):
    await observe(runtime, 1, 100, date=clock.now)
    group = runtime.settings.source_group_id
    for i in range(4):
        await runtime.processor.handle_reaction(
            ReactionEvent(10 + i, group, 100, (), ("emoji:❤",))
        )
    assert gateway.forwards == []
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 100) == 4
        row = get_message(conn, group, 100)
        assert row.archive_state == "none"

    await runtime.processor.handle_reaction(
        ReactionEvent(20, group, 100, (), ("emoji:❤",))
    )
    assert gateway.forwarded_ids() == [100]
    with runtime.db.read() as conn:
        row = get_message(conn, group, 100)
        assert total_reactions(conn, group, 100) == 5
        assert row.archive_state == "voting"
        assert row.archive_reason == "auto"
        assert row.archived_at is not None
        assert row.archive_header_id is not None
        assert row.archive_candidate_id is not None
        assert row.archive_context_complete == 1

    texts = gateway.channel_texts()
    lines = dash_lines(texts)
    assert len(lines) == 1
    # Apertura: trattini a sinistra/destra, link solo sulla scritta centrale.
    assert lines[0] == (
        "-" * 16
        + ' <a href="https://t.me/c/1111111111/100">🔗 Apri nel gruppo</a> '
        + "-" * 16
    )
    opening_message = next(
        m for m in gateway.sent_to(runtime.settings.private_channel_id)
        if "Apri nel gruppo" in m.text
    )
    assert opening_message.parse_mode == "HTML"
    assert not any("Archivio messaggio" in t for t in texts)
    assert not any("Candidato:" in t for t in texts)

    # Una reaction successiva aggiorna i metadati ma non duplica l'archivio.
    await runtime.processor.handle_reaction(
        ReactionEvent(21, group, 100, (), ("emoji:🔥",))
    )
    assert gateway.forwarded_ids() == [100]
    assert len(dash_lines(gateway.channel_texts())) == 1
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 100) == 6


async def test_reaction_removal_change_and_no_auto_unarchive(runtime, gateway, clock):
    await observe(runtime, 1, 100, date=clock.now)
    group = runtime.settings.source_group_id
    for i in range(5):
        await runtime.processor.handle_reaction(
            ReactionEvent(10 + i, group, 100, (), ("emoji:❤",))
        )
    assert gateway.forwarded_ids() == [100]
    # Lo stesso utente cambia reaction: ❤ -> 👍 + 🔥 (old/new individuali).
    await runtime.processor.handle_reaction(
        ReactionEvent(20, group, 100, ("emoji:❤",), ("emoji:👍", "emoji:🔥"))
    )
    with runtime.db.read() as conn:
        rows = conn.execute(
            "SELECT emoji_key, count FROM reaction_counts WHERE chat_id = ? AND message_id = 100 ORDER BY emoji_key",
            (group,),
        ).fetchall()
        counts = {r["emoji_key"]: r["count"] for r in rows}
        assert counts == {"emoji:👍": 1, "emoji:🔥": 1, "emoji:❤": 4}
        assert total_reactions(conn, group, 100) == 6
    # Rimozione: scende sotto soglia ma l'archivio resta.
    await runtime.processor.handle_reaction(
        ReactionEvent(21, group, 100, ("emoji:❤",), ())
    )
    with runtime.db.read() as conn:
        row = get_message(conn, group, 100)
        assert total_reactions(conn, group, 100) == 5
        assert row.archive_state == "voting"
    for i in range(4):
        await runtime.processor.handle_reaction(
            ReactionEvent(30 + i, group, 100, ("emoji:❤",), ())
        )
    with runtime.db.read() as conn:
        # Restano 👍 e 🔥 dell'utente che ha cambiato reaction.
        assert total_reactions(conn, group, 100) == 2
        assert get_message(conn, group, 100).archive_state == "voting"
    # Un nuovo cambiamento oltre soglia non riarchivia.
    await runtime.processor.handle_reaction(
        ReactionEvent(40, group, 100, (), ("emoji:❤", "emoji:❤", "emoji:❤", "emoji:❤"))
    )
    assert gateway.forwarded_ids() == [100]


async def test_duplicate_update_id_is_idempotent(runtime, gateway, clock):
    await observe(runtime, 1, 100, date=clock.now)
    group = runtime.settings.source_group_id
    event = ReactionEvent(2, group, 100, (), ("emoji:❤",))
    await runtime.processor.handle_reaction(event)
    await runtime.processor.handle_reaction(event)  # duplicato
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 100) == 1
        assert conn.execute("SELECT COUNT(*) AS n FROM processed_updates").fetchone()["n"] == 2
    # Duplicato di un messaggio: risposta contata una sola volta.
    await observe(runtime, 3, 101, date=clock.now, reply_to=100)
    await observe(runtime, 3, 101, date=clock.now, reply_to=100)
    with runtime.db.read() as conn:
        assert get_message(conn, group, 100).reply_count == 1


async def test_reaction_count_aggregate_replaces_counts(runtime, gateway, clock):
    await observe(runtime, 1, 200, date=clock.now)
    group = runtime.settings.source_group_id
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(2, group, 200, (("emoji:❤", 3), ("emoji:🔥", 2)))
    )
    assert gateway.forwarded_ids() == [200]
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 200) == 5
        assert get_message(conn, group, 200).archive_state == "voting"
    # Nuovo aggregato più basso: sostituzione, non sottrazione; archivio mantenuto.
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(3, group, 200, (("emoji:❤", 2), ("emoji:🔥", 1)))
    )
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 200) == 3
        row = get_message(conn, group, 200)
        assert row.archive_state == "voting"
        counts = {
            r["emoji_key"]: r["count"]
            for r in conn.execute(
                "SELECT emoji_key, count FROM reaction_counts WHERE chat_id = ? AND message_id = 200",
                (group,),
            ).fetchall()
        }
        assert counts == {"emoji:❤": 2, "emoji:🔥": 1}
    # Aggregato duplicato (stesso update_id) ignorato.
    duplicate = ReactionCountEvent(4, group, 200, (("emoji:❤", 10),))
    await runtime.processor.handle_reaction_count(duplicate)
    await runtime.processor.handle_reaction_count(duplicate)
    with runtime.db.read() as conn:
        assert total_reactions(conn, group, 200) == 10
    assert gateway.forwarded_ids() == [200]


async def test_aggregate_update_for_unknown_prestart_message_marks_partial(
    runtime, gateway, clock
):
    group = runtime.settings.source_group_id
    original_date = datetime(2026, 10, 1, 8, 30, tzinfo=UTC)
    gateway.original_dates[(group, 350)] = original_date
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(7, group, 350, (("emoji:❤", 5),))
    )
    assert gateway.forwarded_ids() == [350]
    with runtime.db.read() as conn:
        row = get_message(conn, group, 350)
        assert row.archive_state == "voting"
        assert row.observed == 0
        assert row.archive_context_complete == 0
        assert row.date_utc == to_iso(original_date)
    texts = gateway.channel_texts()
    assert any("Contesto incompleto" in t for t in texts)
    assert len(dash_lines(texts)) == 1


async def test_reactions_outside_source_group_ignored(runtime, gateway, clock):
    await runtime.processor.handle_reaction(
        ReactionEvent(1, -1009999999999, 10, (), ("emoji:❤",))
    )
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(2, -1009999999999, 10, (("emoji:❤", 9),))
    )
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 0
    assert gateway.forwards == []


async def test_reactions_on_bot_own_messages_are_ignored(runtime, gateway, clock):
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
    bot_reply = gateway.sent_to(group)[-1]
    # Singole reaction oltre soglia: il messaggio del bot non viene archiviato.
    for i in range(5):
        await runtime.processor.handle_reaction(
            ReactionEvent(10 + i, group, bot_reply.message_id, (), ("emoji:❤",))
        )
    # Anche l'aggiornamento aggregato viene ignorato.
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(20, group, bot_reply.message_id, (("emoji:❤", 5),))
    )
    with runtime.db.read() as conn:
        assert get_message(conn, group, bot_reply.message_id) is None
        assert conn.execute("SELECT COUNT(*) AS n FROM reaction_counts").fetchone()["n"] == 0
    assert gateway.forwarded_ids() == []
    assert gateway.channel_texts() == []


async def test_reactions_on_bot_messages_ignored_after_restart(runtime, gateway, clock):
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
    bot_reply = gateway.sent_to(group)[-1]
    restarted = BotRuntime(runtime.settings, runtime.db, gateway, clock)
    for i in range(5):
        await restarted.processor.handle_reaction(
            ReactionEvent(10 + i, group, bot_reply.message_id, (), ("emoji:❤",))
        )
    with runtime.db.read() as conn:
        assert get_message(conn, group, bot_reply.message_id) is None
    assert gateway.forwarded_ids() == []
    assert gateway.channel_texts() == []


async def test_bot_own_message_cannot_be_archived(runtime, gateway, clock):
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
    bot_reply = gateway.sent_to(group)[-1]
    outcome = await runtime.archive.archive_message(group, bot_reply.message_id, "manual")
    assert outcome.status == "failed"
    assert gateway.forwarded_ids() == []
    with runtime.db.read() as conn:
        assert get_message(conn, group, bot_reply.message_id) is None


async def test_explicit_reply_counting_only(runtime, gateway, clock):
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 100, date=clock.now)
    # Risposta esplicita Telegram.
    await observe(runtime, 2, 101, date=clock.now, reply_to=100, user=502)
    # Citazione senza reply Telegram non è attribuibile.
    await observe(runtime, 3, 102, date=clock.now, user=503)
    # Messaggio inviato dal bot: escluso dal conteggio.
    await observe(runtime, 4, 103, date=clock.now, reply_to=100, is_bot=True, user=999)
    # Comando /nomina come risposta: non è una risposta conversazionale.
    await runtime.processor.handle_message(
        make_event(
            update_id=5,
            chat_id=group,
            message_id=104,
            date=clock.now,
            reply_to=100,
            user_id=504,
            command_text="/nomina",
            reply_target_date=clock.now,
            reply_target_reply_to=None,
        )
    )
    with runtime.db.read() as conn:
        assert get_message(conn, group, 100).reply_count == 1
        assert get_message(conn, group, 101).reply_to_message_id == 100
        assert get_message(conn, group, 102).reply_to_message_id is None
        assert get_message(conn, group, 103) is None  # messaggi bot non salvati
        assert get_message(conn, group, 104) is None  # comandi non salvati
    # La nomina diretta del messaggio 100 (sotto soglia) lo manda nel canale
    # insieme ai messaggi vicini osservati nello stesso intervallo (101, 102),
    # poi il voto banger decide se resta.
    assert gateway.forwarded_ids() == [100, 101, 102]
    with runtime.db.read() as conn:
        row = get_message(conn, group, 100)
        assert row.archive_state == "voting"
        assert row.archive_reason == "manual"
        assert row.reply_count == 1


async def test_reply_to_unknown_parent_creates_placeholder(runtime, clock):
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 500, date=clock.now, reply_to=400, user=501)
    with runtime.db.read() as conn:
        parent = get_message(conn, group, 400)
        child = get_message(conn, group, 500)
        assert parent is not None
        assert parent.observed == 0
        assert parent.reply_count == 1
        assert child.reply_to_message_id == 400


async def test_poll_update_updates_aggregate_counts(runtime, gateway, clock):
    sent = SentPoll(poll_id="poll-x", message_id=777)
    with runtime.db.transaction() as conn:
        insert_poll(
            conn,
            sent=sent,
            chat_id=runtime.settings.private_channel_id,
            kind="monthly",
            ref_id=1,
            question="Domanda sintetica",
            options_meta=[
                {"label": "A", "text": "A · 01/11", "chat_id": 1, "message_id": 1},
                {"label": "B", "text": "B · 02/11", "chat_id": 1, "message_id": 2},
            ],
            created_at=clock.now,
            close_at=clock.now + timedelta(hours=24),
        )
    await runtime.processor.handle_poll(
        PollEvent(1, "poll-x", (3, 2), 5, False)
    )
    with runtime.db.read() as conn:
        row = get_poll_by_poll_id(conn, "poll-x")
        assert '"voter_count": 3' in row["counts_json"]
        assert row["total_voters"] == 5
        assert row["is_closed"] == 0
    await runtime.processor.handle_poll(
        PollEvent(2, "poll-x", (3, 4), 7, True)
    )
    with runtime.db.read() as conn:
        row = get_poll_by_poll_id(conn, "poll-x")
        assert row["is_closed"] == 1
        assert row["total_voters"] == 7
    # Duplicato con stessi dati non altera.
    await runtime.processor.handle_poll(PollEvent(2, "poll-x", (0, 0), 0, False))
    with runtime.db.read() as conn:
        row = get_poll_by_poll_id(conn, "poll-x")
        assert row["total_voters"] == 7


async def test_commands_with_other_bot_username_are_ignored(runtime, gateway, clock):
    assert parse_command("/help", "MyBot") == ("help", "")
    assert parse_command("/help@MyBot", "MyBot") == ("help", "")
    assert parse_command("/help@mybot", "MyBot") == ("help", "")
    assert parse_command("/help@OtherBot", "MyBot") is None
    # Senza username del bot noto, i comandi con @ vengono ignorati.
    assert parse_command("/help@MyBot", None) is None

    group = runtime.settings.source_group_id
    runtime.processor.set_bot_username("MyBot")
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=clock.now,
            user_id=501,
            command_text="/help@OtherBot",
        )
    )
    assert gateway.sent_to(group) == []
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group,
            message_id=11,
            date=clock.now,
            user_id=501,
            command_text="/help@MyBot",
        )
    )
    assert gateway.sent_to(group)[-1].text.startswith("Comandi:\n")


async def test_admin_commands_restricted_and_no_secrets(runtime, gateway, clock):
    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=clock.now,
            user_id=501,
            command_text="/stato",
        )
    )
    assert gateway.sent_to(group)[-1].text == "Solo admin"

    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group,
            message_id=11,
            date=clock.now,
            user_id=9001,
            command_text="/stato",
        )
    )
    text = gateway.sent_to(group)[-1].text
    assert text.splitlines()[0] == "Stato"
    assert runtime.settings.telegram_bot_token not in text
    assert "Promemoria" not in text

    await runtime.processor.handle_message(
        make_event(
            update_id=3,
            chat_id=group,
            message_id=12,
            date=clock.now,
            user_id=9001,
            command_text="/votazioni",
        )
    )
    assert gateway.sent_to(group)[-1].text.splitlines()[0] == "Sondaggi"
    assert "Nessun sondaggio aperto" in gateway.sent_to(group)[-1].text

    # Comando privato da amministratore configurato.
    await runtime.processor.handle_message(
        make_event(
            update_id=4,
            chat_id=9001,
            message_id=50,
            date=clock.now,
            user_id=9001,
            command_text="/stato",
        )
    )
    assert gateway.sent_to(9001)[-1].text.splitlines()[0] == "Stato"
    # Comando privato da non amministratore: ignorato.
    await runtime.processor.handle_message(
        make_event(
            update_id=5,
            chat_id=555,
            message_id=51,
            date=clock.now,
            user_id=555,
            command_text="/stato",
        )
    )
    assert gateway.sent_to(555) == []


async def test_messages_in_other_chats_ignored(runtime, gateway, clock):
    await observe(runtime, 1, 10, date=clock.now, chat_id=-1009999999998, user=501)
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 0
