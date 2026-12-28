from __future__ import annotations

from datetime import timedelta

import pytest

from awards_bot.models import GatewayError
from awards_bot.reminders import ReminderParseError, parse_duration
from awards_bot.timeutil import ensure_utc

from conftest import make_event


@pytest.mark.parametrize(
    "raw,expected,tail",
    [
        ("24h ricordati la partita", timedelta(hours=24), "ricordati la partita"),
        ("2h30m spegni il forno", timedelta(hours=2, minutes=30), "spegni il forno"),
        ("3g 4h prenota il ristorante", timedelta(days=3, hours=4), "prenota il ristorante"),
        ("45m chiama Mario", timedelta(minutes=45), "chiama Mario"),
        ("1d test", timedelta(days=1), "test"),
        ("1g 2h 3m 4h testo lungo", timedelta(days=1, hours=6, minutes=3), "testo lungo"),
    ],
)
def test_parse_valid_durations(raw, expected, tail):
    duration, text = parse_duration(raw, min_minutes=1, max_days=365)
    assert duration == expected
    assert text == tail


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "24 ricordati",
        "2h30 spegni",
        "24h",
        "0m zero",
        "30s secondi",
        "0.5h frazione",
        "-2h negativo",
        "2h30m",
        "2h 30 spegni il forno",
        "1h 45 testo",
    ],
)
def test_parse_invalid_ambiguous_or_missing_text(raw):
    with pytest.raises(ReminderParseError):
        parse_duration(raw, min_minutes=1, max_days=365)


def test_parse_min_and_max_limits():
    with pytest.raises(ReminderParseError):
        parse_duration("30m testo", min_minutes=60, max_days=365)
    with pytest.raises(ReminderParseError):
        parse_duration("10g testo", min_minutes=1, max_days=7)
    duration, _ = parse_duration("60m testo", min_minutes=60, max_days=1)
    assert duration == timedelta(hours=1)


async def test_reminder_command_encrypts_text_and_computes_due_from_message_date(
    runtime, gateway, clock
):
    sent_at = ensure_utc(clock.now)
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=runtime.settings.source_group_id,
            message_id=10,
            date=sent_at,
            user_id=501,
            command_text="/ricorda 2h30m spegni il forno segreto",
        )
    )
    with runtime.db.read() as conn:
        row = conn.execute("SELECT * FROM reminders").fetchone()
    assert row is not None
    assert row["status"] == "pending"
    assert row["due_at_utc"] == "2026-11-15T14:30:00+00:00"
    assert "spegni" not in (row["text_ciphertext"] or "")
    assert row["owner_hmac"] != "501"
    assert len(row["owner_hmac"]) == 64
    # La risposta in gruppo non espone il testo.
    replies = gateway.sent_to(runtime.settings.source_group_id)
    assert len(replies) == 1
    assert "Promemoria #1" in replies[0].text
    assert "spegni" not in replies[0].text


async def test_reminder_send_single_and_text_wipe(runtime, gateway, clock):
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=runtime.settings.source_group_id,
            message_id=10,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/ricorda 1h promemoria sintetico",
        )
    )
    group_id = runtime.settings.source_group_id
    before = len(gateway.sent_to(group_id))
    # Non ancora scaduto.
    await runtime.reminders.send_due(clock.now + timedelta(minutes=59))
    assert len(gateway.sent_to(group_id)) == before

    clock.advance(hours=1)
    sent_count = await runtime.reminders.send_due(clock.now)
    assert sent_count == 1
    messages = gateway.sent_to(group_id)[before:]
    assert len(messages) == 1
    assert messages[0].text == "⏰ Promemoria: promemoria sintetico"
    with runtime.db.read() as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id = 1").fetchone()
    assert row["status"] == "sent"
    assert row["text_ciphertext"] is None
    # Un secondo giro non reinvia.
    assert await runtime.reminders.send_due(clock.now + timedelta(minutes=5)) == 0
    assert len(gateway.sent_to(group_id)) == before + 1


async def test_reminder_late_marker_and_expired_too_late(runtime, gateway, clock):
    group_id = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group_id,
            message_id=10,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/ricorda 10m in ritardo",
        )
    )
    before = len(gateway.sent_to(group_id))
    # Scaduto da quasi 1 giorno (entro 7): inviato una volta con nota di ritardo.
    clock.advance(days=1)
    assert await runtime.reminders.send_due(clock.now) == 1
    sent = gateway.sent_to(group_id)[before:]
    assert len(sent) == 1
    assert sent[0].text.startswith("⏰ Promemoria (in ritardo): ")
    assert "in ritardo" in sent[0].text
    assert "in ritardo" in sent[0].text.split(":", 1)[1]

    # Nuovo promemoria che scade quando il bot è spento da oltre 7 giorni.
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group_id,
            message_id=11,
            date=ensure_utc(clock.now),
            user_id=502,
            command_text="/ricorda 10m troppo tardi",
        )
    )
    before_final = len(gateway.sent_to(group_id))  # include la conferma del secondo promemoria
    clock.advance(days=9)
    assert await runtime.reminders.send_due(clock.now) == 0
    with runtime.db.read() as conn:
        rows = conn.execute("SELECT id, status, text_ciphertext FROM reminders ORDER BY id").fetchall()
    statuses = {row["id"]: row["status"] for row in rows}
    assert statuses[1] == "sent"
    assert statuses[2] == "expired"
    assert rows[1]["text_ciphertext"] is None
    assert len(gateway.sent_to(group_id)) == before_final


async def test_reminder_list_and_cancel_authorization(runtime, gateway, clock):
    group_id = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group_id,
            message_id=10,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/ricorda 2h testo segreto",
        )
    )
    # Lista del creatore contiene il testo; quella di un altro no.
    await runtime.processor.handle_message(
        make_event(
            update_id=2,
            chat_id=group_id,
            message_id=11,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/promemoria",
        )
    )
    await runtime.processor.handle_message(
        make_event(
            update_id=3,
            chat_id=group_id,
            message_id=12,
            date=ensure_utc(clock.now),
            user_id=502,
            command_text="/promemoria",
        )
    )
    replies = gateway.sent_to(group_id)
    assert any("testo segreto" in m.text for m in replies)
    assert any("Nessun promemoria attivo" in m.text for m in replies)

    # Annullamento da parte di un altro utente non autorizzato.
    await runtime.processor.handle_message(
        make_event(
            update_id=4,
            chat_id=group_id,
            message_id=13,
            date=ensure_utc(clock.now),
            user_id=502,
            command_text="/annulla 1",
        )
    )
    assert "Non sei autorizzato" in gateway.sent_to(group_id)[-1].text
    # Un amministratore del gruppo può annullare.
    gateway.chat_admins.add((group_id, 777))
    await runtime.processor.handle_message(
        make_event(
            update_id=5,
            chat_id=group_id,
            message_id=14,
            date=ensure_utc(clock.now),
            user_id=777,
            command_text="/annulla 1",
        )
    )
    assert "annullato" in gateway.sent_to(group_id)[-1].text
    with runtime.db.read() as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id = 1").fetchone()
    assert row["status"] == "cancelled"
    assert row["text_ciphertext"] is None


async def test_reminder_cancel_by_creator_and_config_admin(runtime, gateway, clock):
    group_id = runtime.settings.source_group_id
    for idx, user in enumerate((501, 501), start=1):
        await runtime.processor.handle_message(
            make_event(
                update_id=idx,
                chat_id=group_id,
                message_id=10 + idx,
                date=ensure_utc(clock.now),
                user_id=user,
                command_text=f"/ricorda {idx}h testo {idx}",
            )
        )
    await runtime.processor.handle_message(
        make_event(
            update_id=10,
            chat_id=group_id,
            message_id=20,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/annulla 1",
        )
    )
    assert "annullato" in gateway.sent_to(group_id)[-1].text
    # Admin configurato (9001) può annullare il promemoria di un altro.
    await runtime.processor.handle_message(
        make_event(
            update_id=11,
            chat_id=group_id,
            message_id=21,
            date=ensure_utc(clock.now),
            user_id=9001,
            command_text="/annulla 2",
        )
    )
    assert "annullato" in gateway.sent_to(group_id)[-1].text


async def test_reminder_retryable_send_failure_and_inflight_recovery(runtime, gateway, clock):
    group_id = runtime.settings.source_group_id
    await runtime.processor.handle_message(
        make_event(
            update_id=1,
            chat_id=group_id,
            message_id=10,
            date=ensure_utc(clock.now),
            user_id=501,
            command_text="/ricorda 1h retry",
        )
    )
    clock.advance(hours=1)
    gateway.fail_next("send_message", group_id, GatewayError("network", retryable=True))
    assert await runtime.reminders.send_due(clock.now) == 0
    with runtime.db.read() as conn:
        row = conn.execute("SELECT status, text_ciphertext FROM reminders WHERE id = 1").fetchone()
    assert row["status"] == "pending"
    assert row["text_ciphertext"] is not None
    assert await runtime.reminders.send_due(clock.now) == 1

    # Simula un riavvio con un invio rimasto in stato 'sending'.
    with runtime.db.transaction() as conn:
        conn.execute(
            "UPDATE reminders SET status = 'sending', text_ciphertext = ? WHERE id = 1",
            ("token-fittizio",),
        )
    assert runtime.reminders.recover_inflight() == 1
    with runtime.db.read() as conn:
        row = conn.execute("SELECT status, text_ciphertext FROM reminders WHERE id = 1").fetchone()
    assert row["status"] == "failed"
    assert row["text_ciphertext"] is None
    assert await runtime.reminders.send_due(clock.now) == 0


async def test_reminder_text_not_in_database_file(base_env, gateway, clock):
    from awards_bot.app_core import BotRuntime
    from awards_bot.db import Database
    from awards_bot.config import load_settings
    from cryptography.fernet import Fernet

    base_env["REMINDER_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    settings = load_settings(base_env)
    db = Database(settings.database_path)
    try:
        rt = BotRuntime(settings, db, gateway, clock)
        secret_text = "FRASE-SINTETICA-SEGRETA-98765"
        await rt.processor.handle_message(
            make_event(
                update_id=1,
                chat_id=settings.source_group_id,
                message_id=10,
                date=ensure_utc(clock.now),
                user_id=501,
                command_text=f"/ricorda 1h {secret_text}",
            )
        )
    finally:
        db.close()
    raw = open(settings.database_path, "rb").read()
    assert secret_text.encode() not in raw
