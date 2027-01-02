"""A YoutubeDL that only writes where a download may."""

import os
import yt_dlp
from yt_dlp.postprocessor.movefilesafterdownload import MoveFilesAfterDownloadPP
from song_check import AtomicMovePP


def _is_within_directory(real_base: str, real_target: str) -> bool:
    """True if ``real_target`` is inside (or equal to) ``real_base``.

    Both arguments must already be resolved with ``os.path.realpath``. Uses
    ``commonpath`` rather than ``startswith`` so a sibling directory sharing a
    name prefix (e.g. base ``/downloads`` vs ``/downloads-secret``) cannot be
    reached via ``../downloads-secret``.
    """
    try:
        return os.path.commonpath([real_base, real_target]) == real_base
    except ValueError:
        # Raised when paths are on different drives (Windows) or mix
        # absolute/relative; treat as outside the base directory.
        return False


# Room left for the suffixes yt-dlp appends after prepare_filename has run:
# '.part' and '.ytdl' while the download is in flight, '.f<format_id>' for a
# stream fetched on its own before merging, '-Frag<n>' for fragmented
# downloads. A name trimmed to exactly the limit would still fail the moment
# one of those is added, which is what the '.part' in the reported errors is.
_NAME_SUFFIX_RESERVE_BYTES = 32
# POSIX guarantees at least this much, and it is what ext4/xfs/btrfs allow.
_FALLBACK_NAME_MAX_BYTES = 255
# Keep a recognisable stem even on a filesystem with a very short limit.
_MIN_STEM_BYTES = 16
# Longer than this is not really an extension (a title ending in '.something'),
# so the whole name is treated as the stem rather than preserving it.
_MAX_EXT_BYTES = 16


def _name_max_bytes(directory: str) -> int:
    """The filesystem's filename limit, in bytes, for *directory*."""
    try:
        return int(os.pathconf(directory or '.', 'PC_NAME_MAX'))
    except (OSError, ValueError, AttributeError):
        # The directory may not exist yet, and pathconf is not available on every platform.
        return _FALLBACK_NAME_MAX_BYTES


def _trim_to_name_max(path: str) -> str:
    """Shorten the final component of *path* to what the filesystem accepts.

    The limit is a byte count, not a character count: a title of accented or
    CJK characters hits it in half as many characters, or fewer. The extension
    is preserved, since it is what decides how the file is handled afterwards.
    """
    directory, name = os.path.split(path)
    if not name:
        return path
    encoded = name.encode('utf-8', 'surrogatepass')
    limit = _name_max_bytes(directory) - _NAME_SUFFIX_RESERVE_BYTES
    if len(encoded) <= limit:
        return path

    stem, ext = os.path.splitext(name)
    ext_bytes = ext.encode('utf-8', 'surrogatepass')
    if len(ext_bytes) > _MAX_EXT_BYTES:
        stem, ext, ext_bytes = name, '', b''
    stem_limit = max(limit - len(ext_bytes), _MIN_STEM_BYTES)
    # 'ignore' drops a multi-byte character the cut landed inside of.
    trimmed = stem.encode('utf-8', 'surrogatepass')[:stem_limit].decode('utf-8', 'ignore').rstrip()
    return os.path.join(directory, (trimmed or '_') + ext)


# Names MeTube reads its state from inside STATE_DIR: the JSON stores and the
# shelve files of the legacy format they replaced, which are still read when
# no JSON store exists yet.
_STATE_FILE_NAMES = frozenset(
    stem + suffix
    for stem in ('queue', 'completed', 'pending', 'subscriptions')
    for suffix in ('', '.json', '.db', '.dat', '.dir', '.bak', '.pag')
)


def _is_state_path(real_state_dir: str | None, real_roots, real_target: str) -> bool:
    """True if a download writing ``real_target`` could plant a file MeTube loads as state.

    All arguments must already be resolved with ``os.path.realpath``. When
    STATE_DIR sits inside a download root (the Docker image keeps it at
    ``/downloads/.metube``), nothing a download writes belongs anywhere in it.
    When STATE_DIR is itself a download root or contains one (both default to
    ``.`` when run from source), downloads legitimately land beside the state
    files, so only the state file names are protected.
    """
    if not real_state_dir or not _is_within_directory(real_state_dir, real_target):
        return False
    if not any(_is_within_directory(real_state_dir, root) for root in real_roots):
        return True
    return (
        os.path.dirname(real_target) == real_state_dir
        and os.path.basename(real_target) in _STATE_FILE_NAMES
    )


class _ConfinedYoutubeDL(yt_dlp.YoutubeDL):
    """A ``YoutubeDL`` that refuses to emit any output path outside the allowed roots.

    This is the single authoritative enforcement of MeTube's download-directory
    containment invariant. yt-dlp expands output templates at download time using
    metadata that is fully attacker-controlled (``%(title)s``, ``%(uploader)s``,
    ``%(section_title)s`` from chapter titles, …) and, on POSIX hosts, does *not*
    neutralise a ``..`` path component — so any template segment resolving to
    ``..`` next to a literal separator (or an absolute template) can traverse out
    of the download directory. Every output path — main file, split-chapter files,
    thumbnails, subtitles, infojson — is produced by ``prepare_filename``, so
    validating its result here covers them all, regardless of which template or
    metadata field carries the traversal. Checking the resolved path (rather than
    the template string) is what makes this robust: the ``..`` only exists after
    expansion, so no ingress string check can see it.

    ``state_dir`` is refused even where it lies inside an allowed root (see
    ``_is_state_path``): a file a download writes there would be read back as
    MeTube's own state on the next start.
    """

    def __init__(self, params=None, *, allowed_roots=(), state_dir=None, **kwargs):
        self._allowed_roots = [os.path.realpath(r) for r in allowed_roots if r]
        self._state_dir = os.path.realpath(state_dir) if state_dir else None
        self._reused_file = None
        super().__init__(params=params, **kwargs)

    def prepare_filename(self, *args, **kwargs):
        filename = super().prepare_filename(*args, **kwargs)
        # Titles long enough to exceed the filesystem's filename limit are
        # common on some sites, and the download fails outright when they do.
        # Every output path comes through here, so trimming once keeps the
        # main file, its chapter files, thumbnails and subtitles consistent.
        if filename and filename != '-':
            filename = _trim_to_name_max(filename)
        if filename and filename != '-' and self._allowed_roots:
            resolved = os.path.realpath(filename)
            if not any(_is_within_directory(root, resolved) for root in self._allowed_roots):
                raise yt_dlp.utils.DownloadError(
                    f'Refusing to write outside the download directory: {filename}'
                )
            if _is_state_path(self._state_dir, self._allowed_roots, resolved):
                raise yt_dlp.utils.DownloadError(
                    f"Refusing to write into MeTube's state directory: {filename}"
                )
        return filename

    # yt-dlp takes a finished file with the name it is about to download as its
    # own source, and deletes that source once it has converted it. Downloading
    # a video's audio could so delete the video, saved earlier by a download of
    # its own. Such a file is kept. One in a separate TEMP_DIR is a leftover of
    # this download, and still goes.
    def post_process(self, filename, info, files_to_move=None):
        in_place = os.path.dirname(os.path.abspath(filename)) == info.get('__finaldir')
        self._reused_file = filename if in_place and not info.get('__real_download') else None
        return super().post_process(filename, info, files_to_move)

    def run_pp(self, pp, infodict):
        if type(pp) is MoveFilesAfterDownloadPP:
            pp = AtomicMovePP(self, pp._downloaded)
        return super().run_pp(pp, infodict)

    def _delete_downloaded_files(self, *files_to_delete, **kwargs):
        super()._delete_downloaded_files(
            *(f for f in files_to_delete if f != self._reused_file), **kwargs)
