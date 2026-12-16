"""Application configuration loaded from environment / .env (pydantic-settings).

All secrets and tunables come exclusively from the environment. Defaults for
non-secret tunables follow ADR-002 / 07-deployment.md. Secrets (API_KEY,
OPENAI_API_KEY, DATABASE_URL) have no defaults and are required.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Service settings sourced from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- Secrets (required) ---
    API_KEY: str = Field(..., min_length=1, description="Service access key for X-API-Key.")
    OPENAI_API_KEY: str = Field(..., min_length=1, description="OpenAI API key.")
    DATABASE_URL: str = Field(
        ...,
        min_length=1,
        description="Async PostgreSQL DSN, e.g. postgresql+asyncpg://app:app@db:5432/app.",
    )

    # --- CRM Admin API (/v1/admin). Empty secret = surface closed (401). ---
    ADMIN_API_SECRET: str = Field(default="", description="Secret for X-Admin-Key.")
    CREDENTIALS_ENCRYPTION_KEY: str = Field(
        default="",
        description="Fernet key(s), comma-separated, for CRM-written credentials.",
    )

    # --- OpenAI tunables (ADR-002) ---
    OPENAI_MODEL: str = Field(default="gpt-4o-mini", description="OpenAI model name.")
    OPENAI_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0, description="OpenAI request timeout.")
    CONTEXT_TOKEN_BUDGET: int = Field(default=100_000, gt=0, description="Context token budget.")
    MAX_OUTPUT_TOKENS: int = Field(default=2_000, gt=0, description="Max output tokens.")

    # --- History window for context assembly ---
    HISTORY_MESSAGE_LIMIT: int = Field(
        default=20,
        gt=0,
        description="Max recent thread messages included into context (newest first).",
    )

    # --- Language mirroring (ADR-008) ---
    DEFAULT_RESPONSE_LANGUAGE: str = Field(
        default="ru",
        min_length=2,
        description=(
            "Fallback ISO 639-1 response language when message language is "
            "undetectable and transcription language is unknown (ADR-008)."
        ),
    )

    # --- Product analytics relay (ADR-258 §2). Key and path are CRM credentials. ---
    ANALYTICS_INGEST_URL: str = Field(
        default="https://oteahirwu.shop",
        description="Product-analytics ingest; empty switches the relay off.",
    )
    ANALYTICS_RELAY_RATE_LIMIT_PER_IP: int = Field(
        default=1200, ge=1, description="Relayed requests per client IP per minute."
    )
    ANALYTICS_RELAY_MAX_INFLIGHT: int = Field(
        default=16, ge=1, description="Concurrent relays per process (= upstream pool size)."
    )
    TRUSTED_PROXY_CIDRS: str = Field(
        default="10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.0/8,::1/128",
        description=(
            "Comma-separated networks of the reverse proxy (Traefik). From such a peer the "
            "client IP is the last X-Forwarded-For hop; otherwise the socket peer is used."
        ),
    )

    # --- Observability ---
    LOG_LEVEL: str = Field(default="INFO", description="Logging level.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance."""
    return Settings()
