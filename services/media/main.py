import asyncio
import json
import signal
import tempfile
from pathlib import Path

from common import rabbit, storage, tracing

STAGE = "media"


async def ffmpeg(*args: str) -> None:
    """Run FFmpeg without blocking the event loop; raise with its last error lines on failure."""
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    if process.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {stderr.decode()[-300:].strip()}")


async def process_media(job: dict, workdir: Path) -> dict:
    """Download the original, produce the excerpt clip and its audio, upload both.

    Returns the storage locations of the clip and the audio.
    """
    s3 = storage.client()
    original = workdir / "original.mp4"
    await asyncio.to_thread(s3.download_file, storage.BUCKET, job["original_key"], str(original))

    if job["source"] == "full_video":
        clip = workdir / "clip.mp4"
        # -ss before -i seeks fast; re-encoding makes the cut frame-accurate, so second 0
        # of the clip is exactly the excerpt start and transcript times line up.
        await ffmpeg(
            "-ss", str(job["start_seconds"]), "-i", str(original), "-t", str(job["duration_seconds"]),
            "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(clip),
        )
        clip_key = storage.job_key(job["job_id"], "clip.mp4")
        await asyncio.to_thread(
            s3.upload_file, str(clip), storage.BUCKET, clip_key, ExtraArgs={"ContentType": "video/mp4"}
        )
    else:
        # A pre-cut clip is used as supplied: no copy, the original is the clip.
        clip, clip_key = original, job["original_key"]

    # 16 kHz mono FLAC: lossless, small, and enough for speech recognition.
    audio = workdir / "audio.flac"
    await ffmpeg("-i", str(clip), "-vn", "-ac", "1", "-ar", "16000", str(audio))
    audio_key = storage.job_key(job["job_id"], "audio.flac")
    await asyncio.to_thread(
        s3.upload_file, str(audio), storage.BUCKET, audio_key, ExtraArgs={"ContentType": "audio/flac"}
    )

    return {"clip": clip_key, "audio": audio_key}


async def main() -> None:
    tracing.setup("media")
    connection = await rabbit.connect()
    channel = await connection.channel()
    # Take one message at a time; the next one is delivered after this one is acked.
    await channel.set_qos(prefetch_count=1)
    await rabbit.declare_queues(channel)

    async def report(job_id: str, stage: str, status: str, **extra) -> None:
        await rabbit.publish(
            channel, rabbit.EVENTS_QUEUE,
            {"job_id": job_id, "stage": stage, "status": status, **extra},
        )

    async def on_job(message) -> None:
        # The ack is sent when this block ends, after the work and the reports.
        # If the container dies inside it, or the work raises, RabbitMQ redelivers the message
        # (requeue=True); after rabbit.MAX_ATTEMPTS deliveries it moves to dead.letters.
        async with message.process(requeue=True):
            job = json.loads(message.body)
            job_id = job["job_id"]
            with tracing.stage_span(
                "media.process", message.headers, job_id, queue=rabbit.MEDIA_QUEUE, attempt=rabbit.attempt(message),
            ) as span:
                print(f"job {job_id}: media stage started", flush=True)
                await report(job_id, STAGE, "running")
                try:
                    with tempfile.TemporaryDirectory() as workdir:
                        files = await process_media(job, Path(workdir))
                except Exception as error:
                    print(f"job {job_id}: media stage failed: {error}", flush=True)
                    status, reason = rabbit.failure(message, error)
                    await report(job_id, STAGE, status, reason=reason)
                    raise
                await report(job_id, STAGE, "finished", files=files)
                # Hand over to transcription: only the job ID and the audio location travel.
                await rabbit.publish(channel, rabbit.TRANSCRIBE_QUEUE, {"job_id": job_id, "audio_key": files["audio"]})
                await report(job_id, "transcription", "waiting")
                print(f"job {job_id}: media stage finished", flush=True)

    queue = await channel.get_queue(rabbit.MEDIA_QUEUE)
    await queue.consume(on_job)
    print("media worker waiting for jobs", flush=True)

    # Python runs as PID 1 in the container, where SIGTERM is ignored unless handled,
    # so without this `docker compose stop` would wait 10 s and then kill the worker.
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    await connection.close()
    tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
