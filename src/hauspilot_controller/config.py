"""Typed settings from environment variables and an optional ``.env`` file.

``DATABASE_URL`` and ``CONTROLLER_ID`` exist in the starter. The other names are PROPOSED
(assumption A6 in the PDF) and still to be agreed. Secrets are ``SecretStr`` so they never
appear in logs or reprs; keep them out of git (D6: secret storage at rest is still open).
"""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class StaticToken(BaseModel):
    subject: str
    roles: list[str] = Field(default_factory=lambda: ["viewer"])


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- exists in the starter
    database_url: str = "sqlite+aiosqlite:///./data/controller.db"
    controller_id: str = "local-dev-controller"  # production identity will come from provisioning

    # --- runtime
    environment: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    sqlite_wal: bool = False  # D14: WAL / retention / backup are still to be evaluated

    # --- D6 placeholder: the real authentication scheme is not decided
    auth_mode: Literal["disabled", "static_tokens"] = "disabled"
    # JSON, e.g. AUTH_STATIC_TOKENS='{"s3cret": {"subject": "tablet", "roles": ["owner"]}}'
    auth_static_tokens: dict[str, StaticToken] = Field(default_factory=dict)

    # --- commands and security
    command_dispatch_timeout_seconds: float = 5.0
    command_confirm_timeout_seconds: float = 10.0
    siren_max_attempts: int = 2

    # --- Home Assistant (IF-2): leave unset until M6
    ha_base_url: str | None = None
    ha_token: SecretStr | None = None

    # --- cloud sync (IF-5): leave unset to run fully local (no outbox rows are written)
    cloud_base_url: str | None = None
    cloud_credential: SecretStr | None = None  # mechanism and storage are open (D5, D6)
    cloud_sync_interval_seconds: float = 5.0
    cloud_batch_size: int = 100
    cloud_http_timeout_seconds: float = 10.0
    cloud_backoff_base_seconds: float = 2.0
    cloud_backoff_max_seconds: float = 300.0
    cloud_command_poll: bool = True
    outbox_retention_hours: int = 168

    @model_validator(mode="after")
    def _guards(self) -> Settings:
        if self.environment == "production" and self.auth_mode == "disabled":
            raise ValueError(
                "AUTH_MODE=disabled is refused when ENVIRONMENT=production "
                "(decision D6 is open: use static_tokens until the real scheme exists)"
            )
        if self.auth_mode == "static_tokens" and not self.auth_static_tokens:
            raise ValueError("AUTH_MODE=static_tokens needs AUTH_STATIC_TOKENS")
        return self

    @property
    def simulator_enabled(self) -> bool:
        """Simulator routes are unauthenticated: development and tests only."""
        return self.environment in ("development", "test")


@lru_cache
def get_settings() -> Settings:
    return Settings()
