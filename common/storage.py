"""SeaweedFS access through its S3 API, shared by the Session API and the workers.

boto3 is synchronous: call it through asyncio.to_thread() from async code so the
event loop (and RabbitMQ heartbeats) keep running during big transfers.
"""

import os
import time

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

BUCKET = "sessions"


def client():
    return boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name="us-east-1",  # required by boto3, ignored by SeaweedFS
        config=Config(s3={"addressing_style": "path"}),  # http://host/bucket/key, no DNS per bucket
    )


def job_key(job_id: str, name: str) -> str:
    """Storage location of one file of a job, e.g. jobs/<id>/clip.mp4."""
    return f"jobs/{job_id}/{name}"


def ensure_bucket() -> None:
    """Create the bucket if it is missing, retrying while the S3 gateway starts."""
    s3 = client()
    for attempt in range(1, 31):
        try:
            s3.create_bucket(Bucket=BUCKET)
            return
        except ClientError as error:
            if error.response["Error"]["Code"] in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                return
            print(f"S3 not ready (attempt {attempt}): {error}", flush=True)
        except BotoCoreError as error:
            print(f"S3 not ready (attempt {attempt}): {error}", flush=True)
        time.sleep(2)
    raise RuntimeError("S3 did not become reachable")
