from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Read from the environment or from a `.env` file next to the process."""

    model_config = SettingsConfigDict(env_prefix="GATEPASS_", env_file=".env", extra="ignore")

    database_url: SecretStr
    bot_token: SecretStr = SecretStr("")
    # Telegram ids of the people who may link chats and answer the bot's questions.
    owner_ids: Annotated[tuple[int, ...], NoDecode] = ()
    telegram_api: str = "https://api.telegram.org"
    default_locale: Literal["en", "uk"] = "en"
    timezone: str = "Europe/Kyiv"

    panel_host: str = "127.0.0.1"
    panel_port: int = 8000
    panel_secure_cookie: bool = True
    # Set only behind a reverse proxy that overwrites X-Forwarded-For.
    panel_trusted_proxy: str = ""

    request_timeout: float = Field(default=20, gt=0)
    invite_days: int = Field(default=7, ge=1, le=60)
    check_hours: int = Field(default=12, ge=1)

    @field_validator("owner_ids", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(int(part) for part in value.replace(",", " ").split())
        return value

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        ZoneInfo(value)
        return value


MIGRATIONS = Path(__file__).parent / "migrations"
