from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import computed_field
from pydantic_settings import BaseSettings, SettingsConfigDict


ENV_PATH = Path(__file__).resolve().parents[2] / "configs/.env"
SECRETS_ENV_PATH = Path(__file__).resolve().parents[2] / "configs/secrets/.env"
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=[str(SECRETS_ENV_PATH), str(ENV_PATH)], 
        env_file_encoding="utf-8", 
        case_sensitive=False, 
        extra="ignore"
    )

    # App
    APP_ENV: str = "dev"
    APP_NAME: str = "expense-tracker"
    LOG_LEVEL: str = "INFO"

    # Encryption of stored credentials. MARTY_SECRET_KEY (a Fernet key) wins
    # over the key file at DATA_DIR/master.key.
    DATA_DIR: str = str(DEFAULT_DATA_DIR)
    MARTY_SECRET_KEY: str | None = None

    # Where statements and CSVs are kept: "auto", "local" or "gcs". Local files
    # are under DATA_DIR/files; "auto" uses the bucket below if one is configured.
    STORAGE_BACKEND: str = "auto"

    # Model providers. A key saved in the app wins over these.
    OPENAI_API_KEY: str | None = None
    ANTHROPIC_API_KEY: str | None = None
    GEMINI_API_KEY: str | None = None

    # Database
    DB_HOST: str = "localhost"
    DB_PORT: int = 5432
    DB_NAME: str = "expense_tracker"
    DB_USER: str = "chaitanya"
    DB_PASSWORD: str = ""

    # Where Google sends the browser back when Gmail is connected from the app.
    GMAIL_REDIRECT_URI: str = "http://localhost:8000/api/gmail/callback"

    # Gmail API - Primary Account
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: str | None = None
    GOOGLE_REFRESH_TOKEN: str | None = None
    GOOGLE_PROJECT_ID: str | None = None
    GOOGLE_REDIRECT_URI: str | None = None
    GOOGLE_CLIENT_SECRET_FILE: str | None = None
    
    # Gmail API - Secondary Account (Optional)
    GOOGLE_CLIENT_ID_2: str | None = None
    GOOGLE_CLIENT_SECRET_2: str | None = None
    GOOGLE_REFRESH_TOKEN_2: str | None = None
    GOOGLE_CLIENT_SECRET_FILE_2: str | None = None

    # Google Cloud Storage
    GOOGLE_CLOUD_PROJECT_ID: str | None = None
    GOOGLE_CLOUD_BUCKET_NAME: str | None = None
    GOOGLE_APPLICATION_CREDENTIALS: str | None = None

    # Settlements
    CURRENT_USER_NAMES: str = "me,chaitanya gvs,chaitanya"

    # Auth
    AUTH_USERNAME: str = "admin"
    AUTH_PASSWORD_HASH: str = ""
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRY_DAYS: int = 7
    FRONTEND_URL: str = "http://localhost:3000"
    # Set to true temporarily when accessing production backend from a local dev
    # frontend on a different domain (cross-site cookie support).
    COOKIE_SAMESITE_NONE: bool = False

    # Sentry
    SENTRY_DSN: str | None = None
    VISION_AGENT_API_KEY: str | None = None

    # Email ingestion scheduler
    EMAIL_INGESTION_INTERVAL_HOURS: int = 4

    # Statement search window: emails are fetched from the Nth of the previous
    # month to the Nth of the current month. Set to a day that's safely after
    # the latest bank delivers statements (default: 25).
    STATEMENT_SEARCH_DAY: int = 25

    @computed_field
    @property
    def DATABASE_URL(self) -> str:  # noqa: N802 (FastAPI convention)
        return (
            f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASSWORD}"
            f"@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


