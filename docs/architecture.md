# sessions-lens architecture

```mermaid
flowchart LR
    user(["Requestly<br/>2 test users<br/>X-API-Key header"])

    subgraph compose["Docker Compose"]
        api["Session API<br/>FastAPI"]
        db[("SQLite<br/>users, jobs, job_stages<br/>named volume")]

        subgraph rabbit["RabbitMQ - durable queues, persistent messages"]
            qm[["media"]]
            qt[["transcribe"]]
            qa[["analyze"]]
            qe[["job.events"]]
            qd[["dead.letters<br/>3 failed attempts"]]
        end

        mw["Media worker<br/>FFmpeg"]
        tw["Transcription worker"]
        aw["Analysis worker<br/>citation check"]
        s3[("SeaweedFS S3<br/>bucket: sessions<br/>named volume")]
    end

    dg["Deepgram"]
    llm["LLM via OpenRouter"]
    nr["New Relic"]

    user -->|"HTTP requests"| api
    api --> db
    api -->|"media uploaded"| qm
    api -->|"roles confirmed or<br/>transcript uploaded"| qa
    qm --> mw
    mw -->|"clip + audio ready"| qt
    qt --> tw
    qa --> aw
    tw <-->|"audio, then turns"| dg
    aw <-->|"exchanges, then findings"| llm
    mw -->|"progress"| qe
    tw -->|"progress"| qe
    aw -->|"progress"| qe
    qe --> api
    qm -. "after 3 failures" .-> qd
    qt -. "after 3 failures" .-> qd
    qa -. "after 3 failures" .-> qd

    api <-->|"originals, clip links"| s3
    mw <-->|"clip, audio"| s3
    tw <-->|"transcripts"| s3
    aw <-->|"analyses"| s3

    compose -. "OpenTelemetry traces<br/>job ID on every stage" .-> nr
```

## One job, start to finish

1. `POST /sessions` with `{"sessions": [...]}` (1 to 20 items): each valid item gets its own job ID at
   once and media items say which file to attach; an invalid item gets an error with its index and title,
   and the valid items are still processed. `GET /sessions` lists the library, newest first.
2. `PUT /jobs/{id}/media`: the original goes to SeaweedFS, and a message goes to `media`.
3. The media worker cuts the excerpt and extracts the audio, saves both, and sends a message to `transcribe`.
4. The transcription worker sends the audio to Deepgram and saves the turns. The job waits for roles.
5. `POST /jobs/{id}/roles`: a message goes to `analyze`, even if the analysis worker is offline.
6. The analysis worker gets findings from the LLM, drops items with bad citations, and saves the result.
7. `GET /jobs/{id}/result`: quotes and play links are built from the stored transcript.

Workers report every stage on `job.events`. Only the API writes to SQLite.
Messages carry the job ID, storage locations and trace context. They never contain keys or transcript text.

## Job stages

A job has one current stage and a status (`waiting`, `running`, `finished`, `failed`, with a reason on failure).

| Stage | Waiting means | Moves on when |
|---|---|---|
| `upload` | The API told the user which file to attach | `PUT /jobs/{id}/media` stores the original in S3 |
| `media` | The job is on the `media` queue | The media worker saved the clip and audio |
| `transcription` | The job is on the `transcribe` queue | The transcription worker saved the turns |
| `roles` | The transcript is readable; the owner must confirm who is client and therapist | `POST /jobs/{id}/roles` queues the job on `analyze` |
| `analysis` | The job is on the `analyze` queue (kept there even if no analysis worker runs) | The analysis worker saved the result |

## Messages

All messages are JSON, persistent, on durable queues. They carry IDs and storage locations only.

| Queue | Sender | Body |
|---|---|---|
| `media` | API | `job_id`, `original_key`, `source` (`full_video` or `clip`), `start_seconds`, `duration_seconds` |
| `transcribe` | Media worker | `job_id`, `audio_key` |
| `analyze` | API | `job_id`, `transcript_key`, `roles` (speaker label → `client` or `therapist`) |
| `job.events` | Workers | `job_id`, `stage`, `status`, optional `reason`, optional `files` (`clip`, `audio`, `transcript`, `analysis` keys), optional `at` (worker clock) |

## Storage layout

Bucket `sessions`, one folder per job: `jobs/{job_id}/original.mp4`, `clip.mp4` (only when cut from a
full video; a pre-cut clip is used as supplied), `audio.flac` (16 kHz mono, for transcription),
`deepgram.json` (Deepgram's raw response, kept so turns can be rebuilt without a new paid call),
`transcript.json` and `analysis.json` (checked findings, questions, rejected items, model used).

## Transcript turns

Deepgram (`nova-3`, speaker separation on) returns utterances split at pauses. Consecutive utterances
of the same speaker are merged into one turn: `{id: "t1", speaker: "speaker_0", start, end, text}`.
Times are seconds from the start of the excerpt; the YouTube moment is `start_seconds + start`.
`GET /jobs/{id}/transcript` returns the turns as soon as they are stored.

## Transcript-only sessions and roles

`POST /sessions` with `source: "transcript"` carries the turns as JSON (`speaker`, `start`, `end`,
`text`, times in seconds from the excerpt start) and optionally `roles`. The API checks the turns
(not empty, end after start, inside the excerpt, in time order), numbers them `t1, t2, ...` and stores
`transcript.json` in the same format Deepgram jobs produce; media and transcription are skipped.
With roles the job goes straight to `analysis`, without it waits at `roles` like a Deepgram job.

Role rules: every speaker label in the transcript gets `client` or `therapist`, several labels may
share a role (fixes a speaker that Deepgram split in two), and both roles must be present.
Roles travel in the `analyze` message because workers do not read SQLite.
For a transcript-only session, playback links open YouTube at `start_seconds + turn start`.

## Analysis and the citation check

The analysis worker formats the transcript as numbered exchanges (`[t4] CLIENT: ...`) and makes one
call to an LLM through OpenRouter (`ANALYSIS_MODEL`, default `openrouter/free`; the answering model is
recorded). The prompt is `services/analysis/prompt.md`. A JSON schema (structured output) fixes the
answer's shape: findings `{topic, feeling, detail, client_turn_ids}` with `feeling` from a fixed list
(including `mixed` and `unclear`), up to three questions `{question, reason, client_turn_ids}`, and an
`enough_evidence` flag with a note.

Before anything is saved, the citation check rejects an item that cites no client turn, cites an ID
missing from this session, or uses a therapist turn as client evidence; the reason is kept and valid
items from the same answer survive. `tests/test_citations.py` runs the same check on a prepared,
fictional answer without model calls.

`GET /jobs/{id}/result` builds every quote, speaker, time and YouTube link from the stored transcript
(the model only supplies turn IDs) and groups mentions by topic in time order, so a change of feeling
stays visible. `analysis_queued_at` (API) and `analysis_started_at` (worker clock) show how long a job
waited for the analysis worker.

## Users and access

Two test users (`alice`, `bob`) come from one setting, `API_USERS=name:key,name:key`, and are written
to the `users` table at API startup; only a SHA-256 hash of each key is stored. Every route except
`/health` needs the key in an `X-API-Key` header (`401` if it is missing or wrong, with one message
for both). The check is a dependency on the router, so a new route cannot forget it.

Each job records its `owner`. Every `/jobs/{id}/...` route gets the job through one function that
returns `404` for an unknown job and `403` for another user's job, and `GET /sessions` lists only the
caller's own. `tests/test_access.py` checks that every job route is in its access table and that user 2
is denied on all of them. Workers and queues never see users: messages carry only the job ID.

`GET /jobs/{id}/clip-link[?at=SECONDS]` returns a signed SeaweedFS link to the stored clip that works for
`CLIP_LINK_SECONDS` (default 600) and then answers `403 Request has expired`. The link is signed for the
public address (`S3_PUBLIC_ENDPOINT`, 127.0.0.1:8333) because the signature covers the host name; `?at=`
adds `#t=SECONDS`, so a browser starts playing at that moment of the excerpt. The link appears only in the
response to the owner and is never logged. Transcript-only sessions have no stored clip (`409`).
In a result, each quote of a media session carries `stored_clip_link`, a path to request a fresh link.

## Tracing (OpenTelemetry)

Each service runs the OpenTelemetry SDK (`common/tracing.py`) and sends spans over OTLP/HTTP to New Relic when `NEW_RELIC_LICENSE_KEY` is set. With `TRACE_CONSOLE=1` spans are also printed to the service log, which is how the traces were checked locally. With neither, spans are created and dropped.

- **Context travels in the message headers.** `rabbit.publish` copies the active span's W3C `traceparent` into the RabbitMQ message headers (not the JSON body), and each worker starts its span as a child of it. So a job's stages chained by messages form one trace.
- **Spans:** `job.submit` (API, starts the job's first trace and stores its `traceparent` in `jobs.trace_parent`), `media.upload` (API, joins that trace), `media.process`, `transcription.process`, `analysis.process` (workers, with queue name, attempt number and cache hit/miss), and `roles.confirm`.
- **The roles confirmation** is a new API request after a human pause, so it starts a **new trace linked** to the job's first trace through the stored `traceparent`. The analysis stage then continues in that new trace. For a transcript submitted with roles, analysis stays in the submit trace.
- **Names in New Relic.** New Relic names a trace after the HTTP request that started it, so the API's first spans carry `http.request.method` and `http.route` (`POST /sessions`, `POST /jobs/{job_id}/roles`). Queue consumer spans carry the standard `messaging.system`, `messaging.destination.name` and `messaging.operation` attributes, so they are named after the queue.
- **Job ID on every span** as `job.id`, so one job is found across traces with a query such as `FROM Span SELECT * WHERE job.id = '<id>'` in New Relic. The analysis message also carries `queued_at`, and its span records `queued_at`, `started_at` (the worker's clock) and `queue_wait_seconds` directly, so the wait is visible without subtracting (also stored in `analysis_queued_at` / `analysis_started_at`, readable with `GET /jobs/{id}`).
- **Nothing private in spans:** only ids, queue names, attempt numbers, stage, source and cache result. Failures are recorded by exception class, never by message, because messages can quote response bodies. API keys, transcripts and clip links never reach a span.
- A failed attempt leaves an error span per attempt, so retries and the final dead-letter are visible. A broken exporter or missing key never stops a job.
- Not covered: spans inside the Deepgram and model HTTP calls, and spans for the `job.events` consumer.

## Caching

The two paid steps are cached, so the same input with the same settings never costs a second call. Each worker checks the cache itself, because it is the only service that knows the settings.

| Cache | Key (SHA-256 of) | Entry | A hit skips |
|---|---|---|---|
| `cache/transcripts/<key>.json` | the audio bytes about to be sent, plus the Deepgram options | raw Deepgram response and the turns | the Deepgram call |
| `cache/analyses/<key>.json` | transcript turns, confirmed roles, prompt text, model name, answer schema | the citation-checked analysis | the model call and the check |

- Entries live in the same S3 bucket and named volume, so they survive `docker compose down`. They are written only after the whole step worked. An unreadable entry counts as a miss and is overwritten; S3 being down fails the attempt, so the retry logic handles it.
- A resubmission is a new job with its own ID, trace and library entry. Its media stage runs again (FFmpeg is local and free); its transcription stage then hits the cache if the audio is identical.
- Changing only the roles or the prompt changes the analysis key but not the audio, so the transcript is reused and only the analysis runs again.
- Each worker adds `cache: hit|miss` to its `finished` event; the API stores it in `jobs.cache` and `GET /jobs/{id}` shows it, e.g. `{"transcription": "hit", "analysis": "miss"}`. Worker logs say `cache hit` or `cache miss, 1 model call` / `1 Deepgram call`.
- The key uses the configured model name. With a router such as `openrouter/free` the model that answers can differ between calls; a hit returns whichever model answered first (recorded in the result's `model`).
- Entries are shared by content, not by user: a hit requires the exact same audio or transcript, and results are still read only through the owner-checked job routes. There is no eviction.
- Two identical jobs running at the same moment can both miss and both pay for a call.
- The `cache` column was added with a small startup migration (`ALTER TABLE ... ADD COLUMN` if it is missing), so existing databases keep their data.

## Review marks

The reviewer records their own judgement next to the model's: `PUT /jobs/{id}/marks/{item_id}` with `{"verdict": "agree|disagree|unsure", "note": "..."}`, `DELETE` to remove it.

- **What can be marked:** a finding (`f0`, `f1`, ...), a question (`q0`, ...) or any quote by its transcript turn ID (`t3`). Finding and question IDs are their positions in the job's checked analysis, which never changes for a job, so a mark cannot end up on the wrong item. Marking a finding does not mark the quotes it cites, and the reverse.
- **Where they show:** `mark` appears on every mention, question and quote in `/result` and `/search`, and on every turn in `/transcript`. It is `null` when unmarked.
- **Storage:** a `marks` table in SQLite (job, item, verdict, note, time), one mark per item, written only by the API. The note is never logged. Marks are checked against the job's own analysis or transcript (404 for an unknown ID, 409 if that part is not ready) and sit behind the same owner check as every job route.
- **Reruns:** analysis is never re-run inside a job, so marks stay as long as the job exists. Submitting the excerpt again with other roles or a new prompt is a new job; its marks start empty.

## Topic search

`GET /search?q=work[&feeling=sad]` (or `?feeling=sad` alone) finds examples of a topic across the caller's own finished sessions.

- It scans on request: the API loads each of the caller's finished sessions (`analysis.json` plus the transcript from S3), builds the same result as `/jobs/{id}/result`, and matches the query (case-insensitive) against the topic name, and otherwise against each mention's feeling and detail sentence. The model names the same subject differently in different sessions ("oversleeping" in one, "socializing with friends" in another, both guilty), so matching topic names alone would find nothing across them. Each hit has `matched_in` (topic, feeling or detail); topic matches come first. `feeling` alone, with no `q`, lists every mention of that feeling. No index, so nothing can go stale when an analysis is re-run.
- Each hit carries the session title and job ID, the topic, its feelings and the mentions with quote, times, YouTube link and stored-clip link. The optional `feeling` keeps only mentions with that feeling.
- The query starts from `WHERE owner = caller`, so another user's sessions are never read. One unreadable session is skipped and counted in `sessions_skipped` instead of failing the search.
- Trade-off: cost grows with the number of sessions (S3 reads per search). If a library got large, the next step would be a topics table filled when analysis finishes.

## Failures, retries and dead letters

- The three work queues (`media`, `transcribe`, `analyze`) are **quorum queues** with a delivery limit, so RabbitMQ itself counts attempts. `job.events` and `dead.letters` stay classic queues.
- A worker that fails an attempt reports the reason on `job.events` and rejects the message **with requeue**. Before the last attempt the job's status is `waiting` with the reason ("attempt 1 of 3 failed: ..."); on attempt 3 it is `failed`.
- A crash counts too: if a worker container dies mid-job, RabbitMQ redelivers, and that delivery is counted. A message that always kills its worker cannot loop forever.
- After 3 deliveries RabbitMQ moves the message to `dead.letters` (dead-letter exchange `""`, routing key `dead.letters`). The Session API consumes that queue and marks the job `failed` ("gave up at media after 3 attempts") if the job isn't already finished. Only the API writes SQLite.
- The delivery limit counts *re*deliveries, so it is set to 2 to allow 3 attempts in total.
- If RabbitMQ does not take a message the API sends, the job is never left looking queued. A failed upload hand-off puts the job back to `upload, waiting` (upload again to retry, 503). A failed analysis hand-off puts it back to `roles, waiting` with the reason (confirm the roles again to retry, 503); a transcript submitted with roles is still created, at that stage, with the reason in its result.
- A cache entry that is valid JSON but not the shape the worker needs counts as a miss and is overwritten. A paid API reply that is not JSON fails the attempt with a clear reason.
- Retries are immediate (no backoff) and every error is retried, including ones that can never succeed. Replaying a dead job is not built; the message can be inspected in the RabbitMQ admin page.
- Changing a queue's type or arguments is not allowed on an existing queue: delete the queue (`rabbitmqctl delete_queue`) with its users stopped, then start the stack.
