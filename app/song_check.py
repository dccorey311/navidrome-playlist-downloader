"""The last look at a song before it may enter the download folder.

Navidrome shows a file as soon as it is there, and beets takes it from there. So a song without
an album, tags or a square cover, a damaged one and one that is not what somebody chose must
never arrive. :func:`problem_with` reads the finished file itself rather than what yt-dlp says
about it. Whatever it finds ends the download with :class:`HeldBack`: the file is deleted with
the working folder, and the reason is shown with the failed download.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import uuid
from collections.abc import Iterable
from typing import Any, Optional

from mutagen import MutagenError
from mutagen.id3 import ID3
from yt_dlp.postprocessor.common import PostProcessor
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
from yt_dlp.postprocessor.movefilesafterdownload import MoveFilesAfterDownloadPP
from yt_dlp.utils import DownloadCancelled, PostProcessingError

from navidrome.providers.base import SourceTrack
from navidrome.providers.youtube import is_delivered
from navidrome.video_search import fits

log = logging.getLogger('song_check')

MIN_COVER_PIXELS = 200
MAX_COVER_SLANT = 0.03  # how much longer one side may be than the other
MAX_SECONDS_OFF = 2.0
_TIMEOUT = 300

NO_ALBUM = 'It has no album, so Navidrome would show it under [Unknown Album].'
_TAGS = {'TIT2': 'title', 'TPE1': 'artist', 'TALB': 'album'}
# What programs write for want of a name. "NA", "?" and "Untitled" are names of real albums.
_PLACEHOLDER = re.compile(r'[\[<(]?\s*unknown (?:album|artist|title)\s*[\])>]?|[\[<]unknown[\]>]', re.IGNORECASE)


class HeldBack(DownloadCancelled):
    """The song must not enter the library; the message says why."""

    def __init__(self, reason: str):
        super().__init__(f'Held back: {reason}')
        self.reason = reason


def clean_text(text: str) -> str:
    """Without the characters nobody can see: a name of only those is no name."""
    return ''.join(
        c for c in text if unicodedata.category(c) != 'Cc' and c not in '\u200b\u2060\ufeff').strip()


def is_name(value: Any) -> bool:
    text = clean_text(str(value or ''))
    return bool(text) and not _PLACEHOLDER.fullmatch(text)


def _run(command: list[str], data: Optional[bytes] = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        command, input=data, stdin=None if data is not None else subprocess.DEVNULL,
        capture_output=True, timeout=_TIMEOUT, check=False)


def _picture_size(path: str, ffprobe: str) -> tuple[int, int]:
    out = _run([ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=width,height',
                '-of', 'csv=p=0', path])
    try:
        width, height = out.stdout.decode().strip().splitlines()[0].split(',')[:2]
        return int(width), int(height)
    except (IndexError, ValueError):
        return 0, 0


def is_square(width: int, height: int) -> bool:
    return bool(width and height) and max(width, height) <= min(width, height) * (1 + MAX_COVER_SLANT)


def _tag_problem(tags: ID3) -> str:
    for frame, name in _TAGS.items():
        values = [str(text) for found in tags.getall(frame) for text in found.text]
        if not any(is_name(value) for value in values):
            return NO_ALBUM if name == 'album' else f'It has no {name}.'
    return ''


def _cover_problem(tags: ID3, ffmpeg: str, ffprobe: str) -> str:
    pictures = tags.getall('APIC')
    if not pictures:
        return 'It has no cover.'
    if len(pictures) > 1:
        return 'It has more than one cover.'
    with tempfile.TemporaryDirectory(prefix='cover-') as folder:
        path = os.path.join(folder, 'cover')
        with open(path, 'wb') as file:
            file.write(pictures[0].data)
        width, height = _picture_size(path, ffprobe)
        decoded = _run([ffmpeg, '-nostdin', '-v', 'error', '-i', path, '-f', 'null', '-'])
    if not width or decoded.returncode or decoded.stderr.strip():
        return 'Its cover is damaged.'
    if not is_square(width, height):
        return f"Its cover isn't square ({width} x {height})."
    if min(width, height) < MIN_COVER_PIXELS:
        return f'Its cover is too small ({width} x {height}).'
    return ''


def _sound_problem(path: str, seconds: Optional[float], ffmpeg: str) -> str:
    """Play the whole file: a download can leave holes, and its header doesn't know."""
    out = _run([ffmpeg, '-nostdin', '-v', 'error', '-i', path, '-map', '0:a:0', '-f', 'null',
                '-progress', 'pipe:1', '-nostats', '-'])
    times = re.findall(rb'^out_time_us=(\d+)', out.stdout, re.MULTILINE)
    if out.returncode or out.stderr.strip() or not times:
        return 'The sound is damaged.'
    played = int(times[-1]) / 1_000_000
    if played <= 0:
        return 'There is no sound in it.'
    if seconds and abs(played - seconds) > MAX_SECONDS_OFF:
        return f'It is {played:.0f} seconds long instead of {seconds:.0f}, so a part is missing or added.'
    return ''


def problem_with(path: str, *, seconds: Optional[float], ffmpeg: str, ffprobe: str) -> str:
    """Why the finished MP3 must not enter the library, or "" if it may."""
    try:
        tags = ID3(path)
    except (MutagenError, OSError):
        return 'Its tags are missing or damaged.'
    try:
        return (_tag_problem(tags) or _cover_problem(tags, ffmpeg, ffprobe)
                or _sound_problem(path, seconds, ffmpeg))
    except (OSError, subprocess.SubprocessError) as exc:
        log.exception('Could not check %s', path)
        return f"It couldn't be checked ({type(exc).__name__})."


def wanted_track(wanted: dict[str, Any]) -> SourceTrack:
    return SourceTrack(
        title=str(wanted.get('title') or ''), artists=[str(a) for a in wanted.get('artists') or []],
        duration_ms=wanted.get('duration_ms'), explicit=wanted.get('explicit'))


class SongGatePP(PostProcessor):
    """Refuses, before anything is downloaded, what could not pass afterwards."""

    def __init__(self, downloader=None, *, wanted: Iterable[dict[str, Any]] = ()):
        super().__init__(downloader)
        self._wanted = list(wanted)

    def run(self, info):
        if not is_name(info.get('album')):
            raise HeldBack(NO_ALBUM)
        if self._wanted and not any(
                fits(wanted_track(w), info, str(w.get('listed_title') or '')) for w in self._wanted):
            names = self._wanted[0]
            song = f"{', '.join(names.get('artists') or [])} - {names.get('title')}"
            raise HeldBack(f'The video is another song or version than "{song}".')
        return [], info


class SquareCoverPP(FFmpegPostProcessor):
    """Cuts the cover out of the middle of a widescreen picture.

    Only for tracks that a label delivered: YouTube makes their picture by putting the cover on a
    wide background. In a music video's picture the middle is not a cover.
    """

    def run(self, info):
        picture = next((t for t in reversed(info.get('thumbnails') or []) if t.get('filepath')), None)
        if picture is None or not is_delivered(info):
            return [], info
        path = picture['filepath']
        width, height = _picture_size(path, self.probe_executable)
        if width <= height or is_square(width, height):
            return [], info
        # Older pictures are 4:3, with black bars above and below the widescreen one.
        side = min(height, round(width * 9 / 16))
        cut = f'{path}.square.jpg'
        done = _run([self.executable, '-nostdin', '-v', 'error', '-y', '-i', path,
                     '-vf', f'crop={side}:{side}', '-q:v', '2', cut])
        if done.returncode == 0 and os.path.exists(cut):
            os.replace(cut, path)
            picture['width'] = picture['height'] = side
        return [], info


class SongCheckPP(FFmpegPostProcessor):
    """Runs last, while the song is still in its working folder."""

    def __init__(self, downloader=None, *, clip: tuple[Optional[float], Optional[float]] = (None, None)):
        super().__init__(downloader)
        self._clip = clip

    def problem(self, path: str, duration: Any) -> str:
        return problem_with(path, seconds=clip_seconds(duration, *self._clip),
                            ffmpeg=self.executable, ffprobe=self.probe_executable)

    def run(self, info):
        if problem := self.problem(info['filepath'], info.get('duration')):
            raise HeldBack(problem)
        return [], info


def clip_seconds(duration: Any, start: Optional[float], end: Optional[float]) -> Optional[float]:
    """How long the file must be; None if the site doesn't say."""
    whole = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
    if end is not None and whole is not None:
        end = min(end, whole)
    end = whole if end is None else end
    return None if end is None else end - (start or 0)


def move_into_place(old: str, new: str) -> None:
    """Move a file so that nobody ever sees a part of it under its new name."""
    try:
        os.replace(old, new)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    part = os.path.join(os.path.dirname(new), f'.{uuid.uuid4().hex}.part')
    try:
        with open(old, 'rb') as source, open(part, 'wb') as target:
            shutil.copyfileobj(source, target, 1 << 20)
            target.flush()
            os.fsync(target.fileno())
        os.replace(part, new)
    finally:
        if os.path.exists(part):
            os.remove(part)
    os.remove(old)


class AtomicMovePP(MoveFilesAfterDownloadPP):
    """yt-dlp's last step, which copies between disks and can leave half a file."""

    def run(self, info):
        folder, name = os.path.split(info['filepath'])
        final_folder = info.get('__finaldir', folder)
        final_path = os.path.join(final_folder, name)
        moves: dict[str, str] = info['__files_to_move']
        if self._downloaded:
            moves[info['filepath']] = final_path
        for old, new in moves.items():
            new = new or os.path.join(final_folder, os.path.basename(old))
            if os.path.abspath(old) == os.path.abspath(new) or not os.path.exists(old):
                continue
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                move_into_place(old, new)
            except OSError as exc:
                raise PostProcessingError(f'The song could not be saved: {exc.strerror or exc}') from exc
        info['filepath'] = final_path
        return [], info
