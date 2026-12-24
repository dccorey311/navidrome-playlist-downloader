from __future__ import annotations

from navidrome.sessions import LoginRateLimiter, SessionStore
from navidrome.subsonic import Credentials


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_session_ids_are_random_and_store_no_password() -> None:
    store = SessionStore(60)
    a = store.create(Credentials("alice", "salt", "tok"))
    b = store.create(Credentials("alice", "salt", "tok"))
    assert a.id != b.id and len(a.id) >= 43  # 32 random bytes, base64url
    assert not hasattr(a.creds, "password")


def test_idle_expiry_and_sliding_window() -> None:
    clock = Clock()
    store = SessionStore(60, clock)
    s = store.create(Credentials("alice", "s", "t"))
    clock.now += 50
    assert store.get(s.id) is s
    clock.now += 50
    assert store.get(s.id) is s  # touched 50s ago
    clock.now += 61
    assert store.get(s.id) is None
    assert len(store) == 0


def test_purge_and_destroy() -> None:
    clock = Clock()
    store = SessionStore(60, clock)
    s1 = store.create(Credentials("a", "s", "t"))
    store.create(Credentials("b", "s", "t"))
    store.destroy(s1.id)
    assert store.get(s1.id) is None
    clock.now += 61
    assert store.purge_expired() == 1


def test_csrf_check() -> None:
    s = SessionStore(60).create(Credentials("a", "s", "t"))
    assert s.check_csrf(s.csrf_token)
    assert not s.check_csrf(None)
    assert not s.check_csrf("wrong")


def test_rate_limiter_locks_after_failures() -> None:
    clock = Clock()
    limiter = LoginRateLimiter(5, 600, 900, clock)
    for _ in range(4):
        limiter.record_failure("1.2.3.4")
    assert limiter.retry_after("1.2.3.4") == 0
    limiter.record_failure("1.2.3.4")
    assert limiter.retry_after("1.2.3.4") > 0
    assert limiter.retry_after("5.6.7.8") == 0
    clock.now += 901
    assert limiter.retry_after("1.2.3.4") == 0


def test_rate_limiter_window_slides() -> None:
    clock = Clock()
    limiter = LoginRateLimiter(3, 600, 900, clock)
    limiter.record_failure("ip")
    limiter.record_failure("ip")
    clock.now += 601
    limiter.record_failure("ip")
    assert limiter.retry_after("ip") == 0


def test_success_resets_failures() -> None:
    limiter = LoginRateLimiter(2, 600, 900, Clock())
    limiter.record_failure("ip")
    limiter.record_success("ip")
    limiter.record_failure("ip")
    assert limiter.retry_after("ip") == 0
