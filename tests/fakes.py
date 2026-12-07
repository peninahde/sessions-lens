"""Stand-ins for outside services: S3 and the HTTP APIs (Deepgram, OpenRouter)."""

import io
from pathlib import Path

from botocore.exceptions import ClientError


class FakeS3:
    """Just enough of the S3 client for the cache and the workers, kept in a dict."""

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def download_file(self, Bucket, Key, Filename):
        Path(Filename).write_bytes(self.get_object(Bucket, Key)["Body"].read())

    def upload_file(self, Filename, Bucket, Key, ExtraArgs=None):
        self.objects[Key] = Path(Filename).read_bytes()


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._body


class FakeHttp:
    """Replaces httpx.AsyncClient. Every post returns `response` and is recorded in `posts`."""

    def __init__(self, response: FakeResponse):
        self.response = response
        self.posts: list[dict] = []

    def __call__(self, *args, **kwargs):  # httpx.AsyncClient(timeout=...)
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        self.posts.append({"url": url, **kwargs})
        return self.response
