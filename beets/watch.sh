#!/bin/bash
# Started by the beets container. Sorts what arrives in /Downloads into /Music.
export BEETSDIR=/config/.config/beets
exec python3 "$BEETSDIR/sort_songs.py" --downloads /Downloads --library /Music
