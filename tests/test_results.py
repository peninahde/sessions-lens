from services.api.results import build_result, youtube_at

TURNS = [
    {"id": "t1", "speaker": "A", "start": 10.0, "end": 14.0, "text": "I feel sad when I close the shop alone."},
    {"id": "t2", "speaker": "B", "start": 15.0, "end": 16.0, "text": "Tell me more."},
    {"id": "t3", "speaker": "A", "start": 2.0, "end": 6.0, "text": "I love training someone new."},
]
ROLES = {"A": "client", "B": "therapist"}


def test_youtube_link_adds_excerpt_start():
    assert youtube_at("https://www.youtube.com/watch?v=abc", 135.7) == "https://www.youtube.com/watch?v=abc&t=135s"


def test_groups_mentions_by_topic_in_time_order_with_quotes_from_transcript():
    analysis = {
        "findings": [
            {"topic": "Work", "feeling": "sad", "detail": "x", "client_turn_ids": ["t1"]},
            {"topic": "work ", "feeling": "happy", "detail": "y", "client_turn_ids": ["t3"]},
        ],
        "questions": [], "rejected": [], "enough_evidence": True,
    }

    result = build_result(analysis, TURNS, ROLES, "https://youtu.be/abc", start_seconds=120)

    [work] = result["topics"]
    assert work["feelings"] == ["happy", "sad"]
    assert [m["feeling"] for m in work["mentions"]] == ["happy", "sad"]  # time order: t3 before t1
    first = work["mentions"][0]["evidence"][0]
    assert first == {
        "turn_id": "t3", "mark": None, "speaker": "client", "start": 2.0, "end": 6.0,
        "quote": "I love training someone new.", "youtube_url": "https://youtu.be/abc?t=122s",
    }


def test_media_sessions_point_each_quote_at_a_stored_clip_link():
    analysis = {
        "findings": [{"topic": "work", "feeling": "happy", "detail": "y", "client_turn_ids": ["t3"]}],
        "questions": [], "rejected": [], "enough_evidence": True,
    }
    with_clip = build_result(analysis, TURNS, ROLES, "https://youtu.be/abc", 120, "/jobs/j1/clip-link")
    assert with_clip["topics"][0]["mentions"][0]["evidence"][0]["stored_clip_link"] == "/jobs/j1/clip-link?at=2.0"

    # Transcript-only sessions have no stored clip, so no such key appears.
    without_clip = build_result(analysis, TURNS, ROLES, "https://youtu.be/abc", 120)
    assert "stored_clip_link" not in without_clip["topics"][0]["mentions"][0]["evidence"][0]


def test_search_finds_a_topic_across_sessions_with_titles_and_filters_by_feeling():
    from services.api.results import search_topics

    def session(job_id, title, topic, feeling):
        mention = {"feeling": feeling, "detail": "", "evidence": [{"quote": "..."}]}
        return {"job_id": job_id, "title": title, "topics": [
            {"topic": topic, "feelings": [feeling], "mentions": [mention]},
            {"topic": "family", "feelings": ["sad"], "mentions": [{**mention, "feeling": "sad"}]},
        ]}

    sessions = [session("j1", "Session one", "work stress", "sad"), session("j2", "Session two", "work", "happy")]

    hits = search_topics("  WORK ", sessions)
    assert [(h["title"], h["topic"]) for h in hits] == [("Session one", "work stress"), ("Session two", "work")]

    assert [h["job_id"] for h in search_topics("work", sessions, feeling="happy")] == ["j2"]
    assert search_topics("holiday", sessions) == []


def test_findings_and_questions_get_stable_ids_and_carry_the_reviewers_mark():
    analysis = {
        "findings": [
            {"topic": "work", "feeling": "sad", "detail": "x", "client_turn_ids": ["t1"]},
            {"topic": "work", "feeling": "happy", "detail": "y", "client_turn_ids": ["t3"]},
        ],
        "questions": [{"question": "What changed?", "reason": "r", "client_turn_ids": ["t1"]}],
        "rejected": [], "enough_evidence": True,
    }
    mark = {"verdict": "disagree", "note": "more anxious than sad", "updated_at": "now"}
    result = build_result(analysis, TURNS, ROLES, "https://youtu.be/abc", 0, marks={"f0": mark})

    [work] = result["topics"]
    by_id = {m["id"]: m for m in work["mentions"]}
    assert set(by_id) == {"f0", "f1"}          # ids follow the analysis order, not the time order
    assert by_id["f0"]["mark"] == mark and by_id["f1"]["mark"] is None
    quote = {"verdict": "unsure", "note": "", "updated_at": "now"}
    marked_quote = build_result(analysis, TURNS, ROLES, "https://youtu.be/abc", 0, marks={"t1": quote})
    cited = {e["turn_id"]: e for m in marked_quote["topics"][0]["mentions"] for e in m["evidence"]}
    assert cited["t1"]["mark"] == quote and cited["t3"]["mark"] is None
    assert result["questions"][0]["id"] == "q0" and result["questions"][0]["mark"] is None

    from services.api.results import item_ids
    assert item_ids(analysis) == {"f0", "f1", "q0"}


def test_search_also_finds_a_subject_by_feeling_or_detail_when_the_topic_names_differ():
    """The model names the same subject differently in each session; both details say 'guilty'."""
    from services.api.results import search_topics

    def mention(feeling, detail):
        return {"id": "f0", "mark": None, "feeling": feeling, "detail": detail, "evidence": [{"quote": "..."}]}

    sessions = [
        {"job_id": "j1", "title": "One", "topics": [
            {"topic": "oversleeping", "feelings": ["guilty"], "mentions": [mention("guilty", "Feels guilty after going back to sleep.")]},
            {"topic": "waking up", "feelings": ["sad"], "mentions": [mention("sad", "Sees no point in getting up.")]},
        ]},
        {"job_id": "j2", "title": "Two", "topics": [
            {"topic": "socializing with friends", "feelings": ["guilty"], "mentions": [mention("guilty", "Does not want to bring friends down.")]},
            {"topic": "family", "feelings": ["sad"], "mentions": [mention("sad", "Her parents were going through a hard time. Guilt about it.")]},
        ]},
    ]

    # "guilt" is in no topic name, but it is in details and feelings of both sessions.
    hits = search_topics("guilt", sessions)
    assert [(h["title"], h["topic"], h["matched_in"]) for h in hits] == [
        ("One", "oversleeping", "feeling"), ("Two", "socializing with friends", "feeling"),
        ("Two", "family", "detail"),
    ]
    assert [h["topic"] for h in search_topics("guilty", sessions)] == ["oversleeping", "socializing with friends"]

    # A topic-name match still wins, keeps all its mentions and comes first.
    hits = search_topics("family", sessions)
    assert [(h["topic"], h["matched_in"]) for h in hits] == [("family", "topic")]

    # No query with a feeling lists every mention of that feeling, across both sessions.
    hits = search_topics(None, sessions, feeling="sad")
    assert [(h["title"], h["topic"], h["matched_in"]) for h in hits] == [("One", "waking up", "feeling"), ("Two", "family", "feeling")]

    # The feeling filter still narrows a query.
    assert [h["topic"] for h in search_topics("guilt", sessions, feeling="sad")] == ["family"]
    assert search_topics("holiday", sessions) == []
