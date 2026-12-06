# Operations guide

## Installation

### Docker Compose (recommended)

```bash
docker compose up -d                # pull the published image and start
docker compose pull && docker compose up -d      # update to the newest image
# build from this checkout instead of pulling:
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
docker compose logs -f              # structured JSON logs
docker compose down                 # stop (data is kept in the kerrang-data volume)
```

Optional `.env` (copy from `.env.example`):

```ini
KERRANG_PORT=8080
PUBLIC_URL=http://192.168.1.50:8080
API_KEY=choose-a-long-random-string    # optional; generated on first start if empty
AUDIENCE_PUBLIC_URL=https://tv.example.com
ADMIN_PASSWORD=choose-a-long-password   # optional, first start only; otherwise use the setup token in the logs
```

Prefer a bind mount to a named volume? Replace the volume line with `- ./data:/data` and
`chown 1000:1000 ./data` (the container runs as UID 1000).

**Same host as Dispatcharr:** put both on one Docker network and use `http://kerrang-tv-00s:8080/...` in
Dispatcharr; set `PUBLIC_URL=http://kerrang-tv-00s:8080` so the stream URL inside the M3U is reachable from
Dispatcharr too.

### Kubernetes

`deploy/kubernetes.yaml` contains a PVC, a single-replica `Recreate` Deployment with probes on `/healthz`, and a
Service. Push the image to your registry, adjust `image:` and `PUBLIC_URL`, then `kubectl apply -f`.
Do not scale beyond one replica. To keep the data in PostgreSQL instead of SQLite, add the `DB_*` variables (password from a Secret): see [POSTGRES.md](POSTGRES.md#kubernetes).

### Without Docker

Python >= 3.11, ffmpeg >= 5 and (recommended) `deno` on the PATH:

```bash
pip install -r requirements.txt
DATA_DIR=/var/lib/kerrang PORT=8080 python -m app.main
```

## First run

1. The bundled library (530 videos + interstitials) is loaded and a neutral station ident is rendered.
2. The schedule is planned and the channel is "on air" immediately.
3. Availability checks start working through the library in the background (a few videos every 10 minutes).
   Items show `unchecked` until verified; they are still played, and playing one verifies it.

## Day-to-day

Three channels share the library: Kerrang! TV 00s, Scuzz 00s and P-Rock 00s. Pick one with the switcher in the
header; the Dashboard's *All channels* panel shows what each is playing and who is watching.

* **Dashboard** - on air now, coming up, counts, stream state, viewers, CPU and memory, recent events.
* **Library** - search/filter, edit metadata, enable/disable, weights, categories, bulk actions, export.
* **Add content** - URLs, playlists, lists, search, manifests, local files.
* **Schedule** - upcoming, history (`aired` = watched by someone, `unwatched` = went out with no viewers,
  `failed`/`skipped` with the reason), *Skip current item*, *Re-plan upcoming schedule*.
* **Settings** - channel, stream, scheduling, checks, logo.

### Themed blocks

*Settings -> Scheduling -> Themed blocks* is a JSON list. Three examples ship disabled; set `"enabled": true`:

```json
{"name": "Nu-Metal Hour", "enabled": true, "days": [4], "start": "21:00", "end": "22:00",
 "genres": ["nu-metal"], "artists": [], "year_from": 0, "year_to": 0}
```

`days`: 0 = Monday ... 6 = Sunday (empty = every day). Times are in the *Timezone* setting and may wrap past
midnight. A block needs at least 5 matching videos or it is ignored.

### Weighting recipes

* More nu-metal, less indie: *Genre weights* `{"nu-metal": 1.5, "indie-rock": 0.5}`
* Strictly 2000-2009: *Year weights* `[{"from":2000,"to":2009,"weight":1},{"from":0,"to":9999,"weight":0}]`
* Heavy rotation for one video: edit it, set weight `3`.

### Shaping a channel

* **Genre weights** (Settings -> Scheduling, per channel) are the main dial. Scuzz ships with metal and metalcore
  at 3, nu-metal 2.2, pop-punk 0.1; P-Rock with punk at 4, ska-punk 3, pop-punk 1.6 and every metal genre at 0.
  A genre missing from the list counts as 1; 0 keeps it off the channel entirely.
* **Artist weights** nudge individual bands, e.g. `{"Slipknot": 1.6}`.
* **Per-item channels** (Library -> Edit, or select several -> *Set channels...*) are a hard rule: an item only
  airs on the channels ticked. Use it for idents and for songs that belong on one channel only.
* Each of Scuzz and P-Rock starts with one built-in ident made from its logo. Add your own (Add content, category
  *Ident*, then set its channel) for more variety.

## CPU and memory tuning

The encoder only runs while someone is watching. While it runs, these are the dials (*Settings -> Stream*),
with cost measured flat-out on a 2014 4-core i5-4590T (a live, real-time encode on that machine reports roughly
2.5x these figures because the CPU clocks down under light load; modern CPUs will be far lower):

| Setting | CPU (one core) | Notes |
|---|---|---|
| 854x480, `veryfast` | ~35% | Best quality per bit |
| **854x480, `superfast` (default)** | **~24%** | Good SD picture at 1.4 Mb/s |
| 854x480, `ultrafast` | ~17% | Raise video bitrate to ~2500 kb/s to compensate |
| 640x360, `superfast` | ~20% | |
| 640x360, `ultrafast` | ~16% | Lowest-cost setting that keeps the logo |
| **`copy` mode** | **~1-2%** | No logo, no normalisation - pure remux |

Other tips:

* Expect short CPU bursts from the app itself whenever it talks to YouTube (a URL lookup at each video change,
  and the background availability checks: 6 videos every 10 minutes by default). To make checks rarer, raise
  *Run every (min)* or lower *Videos per run* under *Settings -> Availability checks*.
* Memory: ~100 MB for the app, ~125-160 MB for ffmpeg while streaming. The Compose file caps the container at
  1 GB / 3 CPUs, which fits all three channels being watched at once (each watched channel is one encode, roughly
  0.6-0.75 of a core in overlay mode; unwatched channels cost nothing). Lower `KERRANG_CPUS` if you want a harder
  ceiling.
* Keep Dispatcharr's stream profile on **Proxy/Redirect** so the video isn't encoded twice.
* A GPU is never required. If you have Intel QuickSync/VAAPI you can try *Video encoder: h264_vaapi* after adding
  `devices: ["/dev/dri:/dev/dri"]` to the Compose service (experimental, untested here).
* *Stop after last viewer* (default 20 s) controls how long the encoder lingers for reconnects.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Channel won't start in the player | Open `http://SERVER:8080/healthz` and the Dashboard. Try `mpv "http://SERVER:8080/stream.ts?apikey=KEY"` to rule out the player (a 401 means the key is missing or wrong). Check the stream URL inside `playlist.m3u` is reachable *from the player/Dispatcharr* - set `PUBLIC_URL` if it shows the wrong host. |
| Holding slate (logo on black) instead of videos | Dashboard -> *Stream health* shows the last error. Usually no internet/DNS in the container, or YouTube is refusing the IP. |
| Many items flip to `error`/failures in the log | yt-dlp is out of date: `docker compose restart` (it updates on start), or rebuild the image. |
| "Sign in to confirm you're not a bot" | YouTube is challenging your IP (common on VPS/VPN). Use a residential connection, or export YouTube cookies to `/data/cookies.txt` and set `YTDLP_COOKIES=/data/cookies.txt`. Checks pause automatically while rate-limited. |
| Videos that are just an album cover or a still image | Library -> *Find still images…* -> *Scan unchecked videos*. It grabs seven small frames across each music video (about 4 s each, so roughly an hour for a library of a thousand; it runs in the background and uses almost no bandwidth) and lists those that never change. Tick the ones to remove and *Delete selected*, or *Keep selected* to stop a video being listed. Lyric videos are not flagged. Idents are not scanned. New videos are scanned the next time you run it. |
| A video is the wrong one / audio-only | Library -> *Edit* -> fix metadata, or delete it and add the right URL. |
| Video shown as unavailable but plays on youtube.com | Edit -> tick *clear and re-check*, or select it -> *Check availability*. Age-restricted and geo-blocked videos cannot be played without cookies. |
| Stutter at every video change in `copy` mode | Expected with some players (resolution changes mid-stream). Use `overlay` mode. |
| High CPU | See the table above; confirm Dispatcharr isn't transcoding as well. |
| Guide empty in Dispatcharr | Refresh the EPG source; make sure the channel's EPG is set to `kerrang00s.tv`. If you changed *Channel ID* in Settings, re-match it. |
| Logo too big/small/misplaced | Settings -> Stream -> logo width/margins/opacity. Applies from the next item. |
| Artist/title caption unwanted, too early/late or misplaced | Settings -> Stream -> caption options (start caption on/off, delay and duration; end caption on/off, seconds before the end and duration; margins, font file). The end caption is off by default and is skipped if it would overlap the start one. Music videos only; not available in `copy` mode. Applies from the next item. |
| Forgot the UI password | `docker exec -it kerrang-tv-00s python -m app.admin reset-password USERNAME`. `ADMIN_PASSWORD` only creates the first account. |
| Voting, QR codes or messages | See [AUDIENCE.md](AUDIENCE.md#troubleshooting). |

Logs are JSON lines (`docker compose logs kerrang | jq .`): `client connected`, `item failed, skipping`,
`playback interrupted`, `availability check`, `broadcast session ended`...
Set `LOG_LEVEL=DEBUG` for more.

## Backups and restore

Everything lives in the `/data` volume:

| Path | Contents |
|---|---|
| `kerrang.db` (+ `-wal`, `-shm`) | library, settings, schedule, history |
| `logo.png` | custom logo (if uploaded) |
| `media/` | local idents/videos and the generated station ident |

**Consistent backup while running** (safe with SQLite's backup API):

```bash
docker exec kerrang-tv-00s python -c "import sqlite3; s=sqlite3.connect('/data/kerrang.db'); d=sqlite3.connect('/data/backup.db'); s.backup(d); d.close()"
docker cp kerrang-tv-00s:/data/backup.db ./kerrang-$(date +%F).db
```

**Whole volume** (stop first for a clean copy):

```bash
docker compose stop
docker run --rm -v kerrang_kerrang-data:/data -v "$PWD":/backup alpine tar czf /backup/kerrang-data.tgz -C /data .
docker compose start
```

**Restore:**

```bash
docker compose down
docker run --rm -v kerrang_kerrang-data:/data -v "$PWD":/backup alpine sh -c "rm -rf /data/* && tar xzf /backup/kerrang-data.tgz -C /data && chown -R 1000:1000 /data"
docker compose up -d
```

(The volume is named `<project>_kerrang-data`; check with `docker volume ls`.)

**Library only:** *Library -> Export library (JSON)* gives a portable manifest you can re-import on a fresh
install via *Add content -> Import a manifest*.

**Factory reset:** `docker compose down -v` deletes the volume; the next start re-seeds the library.

## Upgrading

```bash
git pull && docker compose up -d --build
```

The database schema is created/extended automatically (versioned migrations, see [AUDIENCE.md](AUDIENCE.md#database-migrations)); settings you have not changed pick up new defaults.

The release that added audience interaction also added the control room login. On the first start after upgrading, create the administrator (setup token in the logs, `ADMIN_PASSWORD`, or `python -m app.admin create-user`) and set `AUDIENCE_PUBLIC_URL`. Back up `/data` first.
