"""Local citation test: a prepared model answer with one valid item and one bad citation,
run through the same check the analysis worker uses. Fictional text, no model calls."""

from services.analysis.citations import check_analysis, format_exchanges

TURNS = [
    {"id": "t1", "speaker": "speaker_0", "start": 0.0, "end": 3.0, "text": "How has work been?"},
    {"id": "t2", "speaker": "speaker_1", "start": 3.5, "end": 9.0,
     "text": "I love the shifts when I train someone new."},
    {"id": "t3", "speaker": "speaker_0", "start": 9.5, "end": 11.0, "text": "Were you sad?"},
    {"id": "t4", "speaker": "speaker_1", "start": 11.5, "end": 14.0, "text": "No, mostly frustrated."},
]
ROLES = {"speaker_0": "therapist", "speaker_1": "client"}


# The prepared model answer: one valid item and one bad citation. tools/citation_demo.py prints the
# outcome of the same check for the video.
PREPARED_ANSWER = {
    "findings": [
        {"topic": "work", "feeling": "happy", "detail": "enjoys training", "client_turn_ids": ["t2"]},
        # Bad: the evidence is the therapist's question, not the client's words.
        {"topic": "work", "feeling": "sad", "detail": "", "client_turn_ids": ["t3"]},
    ],
    "questions": [],
    "enough_evidence": True,
}


def test_keeps_valid_item_and_rejects_bad_citation():
    answer = PREPARED_ANSWER

    result = check_analysis(answer, TURNS, ROLES)

    assert [f["feeling"] for f in result["findings"]] == ["happy"]
    assert result["rejected"] == [{
        "kind": "finding",
        "item": answer["findings"][1],
        "reason": "uses therapist turn t3 as client evidence",
    }]


def test_rejects_missing_and_unknown_ids():
    answer = {"findings": [
        {"topic": "work", "feeling": "frustrated", "client_turn_ids": []},
        {"topic": "work", "feeling": "frustrated", "client_turn_ids": ["t4", "t99"]},
    ]}
    reasons = [r["reason"] for r in check_analysis(answer, TURNS, ROLES)["rejected"]]
    assert reasons == ["cites no client turn", "cites t99, which is not in this session"]


def test_keeps_at_most_three_questions():
    question = {"question": "What feels different?", "reason": "", "client_turn_ids": ["t2"]}
    result = check_analysis({"questions": [question] * 4}, TURNS, ROLES)
    assert len(result["questions"]) == 3
    assert result["rejected"][0]["reason"] == "more than 3 questions"


def test_formats_exchanges_with_ids_and_roles():
    assert format_exchanges(TURNS[:2], ROLES) == (
        "[t1] THERAPIST: How has work been?\n"
        "[t2] CLIENT: I love the shifts when I train someone new."
    )


def test_a_badly_shaped_model_answer_rejects_items_instead_of_crashing_the_job():
    answer = {
        "findings": [
            "not an object",
            {"topic": "work", "feeling": "sad", "client_turn_ids": [{"a": 1}]},   # an unhashable "ID"
            {"topic": 5, "feeling": "sad", "client_turn_ids": ["t2"]},             # topic is not text
            {"topic": "work", "feeling": "happy", "client_turn_ids": ["t2"]},      # the one good item
        ],
        "questions": [3, {"question": "  ", "reason": "", "client_turn_ids": ["t2"]}],
    }
    result = check_analysis(answer, TURNS, ROLES)

    assert [f["feeling"] for f in result["findings"]] == ["happy"]
    assert [r["reason"] for r in result["rejected"]] == [
        "is not an object",
        "cites a malformed turn ID (dict), not a turn ID",
        "has no topic",
        "is not an object",
        "has no question text",
    ]
    for answer in (None, "text", {"findings": None, "questions": "x"}):   # whole answer the wrong shape
        assert check_analysis(answer, TURNS, ROLES)["findings"] == []
