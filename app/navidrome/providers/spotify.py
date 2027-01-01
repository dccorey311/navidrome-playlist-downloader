"""Spotify provider: reads the public embed page; no API key needed."""

from __future__ import annotations

import asyncio
import logging

import httpx

from navidrome.providers.base import ProviderError, SourcePlaylist
from navidrome.providers.spotify_parse import parse_embed_page, parse_song_count
from navidrome.urls import SPOTIFY_HOSTS, PlaylistRef, UrlError, fetch_limited

log = logging.getLogger(__name__)

EMBED_CAP_HINT = 100
RETRY_S = 1.0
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
        if resp.status_code == 429:
            raise ProviderError("Spotify is refusing requests right now. Try again later.")
        if resp.status_code >= 500:
            raise ProviderError("Spotify has a problem right now. Try again in a moment.")
        if resp.status_code >= 400:
            raise ProviderError(f"Spotify refused the request (HTTP {resp.status_code}).")

        playlist, listed = parse_embed_page(body)
        total = await self._total_count(ref)
        if not playlist.tracks:
            if playlist.warnings:
                raise ProviderError(f"There are no songs in it. {' '.join(playlist.warnings)}")
            if total:
                raise ProviderError("Spotify shows none of its songs. Local files can't be read.")
            raise ProviderError("That Spotify playlist is empty or isn't readable.")
        if warning := _missing(listed, total):
            playlist.warnings.append(warning)
        playlist.tracks = playlist.tracks[: max_tracks + 1]
        return playlist

    async def _total_count(self, ref: PlaylistRef) -> int | None:
        """Best effort: the real track count from the regular page's meta tags."""
        for wait in (0, RETRY_S):
            await asyncio.sleep(wait)
            try:
                _, resp, body = await fetch_limited(
                    self._http, ref.canonical_url, SPOTIFY_HOSTS, user_agent=CRAWLER_UA
                )
            except (httpx.HTTPError, UrlError):
                continue
            if resp.status_code == 200 and (count := parse_song_count(body)) is not None:
                return count
            if resp.status_code == 429:
                break
        log.info("Spotify did not say how many tracks the playlist has")
        return None


def _missing(listed: int, total: int | None) -> str:
    """What to say when the page doesn't list the whole playlist, or may not."""
    if total is not None and total <= listed:
        return ""
    if listed >= EMBED_CAP_HINT:
        if total is None:
            return f"Spotify only shows the first {listed} songs. The playlist may be longer."
        return (
            f"Spotify only shows the first {listed} of {total} songs. Put the other "
            f"{total - listed} in a playlist of their own to import them too."
        )
    if total is None:
        return "Spotify didn't say how long the playlist is, so check that no song is missing."
    return (
        f"Spotify lists {listed} of {total} songs. The rest may be local files, "
        "which can't be read."
    )
