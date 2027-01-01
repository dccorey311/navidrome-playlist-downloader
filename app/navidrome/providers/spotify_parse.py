"""All Spotify page parsing lives here, so a Spotify layout change is a one-file fix.

Verified against open.spotify.com in December 2026:

* ``/embed/playlist/<id>`` contains ``<script id="__NEXT_DATA__" type="application/json">``
  with ``props.pageProps.state.data.entity``: ``name``/``title`` and ``trackList``, a list of
  ``{"uri": "spotify:track:<id>", "title": str, "subtitle": "Artist A,\\u00a0Artist B",
  "duration": <ms>, "entityType": "track", "isExplicit": bool}``. Only a comma with a
  no-break space separates artists: "Tyler, The Creator" is one. No album is exposed. The
  list is capped (about 100 items) and leaves local files out.
* ``/playlist/<id>`` served to a crawler user agent has
  ``<meta name="music:song_count" content="N">`` with the real track count.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

from navidrome.providers.base import ProviderError, SourcePlaylist, SourceTrack

_NEXT_DATA = re.compile(
    r'<script[^>]*\bid="__NEXT_DATA__"[^>]*>(?P<json>.*?)</script>', re.DOTALL | re.IGNORECASE
)
_SONG_COUNT = re.compile(r'<meta\b[^>]*\bname="music:song_count"[^>]*>', re.IGNORECASE)
_CONTENT = re.compile(r'\bcontent="(\d+)"', re.IGNORECASE)
LAYOUT_CHANGED = (
    "Couldn't read this Spotify playlist. Spotify may have changed its page layout; "
    "the importer needs an update."
)
NOT_READABLE = (
    "This Spotify playlist isn't readable. Check the link, and make sure the playlist is "
    "public: private and personalised Spotify playlists can't be read."
)


def parse_embed_page(page: str) -> tuple[SourcePlaylist, int]:
    """The playlist, and how many entries of any kind the page lists."""
    match = _NEXT_DATA.search(page)
    if not match:
        raise ProviderError(LAYOUT_CHANGED)
    try:
        props: Any = json.loads(match.group("json"))["props"]["pageProps"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ProviderError(LAYOUT_CHANGED) from exc
    try:
        if isinstance(props, dict) and props.get("status") not in (None, 200):
            raise KeyError("status")
        entity = props["state"]["data"]["entity"]
    except (KeyError, TypeError) as exc:
        raise ProviderError(NOT_READABLE) from exc
    if not isinstance(entity, dict) or entity.get("type", "playlist") != "playlist":
        raise ProviderError(LAYOUT_CHANGED)

    raw_tracks = entity.get("trackList")
    if not isinstance(raw_tracks, list):
        raise ProviderError(LAYOUT_CHANGED)

    tracks = [t for t in (_parse_track(raw) for raw in raw_tracks) if t is not None]
    episodes = sum(isinstance(t, dict) and t.get("entityType") == "episode" for t in raw_tracks)
    unread = len(raw_tracks) - len(tracks) - episodes
    warnings = []
    if episodes:
        what = "1 podcast episode was" if episodes == 1 else f"{episodes} podcast episodes were"
        warnings.append(f"{what} left out.")
    if unread:
        what = "1 entry" if unread == 1 else f"{unread} entries"
        warnings.append(f"{what} couldn't be read and had to be left out.")
    name = str(entity.get("name") or entity.get("title") or "Imported playlist")
    playlist = SourcePlaylist(html.unescape(name).strip(), tracks, warnings)
    return playlist, len(raw_tracks)


def _parse_track(raw: Any) -> SourceTrack | None:
    if not isinstance(raw, dict) or raw.get("entityType", "track") != "track":
        return None
    title = str(raw.get("title") or "").strip()
    if not title:
        return None
    names = str(raw.get("subtitle") or "").split(",\u00a0")
    artists = [name for a in names if (name := a.replace("\u00a0", " ").strip())]
    duration = raw.get("duration")
    uri = str(raw.get("uri") or "")
    return SourceTrack(
        title=title,
        artists=artists,
        album=None,
        duration_ms=int(duration) if isinstance(duration, int | float) and duration > 0 else None,
        source_id=uri.removeprefix("spotify:track:") or None,
        explicit=explicit if isinstance(explicit := raw.get("isExplicit"), bool) else None,
    )


def parse_song_count(page: str) -> int | None:
    tag = _SONG_COUNT.search(page)
    match = tag and _CONTENT.search(tag.group(0))
    return int(match.group(1)) if match else None
