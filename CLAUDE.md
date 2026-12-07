# Rules for sessions-lens

## Tests

- Use pytest, never unittest. Tests live in `tests/` and run with `uv run pytest`.
- Never call a real outside service in a test. Shared fakes are in `tests/fakes.py` and `tests/conftest.py`:
  `s3` (in-memory S3), `http` (Deepgram and OpenRouter), `api` (the real Session API with a temporary
  SQLite file and a fake RabbitMQ). FFmpeg is faked in `tests/test_media.py`. No stack, network or API key.
- Swap dependencies with `monkeypatch` in the test. Do not change program code just to make it testable.
- Tests must be fast: the whole suite runs in about two seconds. No sleeps, no real containers or downloads.
- Test logic that can break and the edge cases that matter: wrong types, missing or damaged files, a service
  that is down partway through, retries and dead letters. Do not test trivial things.
- Any status the program reports (job stage and status, cache hit or miss, reasons) must stay true when a step
  fails partway. Write a test that makes the step fail and checks the reported state.
- Repeated setup goes in a `@pytest.fixture` or a small helper, not copied into each test.
- When a test would check the same thing with more than two inputs, use `@pytest.mark.parametrize`.
- Only fictional text in tests and fixtures. Never real session transcripts.
