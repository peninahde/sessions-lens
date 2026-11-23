"""Turn Deepgram's response into speaker turns.

Pure function with no service dependencies, so it can be tested and profiled on a
saved deepgram.json without RabbitMQ, S3 or a network call.
"""


def build_turns(deepgram: dict) -> list[dict]:
    """Merge consecutive utterances of the same speaker into one turn.

    Deepgram splits speech into utterances at pauses, so one person talking for a
    minute can come back as several utterances. A turn is everything one speaker
    says until the other speaker starts. Times are seconds from the start of the audio.
    """
    turns: list[dict] = []
    for utterance in deepgram.get("results", {}).get("utterances", []):
        text = utterance["transcript"].strip()
        if not text:
            continue
        speaker = f"speaker_{utterance.get('speaker', 0)}"
        if turns and turns[-1]["speaker"] == speaker:
            turns[-1]["end"] = round(utterance["end"], 2)
            turns[-1]["text"] += " " + text
        else:
            turns.append({
                "id": f"t{len(turns) + 1}",
                "speaker": speaker,
                "start": round(utterance["start"], 2),
                "end": round(utterance["end"], 2),
                "text": text,
            })
    return turns
