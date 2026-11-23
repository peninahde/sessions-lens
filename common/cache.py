"""Content-addressed cache for the two paid steps (Deepgram and the LLM), kept in S3.

The key is a hash of everything that decides the answer, so a hit can never return a result
for different input or settings. Entries are plain JSON files under cache/<kind>/<key>.json.
Pure key building plus two small S3 helpers; the workers call them through asyncio.to_thread().
"""

import hashlib
import json

from botocore.exceptions import ClientError

from common import storage


def cache_key(*parts) -> str:
    """Hash of the parts (any JSON-able values). Dict order and spacing do not change the key."""
    canonical = json.dumps(parts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _object_key(kind: str, key: str) -> str:
    return f"cache/{kind}/{key}.json"


def lookup(s3, kind: str, key: str):
    """The stored entry, or None if there is none or it cannot be read (then it is simply redone)."""
    try:
        body = s3.get_object(Bucket=storage.BUCKET, Key=_object_key(kind, key))["Body"].read()
    except ClientError as error:
        if error.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise  # S3 itself is unwell: fail the attempt so the retry logic handles it
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return None  # a damaged entry counts as a miss and is overwritten by the fresh result


def store(s3, kind: str, key: str, data) -> None:
    store_bytes(s3, kind, key, json.dumps(data).encode())


def store_bytes(s3, kind: str, key: str, body: bytes) -> None:
    """Store an entry that is already JSON text, so a caller that has the bytes does not encode twice."""
    s3.put_object(
        Bucket=storage.BUCKET, Key=_object_key(kind, key), Body=body, ContentType="application/json",
    )
