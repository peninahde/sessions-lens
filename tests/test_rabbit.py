from types import SimpleNamespace

import pytest

from common.rabbit import MAX_ATTEMPTS, attempt, failure


def delivery(count=None):
    """A stand-in for an incoming message; RabbitMQ adds x-delivery-count on redeliveries only."""
    return SimpleNamespace(headers={} if count is None else {"x-delivery-count": count})


@pytest.mark.parametrize("count,expected", [(None, 1), (1, 2), (2, 3)])
def test_the_attempt_number_comes_from_the_redelivery_count(count, expected):
    assert attempt(delivery(count)) == expected


@pytest.mark.parametrize("count,status", [
    (None, "waiting"),               # attempt 1: wait for redelivery
    (MAX_ATTEMPTS - 2, "waiting"),
    (MAX_ATTEMPTS - 1, "failed"),    # the last attempt is a real failure
])
def test_only_the_last_attempt_fails_the_job(count, status):
    assert failure(delivery(count), ValueError("boom"))[0] == status


def test_the_failure_reason_names_the_attempt_and_the_error():
    assert failure(delivery(), ValueError("boom"))[1] == f"attempt 1 of {MAX_ATTEMPTS} failed: boom"
