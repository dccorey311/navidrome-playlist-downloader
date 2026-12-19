"""Configuration, read from environment variables only."""

from __future__ import annotations

import os
from functools import lru_cache
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class Settings(BaseModel):
    navidrome_url: str
    navidrome_public_url: str
    session_ttl_minutes: int = Field(default=120, ge=5, le=60 * 24 * 7)
    match_auto_tick_threshold: float = Field(default=0.85, ge=0.6, le=1.0)
    max_playlist_tracks: int = Field(default=500, ge=1, le=5000)
    log_level: str = "INFO"
    trusted_proxy_header: str = "CF-Connecting-IP"
    cookie_secure: bool = True
    login_max_failures: int = Field(default=5, ge=1)
    login_window_minutes: int = Field(default=10, ge=1)
    login_lockout_minutes: int = Field(default=15, ge=1)
    match_concurrency: int = Field(default=5, ge=1, le=20)

    @field_validator("navidrome_url", "navidrome_public_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError("must be an absolute http(s) URL")
        return value

    @field_validator("log_level")
    @classmethod
    def _check_level(cls, value: str) -> str:
        value = value.upper()
        if value not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("invalid log level")
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    navidrome_url = os.environ.get("NAVIDROME_URL", "http://navidrome:4533")
    return Settings(
        navidrome_url=navidrome_url,
        navidrome_public_url=os.environ.get("NAVIDROME_PUBLIC_URL") or navidrome_url,
        session_ttl_minutes=int(os.environ.get("SESSION_TTL_MINUTES", "120")),
        match_auto_tick_threshold=float(os.environ.get("MATCH_AUTO_TICK_THRESHOLD", "0.85")),
        max_playlist_tracks=int(os.environ.get("MAX_PLAYLIST_TRACKS", "500")),
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        trusted_proxy_header=os.environ.get("TRUSTED_PROXY_HEADER", "CF-Connecting-IP").strip(),
        cookie_secure=_env_bool("COOKIE_SECURE", True),
    )
