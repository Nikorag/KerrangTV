# Audience interaction and the control panel login

Viewers can vote on what plays next, text the studio, and request songs and artists from their phones. You run all of it from the **Audience** tab of the control room, which now sits behind a proper login.

Nothing here needs a new service. It is the same container, the same SQLite file and the same ffmpeg. QR codes are generated inside the container; no outside service is contacted.

## Contents

1. [Quick start](#quick-start)
2. [Signing in](#signing-in)
3. [The public address (the QR codes depend on it)](#the-public-address)
4. [Voting](#voting)
5. [Text the studio and the ticker](#text-the-studio-and-the-ticker)
6. [Requests](#requests)
7. [Broadcast graphics](#broadcast-graphics)
8. [Moderation and abuse protection](#moderation-and-abuse-protection)
9. [Privacy](#privacy)
10. [Environment variables](#environment-variables)
11. [Database migrations](#database-migrations)
12. [API](#api)
13. [Reverse proxy and Cloudflare Tunnel](#reverse-proxy-and-cloudflare-tunnel)
14. [Troubleshooting](#troubleshooting)
15. [Limitations](#limitations)

## Quick start

1. Make the container reachable from phones, usually through a reverse proxy or a Cloudflare Tunnel, for example `https://tv.example.com`.
2. Set `AUDIENCE_PUBLIC_URL=https://tv.example.com` and start the container.
3. Create your administrator (see below), sign in, open **Audience → Overview** and check there are no warnings.
4. Scan the QR code on a channel's stream with your phone. You should land on the "Text the studio" page.

Messages wait for your approval by default, so nothing a stranger types reaches the screen until you allow it.

## Signing in

There is **no default username or password**. The playlist, guide, streams and logos stay open because players cannot log in; the control room and its API do not.

Create the first administrator in one of three ways:

| Way | How |
|---|---|
| **Setup page** (default) | On first start the logs print a one-time token: `docker compose logs kerrang \| grep setup_token`. Open `/setup`, enter the token, choose a username and a password of at least 10 characters. The token stops working once an administrator exists |
| **Environment** | Set `ADMIN_USER` and `ADMIN_PASSWORD`. The account is created on the first start only, and only if no account exists. Remove the variables afterwards; changing them later has no effect |
| **Command line** | `docker exec -it kerrang-tv-00s python -m app.admin create-user alice` |

Other account commands, which also cover a forgotten password:

```sh
docker exec -it kerrang-tv-00s python -m app.admin reset-password alice
docker exec -it kerrang-tv-00s python -m app.admin list-users
docker exec -it kerrang-tv-00s python -m app.admin delete-user alice
```

Set `ADMIN_NEW_PASSWORD` to supply the password without a prompt.

**Single sign-on.** Administrators can also sign in through OpenID Connect: see [OIDC.md](OIDC.md).

How it is protected:

- Passwords are hashed with **scrypt** and a per-user salt. They are never logged or returned.
- A session is a random token held in a `SameSite=Strict`, `HttpOnly` cookie (`Secure` when the site is served over https). Only a hash of the token is stored. Sessions expire after `SESSION_HOURS` (default 12). Changing a password signs out every other session.
- Every change from the browser must carry a CSRF token, and requests from another origin are refused.
- **Login throttling.** Failed logins are limited per network address and per username (`LOGIN_MAX_ATTEMPTS` within `LOGIN_WINDOW_MINUTES`). The trade-off is that someone who knows your username can lock you out for the window; use the command line to get back in meanwhile if needed.

## The public address

A QR code is only useful if a phone on mobile data can open the address inside it. The container usually only knows its Docker hostname, which phones cannot reach, so the address is chosen in this order:

1. **Audience → Broadcast Graphics → Public base URL** (setting `audience.public_url`)
2. `AUDIENCE_PUBLIC_URL`
3. `PUBLIC_URL`
4. The address you used to open the control room, as a last resort

`localhost`, loopback addresses and single-word hostnames such as `kerrang-tv-00s` are never used. If nothing usable is known, QR codes and voting are switched off and **Overview** says so. Plain `http` addresses work on a home network but get a warning, because phones on mobile data and many browsers dislike them.

The QR codes are drawn into the video by the container itself, so they keep working on screen even if your public website goes down (viewers just cannot reach the page until it returns).

## Switching participation on and off

**Audience → Overview** has a master switch: *Turn on all* / *Turn off all* at the top, and a *Turn on / Turn off* button on each channel. Turning a channel off:

- removes its QR code, ticker and vote idents from the screen (from the next item),
- stops new polls and cancels a poll that is running or waiting for its ident,
- closes messages, requests and voting on its phone pages (the page says the lines are closed).

Playback is never affected, and nothing is deleted: queued messages and requests stay in the review lists, and every individual feature setting keeps its value, so turning it back on restores exactly what you had. The same switch is the first field under *Broadcast Graphics* (`interaction.enabled`), and the API is `POST /api/v1/admin/audience/enabled` with `{"enabled": false}` plus an optional `"channel"`.

## Voting

Every so often a channel plays a short **vote ident** (a card listing the choices, a ticking countdown and a QR code for that poll). Viewers scan it, pick one song and see the result.

- **One vote per viewer per poll.** A viewer is a device cookie combined with the network address, both stored only as keyed hashes. A shared Wi-Fi network is fine (`votes_per_network`, default 5, caps one address).
- **Closing.** A poll closes when its time is up or when you close it. If fewer than `vote_min_votes` votes arrived, no winner is chosen and nothing changes.
- **Ties** go to the song that reached the winning count first, then to the lowest position on the card. The outcome is always the same for the same votes.
- **The winner airs right after the next scheduled song.** Whatever is playing carries on, the next song is not displaced, and later items move back. Artist separation is respected when choosing the choices. The schedule stays contiguous with no gaps.
- **Timing** is random between `vote_min_gap_minutes` and `vote_max_gap_minutes` for each channel, with the voting window set by `vote_duration_seconds`.
- **Tracks** are drawn from the channel's own eligible videos. Anything offered in the last `vote_cooldown_polls` polls is not offered again.

In the control room, **Audience → Voting** shows the live tally, lets you close or cancel the running poll, and lets you start one now, optionally with hand-picked tracks, a different length or without the intro ident. History and results are listed below.

## Text the studio and the ticker

Each channel shows a QR code opposite its logo with the label **TEXT THE STUDIO**, but only while the artist and title caption is on screen (at the start of a music video, and again near the end if the end caption is switched on). It is not on screen the rest of the time, and not during idents, or if a viewer tunes in after the caption has gone. To keep it up permanently, set *QR shown* to `always` under *Broadcast Graphics* (`interaction.qr_mode`). It opens a page styled like a Nokia 3210 handset with a multi-tap keypad (a normal keyboard works too).

- Messages have a nickname (up to `nick_max_chars`) and text (up to `message_max_chars`).
- By default every message goes to **Audience → Messages** and waits for you. Turn on *Auto-approve* to let clean messages through. Messages flagged by the profanity filter are still held (`profanity_action` = `hold`, `mask` or `reject`).
- The profanity filter understands spaced-out letters and number-for-letter swaps. Add your own words under *Extra blocked words*.
- Approved messages scroll **right to left** in a ticker strip during music videos. A message is shown at most `ticker_max_displays` times and not after `ticker_ttl_minutes`.
- **Limits** per viewer: a cooldown between messages, `messages_per_hour`, and an allowance per network address. An identical message is refused for `duplicate_window_minutes`.
- **Blocking.** Block a nickname or a device from the message list, or type a nickname into *Blocked*. A block also rejects that sender's waiting messages.

## Requests

The same page lets viewers ask for a **song** (search the channel's library) or an **artist** (typed; the closest library name is matched, otherwise it is kept as *unmatched* for you to resolve).

- Requests go to **Audience → Requests**. *Approve*, *Reject*, *Remove*, *Prioritise* or, for an unmatched artist, give the library's spelling when approving.
- With *Auto-approve* off (the default) nothing airs until you approve it.
- Approved requests are slotted in **after upcoming songs**, never interrupting the one on air, never nearer than `request_min_ahead` videos, at most one per `request_every_videos` videos, and never breaking artist separation or the repeat window. If a slot is not available the request simply waits.
- A song requested again while the first is still waiting counts as extra interest in it (shown as `+N`) instead of airing twice.
- Overview shows the most requested songs and artists.

## Broadcast graphics

**Audience → Broadcast Graphics** holds every setting, per channel except the public address and retention, which are shared:

- QR on/off, when it shows (with the caption, or always), corner (default: opposite the logo), size and label
- Ticker on/off, label, colours, speed, when it appears, how long it stays, how many messages
- Voting, message and request limits

Scuzz and P-Rock start with their own ticker colours and labels. Changes apply from the next item.

Graphics are never allowed to take the channel off the air. If a filter fails, the item is replayed without graphics, and after three failures in a row graphics pause for ten minutes. `copy` mode has no graphics at all (it never re-encodes), so there is no QR code, ticker or vote ident in that mode.

## Moderation and abuse protection

- Every public endpoint is validated, size-limited and rate limited per viewer and per network address. Over-limit requests get `429` with a `Retry-After`.
- Public pages use a strict Content-Security-Policy with no inline scripts, and viewer text is only ever inserted as text, never as markup.
- Text is cleaned (control and invisible characters removed, whitespace collapsed) before it is stored, shown or sent to ffmpeg.
- Viewers never see other viewers' messages, only their own result.

## Privacy

- Viewer identifiers (device cookie, network address) are stored only as HMAC hashes, keyed with `SECRET_KEY` (generated once and kept in the database if you do not set one).
- Network-address hashes and device hashes are wiped after `ip_retention_hours` (default 24).
- Moderated messages, closed polls and settled requests are deleted after `retention_days` (default 14).
- No viewer accounts, no tracking scripts, no outside requests. Album art shown on the phone page is fetched by the server and cached, so a viewer's phone never contacts YouTube's image host.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `AUDIENCE_PUBLIC_URL` | *(empty)* | Public address used in QR codes. Overridden by the setting in the control room |
| `ADMIN_USER` / `ADMIN_PASSWORD` | `admin` / *(empty)* | Create the first administrator on first start (only while no account exists) |
| `SECRET_KEY` | *(generated)* | Key for viewer hashes. Set it to keep hashes stable across a rebuilt database |
| `TRUST_PROXY` | `auto` | `true` always trusts `CF-Connecting-IP`, `X-Real-IP` and `X-Forwarded-For`; `false` never; `auto` trusts them only from private or loopback peers |
| `COOKIE_SECURE` | `auto` | `Secure` flag on the session cookie: `auto` follows https (including `X-Forwarded-Proto`), or `true` / `false` |
| `SESSION_HOURS` | `12` | Session lifetime |
| `LOGIN_MAX_ATTEMPTS` | `8` | Failed logins allowed per window |
| `LOGIN_WINDOW_MINUTES` | `15` | Length of that window |
| `PASSWORD_MIN_LENGTH` | `10` | Minimum password length |
| `PIXEL_FONT` | *(bundled)* | Path to another TTF for the on-screen pixel text |

## Database migrations

The schema carries a version number in the `meta` table. On start the container applies any missing steps in order, each in a transaction, and each safe to run again. Nothing to do when upgrading.

| Version | Change |
|---|---|
| 1 | Items can be limited to channels (existing) |
| 2 | Audience tables (`users`, `sessions`, `rate_hits`, `polls`, `poll_choices`, `poll_votes`, `messages`, `blocks`, `requests`); `origin` and `ref` columns on each channel's timeline |
| 3 | `stills` table: the result of the still-image scan for each video |

Existing libraries, schedules and settings are kept. Back up `/data` before the first upgrade as for any release.

## API

Public endpoints need no login. They are versioned under `/api/v1/` and throttled.

| Endpoint | Purpose |
|---|---|
| `GET /i/{channel}` | The "Text the studio" page |
| `GET /v/{token}` | The voting page for one poll |
| `GET /api/v1/public/channels/{channel}` | What the channel accepts right now |
| `POST /api/v1/public/channels/{channel}/messages` | Send a message `{nick, text}` |
| `GET /api/v1/public/channels/{channel}/tracks?q=` | Search tracks to request |
| `POST /api/v1/public/channels/{channel}/requests/song` | Request a song `{item_id, nick}` |
| `POST /api/v1/public/channels/{channel}/requests/artist` | Request an artist `{artist, nick}` |
| `GET /api/v1/public/polls/{token}` | Poll state and, when allowed, results |
| `POST /api/v1/public/polls/{token}/vote` | Vote `{choice}` |
| `GET /api/v1/public/art/{id}` | Cached album art |

Signed-in endpoints (session cookie and `X-CSRF-Token` header on changes):

| Endpoint | Purpose |
|---|---|
| `GET /api/auth/state`, `POST /api/auth/login`, `/setup`, `/logout`, `/password` | Authentication |
| `GET /api/v1/admin/audience` | Overview: channels, QR state, warnings, stats |
| `POST /api/v1/admin/audience/enabled` | Master switch `{enabled, channel?}` for one channel or all |
| `GET`/`POST /api/v1/admin/audience/polls` | List or create polls (`?channel=`, `?status=`) |
| `GET /api/v1/admin/audience/polls/candidates?q=&channel=` | Search tracks for a manual poll |
| `POST /api/v1/admin/audience/polls/{id}/close` or `/cancel` | End a poll |
| `GET /api/v1/admin/audience/messages` | Message queue (`?status=`, `?channel=`) |
| `POST /api/v1/admin/audience/messages/moderate` | `{ids, status: approved\|rejected\|deleted}` |
| `POST /api/v1/admin/audience/messages/{id}/block` | `{kind: nick\|device}` |
| `GET`/`POST /api/v1/admin/audience/blocks`, `DELETE …/blocks/{id}` | Blocked senders |
| `GET /api/v1/admin/audience/requests` | Request queue |
| `POST /api/v1/admin/audience/requests/{id}/{approve\|reject\|remove\|prioritise\|deprioritise}` | Review |
| `GET /api/v1/admin/audience/stats` | Counts, top songs and artists |
| `GET /api/v1/admin/audience/qr/{channel}.png`, `…/qr/poll/{id}.png` | QR images |

Existing routes (`/api/status`, `/api/items`, `/api/settings`, …) now require a session too.

## Reverse proxy and Cloudflare Tunnel

Point the proxy at port 8080 of the container and pass the usual forwarding headers. The container works behind both without extra settings when the proxy is on a private network (`TRUST_PROXY=auto`). Set `TRUST_PROXY=true` only if the proxy is the sole way in, otherwise a visitor could forge an address and dodge per-address limits.

Example Cloudflare Tunnel ingress:

```yaml
ingress:
  - hostname: tv.example.com
    service: http://kerrang-tv-00s:8080
  - service: http_status:404
```

Then `AUDIENCE_PUBLIC_URL=https://tv.example.com`. If you would rather not expose the control room, add an access rule on the tunnel for everything except `/i/*`, `/v/*`, `/p/*` and `/api/v1/public/*`.

The container's health check is `GET /healthz`.

## Troubleshooting

| Problem | What to check |
|---|---|
| No QR code on screen | It only appears with the artist/title caption, so check the caption is enabled (*Settings → Stream*) or set *QR shown* to `always`. **Overview** shows other causes: no public address, or QR switched off. `copy` mode never shows graphics |
| QR opens a page that will not load | The public address is wrong or not reachable from outside your network. Fix it under *Broadcast Graphics* |
| QR code is too small to scan | Raise *QR size* (pixels per module). 3 suits a sofa at 480p, 4 or 5 for a larger room |
| I do not know the setup token | `docker compose logs kerrang \| grep setup_token`. If an account exists already, use the command line instead |
| Locked out | Wait out the login window, or `docker exec -it kerrang-tv-00s python -m app.admin reset-password USER` |
| All viewers appear to be one address | The proxy headers are not trusted: set `TRUST_PROXY=true` behind a public proxy |
| Messages never appear on screen | They are waiting for approval, the ticker is off, or the video is in `copy` mode |
| A request never airs | It is not approved, or no slot satisfies artist separation and the minimum distance yet |

## Limitations

- One viewer is one device cookie plus one network address. Someone who clears cookies and changes network can vote twice; the limits make this tedious, not impossible.
- Graphics need the `overlay` stream mode.
- Everything runs in one process with one database: run a single replica.
- The pixel font is bundled (SIL Open Font License). Another font is a `PIXEL_FONT` away.
- Login lockout works per username as well as per address, so a determined attacker can briefly lock out a known username.
