from functools import lru_cache
from typing import Literal

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_environment: Literal["development", "test", "production"] = "development"
    app_name: str = "客户订单中心"
    database_url: str = "sqlite:///./customer_orders.db"
    cors_origins: str = "http://localhost:5173"
    current_operator: str = "本地管理员"
    seed_demo: bool = False
    secret_key: str = "khzx-dev-secret-change-in-production-2026"
    mcp_read_token: str | None = None
    mcp_followup_read_token: str | None = None
    mcp_write_token: str | None = None
    mcp_approval_signing_key: str | None = None
    mcp_issuer_url: str = "http://localhost:9100"
    mcp_resource_server_url: str = "http://localhost:9100/mcp"
    mcp_write_in_progress_timeout_seconds: int = 30

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @model_validator(mode="after")
    def validate_production_secrets(self):
        if self.app_environment != "production":
            return self
        secrets = [
            self.secret_key,
            self.mcp_read_token,
            self.mcp_followup_read_token,
            self.mcp_write_token,
            self.mcp_approval_signing_key,
        ]
        invalid = (
            self.secret_key == "khzx-dev-secret-change-in-production-2026"
            or len(self.secret_key) < 32
            or not self.mcp_read_token
            or len(self.mcp_read_token) < 32
            or not self.mcp_followup_read_token
            or len(self.mcp_followup_read_token) < 32
            or not self.mcp_write_token
            or len(self.mcp_write_token) < 32
            or not self.mcp_approval_signing_key
            or len(self.mcp_approval_signing_key) < 32
            or len(set(secrets)) != len(secrets)
        )
        if invalid:
            raise ValueError(
                "production secrets must be deployment-provided, distinct, "
                "and at least 32 characters"
            )
        return self

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
