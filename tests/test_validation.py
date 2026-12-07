"""Input rules for submitted sessions. Offline: no stack, no model calls."""

import pytest
from pydantic import ValidationError

from services.api.main import SessionIn

BASE = {"start_seconds": 0, "duration_seconds": 60, "source": "clip"}


def make(title="Session", url="https://www.youtube.com/watch?v=abc"):
    return SessionIn(title=title, youtube_url=url, **BASE)


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/watch?v=abc", "https://youtube.com/watch?v=abc",
    "https://m.youtube.com/watch?v=abc", "https://youtu.be/abc",
])
def test_youtube_links_are_accepted(url):
    assert str(make(url=url).youtube_url).startswith("https://")


@pytest.mark.parametrize("url", [
    "http://www.youtube.com/watch?v=abc",        # not https
    "https://evil.example/watch?v=abc",          # not YouTube
    "https://youtube.com.evil.example/x",        # a look-alike host
    "https://notyoutube.com/watch?v=abc",
])
def test_other_links_are_rejected_because_quote_links_open_them(url):
    with pytest.raises(ValidationError, match="youtube"):
        make(url=url)


def test_a_blank_title_is_rejected_and_padding_is_trimmed():
    with pytest.raises(ValidationError, match="blank"):
        make(title="   ")
    assert make(title="  Depression 1  ").title == "Depression 1"


@pytest.mark.parametrize("field,value", [
    ("start_seconds", True),     # a boolean is not a number of seconds
    ("start_seconds", "5"),      # numbers as text are not read as numbers
    ("duration_seconds", None),
    ("start_seconds", -1),
    ("duration_seconds", 0),
    ("duration_seconds", 3601),
    ("duration_seconds", float("inf")),
    ("start_seconds", float("nan")),
])
def test_times_must_be_real_numbers_in_range(field, value):
    with pytest.raises(ValidationError, match=field):
        SessionIn(title="Session", youtube_url="https://youtu.be/abc", **{**BASE, field: value})


@pytest.mark.parametrize("turn", [
    {"speaker": "A", "start": True, "end": 2, "text": "x"},
    {"speaker": "A", "start": 0, "end": "2", "text": "x"},
    {"speaker": "A", "start": 0, "end": float("nan"), "text": "x"},
    {"speaker": "", "start": 0, "end": 2, "text": "x"},
    {"speaker": "A", "start": 0, "end": 2},
])
def test_a_malformed_turn_is_rejected(turn):
    with pytest.raises(ValidationError, match="turns.0"):
        SessionIn(title="Session", youtube_url="https://youtu.be/abc", start_seconds=0, duration_seconds=60,
                  source="transcript", turns=[turn])
