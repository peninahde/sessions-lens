import pytest

from services.api.auth import hash_key, parse_users


def test_parses_users_and_hashes_keys():
    assert parse_users("alice:alice-test-key, bob:bob-test-key") == {
        "alice": "alice-test-key", "bob": "bob-test-key",
    }
    assert hash_key("alice-test-key") != "alice-test-key"
    assert hash_key("alice-test-key") == hash_key("alice-test-key")
    assert hash_key("alice-test-key") != hash_key("bob-test-key")


@pytest.mark.parametrize(("spec", "message"), [
    ("", "no users"),
    ("alice", "name:key"),
    (":some-long-key", "name:key"),
    ("alice:short", "shorter than"),
    ("alice:first-long-key,alice:second-long-key", "listed twice"),
    ("alice:same-long-key,bob:same-long-key", "share the same key"),
])
def test_rejects_bad_user_settings(spec, message):
    with pytest.raises(ValueError, match=message):
        parse_users(spec)


def test_errors_never_repeat_a_key():
    with pytest.raises(ValueError) as error:
        parse_users("alice:secret-key-123,bob:secret-key-123")
    assert "secret-key-123" not in str(error.value)
