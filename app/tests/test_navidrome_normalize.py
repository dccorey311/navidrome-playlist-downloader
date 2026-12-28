from __future__ import annotations

import pytest

from navidrome.normalize import (
    clean_channel_name,
    clean_youtube_title,
    expose_extras,
    guests,
    normalize_artist,
    normalize_title,
    normalize_title_bare,
    recording_kinds,
    split_artist_title,
    split_artists,
    strip_film_credit,
    version_flags,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Rick Astley - Never Gonna Give You Up (Official Music Video)",
            "Rick Astley - Never Gonna Give You Up",
        ),
        ("Daft Punk - Get Lucky [Official Audio]", "Daft Punk - Get Lucky"),
        ("Adele - Hello (Lyrics)", "Adele - Hello"),
        ("Song Name (Official Video) [HD]", "Song Name"),
        ("Song Name HD", "Song Name"),
        ("Artist - Track | Live Session 2020", "Artist - Track"),
        ("Artist – Track (Lyric Video)", "Artist - Track"),
        ("Artist - Track (Official Visualizer)", "Artist - Track"),
        ("Track (Remastered 2011)", "Track (Remastered 2011)"),
        ("Track (feat. Someone)", "Track (feat. Someone)"),
        ("Artist - Song (Official Video / Audio)", "Artist - Song"),
        ("BELLAKEO (Video Oficial) - Peso Pluma, Anitta", "BELLAKEO - Peso Pluma, Anitta"),
        ("Arcángel - FN8 ( Video Lyric )", "Arcángel - FN8"),
        ("Becky G - Por El Contrario (Performance Video)", "Becky G - Por El Contrario"),
        ("Finesse2Tymes - Crazy [Official Music Video]", "Finesse2Tymes - Crazy"),
        ("Anuel AA - Arcangel Es Chota (Audio)", "Anuel AA - Arcangel Es Chota"),
        ("Song Official Performance Video", "Song"),
        ("Real Title (Remix)", "Real Title (Remix)"),
    ],
)
def test_clean_youtube_title(raw: str, expected: str) -> None:
    assert clean_youtube_title(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Daft Punk - Topic", "Daft Punk"),
        ("AdeleVEVO", "Adele"),
        ("Coldplay Official", "Coldplay"),
        ("Xavi Oficial", "Xavi"),
        ("Some Channel", "Some Channel"),
    ],
)
def test_clean_channel_name(raw: str, expected: str) -> None:
    assert clean_channel_name(raw) == expected


def test_split_artist_title() -> None:
    assert split_artist_title("Daft Punk - Get Lucky") == ("Daft Punk", "Get Lucky")
    assert split_artist_title("A — B") == ("A", "B")
    assert split_artist_title("No separator") is None
    assert split_artist_title("Hyphen-ated title") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Get Lucky (feat. Pharrell Williams)", "get lucky"),
        ("Get Lucky [ft. Pharrell]", "get lucky"),
        ("Get Lucky featuring Pharrell", "get lucky"),
        ("Hey Jude - Remastered 2015", "hey jude"),
        ("Bohemian Rhapsody - 2011 Remaster", "bohemian rhapsody"),
        ("Song - Radio Edit", "song"),
        ("Album Track (Deluxe Edition)", "album track"),
        ("Beyoncé", "beyonce"),
        ("Rock & Roll", "rock and roll"),
        ("Don't Stop Me Now!", "don t stop me now"),
        ("Señorita (Live)", "senorita"),
        ("夜に駆ける", "夜に駆ける"),
        ("Песня", "песня"),
    ],
)
def test_normalize_title(raw: str, expected: str) -> None:
    assert normalize_title(raw) == expected


def test_normalize_title_bare_drops_all_brackets() -> None:
    assert normalize_title_bare("(I Can't Get No) Satisfaction") == "satisfaction"


def test_normalize_artist() -> None:
    assert normalize_artist("The Beatles") == "beatles"
    assert normalize_artist("Sigur Rós") == "sigur ros"
    assert normalize_artist("Simon & Garfunkel") == "simon and garfunkel"


def test_split_artists_keeps_full_name() -> None:
    assert split_artists("Simon & Garfunkel") == ["Simon & Garfunkel", "Simon", "Garfunkel"]
    assert split_artists("Daft Punk") == ["Daft Punk"]
    assert "Pharrell" in split_artists("Daft Punk feat. Pharrell")


def test_version_flags() -> None:
    assert version_flags("Song (Live at Wembley)") == {"live"}
    assert version_flags("Song - Acoustic Remix") == {"acoustic", "remix"}
    assert version_flags("Alive") == frozenset()


@pytest.mark.parametrize(
    ("text", "title", "kinds"),
    [
        ("Danza Kuduro (Super Slowed)", "Danza Kuduro", {"altered"}),
        ("BOSS BITCH (TEKK SPED UP)", "Boss Bitch", {"altered"}),
        ("Joji - X (1 HOUR)", "X", {"altered"}),
        ("Dynamite (Made Famous by Taio Cruz)", "Dynamite", {"cover"}),
        ("Shakira - Hips Don't Lie (GRAMMYs on CBS)", "Hips Don't Lie", {"live"}),
        ("Song (Performance Video)", "Song", {"live"}),
        ("Song (Tiny Desk)", "Song", {"live"}),
        ("Song | The Tonight Show", "Song", {"live"}),
        ("Song (Las Mujeres Tour)", "Song", {"live"}),
        ("Song (En Concierto)", "Song", {"live"}),
        ("Oasis - Live Forever", "Live Forever", set()),
        ("Oasis - Live Forever (Live)", "Live Forever", {"live"}),
        ("Song (Spanish Version)", "Song", {"version"}),
        ("Song (Album Version) [2015 Remaster]", "Song", set()),
        ("Song (Official UK Version)", "Song", set()),
        ("Song - Radio Edit", "Song", set()),
        ("Song (Official 4K Video)", "Song", set()),
    ],
)
def test_recording_kinds(text: str, title: str, kinds: set[str]) -> None:
    assert recording_kinds(text, title, ["Oasis"]) == kinds


def test_what_a_title_says_beyond_the_song() -> None:
    assert expose_extras("A ft. B - Song | Festival 2019") == "A  - Song (Festival 2019)"
    assert expose_extras("Song ft. B (Encore)") == "Song  (Encore)"
    assert guests("Song (feat. B & C) [Lyrics]") == ["B", "C"]
    assert guests("A ft. B - Song") == ["B"]
    assert guests("Left Alone") == []
    assert strip_film_credit("Song (from Birds of Prey: The Album)") == "Song"
    assert strip_film_credit('Song - From the Motion Picture "Drive"') == "Song"
    assert (
        strip_film_credit("Song (from The Wildlife Concert)") == "Song (from The Wildlife Concert)"
    )
