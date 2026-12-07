"""Delete cached Deepgram transcripts and/or model answers, so the next submit is a real call.

The video needs the third excerpt to run with no cached transcript (to show a Deepgram call):

    uv run python -m tools.clear_cache transcripts         # shows what would be deleted
    uv run python -m tools.clear_cache transcripts --yes   # deletes it
    uv run python -m tools.clear_cache all --yes

It talks to SeaweedFS on 127.0.0.1:8333 with the local default keys (or S3_* from the environment).
Job files and the library are not touched, only cache/<kind>/ entries.
"""

import os
import sys

os.environ.setdefault("S3_ENDPOINT", "http://127.0.0.1:8333")
os.environ.setdefault("S3_ACCESS_KEY", "sessions")
os.environ.setdefault("S3_SECRET_KEY", "sessions-local-secret")

from botocore.exceptions import BotoCoreError, ClientError  # noqa: E402

from common import storage  # noqa: E402  (after the defaults above)

KINDS = ("transcripts", "analyses")


def main() -> None:
    args = sys.argv[1:]
    kind = args[0] if args else ""
    if kind not in (*KINDS, "all"):
        sys.exit(f"usage: python -m tools.clear_cache [{'|'.join(KINDS)}|all] [--yes]")
    s3 = storage.client()
    keys = []
    for k in KINDS if kind == "all" else (kind,):
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=storage.BUCKET, Prefix=f"cache/{k}/"):
            keys += [item["Key"] for item in page.get("Contents", [])]
    print(f"{len(keys)} cached entr{'y' if len(keys) == 1 else 'ies'} of kind {kind}")
    if "--yes" not in args:
        print("dry run: add --yes to delete")
        return
    for key in keys:
        s3.delete_object(Bucket=storage.BUCKET, Key=key)
    print("deleted")


if __name__ == "__main__":
    try:
        main()
    except (BotoCoreError, ClientError) as error:
        sys.exit(f"Error: S3 at {os.environ['S3_ENDPOINT']} cannot be used (is the stack running?): {error}")
