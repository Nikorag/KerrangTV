# Managing channels

Channels are data, not code. The three built-in channels (Kerrang!, Scuzz, P-Rock) are just the first three rows of the `channels` table; you can add as many more as you like from **Channels** in the control room, with no restart.

## What a channel is

| Part | Where it lives |
|---|---|
| Identity: name, number, guide ID (`tvg-id`), description, group | the channel's own `channel` settings |
| Programming rules, audience features, colours | its own `schedule` and `interaction` settings |
| What has aired and what is next | its own timeline table, `timeline_<slug>` |
| Logo | `logo_<slug>.png` in the data folder (the original channel keeps `logo.png`) |
| Look: logo placement and opacity, caption timing, margins, font and colours | the channel's `branding` overrides (see below) |
| Idents, bumpers and promos | attached to the channel in `channel_assets` (see below) |
| Switched on / archived | the `channels` table |

The video stream, the encoder settings and the availability checks are shared by every channel.

## Kinds of channel

A channel plays either music videos (the default, described here) or, with `kind: "jellyfin"`, films and shows from your Jellyfin server picked by tag, with a 48 hour programme guide and no idents or audience features. See [JELLYFIN.md](JELLYFIN.md).

## Operations

| Action | What it does |
|---|---|
| **New channel** | A blank channel with neutral settings, or a copy of an existing one (identity, schedule, interaction settings and logo). It starts scheduling at once and gets its own ident. The slug (used in `/stream/<slug>.ts`) is made from the name and cannot change later |
| **Edit** | Name, number, guide ID, description. Everything else is under **Settings** for that channel (pick it in the bar at the top) |
| **Duplicate** | A new channel copied from this one |
| **Switch off / on** | The channel stays configured and editable but is out of the playlist and guide, and its stream returns 404 |
| **Archive / Restore** | The channel stops completely and leaves the lists. Its settings, schedule and audience data are kept; restore brings it back as it was. The last active channel cannot be archived |
| **Delete** | Removes the channel, its settings, timeline, logo and audience data. You must type its slug, and it refuses while people are watching unless you force it. Tracks are never deleted. The original channel cannot be deleted (archive it) |

Channel numbers and guide IDs must be unique, so players can tell the channels apart.

## URLs

The original channel keeps `/stream.ts` and `/logo.png`, so existing Dispatcharr setups carry on. Every channel, including the original, also answers on `/stream/<slug>.ts` and `/logo/<slug>.png`. `/playlist.m3u` and `/epg.xml` list every switched-on channel in number order.

## API

All need a signed-in session (and the CSRF header for changes).

```
GET    /api/channels
POST   /api/channels                       {name, slug?, number?, description?, copy_of?}
PATCH  /api/channels/{slug}                {name?, number?, id?, description?, group?, enabled?}
POST   /api/channels/{slug}/duplicate      {name, slug?, number?, description?}
POST   /api/channels/{slug}/archive
POST   /api/channels/{slug}/restore
DELETE /api/channels/{slug}?confirm={slug}[&force=1]
```

## Upgrading

The first start after the upgrade adds the `channels` table and fills it with the three built-in channels, and attaches every ident, bumper and promo to the channels the old per-item list allowed, so nothing you had changes. A copy of the database is written beside it first (`kerrang.db.pre-v<N>` for the schema version it upgrades to, SQLite only).

## Libraries and programming styles

A channel plays music videos only from the libraries assigned to it: see [LIBRARIES.md](LIBRARIES.md). A new channel gets the default library unless you choose others, a copy shares its source's libraries, and `"libraries": []` leaves it with none (it then holds on its slate). How a channel plays that music is its programming style: see [STYLES.md](STYLES.md).

## Idents, bumpers and promos (assets)

An ident, bumper or promo is added once and **attached** to the channels that may air it. A channel airs only the
interstitials attached to it. An asset can be attached to any number of channels without adding it again.

- A new blank channel starts with the assets that every other active channel shares, plus its own built-in ident. A copy
  starts with its source's assets (not the source's own built-in ident).
- Detaching an asset, archiving a channel and deleting a channel never delete the asset. An asset attached to no channel
  airs nowhere; `GET /api/assets?unattached=1` lists them.
- Detaching re-plans that channel's upcoming schedule; the item on air finishes first.
- The old per-item channel list in the Library table still works for interstitials: it sets the attachments (empty means
  every channel that exists now). The attachments are authoritative from then on.

```
GET  /api/assets[?category=ident|bumper|interstitial|promo&channel=<slug>&unattached=1&q=...]
PUT  /api/assets/{id}/channels             {"channels": ["scuzz", "prock"]}
GET  /api/channels/{slug}/assets
POST /api/channels/{slug}/assets           {"ids": [...]}            attach
POST /api/channels/{slug}/assets/detach    {"ids": [...]}
POST /api/channels/{slug}/assets/copy      {"from": "<slug>"}        attach everything another channel has
```

## Branding

Logo (uploaded per channel), name, guide entry, QR label, ticker colours and label, and idents were already per channel.
A channel can also override how the shared stream looks, for itself only: `channel.branding` in its settings holds any of

`logo_enabled`, `logo_width_pct`, `logo_margin_x`, `logo_margin_y`, `logo_opacity`, `caption_enabled`, `caption_start`,
`caption_seconds`, `caption_end_enabled`, `caption_end_before`, `caption_end_seconds`, `caption_margin_x`, `caption_margin_y`, `caption_font`, `caption_color`, `caption_box_color`.

Anything not listed uses the shared `stream` setting of the same name. Colours are `#RRGGBB`. The artist line of the
caption uses `caption_color` on `caption_box_color`; the title line is the reverse. A patch to `branding` replaces the
whole set (send `{}` to go back to the shared look). The settings API shows the shared stream settings untouched, so
saving the stream form never copies one channel's look onto the others. The MPEG-TS service provider name is the
channel's name.

```
PUT /api/settings?channel=scuzz    {"channel": {"branding": {"caption_color": "#FF2A2A", "logo_opacity": 0.7}}}
```
