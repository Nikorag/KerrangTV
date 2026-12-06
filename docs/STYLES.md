# Programming styles

A programming style is a named set of schedule settings that any number of channels can follow: how often idents air,
how long before a video or artist repeats, genre, artist, decade and track weights, themed blocks, time-of-day
dayparts and exclusions. Styles are separate from libraries: a library says **which music a channel can reach**, a
style says **how it is played**.

The effective schedule of a channel is built in three layers:

```
schedule defaults  <  the channel's style  <  the channel's own overrides
```

A channel's overrides hold only what it does differently from its style, so a later change to the style still reaches
every channel that follows it, except for the settings a channel has overridden. Setting an override back to the
style's value removes it.

A channel follows at most one style. A channel with no style uses the schedule defaults.

## What you get when you upgrade

Each existing channel's schedule (its built-in flavour plus anything you had saved) becomes a style named after the
channel (for example "Scuzz 00s") and the channel follows it with no overrides. What each channel plays does not change.
A new channel has no style until you give it one; a copy follows its source's style with the same overrides.

## Settings a style can hold

Everything under *Schedule* in the control room, and these fields, which have no effect while empty:

| Setting | Meaning |
|---|---|
| `decade_weights` | `{"1990s": 1.5, "2010s": 0}` multiplier by decade |
| `track_weights` | `{"<youtube video id>": 2}` multiplier for single tracks |
| `dayparts` | soft, time-of-day weighting: `{name, enabled, days, start, end, genre_weights, artist_weights, decade_weights}` |
| `exclude_genres`, `exclude_artists` | never air these |
| `exclude_tracks` | never air these videos (YouTube ids) |

**Dayparts** adjust weights without restricting the pool. `days` are 0 (Monday) to 6 (Sunday); `start`/`end` are local
times in the schedule's timezone and may wrap past midnight (`23:00` to `05:00` covers the small hours of the next
day). A weekend is `days: [5, 6]` with `00:00`-`00:00`; late night is `23:00`-`05:00`. When several apply, their
multipliers combine. **Themed blocks** (the older feature) still restrict the pool to a genre, artist or era.

**Exclusions** are hard. Unlike a weight of 0, which relaxes if nothing else is left, an excluded track never airs, and
requests and votes are never offered it. If everything is excluded the channel has no music to play.

A style cannot name libraries. Any setting it does not know is refused, so a style can never give a channel access to a
library it was not assigned.

## API

| Call | Does |
|---|---|
| `GET /api/styles` | every style with its settings and the channels that follow it |
| `POST /api/styles` | create: `name`, `description`, `config`; or `from_channel: "<slug>"` (that channel's current schedule), or `from_style: <id>` |
| `GET`/`PATCH /api/styles/{id}` | read, or change `name`, `description`, `config` (the whole set of settings is replaced) |
| `POST /api/styles/{id}/duplicate` | copy under a new name |
| `DELETE /api/styles/{id}` | delete; refused while channels follow it |
| `GET /api/channels/{slug}/style` | the channel's style and the settings it overrides |
| `PUT /api/channels/{slug}/style` | `{"style": <id or null>, "reset_overrides": false}` |
| `POST /api/channels/{slug}/style/reset` | drop the channel's overrides so it follows the style exactly |

Editing a style, or changing which one a channel follows, re-plans what has not aired yet on the channels affected.
`PUT /api/settings?channel=<slug>` with a `schedule` section keeps working: only the differences from the style are
stored as that channel's overrides.
