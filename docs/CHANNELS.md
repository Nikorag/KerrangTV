# Managing channels

Channels are data, not code. The three built-in channels (Kerrang!, Scuzz, P-Rock) are just the first three rows of the `channels` table; you can add as many more as you like from **Channels** in the control room, with no restart.

## What a channel is

| Part | Where it lives |
|---|---|
| Identity: name, number, guide ID (`tvg-id`), description, group | the channel's own `channel` settings |
| Programming rules, audience features, colours | its own `schedule` and `interaction` settings |
| What has aired and what is next | its own timeline table, `timeline_<slug>` |
| Logo | `logo_<slug>.png` in the data folder (the original channel keeps `logo.png`) |
| Switched on / archived | the `channels` table |

The video stream, the encoder settings and the availability checks are shared by every channel.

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

The first start after the upgrade adds the `channels` table and fills it with the three built-in channels, so nothing you had changes. A copy of the database is written beside it first (`kerrang.db.pre-v<N>` for the schema version it upgrades to, SQLite only).

## Libraries and programming styles

A channel plays music videos only from the libraries assigned to it: see [LIBRARIES.md](LIBRARIES.md). A new channel gets the default library unless you choose others, a copy shares its source's libraries, and `"libraries": []` leaves it with none (it then holds on its slate). Reusable programming styles are the next step: see [MULTI_CHANNEL_PLAN.md](MULTI_CHANNEL_PLAN.md).
