"""Files the API reads back from S3 can be missing or damaged: requests then fail with a clear
502, and search leaves that session out and counts it. Runs against the offline API."""

import json

import pytest

from tests.conftest import KEYS
from tests.fakes import FakeMessage

ALICE = {"X-API-Key": KEYS["alice"]}
TURNS = [
    {"speaker": "A", "start": 0, "end": 3, "text": "Fictional therapist line."},
    {"speaker": "B", "start": 3, "end": 8, "text": "Fictional client line."},
]
ANALYSIS = {
    "findings": [{"topic": "work", "feeling": "happy", "detail": "", "client_turn_ids": ["t2"]}],
    "questions": [], "rejected": [], "enough_evidence": True, "model": "fake/model",
}
UNREADABLE = "a stored file of this session could not be read; try again later"


def submit(client, **session) -> str:
    base = {"title": "t", "youtube_url": "https://youtu.be/x", "start_seconds": 0, "duration_seconds": 60}
    return client.post("/sessions", headers=ALICE, json={"sessions": [{**base, **session}]}).json()["sessions"][0]["job_id"]


@pytest.fixture
def finished(api, s3) -> str:
    """A transcript session taken through roles and a finished analysis, as the workers would."""
    client, channel = api
    job_id = submit(client, source="transcript", turns=TURNS, roles={"A": "therapist", "B": "client"})
    s3.objects[f"jobs/{job_id}/analysis.json"] = json.dumps(ANALYSIS).encode()
    event = {"job_id": job_id, "stage": "analysis", "status": "finished",
             "files": {"analysis": f"jobs/{job_id}/analysis.json"}}
    client.portal.call(channel.queues["job.events"].consumer, FakeMessage(event))
    assert client.get(f"/jobs/{job_id}/result", headers=ALICE).status_code == 200
    return job_id


MISSING, NOT_JSON, NOT_UTF8 = None, b"{not json", b"\xff\xfe not utf-8"
WRONG_SHAPE = json.dumps({"findings": [{"topic": 1}], "questions": "x"}).encode()


@pytest.mark.parametrize("name,route,damage", [
    ("analysis.json", "result", MISSING),
    ("analysis.json", "result", NOT_JSON),
    ("analysis.json", "result", NOT_UTF8),
    ("analysis.json", "result", WRONG_SHAPE),
    ("transcript.json", "result", NOT_JSON),
    ("transcript.json", "transcript", MISSING),
    ("transcript.json", "transcript", NOT_JSON),
])
def test_a_missing_or_damaged_stored_file_is_a_clear_502(api, s3, finished, name, route, damage):
    key = f"jobs/{finished}/{name}"
    if damage is MISSING:
        del s3.objects[key]
    else:
        s3.objects[key] = damage

    response = api[0].get(f"/jobs/{finished}/{route}", headers=ALICE)

    assert (response.status_code, response.json()["detail"]) == (502, UNREADABLE)


def test_search_leaves_out_a_session_it_cannot_read_and_counts_it(api, s3, finished):
    s3.objects[f"jobs/{finished}/analysis.json"] = b"{not json"

    body = api[0].get("/search?q=work", headers=ALICE).json()

    assert (body["hits"], body["sessions_searched"], body["sessions_skipped"]) == ([], 0, 1)


def test_an_empty_upload_is_refused_before_anything_is_stored(api, s3):
    client, channel = api
    job_id = submit(client, source="clip")

    response = client.put(f"/jobs/{job_id}/media", headers=ALICE, files={"file": ("clip.mp4", b"", "video/mp4")})

    assert (response.status_code, response.json()["detail"]) == (422, "the file is empty")
    assert channel.default_exchange.published == [] and s3.objects == {}
    assert client.get(f"/jobs/{job_id}", headers=ALICE).json()["status"] == "waiting"
