import json
from typing import List, Union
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


class Settings(BaseSettings):
    """Centralized application settings loaded from environment variables or .env file."""

    APP_NAME: str = "ORVEX API"
    APP_ENV: str = "development"
    API_V1_PREFIX: str = "/api/v1"
    CORS_ORIGINS: Union[List[str], str] = ["http://localhost:5173"]
    LOG_LEVEL: str = "INFO"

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
