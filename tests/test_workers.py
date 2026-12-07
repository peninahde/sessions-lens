"""The transcription and analysis workers with Deepgram, OpenRouter and S3 faked: what gets
stored, when the cache saves a paid call, and that a failure stores nothing."""

import asyncio
import hashlib
import json

import pytest

from common import cache
from services.analysis import main as analysis
from services.transcription import main as transcription
from tests.fakes import FakeResponse

TRANSCRIBE_JOB = {"job_id": "j1", "audio_key": "jobs/j1/audio.flac"}
DEEPGRAM = {"results": {"utterances": [
    {"speaker": 0, "start": 0.0, "end": 2.0, "transcript": "How was work?"},
    {"speaker": 1, "start": 2.5, "end": 5.0, "transcript": "I love training new people."},
]}}
TURNS = [
    {"id": "t1", "speaker": "speaker_0", "start": 0.0, "end": 2.0, "text": "How was work?"},
    {"id": "t2", "speaker": "speaker_1", "start": 2.5, "end": 5.0, "text": "I love training new people."},
]
ROLES = {"speaker_0": "therapist", "speaker_1": "client"}
ANALYSE_JOB = {"job_id": "j1", "transcript_key": "jobs/j1/transcript.json", "roles": ROLES}
# One finding cites the client, one wrongly cites the therapist's question.
ANSWER = {
    "findings": [
        {"topic": "work", "feeling": "happy", "detail": "enjoys training", "client_turn_ids": ["t2"]},
        {"topic": "work", "feeling": "sad", "detail": "", "client_turn_ids": ["t1"]},
    ],
    "questions": [], "enough_evidence": True, "evidence_note": "",
}


def model_reply(content: str, model: str = "some/free-model") -> FakeResponse:
    return FakeResponse(body={"model": model, "choices": [{"message": {"content": content}}]})


@pytest.fixture
def audio(s3):
    s3.objects[TRANSCRIBE_JOB["audio_key"]] = b"fictional audio bytes"
    return s3


@pytest.fixture
def transcript(s3):
    s3.objects[ANALYSE_JOB["transcript_key"]] = json.dumps(TURNS).encode()
    return s3


def transcribe():
    return asyncio.run(transcription.transcribe(TRANSCRIBE_JOB))


def analyse(job=ANALYSE_JOB):
    return asyncio.run(analysis.analyse(job))


def cache_entries(s3, kind: str) -> list[str]:
    return [k for k in s3.objects if k.startswith(f"cache/{kind}/")]


# --- transcription -------------------------------------------------------------------------

def test_a_transcription_miss_calls_deepgram_once_and_stores_turns_and_cache(audio, http):
    http.response = FakeResponse(body=DEEPGRAM)

    files, status = transcribe()

    assert (files, status) == ({"transcript": "jobs/j1/transcript.json"}, "miss")
    assert len(http.posts) == 1 and http.posts[0]["content"] == b"fictional audio bytes"
    assert json.loads(audio.objects["jobs/j1/transcript.json"]) == TURNS
    assert json.loads(audio.objects["jobs/j1/deepgram.json"]) == DEEPGRAM
    assert len(cache_entries(audio, "transcripts")) == 1


def test_the_same_audio_again_is_a_cache_hit_with_no_deepgram_call(audio, http):
    http.response = FakeResponse(body=DEEPGRAM)
    transcribe()
    del audio.objects["jobs/j1/transcript.json"]

    assert transcribe()[1] == "hit"
    assert len(http.posts) == 1
    assert json.loads(audio.objects["jobs/j1/transcript.json"]) == TURNS


@pytest.mark.parametrize("response,error", [
    (FakeResponse(401, text="invalid credentials"), "Deepgram returned 401: invalid credentials"),
    (FakeResponse(body={"results": {"utterances": []}}), "Deepgram found no speech"),
    (FakeResponse(body=None, text="<html>Bad gateway</html>"), "Deepgram returned a reply that is not JSON"),
])
def test_a_failed_transcription_raises_and_stores_nothing(audio, http, response, error):
    http.response = response

    with pytest.raises(RuntimeError, match=error):
        transcribe()

    assert set(audio.objects) == {TRANSCRIBE_JOB["audio_key"]}  # no cache entry, no half output


@pytest.mark.parametrize("entry", [b"{}", b"[]", b'{"deepgram": {}}', b'{"turns": "x", "deepgram": {}}'])
def test_a_damaged_transcript_cache_entry_is_redone_and_replaced(audio, http, entry):
    key = cache.cache_key(hashlib.sha256(b"fictional audio bytes").hexdigest(), transcription.DEEPGRAM_OPTIONS)
    audio.objects[f"cache/transcripts/{key}.json"] = entry
    http.response = FakeResponse(body=DEEPGRAM)

    assert transcribe()[1] == "miss"
    assert json.loads(audio.objects[f"cache/transcripts/{key}.json"])["turns"] == TURNS


# --- analysis ------------------------------------------------------------------------------

def test_an_analysis_miss_asks_the_model_once_and_drops_the_bad_citation(transcript, http):
    http.response = model_reply(json.dumps(ANSWER))

    files, status = analyse()

    assert (files, status) == ({"analysis": "jobs/j1/analysis.json"}, "miss")
    assert len(http.posts) == 1
    stored = json.loads(transcript.objects["jobs/j1/analysis.json"])
    assert [f["feeling"] for f in stored["findings"]] == ["happy"]
    assert stored["rejected"][0]["reason"] == "uses therapist turn t1 as client evidence"
    assert stored["model"] == "some/free-model"  # the model that actually answered


def test_the_model_sees_role_labelled_exchanges_and_must_answer_in_the_schema(transcript, http):
    http.response = model_reply(json.dumps(ANSWER))

    analyse()

    body = http.posts[0]["json"]
    assert body["messages"][1]["content"] == (
        "[t1] THERAPIST: How was work?\n[t2] CLIENT: I love training new people."
    )
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["temperature"] == 0


def test_the_same_transcript_and_roles_is_a_hit_but_new_roles_ask_again(transcript, http):
    http.response = model_reply(json.dumps(ANSWER))
    analyse()

    assert analyse()[1] == "hit"
    assert len(http.posts) == 1

    swapped = {**ANALYSE_JOB, "roles": {"speaker_0": "client", "speaker_1": "therapist"}}
    assert analyse(swapped)[1] == "miss"
    assert len(http.posts) == 2


@pytest.mark.parametrize("response,error", [
    (FakeResponse(429, text="rate limited"), "OpenRouter returned 429: rate limited"),
    (FakeResponse(body=None, text="<html>Bad gateway</html>"), "OpenRouter returned a reply that is not JSON"),
    (FakeResponse(body={"choices": []}), "expected JSON answer"),
    (FakeResponse(body={"error": {"message": "no provider"}}), "expected JSON answer"),
    (model_reply("Sure! Here is my analysis: the client is happy."), "expected JSON answer"),
    (model_reply("[1, 2, 3]"), "expected JSON answer"),
])
def test_a_failed_model_call_raises_and_stores_nothing(transcript, http, response, error):
    http.response = response

    with pytest.raises(RuntimeError, match=error):
        analyse()

    assert set(transcript.objects) == {ANALYSE_JOB["transcript_key"]}


@pytest.mark.parametrize("entry", [
    b"{}", b"[]", b'{"findings": []}',
    b'{"findings": [], "questions": [], "rejected": [], "model": "m"}',  # no enough_evidence: the API reads it
])
def test_a_damaged_analysis_cache_entry_is_redone_and_replaced(transcript, http, entry):
    key = cache.cache_key(TURNS, ROLES, analysis.PROMPT, analysis.MODEL, analysis.ANSWER_SCHEMA)
    transcript.objects[f"cache/analyses/{key}.json"] = entry
    http.response = model_reply(json.dumps(ANSWER))

    assert analyse()[1] == "miss"
    assert len(http.posts) == 1
    assert json.loads(transcript.objects[f"cache/analyses/{key}.json"])["model"] == "some/free-model"
