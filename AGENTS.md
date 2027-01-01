# Agent guidelines

Playlist Downloader = [MeTube](https://github.com/alexta69/metube) trimmed to music, plus a
Navidrome playlist importer. One aiohttp server, one Angular page, one login.

## Rules

- Every download is the same: MP3, best quality, tags and cover, directly in `/downloads`,
  named `Artist - Song.mp3`. No request, saved option or environment variable may change that
  (`app/download_options.py`, `app/naming.py`). The one choice is a start and end time for a
  single song in the Download tab; a `clip` tag tells such a file from the whole song.
- The app never moves, renames or sorts finished files, and a finished download never counts
  as "in the library". beets and Navidrome do that part.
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
- A YouTube search is `matched` only for the artist's own upload of the very recording, at the
  song's length. A released track (one with an album) goes before the artist's video, which would
  reach the library without an album. Other people's uploads are `uncertain`; live, altered
  (sped up, slowed...), cover and other versions are left out unless the playlist asks for them
  (`video_search.py`, `recording_kinds` in `normalize.py`). The library matcher doesn't use these rules.
- Songs are searched for without the uploaded cookies (`SignedOutExtractor`): signed in, YouTube
  Music can hide the artist's own track. Downloads and playlists do use the cookies. Test a change
  to the search with cookies uploaded, as the server has them.
- No new settings, database or external metadata lookups.
- URLs go through `url_guard.py`; anything that becomes a path is untrusted.

## Layout

- `app/main.py`, `app/ytdl.py`: server and download queue, from MeTube, in MeTube's style.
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
