# sessions-lens usage

## Session excerpts

The three therapy session excerpts used for testing and the demo. The two depression
sessions share a topic, so their findings can be compared.

| Excerpt | YouTube URL | Start | Duration | Local file (in `samples/`, not in git) |
|---|---|---|---|---|
| Depression 1 | https://www.youtube.com/watch?v=8aDFvvjC6XM | 11:44 (704 s) | 5:39 (339 s) | `therapy_depression_11.44_17.23.mp4` |
| Depression 2 | https://www.youtube.com/watch?v=7LD8iC4NqXM | 1:28 (88 s) | 4:30 (270 s) | `therapy_depression_2_1.28-5.58.mp4` |
| Social anxiety | https://www.youtube.com/watch?v=4wT-sJ6gQ8o | 0:00 (0 s) | 3:37 (217 s) | `therapy_anxiety_00.00-3.37mp4.mp4` |

The full videos (`therapy_depression.mp4`, `therapy_depression_2.mp4`, `therapy_anxiety.mp4`)
are also in `samples/`, to test extracting an excerpt from a full video.

## Submitting sessions

`POST /sessions` always takes a list. Two media excerpts from the same video are two items.

```json
{"sessions": [
  {"title": "Depression 1", "youtube_url": "https://www.youtube.com/watch?v=8aDFvvjC6XM",
   "start_seconds": 704, "duration_seconds": 339, "source": "full_video"},
  {"title": "Social anxiety", "youtube_url": "https://www.youtube.com/watch?v=4wT-sJ6gQ8o",
   "start_seconds": 0, "duration_seconds": 217, "source": "clip"}
]}
```

Each media item's response says what to attach. Upload a local file to it:

```bash
curl -X PUT http://127.0.0.1:8000/jobs/<job_id>/media -F "file=@samples/therapy_anxiety_00.00-3.37mp4.mp4;type=video/mp4"
```

A transcript-only session uses `"source": "transcript"` with `turns` (`speaker`, `start`, `end`, `text`,
seconds from the excerpt start) and optional `roles` (`{"A": "client", "B": "therapist"}`).

## Requestly collection

`docs/requestly/` holds the requests in demo order. In Requestly: API Client, Import, choose both files
(`sessions-lens.postman_collection.json` and `sessions-lens.postman_environment.json`), then select the
"sessions-lens local" environment. It sets `base_url`, `alice_key`, `bob_key` and `job_id`; change `job_id`
to a job from your own library (`GET /sessions`). The media upload needs the excerpt file picked from
`samples/` in its file field.

## Test users

Requests need an `X-API-Key` header. The local defaults (set `API_USERS` in `.env` to change them):

| User | `X-API-Key` |
|---|---|
| alice | `alice-local-test-key` |
| bob | `bob-local-test-key` |

Each user sees only their own sessions; another user's job gets `403`.
`GET /jobs/<job_id>/clip-link?at=53` returns a time-limited link to the stored clip (owner only).
Run `uv run pytest` for the tests. They run offline in about two seconds: the API starts with a temporary database, and S3, RabbitMQ, FFmpeg, Deepgram and OpenRouter are faked, so no stack or API key is needed.
