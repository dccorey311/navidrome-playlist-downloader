"""One person at a time uses the importer, and everybody sees who."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient

from navidrome.api import SERVICES
from navidrome.imports import ImportStore
from navidrome.providers.base import SourcePlaylist, SourceTrack
from navidrome.security import ApiError
from navidrome.sessions import SessionStore
from navidrome.subsonic import Credentials
from navidrome.turn import IDLE_S, ImportTurn
from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http
from tests.test_navidrome_api import (
    SP_URL,
    FakeProvider,
    login,
    make_settings,
    serve,
    wait_for_job,
)

FREE = {"holder": None, "mine": False}


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def imports() -> ImportStore:
    return ImportStore()


@pytest.fixture
def turn(imports: ImportStore, clock: Clock) -> ImportTurn:
    return ImportTurn(imports, clock)


@pytest.fixture
def sessions() -> SessionStore:
    return SessionStore(7200)


def creds(name: str) -> Credentials:
    return Credentials(name, "salt", "token")


# --- the rules --------------------------------------------------------------------------


def test_the_second_person_waits_until_the_first_finishes(turn, sessions):
    alice, bob = sessions.create(creds("alice")), sessions.create(creds("bob"))
    assert turn.to_public(bob) == FREE
    turn.take(alice)
    turn.take(alice)
    assert turn.to_public(alice) == {"holder": "alice", "mine": True}
    assert turn.to_public(bob) == {"holder": "alice", "mine": False}
    with pytest.raises(ApiError, match="alice is using the importer") as refused:
        turn.take(bob)
    assert refused.value.status == 409
    turn.finish(bob)  # not Bob's to end
    assert turn.to_public(alice)["mine"]
    turn.finish(alice)
    turn.take(bob)
    assert turn.to_public(alice) == {"holder": "bob", "mine": False}


def test_it_ends_after_the_idle_limit(turn, sessions, clock):
    alice, bob = sessions.create(creds("alice")), sessions.create(creds("bob"))
    turn.take(alice)
    clock.now += IDLE_S - 1
    turn.touch(alice)
    clock.now += IDLE_S - 1
    turn.touch(bob)  # somebody else looking on keeps nothing
    assert turn.to_public(bob)["holder"] == "alice"
    clock.now += 2
    assert turn.to_public(bob) == FREE
    turn.touch(alice)  # too late, and only an action takes it anew
    assert turn.to_public(alice) == FREE


async def test_running_work_keeps_it(turn, imports, sessions, clock, monkeypatch):
    alice, bob = sessions.create(creds("alice")), sessions.create(creds("bob"))
    turn.take(alice)
    monkeypatch.setattr(imports, "busy", lambda user: user == "alice")
    clock.now += IDLE_S * 5
    assert turn.to_public(bob)["holder"] == "alice"
    monkeypatch.undo()
    clock.now += IDLE_S - 1
    assert turn.to_public(bob)["holder"] == "alice"
    clock.now += 2
    assert turn.to_public(bob) == FREE


def test_it_ends_with_the_login_but_not_on_another_device(turn, sessions):
    pc, phone = sessions.create(creds("alice")), sessions.create(creds("Alice"))
    turn.take(pc)
    turn.take(phone)
    sessions.destroy(pc.id)
    assert turn.to_public(phone)["mine"]
    sessions.destroy(phone.id)
    assert turn.to_public(sessions.create(creds("bob"))) == FREE


def test_logging_out_on_the_device_used_last_leaves_it_to_the_other(turn, sessions):
    pc, phone = sessions.create(creds("alice")), sessions.create(creds("alice"))
    bob = sessions.create(creds("bob"))
    turn.take(pc)
    turn.take(phone)
    sessions.destroy(phone.id)
    assert turn.to_public(pc)["mine"]
    with pytest.raises(ApiError, match="alice is using the importer"):
        turn.take(bob)
    sessions.destroy(pc.id)
    turn.take(bob)
    assert turn.to_public(bob)["mine"]


# --- over HTTP --------------------------------------------------------------------------


@asynccontextmanager
async def two_people() -> AsyncIterator[tuple[Http, dict, Http, dict, AsyncMock]]:
    nav = FakeNavidrome()
    nav.add_song("One", "Band")
    provider = FakeProvider(SourcePlaylist("Mix", [SourceTrack("One", ["Band"], None, 200_000)]))
    queue = AsyncMock()
    async with serve(make_settings(), nav, provider, queue) as a:
        b = Http(TestClient(a.raw.server))
        yield (
            a, {"X-CSRF-Token": await login(a)},
            b, {"X-CSRF-Token": await login(b, "bob", "hunter2")},
            queue,
        )
        await b.raw.session.close()


async def test_only_one_person_can_import():
    async with two_people() as (alice, a, bob, b, queue):
        assert (await bob.get("/api/importer")).json() == FREE
        job = (await alice.post("/api/import", json={"url": SP_URL}, headers=a)).json()["id"]
        await wait_for_job(alice, job)
        assert (await bob.get("/api/importer")).json() == {"holder": "alice", "mine": False}
        assert (await alice.get("/api/importer")).json() == {"holder": "alice", "mine": True}
        refused = await bob.post("/api/import", json={"url": SP_URL}, headers=b)
        assert refused.status == 409 and "alice is using" in refused.json()["error"]
        await bob.request("DELETE", "/api/importer", headers=b)
        assert (await bob.get("/api/importer")).json()["holder"] == "alice"

        reply = await alice.request("DELETE", "/api/importer", headers=a)
        assert reply.json() == FREE
        assert (await bob.post("/api/import", json={"url": SP_URL}, headers=b)).status == 200

        # Alice's review outlives her turn, but waits for Bob's.
        assert (await alice.get(f"/api/import/{job}")).json()["state"] == "done"
        create = {"name": "Mix", "song_ids": ["s1"]}
        download = {"songs": [{"index": 0, "video_id": "x"}]}
        for action, body in (
            ("create", create), ("check-again", {}), ("search", {"rows": [0]}),
            ("download", download),
        ):
            reply = await alice.post(f"/api/import/{job}/{action}", json=body, headers=a)
            assert reply.status == 409, action
        assert queue.await_count == 0
        await bob.post("/api/logout", json={}, headers=b)
        reply = await alice.post(f"/api/import/{job}/create", json=create, headers=a)
        assert reply.status == 200


async def test_looking_who_it_is_keeps_nobody_logged_in():
    async with two_people() as (alice, a, bob, _b, _queue):
        await alice.post("/api/import", json={"url": SP_URL}, headers=a)
        sessions = bob.raw.server.app[SERVICES].sessions
        before = {s.id: s.last_seen for s in sessions._sessions.values()}
        await asyncio.sleep(0.05)
        await alice.get("/api/importer")
        await bob.get("/api/importer")
        assert {s.id: s.last_seen for s in sessions._sessions.values()} == before
        await alice.post("/api/importer", json={}, headers=a)  # ticking songs does
        assert {s.id: s.last_seen for s in sessions._sessions.values()} != before


async def test_finishing_stops_a_running_import():
    class Slow:
        async def fetch(self, _ref, _max):
            await asyncio.sleep(60)

    async with serve(make_settings(), FakeNavidrome(), Slow()) as client:
        h = {"X-CSRF-Token": await login(client)}
        job = (await client.post("/api/import", json={"url": SP_URL}, headers=h)).json()["id"]
        await asyncio.sleep(0.05)
        await client.request("DELETE", "/api/importer", headers=h)
        assert (await wait_for_job(client, job))["state"] == "error"
        assert (await client.get("/api/importer")).json() == FREE
