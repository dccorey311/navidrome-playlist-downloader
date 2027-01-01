"""What beets/sort_songs.py on the server held back, and why.

It checks each song again on its way into the library. One that may not go in is kept in
``.held`` in the download folder, with a small JSON file that says why.
"""

from __future__ import annotations

import json
import logging
import os
from typing import NamedTuple

log = logging.getLogger('held_songs')

FOLDER = '.held'
_MAX_BYTES = 10_000


class HeldSong(NamedTuple):
    file: str  # its name in the download folder
    kept_as: str
    reason: str
    time: float


def held_songs(download_dir: str) -> list[HeldSong]:
    """Everything that is held back now, oldest first. Files that can't be read are left out."""
    found = []
    try:
        names = os.listdir(os.path.join(download_dir, FOLDER))
    except OSError:  # nothing has been held yet
        return []
    for name in names:
        if not name.endswith('.json') or name.startswith('.'):
            continue
        try:
            with open(os.path.join(download_dir, FOLDER, name), encoding='utf-8') as file:
                note = json.loads(file.read(_MAX_BYTES))
            found.append(HeldSong(
                str(note['file']), str(note['kept_as']), str(note['reason'])[:500], float(note['time'])))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("Could not read %s: %s", name, exc)
    return sorted(found, key=lambda song: song.time)
