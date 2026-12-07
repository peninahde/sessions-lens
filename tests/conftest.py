"""Shared fixtures. No test here reaches S3, RabbitMQ, Deepgram or OpenRouter."""

import httpx
import pytest

from common import storage
from tests.fakes import FakeHttp, FakeResponse, FakeS3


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
