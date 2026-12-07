"""The media worker with FFmpeg and S3 faked: which FFmpeg commands run for each kind of
session, what is uploaded, and that a failed cut uploads nothing."""

import asyncio
from pathlib import Path

import pytest

from services.media import main as media

FULL_VIDEO = {"job_id": "j1", "source": "full_video", "original_key": "jobs/j1/original.mp4",
              "start_seconds": 704, "duration_seconds": 339}
CLIP = {**FULL_VIDEO, "source": "clip", "original_key": "jobs/j1/upload.mp4"}


@pytest.fixture
def ffmpeg_calls(monkeypatch) -> list[list[str]]:
    """Fake FFmpeg: records each command and writes the output file (the last argument)."""
    calls: list[list[str]] = []

    async def fake_ffmpeg(*args: str) -> None:
        calls.append(list(args))
        Path(args[-1]).write_bytes(f"made by ffmpeg from {Path(args[args.index('-i') + 1]).name}".encode())

    monkeypatch.setattr(media, "ffmpeg", fake_ffmpeg)
    return calls


def run(job, tmp_path):
    return asyncio.run(media.process_media(job, tmp_path))


def test_a_full_video_is_cut_to_the_excerpt_then_its_audio_extracted(s3, ffmpeg_calls, tmp_path):
    s3.objects[FULL_VIDEO["original_key"]] = b"original video"

    files = run(FULL_VIDEO, tmp_path)

    assert files == {"clip": "jobs/j1/clip.mp4", "audio": "jobs/j1/audio.flac"}
    cut, extract = ffmpeg_calls
    assert cut[:2] == ["-ss", "704"] and cut[cut.index("-t") + 1] == "339"
    assert extract[extract.index("-i") + 1].endswith("clip.mp4")  # audio comes from the cut, not the original
    assert s3.objects["jobs/j1/audio.flac"] == b"made by ffmpeg from clip.mp4"


def test_a_supplied_clip_is_used_as_it_is_and_only_its_audio_is_extracted(s3, ffmpeg_calls, tmp_path):
    s3.objects[CLIP["original_key"]] = b"clip video"

    files = run(CLIP, tmp_path)

    assert files == {"clip": "jobs/j1/upload.mp4", "audio": "jobs/j1/audio.flac"}
    assert len(ffmpeg_calls) == 1 and "-ss" not in ffmpeg_calls[0]
    assert set(s3.objects) == {"jobs/j1/upload.mp4", "jobs/j1/audio.flac"}


def test_a_failed_cut_uploads_nothing(s3, monkeypatch, tmp_path):
    s3.objects[FULL_VIDEO["original_key"]] = b"not a video"

    async def broken_ffmpeg(*args):
        raise RuntimeError("ffmpeg failed: Invalid data found when processing input")

    monkeypatch.setattr(media, "ffmpeg", broken_ffmpeg)

    with pytest.raises(RuntimeError, match="Invalid data"):
        run(FULL_VIDEO, tmp_path)
    assert set(s3.objects) == {FULL_VIDEO["original_key"]}


class FakeProcess:
    def __init__(self, returncode: int, stderr: bytes):
        self.returncode, self.stderr = returncode, stderr

    async def communicate(self):
        return b"", self.stderr


def test_ffmpeg_failure_raises_with_only_the_end_of_its_error_output(monkeypatch):
    stderr = b"x" * 500 + b"Invalid data found when processing input\n"

    async def fake_exec(*args, **kwargs):
        return FakeProcess(1, stderr)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(RuntimeError, match="Invalid data found when processing input$") as raised:
        asyncio.run(media.ffmpeg("-i", "in.mp4", "out.flac"))
    assert len(str(raised.value)) < 330
