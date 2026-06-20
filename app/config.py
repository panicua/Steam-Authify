from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    DATABASE_URL: str
    REDIS_URL: str = "redis://redis:6379/0"

    SECRET_KEY: str
    FERNET_KEY: str

    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str

    DEBUG: bool = False
    API_V1_PREFIX: str = "/api/v1"

    # Telegram
    TELEGRAM_BOT_TOKEN: str = ""

    # CORS
    CORS_ORIGINS: str = ""

    # Bootstrap
    BOOTSTRAP_TOKEN: str = ""

    # JWT
    JWT_SECRET_KEY: str = ""
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24

    # Steam outbound rate limiting.
    # All Steam traffic egresses from a single server IP, so Steam applies one
    # shared per-IP rate-limit bucket across every user/account. These settings
    # serialize and space outbound steamcommunity.com requests to avoid IP bans.
    STEAM_WEB_MIN_INTERVAL_MS: int = 500      # min spacing between any steamcommunity.com request
    STEAM_THROTTLE_MAX_WAIT_S: float = 30.0   # max time a request waits for a throttle slot before erroring
    STEAM_CONFIRMATION_BATCH_MAX: int = 50    # max confirmations accepted in one batch request
    STEAM_MULTIACCEPT_CHUNK: int = 20         # max confirmations per multiajaxop request

    @property
    def sync_database_url(self) -> str:
        return self.DATABASE_URL.replace("+asyncpg", "+psycopg2").replace(
            "postgresql+psycopg2", "postgresql"
        )


settings = Settings()
