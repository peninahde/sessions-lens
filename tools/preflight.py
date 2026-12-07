"""Check that the system is ready to film. Read-only: it changes nothing and makes no paid calls.

    uv run python -m tools.preflight

Expected before filming: all services up, alice has exactly the two finished depression sessions with
no marks, the third excerpt has NOT been run (so Deepgram is called for real on camera), bob has no
sessions, and the analysis worker is listening.
"""

import json
import os
import subprocess
import urllib.error
import urllib.request

os.environ.setdefault("S3_ENDPOINT", "http://127.0.0.1:8333")
os.environ.setdefault("S3_ACCESS_KEY", "sessions")
os.environ.setdefault("S3_SECRET_KEY", "sessions-local-secret")

from common import storage  # noqa: E402

API = os.environ.get("API_URL", "http://127.0.0.1:8000")
KEYS = {"alice": os.environ.get("ALICE_KEY", "alice-local-test-key"), "bob": os.environ.get("BOB_KEY", "bob-local-test-key")}
SERVICES = ["analysis", "api", "media", "rabbitmq", "seaweedfs", "transcription"]
problems: list[str] = []


def api(path: str, user: str = "alice"):
    request = urllib.request.Request(API + path, headers={"X-API-Key": KEYS[user]})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def check(ok: bool, good: str, bad: str) -> None:
    print(("  ok    " if ok else "  FIX   ") + (good if ok else bad))
    if not ok:
        problems.append(bad)


def run(*command: str) -> str:
    """The command's output, or "" if it cannot run (then every service shows as missing)."""
    try:
        return subprocess.run(command, check=False, capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def main() -> None:
    print("Services")
    rows = [json.loads(line) for line in run("docker", "compose", "ps", "--format", "json").splitlines() if line.strip()]
    state = {row["Service"]: row["State"] + (f" ({row['Health']})" if row.get("Health") else "") for row in rows}
    for name in SERVICES:
        check(state.get(name, "missing").startswith("running"), f"{name}: {state[name]}" if name in state else name,
              f"{name} is {state.get(name, 'missing')}: run docker compose up --build -d")

    print("API")
    try:
        check(api("/health")["status"] == "ok", "health ok", "health is not ok")
    except (urllib.error.URLError, OSError):
        check(False, "", f"the API does not answer at {API}")
        return finish()
    try:
        urllib.request.urlopen(urllib.request.Request(API + "/sessions"), timeout=10)
        check(False, "", "/sessions answered without a key")
    except urllib.error.HTTPError as error:
        check(error.code == 401, "no key gives 401", f"no key gave {error.code}, expected 401")

    print("Library")
    sessions = api("/sessions")["sessions"]
    titles = sorted(f'{s["title"]} ({s["stage"]}/{s["status"]})' for s in sessions)
    check(titles == ["Depression 1 (analysis/finished)", "Depression 2 (analysis/finished)"],
          "alice has Depression 1 and Depression 2, both finished",
          f"alice's library should be exactly the two finished depression sessions, it has: {titles}")
    marks = 0
    for session in sessions:
        if session["status"] == "finished":
            result = api(f'/jobs/{session["job_id"]}/result')
            marks += sum(1 for t in result["topics"] for m in t["mentions"] if m["mark"]) + sum(1 for q in result["questions"] if q["mark"])
    check(marks == 0, "no review marks left on the first two sessions", f"{marks} review mark(s) exist: delete them before filming")
    check(api("/sessions", "bob")["sessions"] == [], "bob's library is empty", "bob has sessions; his library should be empty")
    check(any(s["title"] == "Depression 1" for s in sessions) and api("/search?q=guilt")["hits"] != [], "search for 'guilt' finds hits", "search for 'guilt' finds nothing")

    print("Third excerpt")
    s3 = storage.client()
    cached = [o["Key"] for page in s3.get_paginator("list_objects_v2").paginate(Bucket=storage.BUCKET, Prefix="cache/transcripts/")
              for o in page.get("Contents", [])]
    check(len(cached) == 2, "2 cached transcripts (the two depression sessions): the third excerpt has not been run",
          f"{len(cached)} cached transcripts, expected 2: the third excerpt may already have run, "
          "so Deepgram would not be called on camera (see tools.clear_cache)")

    print("Queue and tracing")
    queues = run("docker", "compose", "exec", "-T", "rabbitmq", "rabbitmqctl", "list_queues", "name", "messages_ready", "consumers")
    analyze = next((line.split() for line in queues.splitlines() if line.startswith("analyze")), None)
    check(bool(analyze) and analyze[1] == "0" and analyze[2] == "1", "analyze queue: nothing waiting, 1 consumer",
          f"analyze queue is {analyze}: expected 0 waiting and 1 consumer")
    env = run("docker", "compose", "exec", "-T", "api", "python", "-c",
              "import os;print(bool(os.environ.get('NEW_RELIC_LICENSE_KEY')))").strip()
    check(env == "True", "New Relic key is set in the services", "NEW_RELIC_LICENSE_KEY is empty in the services")
    finish()


def finish() -> None:
    print()
    print("READY TO FILM" if not problems else f"{len(problems)} thing(s) to fix before filming")


if __name__ == "__main__":
    try:
        main()
    except urllib.error.URLError as error:  # the API stopped answering, or answered with an error
        check(False, "", f"the API request failed: {getattr(error, 'code', '')} {error.reason}".replace("  ", " "))
        finish()
