from services.transcription.turns import build_turns


def utterance(speaker: int, start: float, end: float, text: str) -> dict:
    return {"speaker": speaker, "start": start, "end": end, "transcript": text}


def test_merges_same_speaker_and_numbers_turns():
    response = {"results": {"utterances": [
        utterance(0, 0.5, 2.0, "How was your week?"),
        utterance(1, 2.4, 5.0, "Busy."),
        utterance(1, 5.6, 9.123, "I trained someone new."),
        utterance(1, 9.5, 9.9, "   "),  # empty utterances are dropped
        utterance(0, 10.0, 11.0, "And how did that feel?"),
    ]}}

    assert build_turns(response) == [
        {"id": "t1", "speaker": "speaker_0", "start": 0.5, "end": 2.0, "text": "How was your week?"},
        {"id": "t2", "speaker": "speaker_1", "start": 2.4, "end": 9.12, "text": "Busy. I trained someone new."},
        {"id": "t3", "speaker": "speaker_0", "start": 10.0, "end": 11.0, "text": "And how did that feel?"},
    ]


def test_no_speech_gives_no_turns():
    assert build_turns({"results": {"utterances": []}}) == []
    assert build_turns({}) == []
