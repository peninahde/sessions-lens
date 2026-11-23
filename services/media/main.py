import asyncio
import json
import signal

from common import rabbit

STAGE = "media"


async def main() -> None:
    connection = await rabbit.connect()
    channel = await connection.channel()
    # Take one message at a time; the next one is delivered after this one is acked.
    await channel.set_qos(prefetch_count=1)
    await rabbit.declare_queues(channel)

    async def report(job_id: str, status: str, reason: str | None = None) -> None:
        await rabbit.publish(
            channel,
            rabbit.EVENTS_QUEUE,
            {"job_id": job_id, "stage": STAGE, "status": status, "reason": reason},
        )

    async def on_job(message) -> None:
        # The ack is sent when this block ends, after the work and the report.
        # If the container dies inside it, RabbitMQ redelivers the message.
        async with message.process():
            job_id = json.loads(message.body)["job_id"]
            print(f"job {job_id}: media stage started", flush=True)
            await report(job_id, "running")
            try:
                await asyncio.sleep(2)  # ponytail: placeholder for FFmpeg + S3, next slice
            except Exception as error:
                await report(job_id, "failed", str(error))
                raise
            await report(job_id, "finished")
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


if __name__ == "__main__":
    asyncio.run(main())
