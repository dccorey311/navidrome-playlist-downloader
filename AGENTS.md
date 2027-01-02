# Agent guidelines

Playlist Downloader = [MeTube](https://github.com/alexta69/metube) trimmed to music, plus a
Navidrome playlist importer. One aiohttp server, one Angular page, one login.

## Rules

- Every download is the same: MP3, best quality, tags and cover, directly in `/downloads`,
  named `Artist - Song.mp3`. No request, saved option or environment variable may change that
  (`app/download_options.py`, `app/naming.py`). The one choice is a start and end time for a
  single song in the Download tab; a `clip` tag tells such a file from the whole song.
- No song may reach the library without an album, tags or a square cover, damaged, or as another
  song or version than was chosen. `song_check.py` looks at the finished file itself before it
  gets its name in `/downloads`; `beets/sort_songs.py` does so again on the way into the library.
  The two have the same rules (`test_sort_songs.py` compares them). What fails is held back, with
  the reason on the page. Never let one through to make a download succeed.
- The app never moves, renames or sorts finished files, and a finished download never counts
  as "in the library". `beets/sort_songs.py` and Navidrome do that part. It runs in the beets
  container, so it only uses Python's own modules, mutagen, `beet` and ffmpeg. All the app reads
  of it is the reasons in `/downloads/.held` (`held_songs.py`).
- Every route needs a login unless `app/navidrome/security.py` lists it as public, and every
  change needs the CSRF token. `test_login.py` checks each route.
- Never store or log passwords or Subsonic tokens. Never serve the state directory.
- The browser may only queue videos an import's own playlist or search returned
  (`ImportJob.video_ids`), apart from the URL box.
- Keep the names and formats of the files in `/downloads/.metube`: old ones must still load.
- One person at a time imports (`app/navidrome/turn.py`): every route that works on an import
  takes the turn, and what a page asks for by itself must not keep it, or a session, alive.
- Matching reads the library once per import and works in memory (`library.py`); no Navidrome
  request per song.
- A YouTube search is `matched` only for the released track itself: by the artist, with an album
  and at the song's length. A video without an album can't be picked. Live, altered (sped up,
  slowed...), cover and other versions are left out unless the playlist asks for them, and clean
  versions always, also when the playlist has the clean one (`video_search.py`, `recording_kinds`
  in `normalize.py`). A name that YouTube has in another script can't
  be compared, so it is offered but never ticked. Every song that isn't found has a reason. The library matcher doesn't use
  these rules.
- Nothing may get lost silently: imports, searches and the queue are written to disk before the
  page is told (`imports.py`, `PersistentQueue`). When YouTube refuses, searching and downloading
  stop for a while instead of asking on.
- Songs are searched for without the uploaded cookies (`SignedOutExtractor`): signed in, YouTube
  Music can hide the artist's own track. Downloads and playlists do use the cookies. Test a change
  to the search with cookies uploaded, as the server has them.
- No new settings, database or external metadata lookups.
- URLs go through `url_guard.py`; anything that becomes a path is untrusted.

## Layout

- `app/main.py`, `app/ytdl.py`: server and download queue, from MeTube, in MeTube's style.
- `app/download_process.py`, `app/download_info.py`, `app/persistent_queue.py`, `app/confined_ydl.py`,
  `app/ydl_loggers.py`: split from MeTube's `ytdl.py`. A download and the process it runs in, what
  is known about it, the saved lists, where yt-dlp may write, what yt-dlp said. Put a change that
  MeTube makes to its `ytdl.py` in the matching one. `ytdl.py` must keep importing `DownloadInfo`:
  the oldest saved lists look for it there.
- `app/song_check.py`, `app/held_songs.py`, `app/cookie_file.py`: the check of a finished song, the
  reasons from beets' side, the check of uploaded cookies.
- `beets/`: the sorting script for the beets container. Not part of the image.
- `app/navidrome/`: login, importer, matcher, YouTube search, playlist manager. `ruff format`.
- `ui/src/app/components/`: `shell` (navbar, tabs), `download-tab`, `import-tab`,
  `playlists-tab`, `login`. Standalone, OnPush. What the tabs share in looks is in
  `styles/_sections.sass`.

## Checks

```bash
uv sync && uv run ruff check && uv run pytest -q      # Linux; needs ffmpeg for all tests
cd ui && pnpm install && pnpm run lint && pnpm exec ng test --watch=false && pnpm run build
```

Every push to `main` is released as `latest`. `update-yt-dlp.yml` bumps yt-dlp daily.
