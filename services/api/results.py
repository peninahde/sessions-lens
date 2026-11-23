"""Build what the user sees from the checked analysis and the stored transcript.

Quotes, speakers, times and links always come from the transcript, never from the model's
text: the model only supplies turn IDs. Pure functions, testable without the services.
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def youtube_at(url: str, seconds: float) -> str:
    """The same YouTube URL, opening at the given second of the original video."""
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    query["t"] = f"{int(seconds)}s"
    return urlunsplit(parts._replace(query=urlencode(query)))


def evidence(
    turn_ids: list[str], turns_by_id: dict, roles: dict, youtube_url: str, start_seconds: float,
    clip_link_path: str | None = None, marks: dict[str, dict] | None = None,
) -> list[dict]:
    items = []
    for turn_id in turn_ids:
        turn = turns_by_id[turn_id]
        item = {
            "turn_id": turn_id,
            "mark": (marks or {}).get(turn_id),  # the reviewer's mark on this quote, if any
            "speaker": roles[turn["speaker"]],
            "start": turn["start"],
            "end": turn["end"],
            "quote": turn["text"],
            # Excerpt time + where the excerpt starts = time in the original video.
            "youtube_url": youtube_at(youtube_url, start_seconds + turn["start"]),
        }
        if clip_link_path:
            # Not a link itself: requesting it makes a fresh time-limited link for the owner.
            item["stored_clip_link"] = f"{clip_link_path}?at={turn['start']}"
        items.append(item)
    return items


def build_result(
    analysis: dict, turns: list[dict], roles: dict, youtube_url: str, start_seconds: float,
    clip_link_path: str | None = None, marks: dict[str, dict] | None = None,
) -> dict:
    """Group findings by topic, each topic's mentions in time order so a change of feeling shows.

    Every finding and question gets an ID from its position in the checked analysis (f0, f1, ...
    and q0, q1, ...). That list never changes for a job, so the reviewer's marks can refer to it.
    A quote is marked by its transcript turn ID (t3).
    """
    marks = marks or {}
    turns_by_id = {turn["id"]: turn for turn in turns}

    def cite(item: dict) -> list[dict]:
        return evidence(item["client_turn_ids"], turns_by_id, roles, youtube_url, start_seconds, clip_link_path, marks)

    topics: dict[str, dict] = {}
    for position, finding in enumerate(analysis["findings"]):
        name = finding["topic"].strip().lower()
        topics.setdefault(name, {"topic": name, "mentions": []})["mentions"].append({
            "id": f"f{position}",
            "mark": marks.get(f"f{position}"),
            "feeling": finding["feeling"],
            "detail": finding.get("detail", ""),
            "evidence": cite(finding),
        })
    for topic in topics.values():
        topic["mentions"].sort(key=lambda mention: mention["evidence"][0]["start"])
        topic["feelings"] = sorted({mention["feeling"] for mention in topic["mentions"]})

    return {
        "topics": sorted(topics.values(), key=lambda t: t["mentions"][0]["evidence"][0]["start"]),
        "questions": [
            {"id": f"q{position}", "mark": marks.get(f"q{position}"),
             "question": q["question"], "reason": q.get("reason", ""), "evidence": cite(q)}
            for position, q in enumerate(analysis["questions"])
        ],
        "enough_evidence": analysis["enough_evidence"],
        "evidence_note": analysis.get("evidence_note", ""),
        "rejected": analysis["rejected"],
        "model": analysis.get("model"),
    }


def search_topics(query: str, results: list[dict], feeling: str | None = None) -> list[dict]:
    """Find a topic across sessions. `results` holds one entry per session: the build_result
    output plus job_id and title. The query matches inside a topic name, ignoring case.

    With `feeling`, only mentions with that feeling are kept; a topic with none left is dropped.
    Sessions keep the order they came in, so each hit says which session it came from.
    """
    needle = query.strip().lower()
    wanted = feeling.strip().lower() if feeling else None
    hits = []
    for result in results:
        for topic in result["topics"]:
            if needle not in topic["topic"]:
                continue
            mentions = [m for m in topic["mentions"] if wanted is None or m["feeling"] == wanted]
            if mentions:
                hits.append({
                    "job_id": result["job_id"],
                    "title": result["title"],
                    "topic": topic["topic"],
                    "feelings": sorted({m["feeling"] for m in mentions}),
                    "mentions": mentions,
                })
    return hits


def item_ids(analysis: dict) -> set[str]:
    """The IDs a reviewer can mark: the kept findings and questions of this analysis."""
    return (
        {f"f{i}" for i in range(len(analysis["findings"]))}
        | {f"q{i}" for i in range(len(analysis["questions"]))}
    )
