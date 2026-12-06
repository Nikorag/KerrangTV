# Libraries

A library is a named group of music videos. Channels are assigned libraries and play music **only** from those.
Tracks are shared: a track is one row in the catalogue, and any number of libraries can hold it. Nothing is ever copied.

```
track (one row)  <--  library "Rock 00s"    <--  channel Kerrang!
                 <--  library "Classic Rock" <--  channel Kerrang!, channel Scuzz
```

## What you get when you upgrade

The first start after the upgrade creates one **Main library** that holds every music video, and assigns it to every
channel. What each channel plays does not change until you split it up. A copy of the SQLite database is written first
(`kerrang.db.pre-v5`). Idents, bumpers and promos are not library tracks; they stay on their channel list.

## The rules

- A channel plays music videos from the libraries assigned to it, and from nowhere else.
- A channel with **no** library assigned has nothing to play, not even idents. It holds on its branded slate and the
  channel list shows a warning (also when its libraries have no playable tracks). It never falls back to "everything".
- New tracks (from a URL, a playlist, a manifest, a search) join the **default library** unless you name another.
  Use `"library": <id or slug>` on the import or add call. A track the catalogue already has is shared into that library
  rather than added twice.
- Deleting a library never deletes tracks. A library that channels use is refused unless you force it. Deleting a
  channel never deletes libraries or tracks.
- Taking tracks out of a library re-plans the channels that used it: what has not aired yet is rebuilt. The song on air
  finishes first.
- A track that is in no library can never play. `GET /api/items?library=none` lists them.

## API

All calls need an admin session (or the API key where the rest of the API accepts it). `ref` is a library id or slug.

| Call | Does |
|---|---|
| `GET /api/libraries` | every library with track count, playable count, hours, channels and which one is the default |
| `POST /api/libraries` | create: `name`, optional `description`, `slug`, `genre`, `era`, `artwork_url` |
| `PATCH /api/libraries/{ref}` | rename or edit; `{"default": true}` makes it the default for new tracks |
| `DELETE /api/libraries/{ref}[?force=1]` | delete the library (tracks stay) |
| `POST /api/libraries/{ref}/duplicate` | a new library with the same tracks (shared) |
| `GET /api/libraries/{ref}/tracks` | search and filter: `q`, `status`, `genre`, `enabled`, `sort`, `limit`, `offset` |
| `POST /api/libraries/{ref}/tracks` | add existing tracks: `{"ids": [...]}` |
| `POST /api/libraries/{ref}/tracks/remove` | take tracks out |
| `POST /api/libraries/{ref}/tracks/copy` / `move` | share into / move to another: `{"to": ref, "ids": [...]}` |
| `GET /api/libraries/{ref}/stats` | tracks, artists, hours, playable, unavailable, genre and decade split, top artists |
| `GET /api/libraries/{ref}/duplicates` | tracks that look like the same song (see below) |
| `GET /api/catalogue/duplicates` | the same, across everything |
| `GET /api/libraries/{ref}/export` | JSON file of the library and its tracks |
| `POST /api/libraries/import` | load an export into a new library (`name` to rename) or `into` an existing one |
| `GET`/`PUT /api/channels/{slug}/libraries` | read or replace a channel's libraries: `{"libraries": [ref, ...]}` |

Creating a channel takes `"libraries": [...]`. Left out, a new channel gets the default library and a copy shares its
source's.

## Duplicates

A video id is unique in the catalogue, so the same video is never stored twice. Different videos of the same song (an
official video and a lyric video) are caught by comparing artist and title with accents, punctuation and tags such as
`(Official Video)` or `[HD]` ignored. This only reports them. You decide which to keep.

## Import and export

An export holds the library's name and description and each track's source, video id or location, artist, title, year,
genre, duration, weight and status. Importing it elsewhere creates the library and adds the tracks; tracks the catalogue
already has are linked, not duplicated. Bad rows are reported by row number and the rest are still imported.
