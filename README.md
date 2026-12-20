# Navidrome Playlist Importer

A small self-hosted web app for a shared Navidrome server. A user pastes a Spotify or
YouTube Music playlist link and logs in with **their own** Navidrome account. The app
matches every track against the existing Navidrome library and shows the matches for
review. The user unticks wrong matches, then the playlist is created in **their**
account. Tracks that aren't in the library are listed as "missing".

**Nothing is ever downloaded or acquired.** The app only matches against what is already
in the library. It reads playlist metadata (titles, artists, durations) and nothing else.

Other features:

- Review screen with per-track checkboxes, a choice of the top 3 candidates, filters,
  bulk actions and counters.
- Create a new playlist or append to one you already have, optionally public.
- The missing tracks can be copied or saved as CSV.
- A playlist manager for your own playlists: view, remove tracks, reorder, rename,
  public/private, delete.

## How it works

| Piece | Details |
| --- | --- |
| Backend | Python 3.12, FastAPI, httpx, rapidfuzz, yt-dlp (metadata only) |
| Frontend | Vanilla JS single page served by FastAPI, dark theme, mobile friendly |
| State | No database. Sessions live in memory only; playlists live in Navidrome |
| Auth | Subsonic token auth. The password is used once to derive `md5(password + salt)` and is never stored |

Matching uses Subsonic `search3`. It tries "artist title", then "title", then the bare
title, and stops at the first query that returns songs. It scores up to 20 candidates by
title (heaviest), artist, duration (full credit within ±3 s, none beyond ±15 s) and a small
album bonus. A candidate marked live, remix, instrumental or acoustic is penalised when
the source track isn't.

- A score ≥ `MATCH_AUTO_TICK_THRESHOLD` is **matched** and ticked.
- A score from 0.60 up to the threshold is **uncertain** and unticked.
- Anything lower is **missing**.

## Configuration (environment variables)

| Variable | Default | Purpose |
| --- | --- | --- |
| `NAVIDROME_URL` | `http://navidrome:4533` | Navidrome as reached from the container. Fixed server-side, so users can never supply a URL |
| `NAVIDROME_PUBLIC_URL` | = `NAVIDROME_URL` | Public Navidrome address, used only for "Open in Navidrome" links |
| `SESSION_TTL_MINUTES` | `120` | Idle session expiry |
| `MATCH_AUTO_TICK_THRESHOLD` | `0.85` | Score at or above which a match is ticked automatically |
| `MAX_PLAYLIST_TRACKS` | `500` | Tracks imported per playlist (the rest are ignored, with a warning) |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `TRUSTED_PROXY_HEADER` | `CF-Connecting-IP` | Header with the real client IP, used for login rate limiting. Empty = use the socket peer |
| `COOKIE_SECURE` | `true` | Keep `true` behind HTTPS. `false` only for plain-http local testing |
| `FORWARDED_ALLOW_IPS` | `*` | Proxies uvicorn trusts for `X-Forwarded-Proto`/`-For` |
| `NAVIDROME_NETWORK` | `navidrome_default` | (compose only) the Docker network your Navidrome container is on |

Logins are limited to 5 failures per IP in 10 minutes, followed by a 15-minute lockout.

## Deploy with Portainer

1. Find your Navidrome network: run `docker network ls`, or look under Portainer >
   Networks. It is often `<stackname>_default`.
2. Portainer > **Stacks > Add stack**.
   - **Repository**: point it at this Git repository. The compose path is
     `docker-compose.yml`.
   - Or **Web editor**: paste `docker-compose.yml`.

   Either way Portainer only pulls the image. GitHub Actions
   (`.github/workflows/image.yml`) runs the tests and builds
   `ghcr.io/dccorey311/navidrome-playlist-importer` on every push to `main`, so nothing
   is built on the Docker host. This matters on TrueNAS, where the Portainer app can't
   run builds (`mkdir /.docker: permission denied`). Each image is also tagged with its
   short commit SHA; set `IMAGE_TAG` to pin one.
3. Under **Environment variables**, add the values from `.env.example`. At minimum set
   `NAVIDROME_NETWORK`, `NAVIDROME_URL` (e.g. `http://navidrome:4533`, using the Navidrome
   container or service name) and `NAVIDROME_PUBLIC_URL`.
4. Deploy. The container joins the Navidrome network and listens on port 8000 on that
   network only. No host port is published.

The container runs as a non-root user with a read-only root filesystem, all capabilities
dropped, `no-new-privileges`, a healthcheck (`/healthz`), resource limits and
`restart: unless-stopped`.

## Cloudflare Tunnel

1. In Cloudflare Zero Trust > **Networks > Tunnels**, open your tunnel and add a
   **Public hostname**, e.g. `playlists.example.com`, of type HTTP.
2. Set the URL to `http://playlist-importer:8000` (the compose service/container name).
   For that name to resolve, `cloudflared` must run on the same Docker network, either
   by adding it to `NAVIDROME_NETWORK` or by running it in the same stack. Otherwise,
   publish a host port and point the tunnel at `http://<host-ip>:<port>`. If you do,
   restrict that port to the tunnel host, because the IP header is only trustworthy
   when requests come through Cloudflare.
3. HTTPS ends at Cloudflare. The app keeps cookies `Secure`, reads the client IP from
   `CF-Connecting-IP` and trusts `X-Forwarded-Proto` from the proxy.
4. Optional extra layer: put a **Cloudflare Access** application in front of the hostname
   with an email allowlist (your friends' addresses). Users then pass Access first and
   log in to Navidrome second.

## Upgrading yt-dlp

YouTube changes often, so yt-dlp needs regular updates. It is pinned in
`requirements.txt`.

```sh
./scripts/upgrade-ytdlp.sh          # pins the latest release in requirements.txt
git commit -am "Bump yt-dlp" && git push
```

Wait for the **Build image** workflow on GitHub to finish, then in Portainer use
**Stacks > (stack) > Pull and redeploy** with "Re-pull image" enabled. You can also edit
the `yt-dlp==` line by hand and push.

## Development

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
ruff check .
COOKIE_SECURE=false NAVIDROME_URL=http://localhost:4533 \
  uvicorn --factory app.main:build_app --reload
```

The tests mock Navidrome with `httpx.MockTransport` (`tests/fake_navidrome.py`) and cover
the matcher, title cleaning, URL validation, the Subsonic client, the providers,
sessions/rate limiting and an end-to-end import → match → create flow.

## Known limitations

- **Spotify is scraped, not queried via an API.** The app reads the public embed page
  (`open.spotify.com/embed/playlist/<id>`). Spotify can change that page at any time;
  all parsing is in `app/providers/spotify_parse.py`, so a fix lives in one file.
- **Spotify truncation.** The embed page only lists about the first 100 tracks. The app
  reads the real count from the regular playlist page and warns: "Spotify only exposed
  N of M tracks." The embed doesn't include album names, so Spotify matches get no
  album bonus.
- **Private and personalised Spotify playlists** (Daily Mix, Discover Weekly and others)
  usually can't be read. Public editorial playlists do work.
- **YouTube titles are messy.** The app removes "(Official Video)", "[Official Audio]",
  "(Lyrics)", "HD" and similar, splits "Artist - Title", and strips " - Topic" and
  "VEVO" from channel names. Videos whose artist still can't be worked out get a full
  metadata lookup, capped at 30 per playlist. Expect more "uncertain" rows from YouTube
  than from Spotify.
- Sessions are in memory. Restarting the container logs everyone out and drops imports
  in progress.
- Reordering uses Navidrome's `createPlaylist` with `playlistId`, which replaces the
  song list. This is Navidrome behaviour; other Subsonic servers may differ.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| "Navidrome is unreachable" | Check that `NAVIDROME_URL` uses the container name and internal port, and that both containers share `NAVIDROME_NETWORK`: `docker exec playlist-importer python -c "import urllib.request;print(urllib.request.urlopen('http://navidrome:4533/ping').status)"` |
| Login works, then you get logged out right away | You're on plain http with `COOKIE_SECURE=true`. Use the HTTPS hostname, or set `COOKIE_SECURE=false` for local testing only |
| Everyone shares one rate-limit bucket | `TRUSTED_PROXY_HEADER` doesn't match what your proxy sends. Behind Cloudflare it is `CF-Connecting-IP` |
| "Wrong username or password" for a valid user | Navidrome token auth must be available for that user. LDAP/external-auth users can't use Subsonic token auth |
| Spotify "layout changed" error | Spotify changed the embed page. Update `app/providers/spotify_parse.py` |
| YouTube playlist fails to load | Upgrade yt-dlp (see above). Make sure the playlist is public or unlisted |
| Progress bar stalls behind a proxy | The UI falls back from SSE to polling automatically. If it still stalls, check proxy timeouts |
| Container unhealthy | `docker logs playlist-importer`. Logs are JSON lines and never contain passwords, tokens or playlist URLs |
