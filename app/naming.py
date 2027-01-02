"""File names: every download is ``Artist - Song.mp3``, straight in the download folder.

Two jobs. :func:`song_name` works out the artist and the song from what yt-dlp
extracted, reusing the playlist importer's clean-up code. :class:`NameClaims`
makes sure two different videos never end up with the same file name, also when
both are being downloaded at the same moment in separate processes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from mutagen import MutagenError
from mutagen.id3 import ID3
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.utils import DownloadCancelled, sanitize_filename

from navidrome.normalize import (
    clean_channel_name,
    clean_youtube_title,
    normalize_artist,
    split_artist_title,
    split_artists,
    strip_featuring,
    strip_versions,
)
from navidrome.providers.youtube import entry_to_track, orient_split

log = logging.getLogger('naming')

FILE_EXTENSION = 'mp3'
# The info-dict field the output template reads. Not a yt-dlp field, so nothing
# an extractor returns can set it.
NAME_FIELD = 'song_file_name'
# The tag that tells which part of the video a file holds.
CLIP_TAG = 'clip'
# Fixed in code on purpose: no environment variable reaches it.
OUTPUT_TEMPLATE = f'%({NAME_FIELD})s.%(ext)s'

# File systems allow 255 bytes. This leaves room for " [video id]", the
# extension and the suffixes yt-dlp adds while a download is running.
_MAX_NAME_BYTES = 180
_MAX_ID_CHARS = 32
_UNKNOWN_ARTIST = 'Unknown Artist'

_YOUTUBE_ID = re.compile(
    r'(?:youtu\.be/|youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#\s]*&)?v=|shorts/|live/|embed/|v/))([\w-]{11})'
)


@dataclass(frozen=True)
class SongName:
    artist: str
    title: str
    # True when the artist and song came from YouTube's own music data.
    from_music_data: bool


def _text(value: Any) -> str:
    return ' '.join(value.split()) if isinstance(value, str) else ''


def _first_text(info: dict, *keys: str) -> str:
    return next((text for key in keys if (text := _text(info.get(key)))), '')


def _credited_artists(info: dict) -> list[str]:
    artists = info.get('artists')
    if isinstance(artists, (list, tuple)):
        found = [text for artist in artists if (text := _text(artist))]
        if found:
            return found
    artist = _text(info.get('artist'))
    return [artist] if artist else []


def _main_artist(artist: str) -> str:
    # YouTube Music puts a spaced middle dot between credited artists.
    return strip_featuring(artist.split(' · ', 1)[0]) or artist


def _artist_from_title(credit: str, channel: str) -> str:
    """The main artist of an "Artist - Song" title's left side.

    "A, B" may be two artists or one band ("Earth, Wind & Fire"), so a joint
    credit is only cut down when the uploading channel is its first artist.
    """
    credit = strip_featuring(credit) or credit
    first = next(iter(split_artists(credit)[1:]), '')
    if first and channel and normalize_artist(first) == normalize_artist(channel):
        return first.strip()
    return credit


def _without_artist(title: str, *artists: str) -> str:
    """Drop "Artist - " from the front (or " - Artist" from the end) of a title."""
    known = {normalize_artist(a) for a in artists if a} - {''}
    while (split := split_artist_title(title)) is not None:
        left, right = split
        if normalize_artist(left) in known:
            # "Black Sabbath - Live" is a song called "Black Sabbath".
            if strip_versions(f'{left} - {right}') == left:
                return title
            title = right
        elif normalize_artist(right) in known:
            title = left
        else:
            break
    return title


def song_name(info: dict) -> SongName:
    """The artist and song to name and tag *info*'s file with. Never empty."""
    channel = _first_text(info, 'channel', 'uploader', 'creator', 'uploader_id')
    channel_artist = clean_channel_name(channel) or channel
    credited = _credited_artists(info)
    track = _text(info.get('track'))
    raw_title = _text(info.get('title'))

    if credited and track:
        artist = _main_artist(credited[0])
        title = _without_artist(track, artist, *credited)
        return SongName(artist, title or track, True)

    source = entry_to_track({**info, 'title': track or raw_title, 'track': None, 'artists': credited})
    title = source.title if source is not None else ''
    if credited:
        artist = _main_artist(credited[0])
    else:
        artist = channel_artist
        split = split_artist_title(clean_youtube_title(track or raw_title))
        if split is not None and not channel.lower().endswith(' - topic'):
            artist = _artist_from_title(orient_split(split, channel_artist)[0], channel_artist)
    artist = artist or _UNKNOWN_ARTIST
    title = _without_artist(title, artist, *credited)
    if normalize_artist(title) == normalize_artist(artist) and '|' in raw_title:
        # "Artist | Song": the clean-up took the song for a trailing extra.
        title = clean_youtube_title(raw_title.split('|', 1)[1]) or title
    return SongName(artist, title or raw_title or _text(info.get('id')) or 'Untitled', False)


def _shorten(text: str, limit: int) -> str:
    encoded = text.encode('utf-8', 'ignore')
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode('utf-8', 'ignore').rstrip()


def file_stem(name: SongName) -> str:
    """``Artist - Song`` as one safe path component, without an extension."""
    artist = strip_featuring(name.artist) or name.artist
    # Taking "(feat. X)" out of the middle leaves two spaces.
    title = _text(strip_featuring(name.title)) or name.title
    # Shorten the artist first, so a long credit cannot push the song out.
    stem = f'{_shorten(artist, _MAX_NAME_BYTES // 2)} - {title}'
    stem = sanitize_filename(unicodedata.normalize('NFC', stem))
    # A leading dot would hide the file.
    return _shorten(stem, _MAX_NAME_BYTES).lstrip('. ') or '_'


def video_key(url: Any, video_id: Any = None) -> str:
    """What identifies a video: its YouTube ID wherever there is one, else its URL."""
    url = _text(url)
    if match := _YOUTUBE_ID.search(url):
        return f'youtube:{match.group(1)}'
    return url or f'id:{video_id}'


def clip_label(start: Optional[float], end: Optional[float]) -> str:
    """The part of a video a file holds, such as "30-90" or "30-"; "" for all of it."""
    if not start and end is None:
        return ''
    return f'{start or 0:.10g}-{"" if end is None else format(end, ".10g")}'


def source_key(path: str) -> Optional[str]:
    """The video an MP3 was made from, read from the source URL in its tags.

    None when the file has none, such as a file that another program made.
    """
    try:
        tags = ID3(path)
    except (MutagenError, OSError):
        return None
    clip = next((str(frame.text[0]).strip() for frame in tags.getall(f'TXXX:{CLIP_TAG}') if frame.text), '')
    for frame in tags.values():
        # Only the fields yt-dlp writes the source URL to. A description can
        # link to any number of other videos.
        if not (frame.FrameID == 'COMM' or (
            frame.FrameID == 'TXXX' and frame.desc.lower() in ('purl', 'comment')
        )):
            continue
        for value in frame.text:
            value = str(value).strip()
            if re.fullmatch(r'https?://\S+', value):
                return _clip_key(video_key(value), clip)
    return None


def _clip_key(key: str, clip: str) -> str:
    """A part of a song is not the song: either can be downloaded after the other."""
    return f'{key} {clip}' if clip else key


class AlreadyDownloaded(DownloadCancelled):
    """The video's file is already in the download folder."""

    def __init__(self, path: str):
        super().__init__(f'Already downloaded: {path}')
        self.path = path


class NameClaims:
    """Reserves file names between downloads, which each run in their own process.

    A claim is a small file created with O_EXCL, so exactly one process can hold
    a name. It lives outside the download folder and is released by the server
    process once the download has ended, however it ended.
    """

    _WAIT_SECONDS = 0.25

    def __init__(self, claims_dir: str, owner: str):
        self._dir = claims_dir
        self._owner = owner

    def _path(self, target: str) -> str:
        # Case-folded, because a shared folder may treat "a" and "A" as one name.
        name = unicodedata.normalize('NFC', os.path.basename(target)).casefold()
        return os.path.join(self._dir, hashlib.sha256(name.encode('utf-8')).hexdigest())

    def _try_claim(self, target: str, key: str) -> Optional[str]:
        """Take the name; returns None on success, else the holder's video key."""
        path = self._path(target)
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError):
            for _ in range(20):
                try:
                    with open(path, encoding='utf-8') as claim:
                        return str(json.load(claim)['key'])
                except FileNotFoundError:
                    return self._try_claim(target, key)
                except (ValueError, KeyError, OSError):
                    time.sleep(0.05)  # created, but not written yet
            return ''
        with os.fdopen(handle, 'w', encoding='utf-8') as claim:
            json.dump({'key': key, 'owner': self._owner}, claim)
        return None

    def _release(self, target: str) -> None:
        try:
            os.remove(self._path(target))
        except FileNotFoundError:
            pass

    def choose(
        self, directory: str, stem: str, video_id: str, key: str,
        usable: Callable[[str], bool] = lambda path: True,
        waiting: Callable[[], None] = lambda: None,
    ) -> str:
        """The stem to save under, claimed for this download.

        Raises AlreadyDownloaded when this same video is already there. Waits
        while another download of this same video is running, since that decides
        it, and calls *waiting* each time it looks. A name held by a different
        video is left alone, and this one gets its ID added. This video's file
        is replaced when it isn't *usable*.
        """
        safe_id = sanitize_filename(video_id, restricted=True)[:_MAX_ID_CHARS] or 'video'
        with_id = f'{stem} [{safe_id}]'
        while True:
            broken = ''
            for candidate in (with_id, stem):
                path = os.path.join(directory, f'{candidate}.{FILE_EXTENSION}')
                if os.path.exists(path):
                    found = source_key(path)
                    if found == key or (candidate == with_id and found is None):
                        if usable(path):
                            raise AlreadyDownloaded(path)
                        broken = candidate
            for candidate in (broken,) if broken else (stem, with_id):
                path = os.path.join(directory, f'{candidate}.{FILE_EXTENSION}')
                holder = self._try_claim(path, key)
                if holder == key:
                    break  # this video is being downloaded right now
                if holder is not None:
                    continue
                if broken or not os.path.exists(path):
                    return candidate
                # Taken on disk. Look again at whose it is when it appeared
                # after the check above.
                self._release(path)
                if source_key(path) == key:
                    raise AlreadyDownloaded(path)
            else:
                # Both names belong to other videos: possible only when an ID is
                # not unique, across two sites. Never overwrite either.
                with_id = f'{with_id} {hashlib.sha256(key.encode()).hexdigest()[:8]}'
                continue
            waiting()
            time.sleep(self._WAIT_SECONDS)

    def release_all(self) -> None:
        """Give up every name this download holds."""
        try:
            names = os.listdir(self._dir)
        except OSError:
            return
        for name in names:
            path = os.path.join(self._dir, name)
            try:
                with open(path, encoding='utf-8') as claim:
                    owner = json.load(claim).get('owner')
            except (OSError, ValueError):
                continue
            if owner == self._owner:
                try:
                    os.remove(path)
                except OSError as exc:
                    log.warning('Could not release a file name: %s', exc)


class SongNamePreProcessor(PostProcessor):
    """Fills in missing artist/song tags and picks the file name, before yt-dlp uses either."""

    def __init__(
        self, downloader=None, *, directory: str, claims: NameClaims, clip: str = '',
        problem: Callable[[str, Any], str] = lambda path, duration: '',
        waiting: Callable[[], None] = lambda: None,
    ):
        super().__init__(downloader)
        self._waiting = waiting
        self._problem = problem
        self._directory = directory
        self._claims = claims
        self._clip = clip

    def run(self, info):
        name = song_name(info)
        if not name.from_music_data:
            info['track'] = name.title
            if not _credited_artists(info):
                info['artists'] = [name.artist]
                info['artist'] = name.artist
        url = info.get('webpage_url') or info.get('original_url') or info.get('url')
        if self._clip:
            info[f'meta_{CLIP_TAG}'] = self._clip  # yt-dlp writes these into the file
        info[NAME_FIELD] = self._claims.choose(
            self._directory, file_stem(name), str(info.get('id') or ''),
            _clip_key(video_key(url, info.get('id')), self._clip),
            usable=lambda path: not self._problem(path, info.get('duration')),
            waiting=self._waiting)
        return [], info
