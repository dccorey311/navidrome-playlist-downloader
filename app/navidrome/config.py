"""Configuration, read from environment variables only."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator


def _env(name: str, default: str) -> str:
    """An environment variable; one left blank in a compose file means the default."""
    return os.environ.get(name, "").strip() or default


class Settings(BaseModel):
    navidrome_url: str
    navidrome_public_url: str
    session_ttl_minutes: int = Field(default=120, ge=5, le=60 * 24 * 7)
    match_auto_tick_threshold: float = Field(default=0.85, ge=0.6, le=1.0)
    max_playlist_tracks: int = Field(default=500, ge=1, le=5000)
    trusted_proxy_header: str = "CF-Connecting-IP"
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


def get_settings() -> Settings:
    navidrome_url = _env("NAVIDROME_URL", "http://navidrome:4533")
    return Settings(
        navidrome_url=navidrome_url,
        navidrome_public_url=_env("NAVIDROME_PUBLIC_URL", navidrome_url),
        session_ttl_minutes=int(_env("SESSION_TTL_MINUTES", "120")),
        match_auto_tick_threshold=float(_env("MATCH_AUTO_TICK_THRESHOLD", "0.85")),
        max_playlist_tracks=int(_env("MAX_PLAYLIST_TRACKS", "500")),
        # Blank turns it off: the app is then not behind a proxy that sets one.
        trusted_proxy_header=os.environ.get("TRUSTED_PROXY_HEADER", "CF-Connecting-IP").strip(),
    )
