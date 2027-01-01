# Playlist Downloader

A self-hosted web app for a music library in [Navidrome](https://www.navidrome.org/). Everyone
logs in with their own Navidrome account.

- **Download**: paste a video, channel or playlist link, and get MP3s in the best quality with
  tags and cover art. A start and end time cut a single song.
- **Import playlist**: paste a public Spotify or YouTube Music playlist. Its songs are matched
  against the library, you check the matches, and the playlist is created in your account.
  Songs the library lacks can be downloaded; for Spotify they are looked up on YouTube first
  and you confirm what is downloaded. Only the released track by the artist, with its album and
  at the song's length, counts as found. Live, sped-up, slowed, karaoke and cover versions are left
  out unless the playlist has them, and clean versions always are. A song that isn't found says why.
  One person imports at a time, and the others see who; it is the next one's turn when they press
  **Finish**, log out or do nothing for 30 minutes. A review and its search survive a restart.
- **My playlists**: rename, reorder, share, trim or delete your Navidrome playlists.

Every finished song is checked before it is saved: it must have a title, artist, album and one
square cover, play to its end, and be the song that was chosen. Otherwise it is **held back**, and
the page shows the reason.

Files are saved as `Artist - Song.mp3` directly in `/downloads`. Sorting them into the library is
left to another tool, such as beets with the script below. Once Navidrome has them, **Check again**
in the import, or pasting the same link later, finds them.

## Running it

Use [`docker-compose.yml`](docker-compose.yml) with the variables from
[`.env.example`](.env.example). The image is built by GitHub Actions for `linux/amd64` and tagged
`latest` and with the short commit SHA; set `IMAGE_TAG` to a SHA to stay on, or return to, a version.

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `NAVIDROME_NETWORK` | `navidrome_default` | (compose only) The Docker network Navidrome is on |
| `NAVIDROME_URL` | `http://navidrome:4533` | Navidrome, as reached from the container |
| `NAVIDROME_PUBLIC_URL` | same as `NAVIDROME_URL` | Navidrome's address for "Open in Navidrome" links |
| `SESSION_TTL_MINUTES` | `120` | Minutes without activity until a login ends |
| `MATCH_AUTO_TICK_THRESHOLD` | `0.85` | Score from which a match is ticked. From 0.60 it is shown as uncertain |
| `MAX_PLAYLIST_TRACKS` | `500` | Songs read from one playlist |
| `TRUSTED_PROXY_HEADER` | `CF-Connecting-IP` | Header with the visitor's real address, for the login limit. Empty: the connection's own |
| `UID` / `GID` | `1000` | User and group that own the files |

MeTube's settings for the server itself (`PORT`, `UMASK`, `CHOWN_DIRS`, `STATE_DIR`, `TEMP_DIR`,
`LOGLEVEL`, `MAX_CONCURRENT_DOWNLOADS`, `DELETE_FILE_ON_TRASHCAN`, `YTDL_OPTIONS` and so on) still
work. Those for formats, folders, file names and subscriptions have no effect.

The app works over plain HTTP on the local network and over HTTPS behind a proxy that sends
`X-Forwarded-Proto`, such as a Cloudflare Tunnel (`http://metube:8081` from a `cloudflared` on the
same Docker network). Five failed logins from one address lock it out for 15 minutes. Someone who
reaches port 8081 directly can invent the `TRUSTED_PROXY_HEADER`, so don't forward that port to the
internet.

YouTube sometimes answers "confirm you're not a bot". Uploading a `cookies.txt` in the Download
tab usually helps. yt-dlp is updated by a daily job, which also builds a new image; pull it to
stay current.

## Sorting with beets

[`beets/sort_songs.py`](beets/sort_songs.py) moves finished songs into the library with
[beets](https://beets.io). It runs in the beets container, started by
[`beets/watch.sh`](beets/watch.sh); put both in the folder with beets' `config.yaml`. The download
folder is `/Downloads` there and the library `/Music`. It needs the `lyrics` plugin.

- A song is taken once it hasn't changed for two minutes, and checked again, also when it was put
  there by hand. With ffmpeg in the container, it is played through as well.
- beets moves it and adds lyrics. It looks nothing up on MusicBrainz, which has turned songs into
  other versions of themselves.
- A song that fails, or that the library has already, goes to the hidden folder `.held` in the
  download folder, with the reason in a `.json` file next to it. The page shows that reason too. To
  try it again, move the song back. Nothing empties `.held` by itself.
- After a power cut it goes on where it was, without losing or doubling a song.
- If there is a `genres.py` next to it, that is run with `--apply` after new songs.

## Development

See [`AGENTS.md`](AGENTS.md) for the layout and the checks.

## Credits and license

Built on [MeTube](https://github.com/alexta69/metube) by Alex Shnitman and its contributors, whose
history this repository contains, and on [yt-dlp](https://github.com/yt-dlp/yt-dlp). This is a
modified version and not affiliated with MeTube, YouTube, Spotify or Navidrome.

Licensed under the [GNU AGPL v3](LICENSE). People who use the app over a network must be offered its
source: the page's footer links to it.
