"""What may enter the library: files made with ffmpeg, whole and broken in every way."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess

import pytest
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1

import song_check
from naming import AlreadyDownloaded, NameClaims
from song_check import HeldBack, SongGatePP, SquareCoverPP, move_into_place, problem_with

FFMPEG, FFPROBE = shutil.which("ffmpeg"), shutil.which("ffprobe")
needs_ffmpeg = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="needs ffmpeg and ffprobe")
SECONDS = 12


def ffmpeg(*args) -> None:
    subprocess.run([FFMPEG, "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture(scope="module")
def parts(tmp_path_factory):
    folder = tmp_path_factory.mktemp("parts")
    ffmpeg("-f", "lavfi", "-i", f"anoisesrc=d={SECONDS}:a=0.2", "-b:a", "128k", folder / "sound.mp3")
    for name, size in {"square": "600x600", "almost": "600x612", "wide": "1280x720", "small": "120x120",
                       "old": "480x360"}.items():
        ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={size}", "-frames:v", "1", folder / f"{name}.jpg")
    return folder


@pytest.fixture
def song(parts, tmp_path):
    """Makes a song; *frames* replace the good tags."""

    def make(*pictures: str, title="Song", artist="Ana", album="Album"):
        path = tmp_path / "song.mp3"
        shutil.copy(parts / "sound.mp3", path)
        tags = ID3()
        for frame, text in ((TIT2, title), (TPE1, artist), (TALB, album)):
            if text is not None:
                tags.add(frame(encoding=3, text=text))
        for n, picture in enumerate(pictures or ("square",)):
            data = (parts / f"{picture}.jpg").read_bytes()
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3 if n == 0 else 4, desc=str(n), data=data))
        tags.save(path)
        return path

    return make


def check(path, seconds=SECONDS):
    return problem_with(str(path), seconds=seconds, ffmpeg=FFMPEG, ffprobe=FFPROBE)


@needs_ffmpeg
def test_a_good_song_passes(song):
    assert check(song()) == ""
    assert check(song("almost")) == "", "a few pixels are nothing"
    assert check(song(), None) == "", "the site doesn't always tell the length"
    # Real albums.
    for name in ("?", "NA", "Untitled", "Unknown Pleasures", "Unknown"):
        assert check(song(album=name)) == ""


@needs_ffmpeg
@pytest.mark.parametrize(
    "album", [None, "", "  ", "\u200b", "Unknown Album", "[Unknown Album]", "[unknown]", "<Unknown>"])
def test_a_song_without_an_album_is_held_back(song, album):
    assert "album" in check(song(album=album))


@needs_ffmpeg
def test_missing_tags_are_held_back(song, parts):
    assert "title" in check(song(title=None))
    assert "artist" in check(song(artist="Unknown Artist"))
    assert "tags" in check(parts / "square.jpg")


@needs_ffmpeg
@pytest.mark.parametrize(
    ("pictures", "why"), [(("wide",), "square"), (("small",), "small"), (("square", "square"), "more than one")])
def test_a_bad_cover_is_held_back(song, pictures, why):
    assert why in check(song(*pictures))


@needs_ffmpeg
def test_no_cover_and_damaged_covers_are_held_back(song, parts):
    path = song()
    whole = (parts / "square.jpg").read_bytes()
    for data, why in ((None, "no cover"), (whole[:len(whole) // 2], "damaged"), (b"<html>", "damaged")):
        tags = ID3(path)
        tags.delall("APIC")
        if data is not None:
            tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=data))
        tags.save(path)
        assert why in check(path)


@needs_ffmpeg
def test_a_song_that_is_too_short_or_too_long_is_held_back(song):
    path = song()
    assert check(path, SECONDS + 1) == ""
    assert "long" in check(path, SECONDS + 4) and "long" in check(path, SECONDS - 4)


@needs_ffmpeg
def test_a_hole_in_the_sound_is_found_although_the_header_says_all_is_well(song):
    path = song()
    data = bytearray(path.read_bytes())
    middle = len(data) * 2 // 3
    data[middle:middle + 30_000] = bytes(30_000)
    path.write_bytes(data)
    assert check(path) != ""
    path.write_bytes(data[:middle])
    assert check(path) != "", "cut off"


@needs_ffmpeg
def test_a_file_that_cannot_be_checked_is_held_back(song, monkeypatch):
    def broken(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("ffmpeg", 1)

    monkeypatch.setattr(song_check, "_run", broken)
    assert "couldn't be checked" in check(song())


# --- before the download ----------------------------------------------------------------

INFO = {"id": "x", "title": "Creep", "track": "Creep", "artists": ["Radiohead"], "channel": "Radiohead",
        "album": "Pablo Honey", "duration": 238}
CREEP = {"title": "Creep", "artists": ["Radiohead"], "duration_ms": 238_000, "explicit": False}


def gate(info, *wanted):
    return SongGatePP(None, wanted=wanted).run(dict(info))


def test_nothing_is_downloaded_without_an_album():
    gate(INFO)
    for album in (None, "", "[Unknown Album]"):
        with pytest.raises(HeldBack, match="album"):
            gate({**INFO, "album": album})


def test_nothing_is_downloaded_that_is_no_longer_the_chosen_song():
    gate(INFO, CREEP)
    gate(INFO, {**CREEP, "title": "Something Else"}, CREEP)
    with pytest.raises(HeldBack, match="another song or version"):
        gate({**INFO, "title": "Creep (Live)", "track": "Creep (Live)"}, CREEP)


# --- the cover --------------------------------------------------------------------------


@needs_ffmpeg
@pytest.mark.parametrize(
    ("picture", "description", "size"),
    [
        ("wide", "Provided to YouTube by Harbor", (720, 720)),
        ("old", "Provided to YouTube by Harbor", (270, 270)),  # inside its black bars
        ("wide", "Official video", (1280, 720)),
        ("square", "Provided to YouTube by Harbor", (600, 600)),
    ],
)
def test_the_cover_is_cut_out_of_a_labels_widescreen_picture_only(parts, tmp_path, picture, description, size):
    path = str(tmp_path / "cover.jpg")
    shutil.copy(parts / f"{picture}.jpg", path)
    info = {"description": description, "thumbnails": [{"url": "a"}, {"url": "b", "filepath": path}]}
    SquareCoverPP(None).run(info)
    assert song_check._picture_size(path, FFPROBE) == size
    assert os.listdir(tmp_path) == ["cover.jpg"]


# --- getting there ----------------------------------------------------------------------


def test_moving_to_another_disk_never_shows_a_part_of_the_song(tmp_path, monkeypatch):
    old, new = tmp_path / "work.mp3", tmp_path / "Ana - Song.mp3"
    old.write_bytes(b"new song")
    new.write_bytes(b"old song")
    replace = os.replace

    def other_disk(a, b):
        if a == str(old):
            raise OSError(errno.EXDEV, "other disk")
        replace(a, b)

    def full(*_args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "replace", other_disk)
    with monkeypatch.context() as m:
        m.setattr(shutil, "copyfileobj", full)
        with pytest.raises(OSError):
            move_into_place(str(old), str(new))
    assert new.read_bytes() == b"old song" and len(os.listdir(tmp_path)) == 2
    move_into_place(str(old), str(new))
    assert new.read_bytes() == b"new song" and os.listdir(tmp_path) == [new.name]


def test_a_broken_earlier_copy_of_the_same_video_is_replaced(tmp_path):
    claims = tmp_path / "claims"
    claims.mkdir()
    path = tmp_path / "Ana - Song.mp3"
    path.write_bytes(b"")
    tags = ID3()
    tags.add(TIT2(encoding=3, text="Song"))
    from mutagen.id3 import TXXX
    tags.add(TXXX(encoding=3, desc="purl", text="https://www.youtube.com/watch?v=aaaaaaaaaaa"))
    tags.save(path)

    def choose(usable):
        return NameClaims(str(claims), "1").choose(
            str(tmp_path), "Ana - Song", "aaaaaaaaaaa", "youtube:aaaaaaaaaaa", usable=lambda _p: usable)

    with pytest.raises(AlreadyDownloaded):
        choose(True)
    assert choose(False) == "Ana - Song"
