from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.models import GatewayError, ReactionEvent
from awards_bot.store import get_message, total_reactions
from awards_bot.timeutil import ensure_utc

from conftest import dash_lines, make_event, replace_settings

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


async def test_archive_block_is_delimited_by_two_separators(runtime, gateway, clock):
    base = ensure_utc(clock.now)
    await observe(runtime, 1, 70, date=base - timedelta(minutes=1))
    await observe(runtime, 2, 71, date=base)
    await observe(runtime, 3, 72, date=base + timedelta(minutes=1))
    group = runtime.settings.source_group_id
    outcome = await runtime.archive.archive_message(group, 71, "manual")
    assert outcome.status == "archived"
    assert gateway.forwarded_ids() == [70, 71, 72]
    texts = gateway.channel_texts()
    # Una linea apre il blocco (cliccabile), una lo chiude; niente intestazione.
    lines = dash_lines(texts)
    assert len(lines) == 2
    assert lines[0] == (
        "-" * 16
        + ' <a href="https://t.me/c/1111111111/71">🔗 Apri nel gruppo</a> '
        + "-" * 16
    )
    assert lines[1] == "-" * 32
    assert not any("Archivio messaggio" in t for t in texts)
    with runtime.db.read() as conn:
        import json as _json

        row = get_message(conn, group, 71)
        plan = _json.loads(row.archive_plan_json)
        assert plan.get("closing_marker_sent") is True
        # Il riferimento all'archivio punta alla linea di apertura.
        assert row.archive_header_id is not None
    # Ordine reale delle chiamate: apertura -> inoltri -> chiusura.
    tail = gateway.calls[-5:]
    assert tail == [
        ("send_message", runtime.settings.private_channel_id),
        ("forward_message", 70),
        ("forward_message", 71),
        ("forward_message", 72),
        ("send_message", runtime.settings.private_channel_id),
    ]


async def test_failed_archive_resumes_same_block_without_duplicate_opening(
    runtime, gateway, clock
):
    base = ensure_utc(clock.now)
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 95, date=base)
    gateway.fail_next("forward", 95, GatewayError("not_forwardable", retryable=False))
    outcome = await runtime.archive.archive_message(group, 95, "manual")
    assert outcome.status == "failed"
    with runtime.db.read() as conn:
        row = get_message(conn, group, 95)
        assert row.archive_state == "failed"
        assert row.archive_header_id is not None
    assert len(dash_lines(gateway.channel_texts())) == 1
    # Secondo tentativo (es. /nomina): riusa la linea di apertura già inviata.
    outcome2 = await runtime.archive.archive_message(group, 95, "manual")
    assert outcome2.status == "archived"
    assert gateway.forwarded_ids() == [95]
    texts = gateway.channel_texts()
    assert len(dash_lines(texts)) == 2
    assert len([t for t in texts if "Apri nel gruppo" in t]) == 1
    with runtime.db.read() as conn:
        row = get_message(conn, group, 95)
        assert row.archive_state == "archived"


async def test_closing_separator_failure_marks_failed_and_can_resume(
    runtime, gateway, clock
):
    base = ensure_utc(clock.now)
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 96, date=base)
    original_send = gateway.send_message
    state = {"calls": 0}

    async def flaky_send(chat_id, text, **kwargs):
        state["calls"] += 1
        if state["calls"] == 2:
            raise GatewayError("bad_request", retryable=False)
        return await original_send(chat_id, text, **kwargs)

    gateway.send_message = flaky_send
    try:
        outcome = await runtime.archive.archive_message(group, 96, "manual")
    finally:
        gateway.send_message = original_send
    assert outcome.status == "failed"
    with runtime.db.read() as conn:
        row = get_message(conn, group, 96)
        assert row.archive_state == "failed"
        assert row.archive_error_code == "bad_request"
        assert 96 in row.posts
    assert len(dash_lines(gateway.channel_texts())) == 1  # manca la chiusura
    outcome2 = await runtime.archive.archive_message(group, 96, "manual")
    assert outcome2.status == "archived"
    assert gateway.forwarded_ids() == [96]  # non reinoltra il candidato
    assert len(dash_lines(gateway.channel_texts())) == 2


async def test_failure_logs_do_not_include_message_id(runtime, gateway, clock, caplog):
    caplog.set_level(logging.WARNING)
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 987654321, date=ensure_utc(clock.now))
    gateway.fail_next(
        "forward", 987654321, GatewayError("not_forwardable", retryable=False)
    )
    outcome = await runtime.archive.archive_message(group, 987654321, "manual")
    assert outcome.status == "failed"
    assert "987654321" not in caplog.text
    assert "not_forwardable" in caplog.text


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
    separators_before = len(dash_lines(gateway.channel_texts()))
    assert separators_before == 1  # solo linea di apertura; inoltro contesto successivo
    assert gateway.forwarded_ids() == [80]
    outcomes = await runtime.archive.archive_pending()
    assert len(outcomes) == 1 and outcomes[0].status == "archived"
    assert len(dash_lines(gateway.channel_texts())) == 2  # aggiunta linea di chiusura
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
    texts = gateway.channel_texts()
    assert any("Contesto incompleto" in t for t in texts)
    assert len(dash_lines(texts)) == 2
    assert any("Apri nel gruppo" in t and "https://t.me/c/1111111111/100/900" in t for t in texts)
    assert not any("Archivio messaggio" in t for t in texts)


async def test_nomination_retryable_leaves_no_hanging_notice(runtime, gateway, clock):
    base = ensure_utc(clock.now)
    group = runtime.settings.source_group_id
    await observe(runtime, 1, 90, date=base)
    await observe(runtime, 2, 91, date=base)
    # Primo: errore temporaneo -> nessun messaggio provvisorio in chat.
    gateway.fail_next("forward", 90, GatewayError("network", retryable=True))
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
    assert gateway.sent_to(group) == []
    with runtime.db.read() as conn:
        assert get_message(conn, group, 90).archive_state == "pending"
    await runtime.archive.archive_pending()
    with runtime.db.read() as conn:
        assert get_message(conn, group, 90).archive_state == "archived"
    assert not any("in corso" in m.text for m in gateway.sent_to(group))

    # Secondo: errore definitivo -> un solo messaggio finale di errore.
    gateway.fail_next("forward", 91, GatewayError("not_forwardable", retryable=False))
    await runtime.processor.handle_message(
        make_event(
            update_id=4,
            chat_id=group,
            message_id=93,
            date=base,
            user_id=501,
            command_text="/nomina",
            reply_to=91,
            reply_target_date=base,
        )
    )
    replies = gateway.sent_to(group)
    assert len(replies) == 1
    assert "Non è stato possibile archiviare" in replies[0].text
    assert "in corso" not in replies[0].text


async def test_startup_archives_message_already_at_configured_threshold(
    runtime, db, gateway, clock
):
    base = ensure_utc(clock.now)
    await observe(runtime, 1, 85, date=base)
    group = runtime.settings.source_group_id
    for i in range(4):
        await runtime.processor.handle_reaction(
            ReactionEvent(10 + i, group, 85, (), ("emoji:👍",))
        )
    with db.read() as conn:
        assert get_message(conn, group, 85).archive_state == "none"
        assert total_reactions(conn, group, 85) == 4
    # Riavvio con soglia abbassata a 4: il messaggio già a 4 reaction parte.
    custom = replace_settings(runtime.settings, auto_forward_reactions=4)
    restarted = BotRuntime(custom, db, gateway, clock)
    await restarted.recover_startup()
    with db.read() as conn:
        row = get_message(conn, group, 85)
        assert row.archive_state == "archived"
        assert row.archive_reason == "auto"
    assert gateway.forwarded_ids() == [85]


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
