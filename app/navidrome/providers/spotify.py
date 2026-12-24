"""Spotify provider: reads the public embed page; no API key needed."""

from __future__ import annotations

import logging

import httpx

from navidrome.providers.base import ProviderError, SourcePlaylist
from navidrome.providers.spotify_parse import parse_embed_page, parse_song_count
from navidrome.urls import SPOTIFY_HOSTS, PlaylistRef, UrlError, fetch_limited

log = logging.getLogger(__name__)

EMBED_CAP_HINT = 100
CRAWLER_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


class SpotifyProvider:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def fetch(self, ref: PlaylistRef, max_tracks: int) -> SourcePlaylist:
        embed_url = f"https://open.spotify.com/embed/playlist/{ref.playlist_id}"
        try:
            _, resp, body = await fetch_limited(self._http, embed_url, SPOTIFY_HOSTS)
        except httpx.HTTPError as exc:
            raise ProviderError("Spotify couldn't be reached. Try again in a moment.") from exc
        if resp.status_code == 404:
            raise ProviderError("That Spotify playlist doesn't exist or isn't public.")
        if resp.status_code >= 400:
            raise ProviderError(f"Spotify refused the request (HTTP {resp.status_code}).")

        playlist = parse_embed_page(body)
        if not playlist.tracks:
            raise ProviderError("That Spotify playlist is empty or isn't readable.")

        total = await self._total_count(ref)
        exposed = len(playlist.tracks)
        if total is not None and total > exposed:
            playlist.warnings.append(f"Spotify only exposed {exposed} of {total} tracks.")
        elif total is None and exposed >= EMBED_CAP_HINT:
            playlist.warnings.append(
                f"Spotify only exposed {exposed} tracks; the playlist may be longer."
            )
        playlist.tracks = playlist.tracks[: max_tracks + 1]
        return playlist

    async def _total_count(self, ref: PlaylistRef) -> int | None:
        """Best effort: the real track count from the regular page's meta tags."""
        try:
            _, resp, body = await fetch_limited(
                self._http, ref.canonical_url, SPOTIFY_HOSTS, user_agent=CRAWLER_UA
            )
        except (httpx.HTTPError, UrlError):
            log.info("spotify track count unavailable", extra={"playlist_id": ref.playlist_id})
            return None
        return parse_song_count(body) if resp.status_code == 200 else None
