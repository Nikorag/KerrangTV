# Multi-channel, libraries and AI curation: implementation plan

Branch: `feature/multi-channel-libraries`. Status: **Phases 1 (dynamic channels), 2 (libraries), 3 (programming styles) and 4 (channel assets and branding) and 5 (AI curation, backend) done and tested; phases 6 and 7 not started.**

## 1. What the code does today (findings)

| Area | Today | Consequence |
|---|---|---|
| Channels | A Python list, `CHANNELS` in `settings.py`, read once in `create_app`. `app["channels"]` is built at start-up and never changes. | A channel cannot be added or removed without a code change and a restart. |
| "Primary" channel | `kerrang` is special-cased through `PRIMARY` in `settings.py`, `scheduler.py` (timeline table name), `streamer.py` (logo and caption file names), `web.py` (default channel), `main.py` (ident key) and `iptv.py` (`/stream.ts`, `/logo.png`). Its settings live under plain section names, the others under `slug:section`. | The special case has to become a stored "legacy URL alias", not a code path. |
| Per-channel settings | Sections `channel`, `schedule`, `interaction` are per channel. `stream`, `checks`, `audience` are shared. | Keep this model. It already is data-driven for non-primary channels. |
| Timelines | One table per channel: `timeline` for kerrang, `timeline_<slug>` for the rest, created on demand (`scheduler.py:55-87`). | Already dynamic. Needs only a generic name rule, no scheduler change. |
| Library | One `items` table: unique by `video_id` / `(source, location)`. A CSV column `channels` limits an item to some channels (empty = all). Music videos and idents/bumpers/promos are both `items`, split by `category`. | Tracks are already de-duplicated reusable rows. What is missing is the library grouping and the channel-to-library link. |
| Programming style | The channel's `schedule` section (genre/artist/year weights, `blocks`, `artist_gap`, `repeat_minutes`, interstitial rules). | Needs to become a named, shareable entity with per-channel overrides. |
| Scheduler pool | `Scheduler._pools` selects every eligible item and filters by the CSV. | This is the one place the library boundary must be enforced. |
| Admin UI | One static page (`app/static/index.html`) with a channel switcher fed by `META.channels`. | Already iterates channels. Needs new Channels / Libraries / Styles / AI tabs. |
| YouTube | `youtube.py`: `search`, `metadata`, `playlist`, `resolve`; `Library.add_youtube`, `check_item`, `check_batch`, background `Jobs`. | The AI step reuses these. No new YouTube code. |
| Naming clash | `app/library.py` class `Library` is the ingest/check service, not a catalogue. | New entity gets the table name `libraries` and the module `catalogue.py`. The old class is left alone (renaming is churn). |

## 2. Data model (migration 4, SQLite and PostgreSQL)

```
channels            id, slug UNIQUE, name, enabled, archived, number, style_id, legacy_alias,
                    created_at, updated_at              -- per-channel sections keep their `slug:section` rows
libraries           id, slug UNIQUE, name, description, artwork_url, genre, era, meta(json), created_at, updated_at
library_items       library_id, item_id, added_at, weight_override   -- PK (library_id, item_id)
channel_libraries   channel_id, library_id                          -- PK both
styles              id, name UNIQUE, description, config(json)      -- what `schedule` holds today
channel_assets      channel_id, item_id, role                       -- idents/bumpers/promos; replaces items.channels
items               + album, subgenre, decade, explicit            -- nullable, never invented
ai_jobs             id, kind, prompt, params(json), status, progress, target, library_id, usage(json),
                    error, created_at, updated_at, cancel_requested
ai_candidates       id, job_id, artist, title, year, genre, video_id, url, duration, confidence, warnings(json),
                    status (proposed|approved|rejected|imported|duplicate), batch, item_id
```

Migration of an existing install (idempotent, recorded in `meta.schema_version`):

1. `channels`: one row per existing channel (kerrang, scuzz, prock), `legacy_alias=1` for kerrang so `/stream.ts` and `/logo.png` keep working. Existing `slug:section` settings are untouched.
2. `libraries`: one library, "Main library", containing every `music_video` item. All three channels are assigned to it, so behaviour is byte-identical after the upgrade.
3. `styles`: one style per channel, copied from its current `schedule` section (named "Kerrang", "Scuzz", "P-Rock"). Channel-level `schedule` stays as an override layer, so nothing the user saved is lost.
4. `channel_assets`: built from `items.channels` for interstitial categories (empty = every channel). The old column stays for one release, no longer read.
5. A backup copy of the SQLite file is written before the first migration (`kerrang.db.pre-multichannel`).

## 3. Phases (each ends green: tests, ruff, mypy)

**Phase 1: dynamic channels.**
`channels` table and a `ChannelRegistry` that builds/stops `Channel` objects at runtime (scheduler + broadcaster) and removes `PRIMARY` special-casing (file names and URLs resolved from the registry). API: create, edit, duplicate, enable/disable, archive, delete (refuse while viewers are connected unless forced; confirm by typing the slug; archive keeps all data). Defaults for new channels come from `DEFAULTS`, not hard-coded names. Slug rules, unique channel ID/number validation.

**Phase 2: libraries.**
`libraries`, `library_items`, `channel_libraries`. `catalogue.py` service: create/rename/duplicate/delete, add/remove/move/copy tracks, bulk import (reuses `Library.import_*` and takes a `library_id`), search/filter, statistics (tracks, artists, genre/decade split, availability), export/import JSON. Duplicate detection reuses the unique video index and a normalised artist+title check. The scheduler pool becomes: music videos that are in a library assigned to this channel, minus items excluded by the old per-item `channels` list. Pools are invalidated when library membership or assignment changes. A channel with no library gets a clear holding slate and a warning, never "everything".

**Phase 3: programming styles.**
`styles` table; channel references `style_id`; effective schedule config = defaults < style < channel overrides. New style fields (decade weights, track weights, dayparts, weekend/late-night, exclusions) are added next to the existing ones and ignored when absent, so old configs behave as before. A style never names libraries, so it cannot pull in an unassigned one.

**Phase 4: channel assets and branding.**
Idents, bumpers and promos attach to channels via `channel_assets`; an asset can be attached to several channels without re-upload. Per-channel logo variants, overlay colours/fonts and interaction settings are already per channel and get UI. Branding is applied from the channel's own config in every overlay stage (logo, QR, ticker, caption, idents).

**Phase 5: AI curation.**
`app/curation/`: `provider.py` (abstract `CurationProvider`: `plan()` and `suggest()`), `openai_provider.py` (talks to the OpenAI HTTP API with aiohttp, so no new dependency), `service.py` (job runner), `verify.py`.
Flow: the prompt and optional controls become a plan (scope, eras, genres, target size); the provider returns **only artist/title/year/genre suggestions**, in batches that exclude what is already proposed or in the catalogue; each suggestion is resolved to a real video by the existing `YouTube.search`, scored (artist and title match, official channel / "Official Video" markers, penalties for live/cover/remix/lyric, duration limits), then checked with `YouTube.metadata`. **A video ID can only come from a YouTube result, never from the model.** Unverified or alternative-version matches are shown with a warning, not silently accepted. Jobs run in the background in batches until the target is met or the provider stops producing new tracks, store progress after every batch, can be cancelled, and resume after a restart. Nothing is imported until the administrator approves it; import goes through the normal ingest and availability check.
Config: `OPENAI_API_KEY` (and `_FILE`), `OPENAI_MODEL` (overridable in the UI), `OPENAI_BASE_URL`. Retries with backoff on 429/5xx, timeouts, usage (tokens) recorded per job. Without a key the AI tab is hidden and every other feature works.

**Phase 6: UI.**
New tabs (Channels, Libraries, Styles, AI Curation) in the existing page and style: channel cards with logo/now playing/libraries/style, library cards with artwork and statistics, searchable track table, curation prompt with an "Advanced" fold, progress bar, review table (thumbnail, link, duration, confidence, warnings, approve/reject/edit/find another, approve all verified, import).

**Phase 7: docs, compose/env examples, release checks.**
`docs/CHANNELS.md`, `docs/LIBRARIES.md`, `docs/AI_CURATION.md`, README, `.env.example`, compose.

## 4. Test plan

- Channels: create/edit/duplicate/archive/delete, a 4th and 10th channel run, slug and ID clashes, per-channel assets and branding.
- Libraries: shared tracks stay one row, move/copy, duplicate detection, a 5,000-track library, isolation.
- Scheduling: channels play only from their libraries; style cannot reach an unassigned library; per-channel cooldowns independent; no cross-channel timeline contamination; existing scheduler tests pass untouched.
- AI: mock provider and mock YouTube. No key; success; invalid prompt; provider errors, 429, timeout; duplicate suggestions; model-supplied IDs ignored; invalid/unavailable results; partial failure; cancel and resume; approve/reject/edit flow.
- Migration: build a v3 database (the three-channel layout, with votes, requests and a timeline), upgrade, and assert identical channel list, items, timelines, settings and M3U/XMLTV output. Run on SQLite and PostgreSQL.
- Regression: M3U, XMLTV (DTD), stream continuity, overlay command building, QR, voting, requests, now playing.
- Release checks: ruff, mypy (no new findings), full suite on both backends, Docker image build under a throwaway tag, start without `OPENAI_API_KEY`, start from a copy of an existing database, create a channel with its own library and see it play.

## 5. Decisions I have defaulted (tell me if you disagree)

1. Existing installs get **one shared "Main library"** assigned to all three channels, so nothing changes until you split it. The alternative (auto-splitting by genre weights) would guess at your intent.
2. `/stream.ts` and `/logo.png` stay as aliases for the first channel. New channels use `/stream/<slug>.ts`.
3. Programming styles start as copies of each channel's current schedule, so there is no behaviour change.
4. The OpenAI model is a setting with an environment default. I will not hard-code a model name I cannot verify from here.
5. No new Python dependency for OpenAI (plain HTTPS through aiohttp).
6. Deleting a channel never deletes tracks or libraries; deleting a library never deletes tracks that other libraries use.

## 6. Risks

- **Runtime channel changes** touch the broadcaster lifecycle (stopping an encoder, closing clients, removing a timeline). Mitigation: archive is the default, delete needs confirmation, and both stop the broadcaster before removing anything.
- **Interstitial migration** (CSV to join table) is the easiest place to lose branding. Mitigation: keep the old column and add a migration test that compares every channel's idents before and after.
- **AI accuracy.** The model will sometimes name tracks that do not exist or pick the wrong version. Mitigation: it only proposes names; matching, verification and warnings come from YouTube data; the administrator approves everything.
- **YouTube rate limits** during large curation jobs. Mitigation: batches, the existing gentle pacing and backoff, resumable jobs.
