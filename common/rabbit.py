"""RabbitMQ helpers shared by the Session API and the workers."""

import asyncio
import json
import os

import aio_pika

MEDIA_QUEUE = "media"
TRANSCRIBE_QUEUE = "transcribe"
ANALYZE_QUEUE = "analyze"
EVENTS_QUEUE = "job.events"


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
    """Create the queues if they are missing. Durable queues survive a broker restart."""
    for name in (MEDIA_QUEUE, TRANSCRIBE_QUEUE, ANALYZE_QUEUE, EVENTS_QUEUE):
        await channel.declare_queue(name, durable=True)


async def publish(channel: aio_pika.abc.AbstractChannel, queue: str, payload: dict) -> None:
    """Send JSON to a queue as a persistent message, so it survives a broker restart."""
    message = aio_pika.Message(
        json.dumps(payload).encode(),
        content_type="application/json",
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
    )
    # The default exchange routes a message to the queue named by routing_key.
    await channel.default_exchange.publish(message, routing_key=queue)
