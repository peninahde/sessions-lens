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
