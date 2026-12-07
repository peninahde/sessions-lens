"""Who may see what, through the real Session API. It runs offline: the app starts with a
temporary database, a fake S3 and a fake RabbitMQ (the `api` fixture), so no Docker stack,
Deepgram or OpenRouter is needed. Fictional text only.
"""

import json

import pytest

from services.api.main import app
from tests.conftest import KEYS
from tests.fakes import FakeMessage

# Every route that works on one job. A new job route must be added here, or the first test fails.
JOB_ROUTES = [
    ("GET", "/jobs/{id}"),
    ("GET", "/jobs/{id}/transcript"),
    ("GET", "/jobs/{id}/result"),
    ("GET", "/jobs/{id}/clip-link"),
    ("POST", "/jobs/{id}/roles"),
    ("PUT", "/jobs/{id}/media"),
    ("PUT", "/jobs/{id}/marks/{item_id}"),
    ("DELETE", "/jobs/{id}/marks/{item_id}"),
]


def test_every_job_route_is_covered_by_the_access_table():
    # The OpenAPI document lists every route, including ones added through a router.
    in_app = {
        (method.upper(), path.replace("{job_id}", "{id}"))
        for path, methods in app.openapi()["paths"].items()
        if "{job_id}" in path
        for method in methods
    }
    assert in_app == set(JOB_ROUTES)


@pytest.fixture
def call(api):
    client, _ = api

    def send(method: str, path: str, key: str | None = None, **kwargs):
        headers = {"X-API-Key": key} if key else {}
        if "/roles" in path:
            kwargs["json"] = {"A": "therapist", "B": "client"}
        if "/marks/" in path and method == "PUT":
            kwargs["json"] = {"verdict": "agree"}
        if path.endswith("/media"):
            kwargs["files"] = {"file": ("clip.mp4", b"not a real video", "video/mp4")}
        return client.request(method, path, headers=headers, **kwargs)

    return send


@pytest.fixture
def sessions(call):
    """Two sessions owned by alice: a transcript (waits for roles) and a clip (no file attached)."""
    turns = [
        {"speaker": "A", "start": 0, "end": 3, "text": "Fictional therapist line."},
        {"speaker": "B", "start": 3, "end": 8, "text": "Fictional client line."},
    ]
    common = {"youtube_url": "https://www.youtube.com/watch?v=fictional", "start_seconds": 0, "duration_seconds": 60}
    response = call("POST", "/sessions", KEYS["alice"], json={"sessions": [
        {**common, "title": "access test: transcript", "source": "transcript", "turns": turns},
        {**common, "title": "access test: clip", "source": "clip"},
    ]})
    assert response.status_code == 202
    transcript, clip = response.json()["sessions"]
    return {"transcript": transcript["job_id"], "clip": clip["job_id"]}


def test_health_needs_no_key(api):
    assert api[0].get("/health").status_code == 200


@pytest.mark.parametrize("key", [None, "not-a-real-key"])
def test_missing_or_wrong_key_is_401_everywhere(call, sessions, key):
    assert call("GET", "/sessions", key).status_code == 401
    assert call("POST", "/sessions", key, json={"sessions": []}).status_code == 401
    for method, path in JOB_ROUTES:
        assert call(method, path.format(id=sessions["clip"], item_id="f0"), key).status_code == 401, (method, path)


@pytest.mark.parametrize("which", ["transcript", "clip"])
@pytest.mark.parametrize(("method", "path"), JOB_ROUTES)
def test_another_user_is_denied_on_every_job_route(call, sessions, which, method, path):
    response = call(method, path.format(id=sessions[which], item_id='f0'), KEYS["bob"])
    assert response.status_code == 403, (method, path, response.text)
    assert "another user" in response.json()["detail"]


def test_owner_is_not_denied_and_unknown_jobs_are_404(call, sessions):
    assert call("GET", f"/jobs/{sessions['transcript']}", KEYS["alice"]).status_code == 200
    assert call("GET", "/jobs/no-such-job", KEYS["alice"]).status_code == 404


def test_each_user_sees_only_their_own_sessions(call, sessions):
    alice = {s["job_id"] for s in call("GET", "/sessions", KEYS["alice"]).json()["sessions"]}
    bob = {s["job_id"] for s in call("GET", "/sessions", KEYS["bob"]).json()["sessions"]}
    assert set(sessions.values()) <= alice
    assert alice.isdisjoint(bob)


def test_a_transcript_session_has_no_stored_clip(call, sessions):
    response = call("GET", f"/jobs/{sessions['transcript']}/clip-link", KEYS["alice"])
    assert response.status_code == 409
    assert "no stored clip" in response.json()["detail"]


def test_a_clip_that_is_not_uploaded_yet_has_no_link(call, sessions):
    response = call("GET", f"/jobs/{sessions['clip']}/clip-link", KEYS["alice"])
    assert response.status_code == 409
    assert "not ready" in response.json()["detail"]


def test_search_needs_a_key_and_never_crosses_users(call, sessions):
    assert call("GET", "/search?q=work", None).status_code == 401
    alice = call("GET", "/search?q=a", KEYS["alice"])
    bob = call("GET", "/search?q=a", KEYS["bob"])
    assert alice.status_code == bob.status_code == 200
    alice_jobs = {s["job_id"] for s in call("GET", "/sessions", KEYS["alice"]).json()["sessions"]}
    assert {h["job_id"] for h in bob.json()["hits"]} .isdisjoint(alice_jobs)
    assert call("GET", "/search", KEYS["alice"]).status_code == 422  # needs q, feeling or both
    assert call("GET", "/search?feeling=sad", KEYS["alice"]).status_code == 200  # feeling alone is enough
    assert call("GET", "/search?q=work&feeling=banana", KEYS["alice"]).status_code == 422


def test_nothing_can_be_marked_before_the_analysis_is_finished(call, sessions):
    response = call("PUT", f"/jobs/{sessions['transcript']}/marks/f0", KEYS["alice"])
    assert response.status_code == 409
    assert "not finished" in response.json()["detail"]


def test_a_quote_can_be_marked_by_turn_id_and_shows_in_the_transcript(call, sessions):
    job = sessions["transcript"]
    assert call("PUT", f"/jobs/{job}/marks/t99", KEYS["alice"]).status_code == 404
    assert call("PUT", f"/jobs/{job}/marks/t2", KEYS["alice"]).status_code == 200  # the client turn
    turns = call("GET", f"/jobs/{job}/transcript", KEYS["alice"]).json()["turns"]
    assert {t["id"]: (t["mark"] or {}).get("verdict") for t in turns} == {"t1": None, "t2": "agree"}
    assert call("DELETE", f"/jobs/{job}/marks/t2", KEYS["alice"]).status_code == 200


def test_a_finished_result_loads_with_ids_and_marks(call, sessions, api, s3):
    """Finish the transcript session the way the workers would: roles, then a finished analysis event."""
    _, channel = api
    job = sessions["transcript"]
    assert call("POST", f"/jobs/{job}/roles", KEYS["alice"]).status_code == 202
    s3.objects[f"jobs/{job}/analysis.json"] = json.dumps({
        "findings": [{"topic": "work", "feeling": "happy", "detail": "", "client_turn_ids": ["t2"]}],
        "questions": [{"question": "What helps?", "reason": "", "client_turn_ids": ["t2"]}],
        "rejected": [], "enough_evidence": True, "model": "fake/model",
    }).encode()
    event = {"job_id": job, "stage": "analysis", "status": "finished", "files": {"analysis": f"jobs/{job}/analysis.json"}}
    api[0].portal.call(channel.queues["job.events"].consumer, FakeMessage(event))

    response = call("GET", f"/jobs/{job}/result", KEYS["alice"])

    assert response.status_code == 200
    result = response.json()
    assert [(m["id"], m["mark"]) for t in result["topics"] for m in t["mentions"]] == [("f0", None)]
    assert [(q["id"], q["mark"]) for q in result["questions"]] == [("q0", None)]
    assert call("GET", f"/jobs/{job}/result", KEYS["bob"]).status_code == 403
