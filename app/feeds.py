"""Reading playlists and channels: guarded yt-dlp extraction, feed context, Browse."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import logging
import types
from functools import partial
from typing import Any, Optional

import yt_dlp
import yt_dlp.networking.impersonate
from url_guard import validate_url, download_proxies, socket_guard_scope

log = logging.getLogger("feeds")

VIDEO_ONLY_MSG = (
    "This URL points to a single video, not a channel or playlist. Use Download instead."
)
NO_ENTRIES_MSG = "No entries found at this URL."
_MEDIA_HINT_FIELDS = (
    "duration",
    "timestamp",
    "release_timestamp",
    "upload_date",
    "view_count",
    "live_status",
    "availability",
)


def _impersonate_opt(ytdl_options: dict) -> dict:
    opts = dict(ytdl_options)
    if "impersonate" in opts:
        opts["impersonate"] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(
            opts["impersonate"]
        )
    return opts


# The image ships yt-dlp's bgutil PO token provider and starts it on loopback
# (docker-entrypoint.sh); the plugin dials this URL unless pointed elsewhere.
# Without a token YouTube serves 403s, so the connect-time guard has to let the
# download subprocess reach it.
_POT_PROVIDER_DEFAULT_URL = "http://127.0.0.1:4416"

# extractor-arg keys the bgutil HTTP provider reads its base URL from: the
# current one first, then the deprecated form it still honours.
_POT_PROVIDER_BASE_URL_ARGS = (
    ("youtubepot-bgutilhttp", "base_url"),
    ("youtube", "getpot_bgutil_baseurl"),
)


def _pot_provider_urls(ytdl_opts: dict) -> tuple:
    """Every PO token provider endpoint this download may dial: the bundled one,
    plus any the operator pointed yt-dlp at through ``extractor_args``. The
    bundled server runs either way, so it stays allowed even when a base URL is
    configured."""
    urls = [_POT_PROVIDER_DEFAULT_URL]
    extractor_args = ytdl_opts.get("extractor_args")
    if isinstance(extractor_args, dict):
        for ie_key, arg in _POT_PROVIDER_BASE_URL_ARGS:
            section = extractor_args.get(ie_key)
            values = section.get(arg) if isinstance(section, dict) else None
            if values:
                urls.append(values[0])
    return tuple(urls)

def extraction_guard(config, ytdl_opts: dict):
    """The connect-time socket guard, for an extraction run on the calling thread.

    Extraction runs in the main process, outside the download subprocess's
    process-wide guard, and yt-dlp follows redirects and re-resolves hostnames
    while it extracts. ``validate_url`` only checked the submitted URL, so
    without this a redirect or a rebinding hostname reached internal hosts, and
    the error or title that came back told the requester what answered there.
    *ytdl_opts* are the options the extraction runs with: they name the proxy and
    PO token provider it is allowed to dial.
    """
    return socket_guard_scope(
        getattr(config, "ALLOW_PRIVATE_ADDRESSES", False),
        proxy_urls=(ytdl_opts.get("proxy"),),
        service_urls=_pot_provider_urls(ytdl_opts),
    )


@contextlib.contextmanager
def closing_ydl(ydl):
    """Use *ydl*, then close it to release its HTTP connections.

    A YoutubeDL keeps its connection pool open until close(). In the
    long-lived main process, one left to the garbage collector kept its
    sockets in CLOSE_WAIT, two per extraction, until the process ran out of
    file descriptors and every request failed (#1144).

    close() also writes the cookie jar back to ``cookiefile``. The main process
    should not: it would rewrite the shared cookies file in place on every
    extraction, from concurrent threads, could put a stale jar over cookies
    just uploaded, and raises once the extraction has already succeeded when
    the file is read-only (a ``:ro`` mount). So that write is skipped.
    """
    try:
        yield ydl
    finally:
        ydl.params.pop("cookiefile", None)
        ydl.close()


def _build_ydl_params(
    config, *, playlistend: Optional[int] = None, extra_opts: Optional[dict[str, Any]] = None
) -> dict:
    params: dict[str, Any] = {
        "quiet": not logging.getLogger().isEnabledFor(logging.DEBUG),
        "verbose": logging.getLogger().isEnabledFor(logging.DEBUG),
        "no_color": True,
        "extract_flat": True,
        "ignore_no_formats_error": True,
        "lazy_playlist": True,
        "paths": {"home": config.DOWNLOAD_DIR, "temp": config.TEMP_DIR},
        # Copies: YoutubeDL fills its defaults into nested dicts (outtmpl) in
        # place, which would otherwise rewrite YTDL_OPTIONS.
        **copy.deepcopy(config.YTDL_OPTIONS),
        **copy.deepcopy(extra_opts or {}),
        # This only reads. yt-dlp emits the playlist-level infojson, description
        # and thumbnail regardless of `download`, so without this a
        # writeinfojson user would get those files for looking at a playlist.
        "allow_playlist_files": False,
    }
    # Leave YouTube's hidden private/deleted placeholders out: they cannot be
    # downloaded. Added to, not replacing, any compat_opts the user configured.
    params["compat_opts"] = set(params.get("compat_opts") or ()) | {"no-youtube-unavailable-videos"}
    params = _impersonate_opt(params)
    if playlistend is not None and playlistend > 0:
        params["playlistend"] = playlistend
    return params


def _is_media_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    etype = str(entry.get("_type") or "")
    if etype in ("playlist", "multi_video", "channel"):
        return False
    if entry.get("entries"):
        return False
    url = _entry_video_url(entry)
    if not url:
        return False
    ie_key = str(entry.get("ie_key") or entry.get("extractor_key") or "").lower()
    if any(token in ie_key for token in ("playlist", "channel", "tab")):
        return any(entry.get(field) is not None for field in _MEDIA_HINT_FIELDS)
    return True


def unexpected_ytdl_error(exc: Exception) -> str:
    """The user-facing message for an exception yt-dlp let escape unwrapped.

    yt-dlp only wraps its own failures in YoutubeDLError; an extractor bug
    (a bare AttributeError, say) comes out as-is (#1108). Callers log the
    traceback and report this instead of letting the exception through.
    """
    return f"Unexpected yt-dlp error: {type(exc).__name__}: {exc} (see the server log)"


def extract_flat_playlist(
    config, url: str, playlistend: Optional[int], *, extra_opts: Optional[dict[str, Any]] = None, _depth: int = 0
):
    """Return (info_dict, entries_list) for playlist/channel URLs."""
    params = _build_ydl_params(config, playlistend=playlistend, extra_opts=extra_opts)
    with extraction_guard(config, params), closing_ydl(yt_dlp.YoutubeDL(params=params)) as ydl:
        info = ydl.extract_info(url, download=False)
        entries = (info or {}).get("entries") or []
        # A lazy playlist fetches as it is iterated, through this instance, so
        # this belongs under the guard too, and before it is closed: iterated
        # afterwards, it would open a connection pool that nothing closes.
        if isinstance(entries, types.GeneratorType):
            entries = list(entries)
    if not info:
        return None, []
    etype = info.get("_type") or "video"
    if etype == "video":
        return info, []
    if etype in ("playlist", "channel"):
        # Drop None placeholders from incomplete flat playlists
        entries = [e for e in entries if e]
        media_entries = [e for e in entries if _is_media_entry(e)]
        if media_entries:
            return info, media_entries
        if _depth < 1:
            proxies = download_proxies({**config.YTDL_OPTIONS, **(extra_opts or {})})
            for ent in entries[:5]:
                nested_url = _entry_video_url(ent)
                if not nested_url:
                    continue
                # nested_url comes from remote playlist content; guard it too,
                # against the same proxy map this scan is using.
                if validate_url(
                    nested_url,
                    allow_private=getattr(config, "ALLOW_PRIVATE_ADDRESSES", False),
                    proxies=proxies,
                ) is not None:
                    continue
                nested_info, nested_entries = extract_flat_playlist(
                    config,
                    nested_url,
                    playlistend,
                    extra_opts=extra_opts,
                    _depth=_depth + 1,
                )
                if nested_entries:
                    return nested_info, nested_entries
        return info, entries
    if etype.startswith("url") and info.get("url"):
        # Single nested URL without playlist wrapper — treat as not a playlist
        return info, []
    return info, []


def _entry_video_url(entry: dict) -> Optional[str]:
    return entry.get("webpage_url") or entry.get("url")


async def browse_playlist(config, url: str, playlist_item_limit: int) -> dict:
    """Flat-probe a playlist/channel URL and return its entries for the Browse dialog.

    Read-only: nothing is downloaded, queued or persisted. A limit <= 0 means
    no limit.
    """
    loop = asyncio.get_running_loop()
    # SSRF guard, same as the download queue: block non-http(s) schemes and
    # internal/metadata hosts before yt-dlp fetches anything.
    proxies = download_proxies(config.YTDL_OPTIONS)
    url_error = await loop.run_in_executor(
        None,
        partial(
            validate_url,
            url,
            allow_private=getattr(config, "ALLOW_PRIVATE_ADDRESSES", False),
            proxies=proxies,
        ),
    )
    if url_error is not None:
        log.warning('Rejected browse URL "%s": %s', url, url_error)
        return {"status": "error", "msg": url_error}
    try:
        info, entries = await loop.run_in_executor(
            None,
            partial(
                extract_flat_playlist,
                config,
                url,
                playlist_item_limit if playlist_item_limit > 0 else None,
            ),
        )
    except yt_dlp.utils.YoutubeDLError as exc:
        return {"status": "error", "msg": str(exc)}
    except Exception as exc:
        log.exception("yt-dlp crashed browsing %s", url)
        return {"status": "error", "msg": unexpected_ytdl_error(exc)}

    if not info:
        return {"status": "error", "msg": "Could not resolve URL"}
    if (info.get("_type") or "video") not in ("playlist", "channel"):
        return {"status": "error", "msg": VIDEO_ONLY_MSG}

    items: list[dict] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_url = _entry_video_url(entry)
        if not entry_url:
            continue
        duration = entry.get("duration")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            duration = None
        items.append({
            "url": entry_url,
            "title": entry.get("title") or entry_url,
            "duration": duration,
        })
    if not items:
        return {"status": "error", "msg": NO_ENTRIES_MSG}
    return {"status": "ok", "title": info.get("title") or url, "entries": items}


def _entry_id(entry: dict) -> Optional[str]:
    eid = entry.get("id")
    if eid is not None:
        return str(eid)
    url = _entry_video_url(entry)
    return url


def is_channel_extraction(feed: dict) -> bool:
    """Return True when yt-dlp reported a channel as a playlist.

    A channel *tab* -- ``/channel/UC...``, ``/@handle/videos``, and the
    streams, shorts and playlists tabs -- is extracted with ``id`` equal to
    ``channel_id``. A channel addressed without a tab keeps the form it was
    asked for instead: ``@handle`` for a handle URL and the vanity name for
    a legacy ``/c/`` URL. Both of those match ``uploader_id``, which is the
    handle either way, so compare against it as well.

    A real playlist has an id of its own and matches neither, even though
    it also carries its owner's ``channel_id``.
    """
    channel_id = feed.get("channel_id")
    feed_id = feed.get("id")
    if not channel_id or not feed_id:
        return False
    if feed_id == channel_id:
        return True
    uploader_id = feed.get("uploader_id")
    if not uploader_id:
        return False
    # Compared without case because a legacy vanity name and the handle it
    # became need not agree on it. No playlist id can collide here: those
    # are 'PL...', 'OLAK...' and the like, never a handle.
    handle = uploader_id.casefold()
    feed_id = feed_id.casefold()
    return handle in (feed_id, f"@{feed_id}")


def annotate_feed_entry(entry: dict, feed: dict, etype: str, index: int, total_entries: int) -> None:
    """Copy a playlist's or channel's context onto one of its flat entries.

    A flat scan leaves the entries without it, and the tagging step takes the
    album name and track number of an album playlist from these keys. ``etype`` is
    ``"playlist"`` or ``"channel"``; ``index`` is 1-based.
    """
    if etype == "channel":
        entry["channel"] = feed.get("channel") or feed.get("uploader") or feed.get("title") or feed.get("id")
    else:
        entry["playlist"] = feed.get("id") or feed.get("channel_id") or feed.get("channel")
    entry[f"{etype}_index"] = f"{index:0{len(str(total_entries))}d}"
    entry[f"{etype}_count"] = total_entries
    entry[f"{etype}_autonumber"] = index
    # n_entries: standard yt-dlp field for total count (used by template engine)
    # __last_playlist_index: yt-dlp internal field for auto-padding autonumber
    entry["n_entries"] = total_entries
    entry["__last_playlist_index"] = total_entries
    for prop in ("id", "title", "uploader", "uploader_id"):
        if prop in feed:
            entry[f"{etype}_{prop}"] = feed[prop]
