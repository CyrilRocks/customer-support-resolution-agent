"""Application configuration loaded from environment variables."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_vercel_or_readonly() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV")) or not os.access(".", os.W_OK)


class Settings(BaseSettings):
    """Centralized runtime settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "ResolveGuard Support Agent"
    app_env: str = "development"
    log_level: str = "INFO"

    workflow_mode: Literal["multi_agent", "single_agent"] = "multi_agent"
    async_execution: bool = False

    database_url: str = "sqlite:///./data/support_agent.db"
    checkpoint_db_path: str = "./data/langgraph_checkpoints.db"

    jwt_secret_key: str = "dev-only-change-in-production-resolveguard-2026"
    jwt_algorithm: str = "HS256"
    approval_ttl_minutes: int = 30
    max_workflow_steps: int = 14
    max_read_retries: int = 3
    auto_refund_limit_minor: int = 0
    returnless_refund_cap_minor: int = 2500

    llm_provider: Literal["deterministic", "openai"] = "deterministic"
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    openai_embedding_model: str = "text-embedding-3-small"

    payment_service_mode: Literal["inprocess", "http"] = "inprocess"
    payment_service_url: str = "http://localhost:8001"
    shipping_service_mode: Literal["inprocess", "http"] = "inprocess"
    shipping_service_url: str = "http://localhost:8002"
    payment_timeout_seconds: float = 2.5

    @model_validator(mode="after")
    def _adapt_for_serverless(self) -> "Settings":
        if _is_vercel_or_readonly():
            if self.database_url == "sqlite:///./data/support_agent.db":
                self.database_url = "sqlite:////tmp/support_agent.db"
            if self.checkpoint_db_path == "./data/langgraph_checkpoints.db":
                self.checkpoint_db_path = "/tmp/langgraph_checkpoints.db"
        return self

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    def ensure_data_dirs(self) -> None:
        try:
            if self.is_sqlite and ":///" in self.database_url:
                db_path = self.database_url.split(":///", 1)[1]
                if db_path != ":memory:":
                    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            Path(self.checkpoint_db_path).parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_data_dirs()
    return settings
