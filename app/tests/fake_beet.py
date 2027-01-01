"""Just enough of the ``beet`` command for sort_songs.py. argv: state file, then beet's own.

The state file says what goes wrong: {"fail": "import", "rename": "New title", "kill": step}.
"""

import json
import os
import shutil
import sys
from pathlib import Path

from mutagen.id3 import ID3, TIT2, USLT

state_path, arguments = Path(sys.argv[1]), sys.argv[2:]
state = json.loads(state_path.read_text(encoding="utf-8"))
if arguments[0] == "-c":
    assert "duplicate_action: keep" in Path(arguments[1]).read_text()
    arguments = arguments[2:]
command, rest = arguments[0], arguments[1:]


def save():
    state_path.write_text(json.dumps(state), encoding="utf-8")


def killed(step):
    if state.get("kill") == step:
        del state["kill"]
        save()
        os._exit(137)


state.setdefault("calls", []).append([command, *rest])
if state.get("fail") == command:
    save()
    sys.exit("database is locked")
songs = state.setdefault("songs", {})
if command == "ls":
    for number, song in songs.items():
        sys.stdout.buffer.write("\x1f".join([number, *song]).encode() + b"\x1e\n")
elif command == "remove":
    assert rest[0] == "-f" and rest[1].startswith("id:") and rest[1][3:].isdigit()
    del songs[rest[1][3:]]
elif command == "import":
    assert rest[:2] == ["-q", "-A"]
    path = Path(rest[2])
    tags = ID3(path)
    title, artist, album = (str(tags[frame]) for frame in ("TIT2", "TPE1", "TALB"))
    number = str(max(map(int, songs), default=0) + 1)
    songs[number] = [str(path), title, artist, album]
    save()
    killed("before the copy")
    folder = Path(state["library"], artist.split(",")[0], "Singles")
    folder.mkdir(parents=True, exist_ok=True)
    name, n = f"{artist} - {title}", 1
    target = folder / f"{name}.mp3"
    while target.exists():
        target, n = folder / f"{name}.{n}.mp3", n + 1
    shutil.copy(path, folder / f".{name}.x.beets")
    killed("half a copy")
    os.replace(folder / f".{name}.x.beets", target)
    killed("copied")
    path.unlink()
    killed("before the database")
    songs[number][0] = str(target)
    if "rename" in state:
        tags = ID3(target)
        tags["TIT2"] = TIT2(encoding=3, text=state["rename"])
        tags.save(target)
elif command == "lyrics":
    killed("lyrics")
    path = songs[rest[0].removeprefix("id:")][0]
    tags = ID3(path)
    tags.add(USLT(encoding=3, lang="eng", text="la la"))
    tags.save(path)
save()
