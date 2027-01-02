"""What is known about one download, and how the saved lists store it."""

import collections
import collections.abc
import copy
import time
import math
import types
from typing import Any, Optional

import format_catalog
from state_store import from_json_compatible, to_json_compatible


def _join_prefix(prefix: str, name: str) -> str:
    """*prefix* before *name*, with a '.' between them unless the prefix already
    ends in a separator: "Show - " gives "Show - Title", not "Show - .Title" (#994)."""
    if prefix[-1:].isspace() or prefix.endswith(('-', '_', '.')):
        return f'{prefix}{name}'
    return f'{prefix}.{name}'


_MAX_ENTRY_SANITIZE_DEPTH = 64


def _sanitize_entry(obj, _depth=0):
    """Recursively normalize yt-dlp ``info_dict`` data so it can be persisted.

    Live streams and newer yt-dlp versions may nest generators, iterators, sets, or
    objects that cannot be stored (e.g. locks) inside the extracted metadata.
    Containers become lists and dicts; a leaf the JSON state store cannot
    encode becomes None. (This used to test leaves with pickle, from when the
    queues were shelves: a value that pickled but was not JSON then failed the
    state write, and with it the add.)
    """
    if _depth > _MAX_ENTRY_SANITIZE_DEPTH:
        return None
    if obj is None or isinstance(obj, (bool, int, float, str, bytes)):
        return obj
    if isinstance(obj, types.GeneratorType):
        return _sanitize_entry(list(obj), _depth + 1)
    if isinstance(obj, collections.abc.Mapping):
        return {k: _sanitize_entry(v, _depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return type(obj)(_sanitize_entry(x, _depth + 1) for x in obj)
    if isinstance(obj, (set, frozenset)):
        return [_sanitize_entry(x, _depth + 1) for x in obj]
    if isinstance(obj, collections.deque):
        return [_sanitize_entry(x, _depth + 1) for x in obj]
    if isinstance(obj, collections.abc.Iterator):
        try:
            return _sanitize_entry(list(obj), _depth + 1)
        except Exception:
            return None
    try:
        to_json_compatible(obj)
        return obj
    except TypeError:
        return None

# What a stored DownloadInfo gets for a field it does not carry: records
# written before the field existed, and the progress fields a compact record
# leaves out. Adding a field to DownloadInfo means adding its default here.
_DOWNLOAD_INFO_DEFAULTS: dict[str, Any] = {
    "codec": "auto",
    "folder": "",
    "custom_name_prefix": "",
    "playlist_item_limit": 0,
    "split_by_chapters": False,
    "sponsorblock": False,
    "audio_tags": "with_cover",
    "video_password": None,
    "chapter_template": "",
    "subtitle_language": "en",
    "subtitle_mode": "prefer_manual",
    "ytdl_options_overrides": {},
    "wanted": [],
    "held_as": None,
    "entry": None,
    "subtitle_files": [],
    "chapter_files": [],
    "clip_start": None,
    "clip_end": None,
    "live_status": None,
    "live_release_timestamp": None,
    "status": "pending",
    "msg": None,
    "percent": None,
    "speed": None,
    "eta": None,
    "size": None,
    "duration": None,
    "error": None,
}


# Download types whose result is a media file with a running time. A thumbnail
# or caption file has none, even though the video it came from does.
_TIMED_DOWNLOAD_TYPES = ("video", "audio")


def _media_duration(value: Any) -> Optional[float]:
    """yt-dlp's ``duration`` in seconds, or None when it is missing or not a
    usable number (bools, strings, NaN, infinity, negatives)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _clipped_duration(duration: Optional[float], clip_start, clip_end) -> Optional[float]:
    """The running time of the file a download produces: the whole media, or
    only the section clip_start/clip_end cut out of it."""
    if clip_start is None and clip_end is None:
        return duration
    start = max(float(clip_start or 0.0), 0.0)
    end = float(clip_end) if clip_end is not None else None
    if duration is not None:
        end = duration if end is None else min(end, duration)
    if end is None or end < start:
        return None
    return end - start


class DownloadInfo:
    def __init__(
        self,
        id,
        title,
        url,
        quality,
        download_type,
        codec,
        format,
        folder,
        custom_name_prefix,
        error,
        entry,
        playlist_item_limit,
        split_by_chapters,
        chapter_template,
        subtitle_language="en",
        subtitle_mode="prefer_manual",
        ytdl_options_presets=None,
        ytdl_options_overrides=None,
        clip_start=None,
        clip_end=None,
        live_status=None,
        live_release_timestamp=None,
        sponsorblock=False,
        audio_tags='with_cover',
        video_password=None,
        wanted=(),
    ):
        self.id = id if len(custom_name_prefix) == 0 else _join_prefix(custom_name_prefix, id)
        self.title = title if len(custom_name_prefix) == 0 else _join_prefix(custom_name_prefix, title)
        self.url = url
        self.quality = quality
        self.download_type = download_type
        self.codec = codec
        self.format = format
        self.folder = folder
        self.custom_name_prefix = custom_name_prefix
        self.msg = self.percent = self.speed = self.eta = None
        # 'pending' means "waiting for the user to press Start" — an item added
        # with auto_start=False, sitting in self.pending. A download that is in
        # self.queue waiting for a MAX_CONCURRENT_DOWNLOADS slot is 'queued'
        # instead: it starts on its own and there is nothing to press. Keeping
        # both under one name left the UI showing a Start button that silently
        # did nothing (#1081).
        self.status = "pending"
        self.size = None
        self.timestamp = time.time_ns()
        self.error = error
        # Strip values the state store cannot hold (generators, iterators, locks, etc.)
        self.entry = _sanitize_entry(entry) if entry is not None else None
        self.playlist_item_limit = playlist_item_limit
        self.split_by_chapters = split_by_chapters
        self.sponsorblock = sponsorblock
        self.audio_tags = audio_tags
        self.video_password = video_password
        self.wanted = list(wanted)
        self.held_as = None  # the file in .held, when beets' script held it back
        self.chapter_template = chapter_template
        self.subtitle_language = subtitle_language
        self.subtitle_mode = subtitle_mode
        self.ytdl_options_presets = list(ytdl_options_presets or [])
        self.ytdl_options_overrides = dict(ytdl_options_overrides or {})
        self.clip_start = clip_start
        self.clip_end = clip_end
        self.live_status = live_status
        self.live_release_timestamp = live_release_timestamp
        self.subtitle_files = []
        self.duration = None
        self.set_duration(entry.get("duration") if isinstance(entry, dict) else None)

    def set_duration(self, source_duration) -> None:
        """Record how long the downloaded file runs, given the source media's
        ``duration`` as yt-dlp reports it. A missing or unusable value keeps
        the one already known, so a later report without a duration does not
        blank what extraction found."""
        if getattr(self, "download_type", None) not in _TIMED_DOWNLOAD_TYPES:
            self.duration = None
            return
        duration = _clipped_duration(
            _media_duration(source_duration),
            getattr(self, "clip_start", None),
            getattr(self, "clip_end", None),
        )
        if duration is not None:
            self.duration = duration

    # Fields that are useful server-side but must not be broadcast to browser
    # clients: ``entry`` is the full yt-dlp info-dict (potentially large and
    # re-sent on every progress tick), ``subtitle_files`` is only used
    # internally to derive the primary caption ``filename``, and
    # ``video_password`` is a secret supplied by the user that must never
    # reach browser clients (Socket.IO broadcasts, /history, etc.).
    _PUBLIC_EXCLUDED_FIELDS = ("entry", "subtitle_files", "video_password", "wanted", "held_as")

    def to_public_dict(self) -> dict:
        """Return the client-facing view, omitting server-only/bulky fields."""
        return {
            k: v
            for k, v in self.__dict__.items()
            if k not in self._PUBLIC_EXCLUDED_FIELDS
        }

    def __setstate__(self, state):
        """BACKWARD COMPATIBILITY: migrate old DownloadInfo from persistent queue files."""
        self.__dict__.update(state)
        if 'download_type' not in state:
            old_format = state.get('format', 'any')
            old_video_codec = state.get('video_codec', 'auto')
            old_quality = state.get('quality', 'best')
            old_subtitle_format = state.get('subtitle_format', 'srt')

            if old_format in format_catalog.format_ids('audio'):
                self.download_type = 'audio'
                self.codec = 'auto'
            elif old_format == 'thumbnail':
                self.download_type = 'thumbnail'
                self.codec = 'auto'
                self.format = 'jpg'
            elif old_format == 'captions':
                self.download_type = 'captions'
                self.codec = 'auto'
                self.format = old_subtitle_format
            else:
                self.download_type = 'video'
                self.codec = old_video_codec
                if old_quality == 'best_ios':
                    self.format = 'ios'
                    self.quality = 'best'
                elif old_quality == 'audio':
                    self.download_type = 'audio'
                    self.codec = 'auto'
                    self.format = 'm4a'
                    self.quality = 'best'
            self.__dict__.pop('video_codec', None)
            self.__dict__.pop('subtitle_format', None)

        for name, default in _DOWNLOAD_INFO_DEFAULTS.items():
            if name not in self.__dict__:
                # A copy, so records never share one mutable default.
                setattr(self, name, copy.copy(default))
        if not self.codec:
            self.codec = "auto"
        legacy_preset = self.__dict__.pop("ytdl_options_preset", None)
        if "ytdl_options_presets" not in self.__dict__:
            if isinstance(legacy_preset, str) and legacy_preset.strip():
                self.ytdl_options_presets = [legacy_preset.strip()]
            elif isinstance(legacy_preset, list):
                self.ytdl_options_presets = [str(x).strip() for x in legacy_preset if str(x).strip()]
            else:
                self.ytdl_options_presets = []


# "video_password" is deliberately excluded: it's a secret and must never be
# written to disk in plaintext. It only ever lives in memory for the lifetime
# of the process, so a pending download that survives a restart needs the
# password re-supplied by re-adding it.
_PERSISTED_DOWNLOAD_FIELDS = (
    "id",
    "title",
    "url",
    "quality",
    "download_type",
    "codec",
    "format",
    "folder",
    "custom_name_prefix",
    "playlist_item_limit",
    "split_by_chapters",
    "sponsorblock",
    "audio_tags",
    "chapter_template",
    "subtitle_language",
    "subtitle_mode",
    "ytdl_options_presets",
    "ytdl_options_overrides",
    "clip_start",
    "clip_end",
    "live_status",
    "live_release_timestamp",
    "status",
    "timestamp",
    "wanted",
    "held_as",
    "error",
    "msg",
    "filename",
    "size",
    "duration",
    "chapter_files",
)


_COMPACT_ENTRY_EXTRA_KEYS = frozenset(("n_entries", "__last_playlist_index", "track_number"))


def _compact_persisted_entry(entry: Any) -> Optional[dict[str, Any]]:
    if not isinstance(entry, dict):
        return None
    compact = {
        key: value
        for key, value in entry.items()
        if key.startswith("playlist") or key.startswith("channel") or key in _COMPACT_ENTRY_EXTRA_KEYS
    }
    return compact or None


def _download_info_to_record(
    info: DownloadInfo,
    *,
    include_entry: bool,
) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for key in _PERSISTED_DOWNLOAD_FIELDS:
        if hasattr(info, key):
            value = getattr(info, key)
            if value is not None:
                record[key] = to_json_compatible(value)
    if include_entry:
        compact_entry = _compact_persisted_entry(getattr(info, "entry", None))
        if compact_entry is not None:
            record["entry"] = to_json_compatible(compact_entry)
    return record


def _download_info_from_record(record: dict[str, Any]) -> DownloadInfo:
    info = DownloadInfo.__new__(DownloadInfo)
    info.__setstate__({key: from_json_compatible(value) for key, value in record.items()})
    return info
