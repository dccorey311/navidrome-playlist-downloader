"""The songs of a Navidrome library in memory, so that matching needs no request per song."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable

from navidrome.normalize import normalize_text, title_key
from navidrome.subsonic import Song


class Library:
    """Finds songs by words, and by title however it is spelled."""

    def __init__(self, songs: Iterable[Song]) -> None:
        # Pages read while Navidrome scans can overlap.
        self._songs = list({song.id: song for song in songs}.values())
        self._keys = [title_key(song.title) for song in self._songs]
        self._texts: list[str] = []
        self._by_key: dict[str, list[Song]] = defaultdict(list)
        by_word: dict[str, list[int]] = defaultdict(list)
        for position, song in enumerate(self._songs):
            self._by_key[self._keys[position]].append(song)
            names = " ".join([song.artist, *song.artists])
            words = dict.fromkeys(normalize_text(f"{song.title} {names} {song.album}").split())
            self._texts.append(" " + " ".join(words))
            for word in words:
                by_word[word].append(position)
        self._by_word = dict(by_word)
        self._words = sorted(by_word)

    def __len__(self) -> int:
        return len(self._songs)

    def search(self, query: str, count: int) -> list[Song]:
        """Songs in which every word of *query* starts a word: same titles, then short ones."""
        words = normalize_text(query).split()
        if not words:
            return []
        # The longest word is on the fewest songs; the others only have to be checked there.
        longest = max(words, key=len)
        hits: set[int] = set()
        for word in self._words[bisect_left(self._words, longest) :]:
            if not word.startswith(longest):
                break
            hits.update(self._by_word[word])
        starts = [f" {word}" for word in words]
        found = [i for i in hits if all(start in self._texts[i] for start in starts)]
        key = title_key(query)
        found.sort(key=lambda i: (self._keys[i] != key, len(self._texts[i]), i))
        return [self._songs[i] for i in found[:count]]

    def same_title(self, title: str) -> list[Song]:
        """Songs whose title differs only in spelling: "SummerTime" finds "Summer Time"."""
        key = title_key(title)
        return self._by_key.get(key, []) if key else []
