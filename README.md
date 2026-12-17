<p align="center">
  <img src="docs/assets/logo.png" alt="Kerrang!, Scuzz and P-Rock logos" width="720" />
</p>

<h1 align="center">Kerrang! TV 00s</h1>

<p align="center">
  <b>Three always-on IPTV channels that recreate 2000s UK rock music television: Kerrang!, Scuzz and P-Rock, built from YouTube music videos.</b><br />
  Real linear channels with a station logo, now-playing captions, idents between videos, an M3U playlist and an XMLTV guide. Run it in Docker, point your IPTV app at one URL.
</p>

<p align="center">
  <a href="LICENSE"><img alt="MIT licence" src="https://img.shields.io/badge/licence-MIT-green" /></a>
  <a href="https://ko-fi.com/nikorag"><img alt="Support on Ko-fi" src="https://img.shields.io/badge/Ko--fi-support-ff5e5b?logo=ko-fi&logoColor=white" /></a>
  <a href="https://github.com/Nikorag/KerrangTV/actions/workflows/docker.yml"><img alt="Docker image build" src="https://img.shields.io/github/actions/workflow/status/Nikorag/KerrangTV/docker.yml?branch=main&label=image" /></a>
  <a href="https://github.com/Nikorag/KerrangTV/pkgs/container/kerrangtv"><img alt="Docker image on GHCR" src="https://img.shields.io/badge/ghcr.io-kerrangtv-2496ed?logo=docker&logoColor=white" /></a>
  <img alt="Python 3.13" src="https://img.shields.io/badge/python-3.13-3776ab?logo=python&logoColor=white" />
  <img alt="aiohttp" src="https://img.shields.io/badge/aiohttp-2c5bb4?logo=aiohttp&logoColor=white" />
  <img alt="FFmpeg" src="https://img.shields.io/badge/FFmpeg-007808?logo=ffmpeg&logoColor=white" />
  <img alt="Formats: M3U and XMLTV" src="https://img.shields.io/badge/format-M3U%20%7C%20XMLTV-lightgrey" />
  <img alt="No GPU needed" src="https://img.shields.io/badge/GPU-not%20needed-lightgrey" />
</p>

---

## What it does

Kerrang! TV 00s is for people who run their own IPTV setup and miss switching on a rock music channel and just leaving it on. It turns a library of YouTube music videos into three channels that behave like the real thing did around 2005:

1. **They are always on.** Each channel has a schedule that runs against the clock, 24 hours a day. Tune in and you join whatever is playing, part-way through, like real TV. It is not a shuffle that starts when you press play.
2. **Each channel has its own flavour.** One shared library, three different mixes:

   | # | Channel | What it plays | Stream |
   |---|---|---|---|
   | 400 | **Kerrang! TV 00s** | The all-rounder: rock, nu-metal, pop-punk, emo and metal | `/stream.ts` |
   | 401 | **Scuzz 00s** | Leans heavier: metal, metalcore, nu-metal, industrial. Slipknot, Bring Me the Horizon, Bullet for My Valentine | `/stream/scuzz.ts` |
   | 402 | **P-Rock 00s** | Leans punk: punk, skate punk, ska punk, pop-punk. NOFX, The Bouncing Souls, Hot Water Music | `/stream/prock.ts` |

3. **It looks like a music channel.** The station logo sits top-right, the artist and song title appear bottom-left at the start of each video, and idents play between videos.
4. **It plugs into what you already use.** One M3U playlist and one XMLTV guide cover all three channels, so they drop straight into [Dispatcharr](https://github.com/Dispatcharr/Dispatcharr), TiviMate, Jellyfin, Plex, TVHeadend or VLC.

It runs entirely on your own hardware. There is no account and no API key. Videos are streamed from YouTube while somebody is watching; nothing is downloaded or stored.

> **Read this first: content and trademarks.** This project plays videos from YouTube for personal, private viewing. It stores nothing and bypasses no DRM, but automated playback outside YouTube's own player is not something YouTube's Terms of Service permit, so use it at your own discretion and do not expose it to the internet. See [Legal](#legal) for the channel names and logos.

## Screenshots

<p align="center">
  <img src="docs/assets/screenshot-onscreen-scuzz.jpg" alt="Scuzz on screen: station logo top-right and the artist and title caption bottom-left at the start of a video" width="420" />
  <img src="docs/assets/screenshot-onscreen-kerrang.jpg" alt="Kerrang! on screen with its logo and now-playing caption" width="420" />
</p>

<p align="center">
  <img src="docs/assets/screenshot-dashboard.png" alt="Dashboard: what is on air, all three channels with who is watching, library totals, CPU and memory, what is coming up, and the IPTV URLs" width="860" />
</p>

<p align="center">
  <img src="docs/assets/screenshot-schedule.png" alt="Schedule for Scuzz: the item on air, everything planned after it, and the playback history" width="860" />
</p>

<p align="center">
  <img src="docs/assets/screenshot-library.png" alt="Library: every video with artist, title, year, genre, category, which channels it may air on, and its availability status" width="860" />
</p>

<p align="center">
  <img src="docs/assets/screenshot-settings.png" alt="Settings for P-Rock: channel identity, shared stream settings, and the genre and artist weights that give the channel its flavour" width="560" />
  <img src="docs/assets/screenshot-mobile-dashboard.jpg" alt="Dashboard on a phone" width="240" />
</p>

## Features

- **Real linear channels.** Each channel is a timeline stored in SQLite and pinned to wall-clock time. The schedule keeps moving whether or not anybody is watching, and it survives a restart.
- **Channels are data, not a fixed three.** Kerrang!, Scuzz and P-Rock ship as the starting channels. Create, edit, duplicate, switch off, archive or delete channels from the *Channels* tab, each with its own logo, guide entry, idents and look. See [docs/CHANNELS.md](docs/CHANNELS.md).
- **Separate music libraries.** A channel plays only from the libraries assigned to it. Tracks are shared, so one video can sit in several libraries, and deleting a library or a channel never deletes tracks. Existing installs get one "Main library" shared by every channel. See [docs/LIBRARIES.md](docs/LIBRARIES.md).
- **Programming styles.** Scheduling rules (weights, dayparts, blocks, exclusions) live in reusable styles that channels follow, with per-channel overrides. See [docs/STYLES.md](docs/STYLES.md).
- **Optional AI-assisted curation.** With an OpenAI key set, describe the music you want and review matched YouTube videos before anything is imported. Without a key the tab is hidden and nothing changes. See [docs/AI_CURATION.md](docs/AI_CURATION.md).
- **Optional MCP endpoint.** Set `MCP_TOKEN` and a local agent can create libraries and run the same curation ("a library of UK pop 1995 to 2010") over MCP. Off by default. See [docs/MCP.md](docs/MCP.md).
- **Optional Jellyfin channels.** Set `JELLYFIN_URL` and `JELLYFIN_API_KEY` and a channel can play films and shows from your Jellyfin server, picked by tag: a 48 hour guide with real programme titles, the channel logo on the picture, and no idents, adverts or audience features. See [docs/JELLYFIN.md](docs/JELLYFIN.md).
- **Flavour by weighting.** A channel's character comes from its style: genre, artist, decade and track weights. Turn metal up on Scuzz, turn it off on P-Rock.
- **983 items out of the box.** 970 music videos (2000 to 2009 focus) plus period idents, continuity and promos. Add more at any time: single URL, playlist, URL list, YouTube search, CSV or JSON manifest, or your own local files.
- **Station logo and now-playing caption.** Logo top-right with configurable size, position and opacity. Artist and title bottom-left, shown at the start of each music video, near the end, or both, each switched on separately with its own timing.
- **Audience interaction.** Viewers scan a QR code on screen to vote on what plays next, text the studio from a Nokia-style web page (messages scroll across a retro ticker once you approve them) and request songs or artists. Everything is moderated from the control room and never interrupts playback. See [docs/AUDIENCE.md](docs/AUDIENCE.md).
- **Login-protected control room.** Scrypt-hashed accounts, sessions, CSRF protection and login throttling. No default password.
- **Single sign-on.** Optional OpenID Connect login (Keycloak, Authentik, Google, Entra and others) with an explicit allow-list. See [docs/OIDC.md](docs/OIDC.md).
- **Still-image finder.** *Library → Find still images* checks a few frames of each music video and lists the ones that are only an album cover or a still picture, so you can delete them in one go.
- **Sensible rotation.** No repeats within a window you choose, artist separation, an ident after every few videos, year weighting, and optional themed blocks such as a nu-metal hour on Friday night.
- **Light.** One container and one Python process. An encoder runs only for a channel somebody is watching, at roughly 0.6 to 0.75 of a CPU core each. Idle cost is about 0% CPU and 100 MB of RAM. No GPU needed.
- **Self-healing.** Dead, private or blocked videos are detected and skipped. Expired YouTube URLs are fetched again. A network outage shows a holding card and recovers on its own.
- **Background availability checks.** A few videos are checked every ten minutes, gently, and anything that has gone is pulled from the upcoming schedule.
- **A web control room.** See what is on, what is next, who is watching, CPU and memory. Skip a video, edit the library, change any setting. Works on a phone.
- **Guide included.** XMLTV with continuous blocks titled "Non Stop Kerrang TV", "Non Stop Scuzz" and "Non Stop P-Rock", covering the next 48 hours and generated on every request so it never goes stale.
- **Docker first.** A ready-made multi-arch image on GHCR, one `docker compose up -d`, a health check, graceful shutdown, structured JSON logs and a volume for your data.

## Requirements

- **Docker** with the Compose plugin. Python 3.13 and ffmpeg 7.1 or newer if you would rather run it directly.
- A machine on your network with a couple of CPU cores to spare. Each channel being watched uses most of one core on an older desktop i5; unwatched channels use nothing.
- An internet connection that can reach YouTube.
- An IPTV application that can read an **M3U playlist** and, for the guide, an **XMLTV URL**.

## Install

Kerrang! TV 00s is published as a multi-arch (amd64 and arm64) image on the GitHub Container Registry: **`ghcr.io/nikorag/kerrangtv`**. It is rebuilt on every push to `main`. You don't need to clone the repository or build anything.

### Docker Compose (recommended)

Save this as `docker-compose.yml` in an empty folder (or copy [`docker-compose.yml`](docker-compose.yml) from this repo, which adds resource limits and log rotation):

```yaml
services:
  kerrang:
    image: ghcr.io/nikorag/kerrangtv:latest
    container_name: kerrang-tv-00s
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      - TZ=Europe/London
    volumes:
      - kerrang-data:/data

volumes:
  kerrang-data:
```

Then start it:

```sh
docker compose up -d
```

Open **http://localhost:8080**. The library is loaded on first start and all three channels are already on air.

| What | URL |
|---|---|
| Control room | `http://<host>:8080/` |
| M3U playlist (all channels) | `http://<host>:8080/playlist.m3u?apikey=<key>` |
| XMLTV guide (all channels) | `http://<host>:8080/epg.xml?apikey=<key>` |
| Streams (MPEG-TS) | `http://<host>:8080/stream.ts?apikey=<key>`, `/stream/scuzz.ts?apikey=<key>`, `/stream/prock.ts?apikey=<key>` |
| Radio playlist (audio only, all channels) | `http://<host>:8080/radio.m3u?apikey=<key>` |
| Radio feeds (AAC) | `http://<host>:8080/radio.aac?apikey=<key>`, `/radio/scuzz.aac?apikey=<key>`, `/radio/prock.aac?apikey=<key>` |
| Health check | `http://<host>:8080/healthz` |

**The API key.** The playlist, guide and every stream need an `apikey` query parameter, and are refused (401) without it. Set it with the `API_KEY` environment variable. If you do not, a random key is generated on the first start, kept in the data volume, and printed once in the logs (`docker compose logs kerrang | grep api_key`). The control room's **Dashboard → IPTV endpoints** always shows the key and the full URLs with it filled in, so copy those. The playlist you download already has the key inside every stream and guide URL, so players only need the playlist URL.

**Radio.** Every channel also has an audio-only feed, so you can tune in like an internet radio station in VLC, a phone radio app, Sonos or Home Assistant. It is the channel's own audio lifted out of the video stream that is already running (no extra encoding, and listeners count towards `max_clients`). Players that ask for it get the current artist and title as ICY now-playing text. A channel that only has radio listeners still produces its video, because the feed shares the one pipeline.

Quick test without any IPTV software: `vlc "http://<host>:8080/stream.ts?apikey=<key>"` or `mpv "http://<host>:8080/stream/scuzz.ts?apikey=<key>"`.

### Docker run

```sh
docker run -d --name kerrang-tv-00s --restart unless-stopped \
  -p 8080:8080 -e TZ=Europe/London -v kerrang-data:/data \
  ghcr.io/nikorag/kerrangtv:latest
```

### Image tags

| Tag | What it is |
|---|---|
| `latest` | The newest build of `main` |
| `sha-<commit>` | One specific commit, if you want to pin or roll back |

### Build from source

```sh
git clone https://github.com/Nikorag/KerrangTV.git kerrang-tv-00s
cd kerrang-tv-00s
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

### Environment variables

Set these in the `environment:` section of your Compose file. If you use the Compose file from this repo, copy [`.env.example`](.env.example) to `.env` next to it and edit that instead.

| Variable | Default | Purpose |
|---|---|---|
| `KERRANG_PORT` | `8080` | Host port (repo Compose file only; otherwise change the left side of `ports:`) |
| `TZ` | `Europe/London` | Container time zone (logs). Themed-block times use the time zone set in the UI |
| `PUBLIC_URL` | *(empty)* | Base URL written into the playlist and guide. Empty means it is taken from the request |
| `DATABASE_URL` or `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` (or `DB_PASSWORD_FILE`), `DB_SSLMODE`, `DB_SCHEMA` | *(empty)* | Store everything in PostgreSQL instead of the SQLite file. Empty means SQLite. See [docs/POSTGRES.md](docs/POSTGRES.md) |
| `API_KEY` | *(generated)* | Key required as `?apikey=` on the playlist, guide and streams. Empty means one is generated on first start and kept in the data volume |
| `ADMIN_USER` / `ADMIN_PASSWORD` | `admin` / *(empty)* | Create the first administrator on first start. Leave `ADMIN_PASSWORD` empty to use the one-time token in the logs at `/setup` instead. The playlist, guide and streams are never password protected, because players cannot log in |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `OIDC_ALLOWED_EMAILS` / `_DOMAINS` / `_SUBJECTS` / `_GROUPS`, `OIDC_ONLY` | *(empty)* | Optional single sign-on for the control room. Off unless an issuer, client and at least one allow rule are set. See [docs/OIDC.md](docs/OIDC.md) |
| `OPENAI_API_KEY` (or `_FILE`), `OPENAI_MODEL`, `OPENAI_BASE_URL`, `OPENAI_TIMEOUT` | *(empty)*, *(empty)*, OpenAI, `60` | Optional AI-assisted curation, off unless a key and a model are set. See [docs/AI_CURATION.md](docs/AI_CURATION.md) |
| `MCP_TOKEN` (or `_FILE`) | *(empty)* | Bearer token for the `/mcp` endpoint; the endpoint is off while empty. See [docs/MCP.md](docs/MCP.md) |
| `JELLYFIN_URL`, `JELLYFIN_API_KEY` (or `_FILE`) | *(empty)* | Optional Jellyfin channels, off unless both are set. See [docs/JELLYFIN.md](docs/JELLYFIN.md) |
| `AUDIENCE_PUBLIC_URL` | *(empty)* | Public https address put into the on-screen QR codes. Must be reachable from viewers' phones |
| `SECRET_KEY` | *(generated)* | Key for hashing viewer identifiers. Generated once and kept in the database when empty |
| `TRUST_PROXY` / `COOKIE_SECURE` | `auto` / `auto` | Behind a reverse proxy or Cloudflare Tunnel, see [docs/AUDIENCE.md](docs/AUDIENCE.md#reverse-proxy-and-cloudflare-tunnel) |
| `SESSION_HOURS`, `LOGIN_MAX_ATTEMPTS`, `LOGIN_WINDOW_MINUTES`, `PASSWORD_MIN_LENGTH`, `PIXEL_FONT` | `12`, `8`, `15`, `10`, bundled | Session length, login throttling, password rule and the on-screen pixel font |
| `YTDLP_AUTO_UPDATE` | `true` | Fetch the newest yt-dlp when the container starts. YouTube changes often |
| `YTDLP_COOKIES` | *(empty)* | Path to a cookies file, only needed if YouTube demands a sign-in from your IP |
| `YTDLP_OPTS` | *(empty)* | JSON of extra yt-dlp options, such as a proxy |
| `SEED_LIBRARY` | `true` | Load the bundled library on first start |
| `BUILTIN_IDENT` | `true` | Generate a simple ident from each channel's logo on first start |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO` or `WARNING` |
| `KERRANG_CPUS` / `KERRANG_MEM` | `3` / `1g` | Container limits, sized for all three channels being watched at once (repo Compose file only) |

### Update

```sh
docker compose pull
docker compose up -d
```

Your library, schedule and settings live in the `kerrang-data` volume and are kept, and database changes are applied automatically. Anyone watching is disconnected for a few seconds while the container restarts.

**Upgrading from a version without the login:** the control room now needs an account. If you had `ADMIN_PASSWORD` set it is used to create the administrator on the first start (user `ADMIN_USER`, default `admin`). Otherwise read the setup token from `docker compose logs kerrang` and open `/setup`. Then set `AUDIENCE_PUBLIC_URL` so the QR codes point somewhere phones can reach.

### Backups

Everything is in the data volume (with PostgreSQL configured, the database is on your server instead, see [docs/POSTGRES.md](docs/POSTGRES.md#backups)): the SQLite database, any logos you uploaded and your local media. See [docs/OPERATIONS.md](docs/OPERATIONS.md#backups-and-restore). The **Export library** button in the control room also gives you a JSON file you can import again.

## First run

1. Open the control room and create your administrator: on the first start the logs print a one-time setup token (`docker compose logs kerrang`), which you enter at `/setup`. If you set `ADMIN_PASSWORD` the account already exists, so just sign in. The **Dashboard** shows what each channel is playing right now.
2. Add the playlist to your IPTV app (next section) and tune in. The first picture takes a few seconds while the video is looked up.
3. Use the channel switcher at the top to pick which channel the Dashboard, Schedule and Settings tabs show.
4. Have a look at the bundled idents under **Library** (filter: *All interstitials*) and disable any you do not like.
5. To let viewers vote, text the studio and request songs, set your public address under **Audience → Broadcast Graphics** and check **Audience → Overview** shows no warnings. Messages and requests wait for your approval by default.

## Using it in your IPTV software

Replace `<host>` with the address your IPTV software can reach this container on.

### Dispatcharr

1. **M3U account.** *M3U & EPG Manager → M3U Accounts → Add*. Name it `Kerrang TV 00s`, account type *Standard*, and set the URL to:
   ```
   http://<host>:8080/playlist.m3u?apikey=<key>
   ```
   Save, then **Refresh**. Three streams appear in the group *Music*.
2. **EPG source.** *M3U & EPG Manager → EPGs → Add*. Source type *XMLTV*, refresh interval `12` hours, and set the URL to:
   ```
   http://<host>:8080/epg.xml?apikey=<key>
   ```
   Save, then **Refresh**.
3. **Channels.** *Channels → Streams*: tick the three streams, then **Create channels from streams**. The guide is matched automatically through the `tvg-id` values (`kerrang00s.tv`, `scuzz00s.tv`, `prock00s.tv`).
4. **Stream profile.** Leave the channels on Dispatcharr's default **Proxy** (or *Redirect*) profile. The stream is already a steady MPEG-TS (H.264 and AAC, constant resolution and frame rate), so there is no reason to encode it a second time.

### Other players

- **TiviMate, VLC, mpv, IPTV Smarters.** Add `http://<host>:8080/playlist.m3u?apikey=<key>` as a playlist. The guide URL is embedded in the playlist header.
- **Jellyfin, Plex (through Threadfin or xTeVe), TVHeadend.** M3U tuner is `playlist.m3u?apikey=<key>`, XMLTV is `epg.xml?apikey=<key>`.
- **Just one channel.** Add `?channel=kerrang`, `?channel=scuzz` or `?channel=prock` to the playlist and guide URLs.

## Growing the library

Everything is done from the **Add content** tab. No restart is needed.

| Method | How |
|---|---|
| Single video | Paste a YouTube URL. Title, artist, duration and year are fetched, and the video is checked before it is added |
| Playlist | Paste a playlist URL. Every entry is added, duplicates are skipped |
| URL list | Paste many URLs, one per line |
| Search | Search YouTube from the UI and click *Add* on a result |
| Manifest | Paste or upload CSV (`url,artist,title,year,genre,category,weight,channels`) or JSON. The *Export library* file can be imported again |
| Local files | Put your own recordings in the data volume under `media/idents/`, `media/bumpers/`, `media/promos/` or `media/videos/` and press *Scan media folder* |

Each item has a **category** (music video, ident, bumper, interstitial, promo, other), a **genre**, a **year**, a **scheduling weight** and the **channels** it may air on.

The bundled videos and idents were found by searching YouTube and picked by title and length, so a few will be the wrong upload or a still image with audio. Fix or delete those in the **Library** tab.

## Configuration

All of this is in the **Settings** tab. Changes take effect from the next video.

### Per channel

| Setting | What it does |
|---|---|
| Channel name, ID, number, group | How the channel appears in the playlist. Keep the ID stable once your IPTV app has matched the guide to it |
| Guide title and description | The programme shown in the guide, in blocks of a length you choose |
| Logo | Upload a transparent PNG per channel. A size factor balances wide and compact logos |
| Genre weights | The main dial for a channel's flavour. `{"metal": 3, "pop-punk": 0.1}` plays metal thirty times as readily as pop-punk. Unlisted genres count as 1, and 0 keeps a genre off the channel |
| Artist weights | Nudge individual bands, for example `{"Slipknot": 1.6}` |
| Year weights | Favour an era. By default the 2000s play at full weight and other decades less often |
| Repeat window | A video is not repeated within this many minutes (default 240) |
| Artist separation | The same artist does not appear within this many items (default 6) |
| Idents | One ident, bumper or promo after every N videos |
| Themed blocks | Limit a time slot to certain genres, artists or years, for example a nu-metal hour on Friday at 21:00 |

### Shared by all channels

| Setting | What it does |
|---|---|
| Mode | `overlay` encodes to a steady SD picture with the logo and caption. `copy` passes YouTube's video through untouched: almost no CPU, but no logo and no caption |
| Resolution, frame rate, bitrate, x264 preset | Picture quality against CPU. The default is 854x480 at 25 frames per second |
| Logo size, position, opacity | Where the station logo sits |
| Caption | On or off, when it appears, how long it stays, where it sits and which font it uses |
| Availability checks | How often videos are checked and how many at a time |

Tuning for a small machine is covered in [docs/OPERATIONS.md](docs/OPERATIONS.md#cpu-and-memory-tuning).

## How it works

- **The schedule is a timeline.** Each channel has a list of items with start times, planned ahead and stored in SQLite. "What is on now" is whichever item covers the current time.
- **Picking the next video** is a weighted random choice (item weight × genre weight × artist weight × year weight) after the repeat window and artist separation have removed what was played recently. If the rules leave nothing, they are relaxed step by step so there is never dead air.
- **Streaming starts when you tune in.** The server looks up the video's stream on YouTube, and one ffmpeg process per watched channel reads it, scales it, adds the logo and caption, and sends MPEG-TS to every viewer of that channel. Timestamps continue across videos so players see one unbroken stream.
- **When nobody is watching** the encoder stops after 20 seconds. The schedule carries on.
- **When something breaks** the video is retried, then skipped. Videos that are gone for good are marked unavailable. Several failures in a row are treated as a network problem: a holding card is shown and playback resumes when YouTube is reachable again.

The reasoning, the alternatives that were tried and the known limits are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## HTTP endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Control room |
| `GET /playlist.m3u?apikey=` | M3U playlist, all channels (`&channel=` for one). Needs the API key |
| `GET /epg.xml?apikey=` | XMLTV guide, all channels (`&channel=` for one). Needs the API key |
| `GET /stream.ts?apikey=` | Kerrang! stream. Needs the API key |
| `GET /radio.aac?apikey=`, `/radio/{slug}.aac`, `/radio.m3u` | Audio-only AAC feed of a channel, and a playlist of them. Need the API key |
| `GET /stream/{channel}.ts?apikey=` | Stream for `scuzz` or `prock`. Needs the API key |
| `GET /logo.png`, `GET /logo/{channel}.png` | Channel logos |
| `GET /healthz` | Health check, used by the container |
| `GET /login`, `GET /setup` | Control room sign-in and first-administrator pages |
| `GET /i/{channel}`, `GET /v/{token}` | Public phone pages: text the studio and requests, and a poll's voting page |
| `/api/v1/public/…` | Public audience API (rate limited). The signed-in admin API is under `/api/v1/admin/audience`. Full list in [docs/AUDIENCE.md](docs/AUDIENCE.md#api) |
| `GET /api/status`, `/api/schedule`, `/api/items`, `/api/settings` | JSON API used by the control room. Add `?channel=` to address a channel |
| `/api/channels`, `/api/libraries`, `/api/styles`, `/api/assets`, `/api/ai/…` | Channel, library, style, asset and AI curation management (signed-in admin). See the docs for each |

## Privacy

Nothing is sent anywhere except requests to YouTube: looking up videos, checking they still exist, and reading the video stream while somebody is watching. There is no telemetry. QR codes are generated inside the container. Audience features store viewer identifiers only as keyed hashes, wipe them after 24 hours by default, and delete old messages, votes and requests after 14 days; details in [docs/AUDIENCE.md](docs/AUDIENCE.md#privacy).

## Troubleshooting

| Problem | What to check |
|---|---|
| 401 on the playlist, guide or a stream | The URL is missing `?apikey=`, or it is the wrong key. Copy the URLs from *Dashboard → IPTV endpoints*. After enabling the key, update the playlist and guide URLs in Dispatcharr and other players |
| A holding card with the logo instead of videos | The Dashboard's *Stream health* panel shows the last error. Usually the container has no internet or DNS, or YouTube is refusing your IP |
| Pauses or buffering | CPU. Lower the resolution or pick a faster x264 preset under *Settings → Stream*, and keep your IPTV app from encoding the stream again |
| A video is the wrong one, or a still image | Edit or delete it under *Library*. *Library → Find still images* scans for the still ones and lists them for deletion |
| The guide does not line up with a channel | Check the channel's ID in *Settings* matches the `tvg-id` your IPTV app has stored |
| Forgot the control room password | `docker exec -it kerrang-tv-00s python -m app.admin reset-password USERNAME` |
| No QR code on screen, or it opens the wrong address | The QR only shows with the artist/title caption (or always, if you set *QR shown* to `always`). *Audience → Overview* explains other causes. Set `AUDIENCE_PUBLIC_URL`. Graphics need `overlay` mode |
| No single sign-on button, or sign-in is refused | The log has an `OIDC sign-in is switched off:` line naming the problem. Register `https://<address>/auth/oidc/callback` with the provider. See [docs/OIDC.md](docs/OIDC.md#troubleshooting) |
| Lots of videos marked unavailable at once | YouTube is rate limiting. Checks pause on their own; set `YTDLP_COOKIES` if YouTube keeps asking for a sign-in |

More in [docs/OPERATIONS.md](docs/OPERATIONS.md#troubleshooting).

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
DATA_DIR=./data PORT=8080 python -m app.main     # run locally
```

Playing YouTube videos locally also needs ffmpeg 7.1 or newer and a JavaScript runtime (Node or Deno) for yt-dlp. The Docker image includes both.

### Tests

```sh
ruff check .       # lint
mypy               # type check (see docs/ARCHITECTURE.md for known gaps)
pytest             # 279 tests, about 5 minutes (274 on PostgreSQL: TEST_DATABASE_URL=postgresql://... pytest). Needs ffmpeg, does not need YouTube
pytest -m slow     # 3-minute soak: 240 items, injected failures and outages
```

The suite covers scheduling rules over a 240-item library, the three channels and their separate timelines, M3U and XMLTV validation, the HTTP API, library imports, error classification, simulated network failures and restarts, and end-to-end streaming of small local clips through real ffmpeg.

### More documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how it works, the alternatives considered and why, and the limits
- [docs/AUDIENCE.md](docs/AUDIENCE.md): the login, voting, text-in, requests, QR codes, moderation, privacy and the audience API
- [docs/CHANNELS.md](docs/CHANNELS.md): adding, copying, switching off, archiving and deleting channels
- [docs/AI_CURATION.md](docs/AI_CURATION.md): optional AI-assisted curation: suggestions matched to real YouTube videos and approved by you
- [docs/MCP.md](docs/MCP.md): optional MCP endpoint so a local agent can build and curate libraries
- [docs/JELLYFIN.md](docs/JELLYFIN.md): optional channels that play films and shows from a Jellyfin server, picked by tag
- [docs/STYLES.md](docs/STYLES.md): reusable programming styles, per-channel overrides, dayparts and exclusions
- [docs/LIBRARIES.md](docs/LIBRARIES.md): separate music libraries, assigning them to channels, sharing tracks, import and export
- [docs/OIDC.md](docs/OIDC.md): single sign-on with OpenID Connect
- [docs/POSTGRES.md](docs/POSTGRES.md): using PostgreSQL instead of SQLite, moving an existing install across, and its limits
- [docs/OPERATIONS.md](docs/OPERATIONS.md): tuning, troubleshooting, backups and restore, Kubernetes

## AI usage disclosure

Kerrang! TV 00s was written with AI (Claude, via Claude Code). It is directed, reviewed and accepted by its maintainer, who decides what gets built and what ships. The AI writes most of the code; a person owns the design and the result.

Checks are in place to keep quality up and to catch regressions:

- Behaviour is pinned by an automated test suite that runs with no network, so regressions show up as failing tests.
- Streaming is tested end to end through real ffmpeg, including item changeovers, failures, skips and restarts.
- The playlist and guide are validated against their formats in tests.
- The control room was checked in a real browser at desktop and phone widths, and the channels were watched on a real IPTV player.

None of this makes the software flawless. It is a personal tool, made public in case it is useful to others, and provided as is.

## Support

Kerrang! TV 00s is free and built in spare time. If it is useful to you, you can [buy me a coffee on Ko-fi](https://ko-fi.com/nikorag). Never expected, always appreciated.

## Licence

[MIT](LICENSE)

The licence covers the code in this repository. It does not cover the channel names and logos or the music videos, which belong to their owners.

## Legal

This is a fan project for personal, private use. It is not affiliated with or endorsed by Kerrang!, Scuzz, P-Rock, their owners, YouTube, or any artist or label. "Kerrang!", "Scuzz" and "P-Rock" and their logos are trademarks of their respective owners and are used here only to describe what the channels recreate. Music videos belong to their artists and labels and are played from YouTube; nothing is downloaded, stored or redistributed. You can replace any channel's name and logo in the Settings tab.
