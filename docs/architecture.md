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
            qd[["dead.letters<br/>failed 3 times"]]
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

1. `POST /sessions`: the API returns a job ID and says which file to attach.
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
| `job.events` | Workers | `job_id`, `stage`, `status`, optional `reason`, optional `files` (`clip`, `audio`, `transcript` keys) |

## Storage layout

Bucket `sessions`, one folder per job: `jobs/{job_id}/original.mp4`, `clip.mp4` (only when cut from a
full video; a pre-cut clip is used as supplied), `audio.flac` (16 kHz mono, for transcription),
`deepgram.json` (Deepgram's raw response, kept so turns can be rebuilt without a new paid call) and
`transcript.json`.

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
