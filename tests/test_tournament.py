from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.models import GatewayError
from awards_bot.timeutil import from_iso

from conftest import make_event, replace_settings

UTC = timezone.utc
GROUP = -1001111111111
CHANNEL = -1002222222222


def seed_message(db, message_id, date_iso, reactions=6, archived=True, header_id=None):
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO messages
                (chat_id, message_id, date_utc, reply_count, observed, first_seen_at,
                 archive_state, archive_reason, archive_header_id, archived_at)
            VALUES (?, ?, ?, 1, 1, ?, ?, ?, ?, ?)
            """,
            (
                GROUP,
                message_id,
                date_iso,
                date_iso,
                "archived" if archived else "none",
                "auto" if archived else None,
                header_id if header_id is not None else (5000 + message_id),
                date_iso if archived else None,
            ),
        )
        if reactions:
            conn.execute(
                "INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count) VALUES (?, ?, 'emoji:❤', ?)",
                (GROUP, message_id, reactions),
            )


def seed_run(db, year, month, winner_mid, runner_ups=None):
    runner_ups = runner_ups or []
    results = [
        {"label": "A", "chat_id": GROUP, "message_id": winner_mid, "voter_count": 10}
    ]
    for idx, (mid, votes) in enumerate(runner_ups, start=2):
        results.append(
            {
                "label": chr(ord("A") + idx - 1),
                "chat_id": GROUP,
                "message_id": mid,
                "voter_count": votes,
            }
        )
    ts = f"{year}-{month:02d}-01T00:00:00+00:00"
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO monthly_runs
                (year, month, status, shortlist_json, winner_chat_id, winner_message_id,
                 results_json, created_at_utc, updated_at_utc, finalized_at_utc)
            VALUES (?, ?, 'resolved', '[]', ?, ?, ?, ?, ?, ?)
            """,
            (year, month, GROUP, winner_mid, json.dumps(results), ts, ts, ts),
        )


def setup_16_participants(db):
    # 12 vincitori mensili: messaggi 101..112; secondi classificati 201..212.
    runner_votes = {1: 5, 2: 9, 3: 7, 4: 8, 5: 6, 6: 4, 7: 3, 8: 2, 9: 1, 10: 0, 11: 2, 12: 2}
    for month in range(1, 13):
        winner = 100 + month
        runner = 200 + month
        seed_message(db, winner, f"2026-{month:02d}-10T12:00:00+00:00", reactions=10)
        seed_message(db, runner, f"2026-{month:02d}-12T12:00:00+00:00", reactions=5)
        seed_run(db, 2026, month, winner, [(runner, runner_votes[month])])


async def test_tournament_full_16_bracket_parallel_rounds_and_champion(
    runtime, gateway, clock
):
    setup_16_participants(runtime.db)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.tick(now)

    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "active"
        assert t["bracket_size"] == 16
        assert t["participant_count"] == 16
        participants = conn.execute(
            "SELECT * FROM tournament_participants WHERE tournament_id = ? ORDER BY seed", (t["id"],)
        ).fetchall()
        # 12 vincitori + 4 migliori secondi (mesi 2,4,3,5).
        assert len(participants) == 16
        assert [p["message_id"] for p in participants[:12]] == list(range(101, 113))
        assert [p["message_id"] for p in participants[12:]] == [202, 204, 203, 205]
        assert len({p["message_id"] for p in participants}) == 16
        round1 = conn.execute(
            "SELECT * FROM tournament_rounds WHERE tournament_id = ? AND round_no = 1", (t["id"],)
        ).fetchone()
        assert round1["name"] == "Ottavi di finale"
    # Tutte le 8 sfide del primo turno hanno un sondaggio in parallelo.
    assert len(gateway.poll_posts) == 8
    polls_round1 = list(gateway.polls.values())
    assert all(len(p.options) == 2 for p in polls_round1)
    assert all(p.options[0].startswith("A · ") and p.options[1].startswith("B · ") for p in polls_round1)
    with runtime.db.read() as conn:
        close_times = [r["close_at_utc"] for r in conn.execute(
            "SELECT close_at_utc FROM polls WHERE kind = 'tournament'"
        ).fetchall()]
    assert len(set(close_times)) == 1
    assert from_iso(close_times[0]) == now + timedelta(hours=24)

    # Idempotenza: nessun nuovo sondaggio o post.
    polls_before = len(gateway.poll_posts)
    msgs_before = len(gateway.messages)
    await runtime.tournament.tick(now + timedelta(minutes=1))
    assert len(gateway.poll_posts) == polls_before
    assert len(gateway.messages) == msgs_before

    # Chiude tutti gli ottavi (vince sempre A); il turno successivo parte solo ora.
    for p in polls_round1:
        gateway.set_poll_counts(p.poll_id, [8, 3])
    now2 = now + timedelta(hours=25)
    clock.now = now2
    await runtime.tournament.tick(now2)
    with runtime.db.read() as conn:
        r2 = conn.execute("SELECT * FROM tournament_rounds WHERE round_no = 2").fetchone()
        assert r2["name"] == "Quarti di finale"
        r1 = conn.execute("SELECT status FROM tournament_rounds WHERE round_no = 1").fetchone()
        assert r1["status"] == "completed"
    assert len(gateway.poll_posts) == 8 + 4
    round2_polls = list(gateway.polls.values())[8:12]

    # Quarti -> semifinali.
    for p in round2_polls:
        gateway.set_poll_counts(p.poll_id, [6, 2])
    now3 = now2 + timedelta(hours=25)
    clock.now = now3
    await runtime.tournament.tick(now3)
    assert len(gateway.poll_posts) == 8 + 4 + 2
    assert gateway.polls[gateway.poll_posts[-1][2]] is not None
    with runtime.db.read() as conn:
        assert conn.execute("SELECT name FROM tournament_rounds WHERE round_no = 3").fetchone()["name"] == "Semifinali"
    semis = list(gateway.polls.values())[12:14]

    # Semifinali -> finale.
    for p in semis:
        gateway.set_poll_counts(p.poll_id, [5, 4])
    now4 = now3 + timedelta(hours=25)
    clock.now = now4
    await runtime.tournament.tick(now4)
    assert len(gateway.poll_posts) == 8 + 4 + 2 + 1
    with runtime.db.read() as conn:
        assert conn.execute("SELECT name FROM tournament_rounds WHERE round_no = 4").fetchone()["name"] == "Finale"
    final_poll = list(gateway.polls.values())[-1]

    # Finale: vince B.
    gateway.set_poll_counts(final_poll.poll_id, [4, 9])
    now5 = now4 + timedelta(hours=25)
    clock.now = now5
    await runtime.tournament.tick(now5)
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "completed"
        assert t["champion_message_id"] is not None
        champion_seed = conn.execute(
            "SELECT winner_seed FROM tournament_matches WHERE round_no = 4"
        ).fetchone()["winner_seed"]
        champion = conn.execute(
            "SELECT message_id FROM tournament_participants WHERE tournament_id = ? AND seed = ?",
            (t["id"], champion_seed),
        ).fetchone()
        assert t["champion_message_id"] == champion["message_id"]
    assert any("Campione" in text for text in gateway.channel_texts())
    assert len(gateway.poll_posts) == 15
    # Tick successivo: nessuna nuova azione.
    await runtime.tournament.tick(now5 + timedelta(hours=1))
    assert len(gateway.poll_posts) == 15


async def test_tournament_reduced_bracket_byes_do_not_invent_candidates(db, gateway, clock):
    settings = replace_settings(gateway.settings, tournament_extra_finalists="none")
    rt = BotRuntime(settings, db, gateway, clock)
    for month in range(1, 7):
        mid = 100 + month
        seed_message(db, mid, f"2026-{month:02d}-10T12:00:00+00:00")
        seed_run(db, 2026, month, mid)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await rt.tournament.ensure_annual_tournament(2026, now)
    await rt.tournament.tick(now)
    with db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["participant_count"] == 6
        assert t["bracket_size"] == 8
        participants = conn.execute("SELECT * FROM tournament_participants ORDER BY seed").fetchall()
        assert len(participants) == 6
        assert len({p["message_id"] for p in participants}) == 6
        matches = conn.execute("SELECT * FROM tournament_matches WHERE round_no = 1 ORDER BY slot").fetchall()
        assert len(matches) == 4
        byes = [m for m in matches if m["status"] == "bye"]
        assert len(byes) == 2
        assert {m["winner_seed"] for m in byes} == {1, 2}
    # Solo le 2 sfide reali hanno un sondaggio.
    assert len(gateway.poll_posts) == 2
    intro = [t for t in gateway.channel_texts() if "Tabellone ridotto" in t]
    assert len(intro) == 1

    for poll_id in [p.poll_id for p in gateway.polls.values()]:
        gateway.set_poll_counts(poll_id, [5, 2])
    now2 = now + timedelta(hours=25)
    clock.now = now2
    await rt.tournament.tick(now2)
    assert len(gateway.poll_posts) == 2 + 2  # semifinali
    with db.read() as conn:
        semis = conn.execute("SELECT * FROM tournament_matches WHERE round_no = 2 ORDER BY slot").fetchall()
        assert len(semis) == 2
        assert all(m["status"] == "poll_open" for m in semis)
        assert conn.execute("SELECT name FROM tournament_rounds WHERE round_no = 2").fetchone()["name"] == "Semifinali"


async def test_tournament_with_fewer_than_two_candidates_not_held(db, gateway, clock):
    settings = replace_settings(gateway.settings, tournament_extra_finalists="none")
    rt = BotRuntime(settings, db, gateway, clock)
    seed_message(db, 101, "2026-12-10T12:00:00+00:00")
    seed_run(db, 2026, 12, 101)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    await rt.tournament.tick(now)
    with db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "not_held"
        assert t["participant_count"] == 1
    assert gateway.poll_posts == []
    assert any("non viene organizzato" in t for t in gateway.channel_texts())


async def test_tournament_duplicate_candidates_are_not_repeated(db, gateway, clock):
    settings = replace_settings(gateway.settings, tournament_extra_finalists="runner_up")
    rt = BotRuntime(settings, db, gateway, clock)
    for mid in (1, 2, 3):
        seed_message(db, mid, "2026-05-10T12:00:00+00:00")
    # Lo stesso candidato compare come vincitore in due mesi e come secondo in due mesi.
    seed_run(db, 2026, 1, 1, [(2, 8)])
    seed_run(db, 2026, 2, 1, [(2, 8)])
    seed_run(db, 2026, 3, 3, [(2, 9)])
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    await rt.tournament.ensure_annual_tournament(2026, now)
    with db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        participants = conn.execute(
            "SELECT message_id FROM tournament_participants WHERE tournament_id = ? ORDER BY seed",
            (t["id"],),
        ).fetchall()
    ids = [p["message_id"] for p in participants]
    assert len(ids) == len(set(ids)) == 3
    assert set(ids) == {1, 2, 3}


async def test_tournament_tie_tiebreak_and_persistent_tie_awaits_admin(
    runtime, gateway, clock
):
    seed_message(runtime.db, 301, "2026-01-10T12:00:00+00:00")
    seed_message(runtime.db, 302, "2026-02-10T12:00:00+00:00")
    seed_run(runtime.db, 2026, 1, 301)
    seed_run(runtime.db, 2026, 2, 302)
    # Con extra runner_up e nessun secondo classificato restano 2 candidati.
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.ensure_annual_tournament(2026, now)
    await runtime.tournament.tick(now)
    assert len(gateway.poll_posts) == 1
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [3, 3])
    now2 = now + timedelta(hours=25)
    clock.now = now2
    await runtime.tournament.tick(now2)
    # Spareggio creato con durata tiebreak.
    assert len(gateway.poll_posts) == 2
    tiebreak_id = gateway.poll_posts[1][2]
    with runtime.db.read() as conn:
        tb = conn.execute("SELECT * FROM polls WHERE poll_id = ?", (tiebreak_id,)).fetchone()
        assert tb["kind"] == "tournament_tiebreak"
        assert from_iso(tb["close_at_utc"]) == now2 + timedelta(hours=12)
    # Parità persistente nello spareggio.
    gateway.set_poll_counts(tiebreak_id, [2, 2])
    now3 = now2 + timedelta(hours=13)
    clock.now = now3
    await runtime.tournament.tick(now3)
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "awaiting_admin"
        match = conn.execute("SELECT * FROM tournament_matches").fetchone()
        assert match["status"] == "awaiting_admin"
        assert match["error_code"] == "tiebreak_tie"
        assert match["winner_seed"] is None
    admin_msgs = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("parità persistente" in m.text.lower() for m in admin_msgs)
    assert len(gateway.poll_posts) == 2
    await runtime.tournament.tick(now3 + timedelta(hours=1))
    assert len(gateway.poll_posts) == 2


async def test_tournament_tiebreak_winner_advances_to_champion(runtime, gateway, clock):
    seed_message(runtime.db, 301, "2026-01-10T12:00:00+00:00")
    seed_message(runtime.db, 302, "2026-02-10T12:00:00+00:00")
    seed_run(runtime.db, 2026, 1, 301)
    seed_run(runtime.db, 2026, 2, 302)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.ensure_annual_tournament(2026, now)
    await runtime.tournament.tick(now)
    poll_id = gateway.poll_posts[0][2]
    gateway.set_poll_counts(poll_id, [4, 4])
    now2 = now + timedelta(hours=25)
    clock.now = now2
    await runtime.tournament.tick(now2)
    tiebreak_id = gateway.poll_posts[1][2]
    gateway.set_poll_counts(tiebreak_id, [2, 5])
    now3 = now2 + timedelta(hours=13)
    clock.now = now3
    await runtime.tournament.tick(now3)
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "completed"
        assert t["champion_message_id"] == 302
    assert len(gateway.poll_posts) == 2


async def test_tournament_restart_does_not_duplicate_round_polls(runtime, gateway, clock):
    setup_16_participants(runtime.db)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.tick(now)
    assert len(gateway.poll_posts) == 8
    for p in list(gateway.polls.values()):
        gateway.set_poll_counts(p.poll_id, [6, 1])
    later = now + timedelta(hours=25)
    clock.now = later
    restarted = BotRuntime(runtime.settings, runtime.db, gateway, clock)
    await restarted.tournament.tick(later)
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM tournament_matches WHERE round_no = 1").fetchone()["n"] == 8
        assert conn.execute("SELECT COUNT(*) AS n FROM tournament_matches WHERE round_no = 2").fetchone()["n"] == 4
    assert len(gateway.poll_posts) == 8 + 4


async def test_tournament_not_created_without_december_run(runtime, gateway, clock):
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    await runtime.tournament.tick(now)
    with runtime.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM tournaments").fetchone()["n"] == 0
    assert gateway.poll_posts == []


async def test_tournament_top_ranked_extra_finalists(db, gateway, clock):
    settings = replace_settings(gateway.settings, tournament_extra_finalists="top_ranked")
    rt = BotRuntime(settings, db, gateway, clock)
    seed_message(db, 1, "2026-01-10T12:00:00+00:00", reactions=12)
    seed_message(db, 2, "2026-02-10T12:00:00+00:00", reactions=9)
    seed_message(db, 3, "2026-03-10T12:00:00+00:00", reactions=8)
    seed_message(db, 4, "2026-04-10T12:00:00+00:00", reactions=20)
    seed_run(db, 2026, 1, 1)
    seed_run(db, 2026, 2, 2)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    await rt.tournament.ensure_annual_tournament(2026, now)
    with db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        rows = conn.execute(
            "SELECT message_id, source FROM tournament_participants WHERE tournament_id = ? ORDER BY seed",
            (t["id"],),
        ).fetchall()
    assert [r["message_id"] for r in rows] == [1, 2, 4, 3]
    assert rows[2]["source"] == "top_ranked"
    assert rows[3]["source"] == "top_ranked"


async def test_risolvi_tournament_tie_restarts_and_crowns(runtime, gateway, clock):
    seed_message(runtime.db, 301, "2026-01-10T12:00:00+00:00")
    seed_message(runtime.db, 302, "2026-02-10T12:00:00+00:00")
    seed_run(runtime.db, 2026, 1, 301)
    seed_run(runtime.db, 2026, 2, 302)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.ensure_annual_tournament(2026, now)
    await runtime.tournament.tick(now)
    gateway.set_poll_counts(gateway.poll_posts[0][2], [3, 3])
    clock.now = now + timedelta(hours=25)
    await runtime.tournament.tick(clock.now)
    gateway.set_poll_counts(gateway.poll_posts[1][2], [2, 2])
    clock.now = clock.now + timedelta(hours=13)
    await runtime.tournament.tick(clock.now)
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "awaiting_admin"
        match = conn.execute("SELECT * FROM tournament_matches").fetchone()
        assert match["status"] == "awaiting_admin"
        assert match["error_code"] == "tiebreak_tie"
    admin_msgs = gateway.sent_to(9001) + gateway.sent_to(9002)
    assert any("/risolvi torneo 2026 1 1" in m.text for m in admin_msgs)

    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(update_id=601, chat_id=group, message_id=900, date=clock.now, user_id=501, command_text="/risolvi torneo 2026 1 1 B")
    )
    assert "riservato" in gateway.sent_to(group)[-1].text

    await runtime.processor.handle_message(
        make_event(update_id=602, chat_id=group, message_id=901, date=clock.now, user_id=9001, command_text="/risolvi")
    )
    list_text = gateway.sent_to(group)[-1].text
    assert "Torneo 2026, turno 1 (Finale), sfida 1" in list_text
    assert "/risolvi torneo 2026 1 1" in list_text

    await runtime.processor.handle_message(
        make_event(update_id=603, chat_id=group, message_id=902, date=clock.now, user_id=9001, command_text="/risolvi torneo 2026 1 1 Z")
    )
    invalid_text = gateway.sent_to(group)[-1].text
    assert "Etichetta non valida" in invalid_text
    assert "A, B" in invalid_text

    await runtime.processor.handle_message(
        make_event(update_id=604, chat_id=group, message_id=903, date=clock.now, user_id=9001, command_text="/risolvi torneo 2026 1 1 b")
    )
    reply = gateway.sent_to(group)[-1].text
    assert "Parità risolta" in reply
    assert "Torneo concluso" in reply
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "completed"
        assert t["champion_message_id"] == 302  # B = seed 2
        match = conn.execute("SELECT * FROM tournament_matches").fetchone()
        assert match["status"] == "completed"
        assert match["winner_seed"] == 2
    assert len(gateway.poll_posts) == 2
    assert any("Campione" in t for t in gateway.channel_texts())

    # Già risolta: nessun effetto.
    await runtime.processor.handle_message(
        make_event(update_id=605, chat_id=group, message_id=904, date=clock.now, user_id=9001, command_text="/risolvi torneo 2026 1 1 A")
    )
    assert "non è in attesa" in gateway.sent_to(group)[-1].text
    with runtime.db.read() as conn:
        assert conn.execute("SELECT champion_message_id FROM tournaments WHERE year = 2026").fetchone()["champion_message_id"] == 302


async def test_risolvi_tournament_multiple_ties_resumes_only_when_all_resolved(
    runtime, gateway, clock
):
    for idx, month in enumerate(range(1, 5), start=1):
        mid = 400 + idx
        seed_message(runtime.db, mid, f"2026-{month:02d}-10T12:00:00+00:00")
        seed_run(runtime.db, 2026, month, mid)
    now = datetime(2027, 1, 3, 12, 0, tzinfo=UTC)
    clock.now = now
    await runtime.tournament.ensure_annual_tournament(2026, now)
    await runtime.tournament.tick(now)
    assert len(gateway.poll_posts) == 2
    for poll_id in [p.poll_id for p in gateway.polls.values()]:
        gateway.set_poll_counts(poll_id, [2, 2])
    clock.now = now + timedelta(hours=25)
    await runtime.tournament.tick(clock.now)
    assert len(gateway.poll_posts) == 4  # due iniziali + due spareggi
    initial_tiebreaks = list(gateway.poll_posts[2:])
    for _, _, poll_id, _ in initial_tiebreaks:
        gateway.set_poll_counts(poll_id, [1, 1])
    clock.now = clock.now + timedelta(hours=13)
    await runtime.tournament.tick(clock.now)
    with runtime.db.read() as conn:
        t = conn.execute("SELECT * FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "awaiting_admin"
        awaiting = conn.execute(
            "SELECT slot FROM tournament_matches WHERE status = 'awaiting_admin' ORDER BY slot"
        ).fetchall()
        assert [r["slot"] for r in awaiting] == [1, 2]

    group = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(update_id=701, chat_id=group, message_id=900, date=clock.now, user_id=9001, command_text="/risolvi torneo 2026 1 1 A")
    )
    reply1 = gateway.sent_to(group)[-1].text
    assert "Parità risolta" in reply1
    assert "Sfide ancora in attesa di amministratore: 1" in reply1
    assert len(gateway.poll_posts) == 4  # il torneo non è ancora ripartito
    with runtime.db.read() as conn:
        t = conn.execute("SELECT status FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "awaiting_admin"

    await runtime.processor.handle_message(
        make_event(update_id=702, chat_id=group, message_id=901, date=clock.now, user_id=9001, command_text="/risolvi torneo 2026 1 2 B")
    )
    reply2 = gateway.sent_to(group)[-1].text
    assert "Parità risolta" in reply2
    assert "Torneo fatto ripartire" in reply2
    assert len(gateway.poll_posts) == 5  # creata la finale
    with runtime.db.read() as conn:
        t = conn.execute("SELECT status FROM tournaments WHERE year = 2026").fetchone()
        assert t["status"] == "active"
        r2 = conn.execute("SELECT * FROM tournament_rounds WHERE round_no = 2").fetchone()
        assert r2["name"] == "Finale"
        final_match = conn.execute(
            "SELECT * FROM tournament_matches WHERE round_no = 2"
        ).fetchone()
        assert (final_match["seed_a"], final_match["seed_b"]) == (1, 3)
        assert final_match["status"] == "poll_open"
