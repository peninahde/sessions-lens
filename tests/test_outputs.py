import json

import pytest

from services.transcription.outputs import serialize
from services.transcription.turns import build_turns

# A fictional Deepgram-shaped response: same speaker twice in a row (merged into one turn),
# non-ASCII text, quotes and a float, the places where JSON encoding could differ.
DEEPGRAM = {
    "metadata": {"duration": 12.5, "note": "fictional \"quoted\" text, café ✓"},
    "results": {"utterances": [
        {"speaker": 0, "start": 0.0, "end": 2.345, "transcript": "Hello, how was your week?"},
        {"speaker": 1, "start": 2.5, "end": 5.0, "transcript": "Fine, thanks — mostly café shifts."},
        {"speaker": 1, "start": 5.2, "end": 8.0, "transcript": "And closing alone is hard."},
    ]},
}


def encoded_the_old_way(deepgram, turns):
    """What the worker stored before: each file encoded on its own."""
    return (
        json.dumps(deepgram).encode(),
        json.dumps(turns).encode(),
        json.dumps({"deepgram": deepgram, "turns": turns}).encode(),
    )


@pytest.fixture
def turns():
    return build_turns(DEEPGRAM)


def test_serialize_gives_exactly_the_bytes_the_three_separate_dumps_gave(turns):
    out = serialize(DEEPGRAM, turns)
    assert (out.deepgram, out.transcript, out.cache_entry) == encoded_the_old_way(DEEPGRAM, turns)


def test_the_cache_entry_is_valid_json_with_both_parts(turns):
    entry = json.loads(serialize(DEEPGRAM, turns).cache_entry)
    assert entry == {"deepgram": DEEPGRAM, "turns": turns}
    assert len(turns) == 2  # the two consecutive speaker_1 utterances were merged
