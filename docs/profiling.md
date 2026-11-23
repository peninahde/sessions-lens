# Profiling the transcription worker's local step

**Step measured:** what the transcription worker does after Deepgram answers: build the speaker turns
(`build_turns`) and produce the three JSON files it stores (`deepgram.json`, `transcript.json`, the
cache entry). No network and no S3.

**Input:** one saved Deepgram response, `profile/anxiety_deepgram.json` (132 KB, 38 utterances, 2
speakers; the social-anxiety clip). It is the same file for the before and the after run. It stays
out of git because it holds session text; the repo's tests use a fictional response instead.

**Reproduce:** `uv run python -m tools.profile_turns profile/anxiety_deepgram.json`
(`tools/profile_turns.py` keeps the old version next to the new one, runs both on the same input and
prints everything below.)

## Before: where the time went

cProfile, 300 runs, sorted by own time:

| Function | Calls | Own time |
|---|---|---|
| `json.encoder.iterencode` | 900 | 0.571 s (97%) |
| `turns.build_turns` | 300 | 0.008 s |
| `builtins.round` | 13,800 | 0.004 s |

JSON encoding was nearly all of the step; building the turns was about 2%. The response was encoded
twice, once for `deepgram.json` and once inside the cache entry.

## The change

`services/transcription/outputs.py` `serialize()` encodes the response once and builds the cache entry
from those bytes (`cache.store_bytes` stores bytes that are already JSON). `iterencode` calls per run
went from 3 to 2, and the 132 KB response is encoded once instead of twice.

## After

| | Before | After |
|---|---|---|
| `iterencode` calls (300 runs) | 900 | 600 |
| cProfile total (300 runs) | 0.591 s | 0.306 s |
| One run, median of 15 rounds, no profiler | **2.011 ms** | **0.997 ms** (-50.4%) |

## How I checked the outputs matched

- `tools/profile_turns.py` compares all four results of the two versions with `==` on the real input:
  the turns, `deepgram.json`, `transcript.json` and the cache entry are **byte-for-byte identical**.
  It stops with an error if they differ.
- `tests/test_outputs.py` repeats the byte comparison on a fictional response with quotes, a float and
  non-ASCII text (where JSON escaping could differ), and checks the cache entry parses back to the same data.
- Live: a resubmitted clip (a cache hit, so no Deepgram call) ran the new code in the rebuilt worker; its
  stored `deepgram.json` and `transcript.json` are identical to the original job's files.

## What this does and does not show

- Two measurements: cProfile shows *where* time goes, but it slows every function call, so the size of
  the change is taken from the plain timing. Repeat runs vary a little (a first baseline run took 0.714 s
  under the profiler, a later one 0.591 s), so the exact numbers move; the roughly 2x did not.
- The gain is about 1 ms per job. Deepgram takes seconds, so this is invisible to users. It is a real
  waste removed, and a good example of why the saved input matters: with the network call in the loop
  the 1 ms could not be seen.
- Not measured: the JSON parsing that `httpx` does on the response, and the S3 writes.
- Not changed: a cache hit still encodes the response once to write the job's own `deepgram.json`. A
  bigger saving would be to store the raw response body Deepgram sent instead of re-encoding it, but
  that changes the stored bytes, so I did not do it.
- The miss path (a real Deepgram answer) was not run live, to avoid a paid call; the same `serialize`
  function and the byte-equality tests cover it.
