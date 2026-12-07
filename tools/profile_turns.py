"""Profile the transcription worker's local step on a saved Deepgram response: no network, no S3.

The step is what the worker does after Deepgram answers: build the speaker turns and produce the
three JSON files it stores (deepgram.json, transcript.json and the cache entry).

    uv run python -m tools.profile_turns profile/anxiety_deepgram.json [--runs 300]

It runs the BEFORE version (the code as it was) and the AFTER version (the code the worker uses now)
on the same input, checks that every output is identical byte for byte, shows where cProfile finds
the time, and then times each version again without the profiler, because the profiler slows
function calls and can make a change look bigger or smaller than it is.
"""

import argparse
import cProfile
import io
import json
import pstats
import statistics
import sys
import time

from services.transcription.turns import build_turns


def before(deepgram: dict) -> dict:
    """The step as it was: each file serialized on its own, so the response is encoded twice."""
    turns = build_turns(deepgram)
    return {
        "turns": turns,
        "deepgram.json": json.dumps(deepgram).encode(),
        "transcript.json": json.dumps(turns).encode(),
        "cache entry": json.dumps({"deepgram": deepgram, "turns": turns}).encode(),
    }


def after(deepgram: dict) -> dict:
    """The step as the worker now runs it."""
    from services.transcription.outputs import serialize

    turns = build_turns(deepgram)
    out = serialize(deepgram, turns)
    return {
        "turns": turns,
        "deepgram.json": out.deepgram,
        "transcript.json": out.transcript,
        "cache entry": out.cache_entry,
    }


def profile(step, deepgram: dict, runs: int) -> str:
    profiler = cProfile.Profile()
    profiler.enable()
    for _ in range(runs):
        step(deepgram)
    profiler.disable()
    out = io.StringIO()
    stats = pstats.Stats(profiler, stream=out).sort_stats("tottime")
    stats.print_stats(6)
    # Keep the header lines and the table, drop the blank padding.
    return "\n".join(line for line in out.getvalue().splitlines() if line.strip())


def median_ms(step, deepgram: dict, runs: int, rounds: int = 15) -> float:
    """Median time of one run, over several rounds of `runs` runs, with no profiler attached."""
    per_run = []
    for _ in range(rounds):
        start = time.perf_counter()
        for _ in range(runs):
            step(deepgram)
        per_run.append((time.perf_counter() - start) / runs * 1000)
    return statistics.median(per_run)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("deepgram_json", help="a saved Deepgram response")
    parser.add_argument("--runs", type=int, default=300, help="runs of the step per measurement")
    parser.add_argument("--only-before", action="store_true", help="skip the after version")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    try:
        with open(args.deepgram_json, "rb") as file:
            deepgram = json.loads(file.read())
        utterances = len(deepgram["results"]["utterances"])
    except OSError as error:  # missing, unreadable, or a folder
        sys.exit(f"Error: cannot read {args.deepgram_json}: {error.strerror or error}")
    except ValueError:  # not JSON, or not UTF-8
        sys.exit(f"Error: {args.deepgram_json} is not a JSON file")
    except (KeyError, TypeError):
        sys.exit(f"Error: {args.deepgram_json} is not a saved Deepgram response (no results.utterances)")
    print(f"input: {args.deepgram_json}, {utterances} utterances, {args.runs} runs per measurement\n")

    versions = [("BEFORE", before)] + ([] if args.only_before else [("AFTER", after)])
    for name, step in versions:
        print(f"== {name}: cProfile, top functions by own time ==")
        print(profile(step, deepgram, args.runs), "\n")

    if args.only_before:
        return
    old, new = before(deepgram), after(deepgram)
    print("== outputs, BEFORE vs AFTER ==")
    for key in old:
        print(f"{key:16} identical: {old[key] == new[key]}")
    assert old == new, "the two versions produced different output"
    t_before, t_after = (median_ms(step, deepgram, args.runs) for _, step in versions)
    print("\n== wall-clock time of one run, median, no profiler ==")
    print(f"BEFORE {t_before:.3f} ms   AFTER {t_after:.3f} ms   change {(t_after / t_before - 1) * 100:+.1f}%")


if __name__ == "__main__":
    main()
