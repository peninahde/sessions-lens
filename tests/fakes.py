"""Stand-ins for outside services: S3 and the HTTP APIs (Deepgram, OpenRouter)."""

import io
import json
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

    def upload_fileobj(self, Fileobj, Bucket, Key, ExtraArgs=None):
        self.objects[Key] = Fileobj.read()

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        return f"http://127.0.0.1:8333/{Params['Bucket']}/{Params['Key']}?expires={ExpiresIn}"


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


class _Processing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeMessage:
    """An incoming RabbitMQ message, for handing to a consumer."""

    def __init__(self, payload: dict, headers: dict | None = None):
        self.body = json.dumps(payload).encode()
        self.headers = headers or {}

    def process(self, **kwargs):
        return _Processing()


class FakeQueue:
    def __init__(self):
        self.consumer = None

    async def consume(self, callback):
        self.consumer = callback


class FakeExchange:
    """Records what is published. Set `down` to make publishing fail like a stopped broker."""

    def __init__(self):
        self.published: list[tuple[str, dict]] = []
        self.down = False

    async def publish(self, message, routing_key):
        if self.down:
            raise ConnectionError("RabbitMQ connection closed")
        self.published.append((routing_key, json.loads(message.body)))


class FakeChannel:
    def __init__(self):
        self.queues: dict[str, FakeQueue] = {}
        self.default_exchange = FakeExchange()

    async def declare_queue(self, name, **kwargs):
        return self.queues.setdefault(name, FakeQueue())

    async def get_queue(self, name):
        return self.queues.setdefault(name, FakeQueue())


class FakeConnection:
    def __init__(self):
        self.fake_channel = FakeChannel()

    async def channel(self):
        return self.fake_channel

    async def close(self):
        pass
