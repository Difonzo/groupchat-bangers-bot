from __future__ import annotations

from datetime import datetime, timedelta, timezone

from awards_bot.models import GatewayError, ReactionEvent
from awards_bot.store import get_message, total_reactions
from awards_bot.timeutil import ensure_utc

from conftest import make_event, replace_settings

UTC = timezone.utc


async def observe(runtime, update_id, message_id, *, date, topic=None, reply_to=None, user=501):
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id,
            chat_id=runtime.settings.source_group_id,
            message_id=message_id,
            date=date,
            topic_id=topic,
            reply_to=reply_to,
            user_id=user,
        )
    )


async def test_context_temporal_window_topic_and_order(runtime, gateway, clock):
    base = ensure_utc(clock.now).replace(hour=12, minute=0, second=0, microsecond=0)
    # Stesso topic 100.
    await observe(runtime, 1, 11, date=base - timedelta(minutes=4), topic=100)
    await observe(runtime, 2, 12, date=base - timedelta(minutes=3), topic=100)
    await observe(runtime, 3, 13, date=base - timedelta(minutes=2), topic=100)
    await observe(runtime, 4, 14, date=base - timedelta(minutes=1), topic=100)
    await observe(runtime, 5, 20, date=base, topic=100)  # candidato
    await observe(runtime, 6, 21, date=base + timedelta(minutes=1), topic=100)
    await observe(runtime, 7, 22, date=base + timedelta(minutes=2), topic=100)
    await observe(runtime, 8, 23, date=base + timedelta(minutes=3), topic=100)
    # Fuori finestra (6 minuti) e altro topic.
    await observe(runtime, 9, 10, date=base - timedelta(minutes=6), topic=100)
    await observe(runtime, 10, 24, date=base + timedelta(minutes=6), topic=100)
    await observe(runtime, 11, 30, date=base, topic=200)
    group = runtime.settings.source_group_id
    outcome = await runtime.archive.archive_message(group, 20, "manual")
    assert outcome.status == "archived"
    assert outcome.complete is True
    # prima 3 (12,13,14) + candidato + dopo 3 (21,22,23), in ordine cronologico.
    assert gateway.forwarded_ids() == [12, 13, 14, 20, 21, 22, 23]
    with runtime.db.read() as conn:
        row = get_message(conn, group, 20)
        assert row.archive_context_complete == 1
        assert row.posts[20] == row.archive_candidate_id


async def test_context_reply_chain_dedup_and_max_depth(runtime, db, gateway, clock):
    custom = replace_settings(
        runtime.settings, max_reply_chain_depth=2, context_messages_before=2, context_messages_after=2
    )
    from awards_bot.app_core import BotRuntime

    rt = BotRuntime(custom, db, gateway, clock)
    base = ensure_utc(clock.now).replace(hour=12, minute=0, second=0, microsecond=0)
    # Catena: 5 <- 34 <- 35 <- 36(candidato)
    await observe(rt, 1, 5, date=base - timedelta(minutes=30))
    await observe(rt, 2, 34, date=base - timedelta(minutes=2), reply_to=5)
    await observe(rt, 3, 35, date=base - timedelta(minutes=1), reply_to=34)
    await observe(rt, 4, 36, date=base, reply_to=35)  # candidato
    await observe(rt, 5, 37, date=base + timedelta(minutes=1))
    group = custom.source_group_id
    outcome = await rt.archive.archive_message(group, 36, "manual")
    assert outcome.status == "archived"
    # Max 2 livelli: include 35 e 34 (che è anche vicino temporale), non 5; duplicati rimossi.
    assert gateway.forwarded_ids() == [34, 35, 36, 37]
    assert outcome.complete is False
    texts = gateway.channel_texts()
    assert any("Contesto incompleto" in t for t in texts)


async def test_context_does_not_cross_topics_in_reply_chain(runtime, gateway, clock):
    base = ensure_utc(clock.now)
    await observe(runtime, 1, 60, date=base - timedelta(minutes=1), topic=100)
    await observe(runtime, 2, 61, date=base, topic=200, reply_to=60)
    group = runtime.settings.source_group_id
    outcome = await runtime.archive.archive_message(group, 61, "manual")
    assert outcome.status == "archived"
    assert gateway.forwarded_ids() == [61]
    assert outcome.complete is False
    assert any("Contesto incompleto" in t for t in gateway.channel_texts())


async def test_telegram_forward_error_for_context_continues_marked_incomplete(
    runtime, gateway, clock
):
    base = ensure_utc(clock.now)
    await observe(runtime, 1, 70, date=base - timedelta(minutes=1))
    await observe(runtime, 2, 71, date=base)
    await observe(runtime, 3, 72, date=base + timedelta(minutes=1))
    group = runtime.settings.source_group_id
    gateway.fail_next("forward", 70, GatewayError("not_forwardable", retryable=False))
    outcome = await runtime.archive.archive_message(group, 71, "manual")
    assert outcome.status == "archived"
    assert outcome.complete is False
    assert gateway.forwarded_ids() == [71, 72]
    texts = gateway.channel_texts()
    assert any("Contesto incompleto" in t for t in texts)
    with runtime.db.read() as conn:
        row = get_message(conn, group, 71)
        assert row.archive_context_complete == 0
        assert 70 not in row.posts


async def test_archive_retryable_failure_resumes_without_duplicate_header(
    runtime, gateway, clock
):
    base = ensure_utc(clock.now)
    await observe(runtime, 1, 80, date=base - timedelta(minutes=1))
    await observe(runtime, 2, 81, date=base)
    group = runtime.settings.source_group_id
    gateway.fail_next("forward", 81, GatewayError("network", retryable=True))
    outcome = await runtime.archive.archive_message(group, 81, "auto")
    assert outcome.status == "pending"
    with runtime.db.read() as conn:
        row = get_message(conn, group, 81)
        assert row.archive_state == "pending"
        assert row.archive_header_id is not None
    headers_before = len([t for t in gateway.channel_texts() if "Archivio messaggio" in t])
    assert headers_before == 1
    assert gateway.forwarded_ids() == [80]
    outcomes = await runtime.archive.archive_pending()
    assert len(outcomes) == 1 and outcomes[0].status == "archived"
    headers_after = len([t for t in gateway.channel_texts() if "Archivio messaggio" in t])
    assert headers_after == 1
    assert gateway.forwarded_ids() == [80, 81]


async def test_nomination_manual_below_threshold_and_already_archived(
    runtime, gateway, clock
):
    base = ensure_utc(clock.now)
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 90, date=base)
    # /nomina risponde al messaggio 90 (osservato, sotto soglia).
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group,
            message_id=91,
            date=base,
            topic_id=None,
            user_id=501,
            command_text="/nomina",
            reply_to=90,
            reply_target_date=base,
        )
    )
    assert gateway.forwarded_ids() == [90]
    assert "archiviato" in gateway.sent_to(group)[-1].text.lower()
    with runtime.db.read() as conn:
        row = get_message(conn, group, 90)
        assert row.archive_state == "archived"
        assert row.archive_reason == "manual"
        assert total_reactions(conn, group, 90) == 0
    # Seconda nomina: già archiviato, nessun nuovo inoltro.
    await runtime.processor.handle_message(
        make_event(
            update_id=3,
            chat_id=group,
            message_id=92,
            date=base,
            user_id=501,
            command_text="/nomina",
            reply_to=90,
            reply_target_date=base,
        )
    )
    assert "già archiviato" in gateway.sent_to(group)[-1].text.lower()
    assert gateway.forwarded_ids() == [90]


async def test_nomination_prestart_message_partial_context(runtime, gateway, clock):
    base = ensure_utc(clock.now)
    group = runtime.settings.source_group_id
    old_date = base - timedelta(days=10)
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=95,
            date=base,
            user_id=501,
            command_text="/nomina",
            reply_to=900,
            reply_target_date=old_date,
            reply_target_topic=100,
            reply_target_reply_to=800,  # padre non osservato
        )
    )
    assert gateway.forwarded_ids() == [900]
    text = gateway.sent_to(group)[-1].text
    assert "archiviato" in text.lower()
    assert "parziale" in text.lower()
    with runtime.db.read() as conn:
        row = get_message(conn, group, 900)
        assert row.observed == 0
        assert row.date_utc == old_date.isoformat(timespec="seconds")
        assert row.archive_context_complete == 0
        assert row.archive_reason == "manual"
    header = [t for t in gateway.channel_texts() if "Archivio messaggio" in t][0]
    assert "Data: 05/11/2026" in header


async def test_nomination_command_without_reply(runtime, gateway, clock):
    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group,
            message_id=10,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/nomina",
        )
    )
    assert "Rispondi al messaggio" in gateway.sent_to(group)[-1].text
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"] == 0
