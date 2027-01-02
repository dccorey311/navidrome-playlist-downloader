"""Tests for ``DownloadOptions``, the value the add path carries whole."""

from __future__ import annotations

import dataclasses

import pytest

from download_options import DownloadOptions
from download_info import DownloadInfo


def test_repr_leaves_out_secrets():
    options = DownloadOptions(video_password="hunter2", ytdl_options_overrides={"cookiefile": "/secret"})
    text = repr(options)
    assert "hunter2" not in text
    assert "/secret" not in text


def test_keeps_its_own_copies_of_presets_and_overrides():
    presets = ["A"]
    overrides = {"x": 1}
    options = DownloadOptions(ytdl_options_presets=presets, ytdl_options_overrides=overrides)
    presets.append("B")
    overrides["y"] = 2
    assert options.ytdl_options_presets == ("A",)
    assert options.ytdl_options_overrides == {"x": 1}


def test_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        DownloadOptions().quality = "720"


def test_download_info_fields_build_a_download_info():
    options = DownloadOptions(download_type="audio", format="mp3", sponsorblock=True, audio_tags="none",
                              video_password="pw", clip_start=1.0, auto_start=False)
    fields = options.download_info_fields()
    assert "auto_start" not in fields
    info = DownloadInfo(id="i", title="t", url="u", error=None, entry=None, **fields)
    assert (info.download_type, info.format, info.sponsorblock, info.audio_tags, info.video_password,
            info.clip_start) == ("audio", "mp3", True, "none", "pw", 1.0)


FIXED = {
    "download_type": "audio", "format": "mp3", "quality": "best", "audio_tags": "with_cover",
    "folder": None, "custom_name_prefix": "", "split_by_chapters": False, "sponsorblock": False,
    "clip_start": None, "clip_end": None, "ytdl_options_presets": [], "ytdl_options_overrides": {},
    "video_password": None, "playlist_item_limit": 0,
}


def test_fixed_settings():
    options = DownloadOptions.fixed()
    fields = options.download_info_fields()
    assert {name: fields[name] for name in FIXED} == FIXED
    assert options.auto_start is True
    assert DownloadOptions.fixed(playlist_item_limit=5).playlist_item_limit == 5


def test_apply_to_replaces_every_stored_option():
    old = DownloadOptions(download_type="video", format="mp4", quality="720", folder="x", clip_end=66.0,
                          custom_name_prefix="p", split_by_chapters=True, sponsorblock=True,
                          audio_tags="none", ytdl_options_presets=["A"], ytdl_options_overrides={"a": 1},
                          video_password="pw", playlist_item_limit=3)
    info = DownloadInfo(id="i", title="t", url="u", error=None, entry=None, **old.download_info_fields())
    DownloadOptions.fixed().apply_to(info)
    assert {name: getattr(info, name) for name in FIXED} == FIXED
