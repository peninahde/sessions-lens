import asyncio
import hashlib
import json
import os
import signal

import httpx

from common import cache, rabbit, storage, tracing
from services.transcription.outputs import serialize
from services.transcription.turns import build_turns

STAGE = "transcription"
DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
DEEPGRAM_OPTIONS = {
    "model": "nova-3",
    "diarize": "true",       # label who speaks (speaker 0, 1, ...)
    "utterances": "true",    # split the text into timed utterances per speaker
    "smart_format": "true",  # punctuation and capitals
}


async def transcribe(job: dict) -> tuple[dict, str]:
    """Get the job's turns, from the cache or from Deepgram, and store them under the job.

    Returns the storage location of the transcript and "hit" or "miss".
    """
    s3 = storage.client()
    audio = await asyncio.to_thread(
        lambda: s3.get_object(Bucket=storage.BUCKET, Key=job["audio_key"])["Body"].read()
    )

    # Same audio and same Deepgram settings: the answer is the same, so do not pay again.
    key = cache.cache_key(hashlib.sha256(audio).hexdigest(), DEEPGRAM_OPTIONS)
    cached = await asyncio.to_thread(cache.lookup, s3, "transcripts", key)
    if not (isinstance(cached, dict) and isinstance(cached.get("deepgram"), dict)
            and isinstance(cached.get("turns"), list) and cached["turns"]):
        cached = None  # missing or damaged: redo the step and overwrite the entry
    status = "hit" if cached else "miss"

    if cached:
        deepgram, turns = cached["deepgram"], cached["turns"]
        outputs = serialize(deepgram, turns)
    else:
        async with httpx.AsyncClient(timeout=300) as http:
            response = await http.post(
                DEEPGRAM_URL,
                params=DEEPGRAM_OPTIONS,
                headers={"Authorization": f"Token {os.environ['DEEPGRAM_API_KEY']}", "Content-Type": "audio/flac"},
                content=audio,
            )
        if response.status_code != 200:
            # Deepgram's error body explains the problem and does not echo the key.
            raise RuntimeError(f"Deepgram returned {response.status_code}: {response.text[:300]}")
        try:
            deepgram = response.json()
        except ValueError as error:
            raise RuntimeError("Deepgram returned a reply that is not JSON") from error

        turns = build_turns(deepgram)
        if not turns:
            raise RuntimeError("Deepgram found no speech in the audio")
        outputs = serialize(deepgram, turns)
        # Saved only after the whole step worked, so a crash never leaves a half entry.
        await asyncio.to_thread(cache.store_bytes, s3, "transcripts", key, outputs.cache_entry)

    def save(name: str, body: bytes) -> str:
        key = storage.job_key(job["job_id"], name)
        s3.put_object(Bucket=storage.BUCKET, Key=key, Body=body, ContentType="application/json")
        return key

    # The raw response is kept so turns can be rebuilt (or profiled) without a new paid call.
    await asyncio.to_thread(save, "deepgram.json", outputs.deepgram)
    transcript_key = await asyncio.to_thread(save, "transcript.json", outputs.transcript)
    # Counts only, never transcript text.
    print(f"job {job['job_id']}: {len(turns)} turns, cache {status}"
          f"{'' if cached else ', 1 Deepgram call'}", flush=True)
    return {"transcript": transcript_key}, status


async def main() -> None:
    tracing.setup("transcription")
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
                "transcription.process", message.headers, job_id, queue=rabbit.TRANSCRIBE_QUEUE, attempt=rabbit.attempt(message),
            ) as span:
                print(f"job {job_id}: transcription started", flush=True)
                await report(job_id, STAGE, "running")
                try:
                    files, cache_status = await transcribe(job)
                    span.set_attribute("cache", cache_status)
                except Exception as error:
                    print(f"job {job_id}: transcription failed: {error}", flush=True)
                    status, reason = rabbit.failure(message, error)
                    await report(job_id, STAGE, status, reason=reason)
                    raise
                await report(job_id, STAGE, "finished", files=files, cache=cache_status)
                # The job now waits for the owner to confirm who is the client and the therapist.
                await report(job_id, "roles", "waiting")
                print(f"job {job_id}: transcription finished", flush=True)

    queue = await channel.get_queue(rabbit.TRANSCRIBE_QUEUE)
    await queue.consume(on_job)
    print("transcription worker waiting for jobs", flush=True)

    # Python runs as PID 1 in the container, where SIGTERM is ignored unless handled,
    # so without this `docker compose stop` would wait 10 s and then kill the worker.
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    await connection.close()
    tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
