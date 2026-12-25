from __future__ import annotations

import pytest

from navidrome.matcher import (
    MatchStatus,
    build_queries,
    classify,
    duration_similarity,
    match_track,
    rank_candidates,
    score_candidate,
)
from navidrome.normalize import normalize_title
from navidrome.providers.base import SourceTrack
from navidrome.subsonic import Song

THRESHOLD = 0.85


def song(
    title: str,
    artist: str,
    album: str = "",
    duration: int | None = 200,
    sid: str = "x",
    artists: tuple[str, ...] = (),
) -> Song:
    return Song(
        id=sid, title=title, artist=artist, artists=artists, album=album, duration_s=duration
    )


def src(
    title: str, *artists: str, album: str | None = None, ms: int | None = 200_000
) -> SourceTrack:
    return SourceTrack(title=title, artists=list(artists), album=album, duration_ms=ms)


# (description, source, candidate, expected status)
CASES = [
    ("exact", src("Get Lucky", "Daft Punk"), song("Get Lucky", "Daft Punk"), MatchStatus.MATCHED),
    (
        "feat in title on source",
        src("Get Lucky (feat. Pharrell Williams)", "Daft Punk"),
        song("Get Lucky", "Daft Punk"),
        MatchStatus.MATCHED,
    ),
    (
        "feat in title on library",
        src("Get Lucky", "Daft Punk", "Pharrell Williams"),
        song("Get Lucky (ft. Pharrell Williams)", "Daft Punk feat. Pharrell Williams"),
        MatchStatus.MATCHED,
    ),
    (
        "featuring variant",
        src("Stay featuring Mikky Ekko", "Rihanna"),
        song("Stay (feat. Mikky Ekko)", "Rihanna"),
        MatchStatus.MATCHED,
    ),
    (
        "remaster suffix",
        src("Hey Jude - Remastered 2015", "The Beatles"),
        song("Hey Jude", "The Beatles"),
        MatchStatus.MATCHED,
    ),
    (
        "radio edit vs album",
        src("Song - Radio Edit", "Band", ms=200_000),
        song("Song", "Band", duration=201),
        MatchStatus.MATCHED,
    ),
    (
        "accents",
        src("Señorita", "Shawn Mendes", "Camila Cabello"),
        song("Senorita", "Shawn Mendes & Camila Cabello"),
        MatchStatus.MATCHED,
    ),
    (
        "The prefix",
        src("Yesterday", "Beatles"),
        song("Yesterday", "The Beatles"),
        MatchStatus.MATCHED,
    ),
    (
        "ampersand vs and",
        src("Mrs. Robinson", "Simon and Garfunkel"),
        song("Mrs Robinson", "Simon & Garfunkel"),
        MatchStatus.MATCHED,
    ),
    (
        "non-latin title",
        src("夜に駆ける", "YOASOBI"),
        song("夜に駆ける", "YOASOBI"),
        MatchStatus.MATCHED,
    ),
    ("cyrillic", src("Группа крови", "Кино"), song("Группа крови", "Кино"), MatchStatus.MATCHED),
    (
        "words written together",
        src("SummerTime Blood", "Yung Lean", "Skrillex", "Bladee", "Ecco2k", ms=182_000),
        song("Summer Time Blood", "Yung Lean feat. Ecco2K & Bladee", duration=182),
        MatchStatus.MATCHED,
    ),
    (
        "2 for to",
        src("Be Nice 2 Me", "Bladee", ms=128_000),
        song("Be Nice to Me", "Bladee", duration=128),
        MatchStatus.MATCHED,
    ),
    (
        "artist in Cyrillic in the library only",
        src("Судно (Борис Рыжий)", "Molchat Doma", ms=141_000),
        song("Судно (Борис Рыжий)", "Молчат Дома", duration=141),
        MatchStatus.MATCHED,
    ),
    (
        "same title, different artist in Cyrillic",
        src("Судно", "Molchat Doma"),
        song("Судно", "Кино"),
        MatchStatus.MISSING,
    ),
    (
        "same title different artist",
        src("Hello", "Adele"),
        song("Hello", "Lionel Richie"),
        MatchStatus.MISSING,
    ),
    (
        "live candidate for studio source",
        src("Yellow", "Coldplay"),
        song("Yellow (Live)", "Coldplay", duration=290),
        MatchStatus.UNCERTAIN,
    ),
    (
        "live source and live candidate",
        src("Yellow (Live)", "Coldplay", ms=290_000),
        song("Yellow - Live", "Coldplay", duration=290),
        MatchStatus.MATCHED,
    ),
    (
        "remix candidate penalised",
        src("Titanium", "David Guetta", "Sia"),
        song("Titanium (Alesso Remix)", "David Guetta"),
        MatchStatus.UNCERTAIN,
    ),
    (
        "remix source keeps remix",
        src("Titanium (Alesso Remix)", "David Guetta"),
        song("Titanium (Alesso Remix)", "David Guetta"),
        MatchStatus.MATCHED,
    ),
    (
        "different song same artist",
        src("Hello", "Adele"),
        song("Skyfall", "Adele"),
        MatchStatus.MISSING,
    ),
    (
        "duration way off still matches on title and artist",
        src("Intro", "The xx", ms=128_000),
        song("Intro", "The xx", duration=300),
        MatchStatus.MATCHED,
    ),
    (
        "wrong title, right artist and duration",
        src("Angels", "The xx"),
        song("Intro", "The xx"),
        MatchStatus.MISSING,
    ),
    (
        "no duration on source",
        src("Intro", "The xx", ms=None),
        song("Intro", "The xx"),
        MatchStatus.MATCHED,
    ),
    (
        "parenthetical prefix",
        src("Satisfaction", "The Rolling Stones"),
        song("(I Can't Get No) Satisfaction", "The Rolling Stones"),
        MatchStatus.MATCHED,
    ),
    (
        "opensubsonic artists list",
        src("Under Pressure", "David Bowie"),
        song("Under Pressure", "Queen", artists=("Queen", "David Bowie")),
        MatchStatus.MATCHED,
    ),
    (
        "no source artist",
        src("Bohemian Rhapsody"),
        song("Bohemian Rhapsody", "Queen"),
        MatchStatus.MATCHED,
    ),
]


@pytest.mark.parametrize(("desc", "source", "cand", "expected"), CASES, ids=[c[0] for c in CASES])
def test_score_table(desc: str, source: SourceTrack, cand: Song, expected: MatchStatus) -> None:
    score = score_candidate(source, cand)
    assert 0.0 <= score <= 1.0
    assert classify(score, THRESHOLD) is expected, f"{desc}: score={score}"


def test_score_is_pure_and_deterministic() -> None:
    s, c = src("Get Lucky", "Daft Punk"), song("Get Lucky", "Daft Punk")
    assert score_candidate(s, c) == score_candidate(s, c)


def test_album_bonus_breaks_ties() -> None:
    s = src("Song", "Band", album="Greatest Hits")
    a = song("Song", "Band", album="Greatest Hits", duration=230, sid="a")
    b = song("Song", "Band", album="Other Album", duration=230, sid="b")
    assert score_candidate(s, a) >= score_candidate(s, b)


def test_duplicates_in_library_are_ranked_deterministically() -> None:
    s = src("Wonderwall", "Oasis", ms=258_000)
    dupes = [
        song("Wonderwall", "Oasis", album="Stop the Clocks", duration=259, sid="b"),
        song("Wonderwall", "Oasis", album="Morning Glory", duration=258, sid="a"),
        song("Wonderwall", "Oasis", album="Morning Glory", duration=258, sid="a"),
        song("Wonderwall (Live)", "Oasis", duration=300, sid="c"),
    ]
    ranked = rank_candidates(s, dupes)
    assert [c.song.id for c in ranked] == ["a", "b", "c"]
    assert ranked[0].score == ranked[1].score


@pytest.mark.parametrize(
    ("src_ms", "cand_s", "expected"),
    [(200_000, 203, 1.0), (200_000, 215, 0.0), (200_000, 209, 0.5), (None, 200, None)],
)
def test_duration_similarity(src_ms: int | None, cand_s: int, expected: float | None) -> None:
    assert duration_similarity(src_ms, cand_s) == expected


def test_classify_boundaries() -> None:
    assert classify(None, THRESHOLD) is MatchStatus.MISSING
    assert classify(0.59, THRESHOLD) is MatchStatus.MISSING
    assert classify(0.60, THRESHOLD) is MatchStatus.UNCERTAIN
    assert classify(0.85, THRESHOLD) is MatchStatus.MATCHED


def test_build_queries_order_and_dedup() -> None:
    assert build_queries(src("Get Lucky (feat. Pharrell) (Radio Edit)", "Daft Punk")) == [
        "Daft Punk Get Lucky (Radio Edit)",
        "Get Lucky (Radio Edit)",
        "Get Lucky",
    ]
    assert build_queries(src("Plain")) == ["Plain"]


@pytest.mark.anyio
async def test_match_track_stops_at_first_query_with_a_match() -> None:
    queries: list[str] = []
    library = [song("Get Lucky", "Daft Punk", sid="1"), song("Lucky", "Britney Spears", sid="2")]

    async def search(q: str, count: int) -> list[Song]:
        queries.append(q)
        return [] if q.startswith("Daft") else library

    result = await match_track(src("Get Lucky", "Daft Punk"), search, THRESHOLD)
    assert queries == ["Daft Punk Get Lucky", "Get Lucky"]
    assert result.status is MatchStatus.MATCHED
    assert result.candidates[0].song.id == "1"
    assert len(result.candidates) <= 3


@pytest.mark.anyio
async def test_match_track_missing_has_no_candidates() -> None:
    async def search(q: str, count: int) -> list[Song]:
        return []

    result = await match_track(src("Nothing", "Nobody"), search, THRESHOLD)
    assert result.status is MatchStatus.MISSING
    assert result.candidates == ()


def navidrome_search(library: list[Song]):
    """Like Navidrome: every word of the query must start a word of the song."""

    async def search(query: str, count: int) -> list[Song]:
        def has(s: Song, word: str) -> bool:
            words = normalize_title(f"{s.title} {s.artist}".replace("(", "").replace(")", ""))
            return any(w.startswith(word) for w in words.split())

        wanted = query.lower().replace("(", "").replace(")", "").split()
        return [s for s in library if all(has(s, word) for word in wanted)][:count]

    return search


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("source", "wanted"),
    [
        (src("SummerTime Blood", "Yung Lean", "Skrillex", ms=182_000), "blood"),
        (src("Be Nice 2 Me", "Bladee", ms=128_000), "nice"),
        (src("Судно (Борис Рыжий)", "Molchat Doma", ms=141_000), "sudno"),
        (src("Interlude 1", "Bladee", ms=128_000), None),
        (src("Ghostinthewaves //", "Jessaudrey", ms=160_000), None),
    ],
)
async def test_match_track_finds_other_spellings(source: SourceTrack, wanted: str | None) -> None:
    library = [
        song("Summer Time Blood", "Yung Lean feat. Ecco2K & Bladee", duration=182, sid="blood"),
        song("Be Nice to Me", "Bladee", duration=128, sid="nice"),
        song("Interlude 2", "Bladee", duration=128, sid="interlude"),
        song("Судно (Борис Рыжий)", "Молчат Дома", duration=141, sid="sudno"),
        song("Судно", "Кино", duration=141, sid="other"),
    ]
    result = await match_track(source, navidrome_search(library), THRESHOLD)
    if wanted is None:
        assert result.status is MatchStatus.MISSING
    else:
        assert result.status is MatchStatus.MATCHED
        assert result.candidates[0].song.id == wanted
