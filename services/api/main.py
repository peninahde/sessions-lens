import asyncio
import json
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field, HttpUrl

from common import rabbit, storage

DB_PATH = os.environ.get("DB_PATH", "/data/sessions.db")
MAX_UPLOAD_BYTES = 1024**3  # 1 GiB; the full sample videos are under 100 MB

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    youtube_url      TEXT NOT NULL,
    start_seconds    REAL NOT NULL,  -- where the excerpt starts in the YouTube video
    duration_seconds REAL NOT NULL,
    source           TEXT NOT NULL CHECK (source IN ('full_video', 'clip')),
    stage            TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('waiting', 'running', 'finished', 'failed')),
    reason           TEXT,
    original_key     TEXT,           -- storage locations in the S3 bucket
    clip_key         TEXT,
    audio_key        TEXT,
    transcript_key   TEXT,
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
                       transcript_key = COALESCE(?, transcript_key)
                   WHERE id = ?""",
                (event["stage"], event["status"], event.get("reason"), now(),
                 files.get("clip"), files.get("audio"), files.get("transcript"), event["job_id"]),
            )

    events = await channel.get_queue(rabbit.EVENTS_QUEUE)
    await events.consume(on_event)

    app.state.db = db
    app.state.channel = channel
    yield
    await connection.close()
    db.close()


app = FastAPI(title="sessions-lens Session API", lifespan=lifespan)


class SessionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: HttpUrl
    start_seconds: float = Field(ge=0, description="Excerpt start in the YouTube video")
    duration_seconds: float = Field(gt=0, le=3600)
    source: Literal["full_video", "clip"]


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/sessions", status_code=202)
async def submit_session(session: SessionIn, request: Request) -> dict:
    job_id = str(uuid.uuid4())
    timestamp = now()
    request.app.state.db.execute(
        """INSERT INTO jobs (id, title, youtube_url, start_seconds, duration_seconds, source,
                             stage, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'upload', 'waiting', ?, ?)""",
        (job_id, session.title, str(session.youtube_url), session.start_seconds,
         session.duration_seconds, session.source, timestamp, timestamp),
    )
    return {
        "job_id": job_id,
        "attach": ATTACH_HINT[session.source],
        "upload_to": f"PUT /jobs/{job_id}/media (multipart form field 'file')",
    }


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
    return dict(row)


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
    body = await asyncio.to_thread(
        lambda: storage.client().get_object(Bucket=storage.BUCKET, Key=row["transcript_key"])["Body"].read()
    )
    return {"job_id": job_id, "turns": json.loads(body)}
