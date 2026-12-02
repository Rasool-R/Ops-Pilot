"""Application configuration management and validation."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDER_VALUES: frozenset[str] = frozenset({"", "unconfigured", "changeme", "change_me"})


def is_placeholder_secret(value: str) -> bool:
    """Return True when a secret is empty, a known placeholder, or an unfilled <TEMPLATE>."""
    normalized = value.strip()
    return normalized.lower() in PLACEHOLDER_VALUES or normalized.startswith("<")


class Settings(BaseSettings):
    """Typed, bounded application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # --- Application Core ---
    APP_NAME: str = "OpsPilot"
    APP_ENV: Literal["development", "testing", "staging", "production"] = "development"
    APP_HOST: str = "0.0.0.0"  # noqa: S104
    APP_PORT: int = Field(default=8000, ge=1, le=65535)
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    API_V1_STR: str = "/api/v1"

    # --- PostgreSQL Persistence ---
    # No credentialed default: DATABASE_URL must be supplied through the environment.
    DATABASE_URL: SecretStr = Field(
        default=SecretStr("postgresql+psycopg://opspilot_user@localhost:5432/opspilot_db"),
        description="SQLAlchemy PostgreSQL connection URI (masked in logs).",
    )
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=50)
    DB_POOL_TIMEOUT_SECONDS: int = Field(default=10, ge=1, le=60)

    # --- AI & LangGraph Bounded Execution ---
    LLM_PROVIDER: str = "openai"
    LLM_MODEL: str = "gpt-4o-mini"
    LLM_API_KEY: SecretStr = Field(default=SecretStr("unconfigured"))
    LLM_API_BASE_URL: str = Field(default="https://api.openai.com/v1")
    LLM_TEMPERATURE: float = Field(default=0.0, ge=0.0, le=1.0)
    LLM_TIMEOUT_SECONDS: int = Field(default=30, ge=1, le=120)
    LLM_MAX_RETRIES: int = Field(default=2, ge=0, le=5)
    LLM_MAX_OUTPUT_TOKENS: int = Field(default=300, ge=32, le=2000)
    GRAPH_MAX_STEPS: int = Field(default=10, ge=1, le=25)
    GRAPH_MAX_RETRIES: int = Field(default=2, ge=0, le=5)

    # --- LangSmith Tracing ---
    LANGCHAIN_TRACING_V2: bool = False
    LANGCHAIN_ENDPOINT: str = "https://api.smith.langchain.com"
    LANGCHAIN_API_KEY: SecretStr = Field(default=SecretStr("unconfigured"))
    LANGCHAIN_PROJECT: str = "opspilot-dev"

    # --- Bounded Telemetry Contracts ---
    PROMETHEUS_BASE_URL: str = "http://localhost:9090"
    ALERTMANAGER_BASE_URL: str = "http://localhost:9093"
    LOG_BACKEND_BASE_URL: str = "http://localhost:8001"
    SIMULATOR_BASE_URL: str = "http://localhost:8001"
    SIMULATOR_ADMIN_TOKEN: SecretStr = Field(default=SecretStr("unconfigured"))
    TELEMETRY_TIMEOUT_SECONDS: int = Field(default=5, ge=1, le=30)
    TELEMETRY_MAX_PAYLOAD_BYTES: int = Field(default=65536, ge=1024, le=524288)
    USE_MOCK_TELEMETRY: bool = True

    # --- Remediation & Verification ---
    REMEDIATION_DRY_RUN_ONLY: bool = True
    REMEDIATION_EXECUTOR: Literal["mock", "simulator"] = "mock"
    APPROVAL_EXPIRY_MINUTES: int = Field(default=30, ge=5, le=240)
    VERIFICATION_SAMPLES: int = Field(default=3, ge=1, le=10)
    VERIFICATION_INTERVAL_SECONDS: float = Field(default=0.0, ge=0.0, le=60.0)

    # --- Authentication & Authorization ---
    # Fail-closed: protected endpoints reject requests unless credentials are configured.
    # Format: comma-separated "principal:role:token" entries, role in viewer|operator|approver.
    API_KEYS: SecretStr = Field(default=SecretStr(""))
    WEBHOOK_SHARED_SECRET: SecretStr = Field(default=SecretStr("unconfigured"))

    # --- Correlation, Runbooks, Metrics ---
    RUNBOOKS_DIR: str = ""
    METRICS_ENABLED: bool = True

    @model_validator(mode="after")
    def _validate_production_secrets(self) -> "Settings":
        """Refuse insecure configuration in production."""
        if self.APP_ENV == "production":
            if is_placeholder_secret(self.WEBHOOK_SHARED_SECRET.get_secret_value()):
                raise ValueError("WEBHOOK_SHARED_SECRET must be configured in production.")
            if not self.API_KEYS.get_secret_value().strip():
                raise ValueError("API_KEYS must be configured in production.")
            if self.USE_MOCK_TELEMETRY:
                raise ValueError("USE_MOCK_TELEMETRY must be false in production.")
            if self.REMEDIATION_EXECUTOR == "mock":
                raise ValueError("REMEDIATION_EXECUTOR must not be 'mock' in production.")
        return self


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
