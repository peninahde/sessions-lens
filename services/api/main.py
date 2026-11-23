import json
import os
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from common import rabbit

DB_PATH = os.environ.get("DB_PATH", "/data/sessions.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id         TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    stage      TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('waiting', 'running', 'finished', 'failed')),
    reason     TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def now() -> str:
    return datetime.now(UTC).isoformat()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ponytail: one connection, used only from the event loop thread (all routes are async).
    # isolation_level=None means each statement commits on its own.
    db = sqlite3.connect(DB_PATH, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(SCHEMA)

    connection = await rabbit.connect()
    channel = await connection.channel()
    await rabbit.declare_queues(channel)

    async def on_event(message) -> None:
        # Ack only after the row is updated; if the API crashes first, RabbitMQ redelivers.
        async with message.process():
            event = json.loads(message.body)
            db.execute(
                "UPDATE jobs SET stage = ?, status = ?, reason = ?, updated_at = ? WHERE id = ?",
                (event["stage"], event["status"], event.get("reason"), now(), event["job_id"]),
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


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/sessions", status_code=202)
async def submit_session(session: SessionIn, request: Request) -> dict:
    job_id = str(uuid.uuid4())
    timestamp = now()
    request.app.state.db.execute(
        "INSERT INTO jobs VALUES (?, ?, 'media', 'waiting', NULL, ?, ?)",
        (job_id, session.title, timestamp, timestamp),
    )
    await rabbit.publish(request.app.state.channel, rabbit.MEDIA_QUEUE, {"job_id": job_id})
    return {"job_id": job_id}


@app.get("/jobs/{job_id}")
async def get_job(job_id: str, request: Request) -> dict:
    row = request.app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    return dict(row)
