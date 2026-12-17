"""Channel assets: idents, bumpers and promos, and which channels they may air on.

An asset is one `items` row (a file or video added once) that can be attached to any number of channels. A channel
airs only the interstitials attached to it. Detaching never deletes the asset, and deleting a channel never does.
"""
from __future__ import annotations

from typing import Any

from .catalogue import CatalogueError
from .db import INTERSTITIALS, Database


def _ids(values: Any) -> list[int]:
    try:
        return sorted({int(v) for v in values or []})
    except (TypeError, ValueError) as e:
        raise CatalogueError("asset ids must be whole numbers") from e


class Assets:
    def __init__(self, db: Database, channels: dict) -> None:
        self.db, self.channels = db, channels

    # -- helpers ------------------------------------------------------------
    def _channel(self, slug: str) -> str:
        if not self.db.one("SELECT 1 FROM channels WHERE slug=?", (slug,)):
            raise CatalogueError(f"no such channel: {slug}", 404)
        return slug

    def _no_jellyfin(self, slugs: list[str]) -> None:
        """A Jellyfin channel airs programmes only: no idents, bumpers or promos."""
        for s in slugs:
            if self.db.one("SELECT 1 FROM channels WHERE slug=? AND kind='jellyfin'", (s,)):
                raise CatalogueError(f"{s} is a Jellyfin channel: it airs no idents, bumpers or promos")

    def _assets(self, ids: list[int]) -> list[int]:
        """Only real interstitials count; anything else in the list is ignored."""
        if not ids:
            return []
        marks, cats = ",".join("?" * len(ids)), ",".join("?" * len(INTERSTITIALS))
        return [r["id"] for r in self.db.q(
            f"SELECT id FROM items WHERE source<>'system' AND category IN ({cats}) AND id IN ({marks})", (*INTERSTITIALS, *ids))]

    def _replan(self, slugs: list[str]) -> None:
        self.db.library_version += 1
        for s in dict.fromkeys(slugs):
            ch = self.channels.get(s)
            if ch is not None:
                ch.sched.rebuild()

    def _row(self, r) -> dict[str, Any]:
        d = dict(r)
        d["attached"] = self.db.asset_channels(d["id"])
        return d

    # -- listing ------------------------------------------------------------
    def listing(self, category: str = "", q: str = "", channel: str = "", unattached: bool = False, limit: int = 100,
                offset: int = 0) -> dict[str, Any]:
        cats = [category] if category in INTERSTITIALS else list(INTERSTITIALS)
        where, args = [f"category IN ({','.join('?' * len(cats))})", "source<>'system'"], list(cats)
        if channel:
            where.append("id IN (SELECT item_id FROM channel_assets WHERE channel=?)")
            args.append(self._channel(channel))
        if unattached:
            where.append("id NOT IN (SELECT item_id FROM channel_assets)")
        if q:
            where.append("(title LIKE ? OR artist LIKE ?)")
            args += [f"%{q}%", f"%{q}%"]
        w = " AND ".join(where)
        count = self.db.one(f"SELECT COUNT(*) c FROM items WHERE {w}", args)
        total = int(count["c"]) if count else 0
        rows = self.db.q(f"SELECT * FROM items WHERE {w} ORDER BY category, title COLLATE NOCASE, id LIMIT ? OFFSET ?",
                         (*args, int(limit), int(offset)))
        return {"total": total, "assets": [self._row(r) for r in rows]}

    # -- changing -------------------------------------------------------------
    def attach(self, slug: str, ids: Any) -> int:
        """Attach assets to a channel (those already there are left alone). Returns how many were new."""
        slug = self._channel(slug)
        self._no_jellyfin([slug])
        new = 0
        for i in self._assets(_ids(ids)):
            cur = self.db.asset_channels(i)
            if slug not in cur:
                self.db.set_asset_channels(i, [*cur, slug])
                new += 1
        self._replan([])
        return new

    def detach(self, slug: str, ids: Any) -> int:
        slug = self._channel(slug)
        n = 0
        for i in self._assets(_ids(ids)):
            cur = self.db.asset_channels(i)
            if slug in cur:
                self.db.set_asset_channels(i, [c for c in cur if c != slug])
                n += 1
        self._replan([slug] if n else [])
        return n

    def set_channels(self, item_id: int, slugs: Any) -> list[str]:
        """Attach one asset to exactly these channels."""
        if not isinstance(slugs, list):
            raise CatalogueError("channels must be a list of channel slugs")
        if not self._assets([int(item_id)]):
            raise CatalogueError(f"no such ident, bumper or promo: {item_id}", 404)
        wanted = [self._channel(str(s)) for s in slugs]
        self._no_jellyfin(wanted)
        before = self.db.asset_channels(int(item_id))
        out = self.db.set_asset_channels(int(item_id), wanted)
        self._replan(sorted(set(before) - set(out)))
        return out

    def copy_all(self, source: str, dest: str) -> int:
        """Attach everything `source` has to `dest` too (not the source channel's own built-in ident)."""
        rows = self.db.q("SELECT a.item_id FROM channel_assets a JOIN items i ON i.id=a.item_id "
                         "WHERE a.channel=? AND i.added_via<>'builtin'", (self._channel(source),))
        return self.attach(dest, [r["item_id"] for r in rows])

    def shared_ids(self, exclude: str = "") -> list[int]:
        """Assets attached to every active channel (other than `exclude`): what a blank new channel starts with."""
        slugs = [r["slug"] for r in self.db.q(
            "SELECT slug FROM channels WHERE archived=0 AND kind<>'jellyfin' AND slug<>?", (exclude,))]
        if not slugs:
            return []
        marks = ",".join("?" * len(slugs))
        rows = self.db.q(f"SELECT item_id FROM channel_assets WHERE channel IN ({marks}) GROUP BY item_id "
                         "HAVING COUNT(DISTINCT channel)=?", (*slugs, len(slugs)))
        return [r["item_id"] for r in rows]
