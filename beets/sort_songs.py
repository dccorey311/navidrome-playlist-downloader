#!/usr/bin/env python3
"""Sorts finished songs into the music library with beets, one at a time.

A song first goes into a hidden folder, which Navidrome doesn't look into. There it is checked
once more, because files can also be put into the download folder by hand. beets then moves it
into the library and adds the lyrics, but looks nothing up: MusicBrainz has renamed songs to
other versions. What fails is kept in ``.held`` with the reason in a small file next to it, which
the Playlist Downloader shows. To try such a song again, move it back into the download folder.

It runs in the beets container, so it only uses Python, mutagen (which beets needs) and, if it is
there, ffmpeg. The checks are those of app/song_check.py; test_sort_songs.py compares the two.
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path

from mutagen import MutagenError
from mutagen.id3 import ID3
from mutagen.mp3 import MP3, BitrateMode

QUIET_S = 120  # how long a file must not change before it counts as complete
LOOK_S = 20
TRIES = 3  # before a song is held that beets itself can't handle
MAX_STEM_BYTES = 200
MIN_COVER_PIXELS = 200
MAX_COVER_SLANT = 0.03
MAX_SECONDS_OFF = 2.0

SETTINGS = """\
# On top of config.yaml, by sort_songs.py.
import:
  move: yes
  copy: no
  singletons: yes
  incremental: no
  resume: no
  duplicate_action: keep   # sort_songs.py has looked for them
lyrics:
  auto: no                 # added afterwards, so that they are written to the file
"""

NO_ALBUM = "It has no album, so Navidrome would show it under [Unknown Album]."
CHANGED = "beets changed its name, album or cover."
TAGS = {"TIT2": "title", "TPE1": "artist", "TALB": "album"}
PLACEHOLDER = re.compile(
    r"[\[<(]?\s*unknown (?:album|artist|title)\s*[\])>]?|[\[<]unknown[\]>]", re.IGNORECASE
)
# Words that make an album one of other recordings, so that "Creep" on it is another song.
OTHER_RECORDINGS = re.compile(
    r"\b(live|unplugged|acoustic|karaoke|instrumentals?|remix(?:es|ed)?|sped up|slowed|demos?|"
    r"taylor's version|re-?recorded|covers?|tribute)\b",
    re.IGNORECASE,
)


class BeetsFailed(Exception):
    """beets didn't run properly, which says nothing about the song."""


# --- checking a song --------------------------------------------------------------------


def clean_text(text):
    return "".join(
        c for c in text if unicodedata.category(c) != "Cc" and c not in "\u200b\u2060\ufeff"
    ).strip()


def first_name(tags, frame):
    """The first real name in a tag, or ""."""
    for found in tags.getall(frame):
        for value in found.text:
            text = clean_text(str(value))
            if text and not PLACEHOLDER.fullmatch(text):
                return text
    return ""


def picture_size(data):
    """Width and height of a JPEG or PNG, or (0, 0)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    at = 2
    while data[:2] == b"\xff\xd8" and at < len(data) - 9:
        if data[at] != 0xFF:
            return 0, 0
        marker = data[at + 1]
        if marker == 0xFF:
            at += 1
        elif 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height, width = data[at + 5 : at + 7], data[at + 7 : at + 9]
            return int.from_bytes(width, "big"), int.from_bytes(height, "big")
        elif marker == 0x01 or 0xD0 <= marker <= 0xD8:
            at += 2
        else:
            at += 2 + int.from_bytes(data[at + 2 : at + 4], "big")
    return 0, 0


def run_ffmpeg(ffmpeg, *arguments):
    return subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", *arguments],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=600, check=False,
    )


def cover_problem(tags, ffmpeg):
    pictures = tags.getall("APIC")
    if not pictures:
        return "It has no cover."
    if len(pictures) > 1:
        return "It has more than one cover."
    width, height = picture_size(pictures[0].data)
    damaged = not width or not height
    if ffmpeg and not damaged:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "cover")
            Path(path).write_bytes(pictures[0].data)
            done = run_ffmpeg(ffmpeg, "-i", path, "-f", "null", "-")
        damaged = done.returncode or done.stderr.strip()
    if damaged:
        return "Its cover is damaged."
    if max(width, height) > min(width, height) * (1 + MAX_COVER_SLANT):
        return f"Its cover isn't square ({width} x {height})."
    if min(width, height) < MIN_COVER_PIXELS:
        return f"Its cover is too small ({width} x {height})."
    return ""


def sound_problem(path, ffmpeg):
    try:
        info = MP3(path).info
        seconds = info.length
    except MutagenError:
        return "The sound is damaged."
    if seconds <= 0:
        return "There is no sound in it."
    if not ffmpeg:
        return ""
    done = run_ffmpeg(
        ffmpeg, "-i", str(path), "-map", "0:a:0", "-f", "null",
        "-progress", "pipe:1", "-nostats", "-",
    )
    times = re.findall(rb"^out_time_us=(\d+)", done.stdout, re.MULTILINE)
    if done.returncode or done.stderr.strip() or not times:
        return "The sound is damaged."
    played = int(times[-1]) / 1_000_000
    # Without a header, the length is only a guess from the size of the file.
    if info.bitrate_mode != BitrateMode.UNKNOWN and seconds - played > MAX_SECONDS_OFF:
        return f"It ends after {played:.0f} of {seconds:.0f} seconds, so a part is missing."
    return ""


def problem_with(path, ffmpeg):
    """Why a song must not enter the library, or ""."""
    try:
        tags = ID3(path)
    except (MutagenError, OSError):
        return "Its tags are missing or damaged."
    for frame, name in TAGS.items():
        if not first_name(tags, frame):
            return NO_ALBUM if name == "album" else f"It has no {name}."
    return cover_problem(tags, ffmpeg) or sound_problem(path, ffmpeg)


def identity(path):
    """What beets must not change."""
    try:
        tags = ID3(path)
    except MutagenError:
        return []
    cover = hashlib.sha256(b"".join(p.data for p in tags.getall("APIC"))).hexdigest()
    return [*(first_name(tags, frame) for frame in TAGS), cover]


# --- is it there already? ---------------------------------------------------------------


def words(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    # The vowel signs of Hindi, Thai and others are no "word characters", but tell words apart.
    # \ufe0e and \ufe0f only choose how an emoji looks.
    def sign(found):
        mark = unicodedata.category(found[0])[0] == "M" and found[0] not in "\ufe0e\ufe0f"
        return found[0] if mark else " "

    return " ".join(re.sub(r"\W", sign, text).split())


def song_key(title, artist):
    """The same for two spellings of one song, such as "A & B" and "A, B"."""
    title = re.sub(r"\s*[(\[](?:feat|ft|featuring)\b[^)\]]*[)\]]", "", title, flags=re.IGNORECASE)
    names = re.split(r"\s*[,;/]\s*|\s+[&+]\s+|\s+(?:feat|ft|featuring)\b\.?", artist, flags=re.I)
    # A name in signs only, such as "!!!", has no words.
    return words(title) or title.strip(), frozenset(words(n) or n.strip() for n in names if n.strip())


def other_recordings(album):
    return frozenset(w.casefold() for w in OTHER_RECORDINGS.findall(album))


class Sorter:
    def __init__(self, downloads, library, beet=("beet",), log=print):
        self.downloads = Path(downloads)
        self.library = Path(library)
        self.work = self.downloads / ".sorting"
        self.held = self.downloads / ".held"
        self.beet = list(beet)
        self.log = log
        self.ffmpeg = shutil.which("ffmpeg")
        self.stop = threading.Event()
        self._seen = {}  # path -> (size, time of change, since when it is like that)
        self._failed = {}  # name -> how often beets failed
        self._settings = None

    # --- beets --------------------------------------------------------------------------

    def _beet(self, *arguments, timeout=900):
        if self._settings is None:
            fd, self._settings = tempfile.mkstemp(suffix=".yaml", prefix="sort-songs-")
            with os.fdopen(fd, "w") as file:
                file.write(SETTINGS)
        try:
            done = subprocess.run(
                [*self.beet, "-c", self._settings, *arguments],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout, check=False, env={**os.environ, "PYTHONUTF8": "1"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BeetsFailed(type(exc).__name__) from exc
        errors = done.stderr.decode("utf-8", "replace").strip()
        if done.returncode:
            raise BeetsFailed(errors[-400:] or f"exit code {done.returncode}")
        return done.stdout.decode("utf-8", "surrogateescape"), errors

    def songs(self):
        """What beets knows: id -> (path, title, artist, album)."""
        fields = ("$id", "$path", "$title", "$artist", "$album")
        out, _ = self._beet("ls", "-f", "\x1f".join(fields) + "\x1e")
        found = {}
        for record in out.split("\x1e"):
            fields = record.strip("\r\n").split("\x1f")
            if len(fields) == 5 and fields[0].isdigit():
                found[int(fields[0])] = (Path(fields[1]), *fields[2:])
        return found

    def forget(self, number):
        """Take a song off beets' list, and nothing else: its file stays."""
        # Without a number this would be the whole library.
        self._beet("remove", "-f", f"id:{int(number)}")

    # --- one song -----------------------------------------------------------------------

    def hold(self, path, reason):
        """Keep a song out of sight, with the reason where the Playlist Downloader finds it."""
        self.held.mkdir(exist_ok=True)
        # Room for what is added to the name: a file system allows 255 bytes.
        stem = path.stem
        if len(os.fsencode(stem)) > MAX_STEM_BYTES:
            stem = os.fsencode(stem)[:MAX_STEM_BYTES].decode("utf-8", "ignore")
        target, number = self.held / f"{stem}{path.suffix}", 1
        while target.exists():
            number += 1
            target = self.held / f"{stem} ({number}){path.suffix}"
        # The reason first: when this stops in between, the song is looked at again.
        note = {"file": path.name, "kept_as": target.name, "reason": reason, "time": time.time()}
        part = self.held / f".{target.name}.part"
        part.write_text(json.dumps(note), encoding="utf-8")
        os.replace(part, self.held / f"{target.name}.json")
        os.replace(path, target)
        self.log(f"Held back {path.name}: {reason}")

    def _twin(self, path, songs):
        """The song in the library that this one would double.

        Takes songs that beets had to forget out of *songs*: the next one can get their number.
        """
        title, artist, album, _ = identity(path)
        for number, (known, *names) in list(songs.items()):
            if song_key(*names[:2]) != song_key(title, artist):
                continue
            if other_recordings(names[2]) != other_recordings(album):
                continue
            if known.exists():
                return known
            # Its file was deleted by hand. The rest must be there, or the disk is just away.
            if any(other.exists() for other, *_ in songs.values()):
                self.log(f"{known} is gone, so beets forgets it")
                self.forget(number)
                del songs[number]
        return None

    def sort(self, path):
        """Bring one song from the hidden folder into the library, or hold it."""
        if problem := problem_with(path, self.ffmpeg):
            return self.hold(path, problem)
        note = read_note(path.parent)
        before = identity(path)
        if note.get("identity", before) != before:  # taken back, and then stopped
            return self.hold(path, CHANGED)
        songs = self.songs()
        if twin := self._twin(path, songs):
            with contextlib.suppress(ValueError):
                twin = twin.relative_to(self.library)
            return self.hold(path, f"It is in your library already: {twin}")
        write_note(path.parent, {"name": path.name, "identity": before, "known": list(songs)})
        _, said = self._beet("import", "-q", "-A", str(path))
        new = {n: song for n, song in self.songs().items() if n not in songs}
        if len(new) != 1:
            for number in new:
                self.forget(number)
            raise BeetsFailed(f"{len(new)} songs were added instead of one. {said[-300:]}")
        [(number, (arrived, *_))] = new.items()
        if not arrived.exists() or path.exists():
            self.forget(number)
            raise BeetsFailed(f"The file wasn't moved. {said[-300:]}")
        return self._finish(path, number, arrived, before)

    def _finish(self, path, number, arrived, before):
        """Add the lyrics to a song that beets has moved, and take it back if it isn't the same."""
        try:
            self._beet("lyrics", f"id:{number}", timeout=300)
        except BeetsFailed as exc:
            self.log(f"No lyrics for {path.name}: {exc}")
        problem = problem_with(arrived, self.ffmpeg)
        if not problem and identity(arrived) != before:
            problem = CHANGED
        if problem:
            # In this order, so that it is never in the library without beets knowing it.
            move(arrived, path)
            self.forget(number)
            write_note(path.parent, {"name": path.name, "identity": before, "known": None})
            return self.hold(path, problem)
        self.log(f"Sorted {path.name} into {arrived}")
        return arrived

    def _sort_folder(self, folder):
        """Sort the song in its own hidden folder, then remove that."""
        arrived, paths = None, [p for p in folder.iterdir() if is_song(p)]
        note = read_note(folder)
        if not paths and note.get("known") is not None:
            # Stopped after beets had moved it. The one it didn't know before is this song.
            new = [(n, song[0]) for n, song in self.songs().items() if n not in note["known"]]
            if len(new) == 1 and new[0][1].exists():
                return self._finish_stopped(folder, note, *new[0])
        for path in paths:
            try:
                arrived = self.sort(path) or arrived
                self._failed.pop(path.name, None)
            except Exception as exc:
                # Not the song's fault, maybe: a full disk, or a locked database. Whatever it is,
                # one song must not keep the others waiting for ever.
                self._failed[path.name] = self._failed.get(path.name, 0) + 1
                self.log(f"Could not sort {path.name}: {exc}")
                if self._failed[path.name] < TRIES:
                    raise
                del self._failed[path.name]
                try:  # it can have left a copy in the library
                    self._clear_up(folder, self.songs())
                except BeetsFailed:
                    if not path.exists():
                        raise
                if path.exists():
                    self.hold(path, f"beets could not sort it: {exc}")
        shutil.rmtree(folder)
        return arrived

    def _finish_stopped(self, folder, note, number, song):
        arrived = self._finish(folder / note["name"], number, song, note["identity"])
        shutil.rmtree(folder)
        return arrived

    # --- all songs ----------------------------------------------------------------------

    def resume(self):
        """Go on where a power cut or a restart has interrupted the last run."""
        folders = sorted(p for p in self.work.iterdir() if p.is_dir()) if self.work.exists() else []
        if not folders:
            return False
        for part in self.library.rglob(".*.beets"):  # half a copy, by beets
            part.unlink()
        songs, sorted_any = self.songs(), False
        for folder in folders:
            if self.stop.is_set():
                break
            self._clear_up(folder, songs)
            sorted_any = bool(self._sort_folder(folder)) or sorted_any
        return sorted_any

    def _clear_up(self, folder, songs):
        """Undo what beets had half done with the song in *folder*."""
        listed = {path for path, *_ in songs.values()}
        left = next((p for p in folder.iterdir() if is_song(p)), None)
        wanted = read_note(folder)
        known = wanted.get("known")
        for number, (path, *_) in songs.items():
            # The second is a song that was being taken back from the library.
            if path.parent == folder or (
                    left and known is not None and number not in known and not path.exists()):
                self.forget(number)
        if left is None and known is not None and any(
                number not in known and path.exists() for number, (path, *_) in songs.items()):
            return  # beets was done with it
        # Without beets having had it, a file like it in the library is another one.
        if wanted.get("known", ()) is None or (left is None and not wanted):
            return
        for path in [p for p in self.library.rglob("*") if is_song(p)]:
            if left is not None:
                # beets copies to another disk and then deletes the file here.
                same = path.stat().st_size == left.stat().st_size and digest(path) == digest(left)
            else:
                same = path not in listed and identity(path) == wanted["identity"]
            if not same:
                continue
            if path in listed:
                left.unlink()
            elif left is not None:
                path.unlink()
            else:
                move(path, folder / wanted["name"])
            return

    def ready(self):
        """Songs in the download folder that are complete: nothing has changed for a while."""
        now, seen = time.monotonic(), {}
        for folder, folders, names in os.walk(self.downloads):
            folders[:] = [name for name in folders if not name.startswith(".")]
            for path in (Path(folder, name) for name in names):
                if is_song(path):
                    with contextlib.suppress(FileNotFoundError):
                        stat = path.stat()
                        state = (stat.st_size, stat.st_mtime_ns)
                        old = self._seen.get(path)
                        seen[path] = old if old and old[0] == state else (state, now)
        self._seen = seen
        done = [path for path, (_, since) in seen.items() if now - since >= QUIET_S]
        return sorted(done, key=lambda path: seen[path][1])

    def take(self, path):
        """Move a song out of sight, into a folder of its own: two can have the same name."""
        self.work.mkdir(exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix=f"{time.time_ns()}-", dir=self.work))
        try:
            write_note(folder, {"name": path.name, "identity": identity(path), "known": None})
            os.replace(path, folder / path.name)
        except OSError:
            shutil.rmtree(folder)
            raise
        self._seen.pop(path, None)
        return folder

    def once(self):
        """Sort everything that is ready. Returns whether the library has a new song."""
        sorted_any = self.resume()
        for path in self.ready():
            if self.stop.is_set():
                break
            try:
                folder = self.take(path)
            except OSError as exc:  # the others can still be sorted
                self.log(f"Could not take {path.name}: {exc}")
                continue
            sorted_any = bool(self._sort_folder(folder)) or sorted_any
        return sorted_any

    def watch(self, after):
        """Sort until told to stop, and call *after* when songs have been added."""
        if not self.ffmpeg:
            self.log("There is no ffmpeg here, so the sound of songs isn't played through")
        while not self.stop.is_set():
            try:
                if self.once():
                    after()
            except Exception as exc:  # tried again in a moment, from where it stopped
                self.log(f"Stopped sorting for now: {type(exc).__name__}: {exc}")
                self.stop.wait(QUIET_S)
            self.stop.wait(LOOK_S)


def is_song(path):
    return path.suffix.lower() == ".mp3" and not path.name.startswith(".") and path.is_file()


def write_note(folder, note):
    """*known*: the numbers of beets' songs before this one, or None until beets gets it."""
    part = folder / "song.json.part"
    part.write_text(json.dumps(note), encoding="utf-8")
    os.replace(part, folder / "song.json")


def read_note(folder):
    """What take() wrote about the song, or {} if it was stopped while writing."""
    try:
        return json.loads((folder / "song.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def digest(path):
    found = hashlib.sha256()
    with open(path, "rb") as file:
        while data := file.read(1 << 20):
            found.update(data)
    return found.digest()


def move(old, new):
    """Move a file so that no half of it is ever seen under its new name."""
    try:
        os.replace(old, new)
    except OSError:
        part = new.with_name(f".{new.name}.part")
        shutil.copyfile(old, part)
        os.replace(part, new)
        os.remove(old)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--downloads", default="/Downloads")
    parser.add_argument("--library", default="/Music")
    options = parser.parse_args()
    # A name can have bytes that are no text, which would stop everything here.
    sys.stdout.reconfigure(errors="backslashreplace")
    sorter = Sorter(options.downloads, options.library, log=lambda text: print(text, flush=True))
    for name in (signal.SIGTERM, signal.SIGINT):
        # The song that is being sorted is finished first.
        signal.signal(name, lambda *_: sorter.stop.set())

    def add_genres():
        script = Path(__file__).with_name("genres.py")
        if script.exists():
            subprocess.run([sys.executable, str(script), "--apply"], check=False)

    sorter.watch(add_genres)


if __name__ == "__main__":
    main()
