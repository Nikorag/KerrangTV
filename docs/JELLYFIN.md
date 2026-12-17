# Jellyfin channels

A Jellyfin channel is a linear channel that plays **films and shows from your Jellyfin server, picked by tag**. It is the same kind of channel as the music ones (always on, pinned to the clock, you join part-way through, listed in the playlist and guide) with a different source and a few things switched off:

| | Music channel | Jellyfin channel |
|---|---|---|
| Plays | music videos from its libraries | films and episodes from Jellyfin that carry the tags you choose |
| Guide | hour-long "Non Stop ..." blocks | **48 hours of real programmes**: title, episode, description, genre, year |
| Channel logo on the picture | yes (overlay mode) | **always** (it is encoded even if the shared stream mode is `copy`) |
| Idents, bumpers, promos | yes | **never** |
| Audience (QR code, ticker, votes, requests, messages) | yes | **never** |
| Artist / title caption | yes | no |

Nothing is downloaded or copied. When somebody watches, ffmpeg reads the original file from Jellyfin at playback speed, encodes it with the channel logo and relays it, exactly as it does for YouTube.

## Set it up

1. In Jellyfin: **Dashboard -> API Keys -> +**, name it anything.
2. Give the container the address and the key, then restart it:

   ```
   JELLYFIN_URL=http://jellyfin:8096
   JELLYFIN_API_KEY=...            # or JELLYFIN_API_KEY_FILE=/run/secrets/jellyfin_key
   ```

   The address must be reachable **from this container** (use the Docker network name or the host's LAN address, not `localhost` unless Jellyfin is in the same container). The key is sent in a request header only. It is never put in a URL, the playlist, the guide or the logs, and the control room never shows it.
3. Tag things in Jellyfin (edit a film or series, add a tag such as `kids` or `friday-night`). Tag a **series** and every episode of it is included.
4. In the control room: **Channels -> New channel -> Plays: Films and shows from Jellyfin, by tag**. Tick tags (the list comes from Jellyfin), choose *any of* or *all of*, press **Preview** to see how many programmes and hours that is, and save.

The channel gets a wordmark logo made from its name if you have not uploaded one (upload your own under **Settings** for that channel). It starts planning at once.

## Tags

* **Any of the tags**: a programme with at least one of the chosen tags. **All of the tags**: only programmes that carry every one.
* A tagged **series** brings all its episodes. A tagged **film**, **episode** or **video** is included on its own. You can untick *Films*, *Episodes* or *Other videos* to narrow it.
* Items Jellyfin has no length for, or no file for (missing episodes), are left out.
* Tags are matched without regard to case.

## The schedule and the guide

* The timeline is planned **by the clock**, not by a number of items: it always reaches at least 48 hours ahead (more if `epg_hours` for the channel is higher), so the guide is never short. Programmes are picked at random, weighted equally, and a programme is not repeated within 24 hours while there is anything else to play (a small tag set repeats sooner rather than leaving dead air). The same series does not run back to back unless it is all there is.
* `/epg.xml` lists every planned programme for the channel. An episode is the **series** as the title, the **episode name** as the sub-title, with `S01E02` and XMLTV episode numbers; a film is its own title. The description, genres (or *Movie* / *Series*) and year come from Jellyfin. The guide starts an hour in the past so players can show what just finished.
* Programmes run **back to back with nothing in between**. There is no ident, bumper, promo or advert slot on these channels, and attaching one is refused (`400`). Whatever a style or a saved setting says, `interstitial_every` is 0 for them.
* Real playing times can differ from Jellyfin's by a second or two; the schedule corrects itself at each programme boundary while somebody is watching, exactly as for music.

## Staying in step with Jellyfin

The channel's programmes are re-read **when you save it, when you press Sync now, and every 30 minutes**.

* A programme that is **removed or loses its tag** leaves the channel and every upcoming slot it had at once; the one on air finishes.
* A **new or newly tagged** programme joins the pool and is used as the schedule extends. The plan that has already been published is not reshuffled each time someone adds a film.
* **Changing the tags** (Edit, or `PUT /api/channels/{slug}/jellyfin`) re-plans the whole upcoming schedule.
* If Jellyfin **cannot be reached**, nothing changes: the channel keeps its programmes and plan. If it answers with *nothing* for a channel that had programmes, the background refresh keeps what it had (it assumes a glitch such as a library scan); pressing Sync now or saving believes the answer.
* If Jellyfin is down when a programme fails to play, the programme is **not** marked as broken (a programme that fails three times for other reasons is benched until the next sync, as for YouTube).

Each channel keeps its programmes in its own library, **Jellyfin: <channel name>**. It is managed automatically (listed under Libraries, hidden from the music Library table and from export), and deleted with the channel. Programmes are never added to your music libraries and music never plays on a Jellyfin channel.

## API

All need a signed-in session (and the CSRF header for changes).

```
GET  /api/jellyfin                          {configured, host, ok, name, version}   host only: no key, no path
GET  /api/jellyfin/tags                     {tags: [...]}
POST /api/jellyfin/preview                  {tags, tag_mode?, types?} -> {programmes, hours, movies, episodes, sample}
POST /api/channels                          {name, kind: "jellyfin", jellyfin: {tags, tag_mode?, types?}, ...}
POST /api/channels/{slug}/duplicate         copies a Jellyfin channel with the same tags (or send new `jellyfin`)
PUT  /api/channels/{slug}/jellyfin          {tags, tag_mode?, types?}   change tags, re-read, re-plan
POST /api/channels/{slug}/jellyfin/sync     re-read now
```

`tag_mode` is `any` (default) or `all`; `types` is any of `Movie`, `Episode`, `Video` (default all three). Channel listings show `kind` and, for Jellyfin channels, a `jellyfin` object with the tags, the number of programmes matched, their total hours and when they were last synced. Everything else about a channel (name, number, guide ID, switch off, archive, delete) works as in [CHANNELS.md](CHANNELS.md).

## Limits

* Playback is the **original file**, decoded and re-encoded to the stream size (854x480 by default). A 4K HEVC file costs noticeably more CPU than a YouTube 480p stream; the encoder settings under **Settings -> Stream** apply as usual. Hardware decoding is not set up.
* The first audio track is used; subtitles are not shown. Seeking into a file needs Jellyfin (or whatever is in front of it) to answer HTTP range requests, which it does by default.
* The API key you create decides what is visible. Use one belonging to a server where the tagged items are in libraries it can read.
* One Jellyfin server per instance.
* Developed against Jellyfin's documented API (10.8 onwards: `/Items`, `/Items/Filters`, `/Videos/{id}/stream?static=true`) with a test double; if your version answers differently, `LOG_LEVEL=DEBUG` and the channel's *warnings* in the Channels tab are the first places to look.
