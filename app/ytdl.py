"""The download queue: what waits, what runs and what is done."""

import os
import shutil
import tempfile
import yt_dlp
import copy
import time
import asyncio
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import logging
import types
from typing import Any, Optional

import yt_dlp.networking.impersonate
import bg_tasks
from download_options import DownloadOptions
from datetime import datetime
from feeds import (
    _entry_id, annotate_feed_entry, closing_ydl, extraction_guard,
    is_channel_extraction, unexpected_ytdl_error,
)
from navidrome.providers.youtube import is_refusal
from held_songs import held_songs
from url_guard import validate_url, download_proxies
import ffmpeg_guard  # noqa: F401 -- importing it puts ffmpeg's connections behind the guard
from urllib.parse import urlsplit
from confined_ydl import _is_state_path, _is_within_directory
from ydl_loggers import _ExtractYtdlLogger
from download_info import DownloadInfo, _compact_persisted_entry, _media_duration
from download_process import Download, WORKING_DIR_NAME
from persistent_queue import PersistentQueue

log = logging.getLogger('ytdl')


# The same when the server stops, for all of them together: Docker allows ten
# seconds for everything.
_STOP_GRACE_SECONDS = 3

_LIVE_CHECK_INTERVAL = 60
_LIVE_MAX_CHECK_INTERVAL = 3600
# Consecutive probe failures (network blips, rate limits, transient extractor
# errors) tolerated before a scheduled live download is abandoned as errored.
_LIVE_PROBE_MAX_FAILURES = 5

# How long the other songs wait for a retry once YouTube has refused one.
_REFUSED_PAUSE_SECONDS = 600
_HELD_SONGS_SECONDS = 20
_NOT_TRIED_MSG = (
    "YouTube is refusing downloads right now, so this song wasn't tried. "
    "Nothing is wrong with it: retry in an hour or so.")


class DownloadQueueNotifier:
    async def added(self, dl):
        raise NotImplementedError

    async def updated(self, dl):
        raise NotImplementedError

    async def completed(self, dl):
        raise NotImplementedError

    async def canceled(self, id):
        raise NotImplementedError

    async def cleared(self, id):
        raise NotImplementedError


def _short_title_for_failed_url(url: str) -> str:
    """A concise display title for a URL that failed before yt-dlp could extract a
    real title (unsupported URL, SSRF-rejected, extraction error). The full URL
    remains available in DownloadInfo.url and the error-detail panel."""
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        hostname = None
    return hostname or url

class DownloadQueue:
    def __init__(self, config, notifier):
        self.config = config
        self.notifier = notifier
        self.queue = PersistentQueue("queue", self.config.STATE_DIR + '/queue')
        self.done = PersistentQueue("completed", self.config.STATE_DIR + '/completed')
        self.pending = PersistentQueue("pending", self.config.STATE_DIR + '/pending')
        self.semaphore = asyncio.Semaphore(self.config.MAX_CONCURRENT_DOWNLOADS)
        # Each active download parks two threads for its whole duration
        # (proc.join + status_queue.get). A dedicated pool keeps those from
        # starving the default executor, which extract_info/live-probes also use.
        self._download_executor = ThreadPoolExecutor(
            max_workers=2 * self.config.MAX_CONCURRENT_DOWNLOADS + 2,
            thread_name_prefix="dl",
        )
        self.done.load()
        self._held_noted = set()  # (file in .held, when): what was looked at
        # File names claimed by running downloads; empty at every start.
        self._claims_dir = tempfile.mkdtemp(prefix='playlist-downloader-names-')
        shutil.rmtree(os.path.join(self.config.TEMP_DIR, WORKING_DIR_NAME), ignore_errors=True)
        self._add_generation = 0
        # URLs canceled while a top-level add was in flight, so a playlist
        # still being expanded skips them. Kept until the last in-flight add
        # finishes, not cleared when the next one starts: adds overlap (two
        # browser tabs, a batch import, a retry), and clearing it there let
        # a playlist re-queue an item the user had just canceled.
        self._canceled_urls = set()
        self._adds_in_flight = 0
        # Held from looking whether a song is queued until it is: two people
        # asking for the same one at once started it twice.
        self._adding = asyncio.Lock()
        self._scheduled_probe_at: dict[str, float] = {}
        self._scheduled_probe_failures: dict[str, int] = {}
        self._live_monitor_task: Optional[asyncio.Task] = None
        self._live_monitor_wakeup = asyncio.Event()
        # Until then (time.monotonic) nothing is downloaded: YouTube has just refused.
        self._refused_until = 0.0

    def cancel_add(self):
        self._add_generation += 1
        log.info('Playlist add operation canceled by user')

    async def __import_queue(self):
        await self.__import_all(self.queue, True)

    async def __import_pending(self):
        await self.__import_all(self.pending, False)

    async def __import_all(self, queue, auto_start):
        saved = queue.saved_items()
        # All of them before the first write, which replaces the file they are in.
        # Being stopped halfway through lost the ones that were not added yet.
        for key, info in saved:
            queue.dict.setdefault(key, Download.record(info))
        for key, info in saved:
            if queue.exists(key):  # else canceled meanwhile
                await self.__import_saved(info, auto_start)

    async def __import_saved(self, info, auto_start):
        # Saved by an earlier version, it can carry any options. Whether it was
        # queued or pending is not one of them: auto_start says that.
        self._fixed_options_of(info).apply_to(info)
        # A saved download can stop being addable across a restart. Dropping it
        # would lose it without a trace, so keep it as a failed entry the user
        # can see and retry. It is on disk already, so a full one must not stop it.
        error = await self.__add_download(info, auto_start, must_save=False)
        if error is not None:
            log.warning(f'could not restore download {info.url}: {error["msg"]}')
            info.status = 'error'
            info.msg = error['msg']
            await self.done.put(Download.record(info))
            await (self.queue if auto_start else self.pending).delete(info.url)
            await self.notifier.completed(info)

    async def initialize(self):
        log.info("Initializing DownloadQueue")
        self._start_live_monitor()
        bg_tasks.create_task(self.__import_queue(), name="import_queue")
        bg_tasks.create_task(self.__import_pending(), name="import_pending")
        bg_tasks.create_task(self._watch_held_songs(), name="held_songs")

    async def _watch_held_songs(self):
        while True:
            try:
                await self.note_held_songs()
            except Exception:
                log.exception("Could not look for songs that were held back")
            await asyncio.sleep(_HELD_SONGS_SECONDS)

    async def note_held_songs(self):
        """Turn finished downloads that beets' script held back into failed ones, with its reason."""
        songs = await asyncio.get_running_loop().run_in_executor(None, held_songs, self.config.DOWNLOAD_DIR)
        for song in songs:
            if (song.kept_as, song.time) in self._held_noted:
                continue
            self._held_noted.add((song.kept_as, song.time))
            of_name = [d for _, d in self.done.items()
                       if d.info.status == 'finished' and d.info.filename == song.file
                       and d.info.timestamp < song.time * 1e9]
            if not of_name or any(d.info.held_as == song.kept_as for _, d in self.done.items()):
                continue
            download = max(of_name, key=lambda d: d.info.timestamp)
            info = download.info
            info.status, info.msg, info.held_as = 'error', f'Held back: {song.reason}', song.kept_as
            info.filename = info.size = None
            await self.done.put(download, must_save=False)
            await self.notifier.completed(info)

    def _start_live_monitor(self) -> None:
        if self._live_monitor_task is not None and not self._live_monitor_task.done():
            return
        # bg_tasks.create_task already logs unexpected task failures with the name.
        self._live_monitor_task = bg_tasks.create_task(self._live_monitor_loop(), name="live_monitor")

    def _register_scheduled(self, download: Download) -> None:
        self._scheduled_probe_at[download.info.url] = 0
        self._scheduled_probe_failures.pop(download.info.url, None)
        self._start_live_monitor()
        self._wake_live_monitor()

    def _unregister_scheduled(self, url: str) -> None:
        self._scheduled_probe_at.pop(url, None)
        self._scheduled_probe_failures.pop(url, None)

    def _wake_live_monitor(self) -> None:
        try:
            self._live_monitor_wakeup.set()
        except RuntimeError:
            pass

    def _probe_interval_seconds(self, release_timestamp: Any) -> float:
        if release_timestamp is not None:
            try:
                diff = float(release_timestamp) - time.time()
                if diff > 0:
                    return max(_LIVE_CHECK_INTERVAL, min(diff, _LIVE_MAX_CHECK_INTERVAL))
            except (TypeError, ValueError):
                pass
        return float(_LIVE_CHECK_INTERVAL)

    def _seconds_until_next_probe(self) -> Optional[float]:
        """Time until the earliest scheduled probe, or None when nothing is scheduled."""
        if not self._scheduled_probe_at:
            return None
        return max(0.0, min(self._scheduled_probe_at.values()) - time.time())

    async def _live_monitor_loop(self) -> None:
        while True:
            timeout = self._seconds_until_next_probe()
            try:
                await asyncio.wait_for(self._live_monitor_wakeup.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            self._live_monitor_wakeup.clear()
            now = time.time()
            due: list[Download] = []
            for url, probe_at in list(self._scheduled_probe_at.items()):
                if now < probe_at:
                    continue
                if not self.queue.exists(url):
                    self._unregister_scheduled(url)
                    continue
                download = self.queue.get(url)
                if download.info.status != 'scheduled' or download.canceled:
                    self._unregister_scheduled(url)
                    continue
                due.append(download)
            for download in due:
                try:
                    await self._probe_scheduled_download(download)
                except Exception as exc:
                    # Defensive: _probe_scheduled_download handles its own errors,
                    # but never let an unexpected failure leave probe_at in the past
                    # (which would spin this loop) or kill the monitor task.
                    log.exception("Scheduled live probe crashed for %s: %s", download.info.url, exc)
                    if download.info.url in self._scheduled_probe_at:
                        self._scheduled_probe_at[download.info.url] = time.time() + _LIVE_CHECK_INTERVAL

    async def _probe_scheduled_download(self, download: Download) -> None:
        url = download.info.url
        info = download.info
        if info.status != 'scheduled' or download.canceled:
            self._unregister_scheduled(url)
            return

        try:
            entry = await asyncio.get_running_loop().run_in_executor(
                None,
                partial(self.__extract_info, url),
            )
        except Exception as exc:
            # Treat all probe failures (transient network blips, rate limits,
            # extractor errors) as recoverable up to a point: retry on the next
            # interval and only give up after repeated consecutive failures so a
            # momentary glitch doesn't abandon a stream the user is waiting for.
            fails = self._scheduled_probe_failures.get(url, 0) + 1
            self._scheduled_probe_failures[url] = fails
            if fails >= _LIVE_PROBE_MAX_FAILURES:
                log.warning(
                    "Giving up on scheduled live probe for %s after %d consecutive failures: %s",
                    info.title, fails, exc,
                )
                info.status = 'error'
                info.msg = str(exc)
                if not info.error:
                    info.error = str(exc)
                self._unregister_scheduled(url)
                await self.queue.delete(url)
                await self.done.put(download)
                await self.notifier.completed(info)
            else:
                log.warning(
                    "Scheduled live probe failed for %s (attempt %d/%d), will retry: %s",
                    info.title, fails, _LIVE_PROBE_MAX_FAILURES, exc,
                )
                self._scheduled_probe_at[url] = time.time() + _LIVE_CHECK_INTERVAL
            return

        # Successful probe resets the transient-failure streak.
        self._scheduled_probe_failures.pop(url, None)

        release_ts = entry.get('release_timestamp')
        live_status = entry.get('live_status')
        if release_ts is not None:
            info.live_release_timestamp = release_ts
        if live_status is not None:
            info.live_status = live_status

        if live_status == 'is_upcoming':
            self._scheduled_probe_at[url] = time.time() + self._probe_interval_seconds(release_ts)
            await self.notifier.updated(info)
            return

        self._unregister_scheduled(url)
        info.status = 'queued'
        # Clear the "scheduled to start at ..." placeholder now that the stream
        # is live and a real download is about to begin.
        info.error = None
        info.msg = None
        await self.notifier.updated(info)
        bg_tasks.create_task(self.__start_download(download), name="start_download")

    async def _schedule_upcoming_download(self, download: Download, *, must_save=True) -> None:
        download.info.status = 'scheduled'
        await self.queue.put(download, must_save=must_save)
        self._register_scheduled(download)

    def _force_start_scheduled(self, download: Download) -> None:
        self._unregister_scheduled(download.info.url)
        download.info.status = 'queued'
        download.info.error = None
        download.info.msg = None
        bg_tasks.create_task(self.__start_download(download), name="start_download")

    async def __start_download(self, download):
        if download.canceled:
            log.info(f"Download {download.info.title} was canceled, skipping start.")
            return
        async with self.semaphore:
            if download.canceled:
                log.info(f"Download {download.info.title} was canceled, skipping start.")
                return
            if time.monotonic() < self._refused_until:
                download.info.msg = _NOT_TRIED_MSG
                await self._post_download_cleanup(download)
                return
            try:
                await download.start(self.notifier, self._download_executor)
            except Exception as exc:
                # Starting can fail before yt-dlp runs at all: the Manager or
                # the worker process cannot be created (out of memory, a pid
                # limit), or the first notify fails. Without this the row
                # stayed at 'preparing' forever, with no way to retry it.
                log.exception(f"Could not start download {download.info.title}")
                download.info.msg = f'Could not start the download: {exc}'
                # If the worker did come up, nothing is reading its status any
                # more: stop it rather than let it download unseen.
                download._kill_if_alive()
            if download.info.status != 'finished' and is_refusal(download.info.msg or ''):
                # Asking for the other songs as well only makes it last longer.
                self._refused_until = time.monotonic() + _REFUSED_PAUSE_SECONDS
            await self._post_download_cleanup(download)

    async def _post_download_cleanup(self, download):
        if download.info.status != 'finished':
            if download.tmpfilename and os.path.isfile(download.tmpfilename):
                try:
                    os.remove(download.tmpfilename)
                except OSError:
                    pass
            download.info.status = 'error'
            # A progress tick may have set filename to a temp-directory
            # relative path before the error occurred; clear it so the UI
            # doesn't render a broken link (or, worse, so a later trashcan
            # delete doesn't act on a path outside the download directory).
            download.info.filename = None
            download.info.size = None
        download.close()
        # As of now: canceling a song that is already being listed changes nothing.
        canceled = download.canceled
        if self.queue.exists(download.info.url):
            if not canceled:
                # First, so that being stopped in between can't lose the song. Nor may
                # a full disk: the song is done, whether that can be written or not.
                await self.done.put(download, must_save=False)
            await self.queue.delete(download.info.url, must_save=False)
            if canceled:
                bg_tasks.create_task(self.notifier.canceled(download.info.url), name="notify_canceled")
            else:
                bg_tasks.create_task(self.notifier.completed(download.info), name="notify_completed")
                clear_after = self.config.CLEAR_COMPLETED_AFTER
                if clear_after > 0:
                    # bg_tasks.create_task already logs unexpected task failures.
                    bg_tasks.create_task(
                        self.__auto_clear_after_delay(download.info.url, clear_after),
                        name="auto_clear",
                    )

    async def __auto_clear_after_delay(self, url, delay_seconds):
        await asyncio.sleep(delay_seconds)
        if self.done.exists(url):
            log.debug(f'Auto-clearing completed download: {url}')
            await self.clear([url])

    def _build_ytdl_options(self):
        """The operator's YTDL_OPTIONS, including the uploaded cookies file."""
        # A deep copy: YoutubeDL writes its own defaults into nested option
        # dicts in place, which would otherwise change the configuration.
        return copy.deepcopy(self.config.YTDL_OPTIONS)

    def _fixed_options(self) -> DownloadOptions:
        return DownloadOptions.fixed(
            playlist_item_limit=self.config.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT)

    def _fixed_options_of(self, info) -> DownloadOptions:
        """The fixed settings for a stored download, which only keeps its start and end times."""
        start, end = _media_duration(info.clip_start), _media_duration(info.clip_end)
        wanted = tuple(w for w in getattr(info, 'wanted', None) or () if isinstance(w, dict))
        return self._fixed_options().clipped(start, end).replace(wanted=wanted)

    def __extract_info(self, url, logger=None):
        debug_logging = logging.getLogger().isEnabledFor(logging.DEBUG)
        user_opts = self._build_ytdl_options()
        params = {
            **user_opts,
            'quiet': not debug_logging,
            'verbose': debug_logging,
            'no_color': True,
            'extract_flat': True,
            'ignore_no_formats_error': True,
            'noplaylist': True,
            'paths': {"home": self.config.DOWNLOAD_DIR, "temp": self.config.TEMP_DIR},
            # This is a classification pass, not a download. yt-dlp emits the
            # feed-level infojson/description/thumbnail from
            # __process_playlist_result without consulting `download`, so
            # without this a writeinfojson user gets stray files here, in
            # DOWNLOAD_DIR, even for an add that goes on to fail.
            'allow_playlist_files': False,
        }
        if logger is not None:
            params['logger'] = logger
        imp = user_opts.get('impersonate')
        if imp is not None:
            params['impersonate'] = yt_dlp.networking.impersonate.ImpersonateTarget.from_str(imp)
        # Extraction runs in the main process, outside the download subprocess's
        # socket guard, and follows redirects: guard this thread while it runs.
        with extraction_guard(self.config, user_opts), \
                closing_ydl(yt_dlp.YoutubeDL(params=params)) as ydl:
            return ydl.extract_info(url, download=False)

    def __calc_download_path(self, download_type, folder):
        base_directory = self.config.AUDIO_DOWNLOAD_DIR if download_type == 'audio' else self.config.DOWNLOAD_DIR
        if folder:
            # Only downloads from before this app had a single folder carry one.
            dldirectory = os.path.realpath(os.path.join(base_directory, folder))
            real_base_directory = os.path.realpath(base_directory)
            if not _is_within_directory(real_base_directory, dldirectory):
                return None, {'status': 'error', 'msg': f'Folder "{folder}" must resolve inside the base download directory "{real_base_directory}"'}
            if _is_state_path(os.path.realpath(self.config.STATE_DIR), (real_base_directory,), dldirectory):
                return None, {'status': 'error', 'msg': f'Folder "{folder}" is inside the app\'s state directory and cannot be used for downloads'}
        else:
            dldirectory = base_directory
        return dldirectory, None

    def __make_download(self, dl):
        """A download ready to run, or why there can't be one."""
        dldirectory, error_message = self.__calc_download_path(dl.download_type, dl.folder)
        if error_message is not None:
            return None, error_message
        ytdl_options = self._build_ytdl_options()
        playlist_item_limit = getattr(dl, 'playlist_item_limit', 0)
        if playlist_item_limit > 0:
            log.info(f'playlist limit is set. Processing only first {playlist_item_limit} entries')
            ytdl_options['playlistend'] = playlist_item_limit
        download = Download(
            dldirectory, self.config.TEMP_DIR, dl.quality, dl.format, ytdl_options, dl,
            allow_private=self.config.ALLOW_PRIVATE_ADDRESSES, state_dir=self.config.STATE_DIR,
            claims_dir=self._claims_dir)
        return download, None

    async def __add_download(self, dl, auto_start, *, must_save=True):
        download, error_message = self.__make_download(dl)
        if error_message is not None:
            return error_message
        is_upcoming = (
            getattr(dl, 'live_status', None) == 'is_upcoming'
            or getattr(dl, 'status', None) == 'scheduled'
        )
        if auto_start is True:
            if is_upcoming:
                await self._schedule_upcoming_download(download, must_save=must_save)
            else:
                download.info.status = 'queued'
                await self.queue.put(download, must_save=must_save)
                bg_tasks.create_task(self.__start_download(download), name="start_download")
        else:
            await self.pending.put(download, must_save=must_save)
        await self.notifier.added(dl)

    async def __add_entry(self, entry, options: DownloadOptions, already, _add_gen=None, retry_entry=None):
        if not entry:
            return {'status': 'error', 'msg': "Invalid/empty data was given."}

        error = None
        # The start time isn't always known: yt-dlp then reports it as None.
        if entry.get("live_status") == "is_upcoming" and entry.get("release_timestamp") is not None:
            # astimezone() makes this an aware datetime in the server's local
            # zone; a naive datetime's %z renders as an empty string.
            dt_ts = datetime.fromtimestamp(entry.get("release_timestamp")).astimezone().strftime('%Y-%m-%d %H:%M:%S %z')
            error = f"Live stream is scheduled to start at {dt_ts}"
        else:
            if "msg" in entry:
                error = entry["msg"]

        etype = entry.get('_type') or 'video'

        if etype.startswith('url'):
            log.debug('Processing as a url')
            # retry_entry must ride along: extraction can hand back an
            # unprocessed url/url_transparent result, and dropping the retry
            # context here would send the retried item back to the root
            # directory instead of its original playlist folder.
            return await self.add(entry['url'], options, already=already, _add_gen=_add_gen,
                                  retry_entry=retry_entry)
        elif etype == 'playlist' or etype == 'channel':
            if etype == 'playlist' and is_channel_extraction(entry):
                etype = 'channel'
            log.debug(f'Processing as a {etype}')
            if options.clip_start is not None or options.clip_end is not None:
                return {'status': 'error', 'msg': 'Start and end times only work for a single song, not for a playlist or channel.'}
            entries = entry['entries']
            # Convert generator to list if needed (for len() and slicing operations)
            if isinstance(entries, types.GeneratorType):
                entries = list(entries)
            total_entries = len(entries)
            log.info(f'{etype} detected with {total_entries} entries')
            results = []
            playlist_item_limit = options.playlist_item_limit
            if playlist_item_limit > 0:
                log.info(f'Item limit is set. Processing only first {playlist_item_limit} entries')
                entries = entries[:playlist_item_limit]
            for index, etr in enumerate(entries, start=1):
                if _add_gen is not None and self._add_generation != _add_gen:
                    log.info(f'Playlist add canceled after processing {len(already)} entries')
                    return {'status': 'ok', 'msg': f'Canceled - added {len(already)} items before cancel'}
                if etr.get('_type') == 'playlist' and etr.get('entries') is not None:
                    # A playlist of playlists: a channel URL without a tab comes
                    # back as one per tab (Videos, Live, Shorts). Queued as a
                    # video, each tab became a single row that downloaded the
                    # whole tab, and a retry of it named the folder differently
                    # (#1111). Add its videos exactly as the tab's own URL would.
                    results.append(await self.__add_entry(etr, options, already, _add_gen))
                    continue
                if "id" not in etr:
                    etr["id"] = _entry_id(etr)
                etr["_type"] = "video"
                annotate_feed_entry(etr, entry, etype, index, total_entries)
                results.append(await self.__add_entry(etr, options, already, _add_gen))
            if any(res['status'] == 'error' for res in results):
                # Deduplicated: a folder error repeats identically for every item.
                msgs = dict.fromkeys(res['msg'] for res in results if res['status'] == 'error' and 'msg' in res)
                return {'status': 'error', 'msg': ', '.join(msgs)}
            return {'status': 'ok'}
        elif etype == 'video':
            log.debug('Processing as a video')
            key = entry.get('webpage_url') or entry['url']
            async with self._adding:
                if key in self._canceled_urls:
                    log.info(f'Skipping canceled URL: {entry.get("title") or key}')
                    return {'status': 'ok'}
                if self.queue.exists(key) or self.pending.exists(key):
                    # Surface the skip instead of silently no-op'ing, and avoid
                    # clobbering an existing pending entry's options with a
                    # fresh DownloadInfo built from possibly-different args.
                    title = entry.get('title') or key
                    waiting = self.queue if self.queue.exists(key) else self.pending
                    known = waiting.get(key).info.wanted
                    # Two songs of a playlist can lead to one video.
                    known.extend(w for w in options.wanted if w not in known)
                    return {'status': 'ok', 'msg': f'Already in queue: {title}'}
                duration = _media_duration(entry.get('duration'))
                if duration and options.clip_start is not None and options.clip_start >= duration:
                    length = yt_dlp.utils.formatSeconds(int(duration))
                    return {'status': 'error', 'msg': f'The start time is after the end of the song, which is {length} long.'}
                dl = DownloadInfo(
                    id=entry['id'],
                    title=entry.get('title') or entry['id'],
                    url=key,
                    error=error,
                    entry=entry,
                    live_status=entry.get('live_status'),
                    live_release_timestamp=entry.get('release_timestamp'),
                    **options.download_info_fields(),
                )
                error = await self.__add_download(dl, options.auto_start)
                if error is not None:
                    # Must not read as success.
                    return error
                return {'status': 'ok'}
        return {'status': 'error', 'msg': f'Unsupported resource "{etype}"'}

    async def __record_add_failure(self, url, msg, options: DownloadOptions, entry=None):
        """Surface a URL that failed before a DownloadInfo could be created (unsupported
        URL, SSRF-rejected, extraction error) as a failed entry in the done list, so the
        frontend shows it with the same red-cross/retry/error-detail treatment as a
        download that failed mid-stream, instead of only a toast and a server log line."""
        info = DownloadInfo(
            id=url,
            title=_short_title_for_failed_url(url),
            url=url,
            error=msg,
            entry=entry,
            **options.download_info_fields(),
        )
        info.status = 'error'
        info.msg = msg
        download = Download.record(info)
        await self.done.put(download)
        await self.notifier.completed(info)

    async def add_music(self, url, clip_start=None, clip_end=None, wanted=None):
        """Queue *url* with the fixed settings: what every route that adds songs calls.

        *wanted* is the playlist song it was chosen for: the video must still be that song.
        """
        options = self._fixed_options().clipped(clip_start, clip_end)
        self._refused_until = 0.0
        return await self.add(url, options.replace(wanted=(wanted,) if wanted else ()))

    async def add_songs(self, songs):
        """Queue videos that the importer has already looked up.

        With one write and without asking YouTube again: when this returns, a restart
        can't lose any of them, and when it raises, none was added.
        """
        self._refused_until = 0.0
        downloads = []
        async with self._adding:
            for song in songs:
                url, wanted = song['url'], list(song.get('wanted') or ())
                self._canceled_urls.discard(url)
                waiting = next((q for q in (self.queue, self.pending) if q.exists(url)), None)
                if waiting is not None:
                    known = waiting.get(url).info.wanted
                    known.extend(w for w in wanted if w not in known)
                    continue
                info = DownloadInfo(
                    id=song['id'], title=song['title'], url=url, error=None,
                    entry={'duration': song.get('duration')},
                    **self._fixed_options().replace(wanted=tuple(wanted)).download_info_fields())
                download, error = self.__make_download(info)
                if error is not None:
                    raise OSError(error['msg'])
                info.status = 'queued'
                downloads.append(download)
            await self.queue.put_all(downloads)
        # Before any of them starts: one that fails at once is listed there again.
        again = [d.info.url for d in downloads if self.done.exists(d.info.url)]
        await self.done.delete_all(again, must_save=False)
        for url in again:
            await self.notifier.cleared(url)
        for download in downloads:
            if download.canceled:
                continue  # meanwhile, and the browsers were told
            bg_tasks.create_task(self.__start_download(download), name="start_download")
            await self.notifier.added(download.info)
        return {'status': 'ok'}

    async def add(self, url, options: DownloadOptions, *, already=None, _add_gen=None, retry_entry=None):
        if already is not None:
            # A URL a playlist or a url-type result led to.
            return await self.__add(url, options, already, _add_gen, retry_entry)
        self._adds_in_flight += 1
        # Asking for a URL again is a fresh request for it, even if it was
        # canceled out of an add that is still running.
        self._canceled_urls.discard(url)
        try:
            return await self.__add(url, options, set(), self._add_generation, retry_entry)
        finally:
            self._adds_in_flight -= 1
            if self._adds_in_flight == 0:
                self._canceled_urls.clear()

    async def __add(self, url, options: DownloadOptions, already, _add_gen, retry_entry):
        log.info(f'adding {url}: {options} {already=}')
        if url in already:
            log.info('recursion detected, skipping')
            return {'status': 'ok'}
        else:
            already.add(url)
        # SSRF guard: reject non-http(s) schemes and hosts resolving to
        # internal/loopback/link-local/metadata addresses before yt-dlp fetches
        # anything. run_in_executor because validate_url may perform a DNS lookup.
        # YTDL_OPTIONS decide the proxy, same as the connect-time guard
        # reads `proxy` from them — a proxied fetch resolves at the proxy, so
        # the address check is skipped rather than leaking the hostname here.
        proxies = download_proxies(self._build_ytdl_options())
        url_error = await asyncio.get_running_loop().run_in_executor(
            None, partial(validate_url, url,
                          allow_private=self.config.ALLOW_PRIVATE_ADDRESSES,
                          proxies=proxies))
        if url_error is not None:
            log.warning('Rejected URL "%s": %s', url, url_error)
            await self.__record_add_failure(url, url_error, options, retry_entry)
            return {'status': 'error', 'msg': url_error}
        extract_logger = _ExtractYtdlLogger()
        try:
            entry = await asyncio.get_running_loop().run_in_executor(
                None,
                partial(self.__extract_info, url, extract_logger),
            )
        except yt_dlp.utils.YoutubeDLError as exc:
            msg = str(exc)
            await self.__record_add_failure(url, msg, options, retry_entry)
            return {'status': 'error', 'msg': msg}
        except Exception as exc:
            log.exception('yt-dlp crashed extracting %s', url)
            msg = unexpected_ytdl_error(exc)
            await self.__record_add_failure(url, msg, options, retry_entry)
            return {'status': 'error', 'msg': msg}
        if entry is None:
            # Not a failure to record: nothing was attempted (#691).
            msg = extract_logger.empty_result_message()
            log.info('Nothing to add for %s: %s', url, msg)
            return {'status': 'error', 'msg': msg}
        retry_context = _compact_persisted_entry(retry_entry)
        if isinstance(entry, dict) and retry_context is not None:
            entry = {**entry, **copy.deepcopy(retry_context)}
        return await self.__add_entry(entry, options, already, _add_gen, retry_entry)

    async def retry(self, id):
        if not self.done.exists(id):
            return {'status': 'error', 'msg': 'Failed download no longer exists.'}

        info = self.done.get(id).info
        if info.status != 'error':
            return {'status': 'error', 'msg': 'Only failed downloads can be retried.'}
        self._refused_until = 0.0

        # The stored options may be from before they were fixed (a video, another
        # format), so only the start and end times carry over.
        return await self.add(info.url, self._fixed_options_of(info), retry_entry=info.entry)

    async def add_entry(self, entry, options: DownloadOptions):
        normalized_entry = copy.deepcopy(entry) if isinstance(entry, dict) else entry
        return await self.__add_entry(normalized_entry, options, set(), None)

    async def start_pending(self, ids):
        for id in ids:
            if self.pending.exists(id):
                dl = self.pending.get(id)
                await self.pending.delete(id)
                if getattr(dl.info, 'live_status', None) == 'is_upcoming':
                    await self._schedule_upcoming_download(dl)
                else:
                    dl.info.status = 'queued'
                    await self.queue.put(dl)
                    # Tell the client it moved out of 'pending' now, not when a
                    # slot frees up: with MAX_CONCURRENT_DOWNLOADS saturated the
                    # wait is unbounded, and until this lands the row still
                    # offers the Start button it has already outgrown.
                    await self.notifier.updated(dl.info)
                    bg_tasks.create_task(self.__start_download(dl), name="start_download")
                continue
            if self.queue.exists(id):
                dl = self.queue.get(id)
                if dl.info.status == 'scheduled':
                    self._force_start_scheduled(dl)
                continue
            log.warning(f'requested start for non-existent download {id}')
        return {'status': 'ok'}

    async def cancel(self, ids):
        for id in ids:
            # Track URL so an add still expanding a playlist won't re-queue it.
            # Only while one is running: with none in flight there is nothing
            # to protect, and the URL would linger and silently swallow the
            # next add of it.
            if self._adds_in_flight:
                self._canceled_urls.add(id)
            if self.pending.exists(id):
                await self.pending.delete(id)
                await self.notifier.canceled(id)
                continue
            if not self.queue.exists(id):
                log.warning(f'requested cancel for non-existent download {id}')
                continue
            dl = self.queue.get(id)
            if dl.info.status == 'scheduled':
                self._unregister_scheduled(id)
            if dl.started():
                dl.cancel()
            else:
                dl.canceled = True
                # Even on a full disk: it won't start any more, so it can't stay listed.
                await self.queue.delete(id, must_save=False)
                await self.notifier.canceled(id)
        return {'status': 'ok'}

    async def clear(self, ids, delete_files=False):
        # 'ask' only deletes files on an explicit user choice passed in via
        # delete_files; auto-clear and retry call clear() with no kwarg, so in
        # 'ask' mode those paths keep the files (there's nobody to ask).
        mode = self.config.DELETE_FILE_ON_TRASHCAN
        should_delete = mode == 'true' or (mode == 'ask' and delete_files)
        cleared = []
        for id in ids:
            if not self.done.exists(id):
                log.warning(f'requested delete for non-existent download {id}')
                continue
            if should_delete:
                dl = self.done.get(id)
                dldirectory, calc_error = self.__calc_download_path(dl.info.download_type, dl.info.folder)
                if calc_error is not None or not dldirectory:
                    log.warning(f'deleting files for download {id} skipped: could not resolve download directory')
                else:
                    # Remove the primary output plus any per-chapter / per-subtitle
                    # outputs. Each filename is relative to the download directory.
                    rel_names = []
                    if getattr(dl.info, 'filename', None):
                        rel_names.append(dl.info.filename)
                    for extra in (getattr(dl.info, 'chapter_files', None) or []):
                        if isinstance(extra, dict) and extra.get('filename'):
                            rel_names.append(extra['filename'])
                    for extra in (getattr(dl.info, 'subtitle_files', None) or []):
                        if isinstance(extra, dict) and extra.get('filename'):
                            rel_names.append(extra['filename'])
                    real_base_directory = os.path.realpath(dldirectory)
                    for rel_name in rel_names:
                        full_path = os.path.realpath(os.path.join(dldirectory, rel_name))
                        if not _is_within_directory(real_base_directory, full_path):
                            log.warning(f'skipping deletion of "{rel_name}" for download {id}: resolves outside the download directory')
                            continue
                        try:
                            os.remove(full_path)
                        except FileNotFoundError:
                            pass
                        except OSError as e:
                            log.warning(f'deleting file "{rel_name}" for download {id} failed with error message {e!r}')
            cleared.append(id)
        # One write: each takes longer the more songs are listed.
        await self.done.delete_all(cleared)
        for id in cleared:
            await self.notifier.cleared(id)
        return {'status': 'ok'}

    def get(self):
        return (list((k, v.info) for k, v in self.queue.items()) +
                list((k, v.info) for k, v in self.pending.items()),
                list((k, v.info) for k, v in self.done.items()))

    def close(self):
        # Kill any still-running download subprocesses (and their ffmpeg
        # children) before tearing down the executor, so they aren't orphaned
        # when the server exits. Their queue entries stay persisted and are
        # re-imported/restarted on next startup.
        running = [d for _key, d in self.queue.items() if d.started() and d.running()]
        for download in running:
            download.cancel()
        # cancel() leaves the SIGKILL to the event loop, which ends now. A process
        # that ignored the SIGINT would keep the server from exiting, and with it
        # from starting again after the nightly update.
        deadline = time.monotonic() + _STOP_GRACE_SECONDS
        for download in running:
            download.proc.join(max(0, deadline - time.monotonic()))
            download._kill_if_alive()
        self._download_executor.shutdown(wait=False, cancel_futures=True)
        # Unlike the download executor these are drained, not cancelled: a
        # queued write is the newest state and must reach disk before exit.
        for queue in (self.queue, self.pending, self.done):
            queue.close()
        shutil.rmtree(self._claims_dir, ignore_errors=True)
