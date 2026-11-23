import io
import json

import pytest
from botocore.exceptions import ClientError

from common import cache

TURNS = [{"id": "t1", "speaker": "A", "start": 0, "end": 2, "text": "Fictional line."}]
ROLES = {"A": "client", "B": "therapist"}


def key(turns=TURNS, roles=ROLES, prompt="prompt v1", model="model-a", schema=None):
    return cache.cache_key(turns, roles, prompt, model, schema or {"v": 1})


def test_same_inputs_give_the_same_key_whatever_the_dict_order():
    assert key() == key(roles={"B": "therapist", "A": "client"})


@pytest.mark.parametrize("change", [
    {"roles": {"A": "therapist", "B": "client"}},   # only the roles change
    {"prompt": "prompt v2"},                        # only the prompt changes
    {"model": "model-b"},
    {"schema": {"v": 2}},
    {"turns": [{**TURNS[0], "text": "Another line."}]},
])
def test_anything_that_shapes_the_answer_changes_the_key(change):
    assert key(**change) != key()


class FakeS3:
    """Just enough of the S3 client for lookup() and store()."""

    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, ContentType):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}


def test_store_then_lookup_round_trips_and_a_miss_is_none():
    s3 = FakeS3()
    assert cache.lookup(s3, "analyses", "abc") is None
    cache.store(s3, "analyses", "abc", {"findings": []})
    assert cache.lookup(s3, "analyses", "abc") == {"findings": []}
    assert cache.lookup(s3, "transcripts", "abc") is None  # kinds do not mix


def test_a_damaged_entry_counts_as_a_miss():
    s3 = FakeS3()
    s3.objects["cache/analyses/abc.json"] = b"{not json"
    assert cache.lookup(s3, "analyses", "abc") is None


def test_store_bytes_writes_exactly_what_store_writes():
    entry = {"findings": [], "note": "café"}
    a, b = FakeS3(), FakeS3()
    cache.store(a, "analyses", "abc", entry)
    cache.store_bytes(b, "analyses", "abc", json.dumps(entry).encode())
    assert a.objects == b.objects
