"""What a job reports must stay true when a step fails partway: worker events, dead letters,
and RabbitMQ or S3 being down while the API hands a job on. Runs against the offline API."""

import pytest

from tests.conftest import KEYS
from tests.fakes import FakeMessage

ALICE = {"X-API-Key": KEYS["alice"]}
TURNS = [
    {"speaker": "A", "start": 0, "end": 3, "text": "Fictional therapist line."},
    {"speaker": "B", "start": 3, "end": 8, "text": "Fictional client line."},
]
COMMON = {"youtube_url": "https://www.youtube.com/watch?v=fictional", "start_seconds": 0, "duration_seconds": 60}
ROLES = {"A": "therapist", "B": "client"}


@pytest.fixture
def client(api):
    return api[0]


@pytest.fixture
def broker(api):
    """The fake RabbitMQ exchange: .published lists queued messages, .down = True stops it."""
    return api[1].default_exchange


@pytest.fixture
def deliver(api):
    """Hand a message to one of the API's own consumers, as RabbitMQ would."""
    client, channel = api

    def send(queue: str, payload: dict, headers: dict | None = None) -> None:
        client.portal.call(channel.queues[queue].consumer, FakeMessage(payload, headers))

    return send


def submit(client, **session) -> dict:
    response = client.post("/sessions", headers=ALICE, json={"sessions": [{"title": "t", **COMMON, **session}]})
    return response.json()["sessions"][0]


def job(client, job_id: str) -> dict:
    return client.get(f"/jobs/{job_id}", headers=ALICE).json()


@pytest.fixture
def waiting_for_roles(client) -> str:
    return submit(client, source="transcript", turns=TURNS)["job_id"]


@pytest.fixture
def waiting_for_upload(client) -> str:
    return submit(client, source="clip")["job_id"]


# --- worker events and dead letters ---------------------------------------------------------

def test_a_retried_failure_shows_its_reason_until_the_next_attempt_succeeds(client, deliver, waiting_for_upload):
    job_id = waiting_for_upload
    deliver("job.events", {"job_id": job_id, "stage": "media", "status": "waiting",
                           "reason": "attempt 1 of 3 failed: ffmpeg failed"})
    assert (job(client, job_id)["status"], job(client, job_id)["reason"]) == ("waiting", "attempt 1 of 3 failed: ffmpeg failed")

    deliver("job.events", {"job_id": job_id, "stage": "media", "status": "finished",
                           "files": {"clip": "jobs/x/clip.mp4", "audio": "jobs/x/audio.flac"}})

    state = job(client, job_id)
    assert (state["stage"], state["status"], state["reason"]) == ("media", "finished", None)
    assert state["clip_key"] == "jobs/x/clip.mp4"


def test_cache_results_are_recorded_per_stage(client, deliver, waiting_for_upload):
    for stage, cache in (("transcription", "hit"), ("analysis", "miss")):
        deliver("job.events", {"job_id": waiting_for_upload, "stage": stage, "status": "finished", "cache": cache})
    assert job(client, waiting_for_upload)["cache"] == {"transcription": "hit", "analysis": "miss"}


@pytest.mark.parametrize("reported_reason,expected", [
    (None, "gave up at transcription after 3 attempts"),  # the worker kept crashing and never reported
    ("attempt 3 of 3 failed: Deepgram returned 401", "attempt 3 of 3 failed: Deepgram returned 401"),
])
def test_a_dead_letter_fails_the_job_and_keeps_the_real_reason(client, deliver, waiting_for_upload,
                                                               reported_reason, expected):
    if reported_reason:
        deliver("job.events", {"job_id": waiting_for_upload, "stage": "transcription", "status": "failed",
                               "reason": reported_reason})

    deliver("dead.letters", {"job_id": waiting_for_upload}, {"x-death": [{"queue": "transcribe"}]})

    state = job(client, waiting_for_upload)
    assert (state["status"], state["reason"]) == ("failed", expected)


def test_a_late_dead_letter_never_overwrites_a_finished_job(client, deliver, waiting_for_upload):
    deliver("job.events", {"job_id": waiting_for_upload, "stage": "analysis", "status": "finished"})
    deliver("dead.letters", {"job_id": waiting_for_upload}, {"x-death": [{"queue": "analyze"}]})
    assert job(client, waiting_for_upload)["status"] == "finished"


# --- RabbitMQ or S3 down while the API hands a job on -----------------------------------------

def test_confirming_roles_while_rabbitmq_is_down_can_be_retried(client, broker, waiting_for_roles):
    broker.down = True
    response = client.post(f"/jobs/{waiting_for_roles}/roles", headers=ALICE, json=ROLES)

    assert response.status_code == 503
    state = job(client, waiting_for_roles)
    assert (state["stage"], state["status"]) == ("roles", "waiting")  # not "analysis waiting" with nothing queued
    assert "could not queue the analysis" in state["reason"]

    broker.down = False
    assert client.post(f"/jobs/{waiting_for_roles}/roles", headers=ALICE, json=ROLES).status_code == 202
    assert [queue for queue, _ in broker.published] == ["analyze"]
    state = job(client, waiting_for_roles)
    assert (state["stage"], state["status"], state["reason"]) == ("analysis", "waiting", None)


def test_a_transcript_with_roles_submitted_while_rabbitmq_is_down_waits_for_roles(client, broker):
    broker.down = True

    created = submit(client, source="transcript", turns=TURNS, roles=ROLES)

    assert (created["stage"], created["status"]) == ("roles", "waiting")
    assert "could not queue the analysis" in created["reason"]
    assert (job(client, created["job_id"])["stage"], broker.published) == ("roles", [])


def test_an_upload_while_rabbitmq_is_down_can_be_retried(client, broker, waiting_for_upload):
    upload = {"file": ("clip.mp4", b"fictional video", "video/mp4")}
    broker.down = True

    response = client.put(f"/jobs/{waiting_for_upload}/media", headers=ALICE, files=upload)

    assert response.status_code == 503
    state = job(client, waiting_for_upload)
    assert (state["stage"], state["status"], state["original_key"]) == ("upload", "waiting", None)

    broker.down = False
    assert client.put(f"/jobs/{waiting_for_upload}/media", headers=ALICE, files=upload).status_code == 202
    assert [queue for queue, _ in broker.published] == ["media"]


def test_an_upload_s3_cannot_store_can_be_retried(client, s3, monkeypatch, broker, waiting_for_upload):
    def broken(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(s3, "upload_fileobj", broken)

    response = client.put(f"/jobs/{waiting_for_upload}/media", headers=ALICE,
                          files={"file": ("clip.mp4", b"fictional video", "video/mp4")})

    assert response.status_code == 502
    assert (job(client, waiting_for_upload)["stage"], job(client, waiting_for_upload)["status"]) == ("upload", "waiting")
    assert broker.published == []
