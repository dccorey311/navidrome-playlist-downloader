"""Tests for conservative audio metadata enrichment."""

from __future__ import annotations

from music_metadata import MusicMetadataPreProcessor


def _preprocess(source_entry, info):
    processor = MusicMetadataPreProcessor(source_entry=source_entry)
    _, result = processor.run(info)
    return result


def test_album_uses_existing_order_and_total_when_track_number_is_missing():
    result = _preprocess(
        {
            'playlist_index': '03',
            'playlist_count': 12,
            'playlist_title': 'Example Album',
        },
        {'title': 'Track', 'album': 'Example Album'},
    )

    assert result['track_number'] == '3/12'
    assert result['album'] == 'Example Album'


def test_official_track_number_wins_over_album_order():
    result = _preprocess(
        {'playlist_index': 3, 'playlist_count': 12},
        {'track_number': 7, 'album': 'Official Album'},
    )

    assert result['track_number'] == '7/12'
    assert result['album'] == 'Official Album'


def test_inline_official_track_total_is_preserved():
    result = _preprocess(
        {'playlist_count': 12},
        {'track_number': '4/10', 'album': 'Official Album'},
    )

    assert result['track_number'] == '4/10'


def test_source_track_number_and_total_are_retained_from_flat_extraction():
    result = _preprocess(
        {'track_number': 2, 'track_count': 9, 'playlist_index': 4},
        {'title': 'Track'},
    )

    assert result['track_number'] == '2/9'


def test_the_title_of_a_playlist_is_never_taken_for_an_album():
    result = _preprocess({'playlist_title': 'Road Trip'}, {'track_number': 4})

    assert 'album' not in result
    assert result['track_number'] == 4


def test_the_year_is_that_of_the_release_not_of_the_upload():
    assert _preprocess({}, {'release_year': 1980, 'upload_date': '20180719'})['meta_date'] == '1980'
    assert _preprocess({}, {'release_date': '19751031'})['meta_date'] == '1975'
    assert 'meta_date' not in _preprocess({}, {'upload_date': '20180719'})


def test_invisible_characters_are_no_name():
    result = _preprocess({}, {'album': '\x00\u200b ', 'title': 'So\x07ng', 'artists': ['\ufeffAna', '\u200b']})
    assert (result['album'], result['title'], result['artists']) == ('', 'Song', ['Ana'])


def test_playlist_without_extractor_album_signals_is_not_changed():
    result = _preprocess(
        {
            'playlist_index': 3,
            'playlist_count': 12,
            'playlist_title': 'Example Playlist',
        },
        {'title': 'Track'},
    )

    assert 'album' not in result
    assert 'track_number' not in result


def test_regular_video_artwork_is_not_changed():
    thumbnails = [
        {'url': 'square.jpg', 'width': 500, 'height': 500},
        {'url': 'landscape.jpg', 'width': 1280, 'height': 720},
    ]
    result = _preprocess({}, {'title': 'Regular Video', 'thumbnails': thumbnails.copy()})

    assert result['thumbnails'] == thumbnails
    assert 'thumbnail' not in result


def test_music_audio_prefers_largest_existing_square_thumbnail():
    result = _preprocess(
        {},
        {
            'track': 'Track',
            'thumbnails': [
                {'url': 'small-square.jpg', 'width': 200, 'height': 200},
                {'url': 'large-square.jpg', 'width': 1000, 'height': 1000},
                {'url': 'landscape.jpg', 'width': 1280, 'height': 720},
            ],
        },
    )

    # Tried twice before yt-dlp goes on to the widescreen one.
    assert [t['url'] for t in result['thumbnails'][-3:]] == [
        'landscape.jpg', 'large-square.jpg', 'large-square.jpg']
    assert result['thumbnail'] == 'large-square.jpg'


def test_landscape_only_music_artwork_keeps_existing_order():
    thumbnails = [
        {'url': 'small.jpg', 'width': 640, 'height': 360},
        {'url': 'large.jpg', 'width': 1280, 'height': 720},
    ]
    result = _preprocess(
        {},
        {'track': 'Track', 'thumbnails': thumbnails.copy()},
    )

    assert result['thumbnails'] == thumbnails
    assert 'thumbnail' not in result
