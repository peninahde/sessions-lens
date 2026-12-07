"""Play the exact client moment behind a finding, a question or a transcript turn, for the demo.

    uv run python -m tools.play_moment <job_id> f0        # a finding (f0, f1, ...)
    uv run python -m tools.play_moment <job_id> q0        # a suggested question (q0, q1, ...)
    uv run python -m tools.play_moment <job_id> t4        # a transcript turn
    uv run python -m tools.play_moment <job_id> --clip    # just the start of the stored clip
    add --youtube to open the original YouTube moment instead of the stored clip
    add --no-open to check it works without opening the browser

It prints the quote, who said it and when, then opens it in your browser. The time-limited link is
never printed, so a recording does not show it. Only the owner's key (alice by default) gets a link.
"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request

API = os.environ.get("API_URL", "http://127.0.0.1:8000")
KEY = os.environ.get("ALICE_KEY", "alice-local-test-key")


def get(path: str) -> dict:
    request = urllib.request.Request(API + path, headers={"X-API-Key": KEY})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def find(result: dict, item_id: str):
    """(label, evidence) for a finding or question id, or for a quoted transcript turn id."""
    for topic in result["topics"]:
        for mention in topic["mentions"]:
            if mention["id"] == item_id:
                return f"finding {item_id}: {topic['topic']} ({mention['feeling']})", mention["evidence"][0]
    for question in result["questions"]:
        if question["id"] == item_id:
            return f"question {item_id}: {question['question']}", question["evidence"][0]
    for topic in result["topics"]:
        for mention in topic["mentions"]:
            for evidence in mention["evidence"]:
                if evidence["turn_id"] == item_id:
                    return f"quote {item_id}", evidence
    sys.exit(f"no finding, question or quote with id {item_id} in this result")


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args or (len(args) < 2 and "--clip" not in flags):
        sys.exit(__doc__)
    job_id = args[0]
    if "--clip" in flags:
        label, evidence = "stored clip, from the start", None
        link_path, youtube = f"/jobs/{job_id}/clip-link?at=0", None
    else:
        label, evidence = find(get(f"/jobs/{job_id}/result"), args[1])
        link_path, youtube = evidence.get("stored_clip_link"), evidence["youtube_url"]
        print(label)
        quote = evidence["quote"] if len(evidence["quote"]) <= 240 else evidence["quote"][:237] + "..."
        print(f'  {evidence["speaker"]} at {evidence["start"]:g}-{evidence["end"]:g} s: "{quote}"')
    if "--youtube" in flags or not link_path:
        if not youtube:
            sys.exit("this session has no stored clip and no YouTube link for this moment")
        print("  opening the YouTube moment")
        url = youtube
    else:
        url = get(link_path)["url"]  # not printed: the link is time-limited and private
        print(f"  opening the stored clip {'from the start' if '--clip' in flags else 'at that moment'} (link hidden)")
    if "--no-open" not in flags:
        subprocess.run(["open", url], check=True)


if __name__ == "__main__":
    try:
        main()
    except urllib.error.HTTPError as error:
        detail = json.loads(error.read() or b"{}").get("detail", error.reason)
        sys.exit(f"Error: the API answered {error.code}: {detail}")
    except urllib.error.URLError:
        sys.exit(f"Error: the API does not answer at {API} (is the stack running?)")
    except OSError as error:
        sys.exit(f"Error: {error}")
