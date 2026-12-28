from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.models import GatewayError, PollEvent
from awards_bot.polls import get_poll_by_poll_id
from awards_bot.timeutil import from_iso, to_iso

from conftest import make_event

UTC = timezone.utc
GROUP = -1001111111111
CHANNEL = -1002222222222


def seed_message(
    db,
    *,
    chat_id=GROUP,
    message_id: int,
    date_iso: str,
    reactions: int = 0,
    replies: int = 0,
    archived: bool = False,
    reason: str | None = None,
    header_id: int | None = None,
    observed: int = 1,
):
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO messages
                (chat_id, message_id, date_utc, topic_id, reply_to_message_id,
                 reply_count, observed, first_seen_at, archive_state, archive_reason,
                 archive_header_id, archived_at)
            VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                message_id,
                date_iso,
                replies,
                observed,
                date_iso,
                "archived" if archived else "none",
                reason,
                header_id,
                date_iso if archived else None,
            ),
        )
        if reactions > 0:
            conn.execute(
                "INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count) VALUES (?, ?, 'emoji:❤', ?)",
                (chat_id, message_id, reactions),
            )


async def test_monthly_tick_builds_ranking_archives_fallback_and_creates_poll(
    runtime, gateway, clock
):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)  # 1 dicembre 00:05 Europe/Rome
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, replies=2, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, replies=1, archived=True, reason="auto", header_id=501)
    seed_message(runtime.db, message_id=3, date_iso="2026-11-11T12:00:00+00:00", reactions=4)
    seed_message(runtime.db, message_id=4, date_iso="2026-11-09T12:00:00+00:00", reactions=3)
    seed_message(runtime.db, message_id=5, date_iso="2026-11-08T12:00:00+00:00", reactions=1)
    seed_message(runtime.db, message_id=6, date_iso="2026-11-07T12:00:00+00:00", reactions=0)
    seed_message(runtime.db, message_id=7, date_iso="2026-11-06T12:00:00+00:00", reactions=0, archived=True, reason="manual", header_id=507)

    await runtime.monthly.tick(now)

    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run is not None
        assert run["status"] == "poll_open"
        shortlist = json.loads(run["shortlist_json"])
        assert [c["message_id"] for c in shortlist] == [1, 2, 3, 4, 5, 7]
        assert [c["label"] for c in shortlist] == ["A", "B", "C", "D", "E", "F"]
        assert run["poll_id"] is not None
        # fallback non archiviati sono stati archiviati; già archiviati non reinviati
        for mid in (3, 4, 5):
            row = conn.execute("SELECT archive_state FROM messages WHERE message_id = ?", (mid,)).fetchone()
            assert row["archive_state"] == "archived"
    assert gateway.forwarded_ids() == [3, 4, 5]
    assert len(gateway.poll_posts) == 1
    chat_id, message_id, poll_id, question = gateway.poll_posts[0]
    assert chat_id == CHANNEL
    poll = gateway.polls[poll_id]
    assert len(poll.options) == 6
    assert poll.options[0] == "A · 10/11"
    assert "Novembre 2026" in question
    ranking = [t for t in gateway.channel_texts() if "Classifica di novembre 2026" in t]
    assert len(ranking) == 1
    assert "1. " in ranking[0] and "A" in ranking[0]
    assert "https://t.me/c/2222222222/500" in ranking[0]
    assert "Candidati al voto: 6" in ranking[0]
    with runtime.db.read() as conn:
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["kind"] == "monthly"
        assert poll_row["status"] == "open"
        assert from_iso(poll_row["close_at_utc"]) == now + timedelta(hours=24)

    # Idempotenza: un secondo tick non duplica classifica né sondaggio.
    channel_count = len(gateway.channel_texts())
    await runtime.monthly.tick(now + timedelta(minutes=1))
    assert len(gateway.poll_posts) == 1
    assert len(gateway.channel_texts()) == channel_count
    assert gateway.forwarded_ids() == [3, 4, 5]


async def test_monthly_poll_close_unique_winner_and_restart(runtime, gateway, clock):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, archived=True, reason="auto", header_id=501)
    await runtime.monthly.tick(now)
    assert len(gateway.poll_posts) == 1
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [2, 5])

    # Riavvio dopo la registrazione del sondaggio: nuovo runtime, stesso DB.
    later = now + timedelta(hours=25)
    clock.now = later
    restarted = BotRuntime(runtime.settings, runtime.db, gateway, clock)
    await restarted.monthly.tick(later)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "resolved"
        assert run["winner_message_id"] == 2
        results = json.loads(run["results_json"])
        assert results[0]["label"] == "B" and results[0]["voter_count"] == 5
        assert results[1]["label"] == "A" and results[1]["voter_count"] == 2
        poll_row = get_poll_by_poll_id(conn, poll_id)
        assert poll_row["status"] == "closed"
        assert poll_row["total_voters"] == 7
    assert len(gateway.poll_posts) == 1
    announcements = [t for t in gateway.channel_texts() if "Messaggio del mese di novembre 2026" in t]
    assert len(announcements) == 1

    # Tick successivo: nessuna nuova chiusura o annuncio.
    await restarted.monthly.tick(later + timedelta(hours=1))
    assert len([t for t in gateway.channel_texts() if "Messaggio del mese" in t]) == 1
    assert gateway.polls[poll_id].stop_calls == 1


async def test_monthly_fewer_than_two_candidates_publishes_ranking_no_poll(
    runtime, gateway, clock
):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=6, archived=True, reason="auto", header_id=500)
    await runtime.monthly.tick(now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "no_poll"
        assert run["poll_id"] is None
        assert run["ranking_channel_message_id"] is not None
    assert gateway.poll_posts == []
    texts = gateway.channel_texts()
    assert any("Classifica di novembre 2026" in t for t in texts)
    assert any("Candidati insufficienti" in t for t in texts)
    await runtime.monthly.tick(now + timedelta(minutes=5))
    assert len(gateway.channel_texts()) == len(texts)


async def test_monthly_no_candidates(runtime, gateway, clock):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    await runtime.monthly.tick(now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "no_poll"
    assert any("Nessun candidato" in t for t in gateway.channel_texts())
    assert gateway.poll_posts == []


async def test_monthly_tie_tiebreak_then_win(runtime, gateway, clock):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, archived=True, reason="auto", header_id=501)
    await runtime.monthly.tick(now)
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [3, 3])
    clock.now = now + timedelta(hours=25)
    await runtime.monthly.tick(clock.now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "tiebreak_open"
        assert run["tiebreak_poll_id"] is not None
    assert len(gateway.poll_posts) == 2
    tiebreak_poll_id = gateway.poll_posts[1][2]
    tiebreak = gateway.polls[tiebreak_poll_id]
    assert len(tiebreak.options) == 2
    assert "Spareggio" in tiebreak.question
    tiebreak_row = None
    with runtime.db.read() as conn:
        tiebreak_row = get_poll_by_poll_id(conn, tiebreak_poll_id)
    assert tiebreak_row["kind"] == "monthly_tiebreak"
    assert from_iso(tiebreak_row["close_at_utc"]) == clock.now + timedelta(hours=12)
    # Lo spareggio vince B.
    gateway.set_poll_counts(tiebreak_poll_id, [1, 4])
    clock.now = clock.now + timedelta(hours=13)
    await runtime.monthly.tick(clock.now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "resolved"
        assert run["winner_message_id"] == 2
        results = json.loads(run["results_json"])
        assert results[0]["message_id"] == 2 and results[0]["voter_count"] == 4
        assert results[1]["message_id"] == 1 and results[1]["voter_count"] == 1
    assert len(gateway.poll_posts) == 2


async def test_monthly_persistent_tie_attempts_admin_not_random_winner(
    runtime, gateway, clock
):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, archived=True, reason="auto", header_id=501)
    await runtime.monthly.tick(now)
    gateway.set_poll_counts(gateway.poll_posts[0][2], [3, 3])
    clock.now = now + timedelta(hours=25)
    await runtime.monthly.tick(clock.now)
    gateway.set_poll_counts(gateway.poll_posts[1][2], [2, 2])
    clock.now = clock.now + timedelta(hours=13)
    await runtime.monthly.tick(clock.now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "awaiting_admin"
        assert run["winner_message_id"] is None
        assert run["error_code"] == "tiebreak_tie"
    # Amministratori avvisati in privato.
    admin_messages = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("Parità persistente" in m.text for m in admin_messages)
    # Nessun nuovo sondaggio o annuncio di vincitore.
    assert len(gateway.poll_posts) == 2
    assert not any("Messaggio del mese di novembre 2026" in t for t in gateway.channel_texts())


async def test_monthly_retryable_poll_failure_retries_without_duplicates(
    runtime, gateway, clock
):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, archived=True, reason="auto", header_id=501)
    gateway.fail_next("send_poll", CHANNEL, GatewayError("network", retryable=True))
    await runtime.monthly.tick(now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "publishing"
        assert run["poll_id"] is None
    ranking_count = len([t for t in gateway.channel_texts() if "Classifica di novembre 2026" in t])
    assert ranking_count == 1
    await runtime.monthly.tick(now + timedelta(seconds=5))
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "poll_open"
    assert len([t for t in gateway.channel_texts() if "Classifica di novembre 2026" in t]) == 1
    assert len(gateway.poll_posts) == 1


async def test_monthly_not_backfilled_late_in_month(runtime, gateway, clock):
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)  # giorno 20 locale: niente backfill
    await runtime.monthly.tick(now)
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM monthly_runs").fetchone()["n"] == 0
    assert gateway.channel_texts() == []


async def test_risolvi_monthly_persistent_tie(runtime, gateway, clock):
    now = datetime(2026, 11, 30, 23, 5, tzinfo=UTC)
    clock.now = now
    seed_message(runtime.db, message_id=1, date_iso="2026-11-10T12:00:00+00:00", reactions=7, archived=True, reason="auto", header_id=500)
    seed_message(runtime.db, message_id=2, date_iso="2026-11-12T12:00:00+00:00", reactions=5, archived=True, reason="auto", header_id=501)
    await runtime.monthly.tick(now)
    gateway.set_poll_counts(gateway.poll_posts[0][2], [3, 3])
    clock.now = now + timedelta(hours=25)
    await runtime.monthly.tick(clock.now)
    gateway.set_poll_counts(gateway.poll_posts[1][2], [2, 2])
    clock.now = clock.now + timedelta(hours=13)
    await runtime.monthly.tick(clock.now)
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "awaiting_admin"
        assert run["error_code"] == "tiebreak_tie"
    admin_msgs = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("/risolvi mensile 2026-11" in m.text for m in admin_msgs)

    group = runtime.settings.source_group_id
    # Non amministratore: rifiutato.
    await runtime.processor.handle_message(
        make_event(update_id=501, chat_id=group, message_id=900, date=clock.now, user_id=501, command_text="/risolvi mensile 2026-11 B")
    )
    assert "riservato" in gateway.sent_to(group)[-1].text

    # Elenco parità in attesa.
    await runtime.processor.handle_message(
        make_event(update_id=502, chat_id=group, message_id=901, date=clock.now, user_id=9001, command_text="/risolvi")
    )
    list_text = gateway.sent_to(group)[-1].text
    assert "Mensile 2026-11" in list_text
    assert "/risolvi mensile 2026-11" in list_text

    # Etichetta non valida: mostra i candidati.
    await runtime.processor.handle_message(
        make_event(update_id=503, chat_id=group, message_id=902, date=clock.now, user_id=9001, command_text="/risolvi mensile 2026-11 Z")
    )
    invalid_text = gateway.sent_to(group)[-1].text
    assert "Etichetta non valida" in invalid_text
    assert "A, B" in invalid_text

    # Risoluzione valida (etichetta minuscola accettata).
    await runtime.processor.handle_message(
        make_event(update_id=504, chat_id=group, message_id=903, date=clock.now, user_id=9001, command_text="/risolvi mensile 2026-11 b")
    )
    assert "Parità mensile 2026-11 risolta: vince B" in gateway.sent_to(group)[-1].text
    with runtime.db.read() as conn:
        run = conn.execute("SELECT * FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()
        assert run["status"] == "resolved"
        assert run["winner_message_id"] == 2
        assert run["error_code"] is None
        results = json.loads(run["results_json"])
        assert results[0]["label"] == "B" and results[0]["message_id"] == 2
        assert results[1]["label"] == "A"
    assert len(gateway.poll_posts) == 2
    assert any("Messaggio del mese di novembre 2026" in t for t in gateway.channel_texts())

    # Una seconda risoluzione non cambia il vincitore.
    await runtime.processor.handle_message(
        make_event(update_id=505, chat_id=group, message_id=904, date=clock.now, user_id=9001, command_text="/risolvi mensile 2026-11 A")
    )
    assert "non è in attesa" in gateway.sent_to(group)[-1].text
    with runtime.db.read() as conn:
        assert conn.execute("SELECT winner_message_id FROM monthly_runs WHERE year = 2026 AND month = 11").fetchone()["winner_message_id"] == 2
