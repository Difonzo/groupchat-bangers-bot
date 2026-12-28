from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.models import GatewayError
from awards_bot.polls import get_poll_by_poll_id
from awards_bot.timeutil import from_iso

from conftest import make_event

UTC = timezone.utc
GROUP = -1001111111111
CHANNEL = -1002222222222


def seed_archived(
    db,
    message_id: int,
    date_iso: str,
    *,
    reactions: int = 3,
    replies: int = 1,
    header_id: int | None = None,
):
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO messages
                (chat_id, message_id, date_utc, reply_count, observed, first_seen_at,
                 archive_state, archive_reason, archive_header_id, archived_at)
            VALUES (?, ?, ?, ?, 1, ?, 'archived', 'auto', ?, ?)
            """,
            (
                GROUP,
                message_id,
                date_iso,
                replies,
                date_iso,
                header_id if header_id is not None else 5000 + message_id,
                date_iso,
            ),
        )
        if reactions:
            conn.execute(
                "INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count) VALUES (?, ?, 'emoji:❤', ?)",
                (GROUP, message_id, reactions),
            )


async def admin_command(runtime, gateway, clock, update_id, text, user_id=9001):
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id,
            chat_id=runtime.settings.source_group_id,
            message_id=800 + update_id,
            date=clock.now,
            user_id=user_id,
            command_text=text,
        )
    )
    return gateway.sent_to(runtime.settings.source_group_id)[-1].text


async def test_sondaggio_default_takes_latest_archived_and_creates_poll(
    runtime, gateway, clock
):
    for idx, day in enumerate(range(10, 15), start=1):
        seed_archived(
            runtime.db,
            100 + idx,
            f"2026-11-{day:02d}T12:00:00+00:00",
            reactions=day - 7,
            replies=idx,
        )
    now = clock.now  # 2026-11-15 12:00 UTC = 13:00 Europe/Rome
    # Non amministratore: rifiutato, nessun sondaggio.
    text = await admin_command(runtime, gateway, clock, 1, "/sondaggio", user_id=501)
    assert "riservato" in text
    assert gateway.poll_posts == []

    text = await admin_command(runtime, gateway, clock, 2, "/sondaggio")
    assert "Sondaggio manuale #1 avviato" in text
    assert "5 candidati" in text
    assert "16/11/2026 13:00" in text
    assert len(gateway.poll_posts) == 1
    poll_payload = gateway.poll_posts[0]
    assert poll_payload[0] == CHANNEL
    poll = gateway.polls[poll_payload[2]]
    assert poll.question.startswith("Sondaggio manuale — 15/11/2026 13:00")
    # Ultimi archiviati: 105 (14/11), 104, 103, 102, 101.
    assert poll.options == [
        "A · 14/11",
        "B · 13/11",
        "C · 12/11",
        "D · 11/11",
        "E · 10/11",
    ]
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "poll_open"
        assert manual["error_code"] is None
        options = json.loads(manual["options_json"])
        assert [o["message_id"] for o in options] == [105, 104, 103, 102, 101]
        assert options[0]["label"] == "A" and options[0]["reaction_total"] == 7
        poll_row = get_poll_by_poll_id(conn, manual["poll_id"])
        assert poll_row["kind"] == "manual"
        assert poll_row["ref_id"] == 1
        assert from_iso(poll_row["close_at_utc"]) == now + timedelta(hours=24)
    listing = [t for t in gateway.channel_texts() if "Sondaggio manuale" in t]
    assert len(listing) == 1
    assert "Sondaggio manuale — 15/11/2026 13:00" in listing[0]
    assert "https://t.me/c/2222222222/5105" in listing[0]
    assert "Candidati: 5" in listing[0]
    assert "durata 24h" in listing[0]

    # Tick successivo: non duplica.
    await runtime.manual_polls.tick(now + timedelta(minutes=1))
    assert len(gateway.poll_posts) == 1

    # /votazioni elenca il sondaggio manuale.
    vot_text = await admin_command(runtime, gateway, clock, 3, "/votazioni")
    assert "Sondaggio manuale" in vot_text
    assert "A=0" in vot_text


async def test_sondaggio_count_and_custom_duration(runtime, gateway, clock):
    seed_archived(runtime.db, 201, "2026-11-10T12:00:00+00:00")
    seed_archived(runtime.db, 202, "2026-11-11T12:00:00+00:00")
    seed_archived(runtime.db, 203, "2026-11-12T12:00:00+00:00")
    now = clock.now
    text = await admin_command(runtime, gateway, clock, 1, "/sondaggio 2 2h30m")
    assert "Sondaggio manuale #1 avviato" in text
    assert "2 candidati" in text
    assert len(gateway.poll_posts) == 1
    poll = gateway.polls[gateway.poll_posts[0][2]]
    assert poll.options == ["A · 12/11", "B · 11/11"]
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        poll_row = get_poll_by_poll_id(conn, manual["poll_id"])
        assert from_iso(poll_row["close_at_utc"]) == now + timedelta(hours=2, minutes=30)


async def test_sondaggio_validation_and_insufficient_archived(runtime, gateway, clock):
    # Nessun messaggio archiviato.
    text = await admin_command(runtime, gateway, clock, 1, "/sondaggio")
    assert "almeno 2 messaggi archiviati" in text
    assert gateway.poll_posts == []
    for idx in range(2):
        seed_archived(runtime.db, 300 + idx, f"2026-11-1{idx}T12:00:00+00:00")
    for idx, bad in enumerate(
        ["/sondaggio 1", "/sondaggio 11", "/sondaggio 2 abc", "/sondaggio 2 24h extra"],
        start=2,
    ):
        text = await admin_command(runtime, gateway, clock, 10 + idx, bad)
        assert "Uso:" in text or "non valido" in text or "Durata" in text
    assert gateway.poll_posts == []


async def test_sondaggio_close_saves_result_and_announces_winner_after_restart(
    runtime, gateway, clock
):
    seed_archived(runtime.db, 401, "2026-11-10T12:00:00+00:00", reactions=1)
    seed_archived(runtime.db, 402, "2026-11-11T12:00:00+00:00", reactions=2)
    seed_archived(runtime.db, 403, "2026-11-12T12:00:00+00:00", reactions=3)
    await admin_command(runtime, gateway, clock, 1, "/sondaggio 3 24h")
    poll_id = gateway.poll_posts[0][2]
    # Opzioni: A=403, B=402, C=401. Vince B con 4 voti.
    gateway.set_poll_counts(poll_id, [1, 4, 2])
    later = clock.now + timedelta(hours=25)
    clock.now = later
    restarted = BotRuntime(runtime.settings, runtime.db, gateway, clock)
    await restarted.manual_polls.tick(later)
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "resolved"
        assert manual["winner_label"] == "B"
        assert manual["winner_message_id"] == 402
        assert manual["winner_chat_id"] == GROUP
        results = json.loads(manual["results_json"])
        assert [r["label"] for r in results] == ["B", "C", "A"]
        assert results[0]["voter_count"] == 4
        assert manual["finalized_at_utc"] is not None
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["status"] == "closed"
        assert poll_row["total_voters"] == 7
    announcements = [t for t in gateway.channel_texts() if "Vince" in t]
    assert len(announcements) == 1
    assert "Sondaggio manuale" in announcements[0]
    assert "4 voti" in announcements[0]
    assert "https://t.me/c/2222222222/5402" in announcements[0]

    await restarted.manual_polls.tick(later + timedelta(hours=1))
    assert len([t for t in gateway.channel_texts() if "Vince" in t]) == 1
    assert gateway.polls[poll_id].stop_calls == 1


async def test_sondaggio_tiebreak_then_unique_winner(runtime, gateway, clock):
    seed_archived(runtime.db, 501, "2026-11-10T12:00:00+00:00")
    seed_archived(runtime.db, 502, "2026-11-11T12:00:00+00:00")
    await admin_command(runtime, gateway, clock, 1, "/sondaggio 2 24h")
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [2, 2])
    t1 = clock.now + timedelta(hours=25)
    clock.now = t1
    await runtime.manual_polls.tick(t1)
    assert len(gateway.poll_posts) == 2
    tiebreak_id = gateway.poll_posts[1][2]
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "tiebreak_open"
        tb = get_poll_by_poll_id(conn, tiebreak_id)
        assert tb["kind"] == "manual_tiebreak"
        assert from_iso(tb["close_at_utc"]) == t1 + timedelta(hours=12)
        assert tb["question"].startswith("Spareggio — Sondaggio manuale")
    gateway.set_poll_counts(tiebreak_id, [4, 1])
    t2 = t1 + timedelta(hours=13)
    clock.now = t2
    await runtime.manual_polls.tick(t2)
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "resolved"
        assert manual["winner_label"] == "A"
        assert manual["winner_message_id"] == 502
        results = json.loads(manual["results_json"])
        assert results[0]["label"] == "A" and results[0]["voter_count"] == 4
        assert results[1]["label"] == "B" and results[1]["voter_count"] == 1
    assert len(gateway.poll_posts) == 2
    assert len([t for t in gateway.channel_texts() if "Vince" in t]) == 1


async def test_sondaggio_persistent_tie_resolved_by_admin(runtime, gateway, clock):
    seed_archived(runtime.db, 601, "2026-11-10T12:00:00+00:00")
    seed_archived(runtime.db, 602, "2026-11-11T12:00:00+00:00")
    await admin_command(runtime, gateway, clock, 1, "/sondaggio 2 24h")
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [3, 3])
    t1 = clock.now + timedelta(hours=25)
    clock.now = t1
    await runtime.manual_polls.tick(t1)
    tiebreak_id = gateway.poll_posts[1][2]
    gateway.set_poll_counts(tiebreak_id, [2, 2])
    t2 = t1 + timedelta(hours=13)
    clock.now = t2
    await runtime.manual_polls.tick(t2)
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "awaiting_admin"
        assert manual["error_code"] == "tiebreak_tie"
    admin_msgs = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("/risolvi sondaggio 1" in m.text for m in admin_msgs)

    list_text = await admin_command(runtime, gateway, clock, 2, "/risolvi")
    assert "Sondaggio manuale #1" in list_text
    assert "/risolvi sondaggio 1" in list_text
    invalid = await admin_command(runtime, gateway, clock, 3, "/risolvi sondaggio 1 Z")
    assert "Etichetta non valida" in invalid and "A, B" in invalid
    non_admin = await admin_command(
        runtime, gateway, clock, 4, "/risolvi sondaggio 1 B", user_id=501
    )
    assert "riservato" in non_admin

    reply = await admin_command(runtime, gateway, clock, 5, "/risolvi sondaggio 1 b")
    assert "Parità del sondaggio manuale #1 risolta: vince B" in reply
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "resolved"
        assert manual["winner_label"] == "B"
        assert manual["winner_message_id"] == 601  # A=602 (più recente), B=601
        results = json.loads(manual["results_json"])
        assert results[0]["label"] == "B"
    assert len(gateway.poll_posts) == 2
    assert len([t for t in gateway.channel_texts() if "Vince" in t]) == 1
    again = await admin_command(runtime, gateway, clock, 6, "/risolvi sondaggio 1 A")
    assert "non è in attesa" in again
    with runtime.db.read() as conn:
        assert conn.execute("SELECT winner_message_id FROM manual_polls WHERE id = 1").fetchone()["winner_message_id"] == 601


async def test_sondaggio_stuck_creation_goes_to_awaiting_admin(
    runtime, gateway, clock
):
    seed_archived(runtime.db, 801, "2026-11-10T12:00:00+00:00")
    seed_archived(runtime.db, 802, "2026-11-11T12:00:00+00:00")
    await admin_command(runtime, gateway, clock, 1, "/sondaggio")
    with runtime.db.transaction() as conn:
        conn.execute(
            """
            UPDATE manual_polls
            SET status = 'creating_poll', poll_id = NULL, poll_message_id = NULL
            WHERE id = 1
            """
        )
    await runtime.manual_polls.tick(clock.now + timedelta(seconds=5))
    with runtime.db.read() as conn:
        row = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert row["status"] == "awaiting_admin"
        assert row["error_code"] == "poll_creation_interrupted"
    admin_msgs = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("creazione interrotta" in m.text.lower() for m in admin_msgs)
    assert len(gateway.poll_posts) == 1  # nessun nuovo sondaggio


async def test_sondaggio_retryable_poll_failure_retries_without_duplicate_listing(
    runtime, gateway, clock
):
    seed_archived(runtime.db, 701, "2026-11-10T12:00:00+00:00")
    seed_archived(runtime.db, 702, "2026-11-11T12:00:00+00:00")
    gateway.fail_next("send_poll", CHANNEL, GatewayError("network", retryable=True))
    text = await admin_command(runtime, gateway, clock, 1, "/sondaggio")
    assert "in preparazione" in text
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "publishing"
        assert manual["listing_channel_message_id"] is not None
        assert manual["poll_id"] is None
    listing_count = len([t for t in gateway.channel_texts() if "Sondaggio manuale" in t])
    assert listing_count == 1
    await runtime.manual_polls.tick(clock.now + timedelta(seconds=5))
    with runtime.db.read() as conn:
        manual = conn.execute("SELECT * FROM manual_polls WHERE id = 1").fetchone()
        assert manual["status"] == "poll_open"
        assert manual["poll_id"] is not None
    assert len(gateway.poll_posts) == 1
    assert len([t for t in gateway.channel_texts() if "Sondaggio manuale" in t]) == 1
