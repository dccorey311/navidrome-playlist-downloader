"""One download, and the process it runs in."""

import os
import shutil
import uuid
import yt_dlp
import time
import asyncio
import multiprocessing
import logging
import signal
import stat
import sys
from typing import Any, Optional

import yt_dlp.networking.impersonate
from yt_dlp.postprocessor.common import PostProcessor
from dl_formats import get_format, get_opts
from music_metadata import MusicMetadataPreProcessor
from feeds import _pot_provider_urls, unexpected_ytdl_error
from naming import OUTPUT_TEMPLATE, AlreadyDownloaded, NameClaims, SongNamePreProcessor, clip_label
from song_check import HeldBack, SongCheckPP, SongGatePP, SquareCoverPP
from url_guard import install_socket_guard
import ffmpeg_guard  # noqa: F401 -- importing it puts ffmpeg's connections behind the guard
from confined_ydl import _ConfinedYoutubeDL
from ydl_loggers import _DownloadYtdlLogger

log = logging.getLogger('ytdl')


# Python 3.14 switches the default multiprocessing start method on Linux
# (this app's only supported deployment target, per the Dockerfile) from fork
# to forkserver. Download._download relies on inheriting process state the
# way fork provides, so pin it back on Linux specifically.
#
# This must NOT be widened to "prefer fork wherever available": on macOS the
# platform default has long been spawn (never fork) precisely because forking
# a multi-threaded parent is hazardous — inherited locks held by threads that
# vanish in the child can deadlock it silently before it does any work. This
# app creates background threads (executors, notifier callbacks) well before
# any download starts, so forcing fork there reproduces exactly that hazard.
_MP_CTX = (
    multiprocessing.get_context("fork")
    if sys.platform.startswith("linux") and "fork" in multiprocessing.get_all_start_methods()
    else multiprocessing.get_context()
)


def _release_inherited_sockets():
    """Let go of the server's sockets in a process forked from it.

    A fork holds a copy of every open connection for as long as its download
    runs. While a copy exists, closing an idle connection never reaches the
    browser, which then sends its next request into it and waits forever. The
    numbers are pointed at /dev/null instead of closed, so that a leftover
    socket object can't close a file opened later under the same number.
    """
    null = os.open(os.devnull, os.O_RDWR)
    try:
        for name in os.listdir('/proc/self/fd'):
            fd = int(name)
            try:
                if fd > 2 and stat.S_ISSOCK(os.fstat(fd).st_mode):
                    os.dup2(null, fd, inheritable=False)
            except OSError:
                pass  # the descriptor of the listing itself, already gone
    finally:
        os.close(null)


if sys.platform.startswith('linux'):
    # At the fork itself: multiprocessing opens connections of its own right after it.
    os.register_at_fork(after_in_child=_release_inherited_sockets)


class _StatusPipe:
    """Brings what a download's process reports to the server.

    One for each run, so nothing is shared that could die and take the later
    downloads with it, and it ends when the process does, however that happens.
    """

    def __init__(self):
        # duplex=True would make sockets, which a fork lets go of.
        self._reader, self._writer = _MP_CTX.Pipe(duplex=False)
        # yt-dlp can report from several threads.
        self._lock = _MP_CTX.Lock()

    def put(self, status):
        with self._lock:
            self._writer.send(status)

    def process_started(self):
        """Close the server's own writing end: while it is open, the pipe has no end."""
        self._writer.close()

    def get(self):
        """The next report, or None once the process is gone. Raises TimeoutError
        when none came for _STALL_SECONDS."""
        try:
            if self._reader.poll(_STALL_SECONDS):
                return self._reader.recv()
        except (EOFError, OSError):  # OSError: it was killed while it wrote
            return None
        raise TimeoutError


def _exit_reason(exitcode: Optional[int]) -> str:
    """Why a process ended, in the words of its exit code: -9 is SIGKILL."""
    if exitcode is not None and exitcode < 0:
        try:
            return signal.Signals(-exitcode).name
        except ValueError:
            return f'signal {-exitcode}'
    return f'exit code {exitcode}'


# Grace period between SIGINT (lets yt-dlp/ffmpeg finalize the partial file,
# e.g. when cancelling a livestream) and SIGKILL escalation.
_CANCEL_GRACE_SECONDS = 15

# How often yt-dlp retries a failed transfer. Used as a library it doesn't
# retry at all unless told to: the CLI's default of 10 comes from its option
# parser, not from YoutubeDL. With no retries, a dropped connection fails the
# download, and in HLS/DASH the fragment is skipped and the file still
# finishes with a gap.
_DOWNLOAD_RETRIES = 10
# yt-dlp also retries back to back unless told to wait, so a connection that
# takes a few seconds to come back would use all 10 up at once. Exponential
# waits capped at a minute, the CLI's `--retry-sleep http:exp=1:60`, spread
# them over about five minutes. Only the 'http' retries wait: they cover 5xx
# and network errors, including inside a fragment. The 'fragment' retries also
# cover 4xx, so a wait there would hold every missing fragment for five minutes
# before yt-dlp skips it.
_RETRY_SLEEP_MAX_SECONDS = 60

# A process that reports nothing for this long hangs, and is killed: it would
# keep its slot for ever, and a few of those stop the queue for everybody.
# The longest silences of a healthy one are the retries above, up to about
# fifteen minutes with a timeout before each wait, and converting a long file.
_STALL_SECONDS = 1800


def _retry_sleep(n: int) -> float:
    """Seconds to wait before retry n+1 (yt-dlp passes n = attempt - 1)."""
    return min(2.0 ** n, _RETRY_SLEEP_MAX_SECONDS)


class _AlbumArtistPostProcessor(PostProcessor):
    """Fill missing album-artist metadata from yt-dlp's album-level signals."""

    _TOPIC_SUFFIX = ' - Topic'

    @staticmethod
    def _has_value(value: Any) -> bool:
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple)):
            return any(_AlbumArtistPostProcessor._has_value(item) for item in value)
        return value is not None

    @staticmethod
    def _main_artist(info) -> Optional[str]:
        artists = info.get('artists')
        candidates = artists if isinstance(artists, list) else [info.get('artist')]
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            # YouTube Music uses a spaced middle dot between credited artists.
            # The first credit is the primary artist for normal albums.
            return candidate.split(' · ', 1)[0].strip()
        return None

    @classmethod
    def _topic_artist(cls, info) -> Optional[str]:
        for field in ('channel', 'uploader'):
            value = info.get(field)
            if not isinstance(value, str) or not value.endswith(cls._TOPIC_SUFFIX):
                continue
            if artist := value[:-len(cls._TOPIC_SUFFIX)].strip():
                return artist
        return None

    def run(self, info):
        if not self._has_value(info.get('album')):
            return [], info
        if self._has_value(info.get('album_artist')) or self._has_value(info.get('album_artists')):
            return [], info

        if artist := self._topic_artist(info) or self._main_artist(info):
            info['album_artist'] = artist
        return [], info

# yt-dlp options this app sets itself. They are dropped from YTDL_OPTIONS.
_FIXED_YTDL_KEYS = frozenset((
    'format', 'outtmpl', 'paths', 'download_ranges', 'skip_download', 'writethumbnail', 'final_ext',
))

# Holds one folder per running download, inside TEMP_DIR.
WORKING_DIR_NAME = '.downloading'


class Download:
    def __init__(self, download_dir, temp_dir, quality, format, ytdl_opts, info, allow_private=False, state_dir=None, claims_dir=None):
        self._init_state(info)
        self.download_dir = download_dir
        self.temp_dir = temp_dir
        self.state_dir = state_dir
        self.allow_private = allow_private
        # Names this download's claims on file names, and its own working folder.
        self.token = uuid.uuid4().hex
        self.claims = NameClaims(claims_dir, self.token) if claims_dir else None
        self.format = get_format(
            getattr(info, 'download_type', 'video'),
            getattr(info, 'codec', 'auto'),
            format,
            quality,
        )
        # Not for YTDL_OPTIONS to decide: what is downloaded, and what is written into it.
        ytdl_opts = {k: v for k, v in ytdl_opts.items() if k not in _FIXED_YTDL_KEYS}
        self.ytdl_opts = get_opts(
            getattr(info, 'download_type', 'video'),
            getattr(info, 'codec', 'auto'),
            format,
            quality,
            ytdl_opts,
            subtitle_language=getattr(info, 'subtitle_language', 'en'),
            subtitle_mode=getattr(info, 'subtitle_mode', 'prefer_manual'),
            audio_tags=getattr(info, 'audio_tags', 'with_cover'),
        )
        if "impersonate" in self.ytdl_opts:
            self.ytdl_opts["impersonate"] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(self.ytdl_opts["impersonate"])

    def _init_state(self, info):
        self.info = info
        self.download_dir = self.temp_dir = None
        self.claims = None
        self.token = None
        self.allow_private = False
        self.format = None
        self.ytdl_opts = {}
        self.canceled = False
        self.tmpfilename = None
        self.status_queue = None
        self.proc = None
        self.stalled = False
        self.loop = None
        self.notifier = None
        self._executor = None

    @classmethod
    def record(cls, info):
        """A download that is not going to run: a completed or failed row.

        Skips the yt-dlp format mapping, which only a run needs. Building it
        for every completed record at startup meant a single record whose
        format the catalog no longer offers raised there and took the whole
        server down. A retry goes back through add(), which validates afresh.
        """
        download = cls.__new__(cls)
        download._init_state(info)
        return download

    # Minimum interval between forwarded 'downloading' progress ticks. yt-dlp
    # emits these many times per second; without throttling, each active
    # download broadcasts hundreds of socket.io events/sec to every client.
    _PROGRESS_THROTTLE_SECONDS = 0.5

    def _make_progress_hook(self):
        last_forward = 0.0

        def put_status(st):
            nonlocal last_forward
            if st.get('status') == 'downloading':
                now = time.monotonic()
                if now - last_forward < self._PROGRESS_THROTTLE_SECONDS:
                    return
                last_forward = now
            self.status_queue.put({k: v for k, v in st.items() if k in (
                'tmpfilename',
                'filename',
                'status',
                'msg',
                'total_bytes',
                'total_bytes_estimate',
                'downloaded_bytes',
                'speed',
                'eta',
            )})

        return put_status

    def _make_postprocessor_hook(self):
        # yt-dlp reports the download 'finished' as soon as the media bytes
        # have landed, but the ffmpeg work that follows -- merging,
        # re-encoding, chapter splitting, sponsor removal -- routinely takes
        # longer than the download itself and said nothing until now, leaving
        # the row on a full, frozen progress bar for minutes. Report the phase
        # so the UI can run its indeterminate bar instead.
        #
        # Latched off once MoveFiles reports finished: that branch emits the
        # terminal 'finished', and _post_download_cleanup turns any other
        # final status into an error, so nothing may overwrite it. yt-dlp does
        # run an 'after_move' stage after MoveFiles, but every postprocessor
        # MeTube configures is 'after_filter' or 'post_process', both of which
        # precede it. Each postprocessor emits exactly one started/finished
        # pair, so this needs no throttling.
        postprocessing_done = False

        def put_status_postprocessor(d):
            nonlocal postprocessing_done
            if d['postprocessor'] == 'MoveFiles' and d['status'] == 'finished':
                postprocessing_done = True
                filepath = d['info_dict']['filepath']
                if '__finaldir' in d['info_dict']:
                    finaldir = d['info_dict']['__finaldir']
                    filename = os.path.join(finaldir, os.path.basename(filepath))
                else:
                    filename = filepath
                finished = {'status': 'finished', 'filename': filename}
                if d['info_dict'].get('duration') is not None:
                    finished['duration'] = d['info_dict']['duration']
                self.status_queue.put(finished)

            elif d.get('status') == 'started' and not postprocessing_done:
                self.status_queue.put({'status': 'postprocessing'})

        return put_status_postprocessor

    def _make_youtube_dl(self, params):
        ydl = _ConfinedYoutubeDL(
            params=params,
            allowed_roots=(self.download_dir, self.temp_dir),
            state_dir=self.state_dir,
        )
        if getattr(self.info, 'download_type', '') == 'audio':
            ydl.add_post_processor(_AlbumArtistPostProcessor(ydl), when='pre_process')
            ydl.add_post_processor(
                MusicMetadataPreProcessor(
                    ydl,
                    source_entry=getattr(self.info, 'entry', None),
                ),
                when='pre_process',
            )
            check = SongCheckPP(ydl, clip=(self.info.clip_start, self.info.clip_end))
            ydl.add_post_processor(SongGatePP(ydl, wanted=self.info.wanted), when='pre_process')
            # After the pictures were made JPEG, and after all else was written.
            ydl.add_post_processor(SquareCoverPP(ydl), when='before_dl')
            ydl.add_post_processor(check, when='post_process')
            # Last of these: it picks the file name, and the ones above look
            # at which fields the site itself supplied.
            ydl.add_post_processor(
                SongNamePreProcessor(
                    ydl, directory=self.download_dir, claims=self.claims,
                    clip=clip_label(self.info.clip_start, self.info.clip_end),
                    problem=check.problem,
                    # Waiting for another download can take long, but is no stall.
                    waiting=lambda: self.status_queue.put({'status': 'postprocessing'})),
                when='pre_process',
            )
        return ydl

    def _working_dir(self):
        """A hidden folder of its own for this download's unfinished files.

        Two videos can share a file name, and yt-dlp resumes or reuses whatever
        it finds under the name it is about to write. Kept apart, one song can
        never continue another's partial file, and the download folder only
        ever receives finished songs.
        """
        return os.path.join(self.temp_dir, WORKING_DIR_NAME, self.token)

    def _remove_working_dir(self):
        if self.temp_dir and self.token:
            shutil.rmtree(self._working_dir(), ignore_errors=True)
            try:
                os.rmdir(os.path.dirname(self._working_dir()))
            except OSError:
                pass  # another download is using it, or it was never made

    def _download(self):
        # Run in our own process group so cancel() can SIGKILL the whole
        # group (yt-dlp + any ffmpeg children it spawned for merge/postproc),
        # instead of orphaning ffmpeg when only the yt-dlp process is killed.
        if hasattr(os, 'setpgrp'):
            try:
                os.setpgrp()
            except OSError:
                pass
        # A forked child inherits the parent's signal handlers, and the aiohttp
        # event loop has replaced SIGINT's with asyncio's no-op (plus a wakeup
        # fd pointing at the parent's loop). Left in place, the SIGINT cancel()
        # sends is swallowed and every cancel waits out the grace period for
        # SIGKILL. Restore the default so yt-dlp gets its KeyboardInterrupt.
        try:
            signal.set_wakeup_fd(-1)
            signal.signal(signal.SIGINT, signal.default_int_handler)
        except ValueError:
            pass  # not the main thread; nothing was inherited to undo
        # Re-validate every outbound connection at fetch time. validate_url only
        # saw the submitted URL string; this catches redirects, DNS rebinding and
        # attacker-controlled media URLs pulled from a remote manifest, none of
        # which it can see. The configured proxy and the PO token provider are
        # passed so that each stays reachable at its own host:port without opening
        # up anything else. Skipped when ALLOW_PRIVATE_ADDRESSES trusts the
        # environment.
        install_socket_guard(
            self.allow_private,
            proxy_urls=(self.ytdl_opts.get('proxy'),),
            service_urls=_pot_provider_urls(self.ytdl_opts),
        )
        log.info(f"Starting download for: {self.info.title} ({self.info.url})")
        # Bound outside the try so the except branch can read what was captured
        # before the error was raised.
        ytdl_logger = _DownloadYtdlLogger()
        try:
            debug_logging = logging.getLogger().isEnabledFor(logging.DEBUG)
            put_status = self._make_progress_hook()
            put_status_postprocessor = self._make_postprocessor_hook()

            ytdl_params = {
                'quiet': not debug_logging,
                'verbose': debug_logging,
                'no_color': True,
                'format': self.format,
                'socket_timeout': 30,
                'ignore_no_formats_error': True,
                # Before **self.ytdl_opts, so user values replace these.
                'retries': _DOWNLOAD_RETRIES,
                'fragment_retries': _DOWNLOAD_RETRIES,
                'retry_sleep_functions': {'http': _retry_sleep},
                **self.ytdl_opts,
                # After **self.ytdl_opts: where files go and what they are
                # called is fixed, whatever YTDL_OPTIONS says.
                'paths': {'home': self.download_dir, 'temp': self._working_dir()},
                'outtmpl': {'default': OUTPUT_TEMPLATE},
                # A missing piece fails the download instead of leaving a hole.
                'skip_unavailable_fragments': False,
                # Without it a part of a song starts up to ten seconds early.
                'force_keyframes_at_cuts': True,
            }
            # Set after the ytdl_opts merge: the status reporting and failure
            # messages depend on these, so user options must not replace them.
            ytdl_params['progress_hooks'] = [put_status]
            ytdl_params['postprocessor_hooks'] = [put_status_postprocessor]
            ytdl_params['logger'] = ytdl_logger

            if self.info.clip_start is not None or self.info.clip_end is not None:
                ytdl_params['download_ranges'] = yt_dlp.utils.download_range_func(
                    None, [(self.info.clip_start or 0.0, self.info.clip_end or float('inf'))])

            ret = self._make_youtube_dl(ytdl_params).download([self.info.url])
            if ret == 0:
                self.status_queue.put({'status': 'finished'})
            else:
                msg = '\n'.join(ytdl_logger.warnings) or f'yt-dlp failed with exit code {ret}'
                self.status_queue.put({'status': 'error', 'msg': msg})
            log.info(f"Finished download for: {self.info.title}")
        except AlreadyDownloaded as exc:
            log.info(f"{self.info.title} is already in the download folder: {exc.path}")
            self.status_queue.put({'status': 'finished', 'filename': exc.path})
        except HeldBack as exc:
            log.warning(f"{exc} ({self.info.title})")
            self.status_queue.put({'status': 'error', 'msg': str(exc)})
        except yt_dlp.utils.YoutubeDLError as exc:
            log.error(f"Download error for {self.info.title}: {str(exc)}")
            self.status_queue.put({'status': 'error', 'msg': ytdl_logger.failure_message(str(exc))})
        except Exception as exc:
            log.exception(f"yt-dlp crashed downloading {self.info.title}")
            self.status_queue.put({'status': 'error', 'msg': unexpected_ytdl_error(exc)})
        except KeyboardInterrupt:
            # cancel()'s SIGINT: the download is being removed, so there is no
            # status to report; just exit without a traceback.
            log.info(f"Download interrupted: {self.info.title}")

    async def start(self, notifier, executor=None):
        """Run the download, and once more if its process dies or hangs without a word.

        yt-dlp's own failures arrive as an 'error' status with a message. A
        process that is killed or crashes sends nothing, which says nothing
        about the song: the second try usually works.
        """
        for last_try in (False, True):
            await self._run_process(notifier, executor)
            if self.canceled or self.info.status in ('finished', 'error'):
                return
            if self.stalled:
                reason = f'The download made no progress for {_STALL_SECONDS // 60} minutes'
            else:
                reason = f'The download process stopped unexpectedly ({_exit_reason(self.proc.exitcode)})'
            log.error(f"{reason} while '{self.info.status}': {self.info.title}")
            if last_try:
                self.info.msg = f'{reason}, twice. Try again, and see the server log if it keeps happening.'
                return
            # What the dead process left behind would block or corrupt the next.
            self.proc.close()
            self.proc = self.status_queue = None
            self.loop = self.notifier = self.status_task = self._executor = None
            self.info.percent = self.info.speed = self.info.eta = None
            self._remove_working_dir()
            if self.claims is not None:
                self.claims.release_all()

    async def _run_process(self, notifier, executor):
        log.info(f"Preparing download for: {self.info.title}")
        self.stalled = False
        self.status_queue = _StatusPipe()
        self.proc = _MP_CTX.Process(target=self._download)
        self.proc.start()
        self.status_queue.process_started()
        self.loop = asyncio.get_running_loop()
        self.notifier = notifier
        self._executor = executor
        self.info.status = 'preparing'
        await self.notifier.updated(self.info)
        self.status_task = asyncio.create_task(self.update_status())
        await self.loop.run_in_executor(self._executor, self.proc.join)
        # Wait until all status updates (including MoveFiles with correct
        # file size) are processed before _post_download_cleanup runs.
        await self.status_task

    def _signal_group(self, sig):
        """Send *sig* to the download's process group, falling back to the
        process itself. Returns True if a signal was delivered.

        Only signal the whole group when the child actually became its own
        group leader via os.setpgrp() in _download() — that sets its pgid
        equal to its own pid. If it hasn't run setpgrp() yet, or setpgrp()
        failed, its pgid is still the SERVER's group and killpg would signal
        the entire MeTube process (PID 1 in Docker). Fall back to signalling
        just the child process by pid in that case.
        """
        try:
            pgid = os.getpgid(self.proc.pid)
            if pgid == self.proc.pid:
                os.killpg(pgid, sig)
                return True
        except (OSError, AttributeError):
            pass
        try:
            if sig == signal.SIGINT:
                os.kill(self.proc.pid, sig)
            else:
                self.proc.kill()
            return True
        except Exception as e:
            log.error(f"Error signalling process for {self.info.title}: {e}")
            return False

    def _kill_if_alive(self):
        if self.running():
            log.info(f"Escalating cancel to SIGKILL for: {self.info.title}")
            self._signal_group(signal.SIGKILL)

    def cancel(self):
        log.info(f"Cancelling download: {self.info.title}")
        if self.running():
            # SIGINT first so yt-dlp/ffmpeg can finalize the partial file
            # (livestream recordings stay playable); SIGKILL after a grace
            # period if the process ignores it.
            interrupted = self._signal_group(signal.SIGINT)
            if interrupted and self.loop is not None:
                self.loop.call_later(_CANCEL_GRACE_SECONDS, self._kill_if_alive)
            else:
                self._kill_if_alive()
        self.canceled = True

    def close(self):
        log.info(f"Closing download process for: {self.info.title}")
        try:
            if self.started():
                if self.running():
                    # Killed a moment ago. Its file name and working folder can
                    # only be given up once it is really gone.
                    self.proc.join(2)
                self.proc.close()
        except ValueError:
            # Process.close() refuses a process that is still running, which
            # only happens when start() failed part-way through. Leave it to
            # be reaped rather than abort the cleanup that records the error.
            log.warning(f"Download process for {self.info.title} was still running at close")
        finally:
            self.status_queue = None
            if not self.running():
                self._remove_working_dir()
                if self.claims is not None:
                    self.claims.release_all()

    def running(self):
        try:
            return self.proc is not None and self.proc.is_alive()
        except ValueError:
            return False

    def started(self):
        return self.proc is not None

    async def update_status(self):
        while True:
            try:
                status = await self.loop.run_in_executor(self._executor, self.status_queue.get)
            except RuntimeError:
                # The download executor was shut down (server shutting down);
                # stop polling instead of raising a noisy background-task error.
                log.info(f"Status polling stopped (executor shut down) for: {self.info.title}")
                return
            except TimeoutError:
                if not self.running():
                    return  # gone, though something still holds its pipe open
                log.error(f"No progress for {_STALL_SECONDS} seconds, killing the process of: {self.info.title}")
                self.stalled = True
                self._signal_group(signal.SIGKILL)
                continue  # what it still said, then the end
            if status is None:
                log.info(f"Status update finished for: {self.info.title}")
                return
            if self.canceled:
                log.info(f"Download {self.info.title} is canceled; stopping status updates.")
                return
            self.tmpfilename = status.get('tmpfilename')
            if 'duration' in status:
                # Entries from a flat playlist or channel extraction often carry
                # no duration; the full info_dict yt-dlp downloaded from does.
                self.info.set_duration(status['duration'])
            if 'filename' in status:
                fileName = status.get('filename')
                rel_name = os.path.relpath(fileName, self.download_dir)
                self.info.filename = rel_name
                # Stat only on a terminal status. yt-dlp documents 'filename' as
                # always present in a progress hook, but until the download
                # finishes the bytes are in tmpfilename and 'filename' is a
                # destination that does not exist yet -- so this was two
                # blocking syscalls on the event loop, twice a second per
                # active download, to arrive at None. A stat that takes seconds
                # on a contended filesystem stalls every other request the
                # server is serving. Nothing displays the size before
                # completion: the Downloading table has no size column.
                if status.get('status') == 'finished':
                    self.info.size = os.path.getsize(fileName) if os.path.exists(fileName) else None

            log.debug(f"Update status for {self.info.title}: {status}")

            # yt-dlp's postprocessor metaclass wraps run() once per class in the
            # MRO, so a postprocessor whose subclass overrides run reports
            # started twice (FFmpegCopyStream, among others). Nothing has changed
            # between the two, so drop the repeat rather than re-encode and
            # rebroadcast the same state to every connected client. Compared
            # against the live status, not a flag in the hook, so the phase is
            # still announced when a pre_process postprocessor ran before the
            # download and 'downloading' came in between.
            if status['status'] == 'postprocessing' and self.info.status == 'postprocessing':
                continue

            self.info.status = status['status']
            self.info.msg = status.get('msg')
            if 'downloaded_bytes' in status:
                total = status.get('total_bytes') or status.get('total_bytes_estimate')
                if total:
                    self.info.percent = status['downloaded_bytes'] / total * 100
            self.info.speed = status.get('speed')
            self.info.eta = status.get('eta')
            log.debug(f"Updating status for {self.info.title}: {status}")
            await self.notifier.updated(self.info)
