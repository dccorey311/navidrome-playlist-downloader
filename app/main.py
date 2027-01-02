#!/usr/bin/env python3
# pylint: disable=no-member,method-hidden

import os
import sys
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from aiohttp import web
from aiohttp.web import GracefulExit
from aiohttp.log import access_logger
import ssl
import socketio
import logging
import json
import mimetypes
import re
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from watchfiles import awatch

import bg_tasks
import format_catalog
from ytdl import DownloadQueueNotifier, DownloadQueue, Download
from feeds import browse_playlist
from cookie_file import BOM, cookie_problem
from navidrome import server as navidrome_server
from navidrome.config import get_settings
from navidrome.security import GATE, MAX_BODY_BYTES, login_guard, session_cookie
from navidrome.sessions import SessionStore
from yt_dlp.version import __version__ as yt_dlp_version

log = logging.getLogger('main')

_NIGHTLY_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')
_RESTART_FOR_UPDATE = False

def _request_graceful_exit() -> None:
    raise GracefulExit()


def seconds_until_next_daily_time(time_hhmm: str, now: datetime | None = None) -> float:
    """Seconds until the next occurrence of HH:MM in local time."""
    now = now or datetime.now()
    hour, minute = map(int, time_hhmm.split(':'))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()

# LOGLEVEL=NONE is documented to turn logging off; a level above CRITICAL
# drops every record.
_LOG_LEVEL_NONE = logging.CRITICAL + 10


def parseLogLevel(logLevel):
    """The numeric level for a LOGLEVEL name, or None if it is not one.

    Only real level names count: a bare getattr on the logging module would
    also "resolve" attribute names such as BASIC_FORMAT.
    """
    if not isinstance(logLevel, str):
        return None
    name = logLevel.strip().upper()
    if name == 'NONE':
        return _LOG_LEVEL_NONE
    level = logging.getLevelNamesMapping().get(name)
    return level if isinstance(level, int) and name != 'NOTSET' else None

# Configure logging before Config() uses it so early messages are not dropped.
# Only configure if no handlers are set (avoid clobbering hosting app settings).
if not logging.getLogger().hasHandlers():
    logging.basicConfig(level=parseLogLevel(os.environ.get('LOGLEVEL', 'INFO')) or logging.INFO)

class Config:
    _DEFAULTS = {
        'DOWNLOAD_DIR': '.',
        'AUDIO_DOWNLOAD_DIR': '%%DOWNLOAD_DIR',
        'TEMP_DIR': '%%DOWNLOAD_DIR',
        'DOWNLOAD_DIRS_INDEXABLE': 'false',
        'DELETE_FILE_ON_TRASHCAN': 'false',
        'STATE_DIR': '.',
        'URL_PREFIX': '',
        'PUBLIC_HOST_URL': 'download/',
        'PUBLIC_HOST_AUDIO_URL': 'audio_download/',
        'DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT' : '0',
        'CLEAR_COMPLETED_AFTER': '0',
        'YTDL_OPTIONS': '{}',
        'YTDL_OPTIONS_FILE': '',
        'ALLOW_PRIVATE_ADDRESSES': 'false',
        'CORS_ALLOWED_ORIGINS': '',
        'ROBOTS_TXT': '',
        'HOST': '0.0.0.0',
        'PORT': '8081',
        'HTTPS': 'false',
        'CERTFILE': '',
        'KEYFILE': '',
        'BASE_DIR': '',
        'DEFAULT_THEME': 'dark',
        'MAX_CONCURRENT_DOWNLOADS': '3',
        'LOGLEVEL': 'INFO',
        'ENABLE_ACCESSLOG': 'false',
        'YTDL_NIGHTLY_UPDATE_TIME': '',
    }

    _BOOLEAN = ('DOWNLOAD_DIRS_INDEXABLE', 'HTTPS', 'ENABLE_ACCESSLOG', 'ALLOW_PRIVATE_ADDRESSES')

    def __init__(self):
        for k, v in self._DEFAULTS.items():
            setattr(self, k, os.environ.get(k, v))

        for k, v in self.__dict__.items():
            if isinstance(v, str) and v.startswith('%%'):
                setattr(self, k, getattr(self, v[2:]))
            if k in self._BOOLEAN:
                if v not in ('true', 'false', 'True', 'False', 'on', 'off', '1', '0'):
                    log.error(f'Environment variable "{k}" is set to a non-boolean value "{v}"')
                    sys.exit(1)
                setattr(self, k, v in ('true', 'True', 'on', '1'))

        # DELETE_FILE_ON_TRASHCAN is a tri-state, not a plain boolean: 'ask' defers
        # the decision to the user at delete time (see the /delete route), while
        # 'true'/'false' keep the historical always/never behavior. Normalize the
        # existing boolean spellings plus 'ask' to one of these three strings.
        raw = self.DELETE_FILE_ON_TRASHCAN.strip()
        if raw in ('true', 'True', 'on', '1'):
            self.DELETE_FILE_ON_TRASHCAN = 'true'
        elif raw in ('false', 'False', 'off', '0'):
            self.DELETE_FILE_ON_TRASHCAN = 'false'
        elif raw.lower() == 'ask':
            self.DELETE_FILE_ON_TRASHCAN = 'ask'
        else:
            log.error(f'Environment variable "DELETE_FILE_ON_TRASHCAN" is set to an invalid value "{raw}", expected one of "true", "false", "ask"')
            sys.exit(1)

        # aiohttp hands HOST straight to getaddrinfo, which has no notion of a
        # '*' wildcard: the lookup fails and takes the server down at startup
        # with an opaque DNS error. '*' is nevertheless what people reach for
        # when they want to serve both IP stacks, while the value that actually
        # does it -- an empty string, which asyncio expands to one listening
        # socket per address family -- is undiscoverable. Accept '*' as the
        # spelling for "every interface, both stacks". Note that '::' on its own
        # is IPv6-only regardless of the host's bindv6only setting, because
        # asyncio always sets IPV6_V6ONLY on the sockets it binds.
        if self.HOST.strip() == '*':
            self.HOST = ''

        if not self.URL_PREFIX.endswith('/'):
            self.URL_PREFIX += '/'

        # Without trailing slashes, so paths can be compared.
        for attr in ('DOWNLOAD_DIR', 'AUDIO_DOWNLOAD_DIR', 'TEMP_DIR', 'STATE_DIR'):
            val = getattr(self, attr)
            if isinstance(val, str) and len(val) > 1 and val.endswith('/'):
                setattr(self, attr, val.rstrip('/') or '/')

        # A blank PUBLIC_HOST_AUDIO_URL (e.g. set empty in a compose file) bypasses the
        # default via os.environ.get, which would leave audio links root-relative and 404.
        # Fall back to the 'audio_download/' route that serves AUDIO_DOWNLOAD_DIR. When
        # PUBLIC_HOST_URL is also blank we leave it blank to preserve serving from web root.
        if not self.PUBLIC_HOST_AUDIO_URL and self.PUBLIC_HOST_URL:
            self.PUBLIC_HOST_AUDIO_URL = self._DEFAULTS['PUBLIC_HOST_AUDIO_URL']

        for attr in ('PUBLIC_HOST_URL', 'PUBLIC_HOST_AUDIO_URL'):
            val = getattr(self, attr)
            if val and not val.endswith('/'):
                setattr(self, attr, val + '/')

        # Convert relative addresses to absolute addresses to prevent the failure of file address comparison
        if self.YTDL_OPTIONS_FILE and self.YTDL_OPTIONS_FILE.startswith('.'):
            self.YTDL_OPTIONS_FILE = str(Path(self.YTDL_OPTIONS_FILE).resolve())

        if self.YTDL_NIGHTLY_UPDATE_TIME and not _NIGHTLY_TIME_RE.match(self.YTDL_NIGHTLY_UPDATE_TIME):
            log.error(
                'Environment variable "YTDL_NIGHTLY_UPDATE_TIME" must be HH:MM (24-hour), got "%s"',
                self.YTDL_NIGHTLY_UPDATE_TIME,
            )
            sys.exit(1)

        # A variable set blank in a compose file means "use the default".
        for attr in ('LOGLEVEL', 'DEFAULT_THEME'):
            if not getattr(self, attr).strip():
                setattr(self, attr, self._DEFAULTS[attr])

        if parseLogLevel(self.LOGLEVEL) is None:
            log.error(
                'Environment variable "LOGLEVEL" must be one of DEBUG, INFO, WARNING, ERROR, '
                'CRITICAL or NONE, got "%s"', self.LOGLEVEL)
            sys.exit(1)

        # The theme cookie is matched against the UI's theme ids as-is.
        self.DEFAULT_THEME = self.DEFAULT_THEME.strip().lower()
        if self.DEFAULT_THEME not in ('light', 'dark', 'auto'):
            log.error(
                'Environment variable "DEFAULT_THEME" must be one of light, dark or auto, got "%s"',
                self.DEFAULT_THEME)
            sys.exit(1)

        self._validate_int('MAX_CONCURRENT_DOWNLOADS', minimum=1)
        self._validate_int('PORT', minimum=1, maximum=65535)
        self._validate_int('CLEAR_COMPLETED_AFTER', minimum=0)
        self._validate_int('DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT', minimum=0)

        self._runtime_overrides = {}

        success,_ = self.load_ytdl_options()
        if not success:
            sys.exit(1)

    def _validate_int(self, key, *, minimum=None, maximum=None):
        """Check an integer setting and store it as an int, so nothing
        downstream has to convert (or re-validate) it."""
        raw = getattr(self, key)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            log.error('Environment variable "%s" must be an integer, got "%s"', key, raw)
            sys.exit(1)
        if minimum is not None and value < minimum:
            log.error('Environment variable "%s" must be >= %d, got "%s"', key, minimum, raw)
            sys.exit(1)
        if maximum is not None and value > maximum:
            log.error('Environment variable "%s" must be <= %d, got "%s"', key, maximum, raw)
            sys.exit(1)
        setattr(self, key, value)

    def set_runtime_override(self, key, value):
        self._runtime_overrides[key] = value
        self.YTDL_OPTIONS[key] = value

    def remove_runtime_override(self, key):
        self._runtime_overrides.pop(key, None)
        self.YTDL_OPTIONS.pop(key, None)

    def _apply_runtime_overrides(self):
        self.YTDL_OPTIONS.update(self._runtime_overrides)

    # Keys sent to the browser. Sensitive or server-only keys (YTDL_OPTIONS,
    # paths, TLS config, etc.) are intentionally excluded.
    _FRONTEND_KEYS = (
        'PUBLIC_HOST_URL',
        'PUBLIC_HOST_AUDIO_URL',
        'DELETE_FILE_ON_TRASHCAN',
    )

    def frontend_safe(self) -> dict:
        """Return only the config keys that are safe to expose to browser clients.

        Sensitive or server-only keys (YTDL_OPTIONS, file-system paths, TLS
        settings, etc.) are intentionally excluded.
        """
        return {k: getattr(self, k) for k in self._FRONTEND_KEYS}

    def _env_json(self, key: str):
        """The JSON in an environment variable, parsed afresh (a reload reads the
        environment again, since the attribute holds the parsed value). Unset or
        blank -- as a compose file often leaves it -- means the default."""
        raw = os.environ.get(key, '').strip() or self._DEFAULTS[key]
        return json.loads(raw)

    def load_ytdl_options(self) -> tuple[bool, str]:
        try:
            self.YTDL_OPTIONS = self._env_json('YTDL_OPTIONS')
            assert isinstance(self.YTDL_OPTIONS, dict)
        except (json.decoder.JSONDecodeError, AssertionError):
            msg = 'Environment variable YTDL_OPTIONS is invalid'
            log.error(msg)
            return (False, msg)

        if not self.YTDL_OPTIONS_FILE:
            self._apply_runtime_overrides()
            return (True, '')

        log.info(f'Loading yt-dlp custom options from "{self.YTDL_OPTIONS_FILE}"')
        if not os.path.exists(self.YTDL_OPTIONS_FILE):
            msg = f'File "{self.YTDL_OPTIONS_FILE}" not found'
            log.error(msg)
            return (False, msg)
        try:
            with open(self.YTDL_OPTIONS_FILE) as json_data:
                opts = json.load(json_data)
            assert isinstance(opts, dict)
        except (json.decoder.JSONDecodeError, AssertionError):
            msg = 'YTDL_OPTIONS_FILE contents is invalid'
            log.error(msg)
            return (False, msg)

        self.YTDL_OPTIONS.update(opts)
        self._apply_runtime_overrides()
        return (True, '')

config = Config()
# Align root logger level with Config (keeps a single source of truth).
# This re-applies the log level after Config loads, in case LOGLEVEL was
# overridden by config file settings or differs from the environment variable.
logging.getLogger().setLevel(parseLogLevel(str(config.LOGLEVEL)) or logging.INFO)

class ObjectSerializer(json.JSONEncoder):
    def default(self, obj):
        # Prefer an explicit client-facing view when the object provides one
        # (e.g. DownloadInfo) so server-only or bulky fields
        # are never broadcast to browser clients.
        to_public = getattr(obj, 'to_public_dict', None)
        if callable(to_public):
            return to_public()
        # Fall back to __dict__ for other custom objects
        if hasattr(obj, '__dict__'):
            return obj.__dict__
        # Convert iterables (generators, dict_items, etc.) to lists
        # Exclude strings and bytes which are also iterable
        elif hasattr(obj, '__iter__') and not isinstance(obj, (str, bytes)):
            try:
                return list(obj)
            except Exception:
                pass
        # Fall back to default behavior
        return json.JSONEncoder.default(self, obj)

serializer = ObjectSerializer()

_STATE_DIR_REAL = os.path.realpath(config.STATE_DIR)


def _is_within_state_dir(real_target: str) -> bool:
    return real_target == _STATE_DIR_REAL or real_target.startswith(_STATE_DIR_REAL + os.sep)


# Downloaded files are served from MeTube's own origin, and what's in them is
# the remote site's choice: yt-dlp keeps extensions such as svg and xml, which a
# browser runs scripts in. A sandboxed document gets an opaque origin and no
# scripts, so such a file opened from the download list can't act as MeTube.
# Audio, video and raster images can't run scripts, and are left out: a
# sandboxed media document never loads its own media, so videos would stop
# playing in the browser.
def _sandbox_download(content_type: str) -> bool:
    if content_type.startswith(('video/', 'audio/')):
        return False
    return not (content_type.startswith('image/') and content_type != 'image/svg+xml')


@web.middleware
async def state_dir_guard(request, handler):
    for prefix, base in (
        (config.URL_PREFIX + 'download/', config.DOWNLOAD_DIR),
        (config.URL_PREFIX + 'audio_download/', config.AUDIO_DOWNLOAD_DIR),
    ):
        if request.path.startswith(prefix):
            # request.path is already percent-decoded by aiohttp; decoding it
            # again would mangle a download whose filename contains a literal
            # '%' (e.g. "%" turning into a truncated escape) into a false 404.
            rel = request.path[len(prefix):]
            target = os.path.realpath(os.path.join(base, rel))
            if _is_within_state_dir(target):
                raise web.HTTPNotFound()
            break
    return await handler(request)


def _origin_is_trusted(origin, sec_fetch_site, hosts) -> bool:
    """Whether a browser request from *origin* may act on this instance.

    CORS only decides whether a page may *read* a response. A browser still
    sends a cross-site text/plain or multipart POST without a preflight, with
    whatever credentials it holds for MeTube (a reverse proxy's login cookie,
    cached basic auth), and on an instance without auth any page the user
    visits can reach it over the LAN. So the origin has to be checked before
    the request acts, not after.

    Passes MeTube's own UI (same-origin), the origins named in
    CORS_ALLOWED_ORIGINS, and everything under the '*' wildcard, which is the
    operator letting every site in. A request carrying neither Origin nor
    Sec-Fetch-Site is not from a browser page (curl, the iOS shortcut, Raycast)
    and passes too: a forged request needs a victim's browser. Modelled on Go's
    net/http CrossOriginProtection.
    """
    if origin and ('*' in _cors_origins or origin in _cors_origins):
        return True
    if sec_fetch_site:
        # It answers the question directly and, unlike comparing Origin with
        # Host, survives a reverse proxy that rewrites Host. But browsers send
        # it only to secure origins (HTTPS or localhost), so a plain-HTTP
        # instance on a LAN address never gets it. 'none' is a user-initiated
        # request, such as one typed into the address bar.
        return sec_fetch_site in ('same-origin', 'none')
    if not origin:
        return True
    # Plain HTTP or an older browser: compare Origin with the host the request
    # was addressed to. X-Forwarded-Host is safe to accept here, since a page
    # cannot set it on a cross-origin request without a preflight. A proxy that
    # rewrites Host and sends no X-Forwarded-Host (nginx's `Host $host` drops
    # the port) makes MeTube's own UI look cross-origin; see _log_refusal.
    try:
        netloc = urlparse(origin).netloc.lower()
    except ValueError:
        return False
    return bool(netloc) and any(h and h.split(',')[0].strip().lower() == netloc for h in hosts)


_SAFE_METHODS = ('GET', 'HEAD', 'OPTIONS')


def _log_refusal(what, origin, sec_fetch_site, hosts):
    if sec_fetch_site:
        # The browser itself said the request came from another site.
        log.warning(
            'Refused cross-origin %s from %s. If this is a bookmarklet or extension you use, '
            'add its origin to CORS_ALLOWED_ORIGINS.', what, origin)
        return
    host, forwarded_host = hosts
    log.warning(
        'Refused cross-origin %s from %s: it was addressed to Host %s%s. If %s is where you '
        'open Playlist Downloader, a reverse proxy in front of it is rewriting the Host header; have it '
        'pass the original one (in nginx: proxy_set_header Host $http_host), or add that '
        'address to CORS_ALLOWED_ORIGINS. If it is a bookmarklet or extension you use, add '
        'its origin to CORS_ALLOWED_ORIGINS.',
        what, origin, host, f' (X-Forwarded-Host {forwarded_host})' if forwarded_host else '', origin)


@web.middleware
async def cross_origin_guard(request, handler):
    if request.method not in _SAFE_METHODS:
        origin = request.headers.get('Origin')
        hosts = (request.headers.get('Host'), request.headers.get('X-Forwarded-Host'))
        sec_fetch_site = request.headers.get('Sec-Fetch-Site')
        if not _origin_is_trusted(origin, sec_fetch_site, hosts):
            _log_refusal(f'{request.method} {request.path}', origin, sec_fetch_site, hosts)
            # Make the refusal itself readable to the page that sent it. A
            # bookmarklet whose site is not listed would otherwise see only a
            # network error, indistinguishable from MeTube being down, and
            # bookmarklets written before this check was added show nothing
            # at all on one. The body names nothing but the page's own origin,
            # so the page learns only that it was refused.
            headers = {}
            if origin:
                headers = {
                    'Access-Control-Allow-Origin': origin,
                    'Access-Control-Allow-Credentials': 'true',
                    'Vary': 'Origin',
                }
            raise web.HTTPForbidden(
                reason='Cross-origin request not allowed', headers=headers,
                text=f'Playlist Downloader refused this request from {origin}. '
                     'Add that origin to CORS_ALLOWED_ORIGINS to allow it.')
    return await handler(request)


def _socketio_origin_allowed(origin, environ):
    # Browsers apply no CORS to WebSockets, so this check is all that stops a
    # page on another site from connecting and reading the queue, history and
    # configuration the connect handler sends.
    hosts = (environ.get('HTTP_HOST'), environ.get('HTTP_X_FORWARDED_HOST'))
    sec_fetch_site = environ.get('HTTP_SEC_FETCH_SITE')
    if _origin_is_trusted(origin, sec_fetch_site, hosts):
        return True
    # engine.io asks again while building the refusal response; log once.
    if not environ.get('metube.origin_refusal_logged'):
        environ['metube.origin_refusal_logged'] = True
        _log_refusal('Socket.IO connection', origin, sec_fetch_site, hosts)
    return False


app = web.Application(
    middlewares=[cross_origin_guard, login_guard, state_dir_guard], client_max_size=MAX_BODY_BYTES)
_cors_origins = [o.strip() for o in config.CORS_ALLOWED_ORIGINS.split(',') if o.strip()] if config.CORS_ALLOWED_ORIGINS else []
sio = socketio.AsyncServer(cors_allowed_origins=_socketio_origin_allowed)
sio.attach(app, socketio_path=config.URL_PREFIX + 'socket.io')
routes = web.RouteTableDef()

# Holds the logins of the whole app, not only of the importer.
navidrome_settings = get_settings()
navidrome_importer = navidrome_server.Importer(
    settings=navidrome_settings,
    sessions=SessionStore(navidrome_settings.session_ttl_minutes * 60),
    queue=lambda songs: dqueue.add_songs(songs),
    state_path=os.path.join(config.STATE_DIR, 'imports'),
    cookiefile=lambda: config.YTDL_OPTIONS.get('cookiefile'),
)


def _strip_timestamp(url: str) -> str:
    """*url* without YouTube's ``t=``, which says where to start playing.

    Only the start and end fields cut a song: a shared link often has a ``t=``
    nobody meant. Only for YouTube hosts: ``t`` is a generic parameter name that
    means something else on other sites.
    """
    try:
        parsed = urlparse(url)
        params = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return url
    host = (parsed.hostname or '').lower()
    if 't' not in params or not (host in ('youtu.be', 'youtube.com') or host.endswith('.youtube.com')):
        return url
    del params['t']
    return urlunparse(parsed._replace(query=urlencode(params, doseq=True)))


class Notifier(DownloadQueueNotifier):
    async def added(self, dl):
        log.info(f"Notifier: Download added - {dl.title}")
        await sio.emit('added', serializer.encode(dl))

    async def updated(self, dl):
        log.debug(f"Notifier: Download updated - {dl.title}")
        await sio.emit('updated', serializer.encode(dl))

    async def completed(self, dl):
        log.info(f"Notifier: Download completed - {dl.title}")
        await sio.emit('completed', serializer.encode(dl))

    async def canceled(self, id):
        log.info(f"Notifier: Download canceled - {id}")
        await sio.emit('canceled', serializer.encode(id))

    async def cleared(self, id):
        log.info(f"Notifier: Download cleared - {id}")
        await sio.emit('cleared', serializer.encode(id))

dqueue = DownloadQueue(config, Notifier())


async def _download_queue_startup(app):
    await dqueue.initialize()


async def _shutdown_download_manager(app):
    dqueue.close()
    Download.shutdown_manager()


app.on_startup.append(_download_queue_startup)
app.on_cleanup.append(_shutdown_download_manager)


async def _schedule_nightly_update() -> None:
    global _RESTART_FOR_UPDATE
    time_hhmm = config.YTDL_NIGHTLY_UPDATE_TIME
    if not time_hhmm:
        return
    delay = seconds_until_next_daily_time(time_hhmm)
    log.info('Next yt-dlp nightly update in %.0f seconds (at %s local time)', delay, time_hhmm)
    await asyncio.sleep(delay)
    log.info('Scheduled yt-dlp nightly update: requesting restart')
    _RESTART_FOR_UPDATE = True
    asyncio.get_running_loop().call_soon(_request_graceful_exit)


async def _start_nightly_update_schedule(app):
    bg_tasks.create_task(_schedule_nightly_update(), name="nightly_update_schedule")


app.on_startup.append(_start_nightly_update_schedule)

def get_options_update_time(success=True, msg=''):
    result = {
        'success': success,
        'msg': msg,
        'update_time': None
    }

    # Only try to get file modification time if YTDL_OPTIONS_FILE is set and file exists
    if config.YTDL_OPTIONS_FILE and os.path.exists(config.YTDL_OPTIONS_FILE):
        try:
            result['update_time'] = os.path.getmtime(config.YTDL_OPTIONS_FILE)
        except (OSError, IOError) as e:
            log.warning(f"Could not get modification time for {config.YTDL_OPTIONS_FILE}: {e}")
            result['update_time'] = None

    return result


def _options_file_signature(path: str):
    """What identifies one version of the options file, or None if it is gone.

    os.stat follows symlinks, so this sees through a Kubernetes ConfigMap mount,
    where the visible file is a symlink whose target is swapped on update.
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


async def _watch_options_file(on_change, *, debounce: int = 1600, stop_event=None) -> None:
    """Call *on_change* whenever YTDL_OPTIONS_FILE changes.

    Watches the file's directory, not the file. A watch on the file itself is
    tied to its inode, and editors, `sed -i` and config tools save by writing a
    new file and renaming it over the old one: the first such save was seen
    and every change after it was not. Non-recursive, so an options file kept
    in the download directory does not put a watch on the whole library.
    """
    path = os.path.abspath(config.YTDL_OPTIONS_FILE)
    last = _options_file_signature(path)
    async for _changes in awatch(
        os.path.dirname(path), recursive=False, debounce=debounce, stop_event=stop_event,
    ):
        current = _options_file_signature(path)
        if current == last:
            continue
        last = current
        await on_change()


async def _reload_ytdl_options() -> None:
    success, msg = config.load_ytdl_options()
    await sio.emit('ytdl_options_changed', serializer.encode(get_options_update_time(success, msg)))


async def watch_files():
    log.info(f'Starting Watch File: {config.YTDL_OPTIONS_FILE}')
    bg_tasks.create_task(_watch_options_file(_reload_ytdl_options), name="watch_ytdl_options_file")

async def _watch_files_startup(app):
    await watch_files()


if config.YTDL_OPTIONS_FILE:
    app.on_startup.append(_watch_files_startup)


async def _read_json_request(request: web.Request) -> dict:
    try:
        post = await request.json()
    except json.JSONDecodeError as exc:
        raise web.HTTPBadRequest(reason='Invalid JSON request body') from exc
    if not isinstance(post, dict):
        raise web.HTTPBadRequest(reason='JSON request body must be an object')
    return post


# "90", "1:30", "1:02:03.5" or "1h2m3s"
_CLIP_TIME = re.compile(
    r'(?:(?:(?P<h>[0-9]{1,3}):)?(?P<m>[0-9]{1,3}):)?(?P<s>[0-9]{1,6}(?:\.[0-9]{1,3})?)'
    r'|(?=.)(?:(?P<h2>[0-9]{1,3})h)?(?:(?P<m2>[0-9]{1,4})m)?(?:(?P<s2>[0-9]{1,6})s)?',
    re.IGNORECASE)


def _clip_time(post: dict, field: str) -> float | None:
    """The start or end time of a request in seconds; None when it is left empty."""
    value = post.get(field)
    text = '' if value is None else str(value).strip()
    if not text:
        return None
    match = None if isinstance(value, bool) else _CLIP_TIME.fullmatch(text)
    hours, minutes, seconds = (
        float(match[part] or match[f'{part}2'] or 0) if match else 0 for part in 'hms')
    # In "1:75" one of the numbers is a typo.
    if not match or (':' in text and (seconds >= 60 or (match['h'] and minutes >= 60))):
        _refuse_clip('The start and end times must look like 1:30, or 90 for seconds.')
    return hours * 3600 + minutes * 60 + seconds


def _refuse_clip(msg: str):
    raise web.HTTPBadRequest(reason=msg, text=msg)


def _clip_fields(post: dict) -> dict[str, float | None]:
    start, end = _clip_time(post, 'clip_start'), _clip_time(post, 'clip_end')
    if end is not None and end <= (start or 0):
        _refuse_clip('The end time must be later than the start time.')
    return {'clip_start': start, 'clip_end': end}


def _url_field(post: dict) -> str:
    """The URL of a request: what a client decides about a download, besides its times."""
    url = post.get('url')
    if not isinstance(url, str) or not url.strip():
        raise web.HTTPBadRequest(reason="missing 'url'")
    return _strip_timestamp(url.strip())


@routes.post(config.URL_PREFIX + 'add')
async def add(request):
    log.info("Received request to add download")
    # Any other field, such as the format an older client or a saved form still
    # sends, is ignored rather than refused.
    post = await _read_json_request(request)
    status = await dqueue.add_music(_url_field(post), **_clip_fields(post))
    return web.Response(text=serializer.encode(status))


@routes.post(config.URL_PREFIX + 'browse')
async def browse(request):
    """Flat-probe a playlist/channel URL and list its entries; queues nothing."""
    url = _url_field(await _read_json_request(request))
    log.info("Received request to browse a playlist")
    status = await browse_playlist(config, url, config.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT)
    return web.Response(text=serializer.encode(status))


@routes.post(config.URL_PREFIX + 'cancel-add')
async def cancel_add(request):
    dqueue.cancel_add()
    return web.Response(text=serializer.encode({'status': 'ok'}), content_type='application/json')


@routes.post(config.URL_PREFIX + 'retry')
async def retry(request):
    # Singular by design, unlike the 'ids' batch endpoints: a retry re-extracts
    # the URL, so it can fail per item, and the caller removes that item's done
    # record only once it is confirmed re-queued. A batch form would have to
    # report per-id results for the caller to know which ones to remove.
    post = await _read_json_request(request)
    status = await dqueue.retry(_require_id(post))
    return web.Response(text=serializer.encode(status), content_type='application/json')


def _require_id(post: dict) -> str:
    id = post.get('id')
    if not isinstance(id, str) or not id:
        raise web.HTTPBadRequest(reason="'id' must be a non-empty string")
    return id


def _require_id_list(post: dict) -> list:
    ids = post.get('ids')
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise web.HTTPBadRequest(reason="'ids' must be a non-empty list of strings")
    return ids


@routes.post(config.URL_PREFIX + 'delete')
async def delete(request):
    post = await _read_json_request(request)
    ids = _require_id_list(post)
    where = post.get('where')
    if where not in ['queue', 'done']:
        log.error("Bad request: incorrect 'where' value")
        raise web.HTTPBadRequest()
    delete_files = post.get('delete_files', False)
    if not isinstance(delete_files, bool):
        raise web.HTTPBadRequest(reason="'delete_files' must be a boolean")
    status = await (dqueue.cancel(ids) if where == 'queue' else dqueue.clear(ids, delete_files=delete_files))
    log.info(f"Download delete request processed for ids: {ids}, where: {where}")
    return web.Response(text=serializer.encode(status))

@routes.post(config.URL_PREFIX + 'start')
async def start(request):
    post = await _read_json_request(request)
    ids = _require_id_list(post)
    log.info(f"Received request to start pending downloads for ids: {ids}")
    status = await dqueue.start_pending(ids)
    return web.Response(text=serializer.encode(status))


COOKIES_PATH = os.path.join(config.STATE_DIR, 'cookies.txt')


def warn_if_cookiefile_shadowed():
    """Warn before an uploaded cookies file displaces an operator-configured one.

    Uploaded cookies deliberately win: the upload exists so cookies can be
    refreshed without restarting the container, and letting YTDL_OPTIONS win
    would leave a visible UI button doing nothing. But set_runtime_override
    writes straight into YTDL_OPTIONS, so the configured path is gone from the
    live config the moment an uploaded file is applied — after that, nothing
    downstream can report the conflict (delete_cookies' has_manual_cookiefile
    check cannot fire once the value has been replaced). This is the only point
    where both are still visible, so it is the only place the warning can be
    issued. Must be called before set_runtime_override. See issue #881, where
    the silence cost the reporter days of debugging.
    """
    configured = config.YTDL_OPTIONS.get('cookiefile')
    if isinstance(configured, str) and configured and configured != COOKIES_PATH:
        log.warning(
            'Uploaded cookies at %s take precedence over the cookiefile configured in '
            'YTDL_OPTIONS (%s), which will not be used. Delete the uploaded cookies from '
            'the UI to go back to the configured file.',
            COOKIES_PATH, configured)


@routes.post(config.URL_PREFIX + 'upload-cookies')
async def upload_cookies(request):
    reader = await request.multipart()
    field = await reader.next()
    if field is None or field.name != 'cookies':
        return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'No cookies file provided'}))

    max_size = 1_000_000  # 1MB limit
    size = 0
    content = bytearray()
    while True:
        chunk = await field.read_chunk()
        if not chunk:
            break
        size += len(chunk)
        if size > max_size:
            return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'Cookie file too large (max 1MB)'}))
        content.extend(chunk)

    if problem := cookie_problem(bytes(content)):
        return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': problem}))

    tmp_cookie_path = f"{COOKIES_PATH}.tmp"
    with open(tmp_cookie_path, 'wb') as f:
        f.write(content.removeprefix(BOM))  # yt-dlp can't read a file that has one
    # Cookies are sensitive auth material; restrict to owner read/write only
    # (the container's default umask would otherwise leave them group/world readable).
    try:
        os.chmod(tmp_cookie_path, 0o600)
    except OSError as exc:
        log.warning(f'Could not restrict permissions on cookies file: {exc}')
    os.replace(tmp_cookie_path, COOKIES_PATH)
    warn_if_cookiefile_shadowed()
    config.set_runtime_override('cookiefile', COOKIES_PATH)
    log.info(f'Cookies file uploaded ({size} bytes)')
    return web.Response(text=serializer.encode({'status': 'ok', 'msg': f'Cookies uploaded ({size} bytes)'}))

@routes.post(config.URL_PREFIX + 'delete-cookies')
async def delete_cookies(request):
    has_uploaded_cookies = os.path.exists(COOKIES_PATH)
    configured_cookiefile = config.YTDL_OPTIONS.get('cookiefile')
    has_manual_cookiefile = isinstance(configured_cookiefile, str) and configured_cookiefile and configured_cookiefile != COOKIES_PATH

    if not has_uploaded_cookies:
        if has_manual_cookiefile:
            return web.Response(
                status=400,
                text=serializer.encode({
                    'status': 'error',
                    'msg': 'Cookies are configured manually via YTDL_OPTIONS (cookiefile). Remove or change that setting manually; UI delete only removes uploaded cookies.'
                })
            )
        return web.Response(status=400, text=serializer.encode({'status': 'error', 'msg': 'No uploaded cookies to delete'}))

    os.remove(COOKIES_PATH)
    config.remove_runtime_override('cookiefile')
    success, msg = config.load_ytdl_options()
    if not success:
        log.error(f'Cookies file deleted, but failed to reload YTDL_OPTIONS: {msg}')
        return web.Response(status=500, text=serializer.encode({'status': 'error', 'msg': f'Cookies file deleted, but failed to reload YTDL_OPTIONS: {msg}'}))

    log.info('Cookies file deleted')
    return web.Response(text=serializer.encode({'status': 'ok'}))

@routes.get(config.URL_PREFIX + 'cookie-status')
async def cookie_status(request):
    configured_cookiefile = config.YTDL_OPTIONS.get('cookiefile')
    has_configured_cookies = isinstance(configured_cookiefile, str) and os.path.exists(configured_cookiefile)
    has_uploaded_cookies = os.path.exists(COOKIES_PATH)
    exists = has_uploaded_cookies or has_configured_cookies
    return web.Response(text=serializer.encode({'status': 'ok', 'has_cookies': exists}))

@routes.get(config.URL_PREFIX + 'history')
async def history(request):
    history = { 'done': [], 'queue': [], 'pending': []}

    # Served from the in-memory queues (like the socket 'all' event) rather
    # than saved_items(), which reloads and re-compacts the on-disk state on
    # every call.
    for _, v in dqueue.queue.items():
        history['queue'].append(v.info)
    for _, v in dqueue.done.items():
        history['done'].append(v.info)
    for _, v in dqueue.pending.items():
        history['pending'].append(v.info)

    log.info("Sending download history")
    return web.Response(text=serializer.encode(history))

async def _emit_connect_finish(sid):
    """The file-system part of the connect events, off the connect-ACK path.

    The socket.io connect ACK is sent only after the ``connect`` handler
    returns, so work awaited there keeps the client on "Connecting...".
    """
    if config.YTDL_OPTIONS_FILE:
        loop = asyncio.get_running_loop()
        options_update = await loop.run_in_executor(None, get_options_update_time)
        await sio.emit('ytdl_options_changed', serializer.encode(options_update), to=sid)

# The sockets opened by each login, closed when it ends.
_session_sockets: dict[str, set[str]] = {}


async def _close_socket(sid):
    eio_sid = sio.manager.eio_sid_from_sid(sid, '/')
    await sio.disconnect(sid)
    if eio_sid is not None:
        await sio.eio.disconnect(eio_sid)


def _close_session_sockets(session):
    for sid in _session_sockets.pop(session.id, ()):
        bg_tasks.create_task(_close_socket(sid), name=f"close_socket_{sid}")


navidrome_importer.sessions.on_end = _close_session_sockets


@sio.event
async def disconnect(sid, reason=None):
    for session_id, sids in list(_session_sockets.items()):
        sids.discard(sid)
        if not sids:
            del _session_sockets[session_id]


@sio.event
async def connect(sid, environ):
    # login_guard has refused requests without a session, but a client can ask
    # to connect again over a transport it opened before logging out.
    request = environ['aiohttp.request']
    session = request.app[GATE].sessions.get(session_cookie(request), touch=False)
    if session is None:
        raise socketio.exceptions.ConnectionRefusedError('Please log in again.')
    _session_sockets.setdefault(session.id, set()).add(sid)
    log.info(f"Client connected: {sid}")
    # Gather + serialize on the event loop: ``dqueue.get()`` iterates the queue
    # dicts and the encoder reads ``DownloadInfo`` objects the progress hooks
    # are updating, so a worker thread risks ``RuntimeError: dictionary changed
    # size during iteration`` (the client would get no ``all`` event). A ~53 KB
    # payload serializes in milliseconds, so this costs nothing on the
    # handshake -- ``_save_dict_async`` serializes on the loop for the same
    # reason. 'all' goes out first: the UI populates its state from it before
    # the finer-grained events that may follow.
    await sio.emit('all', serializer.encode(dqueue.get()), to=sid)
    # Words the type, quality and format columns, for old downloads too.
    await sio.emit('formats', serializer.encode(format_catalog.public_catalog()), to=sid)
    await sio.emit('configuration', serializer.encode(config.frontend_safe()), to=sid)
    # The slower ytdl-options emit must NOT be awaited here: the
    # connect ACK is sent only when this handler returns, so awaiting it
    # would delay the handshake past the engine.io ping window. Dispatch it
    # as a background task (strong-referenced, failures logged) so the ACK
    # goes out immediately.
    bg_tasks.create_task(_emit_connect_finish(sid), name=f"connect_finish_{sid}")

@routes.get(config.URL_PREFIX)
async def index(request):
    response = web.FileResponse(os.path.join(config.BASE_DIR, 'ui/dist/metube/browser/index.html'))
    # It names the scripts of one version, so a kept copy shows the old app after an update.
    response.headers['Cache-Control'] = 'no-cache'
    if 'theme' not in request.cookies:
        response.set_cookie('theme', config.DEFAULT_THEME)
    return response

@routes.get(config.URL_PREFIX + 'robots.txt')
async def robots(request):
    if config.ROBOTS_TXT:
        response = web.FileResponse(os.path.join(config.BASE_DIR, config.ROBOTS_TXT))
    else:
        response = web.Response(
            text="User-agent: *\nDisallow: /download/\nDisallow: /audio_download/\n"
        )
    return response

@routes.get(config.URL_PREFIX + 'version')
async def version(request):
    return web.json_response({
        "yt-dlp": yt_dlp_version,
        "version": os.getenv("METUBE_VERSION", "dev")
    })

_public_handlers = [index, robots]

if config.URL_PREFIX != '/':
    @routes.get('/')
    async def index_redirect_root(request):
        return web.HTTPFound(config.URL_PREFIX)

    @routes.get(config.URL_PREFIX[:-1])
    async def index_redirect_dir(request):
        return web.HTTPFound(config.URL_PREFIX)

    _public_handlers += [index_redirect_root, index_redirect_dir]

# Before the static routes: the UI's one takes every path under the prefix.
navidrome_server.attach(
    app, navidrome_importer, prefix=config.URL_PREFIX, public_handlers=_public_handlers,
    public_files=Path(config.BASE_DIR, 'ui/dist/metube/browser'))

routes.static(config.URL_PREFIX + 'download/', config.DOWNLOAD_DIR, show_index=config.DOWNLOAD_DIRS_INDEXABLE)
routes.static(config.URL_PREFIX + 'audio_download/', config.AUDIO_DOWNLOAD_DIR, show_index=config.DOWNLOAD_DIRS_INDEXABLE)
routes.static(config.URL_PREFIX, os.path.join(config.BASE_DIR, 'ui/dist/metube/browser'))
try:
    app.add_routes(routes)
except ValueError as e:
    if 'ui/dist/metube/browser' in str(e):
        raise RuntimeError('Could not find the frontend UI static assets. Please run `node_modules/.bin/ng build` inside the ui folder') from e
    raise e

async def download_headers(request, response):
    # A response hook, not middleware: a FileResponse picks its Content-Type
    # only as it is prepared.
    if not request.path.startswith((config.URL_PREFIX + 'download/', config.URL_PREFIX + 'audio_download/')):
        return
    response.headers['X-Content-Type-Options'] = 'nosniff'
    # In place of the app's own policy, which would keep a video from playing.
    response.headers.popall('Content-Security-Policy', None)
    if response.status != 304:
        if _sandbox_download(response.content_type):
            response.headers['Content-Security-Policy'] = 'sandbox'
        return
    # A 304 is prepared without a Content-Type, so the type has to come from
    # the file name, as it did for the full response. A browser merges these
    # headers into its cached copy: sandboxing a video here would stop it from
    # playing again. The policy is sent empty rather than left out, since only
    # that clears a 'sandbox' an earlier release put in the cached copy.
    content_type, encoding = mimetypes.guess_file_type(request.path)
    if encoding or not content_type:
        content_type = 'application/octet-stream'
    response.headers['Content-Security-Policy'] = 'sandbox' if _sandbox_download(content_type) else ''

app.on_response_prepare.append(download_headers)

def isAccessLogEnabled():
    if config.ENABLE_ACCESSLOG:
        return access_logger
    else:
        return None

# How long a stop waits for open requests, twice over. Each open page has a socket that only
# ends with it, and Docker kills the app after 10 seconds: before the last imports are saved.
SHUTDOWN_TIMEOUT_S = 2

if __name__ == '__main__':
    logging.getLogger().setLevel(parseLogLevel(config.LOGLEVEL) or logging.INFO)
    # An empty HOST binds every interface on both stacks; print the '*' spelling
    # that selects it rather than a bare ':8081'.
    log.info(f"Listening on {config.HOST or '*'}:{config.PORT}")


    # Auto-detect cookie file on startup
    if os.path.exists(COOKIES_PATH):
        warn_if_cookiefile_shadowed()
        config.set_runtime_override('cookiefile', COOKIES_PATH)
        log.info(f'Cookie file detected at {COOKIES_PATH}')

    if config.HTTPS:
        ssl_context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_context.load_cert_chain(certfile=config.CERTFILE, keyfile=config.KEYFILE)
        web.run_app(app, host=config.HOST, port=config.PORT, ssl_context=ssl_context, access_log=isAccessLogEnabled(),
                    shutdown_timeout=SHUTDOWN_TIMEOUT_S)
    else:
        web.run_app(app, host=config.HOST, port=config.PORT, access_log=isAccessLogEnabled(),
                    shutdown_timeout=SHUTDOWN_TIMEOUT_S)
    if _RESTART_FOR_UPDATE:
        sys.exit(42)
