"""SQLite persistence. One connection, used only from the event-loop thread."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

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


class DB:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self._migrate()
        self.library_version = 0   # bumped on any item change; lets the scheduler cache candidates

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)")}
        if "channels" not in cols:
            # A single-channel (Kerrang-only) database: its idents and promos are
            # Kerrang's and must not turn up on the other channels.
            self.conn.execute("ALTER TABLE items ADD COLUMN channels TEXT NOT NULL DEFAULT ''")
            self.conn.execute("UPDATE items SET channels='kerrang' WHERE category IN ('ident','bumper','interstitial','promo')")

    # -- primitives ---------------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(args)).fetchone()

    def x(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, tuple(args))

    def tx(self):
        return _Tx(self.conn)

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        self.conn.close()

    # -- meta ---------------------------------------------------------------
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
        f = {k: v for k, v in f.items() if k in self.ITEM_FIELDS}
        f["added_at"] = time.time()
        cols = ",".join(f)
        cur = self.x(f"INSERT INTO items({cols}) VALUES({','.join('?' * len(f))})", f.values())
        self.library_version += 1
        return int(cur.lastrowid)

    def update_item(self, item_id: int, **f: Any) -> None:
        allowed = set(self.ITEM_FIELDS) | {"play_count", "last_played"}
        f = {k: v for k, v in f.items() if k in allowed}
        if not f:
            return
        sets = ",".join(f"{k}=?" for k in f)
        self.x(f"UPDATE items SET {sets} WHERE id=?", (*f.values(), item_id))
        self.library_version += 1

    def delete_item(self, item_id: int) -> None:
        self.x("DELETE FROM items WHERE id=?", (item_id,))
        self.library_version += 1


class _Tx:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, et, ev, tb):
        self.conn.execute("ROLLBACK" if et else "COMMIT")
        return False
