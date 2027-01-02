"""Matching engine: scores Navidrome songs against a source track.

:func:`score_candidate`, :func:`rank_candidates` and :func:`build_queries` are pure;
:func:`match_track` looks for the candidates in the library.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from rapidfuzz import fuzz

from navidrome.library import Library
from navidrome.normalize import (
    album_kinds,
    is_labelled_clean,
    normalize_artist,
    normalize_text,
    normalize_title,
    normalize_title_bare,
    recording_kinds,
    search_title,
    search_title_bare,
    split_artists,
    title_key,
    to_latin,
    version_names,
)
from navidrome.providers.base import SourceTrack
from navidrome.subsonic import Song

UNCERTAIN_FLOOR = 0.60
TOP_N = 3
SEARCH_COUNT = 50
MIN_ARTIST = 0.85  # from here on two names are the same artist

W_TITLE = 0.60
W_ARTIST = 0.30
W_DURATION = 0.10
ALBUM_BONUS = 0.05
OTHER_RECORDING_PENALTY = 0.20  # one is live, a remix, in another language... the other isn't
DURATION_FULL_S = 3.0
DURATION_ZERO_S = 15.0


class MatchStatus(StrEnum):
    MATCHED = "matched"
    UNCERTAIN = "uncertain"
    MISSING = "missing"
    UNCHECKED = "unchecked"  # YouTube didn't answer, so nobody knows


@dataclass(frozen=True, slots=True)
class ScoredCandidate:
    song: Song
    score: float


@dataclass(frozen=True, slots=True)
class MatchResult:
    status: MatchStatus
    candidates: tuple[ScoredCandidate, ...]


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a.isascii() != b.isascii():
        a, b = to_latin(a), to_latin(b)
    return max(fuzz.ratio(a, b), fuzz.token_sort_ratio(a, b)) / 100.0


def same_title(source: str, candidate: str) -> bool:
    key = title_key(source)
    return bool(key) and key == title_key(candidate)


def title_similarity(source: str, candidate: str) -> float:
    if same_title(source, candidate):
        return 1.0
    full = _sim(normalize_title(source), normalize_title(candidate))
    bare = _sim(normalize_title_bare(source), normalize_title_bare(candidate))
    return max(full, bare)


def artist_similarity(source_artists: list[str], candidate: Song) -> float | None:
    """Best similarity between any source artist and any candidate artist; None if unknown."""
    sources = [a for a in source_artists if a.strip()]
    if not sources:
        return None
    if len(sources) > 1:
        sources.append(", ".join(sources))
    cand_names: list[str] = list(candidate.artists)
    if candidate.artist:
        cand_names += split_artists(candidate.artist)
    # "\uc9c0\uc624\ub514 (god)" is one artist under two names.
    cand_names += [part for name in cand_names if "(" in name for part in re.split(r"[()]", name)]
    src_norm = {normalize_artist(a) for a in sources} - {""}
    cand_norm = {normalize_artist(a) for a in cand_names} - {""}
    if not src_norm or not cand_norm:
        return 0.0
    return max(_sim(s, c) for s in src_norm for c in cand_norm)


def duration_similarity(source_ms: int | None, candidate_s: int | None) -> float | None:
    if not source_ms or not candidate_s:
        return None
    diff = abs(source_ms / 1000.0 - candidate_s)
    if diff <= DURATION_FULL_S:
        return 1.0
    if diff >= DURATION_ZERO_S:
        return 0.0
    return 1.0 - (diff - DURATION_FULL_S) / (DURATION_ZERO_S - DURATION_FULL_S)


def same_version(track: SourceTrack, title: str, album: str = "") -> bool:
    """Not the Molella Remix for the DaBo Remix, nor one live session for another."""
    if normalize_text(track.title) == normalize_text(title):
        return True
    wanted, found = version_names(track.title), version_names(title)
    if all(name.isascii() for name in wanted):
        found = frozenset(n for n in found if n.isascii())  # the title once more in Korean

    def missing(names: frozenset[str], among: frozenset[str]) -> set[str]:
        return {n for n in names if not any(fuzz.ratio(n, other) >= 80 for other in among)}

    if missing(found, wanted):
        return False
    # "Song (Live)" on "Live at Reading" is "Song - Live at Reading".
    lacks = missing(wanted, found | frozenset(normalize_text(album).split()))
    artists = set(normalize_text(" ".join(track.artists)).split())
    return not lacks or (not found and lacks <= artists)


def allowed_kinds(wanted: frozenset[str]) -> frozenset[str]:
    """An acoustic song may well have been played live ("MTV Unplugged")."""
    return wanted | {"live"} if "acoustic" in wanted else wanted


def same_recording(source: SourceTrack, candidate: Song) -> bool:
    """Whether both are the studio version, or the same live recording, remix or language."""

    def kinds(title: str, album: str) -> frozenset[str]:
        names = (source.title, source.artists)
        return recording_kinds(title, *names) | album_kinds(album, *names)

    wanted, found = kinds(source.title, source.album or ""), kinds(candidate.title, candidate.album)
    return (
        found <= allowed_kinds(wanted)
        and recording_kinds(source.title, source.title, source.artists) <= found
        and same_version(source, candidate.title, candidate.album)
        and not any(map(is_labelled_clean, (candidate.title, candidate.album)))
    )


def score_candidate(source: SourceTrack, candidate: Song) -> float:
    """Score 0..1. Title weighs most, then artist, then duration; album is a small bonus."""
    title = title_similarity(source.title, candidate.title)
    artist = artist_similarity(source.artists, candidate)
    duration = duration_similarity(source.duration_ms, candidate.duration_s)

    parts = [(W_TITLE, title)]
    if artist is not None:
        parts.append((W_ARTIST, artist))
    if duration is not None:
        parts.append((W_DURATION, duration))
    score = sum(w * v for w, v in parts) / sum(w for w, _ in parts)

    # A wrong title or a clearly different artist should not be rescued by other fields.
    if title < 0.7:
        score *= title / 0.7
    if artist is not None and artist < 0.6:
        score *= 0.35 + 0.65 * (artist / 0.6)

    if source.album and candidate.album:
        album = _sim(normalize_title(source.album), normalize_title(candidate.album))
        if album >= 0.85:
            score += ALBUM_BONUS * album

    if not same_recording(source, candidate):
        score -= OTHER_RECORDING_PENALTY
    return round(min(1.0, max(0.0, score)), 4)


def rank_candidates(
    source: SourceTrack, songs: list[Song], seen: dict[str, ScoredCandidate] | None = None
) -> list[ScoredCandidate]:
    """Score, de-duplicate by song id and sort best-first (ties: closer duration, then id).

    *seen* holds the songs scored before. They are ranked too, and the new ones join them.
    """
    seen = {} if seen is None else seen
    for song in songs:
        if song.id not in seen:
            seen[song.id] = ScoredCandidate(song, score_candidate(source, song))

    def key(c: ScoredCandidate) -> tuple[float, float, str]:
        dur = duration_similarity(source.duration_ms, c.song.duration_s)
        return (-c.score, -(dur or 0.0), c.song.id)

    return sorted(seen.values(), key=key)


def classify(best_score: float | None, threshold: float) -> MatchStatus:
    if best_score is None or best_score < UNCERTAIN_FLOOR:
        return MatchStatus.MISSING
    if best_score >= threshold:
        return MatchStatus.MATCHED
    return MatchStatus.UNCERTAIN


def build_queries(source: SourceTrack) -> list[str]:
    """Queries tried in order: "artist title", "title", then the bare title."""
    title = search_title(source.title)
    queries = []
    if source.artists:
        queries.append(f"{source.artists[0]} {title}")
    queries += [title, search_title_bare(source.title)]
    unique: list[str] = []
    for q in queries:
        q = q.strip()
        if q and q.lower() not in (u.lower() for u in unique):
            unique.append(q)
    return unique


def match_track(source: SourceTrack, library: Library, threshold: float) -> MatchResult:
    """Search the library with each query until a song matches, then rank what was found.

    A search only finds songs that contain every word, so "SummerTime" misses "Summer Time".
    The last look is therefore for the same title in any spelling, and for no other: a merely
    similar one ("Interlude 2") would be a different song.
    """
    seen: dict[str, ScoredCandidate] = {}
    ranked: list[ScoredCandidate] = []
    status = MatchStatus.MISSING

    def rank(found: list[Song]) -> None:
        nonlocal ranked, status
        ranked = rank_candidates(source, found, seen)
        status = classify(ranked[0].score if ranked else None, threshold)
        # Many songs share a title, and a name can hide another recording.
        sure = any(a.strip() for a in source.artists) and (
            bool(ranked) and same_recording(source, ranked[0].song)
        )
        if status is MatchStatus.MATCHED and not sure:
            status = MatchStatus.UNCERTAIN

    for query in build_queries(source):
        rank(library.search(query, SEARCH_COUNT))
        if status is MatchStatus.MATCHED:
            break
    else:
        rank(library.same_title(source.title))
    if status is MatchStatus.MISSING:
        return MatchResult(status, ())
    return MatchResult(status, tuple(ranked[:TOP_N]))
