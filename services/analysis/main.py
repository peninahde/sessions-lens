import asyncio
import json
import os
import signal
from datetime import UTC, datetime
from pathlib import Path

import httpx

from common import cache, rabbit, storage, tracing
from services.analysis.citations import FEELINGS, MAX_QUESTIONS, check_analysis, format_exchanges

STAGE = "analysis"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
MODEL = os.environ.get("ANALYSIS_MODEL", "openrouter/free")
PROMPT = (Path(__file__).parent / "prompt.md").read_text()

TURN_IDS = {"type": "array", "items": {"type": "string"}}
# The shape the model must answer in (OpenRouter structured outputs).
ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["findings", "questions", "enough_evidence", "evidence_note"],
    "properties": {
        "findings": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["topic", "feeling", "detail", "client_turn_ids"],
            "properties": {
                "topic": {"type": "string"},
                "feeling": {"type": "string", "enum": list(FEELINGS)},
                "detail": {"type": "string"},
                "client_turn_ids": TURN_IDS,
            },
        }},
        "questions": {"type": "array", "maxItems": MAX_QUESTIONS, "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["question", "reason", "client_turn_ids"],
            "properties": {
                "question": {"type": "string"},
                "reason": {"type": "string"},
                "client_turn_ids": TURN_IDS,
            },
        }},
        "enough_evidence": {"type": "boolean"},
        "evidence_note": {"type": "string"},
    },
}


async def ask_model(exchanges: str) -> tuple[dict, str]:
    """Send the exchanges to the LLM; return its parsed answer and the model that answered."""
    async with httpx.AsyncClient(timeout=180) as http:
        response = await http.post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
            json={
                "model": MODEL,
                "messages": [
                    {"role": "system", "content": PROMPT},
                    {"role": "user", "content": exchanges},
                ],
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "session_analysis", "strict": True, "schema": ANSWER_SCHEMA},
                },
                # Only route to models that honour response_format.
                "provider": {"require_parameters": True},
                "temperature": 0,
            },
        )
    if response.status_code != 200:
        raise RuntimeError(f"OpenRouter returned {response.status_code}: {response.text[:300]}")
    try:
        body = response.json()
    except ValueError as error:
        raise RuntimeError("OpenRouter returned a reply that is not JSON") from error
    try:
        answer = json.loads(body["choices"][0]["message"]["content"])
    except (KeyError, IndexError, TypeError, json.JSONDecodeError):
        raise RuntimeError("the model did not return the expected JSON answer")
    if not isinstance(answer, dict):
        raise RuntimeError("the model did not return the expected JSON answer")
    # With a router such as openrouter/free, this is the model that actually answered.
    return answer, body.get("model", MODEL)


def _complete(entry) -> bool:
    """A cached analysis with everything the worker and the API read from it."""
    return (
        isinstance(entry, dict)
        and all(isinstance(entry.get(name), list) for name in ("findings", "questions", "rejected"))
        and isinstance(entry.get("enough_evidence"), bool)
        and isinstance(entry.get("model"), str)
    )


async def analyse(job: dict) -> tuple[dict, str]:
    """Get the checked analysis, from the cache or from the model, and store it under the job.

    Returns the storage location and "hit" or "miss".
    """
    s3 = storage.client()
    turns = json.loads(await asyncio.to_thread(
        lambda: s3.get_object(Bucket=storage.BUCKET, Key=job["transcript_key"])["Body"].read()
    ))

    # Everything that shapes the answer is in the key: change the roles, the prompt, the model or
    # the answer format and it is a miss (the transcript is reused anyway); nothing else is.
    key = cache.cache_key(turns, job["roles"], PROMPT, MODEL, ANSWER_SCHEMA)
    result = await asyncio.to_thread(cache.lookup, s3, "analyses", key)
    if not _complete(result):
        result = None  # missing or damaged: ask the model again and overwrite the entry
    status = "hit" if result else "miss"

    if result is None:
        answer, model = await ask_model(format_exchanges(turns, job["roles"]))
        result = check_analysis(answer, turns, job["roles"])
        result["model"] = model
        # The stored entry is already citation-checked, so a hit needs no new model call or check.
        await asyncio.to_thread(cache.store, s3, "analyses", key, result)

    out_key = storage.job_key(job["job_id"], "analysis.json")
    await asyncio.to_thread(
        s3.put_object, Bucket=storage.BUCKET, Key=out_key,
        Body=json.dumps(result).encode(), ContentType="application/json",
    )
    # Counts only, never transcript text or model output.
    print(f"job {job['job_id']}: cache {status}{'' if status == 'hit' else ', 1 model call'}, "
          f"{result['model']} kept {len(result['findings'])} findings, "
          f"{len(result['questions'])} questions, rejected {len(result['rejected'])}", flush=True)
    return {"analysis": out_key}, status


async def main() -> None:
    tracing.setup("analysis")
    connection = await rabbit.connect()
    channel = await connection.channel()
    # Take one message at a time; the next one is delivered after this one is acked.
    await channel.set_qos(prefetch_count=1)
    await rabbit.declare_queues(channel)

    async def report(job_id: str, status: str, **extra) -> None:
        await rabbit.publish(
            channel, rabbit.EVENTS_QUEUE,
            {"job_id": job_id, "stage": STAGE, "status": status, **extra},
        )

    async def on_job(message) -> None:
        # The ack is sent when this block ends, after the work and the reports.
        # If the container dies inside it, or the work raises, RabbitMQ redelivers the message
        # (requeue=True); after rabbit.MAX_ATTEMPTS deliveries it moves to dead.letters.
        async with message.process(requeue=True):
            job = json.loads(message.body)
            job_id = job["job_id"]
            started = datetime.now(UTC)
            queued_at = job.get("queued_at")
            waited = (started - datetime.fromisoformat(queued_at)).total_seconds() if queued_at else None
            with tracing.stage_span(
                "analysis.process", message.headers, job_id, queue=rabbit.ANALYZE_QUEUE, attempt=rabbit.attempt(message),
                # When the API queued it, when this worker took it, and the wait between the two.
                queued_at=queued_at, started_at=started.isoformat(),
                queue_wait_seconds=None if waited is None else round(waited, 3),
            ) as span:
                print(f"job {job_id}: analysis started", flush=True)
                # The worker's own clock says when the job actually left the queue.
                await report(job_id, "running", at=datetime.now(UTC).isoformat())
                try:
                    files, cache_status = await analyse(job)
                    span.set_attribute("cache", cache_status)
                except Exception as error:
                    print(f"job {job_id}: analysis failed: {error}", flush=True)
                    status, reason = rabbit.failure(message, error)
                    await report(job_id, status, reason=reason)
                    raise
                await report(job_id, "finished", files=files, cache=cache_status)

    queue = await channel.get_queue(rabbit.ANALYZE_QUEUE)
    await queue.consume(on_job)
    print(f"analysis worker waiting for jobs (model {MODEL})", flush=True)

    # Python runs as PID 1 in the container, where SIGTERM is ignored unless handled,
    # so without this `docker compose stop` would wait 10 s and then kill the worker.
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
    await stop.wait()
    await connection.close()
    tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
