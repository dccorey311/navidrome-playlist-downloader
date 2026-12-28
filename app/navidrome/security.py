"""Login in front of the whole server: session and CSRF checks, cookies, security headers."""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from pathlib import Path

from aiohttp import web
from aiohttp.typedefs import Handler
from pydantic import ValidationError

from navidrome.sessions import Session, SessionStore
from navidrome.subsonic import (
    ERROR_NOT_AUTHORIZED,
    ERROR_NOT_FOUND,
    ERROR_WRONG_CREDENTIALS,
    NavidromeUnavailable,
    SubsonicError,
)

log = logging.getLogger(__name__)

MAX_API_BODY_BYTES = 256 * 1024
# The other routes take a cookies file of up to 1 MB, wrapped in a form.
MAX_BODY_BYTES = 1_100_000
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Angular adds each component's styles to the page as <style> elements.
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; font-src 'self'; object-src 'none'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}
HSTS = "max-age=31536000"

SESSION = web.RequestKey("session", Session)


class ApiError(Exception):
    """A refusal, answered as ``{"error": message}``. The message is user-facing."""

    def __init__(self, status: int, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers


# --- the request ------------------------------------------------------------------------


def is_https(request: web.Request) -> bool:
    """Whether the browser's side of the connection is HTTPS, also behind a proxy."""
    forwarded = request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    return request.scheme == "https" or forwarded == "https"


def client_ip(request: web.Request, trusted_header: str) -> str:
    """The real client IP: from ``trusted_header`` (set by Cloudflare) when configured."""
    if trusted_header:
        value = request.headers.get(trusted_header, "").split(",")[0].strip()
        try:
            return str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return request.remote or "unknown"


# --- the session cookie -----------------------------------------------------------------


def cookie_name(request: web.Request) -> str:
    # Browsers accept a __Host- cookie only over HTTPS.
    return "__Host-npi_session" if is_https(request) else "npi_session"


def session_cookie(request: web.Request) -> str | None:
    return request.cookies.get(cookie_name(request))


def set_session_cookie(request: web.Request, response: web.Response, session: Session) -> None:
    response.set_cookie(
        cookie_name(request),
        session.id,
        httponly=True,
        secure=is_https(request),
        samesite="Strict",
        path="/",
    )


def delete_session_cookie(request: web.Request, response: web.Response) -> None:
    response.del_cookie(
        cookie_name(request),
        httponly=True,
        secure=is_https(request),
        samesite="Strict",
        path="/",
    )


# --- the gate ---------------------------------------------------------------------------


@dataclass(slots=True)
class Gate:
    """Lets a request through only with a valid session, unless its route is public.

    Deny by default: a route added later is protected until it is listed as public.
    """

    sessions: SessionStore
    api_prefix: str
    socket_path: str
    public_handlers: set[Handler]
    # What an open page asks for by itself.
    polled_handlers: set[Handler]
    public_files: Path | None = None

    def is_public(self, request: web.Request) -> bool:
        route = request.match_info.route
        if route.handler in self.public_handlers:
            return True
        resource = route.resource
        return (
            self.public_files is not None
            and isinstance(resource, web.StaticResource)
            and resource.get_info()["directory"] == self.public_files
        )

    def check(self, request: web.Request) -> None:
        limit = MAX_API_BODY_BYTES if request.path.startswith(self.api_prefix) else MAX_BODY_BYTES
        if (request.content_length or 0) > limit:
            raise ApiError(413, "Request body too large.")
        if self.is_public(request):
            return
        # An open page polls or reconnects its socket by itself, which must not
        # keep an abandoned session alive.
        is_socket = request.path.startswith(self.socket_path)
        polled = is_socket or request.match_info.route.handler in self.polled_handlers
        session = self.sessions.get(session_cookie(request), touch=not polled)
        if session is None:
            raise ApiError(401, "Your session has expired. Please log in again.")
        # Nothing a client sends over the socket changes anything.
        if (
            request.method not in SAFE_METHODS
            and not is_socket
            and not session.check_csrf(request.headers.get(CSRF_HEADER))
        ):
            raise ApiError(403, "Security token missing or invalid. Reload the page.")
        request[SESSION] = session


GATE = web.AppKey("gate", Gate)


@web.middleware
async def login_guard(request: web.Request, handler: Handler) -> web.StreamResponse:
    gate = request.app[GATE]
    try:
        gate.check(request)
        return await handler(request)
    except web.HTTPException as exc:
        if exc.status >= 400 and request.path.startswith(gate.api_prefix):
            return _error(exc.status, exc.reason)
        raise
    except ApiError as exc:
        return _error(exc.status, exc.message, exc.headers)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e["loc"]) for e in exc.errors()} - {""})
        detail = f" ({', '.join(fields)})" if fields else ""
        return _error(422, f"Invalid input{detail}.")
    except NavidromeUnavailable:
        return _error(503, "Navidrome is unreachable right now. Try again in a moment.")
    except SubsonicError as exc:
        if exc.code == ERROR_WRONG_CREDENTIALS:
            session = request.get(SESSION)
            if session is not None:
                gate.sessions.destroy(session.id)
            return _error(401, "Navidrome no longer accepts your login. Please log in again.")
        if exc.code == ERROR_NOT_AUTHORIZED:
            return _error(403, "Navidrome says you aren't allowed to do that.")
        if exc.code == ERROR_NOT_FOUND:
            return _error(404, "Not found in Navidrome.")
        log.warning("Navidrome reported error %s", exc.code)
        return _error(502, f"Navidrome reported an error: {exc.message}")


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response({"error": message}, status=status, headers=headers)


async def add_security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """An ``on_response_prepare`` hook, so files and refusals get the headers too."""
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    if is_https(request):
        response.headers["Strict-Transport-Security"] = HSTS
    response.headers.setdefault("Content-Security-Policy", CSP)
    gate = request.app[GATE]
    if request.path.startswith(gate.api_prefix):
        response.headers.setdefault("Cache-Control", "no-store")
    elif not gate.is_public(request):
        # A CDN such as Cloudflare keeps media and images by default, and would
        # then hand a downloaded song to someone without a session.
        response.headers.setdefault("Cache-Control", "private, no-cache")
