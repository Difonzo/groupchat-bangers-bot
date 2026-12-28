from __future__ import annotations

import logging

from awards_bot.logging_setup import SecretRedactionFilter, configure_logging


def test_logging_redaction_filter_scrubs_secrets():
    secret = "111111:SUPER-SEGRETO"
    log_filter = SecretRedactionFilter([secret, "altra-stringa-sensibile"])
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "errore con %s e %s",
        (secret, {"k": "altra-stringa-sensibile"}),
        None,
    )
    assert log_filter.filter(record) is True
    assert secret not in record.msg
    assert secret not in str(record.args)
    assert "[REDACTED]" in str(record.args)
    assert "altra-stringa-sensibile" not in str(record.args)


def test_configure_logging_forces_noisy_loggers_to_critical():
    configure_logging("DEBUG", ["segreto"])
    for name in ("httpx", "httpcore", "telegram", "telegram.ext"):
        assert logging.getLogger(name).level == logging.CRITICAL
    assert logging.getLogger().level == logging.DEBUG
