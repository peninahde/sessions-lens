from types import SimpleNamespace

from common.rabbit import MAX_ATTEMPTS, attempt, failure


def delivery(count=None):
    """A stand-in for an incoming message; RabbitMQ adds x-delivery-count on redeliveries only."""
    return SimpleNamespace(headers={} if count is None else {"x-delivery-count": count})


def test_first_delivery_is_attempt_one_and_counts_up():
    assert attempt(delivery()) == 1
    assert attempt(delivery(1)) == 2
    assert attempt(delivery(2)) == 3


def test_early_failures_wait_for_redelivery_and_the_last_one_fails_the_job():
    status, reason = failure(delivery(), ValueError("boom"))
    assert (status, reason) == ("waiting", f"attempt 1 of {MAX_ATTEMPTS} failed: boom")
    assert failure(delivery(MAX_ATTEMPTS - 1), ValueError("boom"))[0] == "failed"
