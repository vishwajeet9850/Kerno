"""Environment-backed runtime configuration for KERNO."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from kerno.errors import ConfigError
from kerno.security import redact_text


def _optional_secret(env_var: str) -> SecretStr | None:
    raw = os.getenv(env_var)
    if raw is None:
        return None
    stripped = raw.strip()
    return SecretStr(stripped) if stripped else None


class Settings(BaseModel):
    """Application settings loaded from environment variables with protected secret slots."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    env: Literal["development", "test", "production"] = "development"
    db_path: Path = Path(".kerno/kerno.db")
    max_retries: int = Field(default=3, ge=0, le=20)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    default_provider: str = Field(default="mock", min_length=1)

    # Protected optional credential slots for Milestone 1+ official provider adapters.
    openai_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    gemini_model: str = Field(default="gemini-3.5-flash-lite", min_length=1)
    openai_model: str = Field(default="gpt-4.1", min_length=1)
    anthropic_model: str = Field(default="claude-sonnet-4-20250514", min_length=1)
    provider_timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    provider_max_attempts: int = Field(default=1, ge=1, le=5)

    @classmethod
    def from_env(cls, db_path: Path | None = None) -> Settings:
        """Load runtime configuration from ``KERNO_*`` environment variables.

        Raises:
            ConfigError: If any environment value is malformed or outside allowed bounds.
        """
        resolved_db = (
            db_path if db_path is not None else Path(os.getenv("KERNO_DB_PATH", ".kerno/kerno.db"))
        )
        raw_env = os.getenv("KERNO_ENV", "development").strip().lower()
        raw_retries = os.getenv("KERNO_MAX_RETRIES", "3").strip()
        raw_log_level = os.getenv("KERNO_LOG_LEVEL", "INFO").strip().upper()
        raw_provider = os.getenv("KERNO_DEFAULT_PROVIDER", "mock").strip().lower()
        raw_gemini_model = os.getenv("KERNO_GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        raw_openai_model = os.getenv("KERNO_OPENAI_MODEL", "gpt-4.1").strip()
        raw_anthropic_model = os.getenv("KERNO_ANTHROPIC_MODEL", "claude-sonnet-4-20250514").strip()
        raw_timeout = os.getenv("KERNO_PROVIDER_TIMEOUT_SECONDS", "30").strip()
        raw_attempts = os.getenv("KERNO_PROVIDER_MAX_ATTEMPTS", "1").strip()

        try:
            parsed_retries = int(raw_retries)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid KERNO_MAX_RETRIES='{redact_text(raw_retries)}': must be an integer."
            ) from exc

        try:
            parsed_timeout = float(raw_timeout)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid KERNO_PROVIDER_TIMEOUT_SECONDS='{redact_text(raw_timeout)}': "
                "must be a number."
            ) from exc

        try:
            parsed_attempts = int(raw_attempts)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid KERNO_PROVIDER_MAX_ATTEMPTS='{redact_text(raw_attempts)}': "
                "must be an integer."
            ) from exc

        try:
            return cls(
                env=raw_env,  # type: ignore[arg-type]
                db_path=resolved_db,
                max_retries=parsed_retries,
                log_level=raw_log_level,  # type: ignore[arg-type]
                default_provider=raw_provider,
                openai_api_key=_optional_secret("OPENAI_API_KEY"),
                gemini_api_key=_optional_secret("GEMINI_API_KEY"),
                anthropic_api_key=_optional_secret("ANTHROPIC_API_KEY"),
                gemini_model=raw_gemini_model,
                openai_model=raw_openai_model,
                anthropic_model=raw_anthropic_model,
                provider_timeout_seconds=parsed_timeout,
                provider_max_attempts=parsed_attempts,
            )
        except ValidationError as exc:
            raise ConfigError(f"Invalid configuration: {redact_text(str(exc))}") from exc
