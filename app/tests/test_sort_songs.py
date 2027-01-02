"""beets/sort_songs.py, which runs on the server next to the app, with a stand-in for beets."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest
from mutagen.id3 import ID3

from tests.test_song_check import check, needs_ffmpeg, parts, song  # noqa: F401

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("sort_songs", ROOT / "beets/sort_songs.py")
sort_songs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sort_songs)

pytestmark = needs_ffmpeg
STEPS = ["before the copy", "half a copy", "copied", "before the database", "lyrics"]


class Server:
    """A download folder, a library and beets."""

    def __init__(self, folder: Path, make) -> None:
        self.make = make
        self.downloads, self.library = folder / "Review", folder / "Library"
        self.downloads.mkdir()
        self.library.mkdir()
        self.state = folder / "beets.json"
        self.tell()
        self.log: list[str] = []
        self.restart()

    def restart(self) -> None:
        fake = Path(__file__).with_name("fake_beet.py")
        self.sorter = sort_songs.Sorter(
            self.downloads, self.library, [sys.executable, str(fake), str(self.state)], self.log.append)

    def tell(self, **more) -> None:
        known = json.loads(self.state.read_text("utf-8")) if self.state.exists() else {}
        self.state.write_text(json.dumps({**known, "library": str(self.library), **more}), "utf-8")

    def put(self, name="a.mp3", *pictures, **tags) -> Path:
        path = self.downloads / name
        path.parent.mkdir(exist_ok=True)
        self.make(*pictures, **tags).replace(path)
        return path

    def reset(self) -> None:
        """As if nothing had been sorted yet."""
        for name in self.listed():
            (self.library / name).unlink()
        sort_songs.shutil.rmtree(self.downloads / ".held", ignore_errors=True)
        self.tell(songs={})
        self.restart()

    def run(self) -> bool:
        return self.sorter.once()

    def songs(self) -> list[str]:
        return sorted(p.relative_to(self.library).as_posix() for p in self.library.rglob("*") if p.is_file())

    def listed(self) -> list[str]:
        known = json.loads(self.state.read_text("utf-8")).get("songs", {})
        return sorted(Path(s[0]).relative_to(self.library).as_posix() for s in known.values())

    def held(self) -> dict[str, str]:
        notes = [json.loads(p.read_text("utf-8")) for p in (self.downloads / ".held").glob("*.json")]
        assert all((self.downloads / ".held" / note["kept_as"]).exists() for note in notes)
        return {note["kept_as"]: note["reason"] for note in notes}

    def left(self) -> list[str]:
        """Everything that is still waiting, also out of sight."""
        return [p.name for p in self.downloads.rglob("*") if p.is_file() and ".held" not in p.parts]


@pytest.fixture
def server(tmp_path, song, monkeypatch) -> Server:  # noqa: F811
    monkeypatch.setattr(sort_songs, "QUIET_S", 0)
    return Server(tmp_path, song)


ONE = "Ana/Singles/Ana - Song.mp3"


def test_a_good_song_is_sorted_with_its_lyrics(server):
    server.put()
    assert server.run() is True
    assert server.songs() == server.listed() == [ONE]
    assert ID3(server.library / ONE).getall("USLT")
    assert server.left() == [] and server.held() == {}
    assert server.run() is False


def test_songs_that_must_not_get_in_are_held_with_the_reason(server):
    server.put("no album.mp3", album=None)
    server.put("wide.mp3", "wide")
    server.put("text.mp3").write_bytes(b"not a song")
    server.put("good.mp3")
    assert server.run() is True
    assert server.songs() == [ONE]
    held = server.held()
    assert "no album" in held["no album.mp3"] and "square" in held["wide.mp3"]
    assert "tags" in held["text.mp3"]
    # Nothing is tried over and over.
    assert server.left() == [] and server.run() is False


@pytest.mark.parametrize("tags, pictures", [
    ({}, ["square"]), ({}, ["almost"]), ({}, ["wide"]), ({}, ["small"]), ({}, ["old"]),
    ({}, ["square", "square"]), ({"title": None}, []), ({"artist": " "}, []),
    ({"album": "[Unknown Album]"}, []), ({"album": "Unknown Pleasures"}, []), ({"album": "\u200b"}, []),
])
def test_it_judges_like_the_app(song, tags, pictures):  # noqa: F811
    path = song(*pictures, **tags)
    ffmpeg = sort_songs.shutil.which("ffmpeg")
    assert sort_songs.problem_with(path, ffmpeg) == check(path)


def test_a_song_that_was_cut_off_is_held(server, song):  # noqa: F811
    path = server.put()
    data = path.read_bytes()
    path.write_bytes(data[: len(data) - 64_000])
    server.run()
    assert "a part is missing" in server.held()["a.mp3"] and server.songs() == []


@pytest.mark.parametrize("step", STEPS)
def test_a_power_cut_loses_and_doubles_nothing(server, step):
    server.put()
    server.tell(kill=step)
    try:
        server.run()
    except sort_songs.BeetsFailed:
        assert step != "lyrics"
    server.restart()
    server.run()
    assert server.songs() == server.listed() == [ONE]
    assert server.left() == [] and server.held() == {}


@pytest.mark.parametrize("written", ["", '{"name": "a.m'])
def test_a_power_cut_while_a_song_is_taken_does_not_stop_the_sorting(server, written):
    server.put()
    folder = server.downloads / ".sorting/1-x"
    folder.mkdir(parents=True)
    (folder / "song.json").write_text(written)
    assert server.run() is True
    assert server.songs() == [ONE] and server.left() == []


@pytest.mark.parametrize("tags, arrives", [
    ({}, True), ({"album": None}, False), ({"renamed": True}, False)])
def test_a_stop_at_any_step_changes_nothing_about_the_end(server, monkeypatch, tags, arrives):
    """The script itself is stopped, after each file that it moves and each call of beets."""
    server.sorter.ffmpeg = None
    other = server.library / "theirs.mp3"  # beets doesn't know it
    album = tags.get("album", "Album")
    server.make(album=album).replace(other)
    with open(other, "ab") as file:
        file.write(b"another copy")
    if "renamed" in tags:
        server.tell(rename="Song (Live)")
    step, left = 0, 0

    def counted(real):
        def call(*args, **kwargs):
            nonlocal left
            result = real(*args, **kwargs)
            left -= 1
            if left == 0:
                raise KeyboardInterrupt
            return result
        return call

    while left <= 0:  # until a run has fewer steps
        step += 1
        server.put(album=album)
        with monkeypatch.context() as patch, contextlib.suppress(KeyboardInterrupt):
            left = step
            patch.setattr(sort_songs.os, "replace", counted(sort_songs.os.replace))
            patch.setattr(server.sorter, "_beet", counted(server.sorter._beet))
            server.run()
        server.restart()
        server.sorter.ffmpeg = None
        server.run()
        assert other.exists(), step
        assert server.left() == [], step
        arrived = [name for name in server.songs() if name != other.name]
        assert server.listed() == arrived == ([ONE] if arrives else []), step
        assert list(server.held()) == ([] if arrives else ["a.mp3"]), step
        if arrives:
            assert ID3(server.library / ONE).getall("USLT"), step
        server.reset()
    assert step > 4


def test_a_song_that_is_there_already_is_not_doubled(server):
    server.put(title="One Kiss", artist="Calvin Harris, Dua Lipa")
    server.run()
    server.put("b.mp3", title="One Kiss", artist="Calvin Harris & Dua Lipa", album="Hits")
    server.put("live.mp3", title="One Kiss", artist="Calvin Harris, Dua Lipa", album="Live at Home")
    server.put("other.mp3", title="One Kiss", artist="Calvin Harris")
    server.run()
    assert list(server.held()) == ["b.mp3"]
    assert "in your library already: " in server.held()["b.mp3"]
    assert len(server.songs()) == 3


@pytest.mark.parametrize("one, other, same", [
    ("तेरा", "तेरी", False), ("รัก", "รก", False), ("Café", "Cafe\u0301", True), ("I ❤️ U", "i ❤ u", True),
    ("Don't Stop", "DON’T STOP!", True), ("7/11", "711", False),
])
def test_which_titles_are_the_same(one, other, same):
    assert (sort_songs.song_key(one, "Ana") == sort_songs.song_key(other, "Ana")) is same


def test_a_song_whose_file_was_deleted_can_come_back(server):
    server.put()
    server.put("b.mp3", title="Other")
    server.run()
    (server.library / ONE).unlink()
    server.put()
    server.run()
    assert ONE in server.songs() and server.listed() == server.songs()


def test_the_newest_song_can_come_back_too(server):
    """beets gives the next song the number of the newest one, once that is forgotten."""
    for name, title in (("b.mp3", "Other"), ("a.mp3", "Song")):
        server.put(name, title=title)
        server.run()
    (server.library / ONE).unlink()
    server.put()
    assert server.run() is True
    assert ONE in server.songs() and server.listed() == server.songs()
    assert server.left() == [] and server.held() == {}


def test_an_absent_library_disk_makes_beets_forget_nothing(server):
    server.put()
    server.run()
    (server.library / ONE).unlink()
    server.put()
    server.run()
    assert not any(call[0] == "remove" for call in json.loads(server.state.read_text())["calls"])


def test_what_beets_renames_is_taken_back(server):
    server.tell(rename="Song (Live)")
    server.put()
    assert server.run() is False
    assert "changed its name" in server.held()["a.mp3"]
    assert server.songs() == server.listed() == []


def test_when_beets_fails_the_song_waits_and_then_makes_way(server):
    server.tell(fail="import")
    server.put()
    for _ in range(2):
        with pytest.raises(sort_songs.BeetsFailed):
            server.run()
        assert server.held() == {} and "a.mp3" in server.left()
    server.run()
    assert "database is locked" in server.held()["a.mp3"]
    server.tell(fail="lyrics")
    server.put("b.mp3")
    assert server.run() is True and server.songs() == [ONE]


def test_a_song_that_cannot_be_checked_does_not_block_the_others(server, monkeypatch):
    real = sort_songs.problem_with

    def problem_with(path, ffmpeg):
        if path.name == "long.mp3":
            raise sort_songs.subprocess.TimeoutExpired("ffmpeg", 600)
        return real(path, ffmpeg)

    monkeypatch.setattr(sort_songs, "problem_with", problem_with)
    server.put("long.mp3", title="Long")
    server.put("z.mp3")
    for _ in range(3):
        with contextlib.suppress(sort_songs.subprocess.TimeoutExpired):
            server.run()
    assert server.songs() == [ONE]
    assert "timed out" in server.held()["long.mp3"] and server.left() == []


def test_a_song_that_beets_never_finishes_is_not_held_and_sorted(server):
    server.put()
    for _ in range(sort_songs.TRIES):
        server.tell(kill="copied")
        with contextlib.suppress(sort_songs.BeetsFailed):
            server.run()
    assert server.songs() == server.listed() == []
    assert list(server.held()) == ["a.mp3"] and server.left() == []


def test_one_file_that_cannot_be_moved_does_not_stop_the_others(server, monkeypatch):
    server.put("stuck.mp3", title="Stuck")
    server.put()
    real = sort_songs.os.replace

    def replace(old, new):
        if Path(old).name == "stuck.mp3":
            raise PermissionError("in use")
        real(old, new)

    monkeypatch.setattr(sort_songs.os, "replace", replace)
    assert server.run() is True
    assert server.songs() == [ONE] and server.left() == ["stuck.mp3"]


def test_only_complete_visible_songs_are_taken(server, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sort_songs, "QUIET_S", 120)
    monkeypatch.setattr(sort_songs.time, "monotonic", lambda: now[0])
    path = server.put()
    server.put("folder/b.mp3")
    server.put(".downloading/c.mp3")
    server.put(".hidden.mp3")
    (server.downloads / "cover.jpg").write_bytes(b"x")
    assert server.sorter.ready() == []
    now[0] += 100
    with open(path, "ab") as file:
        file.write(b"more")
    assert server.sorter.ready() == []
    now[0] += 100
    assert [p.name for p in server.sorter.ready()] == ["b.mp3"]
    now[0] += 30
    assert {p.name for p in server.sorter.ready()} == {"a.mp3", "b.mp3"}


def test_odd_names(server):
    names = {"AC⧸DC - T.N.T..mp3": "T.N.T.", "-dash.mp3": "夜に駆ける", "$uicide [x] ~.mp3": "!!!"}
    for name, title in names.items():
        server.put(name, title=title)
    server.run()
    assert len(server.songs()) == 3 and server.held() == {}


def test_a_song_is_never_held_without_its_reason(server, monkeypatch):
    server.put(album=None)
    real = sort_songs.os.replace

    def stopped(old, new):
        real(old, new)
        if Path(new).parent.name == ".held":
            raise KeyboardInterrupt

    monkeypatch.setattr(sort_songs.os, "replace", stopped)
    with pytest.raises(KeyboardInterrupt):
        server.run()
    monkeypatch.setattr(sort_songs.os, "replace", real)
    server.restart()
    server.run()
    assert list(server.held()) == ["a.mp3"] and server.left() == []
    assert [p.name for p in (server.downloads / ".held").glob("*.mp3")] == ["a.mp3"]


@pytest.mark.parametrize("stem", ["夜" * 83, "caf\udce9"])
def test_a_song_with_an_odd_name_is_held_with_its_reason(server, monkeypatch, stem):
    """One of nearly 255 bytes, and one with a byte that is no UTF-8."""
    def checked(real):
        def call(path, *args, **kwargs):  # Windows counts characters instead
            if len(Path(path).name.encode("utf-8", "surrogateescape")) > 255:
                raise OSError(36, "File name too long")
            return real(path, *args, **kwargs)
        return call

    for name in ("write_text", "exists"):
        monkeypatch.setattr(sort_songs.Path, name, checked(getattr(Path, name)))
    monkeypatch.setattr(sort_songs.os, "fsencode", lambda text: text.encode("utf-8", "surrogateescape"))
    server.put(f"{stem}.mp3", album=None)
    server.run()
    assert ["no album" in reason for reason in server.held().values()] == [True]
    assert server.left() == []


def test_two_held_songs_of_one_name_are_both_kept(server):
    for _ in range(2):
        server.put(album=None)
        server.run()
    assert sorted(server.held()) == ["a (2).mp3", "a.mp3"]
