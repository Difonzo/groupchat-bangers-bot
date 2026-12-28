from __future__ import annotations

from datetime import datetime, timedelta, timezone

UTC = timezone.utc
GROUP = -1001111111111


def insert_message(db, message_id, date_iso, *, archived=False, archive_reason=None):
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO messages
                (chat_id, message_id, date_utc, observed, first_seen_at,
                 archive_state, archive_reason, archived_at)
            VALUES (?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                GROUP,
                message_id,
                date_iso,
                date_iso,
                "archived" if archived else "none",
                archive_reason,
                date_iso if archived else None,
            ),
        )
        conn.execute(
            "INSERT INTO reaction_counts (chat_id, message_id, emoji_key, count) VALUES (?, ?, 'emoji:❤', 2)",
            (GROUP, message_id),
        )


def test_retention_cleans_old_nomination_quota(runtime):
    now = datetime(2027, 12, 15, 12, 0, tzinfo=UTC)
    with runtime.db.transaction() as conn:
        conn.execute(
            "INSERT INTO nomination_usage (month_key, user_hash, used, updated_at_utc) VALUES ('2026-10', 'h1', 5, '2026-10-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO nomination_usage (month_key, user_hash, used, updated_at_utc) VALUES ('2027-11', 'h2', 2, '2027-11-01T00:00:00+00:00')"
        )
    report = runtime.retention.cleanup(now)
    assert report.nomination_usage_deleted == 1
    with runtime.db.read() as conn:
        keys = [r["month_key"] for r in conn.execute("SELECT month_key FROM nomination_usage")]
    assert keys == ["2027-11"]


def test_retention_manual_polls_and_protected_polls(runtime):
    now = datetime(2027, 12, 15, 12, 0, tzinfo=UTC)
    old_iso = "2026-10-01T12:00:00+00:00"
    with runtime.db.transaction() as conn:
        # Sondaggio manuale concluso vecchio (da eliminare) e in attesa (da tenere).
        conn.execute(
            """
            INSERT INTO manual_polls
                (id, status, question, duration_seconds, options_json,
                 created_at_utc, updated_at_utc, finalized_at_utc)
            VALUES (1, 'resolved', 'vecchio', 60, '[]', ?, ?, ?)
            """,
            (old_iso, old_iso, old_iso),
        )
        conn.execute(
            """
            INSERT INTO manual_polls
                (id, status, question, duration_seconds, options_json,
                 created_at_utc, updated_at_utc)
            VALUES (2, 'awaiting_admin', 'aperto', 60, '[]', ?, ?)
            """,
            (old_iso, old_iso),
        )
        # Poll chiuso vecchio non protetto e poll chiuso vecchio protetto da run aperto.
        conn.execute(
            """
            INSERT INTO polls
                (id, poll_id, chat_id, message_id, kind, ref_id, question,
                 options_json, created_at_utc, close_at_utc, status)
            VALUES (10, 'p-old', -1001, 1, 'manual', 1, 'q', '[]', ?, ?, 'closed')
            """,
            (old_iso, old_iso),
        )
        conn.execute(
            """
            INSERT INTO monthly_runs
                (id, year, month, status, shortlist_json, created_at_utc, updated_at_utc)
            VALUES (5, 2027, 9, 'poll_open', '[]', ?, ?)
            """,
            (old_iso, old_iso),
        )
        conn.execute(
            """
            INSERT INTO polls
                (id, poll_id, chat_id, message_id, kind, ref_id, question,
                 options_json, created_at_utc, close_at_utc, status)
            VALUES (11, 'p-protected', -1001, 2, 'monthly', 5, 'q', '[]', ?, ?, 'closed')
            """,
            (old_iso, old_iso),
        )
    runtime.retention.cleanup(now)
    with runtime.db.read() as conn:
        manual_ids = {r["id"] for r in conn.execute("SELECT id FROM manual_polls").fetchall()}
        poll_ids = {r["id"] for r in conn.execute("SELECT id FROM polls").fetchall()}
    assert manual_ids == {2}
    assert poll_ids == {11}


def test_retention_deletes_old_metadata_but_preserves_open_tournament_and_runs(runtime):
    now = datetime(2027, 12, 15, 12, 0, tzinfo=UTC)
    old_iso = "2026-10-01T12:00:00+00:00"  # oltre 13 mesi
    recent_iso = "2027-11-01T12:00:00+00:00"
    for mid in (1, 2, 3, 4, 5):
        insert_message(runtime.db, mid, old_iso)
    insert_message(runtime.db, 6, recent_iso)
    insert_message(runtime.db, 7, old_iso, archived=True, archive_reason="manual")

    with runtime.db.transaction() as conn:
        # Torneo ancora attivo: il partecipante 1 va preservato.
        cur = conn.execute(
            "INSERT INTO tournaments (year, status, bracket_size, participant_count, created_at_utc, updated_at_utc) VALUES (2026, 'active', 4, 2, ?, ?)",
            (old_iso, old_iso),
        )
        tid = cur.lastrowid
        conn.execute(
            "INSERT INTO tournament_participants (tournament_id, seed, chat_id, message_id, source, source_month) VALUES (?, 1, ?, 1, 'monthly_winner', 1)",
            (tid, GROUP),
        )
        # Run mensile non concluso: il candidato 2 va preservato.
        conn.execute(
            """
            INSERT INTO monthly_runs (year, month, status, shortlist_json, created_at_utc, updated_at_utc)
            VALUES (2027, 9, 'poll_open', ?, ?, ?)
            """,
            ('[{"chat_id": %d, "message_id": 2, "label": "A"}]' % GROUP, old_iso, old_iso),
        )
        # Torneo concluso vecchio: partecipante 3 non è protetto.
        conn.execute(
            "INSERT INTO tournaments (year, status, bracket_size, participant_count, created_at_utc, updated_at_utc, completed_at_utc) VALUES (2025, 'completed', 2, 1, ?, ?, ?)",
            (old_iso, old_iso, old_iso),
        )
        old_t = conn.execute("SELECT id FROM tournaments WHERE year = 2025").fetchone()["id"]
        conn.execute(
            "INSERT INTO tournament_participants (tournament_id, seed, chat_id, message_id, source, source_month) VALUES (?, 1, ?, 3, 'monthly_winner', 1)",
            (old_t, GROUP),
        )
        # processed_updates.
        conn.execute("INSERT INTO processed_updates (update_id, processed_at) VALUES (1, ?)", (old_iso,))
        conn.execute("INSERT INTO processed_updates (update_id, processed_at) VALUES (2, ?)", ((now - timedelta(days=2)).isoformat(timespec="seconds"),))

    report = runtime.retention.cleanup(now)
    assert report.messages_deleted >= 1
    with runtime.db.read() as conn:
        remaining = {r["message_id"] for r in conn.execute("SELECT message_id FROM messages").fetchall()}
        assert 1 in remaining  # torneo attivo
        assert 2 in remaining  # run mensile aperto
        assert 3 not in remaining  # torneo concluso vecchio non protegge
        assert 4 not in remaining  # vecchio non necessario
        assert 5 not in remaining
        assert 6 in remaining  # recente
        assert 7 not in remaining  # vecchio archiviato non in tornei aperti
        # reaction_counts cancellate a cascata per i messaggi rimossi.
        counts = {r["message_id"] for r in conn.execute("SELECT message_id FROM reaction_counts").fetchall()}
        assert counts <= remaining
        # processed_updates vecchio rimosso, recente no.
        updates = {r["update_id"] for r in conn.execute("SELECT update_id FROM processed_updates").fetchall()}
        assert updates == {2}
        # Nessuna tabella reminders residua.
        assert conn.execute("SELECT COUNT(*) AS n FROM sqlite_master WHERE type='table' AND name='reminders'").fetchone()["n"] == 0
        # torneo concluso vecchio rimosso.
        assert conn.execute("SELECT COUNT(*) AS n FROM tournaments WHERE year = 2025").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM tournaments WHERE year = 2026").fetchone()["n"] == 1
