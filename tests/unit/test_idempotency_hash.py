"""Unit tests for the request hash and key validation (no DB)."""

import re

import pytest

from ledger.services.idempotency import InvalidIdempotencyKey, request_hash, validate_key

BODY = {"merchant_id": "m", "customer_id": "c", "amount_paise": 50_000}


def test_hash_is_lowercase_sha256_hex() -> None:
    # Must satisfy the DB CHECK ck_idempotency_keys_request_hash_sha256_hex.
    assert re.fullmatch(r"[0-9a-f]{64}", request_hash("POST", "/v1/payments", BODY))


def test_key_order_does_not_matter() -> None:
    reordered = dict(reversed(list(BODY.items())))
    assert request_hash("POST", "/v1/payments", BODY) == request_hash(
        "POST", "/v1/payments", reordered
    )


def test_nested_key_order_does_not_matter() -> None:
    assert request_hash("POST", "/p", {"a": {"x": 1, "y": 2}}) == request_hash(
        "POST", "/p", {"a": {"y": 2, "x": 1}}
    )


def test_method_is_case_insensitive() -> None:
    assert request_hash("post", "/p", BODY) == request_hash("POST", "/p", BODY)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/v1/payments", {**BODY, "amount_paise": 50_001}),  # different amount
        ("POST", "/v1/payments/x/capture", BODY),  # same body, different endpoint
        ("PUT", "/v1/payments", BODY),  # different method
        ("POST", "/v1/payments", {**BODY, "amount_paise": "50000"}),  # int vs str
    ],
)
def test_any_real_difference_changes_the_hash(
    method: str, path: str, body: dict[str, object]
) -> None:
    assert request_hash(method, path, body) != request_hash("POST", "/v1/payments", BODY)


def test_non_ascii_is_stable() -> None:
    assert request_hash("POST", "/p", {"note": "₹500"}) == request_hash(
        "POST", "/p", {"note": "₹500"}
    )


@pytest.mark.parametrize("key", ["a", "order-123", "x" * 255, "550e8400-e29b-41d4-a716"])
def test_valid_keys(key: str) -> None:
    assert validate_key(key) == key


@pytest.mark.parametrize("key", ["", "x" * 256, "bad\nkey", "tab\there"])
def test_invalid_keys(key: str) -> None:
    with pytest.raises(InvalidIdempotencyKey):
        validate_key(key)
