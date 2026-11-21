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
