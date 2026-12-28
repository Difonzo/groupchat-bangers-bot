from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet

from awards_bot.logging_setup import SecretRedactionFilter, configure_logging
from awards_bot.security import (
    ReminderCryptoError,
    decrypt_text,
    encrypt_text,
    owner_hmac,
)


def test_encrypt_decrypt_roundtrip_and_ciphertext_hides_plaintext():
    key = Fernet.generate_key().decode()
    plaintext = "ricordati la partita di domani"
    token = encrypt_text(key, plaintext)
    assert plaintext not in token
    assert token != plaintext
    assert decrypt_text(key, token) == plaintext
    assert encrypt_text(key, plaintext) != token  # non deterministico


def test_decrypt_with_wrong_key_fails_without_plaintext():
    key1 = Fernet.generate_key().decode()
    key2 = Fernet.generate_key().decode()
    token = encrypt_text(key1, "testo sintetico")
    with pytest.raises(ReminderCryptoError) as excinfo:
        decrypt_text(key2, token)
    assert "testo sintetico" not in str(excinfo.value)


def test_owner_hmac_is_stable_and_context_specific():
    key = "synthetic-hmac-key-0123456789"
    a1 = owner_hmac(key, -1001, 42)
    a2 = owner_hmac(key, -1001, 42)
    assert a1 == a2
    assert a1 != owner_hmac(key, -1001, 43)
    assert a1 != owner_hmac(key, -1002, 42)
    assert a1 != owner_hmac("altra-chiave-sintetica-0123456789", -1001, 42)
    assert len(a1) == 64
    assert "42" not in a1[:2]


def test_logging_redaction_filter_scrubs_secrets():
    secret = "111111:SUPER-SEGRETO"
    log_filter = SecretRedactionFilter([secret, "hmac-key-segreta"])
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "errore con %s e %s",
        (secret, {"k": "hmac-key-segreta"}),
        None,
    )
    assert log_filter.filter(record) is True
    assert secret not in record.msg
    assert secret not in str(record.args)
    assert "[REDACTED]" in str(record.args)
    assert "hmac-key-segreta" not in str(record.args)


def test_configure_logging_forces_noisy_loggers_to_critical():
    configure_logging("DEBUG", ["segreto"])
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        assert logging.getLogger(name).level == logging.CRITICAL
    assert logging.getLogger().level == logging.DEBUG
