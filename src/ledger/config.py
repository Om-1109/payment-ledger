"""Application settings, loaded from environment variables (and .env in dev)."""

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        # .env also holds POSTGRES_* for docker-compose; ignore what we don't use.
        extra="ignore",
    )

    database_url: str
    # How long a request waits for an in-flight request with the same
    # Idempotency-Key before answering 409 (ADR 0002).
    idempotency_wait_ms: int = Field(default=2000, ge=1, le=30_000)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings (read once, then cached)."""
    return Settings()  # fields are read from env vars / .env
