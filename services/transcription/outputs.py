"""The JSON files the transcription worker stores after Deepgram answers.

Pure function with no service dependencies, so it can be tested and profiled on a saved
deepgram.json (tools/profile_turns.py). The big Deepgram response is encoded to JSON once; the
cache entry reuses those bytes instead of encoding the response a second time. Profiling showed
JSON encoding is about 96% of this step, and the response was being encoded twice.
"""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Outputs:
    deepgram: bytes     # stored as jobs/<id>/deepgram.json
    transcript: bytes   # stored as jobs/<id>/transcript.json
    cache_entry: bytes  # stored as cache/transcripts/<key>.json


def serialize(deepgram: dict, turns: list[dict]) -> Outputs:
    deepgram_json = json.dumps(deepgram).encode()
    transcript_json = json.dumps(turns).encode()
    # Identical, byte for byte, to json.dumps({"deepgram": ..., "turns": ...}): each value is
    # encoded on its own and json.dumps' default separators are ", " and ": ".
    cache_entry = b'{"deepgram": ' + deepgram_json + b', "turns": ' + transcript_json + b"}"
    return Outputs(deepgram_json, transcript_json, cache_entry)
