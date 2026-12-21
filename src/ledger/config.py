"""Application settings, loaded from environment variables (and .env in dev)."""

from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        # .env also holds POSTGRES_* for docker-compose; ignore what we don't use.
        extra="ignore",
        # A validation error must not echo its input: DATABASE_URL and
        # REDIS_URL carry passwords, and start-up errors end up in deploy logs.
        hide_input_in_errors=True,
    )

    # "production" = reachable from the internet (the Render deploy, ADR
    # 0007). It turns settings that are fine on localhost into start-up
    # errors (see _production_guards), so a forgotten secret stops the deploy
    # at its health check instead of going live open.
    environment: Literal["development", "production"] = "development"

    # postgresql+psycopg://... Query parameters go to psycopg as connection
    # options, e.g. "?sslmode=require" for a managed Postgres that needs TLS.
    database_url: str
    # SQLAlchemy connection pool: up to pool_size + max_overflow connections per
    # process. Each in-flight request holds one for its whole transaction.
    db_pool_size: int = Field(default=5, ge=1, le=100)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    # How long a request waits for an in-flight request with the same
    # Idempotency-Key before answering 409 (ADR 0002).
    idempotency_wait_ms: int = Field(default=2000, ge=1, le=30_000)
    # How long capture/refund/void wait for another request holding the same
    # payment's row lock before answering 409 concurrency_conflict.
    payment_lock_timeout_ms: int = Field(default=2000, ge=1, le=30_000)

    # Rate limiting (Week 3, ADR 0005): a token bucket per merchant, kept in
    # Redis. False = no Redis client and no Redis calls at all (test apps).
    rate_limit_enabled: bool = True
    # redis://... or rediss://... (TLS) for a managed Redis that needs it.
    redis_url: str = "redis://localhost:6379/0"
    # Connect + command timeout. Short on purpose: the limiter protects capacity,
    # not correctness, so a slow Redis must not slow every request (ADR 0005).
    redis_timeout_ms: int = Field(default=50, ge=1, le=5_000)
    # Bucket size = the largest burst a merchant can send at once.
    rate_limit_burst: int = Field(default=20, ge=1, le=100_000)
    # Tokens added per second = the sustained request rate allowed.
    rate_limit_refill_per_s: int = Field(default=10, ge=1, le=100_000)

    # Metrics (Week 4, ADR 0006). Unset or empty: GET /metrics is open (local
    # dev). Set (the public deploy): it needs "Authorization: Bearer <token>".
    metrics_token: SecretStr | None = Field(default=None, min_length=16)

    # The public demo merchant's API key (ADR 0008), handed to the browser
    # playground at /playground. It is published on purpose; it is still read
    # from the environment, not the repo, so rotating it is an env change.
    # Unset or empty: the playground says "demo not configured" and calls nothing.
    demo_api_key: SecretStr | None = None

    @field_validator("metrics_token", "demo_api_key", mode="before")
    @classmethod
    def _empty_token_means_unset(cls, value: object) -> object:
        # "METRICS_TOKEN=" in a .env must mean "no token", never "the empty
        # string is the token".
        return None if value == "" else value

    @model_validator(mode="after")
    def _production_guards(self) -> Self:
        # D1 / ADR 0006: open metrics leak traffic volume and error rates, fine
        # on localhost, not on the internet.
        if self.environment == "production" and self.metrics_token is None:
            raise ValueError(
                "ENVIRONMENT=production requires METRICS_TOKEN (at least 16 characters): "
                "/metrics must not be open on a public deploy"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (read once, then cached)."""
    return Settings()  # fields are read from env vars / .env
