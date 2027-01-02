"""Finds a song on YouTube and scores the results like library songs.

A song is only found if it is the released track: a video has no album, so it would reach the
library as "[Unknown Album]" with a widescreen picture for a cover. YouTube Music lists artists,
album, length and the explicit mark of its songs, which shows the ones worth a look. The look
takes several seconds and settles it: what it says is what the file will say.

A censored version is never found. Whatever isn't found says why.
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Any
from urllib.parse import quote_plus

from rapidfuzz import fuzz

from navidrome.matcher import (
    MIN_ARTIST,
    TOP_N,
    UNCERTAIN_FLOOR,
    MatchStatus,
    ScoredCandidate,
    allowed_kinds,
    artist_similarity,
    build_queries,
    duration_similarity,
    same_title,
    same_version,
    score_candidate,
    title_similarity,
)
from navidrome.normalize import (
    album_kinds,
    clean_channel_name,
    clean_youtube_title,
    expose_extras,
    guests,
    is_labelled_clean,
    named_guests,
    normalize_text,
    other_script_parts,
    recording_kinds,
    search_title,
    search_title_bare,
    strip_clean_label,
    strip_featuring,
    strip_film_credit,
)
from navidrome.providers.base import ProviderError, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused, entry_to_track
from navidrome.subsonic import Song

LOOKUPS = 3
MIN_LIKELY_ARTIST = 0.6
MIN_LIKELY_TITLE = 0.7
RESULTS = 10

SEARCH_OPTIONS = {"extract_flat": True, "playlistend": RESULTS}
# Unlike when a playlist is read, a video that can't be played is of no use here.
VIDEO_OPTIONS = {
    "noplaylist": True,
    "ignore_no_formats_error": False,
    "format": "bestaudio/best",
}


_LYRICS = re.compile(r"lyric|letra|paroles|karaoke|traduc")
_FILMED = re.compile(r"\b(?:video|videoclip|clip|mv)\b")


class Why(IntEnum):
    """Why a song wasn't found; of several reasons, the highest says most."""

    NOTHING = 0
    ARTIST = 1
    VERSION = 2
    LENGTH = 3
    CLEAN = 4


_REASONS = {
    Why.NOTHING: "YouTube has no song with this name and artist.",
    Why.ARTIST: "YouTube only has songs with this name by another artist.",
    Why.VERSION: "YouTube only has other versions, such as a live recording, a remix or a cover.",
    Why.LENGTH: "What YouTube has differs in length, so it is probably another recording.",
    Why.CLEAN: "YouTube only has a clean version of this song.",
}
NO_ALBUM = "It has no album, so it would show up as [Unknown Album] and without a proper cover."
NO_COVER = "It only has a widescreen picture, which is no proper cover."
MAYBE_CLEAN = "YouTube doesn't say whether this is the explicit or the clean version."
UNSURE = "The name, artist or length isn't quite the same, so this needs a look."
TRANSLATED = "YouTube has its name in another script, so check that it is the same song."
UNREAD = "YouTube couldn't be read, so nobody knows whether it has this song. Search again."


@dataclass(frozen=True, slots=True)
class Video:
    id: str
    title: str
    channel: str
    duration_s: int | None
    score: float
    problem: str = ""  # why it must not be downloaded
    listed_title: str = ""  # what YouTube Music's search calls it, if that is different

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "channel": self.channel,
            "duration_s": self.duration_s,
            "score": self.score,
            "problem": self.problem,
            "url": watch_url(self.id),
        }


@dataclass(frozen=True, slots=True)
class VideoMatch:
    """``matched`` is found, ``uncertain`` needs a look, ``missing`` has no choices.

    ``unchecked`` is none of these: YouTube didn't answer. All but ``matched`` have a reason.
    """

    status: MatchStatus
    choices: tuple[Video, ...] = ()
    reason: str = ""

    def to_public(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "choices": [v.to_public() for v in self.choices],
            "reason": self.reason,
        }


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


class Uploader(IntEnum):
    SOMEBODY = 0
    ARTIST_BY_NAME = 1  # a channel anybody could have named like that
    ARTIST = 2  # the artist's verified channel, or the label's own delivery to YouTube


@dataclass(frozen=True, slots=True)
class _Upload:
    """A video that may be the song, and nothing but the song if there is no ``doubt``."""

    entry: dict[str, Any]
    found: ScoredCandidate
    uploader: Uploader
    recording: bool  # the very recording, from the artist
    doubt: str
    problem: str  # why it can't be downloaded: no album, or no cover
    lyrics: bool  # somebody else's lyric video
    order: tuple[Any, ...]  # best first


def _as_song(entry: dict[str, Any], track: SourceTrack) -> Song | None:
    """A video in the shape the matcher compares."""
    named = entry_to_track(entry)
    if named is None or not named.source_id:
        return None
    return Song(
        id=named.source_id,
        title=named.title,
        artist=", ".join(named.artists),
        artists=tuple(named.artists),
        # Spotify playlists don't name the album, so there is nothing to compare it with.
        album=(named.album or "") if track.album else "",
        duration_s=round(named.duration_ms / 1000) if named.duration_ms else None,
    )


def is_delivered(entry: dict[str, Any]) -> bool:
    """A label's own track, whose picture is its cover on a wide background."""
    return str(entry.get("description") or "").startswith("Provided to YouTube by")


def _has_cover(entry: dict[str, Any]) -> bool:
    sizes = [
        (thumb.get("width"), thumb.get("height"))
        for thumb in entry.get("thumbnails") or []
        if isinstance(thumb, dict) and thumb.get("width")
    ]
    return is_delivered(entry) or not sizes or any(width == height for width, height in sizes)


def _uploader(track: SourceTrack, entry: dict[str, Any], artist: float) -> Uploader:
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    if is_delivered(entry) and artist >= MIN_ARTIST:
        return Uploader.ARTIST
    name = clean_channel_name(channel)
    owner = Song(id="", title="", artist=name, artists=(), album="", duration_s=None)
    if (artist_similarity(track.artists, owner) or 0) < MIN_ARTIST:
        return Uploader.SOMEBODY
    return Uploader.ARTIST if entry.get("channel_is_verified") else Uploader.ARTIST_BY_NAME


def _same_name(track: SourceTrack, entry: dict[str, Any]) -> bool:
    """Whether the video's title is the song's and nothing else.

    What it says beyond that ("Olympics Closing Ceremony") is hardly ever a good sign, and no
    list of words could know it all.
    """
    # The "track" that YouTube knows can leave out what the title says.
    only_title = {k: entry.get(k) for k in ("id", "title", "channel", "uploader")}
    named = entry_to_track({**only_title, "title": expose_extras(str(entry.get("title") or ""))})
    if named is None:
        return False
    titles = [named.title]
    if entry.get("album"):  # the title of a released track is never "Artist - Song"
        titles.append(str(entry.get("title") or ""))
    wanted = strip_film_credit(track.title)
    return any(
        same_title(name, strip_film_credit(title))
        for name in (wanted, search_title_bare(wanted))
        for title in titles
    )


def _same_in_another_script(track: SourceTrack, title: str) -> bool:
    """ "Hug" and "Hug \ud3ec\uc639" are one song; "Hug (Live)" is another recording."""
    if normalize_text(track.title) == normalize_text(title):
        return True
    names = (track.title, strip_featuring(track.title), *other_script_parts(track.title))
    wanted = {normalize_text(name) for name in names} - {""}
    # What is in brackets can be another song's name: "Gunjou (\u591c)" isn't "\u591c".
    plain = re.sub(r"[\(\[\uff08][^\)\]\uff09]*[\)\]\uff09]", " ", title)
    found = {normalize_text(n) for n in (title, *other_script_parts(title)[:1])}
    found |= {normalize_text(n) for n in (plain, *other_script_parts(plain))}
    return bool(wanted & (found - {""}))


def _scripts(text: str) -> set[bool]:
    """Whether it has Latin letters (True), others (False) or both."""
    return {"LATIN" in unicodedata.name(c, "") for c in strip_featuring(text) if c.isalpha()}


def _translated_title(track: SourceTrack, title: str) -> bool:
    """Whether the two titles have no script in common, so that they can't be compared."""
    wanted, found = _scripts(track.title), _scripts(title)
    return bool(wanted and found) and not wanted & found


def _translated_artist(track: SourceTrack, song: Song) -> bool:
    """ "EBiDAN (\u6075\u6bd4\u5bff...)" can be "EBiDAN Ebisu Gakuen Boys Club"."""
    found = [f"{normalize_text(name)} " for name in song.artists]
    parts = {normalize_text(part) for name in track.artists for part in other_script_parts(name)}
    return any(name.startswith(f"{part} ") for name in found for part in parts - {""})


def _guests_present(track: SourceTrack, entry: dict[str, Any]) -> bool:
    """The song with its guest and the one without are two recordings."""
    credits = [str(a) for a in entry.get("artists") or []]
    if not credits:
        return True
    credited = normalize_text(" ".join([*credits, str(entry.get("title") or "")]))
    named = normalize_text(" ".join(named_guests(track.title)))
    names = (normalize_text(artist) for artist in track.artists)
    return all(fuzz.partial_ratio(n, credited) >= 80 for n in names if n and n in named)


def _kinds(track: SourceTrack, *texts: Any) -> frozenset[str]:
    found = (recording_kinds(str(t or ""), track.title, track.artists) for t in texts)
    return frozenset().union(*found)


def _other_guests(track: SourceTrack, title: str) -> bool:
    """Whether somebody sings along who isn't on the song: that is another recording of it."""
    known = normalize_text(" ".join([track.title, *track.artists]))
    title = clean_youtube_title(title)

    def on_it(name: str) -> bool:
        # "\uc544\uc774\uc720(IU)" has the name in both scripts.
        both = re.search(rf"{re.escape(name)}\s*\(([^()]+)\)", title)
        names = [normalize_text(name), normalize_text(both[1]) if both else ""]
        return any(n and n in known for n in names)

    return not all(on_it(name) for name in guests(title))


def _must_be_explicit(track: SourceTrack) -> bool:
    """A playlist with the clean version is given the real one."""
    return bool(track.explicit) or is_labelled_clean(track.title)


def _is_clean(entry: dict[str, Any], must_be_explicit: bool) -> bool:
    names = (entry.get("title"), entry.get("listed_title"), entry.get("album"))
    if entry.get("explicit") is not True and any(is_labelled_clean(str(n or "")) for n in names):
        return True
    return must_be_explicit and entry.get("explicit") is False


def _judge(
    track: SourceTrack, entry: dict[str, Any], threshold: float, *, must_be_explicit: bool = False
) -> _Upload | Why:
    """What to make of a video; or why it is another recording and must not be offered."""
    title = str(entry.get("title") or "")
    listed = str(entry.get("listed_title") or title)
    # YouTube translates titles, so the two can differ.
    same = _same_in_another_script(track, listed)
    artists = [str(a) for a in entry.get("artists") or []]
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    if same and not artists:
        artists = [clean_channel_name(channel)]
    elif artists and channel.endswith(" - Topic"):
        # The artist's own channel can have the name in the other script.
        artists.append(clean_channel_name(channel))
    song = _as_song({**entry, "artists": artists} if artists else entry, track)
    if song is None:
        return Why.NOTHING
    if same:
        song = replace(song, title=track.title)

    length = duration_similarity(track.duration_ms, song.duration_s)
    artist = artist_similarity(track.artists, song)
    translated = False
    if title_similarity(track.title, song.title) < MIN_LIKELY_TITLE:
        # Another song by the artist can be as long, but isn't what YouTube finds first.
        likely = not entry.get("rank") and length == 1 and (artist or 0) >= MIN_ARTIST
        if not (likely and _translated_title(track, listed)):
            return Why.NOTHING
        translated, song = True, replace(song, title=track.title)
    if artist is not None and artist < MIN_LIKELY_ARTIST:
        if length != 1 or not _translated_artist(track, song):
            return Why.ARTIST
        translated, song = True, replace(song, artists=tuple(track.artists))

    wanted = _kinds(track, track.title)
    kinds = _kinds(track, title, listed, None if same else entry.get("track"), song.artist)
    kinds |= _kinds(track, channel) - {"live"}  # "Live Nation" says nothing about the video
    album = str(entry.get("album") or "").strip()
    of_album = album_kinds(album, track.title, track.artists)
    # A version that the playlist names is often on an album of remixes.
    kinds |= of_album & {"cover", "instrumental"} if wanted else of_album
    if translated:
        kinds -= {"version"}  # the playlist may say so too, in its own script
    if kinds - allowed_kinds(wanted):
        return Why.VERSION
    score = score_candidate(track, song)
    if length == 0:
        return Why.LENGTH
    if score < UNCERTAIN_FLOOR:
        return Why.NOTHING
    if _is_clean(entry, must_be_explicit):
        return Why.CLEAN

    uploader = _uploader(track, entry, artist or 0)
    exact = (
        not translated
        and (length is None or length == 1)
        and wanted <= kinds
        and (same or _same_name(track, entry))
        and any(same_version(track, name, album) for name in (title, listed))
        and _guests_present(track, entry)
        and not _other_guests(track, title)
    )
    recording = (
        exact
        and uploader is not Uploader.SOMEBODY
        and artist is not None
        and artist >= MIN_ARTIST
        and score >= threshold
    )
    released = bool(album)
    problem = NO_ALBUM if not released else "" if _has_cover(entry) else NO_COVER
    doubt = ""
    if problem:
        doubt = problem
    elif translated:
        doubt = TRANSLATED
    elif not recording:
        doubt = UNSURE
    elif must_be_explicit and entry.get("explicit") is not True:
        doubt = MAYBE_CLEAN
    words = normalize_text(title)
    lyrics = uploader is Uploader.SOMEBODY and bool(_LYRICS.search(f"{words} {channel}".lower()))
    order = (
        bool(doubt),
        not recording,
        bool(problem),
        -uploader,
        lyrics,
        not exact,
        entry.get("explicit") is not True,
        bool(_FILMED.search(words)),  # the plain song rather than its music video
        -score,
        -(length or 0),
    )
    found = ScoredCandidate(song, score)
    return _Upload(entry, found, uploader, recording, doubt, problem, lyrics, order)


def _has_explicit_twin(track: SourceTrack, entries: list[dict[str, Any]]) -> bool:
    """Whether the same song is marked explicit: what isn't marked is then a clean version."""
    timeless = replace(track, duration_ms=None)
    for entry in entries:
        if entry.get("explicit") is True:
            judged = _judge(timeless, _as_listed(entry), 0)
            if isinstance(judged, _Upload) and judged.recording:
                return True
    return False


def _as_listed(entry: dict[str, Any]) -> dict[str, Any]:
    """A song in YouTube Music's list, which names its artists but no channel."""
    artists = entry.get("artists") or [""]
    return {"channel": artists[0], "channel_is_verified": True, **entry}


def fits(track: SourceTrack, info: dict[str, Any], listed_title: str = "") -> bool:
    """Whether a video is the song that somebody chose it for, going by what it says now."""
    judged = _judge(_plain(track), {**info, "listed_title": listed_title}, 0)
    return isinstance(judged, _Upload)


def _plain(track: SourceTrack) -> SourceTrack:
    return replace(track, title=strip_clean_label(track.title))


# Songs looked up on YouTube at the same time. Each one is several requests.
VIDEO_SEARCH_CONCURRENCY = 4
# Of their own: a request goes on after its search was cancelled. When YouTube hangs, a few
# cancelled searches would otherwise take every thread that matching and saving need.
_THREADS = ThreadPoolExecutor(VIDEO_SEARCH_CONCURRENCY, "youtube-search")


async def find_videos(
    source: SourceTrack, extract: Extractor, threshold: float, *, own: str | None = None
) -> VideoMatch:
    """Look a song up on YouTube Music, and on YouTube if the released track isn't there.

    Only the released track of the very recording is ``matched``. Other uploads of it are
    ``uncertain``, and other recordings (live, sped up, covers...) are left out.

    Only :class:`YouTubeRefused` is raised. After any other failed request a song that isn't
    found is ``unchecked``.

    *own* is the video of a YouTube playlist itself. It is taken if it is a released track,
    unless it is a clean version.
    """
    track = _plain(source)
    must_be_explicit = _must_be_explicit(source)
    failed = False
    whys = {Why.NOTHING}
    seen: list[dict[str, Any]] = []  # all that was listed
    looked_up: dict[str, dict[str, Any]] = {}
    uploads: list[_Upload] = []
    playlist_video: dict[str, Any] | None = None

    async def get(url: str, options: dict[str, Any]) -> dict[str, Any]:
        nonlocal failed
        try:
            return await asyncio.get_running_loop().run_in_executor(_THREADS, extract, url, options)
        except YouTubeRefused:
            raise
        except ProviderError as exc:
            failed = failed or not exc.gone
            return {}

    async def search(url: str) -> list[dict[str, Any]]:
        found = (await get(url, SEARCH_OPTIONS)).get("entries") or []
        found = [e for e in found if isinstance(e, dict) and e.get("id")]
        return [{**entry, "rank": rank} for rank, entry in enumerate(found)]

    def judge(entries: list[dict[str, Any]]) -> list[_Upload]:
        good = []
        for entry in entries:
            judged = _judge(track, entry, threshold, must_be_explicit=must_be_explicit)
            if isinstance(judged, _Upload):
                good.append(judged)
            else:
                whys.add(judged)
        return sorted(good, key=lambda upload: upload.order)

    async def look(listed: list[dict[str, Any]]) -> VideoMatch | None:
        """Look the best ones up until one of them is the song."""
        nonlocal uploads
        new = {str(e["id"]): e for e in listed if str(e["id"]) not in looked_up}
        for video_id, entry in list(new.items())[:LOOKUPS]:
            video = await get(watch_url(video_id), VIDEO_OPTIONS)
            if video:
                known = {key: entry.get(key) for key in ("explicit", "rank")}
                looked_up[video_id] = {**video, **known, "listed_title": entry.get("title")}
            uploads = judge(list(looked_up.values()))
            if uploads and not uploads[0].doubt:
                return VideoMatch(MatchStatus.MATCHED, (_video(uploads[0]),))
        return None

    async def music(words: str) -> VideoMatch | None:
        nonlocal must_be_explicit
        listed = await search(f"https://music.youtube.com/search?q={quote_plus(words)}#songs")
        seen.extend(listed)
        must_be_explicit = must_be_explicit or _has_explicit_twin(track, seen)
        if playlist_video:
            marked = any(e["id"] == own and e.get("explicit") is True for e in seen)
            if marked or not must_be_explicit:
                return VideoMatch(MatchStatus.MATCHED, (_playlist_video(playlist_video),))
        known = [_as_listed(e) for e in listed if e.get("artists")]
        # Without the artists there is only the title to go by.
        unknown = [e for e in listed if not e.get("artists") and _may_be(track, e)]
        unknown.sort(key=lambda e: _unlike(track, str(e.get("title") or "")))
        return await look([upload.entry for upload in judge(known)] + unknown)

    if own and (video := await get(watch_url(own), VIDEO_OPTIONS)):
        released = str(video.get("album") or "").strip() and _has_cover(video)
        if released and not _is_clean(video, must_be_explicit=False):
            playlist_video = {**video, "id": own}
            names = [str(a) for a in video.get("artists") or []] or track.artists
            track = replace(track, title=str(video.get("track") or track.title), artists=names)

    queries = _queries(track)
    for query in queries:
        if match := await music(query):
            return match
    results = judge(await search(f"ytsearch{RESULTS}:{queries[0]}"))
    if match := await look([upload.entry for upload in results]):
        return match

    # Other people's lyric videos are a last resort.
    choices = [u for u in uploads if not u.lyrics] or uploads
    if failed:
        status, reason = MatchStatus.UNCHECKED, UNREAD
    elif choices:
        status, reason = MatchStatus.UNCERTAIN, choices[0].doubt
    else:
        status, reason = MatchStatus.MISSING, _REASONS[max(whys)]
    return VideoMatch(status, tuple(_video(upload) for upload in choices[:TOP_N]), reason)


def _playlist_video(video: dict[str, Any]) -> Video:
    title, channel = str(video.get("title") or ""), str(video.get("channel") or "")
    duration = video.get("duration")
    return Video(str(video["id"]), title, channel, duration and round(duration), 1.0)


def _queries(track: SourceTrack) -> list[str]:
    """The song as the playlist has it, then with the second artist or without the version."""
    first = build_queries(track)[0]
    if len(track.artists) > 1:
        second = f"{' '.join(track.artists[:2])} {search_title(track.title)}"
    else:
        second = " ".join([*track.artists, search_title_bare(track.title)])
    return [first] if second.lower() == first.lower() else [first, second]


def _may_be(track: SourceTrack, entry: dict[str, Any]) -> bool:
    title = str(entry.get("title") or "")
    named = _same_in_another_script(track, title)
    if not named and title_similarity(track.title, title) < MIN_LIKELY_TITLE:
        return False
    return _kinds(track, title) <= allowed_kinds(_kinds(track, track.title))


def _unlike(track: SourceTrack, title: str) -> tuple[bool, bool]:
    same = same_title(track.title, title) or _same_in_another_script(track, title)
    return not same, not same_version(track, title)


def _video(upload: _Upload) -> Video:
    entry, found = upload.entry, upload.found
    return Video(
        id=found.song.id,
        title=str(entry.get("title") or found.song.title),
        channel=str(entry.get("channel") or found.song.artist),
        duration_s=found.song.duration_s,
        score=found.score,
        problem=upload.problem,
        listed_title=str(entry.get("listed_title") or ""),
    )
