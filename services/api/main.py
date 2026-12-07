import asyncio
import json
import os
import re
import sqlite3
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Security, UploadFile
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field, HttpUrl, ValidationError, field_validator, model_validator

from common import rabbit, storage, tracing
from common.feelings import FEELINGS
from services.api.auth import hash_key, parse_users
from services.api.results import build_result, item_ids, search_topics
from services.api.transcripts import check_roles, number_turns

DB_PATH = os.environ.get("DB_PATH", "/data/sessions.db")
MAX_UPLOAD_BYTES = 1024**3  # 1 GiB; the full sample videos are under 100 MB
MAX_BATCH = 20  # sessions per POST /sessions
CLIP_LINK_SECONDS = int(os.environ.get("CLIP_LINK_SECONDS", "600"))  # how long a clip link works

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    name     TEXT PRIMARY KEY,
    key_hash TEXT NOT NULL UNIQUE    -- SHA-256 of the API key; the key itself is never stored
);
CREATE TABLE IF NOT EXISTS jobs (
    id               TEXT PRIMARY KEY,
    owner            TEXT NOT NULL REFERENCES users(name),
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
    trace_parent     TEXT,           -- W3C traceparent of the job's first trace (links later requests)
    cache            TEXT,           -- JSON: per stage, whether a paid call was skipped ("hit") or made ("miss")
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS marks (
    job_id     TEXT NOT NULL REFERENCES jobs(id),
    item_id    TEXT NOT NULL,        -- f0, f1, ... for findings and q0, q1, ... for questions
    verdict    TEXT NOT NULL CHECK (verdict IN ('agree', 'disagree', 'unsure')),
    note       TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (job_id, item_id)
);
"""

ATTACH_HINT = {
    "full_video": "Attach the full video; the media worker cuts the excerpt from it.",
    "clip": "Attach the pre-cut clip of exactly this excerpt; it is used as supplied.",
}


def now() -> str:
    return datetime.now(UTC).isoformat()


Role = Literal["client", "therapist"]


UNREADABLE = "a stored file of this session could not be read; try again later"


async def read_json(key: str):
    """A stored JSON file. If S3 cannot give it or it is not valid JSON, the request fails with 502."""
    try:
        body = await asyncio.to_thread(
            lambda: storage.client().get_object(Bucket=storage.BUCKET, Key=key)["Body"].read()
        )
        return json.loads(body)
    except (BotoCoreError, ClientError, ValueError) as error:  # ValueError covers bad JSON and bad UTF-8
        raise HTTPException(status_code=502, detail=UNREADABLE) from error


async def save_transcript(job_id: str, turns: list[dict]) -> str:
    key = storage.job_key(job_id, "transcript.json")
    await asyncio.to_thread(
        storage.client().put_object, Bucket=storage.BUCKET, Key=key,
        Body=json.dumps(turns).encode(), ContentType="application/json",
    )
    return key


class QueueError(Exception):
    """RabbitMQ did not take the message, so nothing was queued. The message is for the user."""


ANALYSIS_NOT_QUEUED = "could not queue the analysis (message broker unavailable); confirm the roles again to retry"


async def queue_analysis(request: Request, job_id: str, transcript_key: str, roles: dict) -> None:
    """Hand the job to the analysis worker. The durable queue keeps it until a worker takes it,
    even if no analysis worker is running right now.

    If RabbitMQ does not take the message, the job goes back to waiting for roles (so confirming
    them again retries) and QueueError is raised: it never shows "analysis waiting" with nothing queued.
    """
    queued_at = now()
    try:
        await rabbit.publish(request.app.state.channel, rabbit.ANALYZE_QUEUE, {
            "job_id": job_id, "transcript_key": transcript_key, "roles": roles, "queued_at": queued_at,
        })
    except Exception as error:
        request.app.state.db.execute(
            "UPDATE jobs SET stage = 'roles', status = 'waiting', reason = ?, updated_at = ? WHERE id = ?",
            (ANALYSIS_NOT_QUEUED, now(), job_id),
        )
        raise QueueError(ANALYSIS_NOT_QUEUED) from error
    request.app.state.db.execute(
        "UPDATE jobs SET analysis_queued_at = ? WHERE id = ?", (queued_at, job_id)
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ponytail: one connection, used only from the event loop thread (all routes and
    # dependencies are async). isolation_level=None means each statement commits on its own.
    tracing.setup("api")
    db = sqlite3.connect(DB_PATH, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    # Databases made before a column existed get it added; new ones already have it.
    existing = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
    for column in ("cache", "trace_parent"):
        if column not in existing:
            db.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")

    # The test users come from one setting. Starting again with a changed key replaces the hash.
    for name, key in parse_users(os.environ["API_USERS"]).items():
        db.execute(
            "INSERT INTO users (name, key_hash) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET key_hash = excluded.key_hash",
            (name, hash_key(key)),
        )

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
            if event.get("cache"):
                db.execute(
                    "UPDATE jobs SET cache = json_set(COALESCE(cache, '{}'), ?, ?) WHERE id = ?",
                    (f"$.{event['stage']}", event["cache"], event["job_id"]),
                )
            if event["stage"] == "analysis" and event["status"] == "running":
                db.execute("UPDATE jobs SET analysis_started_at = ? WHERE id = ?",
                           (event.get("at") or now(), event["job_id"]))

    async def on_dead_letter(message) -> None:
        # RabbitMQ moved this message here after MAX_ATTEMPTS failed deliveries. The API is the only
        # writer of the database, so it records the failure. A worker that failed normally already
        # reported its reason; one that kept crashing never did, so the reason is filled in here.
        async with message.process():
            job_id = json.loads(message.body)["job_id"]
            deaths = (message.headers or {}).get("x-death") or [{}]
            stage = rabbit.STAGE_OF_QUEUE.get(deaths[0].get("queue"), "unknown stage")
            print(f"job {job_id}: gave up at {stage} after {rabbit.MAX_ATTEMPTS} attempts", flush=True)
            db.execute(
                """UPDATE jobs SET status = 'failed', updated_at = ?,
                       reason = COALESCE(reason, ?)
                   WHERE id = ? AND status != 'finished'""",
                (now(), f"gave up at {stage} after {rabbit.MAX_ATTEMPTS} attempts", job_id),
            )

    events = await channel.get_queue(rabbit.EVENTS_QUEUE)
    await events.consume(on_event)
    dead = await channel.get_queue(rabbit.DEAD_QUEUE)
    await dead.consume(on_dead_letter)

    app.state.db = db
    app.state.channel = channel
    yield
    await connection.close()
    db.close()
    tracing.shutdown()


app = FastAPI(title="sessions-lens Session API", lifespan=lifespan)

# New Relic names a trace after the HTTP request that started it; without these attributes it shows
# "unknown". They describe the request each span really sits in.
HTTP_POST_SESSIONS = {"http.request.method": "POST", "http.route": "/sessions"}
HTTP_POST_ROLES = {"http.request.method": "POST", "http.route": "/jobs/{job_id}/roles"}

# Everything except /health needs a valid key. Putting the check on the router means a new route
# cannot forget it. The dependencies below are `async` on purpose: a plain `def` dependency would
# run in a worker thread, and the one SQLite connection must stay on the event loop thread.
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def current_user(request: Request, key: Annotated[str | None, Security(api_key_header)]) -> str:
    """Who is calling, from the X-API-Key header."""
    if key:
        row = request.app.state.db.execute(
            "SELECT name FROM users WHERE key_hash = ?", (hash_key(key),)
        ).fetchone()
        if row:
            return row["name"]
    # One message for "missing" and "wrong", so it never helps guess a key.
    raise HTTPException(status_code=401, detail="missing or invalid X-API-Key header")


User = Annotated[str, Depends(current_user)]


async def job_of_caller(job_id: str, request: Request, user: User) -> sqlite3.Row:
    """The one place that decides who may touch a job: every /jobs/{job_id}/... route uses it."""
    row = request.app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="job not found")
    if row["owner"] != user:
        raise HTTPException(status_code=403, detail="this session belongs to another user")
    return row


Job = Annotated[sqlite3.Row, Depends(job_of_caller)]

router = APIRouter(dependencies=[Depends(current_user)])


class TurnIn(BaseModel):
    speaker: str = Field(min_length=1, max_length=50)
    # strict: a number only, so true or "5" is rejected instead of read as 1 or 5.
    start: float = Field(ge=0, strict=True, description="Seconds from the start of the excerpt")
    end: float = Field(gt=0, strict=True)
    text: str = Field(max_length=10_000)


YOUTUBE_HOSTS = {"www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be"}


class SessionIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    youtube_url: HttpUrl
    start_seconds: float = Field(ge=0, strict=True, description="Excerpt start in the YouTube video")
    duration_seconds: float = Field(gt=0, le=3600, strict=True)
    source: Literal["full_video", "clip", "transcript"]
    # Only for source "transcript": the turns, and optionally the roles of their speakers.
    turns: list[TurnIn] | None = Field(default=None, max_length=5000)
    roles: dict[str, Role] | None = None

    @field_validator("title")
    @classmethod
    def title_is_not_blank(cls, title: str) -> str:
        if not title.strip():
            raise ValueError("the title is blank")
        return title.strip()

    @field_validator("youtube_url")
    @classmethod
    def only_youtube_links(cls, url: HttpUrl) -> HttpUrl:
        # Quote links open this URL, so it must really be a YouTube video link.
        if url.scheme != "https" or url.host not in YOUTUBE_HOSTS:
            raise ValueError("must be an https link to youtube.com or youtu.be")
        return url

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


@router.post("/sessions")
async def submit_sessions(batch: BatchIn, request: Request, user: User) -> JSONResponse:
    """Submit one or more titled sessions. Every valid item gets its own job ID right away;
    an invalid item gets an error with its position, and the valid ones are still processed."""
    results = []
    for index, item in enumerate(batch.sessions):
        title = item.get("title")
        try:
            session = SessionIn.model_validate(item)
            created = await create_job(session, request, user)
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


async def create_job(session: SessionIn, request: Request, user: str) -> dict:
    """Create one job inside its own first trace, and remember that trace on the job row so later
    requests (the upload, the roles confirmation) can join or link to it."""
    job_id = str(uuid.uuid4())
    with tracing.root_span("job.submit", job_id, source=session.source, **HTTP_POST_SESSIONS):
        created = await _create_job(session, job_id, request, user)
        request.app.state.db.execute(
            "UPDATE jobs SET trace_parent = ? WHERE id = ?", (tracing.traceparent_now(), job_id)
        )
    return created


async def _create_job(session: SessionIn, job_id: str, request: Request, user: str) -> dict:
    timestamp = now()
    if session.source == "transcript":
        return await submit_transcript(session, job_id, timestamp, request, user)
    request.app.state.db.execute(
        """INSERT INTO jobs (id, owner, title, youtube_url, start_seconds, duration_seconds, source,
                             stage, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'upload', 'waiting', ?, ?)""",
        (job_id, user, session.title, str(session.youtube_url), session.start_seconds,
         session.duration_seconds, session.source, timestamp, timestamp),
    )
    return {
        "job_id": job_id,
        "stage": "upload",
        "status": "waiting",
        "attach": ATTACH_HINT[session.source],
        "upload_to": f"PUT /jobs/{job_id}/media (multipart form field 'file')",
    }


async def submit_transcript(
    session: SessionIn, job_id: str, timestamp: str, request: Request, user: str
) -> dict:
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
        """INSERT INTO jobs (id, owner, title, youtube_url, start_seconds, duration_seconds, source,
                             stage, status, transcript_key, roles, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'transcript', ?, 'waiting', ?, ?, ?, ?)""",
        (job_id, user, session.title, str(session.youtube_url), session.start_seconds,
         session.duration_seconds, stage, transcript_key,
         json.dumps(session.roles) if session.roles else None, timestamp, timestamp),
    )
    if session.roles:
        try:
            await queue_analysis(request, job_id, transcript_key, session.roles)
        except QueueError as error:
            return {"job_id": job_id, "turns": len(turns), "stage": "roles", "status": "waiting", "reason": str(error)}
    return {"job_id": job_id, "turns": len(turns), "stage": stage, "status": "waiting"}


@router.get("/sessions")
async def list_sessions(request: Request, user: User) -> dict:
    """The caller's own sessions, newest first. ponytail: no pagination until there are
    enough sessions to need it."""
    rows = request.app.state.db.execute(
        "SELECT id, title, source, stage, status, reason, created_at, updated_at "
        "FROM jobs WHERE owner = ? ORDER BY created_at DESC",
        (user,),
    ).fetchall()
    return {"sessions": [{"job_id": row["id"], **{k: row[k] for k in row.keys() if k != "id"}} for row in rows]}


@router.post("/jobs/{job_id}/roles", status_code=202)
async def confirm_roles(roles: dict[str, Role], request: Request, job: Job) -> dict:
    """The owner says which speaker label is the client and which the therapist.

    Body example: {"speaker_0": "therapist", "speaker_1": "client"}
    """
    db = request.app.state.db
    job_id = job["id"]
    if (job["stage"], job["status"]) != ("roles", "waiting"):
        raise HTTPException(
            status_code=409,
            detail=f"roles can only be confirmed while the job waits for them (now {job['stage']}, {job['status']})",
        )
    try:
        check_roles(roles, await read_json(job["transcript_key"]))
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error))

    # Claim the change in one statement, so two confirmations cannot both queue analysis.
    claimed = db.execute(
        "UPDATE jobs SET stage = 'analysis', status = 'waiting', reason = NULL, roles = ?, updated_at = ? "
        "WHERE id = ? AND stage = 'roles' AND status = 'waiting'",
        (json.dumps(roles), now(), job_id),
    ).rowcount
    if not claimed:
        raise HTTPException(status_code=409, detail="roles were already confirmed")
    # A new request, long after the transcript: a new trace linked to the job's first one.
    with tracing.linked_span("roles.confirm", job["trace_parent"], job_id, **HTTP_POST_ROLES):
        try:
            await queue_analysis(request, job_id, job["transcript_key"], roles)
        except QueueError as error:
            raise HTTPException(status_code=503, detail=str(error))
    return {"job_id": job_id, "stage": "analysis", "status": "waiting"}


@router.put("/jobs/{job_id}/media", status_code=202)
async def upload_media(file: UploadFile, request: Request, job: Job) -> dict:
    db = request.app.state.db
    job_id = job["id"]
    if not (file.content_type or "").startswith(("video/", "audio/")):
        raise HTTPException(status_code=415, detail="attach a video or audio file")
    if file.size == 0:
        raise HTTPException(status_code=422, detail="the file is empty")
    if file.size is not None and file.size > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="file is larger than 1 GiB")

    # Claim the upload in one statement, so two uploads for the same job cannot both pass.
    claimed = db.execute(
        "UPDATE jobs SET status = 'running', updated_at = ? "
        "WHERE id = ? AND stage = 'upload' AND status = 'waiting'",
        (now(), job_id),
    ).rowcount
    if not claimed:
        if job["source"] == "transcript":
            raise HTTPException(status_code=409, detail="this session was submitted as a transcript; it takes no media")
        raise HTTPException(status_code=409, detail="this job already has its media")

    # Seconds after the submit: the same trace, so upload, media and transcription read as one waterfall.
    with tracing.stage_span("media.upload", {"traceparent": job["trace_parent"]}, job_id):
        key = storage.job_key(job_id, "original.mp4")
        try:
            # The stored content type lets a browser play the clip from a signed link.
            await asyncio.to_thread(
                storage.client().upload_fileobj, file.file, storage.BUCKET, key,
                ExtraArgs={"ContentType": file.content_type},
            )
        except Exception:
            # Put the job back so the user can retry the upload.
            db.execute("UPDATE jobs SET status = 'waiting', updated_at = ? WHERE id = ?", (now(), job_id))
            raise HTTPException(status_code=502, detail="could not store the file, try again")

        db.execute(
            "UPDATE jobs SET stage = 'media', status = 'waiting', original_key = ?, updated_at = ? "
            "WHERE id = ?",
            (key, now(), job_id),
        )
        try:
            await rabbit.publish(request.app.state.channel, rabbit.MEDIA_QUEUE, {
                "job_id": job_id,
                "original_key": key,
                "source": job["source"],
                "start_seconds": job["start_seconds"],
                "duration_seconds": job["duration_seconds"],
            })
        except Exception:
            # Nothing was queued: put the job back so uploading again retries (the file is overwritten).
            db.execute(
                "UPDATE jobs SET stage = 'upload', status = 'waiting', original_key = NULL, updated_at = ? "
                "WHERE id = ?",
                (now(), job_id),
            )
            raise HTTPException(
                status_code=503, detail="could not queue the media step (message broker unavailable); upload again"
            )
        return {"job_id": job_id, "stage": "media", "status": "waiting"}


@router.get("/jobs/{job_id}")
async def get_job(job: Job) -> dict:
    result = dict(job)
    result["roles"] = json.loads(result["roles"]) if result["roles"] else None
    result["cache"] = json.loads(result["cache"]) if result["cache"] else None
    del result["trace_parent"]  # internal: used to link later requests to the first trace
    return result


@router.get("/jobs/{job_id}/transcript")
async def get_transcript(job: Job, request: Request) -> dict:
    if job["transcript_key"] is None:
        raise HTTPException(
            status_code=409,
            detail=f"transcript not ready yet (stage {job['stage']}, {job['status']})",
        )
    marks = marks_of(request.app.state.db, job["id"])
    turns = await read_json(job["transcript_key"])
    return {"job_id": job["id"], "turns": [{**turn, "mark": marks.get(turn["id"])} for turn in turns]}


def marks_of(db: sqlite3.Connection, job_id: str) -> dict[str, dict]:
    rows = db.execute(
        "SELECT item_id, verdict, note, updated_at FROM marks WHERE job_id = ?", (job_id,)
    ).fetchall()
    return {r["item_id"]: {"verdict": r["verdict"], "note": r["note"], "updated_at": r["updated_at"]} for r in rows}


async def finished_result(job: sqlite3.Row, db: sqlite3.Connection) -> dict:
    """The user-facing result of one finished job (shared by /result and /search)."""
    analysis, turns = await asyncio.gather(read_json(job["analysis_key"]), read_json(job["transcript_key"]))
    # Only sessions with media have a stored clip to play from.
    clip_link_path = None if job["source"] == "transcript" else f"/jobs/{job['id']}/clip-link"
    try:
        result = build_result(analysis, turns, json.loads(job["roles"]), job["youtube_url"],
                              job["start_seconds"], clip_link_path, marks_of(db, job["id"]))
    except (KeyError, IndexError, TypeError, AttributeError, ValueError) as error:  # a stored file of the wrong shape
        raise HTTPException(status_code=502, detail=UNREADABLE) from error
    return {"job_id": job["id"], "title": job["title"], **result}


@router.get("/search")
async def search(
    request: Request, user: User,
    q: Annotated[str | None, Query(max_length=100, description="Part of a topic name, a feeling or a finding's detail")] = None,
    feeling: Annotated[str | None, Query(description="Only mentions with this feeling")] = None,
) -> dict:
    """Examples of a topic across the caller's own finished sessions, newest session first.

    Give `q`, `feeling` or both. With `feeling` alone, every mention of that feeling is listed."""
    q = (q or "").strip()
    if not q and feeling is None:
        raise HTTPException(status_code=422, detail="give q, feeling or both")
    if feeling is not None and feeling not in FEELINGS:
        raise HTTPException(status_code=422, detail=f"unknown feeling; use one of: {', '.join(FEELINGS)}")
    jobs = request.app.state.db.execute(
        "SELECT * FROM jobs WHERE owner = ? AND analysis_key IS NOT NULL ORDER BY created_at DESC", (user,)
    ).fetchall()
    loaded = await asyncio.gather(*(finished_result(job, request.app.state.db) for job in jobs), return_exceptions=True)
    # One session with a missing file must not hide the others; say how many were left out.
    results = [r for r in loaded if not isinstance(r, Exception)]
    return {
        "query": q, "feeling": feeling,
        "hits": search_topics(q, results, feeling),
        "sessions_searched": len(results),
        "sessions_skipped": len(loaded) - len(results),
    }


@router.get("/jobs/{job_id}/result")
async def get_result(job: Job, request: Request) -> dict:
    if job["analysis_key"] is None:
        detail = f"result not ready yet (stage {job['stage']}, {job['status']})"
        if job["status"] == "failed":
            detail = f"the job failed at {job['stage']}: {job['reason']}"
        raise HTTPException(status_code=409, detail=detail)
    return await finished_result(job, request.app.state.db)


class MarkIn(BaseModel):
    verdict: Literal["agree", "disagree", "unsure"]
    note: str = Field(default="", max_length=1000)


async def marked_item(job: sqlite3.Row, item_id: str) -> None:
    """Fail unless this session has the thing being marked: a finding (f0) or question (q0) of its
    finished analysis, or any quote, by transcript turn ID (t3)."""
    if re.fullmatch(r"[fq]\d+", item_id):
        if job["analysis_key"] is None:
            raise HTTPException(status_code=409, detail="nothing to mark yet: the analysis is not finished")
        known = item_ids(await read_json(job["analysis_key"]))
    else:
        if job["transcript_key"] is None:
            raise HTTPException(status_code=409, detail="nothing to mark yet: the transcript is not ready")
        known = {turn["id"] for turn in await read_json(job["transcript_key"])}
    if item_id not in known:
        raise HTTPException(status_code=404, detail="this session has no finding, question or quote with that id")


@router.put("/jobs/{job_id}/marks/{item_id}")
async def put_mark(job: Job, item_id: str, mark: MarkIn, request: Request) -> dict:
    """The reviewer's own verdict on one finding (f0, ...), question (q0, ...) or quote (t3), with a note.
    Marking again replaces the earlier mark. The note is stored but never logged."""
    await marked_item(job, item_id)
    db = request.app.state.db
    db.execute(
        """INSERT INTO marks (job_id, item_id, verdict, note, updated_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(job_id, item_id) DO UPDATE SET
               verdict = excluded.verdict, note = excluded.note, updated_at = excluded.updated_at""",
        (job["id"], item_id, mark.verdict, mark.note, now()),
    )
    return {"job_id": job["id"], "item_id": item_id, **marks_of(db, job["id"])[item_id]}


@router.delete("/jobs/{job_id}/marks/{item_id}")
async def delete_mark(job: Job, item_id: str, request: Request) -> dict:
    cursor = request.app.state.db.execute(
        "DELETE FROM marks WHERE job_id = ? AND item_id = ?", (job["id"], item_id)
    )
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="no mark on that item")
    return {"job_id": job["id"], "item_id": item_id, "removed": True}


@router.get("/jobs/{job_id}/clip-link")
async def get_clip_link(
    job: Job, at: Annotated[float | None, Query(ge=0, description="Open at this second of the excerpt")] = None,
) -> dict:
    """A link to the stored clip that stops working after a few minutes. Only the owner can get one.

    The link is only ever returned to the caller, never logged or put in a message.
    """
    if job["source"] == "transcript":
        raise HTTPException(
            status_code=409,
            detail="this session was submitted as a transcript, so there is no stored clip; "
                   "its quotes link to the YouTube video",
        )
    if job["clip_key"] is None:
        raise HTTPException(
            status_code=409,
            detail=f"the clip is not ready yet (stage {job['stage']}, {job['status']})",
        )
    if at is not None and at > job["duration_seconds"]:
        raise HTTPException(status_code=422, detail=f"at is after the end of the excerpt ({job['duration_seconds']:g} s)")
    url = storage.presigned_url(job["clip_key"], CLIP_LINK_SECONDS)
    if at is not None:
        url += f"#t={at}"  # a media fragment: the browser starts playing at this second
    return {
        "job_id": job["id"],
        "url": url,
        "valid_for_seconds": CLIP_LINK_SECONDS,
        "expires_at": (datetime.now(UTC) + timedelta(seconds=CLIP_LINK_SECONDS)).isoformat(),
    }


app.include_router(router)
