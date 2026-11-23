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
        "turn_id": "t3", "speaker": "client", "start": 2.0, "end": 6.0,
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
