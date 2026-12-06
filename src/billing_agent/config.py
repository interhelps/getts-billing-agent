"""Application settings from environment variables (and an optional local .env file)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Runtime configuration. Secrets are SecretStr so they never appear in repr or logs."""

    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    tenant: str = Field(default="getts", pattern=r"^[a-z0-9][a-z0-9_-]*$")
    tenants_dir: Path = REPO_ROOT / "tenants"

    yookassa_mcp_token: SecretStr | None = None
    yookassa_shop_id: str | None = None
    mcp_url_override: str | None = Field(default=None, alias="MCP_URL")
    mcp_timeout_seconds: float = 30.0
    mcp_read_timeout_seconds: float = 120.0
    mcp_read_retries: int = 2

    # Model: see billing_agent.agent.providers for what each setting means.
    llm_provider: str = "nebius"
    nebius_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_fallback_models: str | None = None
    llm_reasoning_effort: str | None = None
    llm_max_tokens: int = 16000
    tracker_interval_seconds: float = 15.0
    # Demo/testing: no quiet hours, so parents get messages at any time of day.
    demo_mode: bool = False
    # Demo: whose parent the "Родитель" role in the bot speaks for.
    demo_parent_id: str = Field(default="par_002", pattern=r"^par_[0-9a-z_]+$")

    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    teacher_chat_id: str | None = None
    owner_chat_id: str | None = None

    # Render sets RENDER_EXTERNAL_URL; PUBLIC_BASE_URL wins when both are set.
    public_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL")
    )
    # MCP journal of the main school at /journal/<token>; empty = no page. 16+ characters.
    dashboard_token: SecretStr | None = None
    database_path: Path = REPO_ROOT / "data" / "billing.sqlite3"
    log_level: str = "INFO"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
