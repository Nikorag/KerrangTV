"""Persistence: SQLite by default, PostgreSQL optionally. One connection, used only from the event-loop thread."""
from __future__ import annotations

import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from collections.abc import Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL DEFAULT 'youtube',      -- youtube | local | url
    video_id TEXT,                               -- YouTube video id
    location TEXT,                               -- file path (local) or URL (url)
    title TEXT NOT NULL DEFAULT '',
    artist TEXT NOT NULL DEFAULT '',
    duration REAL NOT NULL DEFAULT 0,
    thumbnail TEXT NOT NULL DEFAULT '',
    year INTEGER,
    genre TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'music_video',
    weight REAL NOT NULL DEFAULT 1.0,
    enabled INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unchecked',
    status_detail TEXT NOT NULL DEFAULT '',
    last_checked REAL,
    fail_count INTEGER NOT NULL DEFAULT 0,
    play_count INTEGER NOT NULL DEFAULT 0,
    last_played REAL,
    added_at REAL NOT NULL,
    added_via TEXT NOT NULL DEFAULT '',
    channels TEXT NOT NULL DEFAULT ''            -- comma-separated channel slugs; empty = every channel
);
CREATE UNIQUE INDEX IF NOT EXISTS items_video ON items(video_id) WHERE video_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS items_location ON items(source, location) WHERE location IS NOT NULL;
CREATE INDEX IF NOT EXISTS items_status ON items(status, enabled, category);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    start REAL NOT NULL,
    duration REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'scheduled',     -- scheduled | aired | failed | skipped
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS timeline_start ON timeline(start);

CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Versioned migrations, applied in order and recorded in meta.schema_version.
# The base SCHEMA above only ever holds what version 1 had; later changes live
# here so existing databases upgrade in place.
AUDIENCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    pw_hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_login REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,                          -- sha256 of the cookie token
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS rate_hits (bucket TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS rate_hits_bucket ON rate_hits(bucket, ts);

CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,                   -- unguessable id used in the public URL / QR code
    status TEXT NOT NULL DEFAULT 'scheduled',     -- scheduled | open | closed | cancelled
    source TEXT NOT NULL DEFAULT 'auto',          -- auto | manual
    created_at REAL NOT NULL,
    opens_at REAL,
    closes_at REAL,
    closed_at REAL,
    duration REAL NOT NULL,
    min_votes INTEGER NOT NULL DEFAULT 1,
    show_results INTEGER NOT NULL DEFAULT 1,
    ident_id INTEGER,                             -- timeline row of the voting ident
    outcome TEXT NOT NULL DEFAULT '',             -- queued | no_votes | below_threshold | unavailable | cancelled
    winner_choice INTEGER,
    winner_row INTEGER,                           -- timeline row the winner was inserted as
    total_votes INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS polls_channel ON polls(channel, status);
CREATE UNIQUE INDEX IF NOT EXISTS polls_one_active ON polls(channel) WHERE status IN ('scheduled','open');
CREATE TABLE IF NOT EXISTS poll_choices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_id INTEGER NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    artist TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    UNIQUE(poll_id, position)
);
CREATE TABLE IF NOT EXISTS poll_votes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    poll_id INTEGER NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
    choice_id INTEGER NOT NULL REFERENCES poll_choices(id) ON DELETE CASCADE,
    device_hash TEXT NOT NULL,
    ip_hash TEXT,
    created_at REAL NOT NULL,
    UNIQUE(poll_id, device_hash)
);
CREATE INDEX IF NOT EXISTS poll_votes_ip ON poll_votes(poll_id, ip_hash);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    nick TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',       -- pending | approved | rejected | deleted
    reason TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    approved_at REAL,
    moderated_at REAL,
    moderated_by TEXT NOT NULL DEFAULT '',
    device_hash TEXT,
    ip_hash TEXT,
    norm_hash TEXT NOT NULL DEFAULT '',
    flagged INTEGER NOT NULL DEFAULT 0,
    shown_count INTEGER NOT NULL DEFAULT 0,
    last_shown_at REAL
);
CREATE INDEX IF NOT EXISTS messages_channel ON messages(channel, status, created_at);
CREATE TABLE IF NOT EXISTS blocks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                           -- nick | device
    value TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(kind, value)
);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel TEXT NOT NULL,
    kind TEXT NOT NULL,                           -- song | artist
    item_id INTEGER,                              -- song requests: the library item
    artist_query TEXT NOT NULL DEFAULT '',        -- artist requests: what the viewer typed
    matched_artist TEXT NOT NULL DEFAULT '',      -- artist requests: library artist it matched ('' = none yet)
    nick TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',       -- pending | unmatched | approved | scheduled | played | rejected | removed | duplicate
    priority INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    moderated_at REAL,
    moderated_by TEXT NOT NULL DEFAULT '',
    placed_at REAL,
    placed_row INTEGER,                           -- timeline row it was scheduled as
    placed_item INTEGER,                          -- item actually scheduled (artist requests choose a track)
    duplicate_of INTEGER,
    device_hash TEXT,
    ip_hash TEXT,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS requests_channel ON requests(channel, status, created_at);
"""


def _m1_item_channels(db: Database) -> None:
    if "channels" not in db.columns("items"):
        # A single-channel (Kerrang-only) database: its idents and promos are
        # Kerrang's and must not turn up on the other channels.
        db.x("ALTER TABLE items ADD COLUMN channels TEXT NOT NULL DEFAULT ''")
        db.x("UPDATE items SET channels='kerrang' WHERE category IN ('ident','bumper','interstitial','promo')")


def _m2_audience(db: Database) -> None:
    db.script(AUDIENCE_SCHEMA)
    ensure_timeline_columns(db)


def ensure_timeline_columns(db: Database) -> None:
    """Every channel's timeline table carries where a row came from:
    '' = normal rotation, 'vote_ident' / 'vote' / 'request' = audience."""
    for table in db.tables("timeline"):
        cols = db.columns(table)
        if "origin" not in cols:
            db.x(f"ALTER TABLE {table} ADD COLUMN origin TEXT NOT NULL DEFAULT ''")
        if "ref" not in cols:
            db.x(f"ALTER TABLE {table} ADD COLUMN ref INTEGER")


STILLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS stills (
    item_id    INTEGER PRIMARY KEY,
    verdict    TEXT NOT NULL,                 -- still | moving | unknown
    motion     REAL,
    changed    REAL,
    samples    INTEGER NOT NULL DEFAULT 0,
    scanned_at REAL NOT NULL,
    kept       INTEGER NOT NULL DEFAULT 0     -- the operator looked and wants it kept
);
"""


def _m3_stills(db: Database) -> None:
    db.script(STILLS_SCHEMA)


CHANNELS_SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    slug       TEXT PRIMARY KEY,                 -- stable id: used in URLs, settings keys and timeline_<slug>
    enabled    INTEGER NOT NULL DEFAULT 1,       -- off: kept (and editable) but not on air, in the playlist or the guide
    archived   INTEGER NOT NULL DEFAULT 0,       -- archived: not running at all; configuration and data are kept
    legacy     INTEGER NOT NULL DEFAULT 0,       -- the original channel: plain settings section names, /stream.ts, /logo.png
    position   INTEGER NOT NULL DEFAULT 0,
    preset     TEXT NOT NULL DEFAULT '{}',       -- JSON: the channel's starting identity / schedule / interaction
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""


def _m4_channels(db: Database) -> None:
    """Channels become data. The three built-in channels are inserted with their presets, so an existing install keeps
    exactly the channels, settings and timelines it had."""
    import json
    from .settings import CHANNELS
    db.script(CHANNELS_SCHEMA)
    if db.one("SELECT 1 FROM channels"):
        return
    now = time.time()
    for pos, c in enumerate(CHANNELS):
        preset = {k: v for k, v in c.items() if k != "slug"}
        db.x("INSERT INTO channels(slug, enabled, archived, legacy, position, preset, created_at, updated_at) "
             "VALUES(?,?,?,?,?,?,?,?)", (c["slug"], 1, 0, 1 if pos == 0 else 0, pos, json.dumps(preset), now, now))


LIBRARIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    slug        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    artwork_url TEXT NOT NULL DEFAULT '',
    genre       TEXT NOT NULL DEFAULT '',
    era         TEXT NOT NULL DEFAULT '',
    meta        TEXT NOT NULL DEFAULT '{}',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS library_items (          -- a track can sit in any number of libraries: one items row
    library_id INTEGER NOT NULL,
    item_id    INTEGER NOT NULL,
    added_at   REAL NOT NULL,
    PRIMARY KEY (library_id, item_id)
);
CREATE INDEX IF NOT EXISTS library_items_item ON library_items(item_id);
CREATE TABLE IF NOT EXISTS channel_libraries (      -- a channel schedules only from the libraries assigned here
    channel    TEXT NOT NULL,
    library_id INTEGER NOT NULL,
    PRIMARY KEY (channel, library_id)
);
"""


def _m5_libraries(db: Database) -> None:
    """Libraries become data. An existing install gets one "Main library" holding every music video and assigned to
    every channel, so what each channel plays does not change until the operator splits it. Safe to run again: it only
    fills in what is missing (a database copied from an older version arrives here with a library but no links)."""
    db.script(LIBRARIES_SCHEMA)
    now = time.time()
    main = db.one("SELECT id FROM libraries ORDER BY id LIMIT 1")
    if main is None:
        db.x("INSERT INTO libraries(slug, name, description, created_at, updated_at) VALUES(?,?,?,?,?)",
             ("main", "Main library", "Every music video, shared by all channels until you split it up.", now, now))
        main = db.one("SELECT id FROM libraries WHERE slug='main'")
    assert main is not None
    lib = int(main["id"])
    if not db.meta_get("default_library"):
        db.meta_set("default_library", str(lib))
    db.x("INSERT INTO library_items(library_id, item_id, added_at) "
         "SELECT ?, id, added_at FROM items WHERE category='music_video' AND source<>'system' "
         "AND id NOT IN (SELECT item_id FROM library_items)", (lib,))
    db.x("INSERT INTO channel_libraries(channel, library_id) SELECT slug, ? FROM channels "
         "WHERE slug NOT IN (SELECT channel FROM channel_libraries)", (lib,))


STYLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS styles (                 -- a named, reusable set of schedule settings
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    config      TEXT NOT NULL DEFAULT '{}',          -- JSON: only what differs from the schedule defaults
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
"""


def _m6_styles(db: Database) -> None:
    """Programming styles. Each existing channel's schedule (its preset plus anything saved) becomes a style named after
    the channel, and the channel follows it with no overrides. What each channel plays does not change."""
    import json
    from .settings import DEFAULTS, PRIMARY, _merge, diff_config
    db.script(STYLES_SCHEMA)
    if "style_id" not in db.columns("channels"):
        db.x("ALTER TABLE channels ADD COLUMN style_id INTEGER")
    now = time.time()
    for row in db.q("SELECT slug, legacy, preset FROM channels WHERE style_id IS NULL ORDER BY position, slug"):
        slug = row["slug"]
        try:
            preset = json.loads(row["preset"] or "{}")
        except ValueError:
            preset = {}
        key = "schedule" if (row["legacy"] or slug == PRIMARY) else f"{slug}:schedule"
        saved_row = db.one("SELECT value FROM settings WHERE key=?", (key,))
        try:
            saved = json.loads(saved_row["value"]) if saved_row else {}
        except ValueError:
            saved = {}
        full = _merge(_merge(json.loads(json.dumps(DEFAULTS["schedule"])), preset.get("schedule") or {}),
                      saved if isinstance(saved, dict) else {})
        cfg = diff_config(full, DEFAULTS["schedule"])
        ckey = "channel" if (row["legacy"] or slug == PRIMARY) else f"{slug}:channel"
        crow = db.one("SELECT value FROM settings WHERE key=?", (ckey,))
        try:
            saved_ch = json.loads(crow["value"]) if crow else {}
        except ValueError:
            saved_ch = {}
        ident = _merge(_merge(json.loads(json.dumps(DEFAULTS["channel"])), preset.get("channel") or {}),
                       saved_ch if isinstance(saved_ch, dict) else {})
        name = str(ident.get("name") or slug).strip()[:80] or slug
        base, n = name, 2
        while db.one("SELECT 1 FROM styles WHERE name=?", (name,)):
            name, n = f"{base} ({n})", n + 1
        with db.tx():
            cur = db.x("INSERT INTO styles(name, description, config, created_at, updated_at) VALUES(?,?,?,?,?)",
                       (name, f"The programming {base} had when styles were introduced.", json.dumps(cfg), now, now))
            db.x("UPDATE channels SET style_id=? WHERE slug=?", (int(cur.lastrowid), slug))
            db.x("DELETE FROM settings WHERE key=?", (key,))     # now part of the style: no overrides


INTERSTITIALS = ("ident", "bumper", "interstitial", "promo")

ASSETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_assets (         -- which channels an ident, bumper or promo may air on
    channel TEXT NOT NULL,
    item_id INTEGER NOT NULL,
    role    TEXT NOT NULL DEFAULT 'ident',          -- the asset's category when it was attached
    PRIMARY KEY (channel, item_id)
);
CREATE INDEX IF NOT EXISTS channel_assets_item ON channel_assets(item_id);
"""


def _m7_assets(db: Database) -> None:
    """Idents, bumpers and promos attach to channels explicitly. What the old per-item channel list allowed (empty = every
    channel) is turned into attachments, so every channel keeps exactly the interstitials it had. The old column is kept
    but no longer read for them."""
    db.script(ASSETS_SCHEMA)
    marks = ",".join("?" * len(INTERSTITIALS))
    slugs = [r["slug"] for r in db.q("SELECT slug FROM channels")]
    for it in db.q(f"SELECT id, category, channels FROM items WHERE category IN ({marks}) AND source<>'system'", INTERSTITIALS):
        wanted = [c for c in (it["channels"] or "").split(",") if c] or slugs
        for slug in wanted:
            if slug in slugs:
                db.x("INSERT INTO channel_assets(channel, item_id, role) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                     (slug, it["id"], it["category"]))


AI_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_jobs (                -- an AI-assisted curation run
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    kind             TEXT NOT NULL DEFAULT 'curate',
    prompt           TEXT NOT NULL,
    params           TEXT NOT NULL DEFAULT '{}',    -- JSON: the controls the administrator set
    plan             TEXT NOT NULL DEFAULT '{}',    -- JSON: what the model said it would do
    status           TEXT NOT NULL DEFAULT 'queued', -- queued | running | completed | cancelled | failed | interrupted
    target           INTEGER NOT NULL DEFAULT 50,
    found            INTEGER NOT NULL DEFAULT 0,    -- candidates that are worth reviewing so far
    batches          INTEGER NOT NULL DEFAULT 0,
    library_id       INTEGER,                       -- where approved tracks are imported by default
    usage            TEXT NOT NULL DEFAULT '{}',    -- JSON: provider requests and tokens
    note             TEXT NOT NULL DEFAULT '',
    error            TEXT NOT NULL DEFAULT '',
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ai_candidates (          -- a proposed track: names from the model, video from YouTube
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL,
    batch        INTEGER NOT NULL DEFAULT 0,
    artist       TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL DEFAULT '',
    year         INTEGER,
    genre        TEXT NOT NULL DEFAULT '',
    video_id     TEXT,                              -- only ever taken from a YouTube result
    url          TEXT NOT NULL DEFAULT '',
    duration     REAL NOT NULL DEFAULT 0,
    thumbnail    TEXT NOT NULL DEFAULT '',
    found_title  TEXT NOT NULL DEFAULT '',          -- the YouTube video's own title
    channel      TEXT NOT NULL DEFAULT '',
    confidence   REAL NOT NULL DEFAULT 0,
    warnings     TEXT NOT NULL DEFAULT '[]',
    alternatives TEXT NOT NULL DEFAULT '[]',        -- other YouTube results the administrator can switch to
    status       TEXT NOT NULL DEFAULT 'proposed',  -- proposed | approved | rejected | imported | duplicate
    item_id      INTEGER,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ai_candidates_job ON ai_candidates(job_id, status);
"""


def _m8_ai(db: Database) -> None:
    db.script(AI_SCHEMA)


JELLYFIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS jellyfin_meta (          -- what the guide shows about an item that came from Jellyfin
    item_id  INTEGER PRIMARY KEY,
    jf_id    TEXT NOT NULL,                         -- the Jellyfin item id (also items.location)
    kind     TEXT NOT NULL DEFAULT '',              -- Movie | Episode | Video
    series   TEXT NOT NULL DEFAULT '',
    season   INTEGER,
    episode  INTEGER,
    overview TEXT NOT NULL DEFAULT '',
    genres   TEXT NOT NULL DEFAULT '[]',            -- JSON list
    tags     TEXT NOT NULL DEFAULT '[]'             -- JSON list
);
"""


def _m9_jellyfin(db: Database) -> None:
    """Channels get a kind (music or jellyfin) and a source (for a Jellyfin channel: which tags it plays)."""
    db.script(JELLYFIN_SCHEMA)
    cols = db.columns("channels")
    if "kind" not in cols:
        db.x("ALTER TABLE channels ADD COLUMN kind TEXT NOT NULL DEFAULT 'music'")
    if "source" not in cols:
        db.x("ALTER TABLE channels ADD COLUMN source TEXT NOT NULL DEFAULT '{}'")


MIGRATIONS = [(1, _m1_item_channels), (2, _m2_audience), (3, _m3_stills), (4, _m4_channels), (5, _m5_libraries),
              (6, _m6_styles), (7, _m7_assets), (8, _m8_ai), (9, _m9_jellyfin)]
SCHEMA_VERSION = MIGRATIONS[-1][0]

try:                                    # a UNIQUE / constraint violation, from whichever backend is in use
    from psycopg.errors import IntegrityError as _PgIntegrity
    IntegrityError: tuple[type[Exception], ...] = (sqlite3.IntegrityError, _PgIntegrity)
except ImportError:                     # pragma: no cover - psycopg is only needed for PostgreSQL
    IntegrityError = (sqlite3.IntegrityError,)

# Tables whose primary key is an `id` the application reads back after INSERT (cursor.lastrowid).
ID_TABLES = {"items", "libraries", "styles", "ai_jobs", "ai_candidates", "users", "polls", "poll_choices", "poll_votes", "messages", "blocks", "requests"}


class Database:
    """What the rest of the application sees. SQL is written once, in SQLite's dialect, with `?` placeholders;
    the PostgreSQL backend translates it. Everything runs on the event-loop thread, on one connection."""

    pg = False
    library_version = 0

    # -- backend primitives (implemented below) -----------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[Any]:
        raise NotImplementedError

    def one(self, sql: str, args: Iterable[Any] = ()) -> Any | None:
        raise NotImplementedError

    def x(self, sql: str, args: Iterable[Any] = ()) -> Any:
        raise NotImplementedError

    def tx(self):
        raise NotImplementedError

    def script(self, sql: str) -> None:
        raise NotImplementedError

    def columns(self, table: str) -> set[str]:
        raise NotImplementedError

    def tables(self, prefix: str) -> list[str]:
        """`prefix` itself and every `prefix_*` table (each channel has its own timeline)."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    # -- shared -------------------------------------------------------------
    def _migrate(self) -> None:
        have = int(self.meta_get("schema_version", "0") or 0)
        if 0 < have < SCHEMA_VERSION:
            self._backup(have)
        for version, fn in MIGRATIONS:
            if version > have:
                # Migrations are idempotent (IF NOT EXISTS / column checks); the version is recorded last,
                # so a crash part-way simply re-runs that step on the next start.
                fn(self)
                self.meta_set("schema_version", str(version))

    def _backup(self, from_version: int) -> None:
        """A safety copy before an existing database is upgraded (SQLite only; PostgreSQL has its own tooling)."""

    def schema_version(self) -> int:
        return int(self.meta_get("schema_version", "0") or 0)

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self.x("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    # -- items --------------------------------------------------------------
    ITEM_FIELDS = ("source", "video_id", "location", "title", "artist", "duration", "thumbnail", "year", "genre",
                   "category", "weight", "enabled", "status", "status_detail", "last_checked", "fail_count",
                   "added_via", "channels")

    def item(self, item_id: int) -> dict | None:
        r = self.one("SELECT * FROM items WHERE id=?", (item_id,))
        return dict(r) if r else None

    def item_by_video(self, video_id: str) -> dict | None:
        r = self.one("SELECT * FROM items WHERE video_id=?", (video_id,))
        return dict(r) if r else None

    def insert_item(self, **f: Any) -> int:
        """Add an item. A music video also joins `libraries` (ids; default: the default library), because a channel
        only plays from the libraries it is assigned. Pass libraries=[] to leave it in none."""
        libs = f.pop("libraries", None)
        f = {k: v for k, v in f.items() if k in self.ITEM_FIELDS}
        f["added_at"] = time.time()
        cols = ",".join(f)
        cur = self.x(f"INSERT INTO items({cols}) VALUES({','.join('?' * len(f))})", f.values())
        item_id = int(cur.lastrowid)
        if f.get("category", "music_video") == "music_video" and f.get("source") != "system":
            self.link_item(item_id, libs)
        elif f.get("category") in INTERSTITIALS and f.get("source") != "system":
            self.sync_assets(item_id)
        self.library_version += 1
        return item_id

    def default_library_id(self) -> int | None:
        v = self.meta_get("default_library")
        if v and self.one("SELECT 1 FROM libraries WHERE id=?", (int(v),)):
            return int(v)
        r = self.one("SELECT id FROM libraries ORDER BY id LIMIT 1")
        return int(r["id"]) if r else None

    def link_item(self, item_id: int, libraries: Iterable[int] | None = None) -> None:
        """Put an item in libraries (None: the default one). Already being there is fine."""
        ids = [self.default_library_id()] if libraries is None else list(libraries)
        now = time.time()
        for lid in ids:
            if lid is not None:
                self.x("INSERT INTO library_items(library_id, item_id, added_at) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                       (lid, item_id, now))
        self.library_version += 1

    # -- channel assets -------------------------------------------------------
    def sync_assets(self, item_id: int) -> None:
        """Attach an interstitial to the channels its channel list names (empty: every channel), or detach a
        non-interstitial. Used where items are created or edited with the old list."""
        row = self.one("SELECT category, channels, source FROM items WHERE id=?", (item_id,))
        self.x("DELETE FROM channel_assets WHERE item_id=?", (item_id,))
        if row and row["category"] in INTERSTITIALS and row["source"] != "system":
            every = [r["slug"] for r in self.q("SELECT slug FROM channels WHERE kind<>'jellyfin'")]   # none on Jellyfin channels
            named = [c for c in (row["channels"] or "").split(",") if c]
            for slug in [c for c in (named or every) if c in every]:
                self.x("INSERT INTO channel_assets(channel, item_id, role) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                       (slug, item_id, row["category"]))
        self.library_version += 1

    def asset_channels(self, item_id: int) -> list[str]:
        return [r["channel"] for r in self.q("SELECT channel FROM channel_assets WHERE item_id=? ORDER BY channel", (item_id,))]

    def set_asset_channels(self, item_id: int, slugs: Iterable[str]) -> list[str]:
        """Attach an interstitial to exactly these channels. The item's channel list is kept in step with it."""
        row = self.one("SELECT category FROM items WHERE id=?", (item_id,))
        keep = sorted(set(slugs))
        self.x("DELETE FROM channel_assets WHERE item_id=?", (item_id,))
        for slug in keep:
            self.x("INSERT INTO channel_assets(channel, item_id, role) VALUES(?,?,?)", (slug, item_id, row["category"] if row else "ident"))
        self.x("UPDATE items SET channels=? WHERE id=?", (",".join(keep), item_id))
        self.library_version += 1
        return keep

    def update_item(self, item_id: int, **f: Any) -> None:
        allowed = set(self.ITEM_FIELDS) | {"play_count", "last_played"}
        f = {k: v for k, v in f.items() if k in allowed}
        if not f:
            return
        sets = ",".join(f"{k}=?" for k in f)
        self.x(f"UPDATE items SET {sets} WHERE id=?", (*f.values(), item_id))
        if f.get("category") == "music_video" and not self.one("SELECT 1 FROM library_items WHERE item_id=?", (item_id,)):
            self.link_item(item_id)        # an ident re-filed as a music video must not become unschedulable
        if "channels" in f or "category" in f:
            self.sync_assets(item_id)
        self.library_version += 1

    def delete_item(self, item_id: int) -> None:
        self.x("DELETE FROM items WHERE id=?", (item_id,))
        self.x("DELETE FROM stills WHERE item_id=?", (item_id,))
        self.x("DELETE FROM library_items WHERE item_id=?", (item_id,))
        self.x("DELETE FROM channel_assets WHERE item_id=?", (item_id,))
        self.library_version += 1


class _Tx:
    """BEGIN ... COMMIT (or ROLLBACK on an exception). SQLite takes the write lock up front."""

    def __init__(self, db: Database, begin: str) -> None:
        self.db, self.begin = db, begin

    def __enter__(self):
        self.db.x(self.begin)
        return self.db

    def __exit__(self, et, ev, tb):
        self.db.x("ROLLBACK" if et else "COMMIT")
        return False


class SqliteDB(Database):
    """SQLite persistence. One connection, used only from the event-loop thread."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.script(SCHEMA)
        self.library_version = 0   # bumped on any item change; lets the scheduler cache candidates
        self._migrate()

    def _backup(self, from_version: int) -> None:
        if self.path == ":memory:":
            return
        dest = Path(f"{self.path}.pre-v{SCHEMA_VERSION}")
        if dest.exists():
            return
        try:
            out = sqlite3.connect(str(dest))
            try:
                self.conn.backup(out)       # a consistent copy, even in WAL mode
            finally:
                out.close()
        except (sqlite3.Error, OSError) as e:  # noqa: BLE001 - a failed backup must not stop the upgrade
            import logging
            logging.getLogger("db").warning("could not back up the database before upgrading: %s", e)

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(args)).fetchone()

    def x(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(args))

    def tx(self):
        return _Tx(self, "BEGIN IMMEDIATE")

    def script(self, sql: str) -> None:
        self.conn.executescript(sql)

    def columns(self, table: str) -> set[str]:
        return {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def tables(self, prefix: str) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND (name=? OR name LIKE ? ESCAPE '\\')",
            (prefix, prefix + "\\_%"))]

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        self.conn.close()


DB = SqliteDB          # the original name; tests and tools open SQLite files with it


# ------------------------------------------------------------------ PostgreSQL
class Row(dict):
    """A result row: `row["name"]`, `row[0]` and `dict(row)`, like sqlite3.Row."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


_WORD = re.compile(r"\bREAL\b")
_NOCASE = re.compile(r"([A-Za-z_][\w.]*)\s+COLLATE\s+NOCASE", re.I)
_LIKE = re.compile(r"\bLIKE\b")
_INSERT = re.compile(r"^\s*INSERT\s+INTO\s+([A-Za-z_]\w*)", re.I)


def translate(sql: str) -> str:
    """SQLite-dialect SQL to PostgreSQL: `?` placeholders, case-insensitive LIKE and NOCASE ordering,
    SQLite column types and AUTOINCREMENT."""
    out, i, n, quote = [], 0, len(sql), False
    while i < n:
        ch = sql[i]
        if ch == "'":
            quote = not quote
            out.append(ch)
        elif quote:
            out.append("%%" if ch == "%" else ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    text = "".join(out)
    if "AUTOINCREMENT" in text:
        text = text.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    text = _WORD.sub("DOUBLE PRECISION", text)
    text = text.replace("UNIQUE COLLATE NOCASE", "")          # users.username: a lower(username) index instead
    text = _NOCASE.sub(r"lower(\1)", text)
    text = _LIKE.sub("ILIKE", text)
    return text


class _PgResult:
    """What `x()` returns: lastrowid and rowcount like sqlite3.Cursor, plus fetch."""

    def __init__(self, cur, lastrowid: int | None = None) -> None:
        self.cur = cur
        self.rowcount = cur.rowcount
        self.lastrowid = lastrowid

    def fetchone(self):
        return self.cur.fetchone()

    def fetchall(self):
        return self.cur.fetchall()


class PgDB(Database):
    """PostgreSQL persistence (optional; selected with DATABASE_URL or DB_HOST). Same single-connection,
    event-loop-thread model as SQLite. For a single application instance: the connection is re-opened
    after a restart of the server, but nothing coordinates several instances."""

    pg = True

    def __init__(self, dsn: str, schema: str = "") -> None:
        import psycopg
        self._psycopg = psycopg
        self.dsn, self.schema = dsn, schema
        self.in_tx = False
        self.conn = self._connect()
        self.library_version = 0
        self.script(SCHEMA)
        self._migrate()

    def _connect(self):
        psycopg = self._psycopg
        from psycopg.rows import class_row
        conn = psycopg.connect(self.dsn, autocommit=True, row_factory=class_row(Row), connect_timeout=10,
                               application_name="kerrang-tv", keepalives=1, keepalives_idle=30,
                               keepalives_interval=10, keepalives_count=3)
        if self.schema:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", self.schema):
                raise ValueError("DB_SCHEMA must be a plain identifier")
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute(f'SET search_path TO "{self.schema}"')
        from psycopg.adapt import Loader

        class Num(Loader):                      # SUM() and friends come back as numeric: give plain numbers
            def load(self, data):
                t = bytes(data).decode()
                f = float(t)
                return int(f) if f.is_integer() and "." not in t else f
        conn.adapters.register_loader("numeric", Num)
        return conn

    @staticmethod
    def _args(args: Iterable[Any]) -> tuple:
        return tuple(int(a) if isinstance(a, bool) else a for a in args)

    def _run(self, sql: str, args: Iterable[Any]):
        text = translate(sql)
        returning = False
        m = _INSERT.match(text)
        if m and (m.group(1) in ID_TABLES or m.group(1).startswith("timeline")) and "RETURNING" not in text.upper():
            text += " RETURNING id"
            returning = True
        vals = self._args(args)
        try:
            cur = self.conn.execute(text, vals)
        except (self._psycopg.OperationalError, self._psycopg.InterfaceError):
            if self.in_tx:
                raise
            self.conn = self._connect()           # the server went away between statements: reconnect once
            cur = self.conn.execute(text, vals)
        rid = None
        if returning:
            row = cur.fetchone()
            rid = int(row["id"]) if row else None
        return cur, rid

    def q(self, sql: str, args: Iterable[Any] = ()) -> list[Row]:
        cur, _ = self._run(sql, args)
        return cur.fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> Row | None:
        cur, _ = self._run(sql, args)
        return cur.fetchone()

    def x(self, sql: str, args: Iterable[Any] = ()) -> _PgResult:
        word = sql.lstrip()[:8].upper()
        if word.startswith("BEGIN"):
            self.in_tx = True
        elif word.startswith(("COMMIT", "ROLLBACK")):
            self.in_tx = False
        cur, rid = self._run(sql, args)
        return _PgResult(cur, rid)

    def tx(self):
        return _Tx(self, "BEGIN")

    def script(self, sql: str) -> None:
        stripped = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
        for stmt in (p.strip() for p in stripped.split(";")):
            if stmt:
                self.x(stmt)
        if "users" in sql and "username" in sql:
            self.x("CREATE UNIQUE INDEX IF NOT EXISTS users_username_ci ON users(lower(username))")

    def columns(self, table: str) -> set[str]:
        return {r["column_name"] for r in self.q(
            "SELECT column_name FROM information_schema.columns WHERE table_name=? AND table_schema=current_schema()", (table,))}

    def tables(self, prefix: str) -> list[str]:
        return [r["table_name"] for r in self.q(
            "SELECT table_name FROM information_schema.tables WHERE table_schema=current_schema() "
            "AND (table_name=? OR table_name LIKE ?)", (prefix, prefix + "\\_%"))]

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass


def open_db(cfg) -> Database:
    """The configured database: PostgreSQL when DATABASE_URL / DB_HOST is set, otherwise the SQLite file."""
    dsn = cfg.postgres_dsn()
    if dsn:
        return PgDB(dsn, cfg.db_schema)
    return SqliteDB(cfg.db_path)
