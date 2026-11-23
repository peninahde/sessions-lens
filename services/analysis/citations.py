"""Prepare the transcript for the model and check the model's citations.

Pure functions with no service dependencies: the worker and the local citation
test run exactly the same check.
"""

FEELINGS = (
    "happy", "joyful", "proud", "grateful", "hopeful", "relieved", "calm",
    "sad", "lonely", "grieving", "hurt", "disappointed",
    "anxious", "afraid", "overwhelmed", "insecure",
    "frustrated", "angry", "resentful",
    "ashamed", "guilty", "embarrassed",
    "confused", "numb",
    "mixed", "unclear",
)
MAX_QUESTIONS = 3


def format_exchanges(turns: list[dict], roles: dict[str, str]) -> str:
    """One line per turn with its ID and role, a blank line before each therapist turn,
    so the model reads the session as short therapist/client exchanges."""
    lines = []
    for turn in turns:
        role = roles[turn["speaker"]].upper()
        if role == "THERAPIST" and lines:
            lines.append("")
        lines.append(f"[{turn['id']}] {role}: {turn['text']}")
    return "\n".join(lines)


def citation_problem(turn_ids, turns_by_id: dict[str, dict], roles: dict[str, str]) -> str | None:
    """Why an item's evidence cannot be shown, or None if every cited turn is a client turn here."""
    if not isinstance(turn_ids, list) or not turn_ids:
        return "cites no client turn"
    for turn_id in turn_ids:
        turn = turns_by_id.get(turn_id)
        if turn is None:
            return f"cites {turn_id}, which is not in this session"
        if roles[turn["speaker"]] != "client":
            return f"uses therapist turn {turn_id} as client evidence"
    return None


def check_analysis(answer: dict, turns: list[dict], roles: dict[str, str]) -> dict:
    """Keep findings and questions whose citations hold up; reject the rest with a reason."""
    turns_by_id = {turn["id"]: turn for turn in turns}
    findings, questions, rejected = [], [], []

    for item in answer.get("findings", []):
        problem = citation_problem(item.get("client_turn_ids"), turns_by_id, roles)
        if problem is None and item.get("feeling") not in FEELINGS:
            problem = f"unknown feeling {item.get('feeling')!r}"
        if problem is None and not str(item.get("topic", "")).strip():
            problem = "has no topic"
        if problem:
            rejected.append({"kind": "finding", "item": item, "reason": problem})
        else:
            findings.append(item)

    for item in answer.get("questions", []):
        problem = citation_problem(item.get("client_turn_ids"), turns_by_id, roles)
        if problem is None and len(questions) == MAX_QUESTIONS:
            problem = f"more than {MAX_QUESTIONS} questions"
        if problem:
            rejected.append({"kind": "question", "item": item, "reason": problem})
        else:
            questions.append(item)

    return {
        "findings": findings,
        "questions": questions,
        "rejected": rejected,
        "enough_evidence": bool(answer.get("enough_evidence", True)),
        "evidence_note": answer.get("evidence_note", ""),
    }
