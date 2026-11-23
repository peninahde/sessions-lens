"""API keys for the test users. Pure functions, testable without the services."""

import hashlib

MIN_KEY_LENGTH = 8


def hash_key(key: str) -> str:
    """Keys are stored only as SHA-256 hashes. A fast hash is fine here: API keys are long
    random strings, not human-chosen passwords, so there is nothing to brute-force."""
    return hashlib.sha256(key.encode()).hexdigest()


def parse_users(spec: str) -> dict[str, str]:
    """Turn 'alice:key1,bob:key2' into {'alice': 'key1', 'bob': 'key2'}.

    Error messages name the user but never repeat a key.
    """
    users: dict[str, str] = {}
    for entry in filter(None, (part.strip() for part in spec.split(","))):
        name, separator, key = entry.partition(":")
        name, key = name.strip(), key.strip()
        if not separator or not name or not key:
            raise ValueError("an API_USERS entry is not in the form name:key")
        if len(key) < MIN_KEY_LENGTH:
            raise ValueError(f"the key for {name!r} is shorter than {MIN_KEY_LENGTH} characters")
        if name in users:
            raise ValueError(f"user {name!r} is listed twice")
        if key in users.values():
            raise ValueError("two users share the same key")
        users[name] = key
    if not users:
        raise ValueError("API_USERS lists no users")
    return users
