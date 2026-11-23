import asyncio
import json
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, HttpUrl, ValidationError, model_validator

from common import rabbit, storage
from services.api.results import build_result
from services.api.transcripts import check_roles, number_turns

DB_PATH = os.environ.get("DB_PATH", "/data/sessions.db")
MAX_UPLOAD_BYTES = 1024**3  # 1 GiB; the full sample videos are under 100 MB
MAX_BATCH = 20  # sessions per POST /sessions

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    youtube_url      TEXT NOT NULL,
    start_seconds    REAL NOT NULL,  -- where the excerpt starts in the YouTube video
    duration_seconds REAL NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('full_video', 'clip', 'transcript')),
    stage            TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('waiting', 'running', 'finished', 'failed')),
    reason           TEXT,
    original_key     TEXT,           -- storage locations in the S3 bucket
    clip_key         TEXT,
    audio_key        TEXT,
    transcript_key   TEXT,
    roles            TEXT,           -- JSON map of speaker label to 'client' or 'therapist'
    analysis_key     TEXT,
    analysis_queued_at  TEXT,        -- when the job was put on the analyze queue
    analysis_started_at TEXT,        -- when the analysis worker took it (worker's clock)
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
)
"""

ATTACH_HINT = {
    "full_video": "Attach the full video; the media worker cuts the excerpt from it.",
    "clip": "Attach the pre-cut clip of exactly this excerpt; it is used as supplied.",
}


def now() -> str:
    return datetime.now(UTC).isoformat()


Role = Literal["client", "therapist"]


async def read_json(key: str):
    body = await asyncio.to_thread(
        lambda: storage.client().get_object(Bucket=storage.BUCKET, Key=key)["Body"].read()
    )
    return json.loads(body)



async def save_transcript(job_id: str, turns: list[dict]) -> str:
    key = storage.job_key(job_id, "transcript.json")
    await asyncio.to_thread(
        storage.client().put_object, Bucket=storage.BUCKET, Key=key,
        Body=json.dumps(turns).encode(), ContentType="application/json",
    )
    return key


async def queue_analysis(request: Request, job_id: str, transcript_key: str, roles: dict) -> None:
    """Hand the job to the analysis worker. The durable queue keeps it until a worker takes it,
    even if no analysis worker is running right now."""
    await rabbit.publish(request.app.state.channel, rabbit.ANALYZE_QUEUE, {
        "job_id": job_id, "transcript_key": transcript_key, "roles": roles,
    })
    request.app.state.db.execute(
        "UPDATE jobs SET analysis_queued_at = ? WHERE id = ?", (now(), job_id)
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ponytail: one connection, used only from the event loop thread (all routes are async).
    # isolation_level=None means each statement commits on its own.
    db = sqlite3.connect(DB_PATH, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(SCHEMA)

    await asyncio.to_thread(storage.ensure_bucket)

    connection = await rabbit.connect()
    channel = await connection.channel()
    await rabbit.declare_queues(channel)

    async def on_event(message) -> None:
        # Ack only after the row is updated; if the API crashes first, RabbitMQ redelivers.
        async with message.process():
            event = json.loads(message.body)
            files = event.get("files", {})
            db.execute(
                """UPDATE jobs SET stage = ?, status = ?, reason = ?, updated_at = ?,
                       clip_key = COALESCE(?, clip_key), audio_key = COALESCE(?, audio_key),
                       transcript_key = COALESCE(?, transcript_key),
                       analysis_key = COALESCE(?, analysis_key)
                   WHERE id = ?""",
                (event["stage"], event["status"], event.get("reason"), now(),
                 files.get("clip"), files.get("audio"), files.get("transcript"),
                 files.get("analysis"), event["job_id"]),
            )
            if event["stage"] == "analysis" and event["status"] == "running":
                db.execute("UPDATE jobs SET analysis_started_at = ? WHERE id = ?",
                           (event.get("at") or now(), event["job_id"]))

    events = await channel.get_queue(rabbit.EVENTS_QUEUE)
    await events.consume(on_event)

    app.state.db = db
    app.state.channel = channel
    yield
    await connection.close()
    db.close()


app = FastAPI(title="sessions-lens Session API", lifespan=lifespan)


class TurnIn(BaseModel):
    speaker: str = Field(min_length=1, max_length=50)
    start: float = Field(ge=0, description="Seconds from the start of the excerpt")
    end: float = Field(gt=0)
    text: str = Field(max_length=10_000)


class SessionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: HttpUrl
    start_seconds: float = Field(ge=0, description="Excerpt start in the YouTube video")
    duration_seconds: float = Field(gt=0, le=3600)
    source: Literal["full_video", "clip", "transcript"]
    # Only for source "transcript": the turns, and optionally the roles of their speakers.
    turns: list[TurnIn] | None = Field(default=None, max_length=5000)
    roles: dict[str, Role] | None = None

    @model_validator(mode="after")
    def turns_only_for_transcripts(self):
        if self.source == "transcript" and not self.turns:
            raise ValueError("a transcript session needs turns")
        if self.source != "transcript" and (self.turns or self.roles):
            raise ValueError("turns and roles are only for source 'transcript'; media gets roles later")
        return self


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


class BatchIn(BaseModel):
    # Items stay plain dicts here so one bad item does not reject the whole batch;
    # each one is validated on its own below.
    sessions: list[dict] = Field(min_length=1, max_length=MAX_BATCH)


def validation_message(error: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in e['loc']) or 'session'}: {e['msg']}" for e in error.errors()
    )


@app.post("/sessions")
async def submit_sessions(batch: BatchIn, request: Request) -> JSONResponse:
    """Submit one or more titled sessions. Every valid item gets its own job ID right away;
    an invalid item gets an error with its position, and the valid ones are still processed."""
    results = []
    for index, item in enumerate(batch.sessions):
        title = item.get("title")
        try:
            session = SessionIn.model_validate(item)
            created = await create_job(session, request)
        except ValidationError as error:
            results.append({"index": index, "title": title, "error": validation_message(error)})
        except ValueError as error:
            results.append({"index": index, "title": title, "error": str(error)})
        else:
            results.append({"index": index, "title": session.title, **created})
    accepted = sum("job_id" in result for result in results)
    return JSONResponse(
        status_code=202 if accepted else 422,
        content={"accepted": accepted, "rejected": len(results) - accepted, "sessions": results},
    )


async def create_job(session: SessionIn, request: Request) -> dict:
    job_id = str(uuid.uuid4())
    timestamp = now()
    if session.source == "transcript":
        return await submit_transcript(session, job_id, timestamp, request)
    request.app.state.db.execute(
        """INSERT INTO jobs (id, title, youtube_url, start_seconds, duration_seconds, source,
                             stage, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'upload', 'waiting', ?, ?)""",
        (job_id, session.title, str(session.youtube_url), session.start_seconds,
         session.duration_seconds, session.source, timestamp, timestamp),
    )
    return {
        "job_id": job_id,
        "stage": "upload",
        "status": "waiting",
        "attach": ATTACH_HINT[session.source],
        "upload_to": f"PUT /jobs/{job_id}/media (multipart form field 'file')",
    }


async def submit_transcript(session: SessionIn, job_id: str, timestamp: str, request: Request) -> dict:
    """A session given as timestamped turns skips media and transcription.

    With roles it goes straight to analysis; without, it waits for roles like a Deepgram job.
    Raises ValueError for turns or roles that do not pass the checks.
    """
    turns = number_turns([t.model_dump() for t in session.turns], session.duration_seconds)
    if session.roles:
        check_roles(session.roles, turns)

    transcript_key = await save_transcript(job_id, turns)
    stage = "analysis" if session.roles else "roles"
    request.app.state.db.execute(
        """INSERT INTO jobs (id, title, youtube_url, start_seconds, duration_seconds, source,
                             stage, status, transcript_key, roles, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 'transcript', ?, 'waiting', ?, ?, ?, ?)""",
        (job_id, session.title, str(session.youtube_url), session.start_seconds,
         session.duration_seconds, stage, transcript_key,
         json.dumps(session.roles) if session.roles else None, timestamp, timestamp),
    )
    if session.roles:
        await queue_analysis(request, job_id, transcript_key, session.roles)
    return {"job_id": job_id, "turns": len(turns), "stage": stage, "status": "waiting"}


@app.get("/sessions")
async def list_sessions(request: Request) -> dict:
    """The session library, newest first. ponytail: lists every job until users exist,
    then only the caller's own; no pagination until there are enough sessions to need it."""
    rows = request.app.state.db.execute(
        "SELECT id, title, source, stage, status, reason, created_at, updated_at "
        "FROM jobs ORDER BY created_at DESC"
    ).fetchall()
    return {"sessions": [{"job_id": row["id"], **{k: row[k] for k in row.keys() if k != "id"}} for row in rows]}


@app.post("/jobs/{job_id}/roles", status_code=202)
async def confirm_roles(job_id: str, roles: dict[str, Role], request: Request) -> dict:
    """The owner says which speaker label is the client and which the therapist.

    Body example: {"speaker_0": "therapist", "speaker_1": "client"}
    """
    db = request.app.state.db
    row = db.execute("SELECT stage, status, transcript_key FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    if (row["stage"], row["status"]) != ("roles", "waiting"):
        raise HTTPException(
            status_code=409,
            detail=f"roles can only be confirmed while the job waits for them (now {row['stage']}, {row['status']})",
        )
    try:
        check_roles(roles, await read_json(row["transcript_key"]))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    # Claim the change in one statement, so two confirmations cannot both queue analysis.
    claimed = db.execute(
        "UPDATE jobs SET stage = 'analysis', status = 'waiting', roles = ?, updated_at = ? "
        "WHERE id = ? AND stage = 'roles' AND status = 'waiting'",
        (json.dumps(roles), now(), job_id),
    ).rowcount
    if not claimed:
        raise HTTPException(status_code=409, detail="roles were already confirmed")
    await queue_analysis(request, job_id, row["transcript_key"], roles)
    return {"job_id": job_id, "stage": "analysis", "status": "waiting"}


@app.put("/jobs/{job_id}/media", status_code=202)
async def upload_media(job_id: str, file: UploadFile, request: Request) -> dict:
    db = request.app.state.db
    if not (file.content_type or "").startswith(("video/", "audio/")):
        raise HTTPException(status_code=415, detail="attach a video or audio file")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file is larger than 1 GiB")

    # Claim the upload in one statement, so two uploads for the same job cannot both pass.
    claimed = db.execute(
        "UPDATE jobs SET status = 'running', updated_at = ? "
        "WHERE id = ? AND stage = 'upload' AND status = 'waiting'",
        (now(), job_id),
    ).rowcount
    job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if not claimed:
        raise HTTPException(status_code=409, detail="this job already has its media")

    key = storage.job_key(job_id, "original.mp4")
    try:
        await asyncio.to_thread(storage.client().upload_fileobj, file.file, storage.BUCKET, key)
    except Exception:
        # Put the job back so the user can retry the upload.
        db.execute("UPDATE jobs SET status = 'waiting', updated_at = ? WHERE id = ?", (now(), job_id))
        raise HTTPException(status_code=502, detail="could not store the file, try again")

    db.execute(
        "UPDATE jobs SET stage = 'media', status = 'waiting', original_key = ?, updated_at = ? "
        "WHERE id = ?",
        (key, now(), job_id),
    )
    await rabbit.publish(request.app.state.channel, rabbit.MEDIA_QUEUE, {
        "job_id": job_id,
        "original_key": key,
        "source": job["source"],
        "start_seconds": job["start_seconds"],
        "duration_seconds": job["duration_seconds"],
    })
    return {"job_id": job_id, "stage": "media", "status": "waiting"}


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request) -> dict:
    row = request.app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    job = dict(row)
    job["roles"] = json.loads(job["roles"]) if job["roles"] else None
    return job


@app.get("/jobs/{job_id}/transcript")
async def get_transcript(job_id: str, request: Request) -> dict:
    row = request.app.state.db.execute(
        "SELECT stage, status, transcript_key FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    if row["transcript_key"] is None:
        raise HTTPException(
            status_code=409,
            detail=f"transcript not ready yet (stage {row['stage']}, {row['status']})",
        )
    return {"job_id": job_id, "turns": await read_json(row["transcript_key"])}


@app.get("/jobs/{job_id}/result")
async def get_result(job_id: str, request: Request) -> dict:
    row = request.app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    if row["analysis_key"] is None:
        detail = f"result not ready yet (stage {row['stage']}, {row['status']})"
        if row["status"] == "failed":
            detail = f"the job failed at {row['stage']}: {row['reason']}"
        raise HTTPException(status_code=409, detail=detail)
    analysis, turns = await asyncio.gather(read_json(row["analysis_key"]), read_json(row["transcript_key"]))
    return {
        "job_id": job_id,
        "title": row["title"],
        **build_result(analysis, turns, json.loads(row["roles"]), row["youtube_url"], row["start_seconds"]),
    }
