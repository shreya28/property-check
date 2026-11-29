"""Settings come from environment variables (prefix PC_) or a local .env file. No secrets in code."""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="PC_", extra="ignore")

    database_url: str
    session_hours: int = 8
    cookie_secure: bool = True
    max_failed_logins: int = 5
    lockout_minutes: int = 15
    data_dir: str = "data/demo"


@lru_cache
def get_settings() -> Settings:
    return Settings()
