"""The options of one download request, as a single value.

This app downloads music one way only, so nobody chooses any of them, except
where a song starts and ends (:meth:`DownloadOptions.clipped`):
:meth:`DownloadOptions.fixed` is the single definition of how a song is
downloaded. Everything that starts a download uses it: /add, /retry, the
queued and pending items restored at startup, and the Import tab. The other
values are still understood, because the saved history holds downloads made
with them.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class DownloadOptions:
    download_type: str = 'video'
    codec: str = 'auto'
    format: str = 'any'
    quality: str = 'best'
    folder: Optional[str] = None
    custom_name_prefix: str = ''
    playlist_item_limit: int = 0
    auto_start: bool = True
    split_by_chapters: bool = False
    chapter_template: Optional[str] = None
    subtitle_language: str = 'en'
    subtitle_mode: str = 'prefer_manual'
    ytdl_options_presets: tuple[str, ...] = ()
    # Left out of repr so logging a request cannot leak them: overrides can
    # carry cookies or credentials, and the password is a secret.
    ytdl_options_overrides: dict[str, Any] = field(default_factory=dict, repr=False)
    clip_start: Optional[float] = None
    clip_end: Optional[float] = None
    sponsorblock: bool = False
    audio_tags: str = 'with_cover'
    video_password: Optional[str] = field(default=None, repr=False)
    # The playlist songs this video was chosen for (see song_check.wanted_track).
    wanted: tuple[dict[str, Any], ...] = ()

    def __post_init__(self):
        # Own copies, so neither the caller's list/dict nor a later mutation
        # of one download's options can reach another download's.
        object.__setattr__(self, 'ytdl_options_presets', tuple(self.ytdl_options_presets or ()))
        object.__setattr__(self, 'ytdl_options_overrides', dict(self.ytdl_options_overrides or {}))

    @classmethod
    def fixed(cls, *, playlist_item_limit: int = 0) -> 'DownloadOptions':
        """The one way this app downloads: a whole song, as the best MP3, tagged."""
        return cls(
            download_type='audio',
            codec='auto',
            format='mp3',
            quality='best',
            audio_tags='with_cover',
            folder=None,
            custom_name_prefix='',
            split_by_chapters=False,
            sponsorblock=False,
            clip_start=None,
            clip_end=None,
            ytdl_options_presets=(),
            ytdl_options_overrides={},
            video_password=None,
            auto_start=True,
            playlist_item_limit=playlist_item_limit,
        )

    def clipped(self, start: Optional[float], end: Optional[float]) -> 'DownloadOptions':
        """These options for only the part of a song between two times, in seconds."""
        return self.replace(clip_start=start or None, clip_end=end)

    def apply_to(self, info) -> None:
        """Overwrite the options a stored download carries with these."""
        for name, value in self.download_info_fields().items():
            setattr(info, name, value)

    def replace(self, **changes) -> 'DownloadOptions':
        return dataclasses.replace(self, **changes)

    def download_info_fields(self) -> dict[str, Any]:
        """These options as DownloadInfo keyword arguments.

        auto_start is not one: it decides which queue the download goes to,
        and is not kept on the download itself.
        """
        values = {f.name: getattr(self, f.name) for f in dataclasses.fields(self)}
        del values['auto_start']
        values['ytdl_options_presets'] = list(self.ytdl_options_presets)
        values['wanted'] = list(self.wanted)
        return values
