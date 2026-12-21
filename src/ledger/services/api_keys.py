"""Merchant API keys: issue, look up, revoke (ADR 0004).

Format: ``sk_`` + ``secrets.token_urlsafe(32)``, i.e. 256 random bits in
43 URL-safe characters (46 characters in total).

Storage: only ``sha256(key)`` as hex. Why a fast hash is enough here: slow
hashes (bcrypt, argon2) exist to protect *low-entropy* secrets like passwords,
where an attacker with the hashes can try likely guesses. A 256-bit random key
has no likely guesses, so even a leaked table can't be reversed. And an
unsalted fast hash can be looked up through a UNIQUE index in one step.

Timing: we hash the presented key and look the *hash* up. How long the lookup
takes says nothing useful about any real key, so there is no string comparison
to attack.

Like every service, these functions never begin or commit: the caller owns
the transaction.
"""

import hashlib
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ledger.models import Account, ApiKey, MerchantRateLimit, OwnerType
from ledger.ratelimit import BucketLimit
from ledger.services.errors import Conflict, NotFound
from ledger.services.payments import InvalidAccount

KEY_PREFIX = "sk_"
KEY_BYTES = 32  # 256 bits
DISPLAY_PREFIX_LENGTH = len(KEY_PREFIX) + 8
# token_urlsafe(32) is base64url without padding: ceil(32 * 4 / 3) = 43 characters.
KEY_LENGTH = len(KEY_PREFIX) + 43


class KeyAlreadyRevoked(Conflict):
    code = "key_already_revoked"


@dataclass(frozen=True, slots=True)
class NewKey:
    """A freshly generated key. ``plaintext`` must be shown once, then forgotten."""

    plaintext: str
    prefix: str
    key_hash: str


@dataclass(frozen=True, slots=True)
class AuthenticatedMerchant:
    merchant_id: uuid.UUID
    key_id: uuid.UUID  # which key acted: recorded as the audit actor
    # The merchant's own rate limit (merchant_rate_limits, migration 0006);
    # None = the global RATE_LIMIT_* default. Read in the same query as the key.
    rate_limit: BucketLimit | None = None

    @property
    def actor(self) -> str:
        return f"api_key:{self.key_id}"


@dataclass(frozen=True, slots=True)
class IssuedKey:
    key_id: uuid.UUID
    merchant_id: uuid.UUID
    prefix: str
    plaintext: str


# ------------------------------------------------------------------ pure


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def generate_key() -> NewKey:
    plaintext = KEY_PREFIX + secrets.token_urlsafe(KEY_BYTES)
    return NewKey(plaintext, plaintext[:DISPLAY_PREFIX_LENGTH], hash_key(plaintext))


def looks_like_key(candidate: str) -> bool:
    """Cheap shape check, so obvious garbage never reaches the database."""
    return len(candidate) == KEY_LENGTH and candidate.startswith(KEY_PREFIX)


# ------------------------------------------------------------------ with a Session


def create_key(session: Session, merchant_id: uuid.UUID) -> IssuedKey:
    """Issue a new key for an existing merchant account."""
    account = session.get(Account, merchant_id)
    if account is None or account.owner_type != OwnerType.MERCHANT:
        raise InvalidAccount("merchant_id must be an existing merchant account")
    new = generate_key()
    row = ApiKey(merchant_id=merchant_id, prefix=new.prefix, key_hash=new.key_hash)
    session.add(row)
    session.flush()  # INSERT ... RETURNING fills the id
    return IssuedKey(row.id, merchant_id, new.prefix, new.plaintext)


def create_merchant_with_key(session: Session) -> IssuedKey:
    """A new merchant account and its first key, in the caller's one transaction."""
    merchant = Account(owner_type=OwnerType.MERCHANT, currency="INR")
    session.add(merchant)
    session.flush()
    return create_key(session, merchant.id)


def authenticate(session: Session, plaintext: str) -> AuthenticatedMerchant | None:
    """Who is calling: the active key's merchant, key id and rate limit, or None.

    None covers unknown, malformed and revoked keys alike. The caller turns
    all of them into the same 401, so an attacker can't tell them apart.

    The merchant's rate-limit override comes from a LEFT JOIN in the same
    query: no extra round trip per request, and a change (CLI) applies from
    the next request that starts after it commits.
    """
    if not looks_like_key(plaintext):
        return None
    row = session.execute(
        select(
            ApiKey.merchant_id,
            ApiKey.id,
            MerchantRateLimit.burst,
            MerchantRateLimit.refill_per_min,
        )
        .outerjoin(MerchantRateLimit, MerchantRateLimit.merchant_id == ApiKey.merchant_id)
        .where(ApiKey.key_hash == hash_key(plaintext), ApiKey.revoked_at.is_(None))
    ).one_or_none()
    if row is None:
        return None
    merchant_id, key_id, burst, refill_per_min = row
    # Both columns are NOT NULL: either both are set (a row) or neither (no row).
    limit = None if burst is None else BucketLimit(burst, refill_per_min)
    return AuthenticatedMerchant(merchant_id=merchant_id, key_id=key_id, rate_limit=limit)


def revoke_key(session: Session, key_id: uuid.UUID) -> ApiKey:
    """Revoke a key, effective for every request that starts after the COMMIT.

    The row lock makes two concurrent revokes safe: the second one waits, then
    sees ``revoked_at`` set and raises KeyAlreadyRevoked (409) instead of
    tripping the one-way trigger.
    """
    key = session.scalars(
        select(ApiKey)
        .where(ApiKey.id == key_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if key is None:
        raise NotFound("api key not found")
    if key.revoked_at is not None:
        raise KeyAlreadyRevoked(f"api key {key.prefix}... was already revoked")
    # now() = this transaction's start time, set by the database (not the app's clock).
    session.execute(update(ApiKey).where(ApiKey.id == key_id).values(revoked_at=func.now()))
    session.refresh(key)
    return key
