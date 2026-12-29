from __future__ import annotations

import json
from datetime import timedelta, timezone

from awards_bot.models import GatewayError, PollEvent, ReactionCountEvent
from awards_bot.polls import get_poll_by_poll_id
from awards_bot.ranking import load_month_candidates
from awards_bot.store import get_message

from conftest import dash_lines, make_event

UTC = timezone.utc
GROUP = -1001111111111
CHANNEL = -1002222222222


async def observe(runtime, update_id, message_id, *, date, user=501):
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id,
            chat_id=runtime.settings.source_group_id,
            message_id=message_id,
            date=date,
            user_id=user,
        )
    )


async def trigger_auto_candidate(runtime, gateway, *, message_id=10, date=None, update_id=100):
    group = runtime.settings.source_group_id
    await observe(runtime, update_id, message_id, date=date or runtime.clock())
    await runtime.processor.handle_reaction_count(
        ReactionCountEvent(
            update_id + 1,
            group,
            message_id,
            (("emoji:❤", runtime.settings.auto_forward_reactions),),
        )
    )
    assert gateway.forwarded_ids() == [message_id]
    with runtime.db.read() as conn:
        assert get_message(conn, group, message_id).archive_state == "voting"


async def test_auto_candidate_creates_anonymous_banger_poll(runtime, gateway, clock):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)

    assert len(gateway.poll_posts) == 1
    chat_id, poll_message_id, poll_id, question = gateway.poll_posts[0]
    assert chat_id == CHANNEL
    assert question == "È un banger?"
    poll = gateway.polls[poll_id]
    assert poll.options == ["Sì", "No"]
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "poll_open"
        assert vote["poll_message_id"] == poll_message_id
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["kind"] == "banger"
        assert poll_row["ref_id"] == vote["id"]
        assert poll_row["close_at_utc"] == (
            clock.now + timedelta(hours=runtime.settings.banger_vote_hours)
        ).isoformat()


async def test_banger_vote_approved_keeps_block_and_deletes_poll(runtime, gateway, clock):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_message_id = gateway.poll_posts[0][1]
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [4, 1])

    later = clock.now + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)

    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "approved"
        assert vote["finalized_at_utc"] is not None
        message = get_message(conn, GROUP, 10)
        assert message.archive_state == "archived"
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["status"] == "closed"
        assert poll_row["total_voters"] == 5
        candidates = load_month_candidates(
            conn,
            GROUP,
            "2026-11-01T00:00:00+00:00",
            "2026-12-01T00:00:00+00:00",
        )
        assert [c.message_id for c in candidates] == [10]
    assert gateway.deleted == [(CHANNEL, poll_message_id)]
    assert len(dash_lines(gateway.channel_texts())) == 1
    assert gateway.poll_posts == []
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["poll_message_id"] is None


async def test_banger_confirmed_early_at_five_yes_and_poll_deleted(
    runtime, gateway, clock
):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_message_id = gateway.poll_posts[0][1]
    poll_id = gateway.poll_posts[0][2]

    # Con 4 Sì il voto resta aperto.
    gateway.set_poll_counts(poll_id, [4, 0])
    await runtime.processor.handle_poll(
        PollEvent(50, poll_id, (4, 0), 4, False)
    )
    with runtime.db.read() as conn:
        assert conn.execute("SELECT status FROM banger_votes").fetchone()[0] == "poll_open"
        assert get_message(conn, GROUP, 10).archive_state == "voting"
    assert len(gateway.poll_posts) == 1

    # Al quinto Sì viene confermato subito, senza aspettare la scadenza.
    gateway.set_poll_counts(poll_id, [5, 0])
    await runtime.processor.handle_poll(
        PollEvent(51, poll_id, (5, 0), 5, False)
    )
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "approved"
        assert vote["poll_message_id"] is None
        assert get_message(conn, GROUP, 10).archive_state == "archived"
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["status"] == "closed"
    assert gateway.polls[poll_id].stop_calls == 1
    assert gateway.deleted == [(CHANNEL, poll_message_id)]
    assert gateway.poll_posts == []
    assert len(dash_lines(gateway.channel_texts())) == 1

    # Un tick successivo non duplica né elimina altro.
    await runtime.banger_votes.tick(clock.now + timedelta(minutes=5))
    assert gateway.deleted == [(CHANNEL, poll_message_id)]
    assert len(dash_lines(gateway.channel_texts())) == 1


async def test_banger_rejected_early_at_five_no_and_block_deleted(
    runtime, gateway, clock
):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_message_id = gateway.poll_posts[0][1]
    poll_id = gateway.poll_posts[0][2]

    # Con 4 No il voto resta aperto.
    gateway.set_poll_counts(poll_id, [0, 4])
    await runtime.processor.handle_poll(
        PollEvent(60, poll_id, (0, 4), 4, False)
    )
    with runtime.db.read() as conn:
        assert conn.execute("SELECT status FROM banger_votes").fetchone()[0] == "poll_open"
        assert get_message(conn, GROUP, 10).archive_state == "voting"
    assert len(gateway.poll_posts) == 1

    # Al quinto No viene respinto subito e il blocco viene eliminato.
    gateway.set_poll_counts(poll_id, [0, 5])
    await runtime.processor.handle_poll(
        PollEvent(61, poll_id, (0, 5), 5, False)
    )
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "rejected"
        assert get_message(conn, GROUP, 10).archive_state == "rejected"
        assert get_poll_by_poll_id(conn, poll_id)["status"] == "closed"
    assert gateway.polls[poll_id].stop_calls == 1
    assert (CHANNEL, poll_message_id) in gateway.deleted
    assert gateway.poll_posts == []
    assert gateway.channel_texts() == []


async def test_banger_deleted_poll_fails_once_without_loop(runtime, gateway, clock):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_id = gateway.poll_posts[0][2]
    # Simula un sondaggio eliminato a mano: stop_poll risponde bad_request.
    gateway.fail_next(
        "stop_poll", poll_id, GatewayError("bad_request", retryable=False)
    )
    later = clock.now + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "failed"
        assert vote["error_code"] == "bad_request"
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["status"] == "error"
    notices = [
        m.text for m in gateway.sent_to(9001) if "chiusura non riuscita" in m.text
    ]
    assert len(notices) == 1

    await runtime.banger_votes.tick(later + timedelta(minutes=5))
    await runtime.banger_votes.tick(later + timedelta(minutes=10))
    notices_after = [
        m.text for m in gateway.sent_to(9001) if "chiusura non riuscita" in m.text
    ]
    assert len(notices_after) == 1


async def test_banger_vote_rejected_deletes_whole_block_and_note(runtime, gateway, clock):
    base = clock.now
    await observe(runtime, 1, 9, date=base - timedelta(minutes=1))
    gateway.fail_next("forward", 9, GatewayError("not_forwardable", retryable=False))
    await trigger_auto_candidate(runtime, gateway, message_id=10, date=base, update_id=10)
    await runtime.banger_votes.tick(base)

    with runtime.db.read() as conn:
        message = get_message(conn, GROUP, 10)
        plan = json.loads(message.archive_plan_json)
        assert message.archive_context_complete == 0
        assert plan["note_channel_message_id"] is not None
        header_id = message.archive_header_id
        post_ids = list(message.posts.values())
        note_id = plan["note_channel_message_id"]
    poll_message_id = gateway.poll_posts[0][1]
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [1, 4])

    later = base + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)

    expected = {header_id, *post_ids, note_id, poll_message_id}
    assert {msg_id for chat_id, msg_id in gateway.deleted if chat_id == CHANNEL} == expected
    assert gateway.poll_posts == []
    assert gateway.channel_texts() == []
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "rejected"
        assert vote["finalized_at_utc"] is not None
        message = get_message(conn, GROUP, 10)
        assert message.archive_state == "rejected"
        assert get_poll_by_poll_id(conn, poll_id)["status"] == "closed"


async def test_banger_vote_tie_rejects(runtime, gateway, clock):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [2, 2])

    later = clock.now + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)

    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "rejected"
        assert get_message(conn, GROUP, 10).archive_state == "rejected"


async def test_banger_rejection_retries_deletion_after_network_error(
    runtime, gateway, clock
):
    await trigger_auto_candidate(runtime, gateway)
    await runtime.banger_votes.tick(clock.now)
    poll_message_id = gateway.poll_posts[0][1]
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [0, 3])
    gateway.fail_next("delete", poll_message_id, GatewayError("network", retryable=True))

    later = clock.now + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)
    assert gateway.deleted == []
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "rejecting"
        assert get_message(conn, GROUP, 10).archive_state == "voting"

    await runtime.banger_votes.tick(later + timedelta(minutes=1))
    with runtime.db.read() as conn:
        vote = conn.execute("SELECT * FROM banger_votes").fetchone()
        assert vote["status"] == "rejected"
        assert get_message(conn, GROUP, 10).archive_state == "rejected"
    assert len(gateway.deleted) == 3  # apertura + candidato + poll
    assert gateway.poll_posts == []


async def test_manual_nomination_goes_through_banger_vote(runtime, gateway, clock):
    base = clock.now
    await observe(runtime, 1, 20, date=base)
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=GROUP,
            message_id=21,
            date=base,
            user_id=501,
            command_text="/nomina",
            reply_to=20,
            reply_target_date=base,
        )
    )
    assert gateway.forwarded_ids() == [20]
    assert gateway.sent_to(GROUP)[-1].text == "Banger totale, inoltrato nel canale"
    with runtime.db.read() as conn:
        row = get_message(conn, GROUP, 20)
        assert row.archive_state == "voting"
        assert row.archive_reason == "manual"

    await runtime.banger_votes.tick(base)
    assert len(gateway.poll_posts) == 1
    assert gateway.poll_posts[0][3] == "È un banger?"
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [0, 2])
    later = base + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)
    with runtime.db.read() as conn:
        assert get_message(conn, GROUP, 20).archive_state == "rejected"
    assert gateway.channel_texts() == []

    await runtime.processor.handle_message(
        make_event(
            update_id=3,
            chat_id=GROUP,
            message_id=22,
            date=later,
            user_id=501,
            command_text="/nomina",
            reply_to=20,
            reply_target_date=base,
        )
    )
    assert gateway.sent_to(GROUP)[-1].text == "Già bocciato"
    assert gateway.forwarded_ids() == [20]


async def test_voting_and_rejected_messages_are_not_monthly_candidates(runtime, gateway, clock):
    await trigger_auto_candidate(runtime, gateway)
    with runtime.db.read() as conn:
        assert (
            load_month_candidates(
                conn,
                GROUP,
                "2026-11-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
            )
            == []
        )

    await runtime.banger_votes.tick(clock.now)
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [0, 1])
    later = clock.now + timedelta(hours=25)
    clock.now = later
    await runtime.banger_votes.tick(later)
    with runtime.db.read() as conn:
        assert (
            load_month_candidates(
                conn,
                GROUP,
                "2026-11-01T00:00:00+00:00",
                "2026-12-01T00:00:00+00:00",
            )
            == []
        )
