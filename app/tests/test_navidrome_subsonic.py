from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

import httpx
import pytest

from navidrome.subsonic import (
    Credentials,
    NavidromeUnavailable,
    SubsonicClient,
    SubsonicError,
    make_token,
)
from tests.fake_navidrome import FakeNavidrome


def creds(user: str = "alice", password: str = "secret") -> Credentials:
    salt, token = make_token(password)
    return Credentials(user, salt, token)


@pytest.fixture
def nav() -> FakeNavidrome:
    return FakeNavidrome()


@pytest.fixture
async def client(nav: FakeNavidrome) -> AsyncIterator[SubsonicClient]:
    async with httpx.AsyncClient(transport=nav.transport) as http:
        yield SubsonicClient("http://navidrome:4533", http, backoff_s=0)


def test_make_token() -> None:
    salt, token = make_token("pw", "abc")
    assert (salt, token) == ("abc", hashlib.md5(b"pwabc").hexdigest())
    salt1, _ = make_token("pw")
    salt2, _ = make_token("pw")
    assert salt1 != salt2 and len(salt1) == 16


@pytest.mark.anyio
async def test_ping_sends_token_auth(client: SubsonicClient, nav: FakeNavidrome) -> None:
    await client.ping(creds())
    endpoint, params = nav.calls[-1]
    sent = dict(params)
    assert endpoint == "ping"
    assert sent["v"] == "1.16.1" and sent["c"] == "playlist-importer" and sent["f"] == "json"
    assert "p" not in sent and "secret" not in str(params)


@pytest.mark.anyio
async def test_wrong_password(client: SubsonicClient) -> None:
    with pytest.raises(SubsonicError) as info:
        await client.ping(creds(password="nope"))
    assert info.value.code == 40


@pytest.mark.anyio
async def test_all_songs_maps_songs(client: SubsonicClient, nav: FakeNavidrome) -> None:
    assert await client.all_songs(creds()) == []
    nav.add_song("Get Lucky", "Daft Punk", "Random Access Memories", 248)
    nav.calls.clear()
    songs = await client.all_songs(creds())
    assert [(s.title, s.artist, s.duration_s) for s in songs] == [("Get Lucky", "Daft Punk", 248)]
    sent = dict(nav.calls[0][1])
    assert sent["query"] == '""' and sent["artistCount"] == "0" and sent["albumCount"] == "0"


@pytest.mark.anyio
@pytest.mark.parametrize("count", [499, 500, 501, 2500, 2750])
@pytest.mark.parametrize("page_limit", [10_000, 100])
async def test_all_songs_reads_every_page(
    client: SubsonicClient, nav: FakeNavidrome, count: int, page_limit: int
) -> None:
    nav.page_limit = page_limit
    ids = [nav.add_song(f"T{i}", "A") for i in range(count)]
    assert [song.id for song in await client.all_songs(creds())] == ids


@pytest.mark.anyio
async def test_create_playlist_posts_repeated_song_ids(
    client: SubsonicClient, nav: FakeNavidrome
) -> None:
    ids = [nav.add_song(f"T{i}", "A") for i in range(3)]
    created = await client.create_playlist(creds(), [ids[2], ids[0], ids[1]], name="Mix")
    assert created is not None
    assert nav.playlists[created["id"]]["songs"] == [ids[2], ids[0], ids[1]]
    endpoint, params = nav.calls[-1]
    assert endpoint == "createPlaylist"
    assert [v for k, v in params if k == "songId"] == [ids[2], ids[0], ids[1]]


@pytest.mark.anyio
async def test_post_keeps_credentials_out_of_url() -> None:
    seen: list[httpx.Request] = []
    nav = FakeNavidrome()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return nav.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = SubsonicClient("http://nd", http, backoff_s=0)
        await client.create_playlist(creds(), [], name="x")
    assert "t=" not in str(seen[0].url) and seen[0].method == "POST"


@pytest.mark.anyio
async def test_update_and_delete(client: SubsonicClient, nav: FakeNavidrome) -> None:
    ids = [nav.add_song(f"T{i}", "A") for i in range(3)]
    pid = nav.add_playlist("alice", "Old", ids)
    c = creds()
    await client.update_playlist(c, pid, name="New", public=True, remove_indexes=[0, 2])
    assert nav.playlists[pid]["name"] == "New" and nav.playlists[pid]["public"] is True
    assert nav.playlists[pid]["songs"] == [ids[1]]
    await client.delete_playlist(c, pid)
    assert pid not in nav.playlists


@pytest.mark.anyio
async def test_retries_transient_errors(client: SubsonicClient, nav: FakeNavidrome) -> None:
    nav.fail_next = 2
    await client.ping(creds())
    assert nav.fail_next == 0


@pytest.mark.anyio
async def test_gives_up_when_down(client: SubsonicClient, nav: FakeNavidrome) -> None:
    nav.down = True
    with pytest.raises(NavidromeUnavailable):
        await client.ping(creds())


@pytest.mark.anyio
async def test_non_json_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>proxy error</html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(NavidromeUnavailable):
            await SubsonicClient("http://nd", http, backoff_s=0).ping(creds())


@pytest.mark.parametrize("status", [502, 504])
async def test_a_write_that_a_gateway_lost_sight_of_is_not_repeated(nav, status) -> None:
    for title in ("One", "Two", "Three"):
        nav.add_song(title, "Band")
    playlist = nav.add_playlist("alice", "Mix", ["s1", "s2", "s3"])

    def gateway(request: httpx.Request) -> httpx.Response:
        nav.handle(request)
        return httpx.Response(status, text="Bad gateway")

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as http:
        client = SubsonicClient("http://navidrome:4533", http, backoff_s=0)
        with pytest.raises(NavidromeUnavailable):
            await client.update_playlist(creds(), playlist, remove_indexes=[0])
    assert nav.playlists[playlist]["songs"] == ["s2", "s3"]
