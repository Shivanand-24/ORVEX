import json
from typing import List, Union
from urllib.parse import urlsplit
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_AUTH_SECRETS = {
    "changeme",
    "change-me",
    "secret",
    "dev-secret",
    "development",
    "default",
    "orvex-secret",
    "password",
}

_INSECURE_DB_PASSWORDS = {
    "orvex_dev_secret",
    "postgres",
    "password",
    "changeme",
    "change-me",
    "secret",
    "dev",
    "development",
    "default",
    "admin",
    "123456",
    "test",
}


def _validate_production_database_url(raw_url: str, field_name: str) -> None:
    """Validate that a production database URL uses non-default credentials without exposing them."""
    url = (raw_url or "").strip()
    if not url:
        raise ValueError(f"{field_name} must be configured in production.")

    parsed = urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if not scheme:
        raise ValueError(f"{field_name} must be a valid database URL in production.")
    if scheme.startswith("sqlite"):
        return

    if not parsed.username or not parsed.password:
        raise ValueError(
            f"{field_name} must include explicit username and password credentials in production."
        )
    if parsed.password.lower() in _INSECURE_DB_PASSWORDS or len(parsed.password) < 12:
        raise ValueError(
            f"{field_name} uses an insecure or default password for production (minimum 12 characters)."
        )


class Settings(BaseSettings):
    """Centralized application settings loaded from environment variables or .env file."""

    APP_NAME: str = "ORVEX API"
    APP_ENV: str = "development"
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: Union[List[str], str] = ["http://localhost:5173"]
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: Union[str, None] = None

    @field_validator("LOG_FORMAT")
    @classmethod
    def validate_log_format(cls, v: Union[str, None]) -> Union[str, None]:
        if v is None:
            return None
        cleaned = v.strip().lower()
        if not cleaned:
            return None
        if cleaned not in ("json", "text"):
            raise ValueError("LOG_FORMAT must be either 'json' or 'text'.")
        return cleaned

    @property
    def effective_log_format(self) -> str:
        """Default to 'json' in production and 'text' in non-production environments."""
        if self.LOG_FORMAT is not None:
            return self.LOG_FORMAT
        env = (self.APP_ENV or "development").strip().lower()
        return "json" if env in ("production", "prod") else "text"

    # Database Configuration (PostgreSQL 16)
    DATABASE_URL: str = "postgresql+asyncpg://orvex_user:orvex_dev_secret@localhost:5432/orvex_db"
    SYNC_DATABASE_URL: str = "postgresql+psycopg2://orvex_user:orvex_dev_secret@localhost:5432/orvex_db"

    # LLM Gateway Configuration
    LLM_PROVIDER: str = "mock"
    LLM_MODEL: str = "gpt-4o-mini"
    LLM_API_KEY: Union[str, None] = None
    LLM_API_BASE_URL: Union[str, None] = None
    LLM_TIMEOUT_SECONDS: float = 30.0
    LLM_TEMPERATURE: float = 0.7
    LLM_MAX_TOKENS: int = 2048

    # Provider-Specific Credentials
    OPENAI_API_KEY: Union[str, None] = None
    ANTHROPIC_API_KEY: Union[str, None] = None
    GEMINI_API_KEY: Union[str, None] = None

    # Embedding Gateway Configuration
    EMBEDDING_PROVIDER: str = "mock"
    EMBEDDING_MODEL: str = "mock-embedding"
    EMBEDDING_DIMENSIONS: int = 384

    # Document Ingestion Configuration
    DOCUMENT_STORAGE_DIR: str = "./storage/documents"
    MAX_UPLOAD_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MB
    ALLOWED_DOCUMENT_EXTENSIONS: Union[List[str], str] = ["txt", "md", "pdf", "docx"]

    # RAG Retrieval Configuration
    RAG_TOP_K: int = 5
    RAG_SIMILARITY_THRESHOLD: float = 0.25

    # Agent Execution Runner Limits
    AGENT_MAX_STEPS: int = 8
    AGENT_MAX_TOTAL_TOKENS: int = 20000
    AGENT_TIMEOUT_SECONDS: float = 60.0
    AGENT_MAX_KNOWLEDGE_RESULTS: int = 10
    AGENT_MAX_OUTPUT_CHARS: int = 16000

    # Background Worker Configuration
    WORKER_POLL_INTERVAL_SECONDS: float = 1.0
    WORKER_MAX_BACKOFF_SECONDS: float = 30.0
    WORKER_HEARTBEAT_INTERVAL_SECONDS: float = 30.0
    WORKER_STALE_RECOVERY_INTERVAL_SECONDS: float = 60.0
    WORKER_STALE_JOB_MAX_AGE_SECONDS: int = 180
    WORKER_SHUTDOWN_GRACE_SECONDS: float = 30.0
    WORKER_RETRY_BASE_BACKOFF_SECONDS: int = 15
    WORKER_RETRY_MAX_BACKOFF_SECONDS: int = 300

    # Authentication Foundation Configuration
    AUTH_SECRET_KEY: Union[str, None] = None
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    @field_validator("ACCESS_TOKEN_EXPIRE_MINUTES")
    @classmethod
    def validate_access_token_expire_minutes(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("ACCESS_TOKEN_EXPIRE_MINUTES must be greater than 0.")
        return v

    @model_validator(mode="after")
    def validate_production_auth_settings(self) -> "Settings":
        env = (self.APP_ENV or "development").strip().lower()
        if env in ("production", "prod"):
            secret = (self.AUTH_SECRET_KEY or "").strip()
            if not secret:
                raise ValueError(
                    "AUTH_SECRET_KEY must be configured in production."
                )
            if secret.lower() in _INSECURE_AUTH_SECRETS or len(secret) < 32:
                raise ValueError(
                    "AUTH_SECRET_KEY is insecure or too short for production (minimum 32 characters)."
                )
            _validate_production_database_url(self.DATABASE_URL, "DATABASE_URL")
            _validate_production_database_url(self.SYNC_DATABASE_URL, "SYNC_DATABASE_URL")
        return self

    @field_validator("ALLOWED_DOCUMENT_EXTENSIONS", mode="before")
    @classmethod
    def parse_allowed_extensions(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.startswith("[") and v.endswith("]"):
                try:
                    return [str(ext).strip().lower().lstrip(".") for ext in json.loads(v)]
                except Exception:
                    pass
            return [ext.strip().lower().lstrip(".") for ext in v.split(",") if ext.strip()]
        return [str(ext).strip().lower().lstrip(".") for ext in v]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            if v.startswith("[") and v.endswith("]"):
                try:
                    return json.loads(v)
                except Exception:
                    pass
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        return v

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )


settings = Settings()
