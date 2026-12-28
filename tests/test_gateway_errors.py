from __future__ import annotations

from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TimedOut

from awards_bot.gateway import _map_error


def test_bad_request_is_not_retryable_even_if_it_subclasses_network_error():
    error = _map_error(BadRequest("Bad Request: MESSAGE_ID_INVALID"))
    assert error.code == "not_forwardable"
    assert error.retryable is False


def test_bad_request_generic_is_not_retryable():
    error = _map_error(BadRequest("Bad Request: chat not found"))
    assert error.code == "bad_request"
    assert error.retryable is False


def test_poll_already_closed_mapping():
    error = _map_error(BadRequest("Bad Request: poll has already been closed"))
    assert error.code == "already_closed"
    assert error.retryable is False


def test_true_network_and_retry_errors_are_retryable():
    assert _map_error(TimedOut("timeout")).retryable is True
    assert _map_error(NetworkError("rete")).code == "network"
    retry = _map_error(RetryAfter(retry_after=3))
    assert retry.code == "retry_after"
    assert retry.retryable is True


def test_forbidden_is_not_retryable():
    error = _map_error(Forbidden("Forbidden: bot was kicked"))
    assert error.code == "forbidden"
    assert error.retryable is False
