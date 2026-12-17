# Architecture and design decisions

## Overview

```
                    +---------------------------- one container ----------------------------+
                    |                                                                       |
 browser  --------> |  aiohttp app (single Python process)                                  |
 (control room)     |   - JSON API + static UI                                              |
                    |   - library / ingestion        - scheduler (timeline)                 |
 Dispatcharr -----> |   - /playlist.m3u  /epg.xml    - availability checker                 |
 or any player      |   - /stream.ts  <-- fan-out <-- pipe <-- ffmpeg (one per item,        |
                    |                                           only while watched)         |
                    |   SQLite (/data/kerrang.db)                   ^                       |
                    +-----------------------------------------------|-----------------------+
                                                                    | HLS, read at 1x speed
                                              yt-dlp (URL lookup) --+--> YouTube
```

* **One process, no microservices.** Python 3.13 + aiohttp. SQLite for all state. yt-dlp is used as a library
  to turn a video ID into short-lived stream URLs. ffmpeg does the media work.
* **Modules:** `scheduler.py` (what plays when), `streamer.py` (the broadcaster), `youtube.py` (resolve/search/
  classify errors), `library.py` (ingestion, checks), `iptv.py` (M3U/XMLTV), `web.py` (HTTP), `settings.py`.

## Channels, libraries and styles are data

Channels live in the `channels` table and are created, stopped and started at runtime by `ChannelRegistry`. Tracks live once in `items`. A `library` is a named set of tracks (`library_items`), a channel is assigned libraries (`channel_libraries`) and the scheduler draws only from those. Scheduling rules live in a `style` that channels follow; a channel stores only the settings it overrides. Idents, bumpers and promos attach to channels through `channel_assets`. Optional AI curation (`app/curation/`) only ever proposes names; video IDs come from YouTube search results and nothing is imported until an administrator approves it. See [CHANNELS.md](CHANNELS.md), [LIBRARIES.md](LIBRARIES.md), [STYLES.md](STYLES.md) and [AI_CURATION.md](AI_CURATION.md).

Channels have a **kind**. Most are `music`. A `jellyfin` channel (see [JELLYFIN.md](JELLYFIN.md)) uses everything below unchanged (timeline, one ffmpeg per item, logo overlay, M3U/XMLTV) and differs in three places: its programmes are `items` rows with `source='jellyfin'`, `category='programme'` (so they can never be picked by a music channel, nor shown in the music Library) held in a library of its own; `Scheduler._pools` gives it no interstitials whatever is attached, and `ensure()` plans by hours (`lookahead_hours`, 48) instead of a count of items; and `ChannelSettings` forces the rules that must hold for it (overlay mode, no audience participation, no interstitials) so a style or a saved setting cannot undo them. The guide for such a channel is the planned timeline itself, not fixed blocks. Jellyfin is only ever asked for tags, metadata and the stream URL; the API key travels in a header.

## The channel is a timeline, not a playlist

The schedule is a table of contiguous rows `(item, start, duration)` pinned to UTC epoch time and always planned
at least 20 items ahead. "What's on now" is the row containing the current time - whether or not anyone is watching.
Consequences:

* Tuning in joins the current video at the correct offset; two viewers see the same thing.
* The upcoming list is real and survives restarts; after a restart the channel continues where the clock says it is.
* After long downtime, or if the system clock jumps, the timeline is simply re-anchored at "now".
* While somebody is watching, the timeline is pinned to reality at each item boundary (actual start times, real
  durations, skipped/failed items give their time back), so UI, history and stream always agree.

**Rotation rules** (all configurable): weighted random choice (item weight x genre weight x year weight); a video
is not repeated within 4 hours; the same artist does not reappear within 6 items; one interstitial after every
3 videos and never two in a row; optional themed blocks (e.g. a nu-metal hour) restrict the pool for a time window
in the channel's timezone. If the rules leave nothing to play (tiny library), they are relaxed step by step -
the channel never goes dark because the rules are too strict.

## Stream architecture - the important decision

### Requirements in tension

1. minimal CPU/RAM, ideally no transcoding
2. a logo that is "visible throughout playback"
3. seamless transitions and reliable playback in Dispatcharr and ordinary IPTV players

### What was investigated

| Option | Result |
|---|---|
| **Hand the player YouTube's own URL** (HTTP redirect / direct playback URLs) | Not viable. The plain `googlevideo` HTTPS URLs returned 403 to anything but YouTube's player in testing; URLs are tied to the resolving IP and expire after ~6 h; video and audio are separate streams above 360p; and a redirect can't join mid-video or stitch videos into one channel. |
| **HLS playlist proxy** (serve a rolling `.m3u8` that points at YouTube's segments) | Zero CPU, but every video has different codecs/resolution/timestamps, so each boundary needs `EXT-X-DISCONTINUITY` - handled poorly by many IPTV players and by Dispatcharr's TS proxy. Separate audio renditions make it worse. No logo. Rejected as unreliable. |
| **ffmpeg stream copy to MPEG-TS** (`-c copy`) | Works and costs ~1% CPU. Implemented as **`copy` mode**. Limits: no logo; resolution/SPS changes at each boundary (most players cope, some stutter for a moment); seeks land on keyframes. |
| **Logo without encoding** - DVB/PGS subtitle bitmap track, M3U `tvg-logo`, player-side overlay | A subtitle-track "logo" only shows if the viewer enables subtitles and renders differently per player; `tvg-logo` only appears in the guide. None of these meet "visible throughout playback". |
| **Full transcode + overlay** | The only way to get a burned-in logo, and it also normalises every video to one resolution/frame rate/codec so transitions are clean. Costly if done naively (HD, slow presets, always-on). |

### What was built

**Default (`overlay` mode): an SD transcode with overlay, made as cheap as it can be.**

* **On-demand.** ffmpeg runs only while at least one client is connected (plus a 20 s grace period for
  reconnects). With nobody watching the cost is zero - the timeline just advances on the clock. Dispatcharr itself
  only pulls a channel while someone is viewing it, so this composes well.
* **SD, like the real thing.** 854x480 @ 25 fps (PAL), x264 `superfast`, 1.4 Mb/s video + 128 kb/s AAC.
  Sources are fetched at <= 480p so decoding is cheap too.
* **Cheap overlay.** The logo is scaled once and blended in YUV 4:2:0 (no per-frame colour conversion).
* **One encoder for all viewers.** Output is fanned out in-process; extra viewers cost only network I/O.
* **Stream copy is one setting away** (`Settings -> Stream -> Mode: copy`) for anyone who values ~1% CPU over the
  logo.

Measured on the development box (4-core Intel i5-4590T from 2014, no GPU), running the Docker image against real
YouTube sources:

| State | CPU | Memory |
|---|---|---|
| Idle (nobody watching) | ~0.3% | ~100 MB |
| `overlay`, 854x480 `superfast` | ffmpeg 55-75% of one core as reported live (about 25% in a flat-out benchmark - this CPU clocks down under a light real-time load, which inflates the live figure) | ~235 MB |
| `copy` | ffmpeg ~1.6% of one core | ~130-200 MB |

On top of that the Python process shows short bursts (tens of percent for a second or two) whenever it talks to
YouTube - a URL lookup at each video change and the periodic availability checks - because yt-dlp has to run
YouTube's JavaScript challenge. Averaged out this is a few percent.
A modern CPU will show a fraction of that. See [OPERATIONS.md](OPERATIONS.md#cpu-and-memory-tuning) for the dials.

### How continuity works

* **One ffmpeg per item**, reading the source at real-time speed (`-re`) and writing MPEG-TS to a pipe.
  The first process of a session bursts ~4 s of video so players fill their buffer and start quickly.
* Each process is started with `-output_ts_offset` = media time already sent, so PTS/DTS rise monotonically
  across items (verified by the test-suite: no timestamp resets or holes at boundaries). Every item is encoded
  with identical parameters, so decoders never have to re-initialise.
* Python re-aligns the byte stream to 188-byte TS packets and fans it out to per-client queues. A client that
  stops reading is dropped rather than allowed to stall the others. PAT/PMT repeat every 0.2 s and there is a
  keyframe every 2 s, so late joiners lock on quickly.
* While waiting (resolving a URL, between retries) null TS packets keep HTTP connections alive.

### Failure handling

| Failure | Behaviour |
|---|---|
| Video private/deleted/age-restricted/geo-blocked | Classified from YouTube's response, flagged in the library, removed from the upcoming schedule, next item starts immediately. |
| Expired or rejected stream URL, mid-video network drop | ffmpeg reconnects by itself where it can; otherwise the item is re-resolved (cache bypassed) and resumed **from where it stopped**, up to twice. |
| Item keeps failing | After 3 failed plays (configurable) it is benched as `error`; the periodic checker restores it if it recovers. |
| Network/YouTube outage, rate limiting | Recognised as transient: videos are **not** marked unavailable. After 3 consecutive failures a branded holding slate goes on air with exponential back-off (8 s -> 2 min) and the channel resumes by itself. |
| ffmpeg hangs | Watchdog: no output for 25 s -> process killed and the item retried/skipped. |
| Empty library | Holding slate; playback begins as soon as content exists. |
| Slow/broken client | Dropped individually; reconnecting (as Dispatcharr does) just rejoins the live position. |
| Crash/restart | `restart: unless-stopped`; state is in SQLite (WAL); timeline, history, settings and library resume. |

### Availability checks

YouTube content disappears. Every item records its status and last check. A background task re-validates a small
batch (6 videos every 10 minutes by default, so each video roughly every 2-3 days at the seed size) and also fixes
wrong durations/missing metadata. Checks pause for 30-45 minutes if YouTube rate-limits. Playing a video is itself
a check. Manual *Check availability* / *Re-check unavailable* buttons exist in the UI.

## IPTV endpoints

Every endpoint below needs `?apikey=` (constant-time comparison, `401` otherwise). The key is `API_KEY` or, if unset, generated on first start and kept in the `meta` table. The playlist writes the key into each stream and guide URL it lists, so players only need the playlist address. Logos, `/healthz` and the audience pages stay keyless because players, the health check and viewers' phones cannot send it.

* `/playlist.m3u` - one entry per channel, each with a stable `tvg-id` (`kerrang00s.tv`, `scuzz00s.tv`,
  `prock00s.tv`), name, number, logo and group, and the EPG URL in the header (`url-tvg` / `x-tvg-url`).
* `/epg.xml` - XMLTV: a `<channel>` per channel and back-to-back `<programme>` blocks titled *Non Stop Kerrang TV*
  / *Non Stop Scuzz* / *Non Stop P-Rock*, aligned
  to the hour, from the previous block to 48 h ahead. Generated on request, so it never goes stale. Times are UTC
  with an explicit `+0000` offset - unambiguous for every consumer and immune to DST and server-timezone changes.
* `/stream.ts` (Kerrang, unchanged from the single-channel days), `/stream/scuzz.ts`, `/stream/prock.ts` -
  `video/mp2t`, endless. `HEAD` and probe requests are answered without starting the encoder.

## Multiple channels

The channels are defined in `app/settings.py` (`CHANNELS`): a slug plus preset overrides for the per-channel
settings sections. Adding a fourth is one more entry and a logo at `app/assets/logo_<slug>.png`.

* **Shared:** the library, the YouTube resolver and its cache, availability checks, and the stream settings
  (resolution, bitrate, encoder, caption style).
* **Per channel:** identity (name, id, number, guide title), scheduling rules, logo, timeline and broadcaster.
  `ChannelSettings` is a view that merges defaults <- channel preset <- saved values, so the scheduler and
  broadcaster are unaware there is more than one channel.
* **Timelines:** the primary channel keeps the original `timeline` table; the others get `timeline_<slug>`. An
  existing single-channel database therefore upgrades in place with its schedule and history intact.
* **Flavour** is weighting, not separate libraries: selection weight = item x genre x artist x year, with the
  genre/artist weights set per channel. A weight of 0 removes the item from that channel's pool. Items can also
  carry a hard channel list (`items.channels`, empty = all); on upgrade the existing idents and promos are tagged
  `kerrang` so they do not appear on the new channels.
* **Cost:** one ffmpeg per *watched* channel. Idle channels only advance their timeline rows.
* **Seed batches:** `app/seed/library_*.json` files are each applied once on start-up (tracked in `meta`), which is
  how an existing install received the punk and metal additions without re-adding anything the user had deleted.

## Persistence

SQLite at `/data/kerrang.db` (WAL), or PostgreSQL when `DATABASE_URL` / `DB_HOST` is set ([POSTGRES.md](POSTGRES.md)). Both are driven through one `Database` interface (`db.py`): the SQL is written once in SQLite's dialect with `?` placeholders and the PostgreSQL backend translates it (placeholders, `LIKE`, `COLLATE NOCASE`, column types, `lastrowid` via `RETURNING`). Tables: `items` (library + metadata + availability + play counts), `timeline`
(schedule and playback history, pruned after 14 days), `settings` (everything in the Settings tab), `meta`.
A custom logo is `/data/logo.png` (`/data/logo_<slug>.png` for the other channels); local media is `/data/media/`.

## Legal and Terms-of-Service position

* **No downloading, no DRM circumvention.** Videos are read at playback speed from YouTube's own delivery
  servers and relayed; nothing is written to disk. Protected/"premium" formats are not touched.
* **But this is not an officially supported way to watch YouTube.** YouTube's ToS restrict accessing content by
  means other than its player/API, and the Data API does not provide stream URLs. There is no fully "supported"
  integration that can feed an IPTV channel; yt-dlp is the pragmatic choice. Treat this as a personal, private,
  home-network project: don't expose it to the internet, don't redistribute the stream.
* **Trademarks and idents.** The channel name and guide title are configurable. The bundled logo is an original
  plain-text wordmark, deliberately not a copy of the official logo; upload your own asset if you have one you
  are entitled to use. The seeded idents/promos are other people's YouTube uploads of broadcast material - they
  are referenced, not copied, and can be disabled or deleted in the UI.

## Audience interaction

The details a user needs are in [AUDIENCE.md](AUDIENCE.md). The design decisions:

* **Same process, same database.** No queue, cache or second service. A 3-second loop (`Audience.tick`) moves polls from scheduled to open to closed, places winners and approved requests, and prunes old data. All writes use `BEGIN IMMEDIATE` transactions on the single connection, and polls have a partial unique index so a channel can only have one active poll, whatever happens concurrently.
* **Priority insertion, not interruption.** A winning song or approved request is inserted into the channel's timeline after the Nth upcoming music video (`Scheduler.insert_priority`): later rows shift by its length, a later duplicate of the same song is removed, and the timeline stays contiguous. The item on air and the one after it are never touched. Rows carry `origin` (`vote_ident`, `vote`, `request`) and `ref`, so a re-plan keeps them.
* **Vote ident is a system item.** A row in `items` with `source='system'`, played from a pre-rendered card image (cached per poll) with a generated jingle and a ticking countdown. System items are excluded from the library views, counts, exports and availability checks, and are never benched.
* **Graphics live in the encoder.** The logo, QR badge, ticker strip and caption are chained in the ffmpeg filter graph (`graphics.py`). Text goes in through text files and `expansion=none`, so viewer text cannot inject filter syntax. A failure replays the item without graphics; three in a row pause graphics for ten minutes. Playback always wins over graphics.
* **QR codes are drawn from the module grid** (segno), pixel-exact, then scaled with nearest-neighbour. The tests decode the grid back out of real stream frames.
* **Viewer identity** is HMAC(secret, device cookie) plus HMAC(secret, network address). Forwarding headers are believed only if configured or the peer is private. Hashes are wiped on a schedule.
* **Control room authentication** (`auth.py`, `authweb.py`): scrypt, hashed session tokens with absolute expiry, a CSRF header plus an Origin check, a login throttle on both address and username, and OpenID Connect sign-in (`oidc.py`: PKCE, signed state cookie, JWKS-verified ID tokens, explicit allow-list, no password for SSO accounts), an allow-list of open paths (streams, playlist, guide, logos, health, public audience routes). Everything else needs a session, so a new route is private by default.
* **Rate limits are stored in SQLite** (`ratelimit.py`, sliding window), so they survive a restart and need no extra service.
* **Typing.** `mypy` reports about 26 findings, almost all `Optional` narrowing in code that predates the audience work (`library.py`, `main.py`, `youtube.py`, `config.py`, `db.py`, `scheduler.py`). None is a known behaviour bug and they are left for a separate clean-up.

## Known limitations

* **Audience features.** See [AUDIENCE.md](AUDIENCE.md#limitations): device-cookie voting can be gamed by a determined person, graphics need `overlay` mode, and it is a single instance.

* **YouTube can break it.** Extraction depends on yt-dlp keeping up with YouTube. The container updates yt-dlp
  on every start; if videos start failing en masse, restart the container. From data-centre/VPN IPs YouTube may
  demand sign-in ("confirm you're not a bot") - a residential connection, or a cookies file, avoids that.
* **Seed accuracy.** Video IDs were resolved by automated search and scoring (official channels preferred) at
  build time. A few may be the wrong cut or get taken down; the checker flags dead ones, and anything can be
  edited or replaced in the UI.
* **Single instance.** One SQLite file, one broadcaster - run exactly one replica.
* **A few seconds of delay.** Tuning in takes ~2-4 s (URL lookup + encoder start), like a normal IPTV channel zap.
* **GPU encoders** (`h264_vaapi`, `h264_qsv`, `h264_nvenc`) are selectable but untested in this build and need
  the device passed into the container; software x264 is the supported default.
