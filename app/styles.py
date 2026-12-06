"""Programming styles: named, reusable sets of schedule settings (genre, artist, decade and track weights, themed
blocks, dayparts, exclusions, interstitial and repeat rules).

A channel follows at most one style and may override single settings. The effective schedule is
defaults < style < the channel's overrides (see `ChannelSettings`). A style holds no libraries: which music a channel
can reach is decided only by the libraries assigned to it, so a style can never pull in another library's tracks.
"""
from __future__ import annotations

import copy
import json
import logging
import time
from typing import Any

from .db import Database
from .settings import DEFAULTS, Settings, diff_config, validate_style_config

log = logging.getLogger("kerrang.styles")


class StyleError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class Styles:
    def __init__(self, db: Database, base: Settings, channels: dict) -> None:
        self.db, self.base, self.channels = db, base, channels

    # -- helpers ------------------------------------------------------------
    def _row(self, r) -> dict[str, Any]:
        d = dict(r)
        try:
            d["config"] = json.loads(d.get("config") or "{}")
        except ValueError:
            d["config"] = {}
        d["channels"] = [c["slug"] for c in self.db.q("SELECT slug FROM channels WHERE style_id=? ORDER BY position, slug",
                                                      (d["id"],))]
        return d

    def _get(self, style_id: Any) -> dict[str, Any]:
        try:
            r = self.db.one("SELECT * FROM styles WHERE id=?", (int(style_id),))
        except (TypeError, ValueError):
            r = None
        if r is None:
            raise StyleError(f"no such style: {style_id}", 404)
        return self._row(r)

    def _name(self, name: Any, own: int | None = None) -> str:
        name = str(name or "").strip()
        if not name or len(name) > 80:
            raise StyleError("give the style a name (up to 80 characters)")
        clash = self.db.one("SELECT id FROM styles WHERE lower(name)=?", (name.lower(),))
        if clash and int(clash["id"]) != own:
            raise StyleError(f"a style called {name!r} already exists", 409)
        return name

    def _changed(self, slugs: list[str]) -> None:
        """Settings caches are dropped and the affected channels re-plan what has not aired yet."""
        self.base.gen += 1
        self.db.library_version += 1
        for s in slugs:
            ch = self.channels.get(s)
            if ch is not None:
                ch.sched.rebuild()

    def _view(self, slug: str):
        ch = self.channels.get(slug)
        if ch is not None:
            return ch.settings
        from .channels import ChannelStore
        row = ChannelStore(self.db).get(slug)
        if not row:
            raise StyleError(f"no such channel: {slug}", 404)
        from .settings import ChannelSettings
        return ChannelSettings(self.base, {**row["preset"], "slug": slug}, primary=row["legacy"])

    # -- styles -------------------------------------------------------------
    def listing(self) -> list[dict[str, Any]]:
        return [self._row(r) for r in self.db.q("SELECT * FROM styles ORDER BY name COLLATE NOCASE, id")]

    def get(self, style_id: Any) -> dict[str, Any]:
        return self._get(style_id)

    def create(self, name: str, description: str = "", config: Any = None, from_channel: str = "",
               from_style: Any = None) -> dict[str, Any]:
        """A new style from scratch, from a channel's current schedule, or as a copy of another style."""
        name = self._name(name)
        if from_channel:
            cfg = diff_config(self._view(from_channel).all()["schedule"], DEFAULTS["schedule"])
        elif from_style not in (None, ""):
            cfg = copy.deepcopy(self._get(from_style)["config"])
        else:
            cfg = config or {}
        validate_style_config(cfg)
        now = time.time()
        cur = self.db.x("INSERT INTO styles(name, description, config, created_at, updated_at) VALUES(?,?,?,?,?)",
                        (name, str(description or "").strip()[:500], json.dumps(cfg), now, now))
        log.info("style created", extra={"style": name})
        return self._get(int(cur.lastrowid))

    def update(self, style_id: Any, fields: dict[str, Any]) -> dict[str, Any]:
        cur = self._get(style_id)
        sets: dict[str, Any] = {}
        if "name" in fields:
            sets["name"] = self._name(fields["name"], cur["id"])
        if "description" in fields:
            sets["description"] = str(fields["description"] or "").strip()[:500]
        if "config" in fields:
            sets["config"] = json.dumps(validate_style_config(fields["config"]))
        if sets:
            sets["updated_at"] = time.time()
            self.db.x(f"UPDATE styles SET {','.join(f'{k}=?' for k in sets)} WHERE id=?", (*sets.values(), cur["id"]))
            if "config" in sets:
                self._changed(cur["channels"])
        return self._get(cur["id"])

    def duplicate(self, style_id: Any, name: str = "") -> dict[str, Any]:
        src = self._get(style_id)
        wanted, n = name.strip() if name else f"{src['name']} (copy)", 2
        base = wanted
        while self.db.one("SELECT 1 FROM styles WHERE lower(name)=?", (wanted.lower(),)):
            wanted, n = f"{base} {n}", n + 1
        return self.create(wanted, src["description"], from_style=src["id"])

    def delete(self, style_id: Any) -> None:
        cur = self._get(style_id)
        if cur["channels"]:
            raise StyleError(f"channels follow this style: {', '.join(cur['channels'])}. Give them another style first", 409)
        self.db.x("DELETE FROM styles WHERE id=?", (cur["id"],))

    # -- channels -------------------------------------------------------------
    def channel_style(self, slug: str) -> dict[str, Any]:
        view = self._view(slug)
        st = view.style_row()
        over = view.overrides()
        base = view.schedule_base()
        return {"style": {"id": st["id"], "name": st["name"]} if st else None,
                "overrides": sorted(k for k, v in over.items() if k not in base or base[k] != v)}

    def assign(self, slug: str, style_id: Any, reset_overrides: bool = False) -> dict[str, Any]:
        """Make a channel follow a style (None: none, back to the schedule defaults). Its own overrides are kept
        unless reset_overrides is set."""
        view = self._view(slug)
        sid = None if style_id in (None, "") else self._get(style_id)["id"]
        with self.db.tx():
            self.db.x("UPDATE channels SET style_id=?, updated_at=? WHERE slug=?", (sid, time.time(), slug))
            if reset_overrides:
                self.db.x("DELETE FROM settings WHERE key=?", (view._key("schedule"),))
        self._changed([slug])
        return self.channel_style(slug)

    def reset_overrides(self, slug: str) -> dict[str, Any]:
        view = self._view(slug)
        self.db.x("DELETE FROM settings WHERE key=?", (view._key("schedule"),))
        self._changed([slug])
        return self.channel_style(slug)
