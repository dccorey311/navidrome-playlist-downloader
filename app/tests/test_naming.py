"""File names and tags: ``Artist - Song.mp3``, and what happens when two songs share one."""

from __future__ import annotations

import os
import threading

import pytest
from mutagen.id3 import COMM, ID3, TXXX

from naming import (
    AlreadyDownloaded,
    NameClaims,
    SongNamePreProcessor,
    file_stem,
    song_name,
    source_key,
    video_key,
)


def stem(**info):
    return file_stem(song_name(info))


@pytest.mark.parametrize("info, expected", [
    # YouTube's own music data.
    ({"artists": ["Daft Punk"], "track": "One More Time", "title": "whatever", "channel": "Daft Punk - Topic"},
     "Daft Punk - One More Time"),
    ({"artists": ["Daft Punk", "Pharrell Williams", "Nile Rodgers"], "track": "Get Lucky"},
     "Daft Punk - Get Lucky"),
    ({"artist": "Justice", "track": "Hurricane (feat. SZA) [From GTAVI]"}, "Justice - Hurricane [From GTAVI]"),
    ({"artist": "Calvin Harris feat. Rihanna", "track": "This Is What You Came For (feat. Rihanna)"},
     "Calvin Harris - This Is What You Came For"),
    ({"artists": ["Tyler, The Creator"], "track": "EARFQUAKE"}, "Tyler, The Creator - EARFQUAKE"),
    ({"artists": ["Simon & Garfunkel"], "track": "The Boxer"}, "Simon & Garfunkel - The Boxer"),
    # Which recording it is stays in the name.
    ({"artists": ["Nirvana"], "track": "Lithium (Live)"}, "Nirvana - Lithium (Live)"),
    # The artist is never repeated.
    ({"artists": ["Daft Punk"], "title": "Daft Punk - One More Time (Official Video)"}, "Daft Punk - One More Time"),
    ({"artists": ["Daft Punk"], "track": "Daft Punk - One More Time"}, "Daft Punk - One More Time"),
    ({"title": "Daft Punk - Daft Punk - One More Time", "channel": "Daft Punk"}, "Daft Punk - One More Time"),
    # "Artist - Song" titles.
    ({"title": "Daft Punk - One More Time (Official Video)", "channel": "Some Uploader"}, "Daft Punk - One More Time"),
    ({"title": "Rick Astley - Never Gonna Give You Up (Official Video) [4K]", "channel": "RickAstleyVEVO"},
     "Rick Astley - Never Gonna Give You Up"),
    ({"title": "Eminem - Stan ft. Dido (Official Video)", "channel": "EminemVEVO"}, "Eminem - Stan"),
    ({"title": "Eminem ft. Dido - Stan", "channel": "x"}, "Eminem - Stan"),
    ({"title": "One More Time - Daft Punk", "channel": "Daft Punk"}, "Daft Punk - One More Time"),
    ({"title": "Drake, Future - Life Is Good", "channel": "Drake"}, "Drake - Life Is Good"),
    ({"title": "Earth, Wind & Fire - September", "channel": "Earth, Wind & Fire"}, "Earth, Wind & Fire - September"),
    ({"title": "Simon & Garfunkel - Mrs. Robinson", "channel": "x"}, "Simon & Garfunkel - Mrs. Robinson"),
    ({"title": "Black Sabbath - Black Sabbath", "channel": "Black Sabbath"}, "Black Sabbath - Black Sabbath"),
    # Topic and VEVO channels.
    ({"title": "Around the World", "channel": "Daft Punk - Topic"}, "Daft Punk - Around the World"),
    ({"title": "Hello", "channel": "AdeleVEVO"}, "Adele - Hello"),
    # Nothing to go by: channel and video title, never NA.
    ({"title": "Relaxing rain", "channel": "Rain Sounds"}, "Rain Sounds - Relaxing rain"),
    ({"title": "Relaxing rain", "uploader": "Rain Sounds"}, "Rain Sounds - Relaxing rain"),
    ({"title": "Relaxing rain", "channel": None, "artist": None, "track": None}, "Unknown Artist - Relaxing rain"),
    ({"id": "abc", "title": ""}, "Unknown Artist - abc"),
    ({"title": "Daft Punk | One More Time", "channel": "Daft Punk"}, "Daft Punk - One More Time"),
])
def test_file_stem(info, expected):
    assert stem(**info) == expected


@pytest.mark.parametrize("info", [
    {"artists": ["AC/DC"], "track": "Back In Black"},
    {"title": "AC/DC - Back In Black (Official Video)", "channel": "acdcVEVO"},
    {"title": "Back In Black", "channel": "AC/DC - Topic"},
])
def test_a_slash_makes_no_folder(info):
    name = stem(**info)
    assert "/" not in name and "\\" not in name
    assert name.startswith("AC") and name.endswith("DC - Back In Black")


def test_hostile_names_stay_one_visible_component():
    for artist, track in ((".hidden", "x"), ("..", "../../etc/passwd"), ("a\x00b", "c\nd"), ("C:\\x", "y?*")):
        name = stem(artists=[artist], track=track)
        assert os.path.basename(name) == name
        assert not name.startswith(".")
        assert not any(c in name for c in '\x00\n/\\?*:')


def test_long_names_are_shortened_and_keep_the_song():
    name = stem(artists=["é" * 300], track="Song " * 100)
    assert len(name.encode()) <= 180
    assert " - Song" in name


def test_video_key():
    keys = {video_key(u) for u in (
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "https://youtu.be/dQw4w9WgXcQ",
        "https://music.youtube.com/watch?list=RD&v=dQw4w9WgXcQ", "https://www.youtube.com/shorts/dQw4w9WgXcQ")}
    assert keys == {"youtube:dQw4w9WgXcQ"}
    assert video_key("https://example.com/a") == "https://example.com/a"


def write_song(folder, name, url=None, description=None):
    path = os.path.join(folder, name)
    tags = ID3()
    if url:
        tags.add(TXXX(encoding=3, desc="purl", text=[url]))
        tags.add(COMM(encoding=3, lang="eng", desc="", text=[url]))
    if description:
        tags.add(TXXX(encoding=3, desc="synopsis", text=[description]))
    tags.save(path)
    return path


def yt(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


A, B = "aaaaaaaaaaa", "bbbbbbbbbbb"


def test_source_key_ignores_links_in_the_description(tmp_path):
    assert source_key(write_song(tmp_path, "a.mp3", yt(A), f"see {yt(B)}")) == f"youtube:{A}"
    assert source_key(write_song(tmp_path, "b.mp3", None, yt(B))) is None
    (tmp_path / "c.mp3").write_bytes(b"no tags here")
    assert source_key(str(tmp_path / "c.mp3")) is None


@pytest.fixture
def folders(tmp_path):
    songs, claims = tmp_path / "songs", tmp_path / "claims"
    songs.mkdir()
    claims.mkdir()
    return str(songs), str(claims)


def choose(folders, owner, video_id, name="X - Y"):
    songs, claims = folders
    return NameClaims(claims, owner).choose(songs, name, video_id, f"youtube:{video_id}")


def test_free_name_is_used_as_is(folders):
    assert choose(folders, "1", A) == "X - Y"


def test_name_taken_by_another_video_gets_the_id(folders):
    write_song(folders[0], "X - Y.mp3", yt(A))
    assert choose(folders, "1", B) == f"X - Y [{B}]"


def test_name_taken_by_a_file_of_unknown_origin_gets_the_id(folders):
    write_song(folders[0], "X - Y.mp3")
    assert choose(folders, "1", B) == f"X - Y [{B}]"


def test_same_video_is_not_downloaded_twice(folders):
    path = write_song(folders[0], "X - Y.mp3", yt(A))
    with pytest.raises(AlreadyDownloaded) as caught:
        choose(folders, "1", A)
    assert caught.value.path == path


def test_same_video_saved_under_its_id_is_not_downloaded_twice(folders):
    """Also once the file that forced the ID into the name has been sorted away."""
    path = write_song(folders[0], f"X - Y [{B}].mp3", yt(B))
    with pytest.raises(AlreadyDownloaded) as caught:
        choose(folders, "1", B)
    assert caught.value.path == path


def test_two_videos_downloading_at_once_get_two_names(folders):
    assert choose(folders, "1", A) == "X - Y"
    assert choose(folders, "2", B) == f"X - Y [{B}]"
    assert choose(folders, "3", "ccccccccccc", "x - y") == "x - y [ccccccccccc]"


def test_many_videos_racing_for_one_name_all_differ(folders):
    chosen, start = [], threading.Barrier(12)

    def run(i):
        start.wait()
        chosen.append(choose(folders, str(i), f"{i:011d}"))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(set(chosen)) == 12
    assert chosen.count("X - Y") == 1


def test_same_video_running_twice_waits_and_then_finds_the_file(folders):
    assert choose(folders, "1", A) == "X - Y"
    result = []

    def second():
        try:
            result.append(choose(folders, "2", A))
        except AlreadyDownloaded as exc:
            result.append(exc)

    thread = threading.Thread(target=second)
    thread.start()
    thread.join(0.6)
    assert thread.is_alive() and not result
    write_song(folders[0], "X - Y.mp3", yt(A))
    NameClaims(folders[1], "1").release_all()
    thread.join(5)
    assert isinstance(result[0], AlreadyDownloaded)


def test_same_video_takes_over_when_the_first_one_failed(folders):
    choose(folders, "1", A)
    NameClaims(folders[1], "1").release_all()
    assert choose(folders, "2", A) == "X - Y"


def test_release_leaves_other_downloads_alone(folders):
    choose(folders, "1", A)
    choose(folders, "2", B, "Other - Song")
    NameClaims(folders[1], "1").release_all()
    assert len(os.listdir(folders[1])) == 1


def run_step(folders, info):
    step = SongNamePreProcessor(None, directory=folders[0], claims=NameClaims(folders[1], "1"))
    return step.run(info)[1]


def test_cleaned_values_become_the_tags_when_youtube_has_none(folders):
    info = run_step(folders, {"id": A, "webpage_url": yt(A), "channel": "x",
                              "title": "Daft Punk - One More Time (Official Video)"})
    assert (info["artist"], info["artists"], info["track"]) == ("Daft Punk", ["Daft Punk"], "One More Time")
    assert info["song_file_name"] == "Daft Punk - One More Time"


def test_youtubes_own_artists_and_title_are_kept_in_the_tags(folders):
    artists = ["Daft Punk", "Pharrell Williams"]
    info = run_step(folders, {"id": A, "webpage_url": yt(A), "artists": list(artists),
                              "artist": ", ".join(artists), "track": "Get Lucky (feat. Pharrell Williams)"})
    assert info["artists"] == artists
    assert info["artist"] == "Daft Punk, Pharrell Williams"
    assert info["track"] == "Get Lucky (feat. Pharrell Williams)"
    assert info["song_file_name"] == "Daft Punk - Get Lucky"
