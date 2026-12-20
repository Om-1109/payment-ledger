"""API key format and hashing (pure; no database)."""

import hashlib
import re

from ledger.services.api_keys import (
    DISPLAY_PREFIX_LENGTH,
    KEY_LENGTH,
    generate_key,
    hash_key,
    looks_like_key,
)

# The same patterns as the CHECK constraints in migration 0005.
DB_PREFIX = re.compile(r"^sk_[A-Za-z0-9_-]{8}$")
DB_HASH = re.compile(r"^[0-9a-f]{64}$")


def test_key_shape() -> None:
    key = generate_key()
    assert key.plaintext.startswith("sk_")
    assert len(key.plaintext) == KEY_LENGTH == 46
    assert re.fullmatch(r"sk_[A-Za-z0-9_-]{43}", key.plaintext)


def test_prefix_and_hash_satisfy_the_db_checks() -> None:
    key = generate_key()
    assert key.prefix == key.plaintext[:DISPLAY_PREFIX_LENGTH]
    assert DB_PREFIX.fullmatch(key.prefix)
    assert DB_HASH.fullmatch(key.key_hash)


def test_hash_is_sha256_of_the_whole_key() -> None:
    key = generate_key()
    assert key.key_hash == hash_key(key.plaintext)
    assert key.key_hash == hashlib.sha256(key.plaintext.encode()).hexdigest()


def test_keys_are_unique() -> None:
    # Not a proof of randomness (secrets.token_urlsafe gives that), just a
    # guard against e.g. a constant or a seeded random slipping in.
    keys = {generate_key().plaintext for _ in range(1_000)}
    assert len(keys) == 1_000


def test_stored_values_do_not_contain_the_secret_part() -> None:
    key = generate_key()
    secret = key.plaintext[DISPLAY_PREFIX_LENGTH:]
    assert secret not in key.prefix
    assert secret not in key.key_hash


def test_looks_like_key() -> None:
    assert looks_like_key(generate_key().plaintext)
    assert not looks_like_key("")
    assert not looks_like_key("sk_short")
    assert not looks_like_key("pk_" + "a" * 43)  # wrong prefix, right length
    assert not looks_like_key(generate_key().plaintext + "x")
