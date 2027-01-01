"""Which of YouTube's versions of a song is taken: the released one, never a clean edit."""

from __future__ import annotations

from typing import Any

import pytest
from yt_dlp.extractor.youtube._tab import YoutubeTabBaseInfoExtractor

from navidrome.matcher import MatchStatus
from navidrome.providers.base import ProviderError, SourceTrack
from navidrome.providers.youtube import MusicSearchIE, SignedOutExtractor, YouTubeRefused
from navidrome.video_search import fits, find_videos

MATCHED, UNCERTAIN = MatchStatus.MATCHED, MatchStatus.UNCERTAIN
MISSING, UNCHECKED = MatchStatus.MISSING, MatchStatus.UNCHECKED


def song(vid: str, title: str, *artists: str, album: str = "", s: int = 200, explicit=False) -> dict:
    """A song as YouTube Music's search lists it."""
    return {
        "id": vid, "title": title, "artists": list(artists), "album": album or title,
        "duration": s, "explicit": explicit,
    }


class YouTube:
    """Answers the searches with *songs*, and a look at a video with what is known of it."""

    def __init__(self, *songs: dict, plain: tuple[dict, ...] = (), fail: Any = None) -> None:
        self.songs, self.plain, self.fail = songs, plain, fail or {}
        self.calls: list[str] = []

    def __call__(self, url: str, options: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(url)
        for part, exc in self.fail.items():
            if part in url:
                raise exc
        if "music.youtube.com/search" in url:
            return {"entries": [dict(e) for e in self.songs]}
        if url.startswith("ytsearch"):
            keys = ("id", "title", "channel", "duration", "channel_is_verified")
            return {"entries": [{k: v[k] for k in keys if k in v} for v in self.plain]}
        video = next(v for v in (*self.songs, *self.plain) if url.endswith(v["id"]))
        artists = video.get("artists") or []
        looked = {"channel": artists[0] if artists else "", "track": video["title"], **video}
        looked.pop("explicit", None)  # a look doesn't tell
        return looked


async def find(track: SourceTrack, *songs: dict, **more: Any):
    return await find_videos(track, YouTube(*songs, **more), 0.85)


def want(title: str, *artists: str, s: int = 200, explicit: bool | None = False) -> SourceTrack:
    return SourceTrack(title, list(artists), None, s * 1000, "x", explicit)


# --- clean versions ---------------------------------------------------------------------

EXPLICIT = song("dirty", "Without Me", "Eminem", album="The Eminem Show", s=290, explicit=True)
# The real thing: nothing in its title or album says that it is the clean version.
CLEAN = song("clean", "Without Me", "Eminem", album="Curtain Call: The Hits", s=290)


@pytest.mark.parametrize("order", [(CLEAN, EXPLICIT), (EXPLICIT, CLEAN)])
@pytest.mark.parametrize("flag", [True, False, None])
@pytest.mark.parametrize("title", ["Without Me", "Without Me (Edited)", "Without Me - Clean Version"])
async def test_the_explicit_version_is_taken_whatever_the_playlist_has(order, flag, title):
    match = await find(want(title, "Eminem", s=290, explicit=flag), *order)
    assert match.status is MATCHED and [v.id for v in match.choices] == ["dirty"]


async def test_a_clean_version_is_not_even_offered():
    match = await find(want("Without Me", "Eminem", s=290, explicit=True), CLEAN)
    assert match.status is MISSING and match.choices == ()
    assert "clean version" in match.reason


@pytest.mark.parametrize(
    "labelled",
    [
        song("x", "Without Me (Clean)", "Eminem", s=290),
        song("x", "Without Me [Edited]", "Eminem", s=290),
        song("x", "Without Me", "Eminem", album="The Eminem Show (Edited Version)", s=290),
        song("x", "Without Me", "Eminem", album="The Eminem Show [Clean]", s=290),
        song("x", "Without Me - Clean Version", "Eminem", s=290),
    ],
)
async def test_a_version_labelled_clean_is_never_taken(labelled):
    for flag in (True, False, None):
        match = await find(want("Without Me", "Eminem", s=290, explicit=flag), labelled)
        assert match.status is MISSING and "clean version" in match.reason


@pytest.mark.parametrize(
    ("title", "artist"), [("Clean", "Taylor Swift"), ("Rather Be", "Clean Bandit"), ("Come Clean", "Hilary Duff")]
)
async def test_a_song_that_is_called_clean_is_not_a_clean_version(title, artist):
    assert (await find(want(title, artist), song("x", title, artist))).status is MATCHED


async def test_a_song_without_swearing_needs_no_badge():
    assert (await find(want("Umbrella", "Rihanna"), song("x", "Umbrella", "Rihanna"))).status is MATCHED


async def test_an_explicit_song_of_unknown_kind_is_not_ticked():
    """Plain YouTube doesn't say whether a song is explicit."""
    known = {**song("x", "HUMBLE.", "Kendrick Lamar", album="DAMN."), "channel": "Kendrick Lamar"}
    known.pop("explicit")
    match = await find(want("HUMBLE.", "Kendrick Lamar", explicit=True), plain=(known,))
    assert match.status is UNCERTAIN and "clean version" in match.reason
    match = await find(want("HUMBLE.", "Kendrick Lamar", explicit=False), plain=(known,))
    assert match.status is MATCHED


# --- an album or nothing ----------------------------------------------------------------


async def test_a_video_without_an_album_is_shown_but_cannot_be_taken():
    clip = {"id": "clip", "title": "Ana - Song (Official Video)", "channel": "Ana", "duration": 200,
            "channel_is_verified": True}
    match = await find(want("Song", "Ana"), plain=(clip,))
    assert match.status is UNCERTAIN and "album" in match.reason
    assert [(v.id, bool(v.problem)) for v in match.choices] == [("clip", True)]


async def test_not_found_says_why():
    match = await find(want("Song", "Ana"), song("x", "Song", "Ana", s=260))
    assert match.status is MISSING and "length" in match.reason
    match = await find(want("Song", "Ana"), song("x", "Song", "Somebody Else"))
    assert match.status is MISSING and "another artist" in match.reason
    match = await find(want("Song", "Ana"))
    assert match.status is MISSING and match.reason


# --- the version the playlist names -----------------------------------------------------


@pytest.mark.parametrize(
    ("wanted", "other"),
    [
        ("Stereo Love - Dabo Remix", "Stereo Love (Molella Remix)"),
        ("Stereo Love (Scotty Remix)", "Stereo Love (Michael Mind Project Remix)"),
        ("Stereo Love - Dave Ramone Edit", "Stereo Love (Spanish Version)"),
        ("Creep - Live at Reading", "Creep (Live at Glastonbury)"),
        ("Stereo Love", "Stereo Love (Molella Remix)"),
        ("Song (feat. Chappell Roan)", "Song"),
        ("花 (feat. KREVA)", "花"),
    ],
)
async def test_another_version_is_never_ticked(wanted, other):
    guests = ["KREVA"] if "KREVA" in wanted else ["Chappell Roan"] if "feat" in wanted else []
    match = await find(want(wanted, "Ana", *guests), song("x", other, "Ana"))
    assert match.status is not MATCHED


@pytest.mark.parametrize(
    ("wanted", "title"),
    [
        ("Cheerleader - Felix Jaehn Remix Radio Edit", "Cheerleader (Felix Jaehn Remix) (Radio Edit)"),
        ("Heads Will Roll - A-Trak Remix Radio Edit", "Heads Will Roll (A-Trak Remix Radio Edit)"),
        ("Friday - Dopamine Re-Edit", "Friday (Dopamine Re-Edit)"),
        ("Stereo Love - Original", "Stereo Love"),
        ("Free Fallin' - Live at the Nokia Theatre, Los Angeles, CA - December 2007",
         "Free Fallin' (Live at the Nokia Theatre, Los Angeles, CA - December 2007)"),
        ("Hug", "Hug 포옹"),
        ("烏 - Raven", "烏"),
        ("Ответа Нет", "Ответа Нет / Otveta Net"),
        ("untitled 02 | 06.23.2014.", "untitled 02 | 06.23.2014."),
    ],
)
async def test_the_same_version_written_differently(wanted, title):
    match = await find(want(wanted, "Ana"), song("x", title, "Ana", album="Album"))
    assert match.status is MATCHED


async def test_an_artist_under_two_names():
    assert (await find(want("0%", "god"), song("x", "0%", "지오디 (god)", album="A"))).status is MATCHED


async def test_part_of_a_title_in_another_script_is_not_the_song():
    match = await find(want("夜", "Ana"), song("x", "Gunjou (夜)", "Ana", album="A"))
    assert match.status is not MATCHED


@pytest.mark.parametrize("wanted", ["seesaw (Feat. IU)", "seesaw"])
async def test_a_title_and_a_guest_in_two_scripts(wanted):
    """A real one: Spotify has only the English names."""
    found = song("x", "삐그덕 (seesaw) (feat. 아이유(IU))", "Crush", album="wonderego", s=181)
    assert (await find(want(wanted, "Crush", "IU", s=181), found)).status is MATCHED


async def test_another_guest_in_two_scripts_is_another_recording():
    found = song("x", "삐그덕 (seesaw) (feat. 조이(JOY))", "Crush", album="wonderego", s=181)
    match = await find(want("seesaw (Feat. IU)", "Crush", "IU", s=181), found)
    assert match.status is not MATCHED


@pytest.mark.parametrize(
    ("wanted", "artist", "title", "credited"),
    [
        ("تباعاً تباعاً", "Sherine", "Tebaa'n Tebaa'n", "Sherine"),
        ("قصة حب - نسخة شرقي", "Ramy Ayach", "Qesset Hob-Oriental Version", "Ramy Ayach"),
        ("Yes! 東京", "EBiDAN (恵比寿学園男子部)", "Yes! 東京 - Yes! Tokyo", "EBiDAN Ebisu Gakuen Boys Club"),
    ],
)
async def test_a_name_in_another_script_is_offered_but_never_ticked(wanted, artist, title, credited):
    """Real ones. Nobody can tell from the letters alone, so a person has to."""
    track = want(wanted, artist)
    match = await find(track, song("x", title, credited, album="Album", s=201))
    assert match.status is UNCERTAIN and [v.id for v in match.choices] == ["x"]
    assert "another script" in match.reason and not match.choices[0].problem
    # It can then be downloaded.
    assert fits(track, song("x", title, credited, album="Album", s=201))


@pytest.mark.parametrize(
    ("title", "artist", "s", "album"),
    [
        ("Mabtefrahsh", "Sherine", 215, "Album"),
        ("Tebaa'n Tebaa'n", "Ana", 200, "Album"),
        ("Tebaa'n Tebaa'n (Live)", "Sherine", 200, "Album"),
        ("Tebaa'n Tebaa'n", "Sherine", 200, "Karaoke Hits"),
    ],
)
async def test_a_name_in_another_script_needs_the_artist_and_the_length(title, artist, s, album):
    match = await find(want("تباعاً تباعاً", "Sherine"), song("x", title, artist, album=album, s=s))
    assert match.status is MISSING


async def test_a_name_in_another_script_must_be_the_first_result():
    """RADWIMPS' "O&O" is as long as the song, and only one of many others by them."""
    others = [song("a", "Dada", "RADWIMPS", album="A", s=150), song("x", "O&O", "RADWIMPS", album="B")]
    assert (await find(want("夕星-ゆうづつ-", "RADWIMPS"), *others)).status is MISSING


@pytest.mark.parametrize("album", ["Karaoke Hits", "A Tribute to Ana", "Sped Up Hits", "The Remixes"])
async def test_an_album_of_other_versions_is_not_the_song(album):
    match = await find(want("Song", "Ana"), song("x", "Song", "Ana", album=album))
    assert match.status is not MATCHED


async def test_a_named_version_may_be_on_an_album_of_versions():
    """A real one: "NOT CUTE ANYMORE (Sped Up ver.)" is on "NOT CUTE ANYMORE (Holiday Remixes)"."""
    found = song("x", "Song (Sped Up ver.)", "Ana", album="Song (Holiday Remixes)")
    assert (await find(want("Song - Sped Up ver.", "Ana"), found)).status is MATCHED
    found["album"] = "Karaoke Hits"
    assert (await find(want("Song - Sped Up ver.", "Ana"), found)).status is not MATCHED


async def test_the_best_of_all_results_is_looked_at_not_the_first_three():
    others = [song(f"o{i}", "Song", "Ana", album="Live", s=230) for i in range(5)]
    youtube = YouTube(*others, song("right", "Song", "Ana", album="Album"))
    match = await find_videos(want("Song", "Ana"), youtube, 0.85)
    assert match.status is MATCHED and match.choices[0].id == "right"
    assert [c for c in youtube.calls if "watch" in c] == ["https://www.youtube.com/watch?v=right"]


# --- when YouTube doesn't answer --------------------------------------------------------

CLIP = {"id": "clip", "title": "Ana - Song", "channel": "Ana", "duration": 200, "channel_is_verified": True}


@pytest.mark.parametrize("fails", ["music.youtube.com", "watch?v=", "youtube.com"])
async def test_a_failed_request_is_not_called_not_found(fails):
    match = await find(
        want("Song", "Ana"), song("x", "Song", "Ana", album="Album"),
        plain=(CLIP,), fail={fails: ProviderError("timed out")},
    )
    assert match.status is UNCHECKED and "couldn't" in match.reason.lower()


class Answers:
    """Plays yt-dlp: fails signed out as told, and notes which requests used cookies."""

    def __init__(self, *errors: Exception) -> None:
        self.errors, self.signed_in = list(errors), []

    def __call__(self, url: str, extra: dict, *, cookiefile: str | None = None) -> dict:
        self.signed_in.append(cookiefile is not None)
        if cookiefile is None and self.errors:
            raise self.errors.pop(0)
        return {"id": "ok"}


def test_a_passing_error_is_tried_again_signed_out():
    """Signed in, YouTube Music hides album tracks: a timeout must not lead there."""
    answers = Answers(ProviderError("timed out"))
    assert SignedOutExtractor(lambda: "cookies.txt", answers)("u", {}) == {"id": "ok"}
    assert answers.signed_in == [False, False]
    with pytest.raises(ProviderError):
        SignedOutExtractor(lambda: "c", Answers(ProviderError("a"), ProviderError("b")))("u", {})


def test_cookies_are_for_what_needs_a_login():
    answers = Answers(ProviderError("age", needs_login=True))
    assert SignedOutExtractor(lambda: "cookies.txt", answers)("u", {}) == {"id": "ok"}
    assert answers.signed_in == [False, True]


async def test_nothing_is_ticked_from_a_signed_in_search():
    """It hides the artist's own track, so what it shows may be the wrong one."""
    answers = Answers(YouTubeRefused("no"))
    extract = SignedOutExtractor(lambda: "cookies.txt", answers)
    with pytest.raises(YouTubeRefused):
        extract("https://music.youtube.com/search?q=a#songs", {})


# --- reading the search page ------------------------------------------------------------


def renderer(*columns: list[str], badge: bool = False) -> dict:
    return {
        "playlistItemData": {"videoId": "tqxRidAWER8"},
        "flexColumns": [
            {"musicResponsiveListItemFlexColumnRenderer": {"text": {"runs": [{"text": t} for t in c]}}}
            for c in columns
        ],
        "badges": [{"musicInlineBadgeRenderer": {"icon": {"iconType": "MUSIC_EXPLICIT_BADGE"}}}]
        if badge else [],
    }


def read(*columns: list[str], badge: bool = False) -> dict:
    entry = MusicSearchIE()._music_reponsive_list_entry(renderer(*columns, badge=badge))
    return {k: entry.get(k) for k in ("id", "title", "artists", "album", "duration", "explicit")}


def test_what_youtube_music_lists_about_a_song():
    line = ["Eminem", " • ", "The Eminem Show", " • ", "4:51"]
    assert read(["Without Me"], line, ["3.4B plays"], badge=True) == {
        "id": "tqxRidAWER8", "title": "Without Me", "artists": ["Eminem"],
        "album": "The Eminem Show", "duration": 291, "explicit": True,
    }
    two = read(["Without Me"], ["A", " & ", "B", ", ", "C", " • ", "Album", " • ", "1:02:03"])
    assert two["artists"] == ["A", "B", "C"] and two["duration"] == 3723
    assert two["explicit"] is False
    assert read(["Song"], ["Ana"])["album"] is None


def test_yt_dlp_still_reads_the_list_where_this_hooks_in():
    """The method's name is yt-dlp's own, misspelling included."""
    assert callable(YoutubeTabBaseInfoExtractor._music_reponsive_list_entry)


# --- the same question about a video that is about to be downloaded ---------------------


def test_whether_a_video_still_is_the_wanted_song():
    track = want("Creep", "Radiohead", s=238)
    info = {"id": "x", "title": "Creep", "track": "Creep", "artists": ["Radiohead"],
            "channel": "Radiohead", "album": "Pablo Honey", "duration": 238}
    assert fits(track, info)
    assert not fits(track, {**info, "title": "Creep (Live)", "track": "Creep (Live)"})
    assert not fits(track, {**info, "title": "No Surprises", "track": "No Surprises"})
    assert not fits(track, {**info, "duration": 300})
