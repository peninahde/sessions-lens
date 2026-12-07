"""Shared fixtures. No test here reaches S3, RabbitMQ, Deepgram or OpenRouter."""

import httpx
import pytest

from common import storage
from tests.fakes import FakeConnection, FakeHttp, FakeResponse, FakeS3


@pytest.fixture
def s3(monkeypatch) -> FakeS3:
    """An in-memory S3 that the workers get from storage.client()."""
    fake = FakeS3()
    monkeypatch.setattr(storage, "client", lambda public=False: fake)
    return fake


@pytest.fixture
def http(monkeypatch) -> FakeHttp:
    """A fake HTTP client for the paid APIs; set http.response before the call."""
    fake = FakeHttp(FakeResponse(500, text="no response scripted"))
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test")
    return fake


KEYS = {"alice": "alice-local-test-key", "bob": "bob-local-test-key"}


@pytest.fixture
def api(s3, tmp_path, monkeypatch):
    """The real Session API, started with a temporary SQLite file, the fake S3 and a fake RabbitMQ.

    Yields (client, channel): channel.default_exchange.published lists queued messages, and
    channel.queues[...].consumer is the API's own handler for worker events and dead letters.
    """
    from fastapi.testclient import TestClient

    from common import rabbit
    from services.api import main

    connection = FakeConnection()

    async def connect():
        return connection

    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("API_USERS", ",".join(f"{name}:{key}" for name, key in KEYS.items()))
    monkeypatch.setattr(storage, "ensure_bucket", lambda: None)
    monkeypatch.setattr(rabbit, "connect", connect)
    with TestClient(main.app) as client:
        yield client, connection.fake_channel
