"""One person at a time uses the importer; everybody else sees who that is."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from navidrome.imports import ImportStore
from navidrome.security import ApiError
from navidrome.sessions import Session

IDLE_S = 30 * 60


def _same_person(a: Session, b: Session) -> bool:
    return a.creds.username.casefold() == b.creds.username.casefold()


class ImportTurn:
    """Belongs to a user, not a browser: nobody is locked out by their own phone.

    It ends when they finish or log out, or after ``IDLE_S`` without using the importer.
    A running match or search counts as using it.
    """

    def __init__(self, imports: ImportStore, clock: Callable[[], float] = time.monotonic) -> None:
        self._imports = imports
        self._clock = clock
        self._session: Session | None = None
        self._last_used = 0.0

    def holder(self) -> Session | None:
        session = self._session
        if session is None:
            return None
        user = session.creds.username
        # Nobody may have asked while a long search was running.
        self._last_used = max(self._last_used, self._imports.last_change(user))
        if session.closed:
            self._session = None
        elif self._imports.busy(user):
            self._last_used = self._clock()
        elif self._clock() - self._last_used > IDLE_S:
            self._session = None
        return self._session

    def take(self, session: Session) -> None:
        """Start or continue the session user's turn; refused during somebody else's."""
        holder = self.holder()
        if holder is not None and not _same_person(holder, session):
            raise ApiError(
                409,
                f"{holder.creds.username} is using the importer right now. "
                "You can go on when they finish.",
            )
        self._session = session
        self._last_used = self._clock()

    def touch(self, session: Session) -> None:
        """Keep the turn if it is this user's. Never takes it."""
        holder = self.holder()
        if holder is not None and _same_person(holder, session):
            self.take(session)

    def finish(self, session: Session) -> None:
        holder = self.holder()
        if holder is not None and _same_person(holder, session):
            self._imports.cancel(session.creds.username)  # on all of their devices
            self._session = None

    def to_public(self, session: Session) -> dict[str, Any]:
        holder = self.holder()
        return {
            "holder": holder.creds.username if holder else None,
            "mine": holder is not None and _same_person(holder, session),
        }
