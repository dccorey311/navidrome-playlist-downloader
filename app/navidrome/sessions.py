"""In-memory server-side sessions and login rate limiting."""

from __future__ import annotations

import hmac
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from navidrome.subsonic import Credentials


@dataclass(slots=True)
class Session:
    id: str
    creds: Credentials
    csrf_token: str
    last_seen: float
    closed: bool = False

    def check_csrf(self, token: str | None) -> bool:
        return bool(token) and hmac.compare_digest(self.csrf_token, token or "")

    def close(self) -> None:
        self.closed = True


class SessionStore:
    """Sessions keyed by a random 256-bit ID with idle expiry. Holds no passwords."""

    def __init__(self, ttl_seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._sessions: dict[str, Session] = {}
        # Called with every session that ends: logged out, expired or refused by Navidrome.
        self.on_end: Callable[[Session], None] | None = None
        # Whether work is going on for the user of a session, who then stays logged in.
        self.is_busy: Callable[[Session], bool] = lambda _session: False

    def create(self, creds: Credentials) -> Session:
        session = Session(
            id=secrets.token_urlsafe(32),
            creds=creds,
            csrf_token=secrets.token_urlsafe(32),
            last_seen=self._clock(),
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str | None, *, touch: bool = True) -> Session | None:
        """The live session with this ID. Unless *touch* is off, this counts as using it."""
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        now = self._clock()
        if self._expired(session):
            self.destroy(session_id)
            return None
        if touch:
            session.last_seen = now
        return session

    def destroy(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is not None:
            session.close()
            if self.on_end is not None:
                self.on_end(session)

    def _expired(self, session: Session) -> bool:
        now = self._clock()
        if now - session.last_seen > self._ttl and self.is_busy(session):
            session.last_seen = now
        return now - session.last_seen > self._ttl

    def of(self, username: str) -> list[Session]:
        user = username.casefold()
        return [s for s in self._sessions.values() if s.creds.username.casefold() == user]

    def purge_expired(self) -> int:
        expired = [sid for sid, session in self._sessions.items() if self._expired(session)]
        for sid in expired:
            self.destroy(sid)
        return len(expired)

    def __len__(self) -> int:
        return len(self._sessions)


class LoginRateLimiter:
    """Allows ``max_failures`` failed logins per IP per window, then locks the IP out."""

    MAX_TRACKED_IPS = 10_000

    def __init__(
        self,
        max_failures: int,
        window_seconds: int,
        lockout_seconds: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max = max_failures
        self._window = window_seconds
        self._lockout = lockout_seconds
        self._clock = clock
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def retry_after(self, ip: str) -> int:
        """Seconds until ``ip`` may try again; 0 if it is not locked out."""
        until = self._locked_until.get(ip)
        if until is None:
            return 0
        remaining = until - self._clock()
        if remaining <= 0:
            del self._locked_until[ip]
            return 0
        return int(remaining) + 1

    def record_failure(self, ip: str) -> None:
        now = self._clock()
        if ip not in self._failures and len(self._failures) >= self.MAX_TRACKED_IPS:
            self._prune(now)
        attempts = self._failures.setdefault(ip, deque())
        attempts.append(now)
        while attempts and now - attempts[0] > self._window:
            attempts.popleft()
        if len(attempts) >= self._max:
            self._locked_until[ip] = now + self._lockout
            attempts.clear()

    def record_success(self, ip: str) -> None:
        self._failures.pop(ip, None)

    def _prune(self, now: float) -> None:
        stale = [ip for ip, q in self._failures.items() if not q or now - q[-1] > self._window]
        for ip in stale:
            del self._failures[ip]
        if len(self._failures) >= self.MAX_TRACKED_IPS:
            self._failures.clear()
