from __future__ import annotations

from datetime import datetime, timezone

from awards_bot.app_core import BotRuntime
from awards_bot.store import get_message, total_reactions

from conftest import make_event, replace_settings

UTC = timezone.utc


async def _nominate(runtime, clock, *, user_id, target_id, update_id):
    group = runtime.settings.source_group_id
    # Messaggio normale da nominare.
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id * 10,
            chat_id=group,
            message_id=target_id,
            date=clock.now,
            user_id=999,
        )
    )
    await runtime.processor.handle_message(
        make_event(
            update_id=update_id * 10 + 1,
            chat_id=group,
            message_id=2000 + update_id,
            date=clock.now,
            user_id=user_id,
            command_text="/nomina",
            reply_to=target_id,
            reply_target_date=clock.now,
        )
    )


async def test_nomina_quota_five_per_user_per_month_and_reset(runtime, gateway, clock):
    settings = replace_settings(
        runtime.settings, context_messages_before=0, context_messages_after=0
    )
    rt = BotRuntime(settings, runtime.db, gateway, clock)
    group = settings.source_group_id
    clock.now = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)
    threads = [(100 + i, 1 + i) for i in range(6)]
    for target, upd in threads:
        await _nominate(rt, clock, user_id=501, target_id=target, update_id=upd)

    with rt.db.read() as conn:
        for target, _ in threads[:5]:
            assert get_message(conn, group, target).archive_state == "voting"
        assert get_message(conn, group, 105).archive_state == "none"
        assert total_reactions(conn, group, 105) == 0
    replies = gateway.sent_to(group)
    assert any(
        "Nomine del mese finite (5/5). Si riparte il mese prossimo" in m.text
        for m in replies
    )

    # Un altro utente ha la sua quota.
    await _nominate(rt, clock, user_id=502, target_id=106, update_id=7)
    with rt.db.read() as conn:
        assert get_message(conn, group, 106).archive_state == "voting"

    # Un messaggio già candidato non consuma quota e non dà "limite raggiunto".
    await rt.processor.handle_message(
        make_event(
            update_id=999,
            chat_id=group,
            message_id=2999,
            date=clock.now,
            user_id=501,
            command_text="/nomina",
            reply_to=100,
            reply_target_date=clock.now,
        )
    )
    assert gateway.sent_to(group)[-1].text == "Già archiviato"

    # Il mese successivo la quota riparte.
    clock.now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
    await _nominate(rt, clock, user_id=501, target_id=107, update_id=8)
    with rt.db.read() as conn:
        assert get_message(conn, group, 107).archive_state == "voting"

    # Privacy: solo HMAC, nessuna colonna con l'ID utente.
    with rt.db.read() as conn:
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(nomination_usage)")]
        assert cols == ["month_key", "user_hash", "used", "updated_at_utc"]
        rows = conn.execute(
            "SELECT month_key, user_hash, used FROM nomination_usage ORDER BY month_key, user_hash"
        ).fetchall()
    assert {(r["month_key"], r["used"]) for r in rows} == {
        ("2026-11", 1),
        ("2026-11", 5),
        ("2026-12", 1),
    }
    for row in rows:
        assert row["user_hash"] != "501"
        assert row["user_hash"] != "502"
        assert len(row["user_hash"]) == 64


async def test_nomina_quota_zero_blocks_all(runtime, gateway, clock):
    settings = replace_settings(
        runtime.settings,
        context_messages_before=0,
        context_messages_after=0,
        monthly_nomination_limit=0,
    )
    rt = BotRuntime(settings, runtime.db, gateway, clock)
    await _nominate(rt, clock, user_id=501, target_id=300, update_id=1)
    with rt.db.read() as conn:
        assert get_message(conn, settings.source_group_id, 300).archive_state == "none"
    assert (
        "Nomine del mese finite (0/0). Si riparte il mese prossimo"
        in gateway.sent_to(settings.source_group_id)[-1].text
    )
