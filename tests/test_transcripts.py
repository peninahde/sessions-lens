import pytest

from services.api.transcripts import check_roles, number_turns


def turn(speaker: str, start: float, end: float, text: str = "Hello.") -> dict:
    return {"speaker": speaker, "start": start, "end": end, "text": text}


def test_numbers_turns_and_trims_text():
    turns = number_turns([turn("A", 0, 2, " Hi. "), turn("B", 2, 5)], duration_seconds=10)
    assert [(t["id"], t["speaker"], t["text"]) for t in turns] == [("t1", "A", "Hi."), ("t2", "B", "Hello.")]


@pytest.mark.parametrize(("turns", "message"), [
    ([], "no turns"),
    ([turn("A", 0, 2, "  ")], "text is empty"),
    ([turn("A", 3, 3)], "end must be after start"),
    ([turn("A", 0, 11)], "ends after the excerpt"),
    ([turn("A", 5, 6), turn("B", 1, 2)], "time order"),
])
def test_rejects_bad_turns(turns, message):
    with pytest.raises(ValueError, match=message):
        number_turns(turns, duration_seconds=10)


TRANSCRIPT = [turn("speaker_0", 0, 1), turn("speaker_1", 1, 2), turn("speaker_2", 2, 3)]


def test_roles_may_share_a_role():
    check_roles({"speaker_0": "therapist", "speaker_1": "client", "speaker_2": "client"}, TRANSCRIPT)


@pytest.mark.parametrize(("roles", "message"), [
    ({"speaker_0": "therapist", "speaker_1": "client"}, "no role given for speaker.*speaker_2"),
    ({"speaker_0": "therapist", "speaker_1": "client", "speaker_2": "client", "speaker_9": "client"}, "not in this transcript"),
    ({"speaker_0": "therapist", "speaker_1": "therapist", "speaker_2": "therapist"}, "no speaker is marked as the client"),
])
def test_rejects_bad_roles(roles, message):
    with pytest.raises(ValueError, match=message):
        check_roles(roles, TRANSCRIPT)
