"""RabbitMQ helpers shared by the Session API and the workers."""

import asyncio
import json
import os

import aio_pika

from common import tracing

MEDIA_QUEUE = "media"
TRANSCRIBE_QUEUE = "transcribe"
ANALYZE_QUEUE = "analyze"
EVENTS_QUEUE = "job.events"
DEAD_QUEUE = "dead.letters"

WORK_QUEUES = (MEDIA_QUEUE, TRANSCRIBE_QUEUE, ANALYZE_QUEUE)
# Which pipeline stage each work queue feeds, so a dead message can be traced back to a stage.
STAGE_OF_QUEUE = {MEDIA_QUEUE: "media", TRANSCRIBE_QUEUE: "transcription", ANALYZE_QUEUE: "analysis"}
MAX_ATTEMPTS = 3


async def connect() -> aio_pika.abc.AbstractRobustConnection:
    """Connect to RabbitMQ, retrying while it is still starting.

    connect_robust() reconnects by itself after a connection drops, but it
    raises if the very first attempt fails, so the first attempt gets a retry loop.
    """
    url = os.environ["RABBITMQ_URL"]
    for attempt in range(1, 31):
        try:
            return await aio_pika.connect_robust(url)
        except (ConnectionError, OSError) as error:
            print(f"RabbitMQ not ready (attempt {attempt}): {error}", flush=True)
            await asyncio.sleep(2)
    raise RuntimeError("RabbitMQ did not become reachable")


async def declare_queues(channel: aio_pika.abc.AbstractChannel) -> None:
    """Create the queues if they are missing. Durable queues survive a broker restart.

    The work queues are quorum queues, the only kind whose broker counts deliveries. After
    MAX_ATTEMPTS deliveries (the first plus MAX_ATTEMPTS - 1 redeliveries) RabbitMQ moves the message to dead.letters by itself. The dead-letter
    exchange is "" (the default exchange), which routes by queue name, so no extra exchange exists.
    """
    for name in WORK_QUEUES:
        await channel.declare_queue(name, durable=True, arguments={
            "x-queue-type": "quorum",
            "x-delivery-limit": MAX_ATTEMPTS - 1,  # the limit counts redeliveries, not the first delivery
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": DEAD_QUEUE,
        })
    await channel.declare_queue(DEAD_QUEUE, durable=True)
    await channel.declare_queue(EVENTS_QUEUE, durable=True)


def attempt(message: aio_pika.abc.AbstractIncomingMessage) -> int:
    """Which delivery this is (1, 2, 3). The broker adds x-delivery-count on redeliveries only."""
    return int((message.headers or {}).get("x-delivery-count", 0)) + 1


def failure(message: aio_pika.abc.AbstractIncomingMessage, error: Exception) -> tuple[str, str]:
    """Status and reason to report after a failed attempt.

    Before the last attempt the job just waits for redelivery; only the last one is a real failure.
    """
    n = attempt(message)
    status = "failed" if n >= MAX_ATTEMPTS else "waiting"
    return status, f"attempt {n} of {MAX_ATTEMPTS} failed: {error}"


async def publish(channel: aio_pika.abc.AbstractChannel, queue: str, payload: dict) -> None:
    """Send JSON to a queue as a persistent message, so it survives a broker restart."""
    message = aio_pika.Message(
        json.dumps(payload).encode(),
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        # The active span's context travels with the message, so the next stage joins the trace.
        headers=tracing.headers_for_publish(),
    )
    # The default exchange routes a message to the queue named by routing_key.
    await channel.default_exchange.publish(message, routing_key=queue)
