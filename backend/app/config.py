from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL


class Settings(BaseSettings):
    app_environment: Literal["development", "test", "production"] = "development"
    app_role: Literal["api", "mcp", "migrate", "bootstrap"] = "api"
    app_name: str = "客户订单中心"
    database_url: str = Field(default="sqlite:///./customer_orders.db", repr=False)
    database_user: str | None = None
    database_password: str | None = Field(default=None, repr=False)
    database_host: str | None = None
    database_port: int = 5432
    database_name: str | None = None
    cors_origins: str = "http://localhost:5173"
    current_operator: str = "本地管理员"
    seed_demo: bool = False
    secret_key: str = Field(
        default="khzx-dev-secret-change-in-production-2026",
        repr=False,
    )
    mcp_read_token: str | None = Field(default=None, repr=False)
    mcp_followup_read_token: str | None = Field(default=None, repr=False)
    mcp_write_token: str | None = Field(default=None, repr=False)
    mcp_approval_signing_key: str | None = Field(default=None, repr=False)
    mcp_issuer_url: str = "http://localhost:9100"
    mcp_resource_server_url: str = "http://localhost:9100/mcp"
    mcp_write_in_progress_timeout_seconds: int = 30
    bootstrap_admin_username: str | None = None
    bootstrap_admin_password: str | None = Field(default=None, repr=False)
    bootstrap_admin_display_name: str = "系统管理员"

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    @model_validator(mode="after")
    def validate_production_secrets(self):
        database_parts = [
            self.database_user,
            self.database_password,
            self.database_host,
            self.database_name,
        ]
        if any(database_parts):
            if not all(database_parts):
                raise ValueError("database connection fields must be configured together")
            assert self.database_user is not None
            assert self.database_password is not None
            assert self.database_host is not None
            assert self.database_name is not None
            if self.database_password.startswith("replace_"):
                raise ValueError("database password placeholder is not allowed")
            self.database_url = URL.create(
                "postgresql+psycopg",
                username=self.database_user,
                password=self.database_password,
                host=self.database_host,
                port=self.database_port,
                database=self.database_name,
            ).render_as_string(hide_password=False)
        if self.app_environment == "production":
            provided = [value for value in (
                self.secret_key if self.app_role == "api" else None,
                self.mcp_read_token,
                self.mcp_followup_read_token,
                self.mcp_write_token,
                self.mcp_approval_signing_key,
            ) if value]
            required = (
                [self.secret_key]
                if self.app_role == "api"
                else [
                    self.mcp_read_token,
                    self.mcp_followup_read_token,
                    self.mcp_write_token,
                    self.mcp_approval_signing_key,
                ] if self.app_role == "mcp" else []
            )
            invalid = (
                any(value is None or len(value) < 32 for value in required)
                or any(value.startswith("replace_") for value in provided)
                or self.secret_key == "khzx-dev-secret-change-in-production-2026"
                    and self.app_role == "api"
                or len(set(provided)) != len(provided)
            )
            if invalid:
                raise ValueError(
                    "production secrets must be deployment-provided, distinct, "
                    "and at least 32 characters"
                )
            if self.app_role == "bootstrap":
                if (
                    not self.bootstrap_admin_username
                    or not self.bootstrap_admin_password
                    or self.bootstrap_admin_username.startswith("replace_")
                    or self.bootstrap_admin_password.startswith("replace_")
                    or len(self.bootstrap_admin_password) < 20
                ):
                    raise ValueError("bootstrap administrator requires one-time strong credentials")
        return self

    def require_role(self, expected: Literal["api", "mcp", "migrate", "bootstrap"]) -> None:
        if self.app_role != expected:
            raise RuntimeError(
                f"entrypoint requires APP_ROLE={expected}, got {self.app_role}"
            )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
