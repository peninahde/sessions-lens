"""Checks for uploaded transcripts and confirmed speaker roles.

Pure functions with no service dependencies, so they can be tested locally.
Both raise ValueError with a message the API returns to the user.
"""

ROLES = ("client", "therapist")


def number_turns(turns: list[dict], duration_seconds: float) -> list[dict]:
    """Check uploaded turns and give them IDs t1, t2, ... in the stored turn format.

    The API assigns the IDs itself so later citation checks can trust them.
    Times are seconds from the start of the excerpt.
    """
    if not turns:
        raise ValueError("the transcript has no turns")
    numbered = []
    previous_start = 0.0
    for index, turn in enumerate(turns, start=1):
        where = f"turn {index}"
        if not turn["text"].strip():
            raise ValueError(f"{where}: text is empty")
        if turn["end"] <= turn["start"]:
            raise ValueError(f"{where}: end must be after start")
        if turn["end"] > duration_seconds:
            raise ValueError(f"{where}: ends after the excerpt ({duration_seconds} s)")
        if turn["start"] < previous_start:
            raise ValueError(f"{where}: turns must be in time order")
        previous_start = turn["start"]
        numbered.append({
            "id": f"t{index}",
            "speaker": turn["speaker"],
            "start": turn["start"],
            "end": turn["end"],
            "text": turn["text"].strip(),
        })
    return numbered


def check_roles(roles: dict[str, str], turns: list[dict]) -> None:
    """Every speaker label in the transcript needs a role, and both roles must be present.

    Several labels may share a role, so a speaker that Deepgram split in two
    (speaker_0 and speaker_2) can still be marked as the same person.
    """
    speakers = {turn["speaker"] for turn in turns}
    missing = sorted(speakers - roles.keys())
    unknown = sorted(roles.keys() - speakers)
    if missing:
        raise ValueError(f"no role given for speaker(s): {', '.join(missing)}")
    if unknown:
        raise ValueError(f"speaker(s) not in this transcript: {', '.join(unknown)}")
    for role in ROLES:
        if role not in roles.values():
            raise ValueError(f"no speaker is marked as the {role}")
