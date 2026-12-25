"""Matching engine: scores Navidrome songs against a source track.

:func:`score_candidate`, :func:`rank_candidates` and :func:`build_queries` are pure;
:func:`match_track` adds the Navidrome search around them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum

from rapidfuzz import fuzz

from navidrome.normalize import (
    normalize_artist,
    normalize_title,
    normalize_title_bare,
    search_title,
    search_title_bare,
    split_artists,
    title_key,
    to_latin,
    version_flags,
)
from navidrome.providers.base import SourceTrack
from navidrome.subsonic import Song

UNCERTAIN_FLOOR = 0.60
TOP_N = 3
SEARCH_COUNT = 20
ARTIST_SEARCH_COUNT = 500

W_TITLE = 0.60
W_ARTIST = 0.30
W_DURATION = 0.10
ALBUM_BONUS = 0.05
FLAG_PENALTY_CANDIDATE_ONLY = 0.20  # candidate is "live"/"remix"/... but the source is not
FLAG_PENALTY_SOURCE_ONLY = 0.05  # source asked for a version the candidate is not
DURATION_FULL_S = 3.0
DURATION_ZERO_S = 15.0


class MatchStatus(StrEnum):
    MATCHED = "matched"
    UNCERTAIN = "uncertain"
    MISSING = "missing"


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

    src_flags = version_flags(f"{source.title} {source.album or ''}")
    cand_flags = version_flags(f"{candidate.title} {candidate.album}")
    score -= FLAG_PENALTY_CANDIDATE_ONLY * len(cand_flags - src_flags)
    score -= FLAG_PENALTY_SOURCE_ONLY * len(src_flags - cand_flags)
    return round(min(1.0, max(0.0, score)), 4)


def rank_candidates(source: SourceTrack, songs: list[Song]) -> list[ScoredCandidate]:
    """Score, de-duplicate by song id and sort best-first (ties: closer duration, then id)."""
    seen: dict[str, ScoredCandidate] = {}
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


SearchFn = Callable[[str, int], Awaitable[list[Song]]]


async def match_track(source: SourceTrack, search: SearchFn, threshold: float) -> MatchResult:
    """Search Navidrome with each query until a song matches, then rank what was found.

    Navidrome only finds songs that contain every word, so "SummerTime" misses "Summer Time".
    The last search therefore goes through the artist's songs, and keeps only those with the
    same title: a merely similar one ("Interlude 2") would be a different song.
    """
    songs: list[Song] = []
    ranked: list[ScoredCandidate] = []
    status = MatchStatus.MISSING

    def rank(found: list[Song]) -> None:
        nonlocal ranked, status
        songs.extend(found)
        ranked = rank_candidates(source, songs)
        status = classify(ranked[0].score if ranked else None, threshold)

    for query in build_queries(source):
        rank(await search(query, SEARCH_COUNT))
        if status is MatchStatus.MATCHED:
            break
    else:
        if source.artists and source.artists[0].strip():
            by_artist = await search(source.artists[0].strip(), ARTIST_SEARCH_COUNT)
            rank([song for song in by_artist if same_title(source.title, song.title)])
    if status is MatchStatus.MISSING:
        return MatchResult(status, ())
    return MatchResult(status, tuple(ranked[:TOP_N]))
