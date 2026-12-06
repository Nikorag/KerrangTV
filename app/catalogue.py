"""Music libraries: named groups of tracks that channels are assigned to.

A track is one `items` row; a library only lists which tracks it holds (`library_items`), so the same track can sit in
any number of libraries and is never copied. A channel schedules music videos only from the libraries assigned to it
(`channel_libraries`); the scheduler enforces that. Deleting a library or a channel never deletes a track.
"""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import Counter
from typing import Any

from .db import Database

log = logging.getLogger("kerrang.catalogue")

SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
_BRACKETS = re.compile(r"[\(\[\{][^)\]}]*[\)\]\}]")
_NOISE = re.compile(r"[^a-z0-9]+")
EXPORT_KEYS = ("source", "video_id", "location", "title", "artist", "duration", "year", "genre", "weight", "enabled",
               "status")


class CatalogueError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def slugify(name: str) -> str:
    s = unicodedata.normalize("NFKD", name.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:40]


def norm_text(s: str) -> str:
    """Artist/title reduced for comparison: no accents, no (Official Video)/[HD] tags, no punctuation."""
    s = unicodedata.normalize("NFKD", (s or "").lower()).encode("ascii", "ignore").decode()
    return _NOISE.sub(" ", _BRACKETS.sub(" ", s)).strip()


def track_key(artist: str, title: str) -> str:
    a, t = norm_text(artist), norm_text(title)
    if a and t.startswith(a + " "):         # "Artist - Title" kept whole in the title field
        t = t[len(a) + 1:]
    return f"{a}|{t}" if (a or t) else ""


def resolve_library(db: Database, ref: Any) -> int | None:
    """A library id or slug to its id (None if there is no such library)."""
    if ref in (None, ""):
        return None
    if isinstance(ref, int) or (isinstance(ref, str) and ref.strip().isdigit()):
        r = db.one("SELECT id FROM libraries WHERE id=?", (int(ref),))
    else:
        r = db.one("SELECT id FROM libraries WHERE slug=?", (str(ref).strip().lower(),))
    return int(r["id"]) if r else None


def _ids(values: Any) -> list[int]:
    try:
        out = sorted({int(v) for v in values or []})
    except (TypeError, ValueError) as e:
        raise CatalogueError("track ids must be whole numbers") from e
    return out


class Catalogue:
    def __init__(self, db: Database, lib, channels: dict) -> None:
        self.db, self.lib = db, lib
        self.channels = channels        # the running channels (app["channels"]): rebuilt when a library changes under them

    # -- helpers ------------------------------------------------------------
    def _id(self, ref: Any) -> int:
        lid = resolve_library(self.db, ref)
        if lid is None:
            raise CatalogueError(f"no such library: {ref}", 404)
        return lid

    def _touch(self, lid: int) -> None:
        self.db.x("UPDATE libraries SET updated_at=? WHERE id=?", (time.time(), lid))

    def channels_of(self, lid: int) -> list[str]:
        return [r["channel"] for r in self.db.q("SELECT channel FROM channel_libraries WHERE library_id=? ORDER BY channel",
                                                (lid,))]

    def _refresh(self, slugs: list[str], rebuild: bool) -> None:
        """Pools are rebuilt on the next pick; when tracks were taken away, what each affected channel already planned
        is re-planned too."""
        self.db.library_version += 1
        if rebuild:
            for s in dict.fromkeys(slugs):
                ch = self.channels.get(s)
                if ch is not None:
                    ch.sched.rebuild()

    def _unique_slug(self, wanted: str) -> str:
        base = wanted or "library"
        slug, n = base, 2
        while self.db.one("SELECT 1 FROM libraries WHERE slug=?", (slug,)):
            suffix = f"-{n}"
            slug, n = base[: 40 - len(suffix)] + suffix, n + 1
        return slug

    def _row(self, r) -> dict[str, Any]:
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta") or "{}")
        except ValueError:
            d["meta"] = {}
        return d

    def default_id(self) -> int | None:
        return self.db.default_library_id()

    # -- libraries ----------------------------------------------------------
    def describe(self, r) -> dict[str, Any]:
        d = self._row(r)
        lid = d["id"]
        c = self.db.one(
            "SELECT COUNT(*) tracks, COALESCE(SUM(CASE WHEN i.enabled=1 AND i.status IN ('ok','unchecked') "
            "AND i.duration>0 THEN 1 ELSE 0 END),0) playable, COALESCE(SUM(i.duration),0) seconds "
            "FROM library_items li JOIN items i ON i.id=li.item_id WHERE li.library_id=?", (lid,))
        assert c is not None            # an aggregate always returns a row
        d.update(tracks=int(c["tracks"]), playable=int(c["playable"]), seconds=float(c["seconds"]),
                 channels=self.channels_of(lid), default=lid == self.default_id())
        return d

    def libraries(self) -> list[dict[str, Any]]:
        return [self.describe(r) for r in self.db.q("SELECT * FROM libraries ORDER BY name COLLATE NOCASE, id")]

    def get(self, ref: Any) -> dict[str, Any]:
        return self.describe(self.db.one("SELECT * FROM libraries WHERE id=?", (self._id(ref),)))

    def create(self, name: str, description: str = "", slug: str = "", genre: str = "", era: str = "",
               artwork_url: str = "") -> dict[str, Any]:
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise CatalogueError("give the library a name (up to 80 characters)")
        if slug:
            slug = slug.strip().lower()
            if not SLUG.fullmatch(slug):
                raise CatalogueError("slug: 1 to 40 characters, lowercase letters, digits, dash and underscore")
            if self.db.one("SELECT 1 FROM libraries WHERE slug=?", (slug,)):
                raise CatalogueError(f"a library with the slug {slug!r} already exists", 409)
        else:
            slug = self._unique_slug(slugify(name))
        now = time.time()
        cur = self.db.x("INSERT INTO libraries(slug, name, description, artwork_url, genre, era, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        (slug, name, description.strip()[:500], artwork_url.strip()[:500], genre.strip().lower()[:60],
                         era.strip()[:40], now, now))
        log.info("library created", extra={"library": slug})
        return self.get(int(cur.lastrowid))

    def update(self, ref: Any, fields: dict[str, Any]) -> dict[str, Any]:
        lid = self._id(ref)
        sets: dict[str, Any] = {}
        for k, limit in (("name", 80), ("description", 500), ("artwork_url", 500), ("genre", 60), ("era", 40)):
            if k in fields:
                v = str(fields[k] or "").strip()[:limit]
                if k == "name" and not v:
                    raise CatalogueError("a library needs a name")
                sets[k] = v.lower() if k == "genre" else v
        if "slug" in fields:
            slug = str(fields["slug"] or "").strip().lower()
            if not SLUG.fullmatch(slug):
                raise CatalogueError("slug: 1 to 40 characters, lowercase letters, digits, dash and underscore")
            clash = self.db.one("SELECT id FROM libraries WHERE slug=?", (slug,))
            if clash and int(clash["id"]) != lid:
                raise CatalogueError(f"a library with the slug {slug!r} already exists", 409)
            sets["slug"] = slug
        if sets:
            sets["updated_at"] = time.time()
            self.db.x(f"UPDATE libraries SET {','.join(f'{k}=?' for k in sets)} WHERE id=?", (*sets.values(), lid))
        if fields.get("default"):
            self.db.meta_set("default_library", str(lid))
        return self.get(lid)

    def duplicate(self, ref: Any, name: str = "") -> dict[str, Any]:
        """A new library holding the same tracks. The tracks are shared, not copied."""
        src = self.get(ref)
        new = self.create(name or f"{src['name']} (copy)", description=src["description"], genre=src["genre"],
                          era=src["era"], artwork_url=src["artwork_url"])
        self.db.x("INSERT INTO library_items(library_id, item_id, added_at) "
                  "SELECT ?, item_id, ? FROM library_items WHERE library_id=?", (new["id"], time.time(), src["id"]))
        self.db.library_version += 1
        return self.get(new["id"])

    def delete(self, ref: Any, force: bool = False) -> None:
        """Remove a library. Tracks stay in the catalogue (and in any other library). A library that channels use is
        refused unless forced, because those channels would lose their music."""
        lid = self._id(ref)
        used = self.channels_of(lid)
        if used and not force:
            raise CatalogueError(f"channels use this library: {', '.join(used)}. Unassign it first, or retry with force", 409)
        with self.db.tx():
            self.db.x("DELETE FROM library_items WHERE library_id=?", (lid,))
            self.db.x("DELETE FROM channel_libraries WHERE library_id=?", (lid,))
            self.db.x("DELETE FROM libraries WHERE id=?", (lid,))
        if self.db.meta_get("default_library") == str(lid):
            nxt = self.db.one("SELECT id FROM libraries ORDER BY id LIMIT 1")
            self.db.meta_set("default_library", str(nxt["id"]) if nxt else "")
        self._refresh(used, rebuild=True)
        log.info("library deleted", extra={"library_id": lid})

    # -- tracks -------------------------------------------------------------
    def tracks(self, ref: Any, **filters: Any) -> dict[str, Any]:
        return self.lib.list_items(library=self._id(ref), category="music_video", **filters)

    def _existing(self, ids: list[int]) -> list[int]:
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        return [r["id"] for r in self.db.q(f"SELECT id FROM items WHERE category='music_video' AND id IN ({marks})", ids)]

    def add_tracks(self, ref: Any, ids: Any) -> int:
        """Put existing tracks in a library (a track already there is left alone). Returns how many were new."""
        lid = self._id(ref)
        found = self._existing(_ids(ids))
        have = {r["item_id"] for r in self.db.q("SELECT item_id FROM library_items WHERE library_id=?", (lid,))}
        new = [i for i in found if i not in have]
        now = time.time()
        with self.db.tx():
            for i in new:
                self.db.x("INSERT INTO library_items(library_id, item_id, added_at) VALUES(?,?,?)", (lid, i, now))
            self._touch(lid)
        self._refresh([], rebuild=False)
        return len(new)

    def remove_tracks(self, ref: Any, ids: Any) -> int:
        lid = self._id(ref)
        ids = _ids(ids)
        n = 0
        with self.db.tx():
            for i in ids:
                n += int(self.db.x("DELETE FROM library_items WHERE library_id=? AND item_id=?", (lid, i)).rowcount or 0)
            self._touch(lid)
        self._refresh(self.channels_of(lid), rebuild=n > 0)
        return n

    def copy_tracks(self, src: Any, dst: Any, ids: Any) -> int:
        """Share tracks from one library into another (they stay in the first)."""
        s = self._id(src)
        ids = _ids(ids)
        marks = ",".join("?" * len(ids)) or "NULL"
        present = [r["item_id"] for r in self.db.q(
            f"SELECT item_id FROM library_items WHERE library_id=? AND item_id IN ({marks})", (s, *ids))]
        return self.add_tracks(dst, present)

    def move_tracks(self, src: Any, dst: Any, ids: Any) -> int:
        s, d = self._id(src), self._id(dst)
        if s == d:
            raise CatalogueError("pick two different libraries")
        n = self.copy_tracks(s, d, ids)
        self.remove_tracks(s, ids)
        return n

    # -- statistics ---------------------------------------------------------
    def stats(self, ref: Any) -> dict[str, Any]:
        lid = self._id(ref)
        rows = [dict(r) for r in self.db.q(
            "SELECT i.id, i.artist, i.genre, i.year, i.duration, i.enabled, i.status FROM library_items li "
            "JOIN items i ON i.id=li.item_id WHERE li.library_id=?", (lid,))]
        playable = [r for r in rows if r["enabled"] and r["status"] in ("ok", "unchecked") and r["duration"] > 0]
        artists = Counter(norm_text(r["artist"]) or "(unknown)" for r in rows)
        decades = Counter(f"{int(r['year']) // 10 * 10}s" if r["year"] else "unknown" for r in rows)
        genres = Counter(r["genre"] or "(none)" for r in rows)
        return {
            "tracks": len(rows), "playable": len(playable), "disabled": sum(1 for r in rows if not r["enabled"]),
            "unavailable": sum(1 for r in rows if r["status"] not in ("ok", "unchecked")),
            "unchecked": sum(1 for r in rows if r["status"] == "unchecked"),
            "artists": len(artists), "hours": round(sum(r["duration"] for r in rows) / 3600, 2),
            "top_artists": artists.most_common(10), "genres": genres.most_common(), "decades": sorted(decades.items()),
            "channels": self.channels_of(lid),
        }

    # -- duplicate detection -------------------------------------------------
    def duplicates(self, ref: Any = None) -> list[list[dict[str, Any]]]:
        """Groups of tracks that look like the same song (same artist and title once tags and punctuation are
        ignored) though they are different videos. Scoped to one library, or the whole catalogue."""
        if ref in (None, ""):
            rows = self.db.q("SELECT id, artist, title, video_id, duration, status FROM items "
                             "WHERE category='music_video' AND source<>'system'")
        else:
            rows = self.db.q("SELECT i.id, i.artist, i.title, i.video_id, i.duration, i.status FROM library_items li "
                             "JOIN items i ON i.id=li.item_id WHERE li.library_id=?", (self._id(ref),))
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            k = track_key(r["artist"], r["title"])
            if k:
                groups.setdefault(k, []).append(dict(r))
        return [g for g in groups.values() if len(g) > 1]

    def similar(self, artist: str, title: str) -> list[dict[str, Any]]:
        """Existing tracks that look like (artist, title): used to warn before adding another version."""
        key = track_key(artist, title)
        if not key:
            return []
        a = norm_text(artist).split(" ")[:1] or [""]
        rows = self.db.q("SELECT id, artist, title, video_id FROM items WHERE category='music_video' AND source<>'system' "
                         "AND (artist LIKE ? OR title LIKE ?)", (f"%{a[0]}%", f"%{a[0]}%"))
        return [dict(r) for r in rows if track_key(r["artist"], r["title"]) == key]

    # -- export and import ---------------------------------------------------
    def export(self, ref: Any) -> dict[str, Any]:
        lib = self.get(ref)
        rows = self.db.q("SELECT i.* FROM library_items li JOIN items i ON i.id=li.item_id WHERE li.library_id=? "
                         "ORDER BY i.artist, i.title", (lib["id"],))
        return {"version": 1, "exported_at": time.time(),
                "library": {k: lib[k] for k in ("name", "slug", "description", "genre", "era", "artwork_url")},
                "tracks": [{k: r[k] for k in EXPORT_KEYS} for r in rows]}

    def import_(self, data: dict[str, Any], name: str = "", into: Any = None) -> dict[str, Any]:
        """Load an export into a new library (or `into` an existing one). Tracks already in the catalogue are linked,
        not duplicated. Returns counts and per-row errors."""
        tracks = data.get("tracks")
        if not isinstance(tracks, list):
            raise CatalogueError("not a library export: no 'tracks' list")
        meta: dict[str, Any] = data["library"] if isinstance(data.get("library"), dict) else {}
        if into not in (None, ""):
            lid = self._id(into)
        else:
            lid = self.create(name or str(meta.get("name") or "Imported library"), description=str(meta.get("description") or ""),
                              genre=str(meta.get("genre") or ""), era=str(meta.get("era") or ""),
                              artwork_url=str(meta.get("artwork_url") or ""))["id"]
        added = linked = 0
        errors: list[str] = []
        for i, rec in enumerate(tracks):
            if not isinstance(rec, dict):
                errors.append(f"track {i + 1}: not an object")
                continue
            try:
                _, res = self.lib.add_record({**{k: v for k, v in rec.items() if k in EXPORT_KEYS}, "category": "music_video"},
                                             via="library-import", library=lid)
            except ValueError as e:
                errors.append(f"track {i + 1}: {e}"[:300])
                continue
            added, linked = added + (res == "added"), linked + (res != "added")
        self._touch(lid)
        self._refresh([], rebuild=False)
        return {"library": self.get(lid), "added": added, "linked": linked, "errors": errors}

    # -- channel assignment ---------------------------------------------------
    def channel_libraries(self, slug: str) -> list[dict[str, Any]]:
        return [self.describe(r) for r in self.db.q(
            "SELECT l.* FROM libraries l JOIN channel_libraries cl ON cl.library_id=l.id WHERE cl.channel=? "
            "ORDER BY l.name COLLATE NOCASE", (slug,))]

    def assign(self, slug: str, refs: Any) -> list[dict[str, Any]]:
        """Replace the libraries a channel schedules from. An empty list leaves the channel on its holding slate."""
        if not self.db.one("SELECT 1 FROM channels WHERE slug=?", (slug,)):
            raise CatalogueError(f"no such channel: {slug}", 404)
        if not isinstance(refs, list):
            raise CatalogueError("libraries must be a list")
        ids = list(dict.fromkeys(self._id(r) for r in refs))
        with self.db.tx():
            self.db.x("DELETE FROM channel_libraries WHERE channel=?", (slug,))
            for lid in ids:
                self.db.x("INSERT INTO channel_libraries(channel, library_id) VALUES(?,?)", (slug, lid))
        self._refresh([slug], rebuild=True)
        return self.channel_libraries(slug)
