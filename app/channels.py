"""Channels as data.

A channel is a row in the `channels` table plus its per-channel settings (`<slug>:channel`, `<slug>:schedule`,
`<slug>:interaction`) and its own timeline table. The registry turns rows into running channels (scheduler +
broadcaster) and can add, stop and remove them while the app is running, so a fourth or tenth channel needs no code
change and no restart.

Nothing here knows the names of the built-in channels. The one special case is the *legacy* flag: the original channel
keeps un-suffixed storage names (plain settings sections, the `timeline` table, `logo.png`, `/stream.ts`) so installs
created before channels were data upgrade without moving anything.
"""
from __future__ import annotations

import json
import logging
import re
import shutil
import time
from typing import Any

from .catalogue import Catalogue, resolve_library
from .config import Config
from .db import Database
from .settings import CHANNEL_SECTIONS, JELLYFIN_SCHEDULE, KINDS, ChannelSettings, Settings
from .streamer import Broadcaster, FFmpegCaps
from .scheduler import Scheduler
from .assets import Assets
from .styles import Styles
from .jellyfin import Jellyfin, JellyfinError, JellyfinSync, clean_source, render_text_logo

log = logging.getLogger("channels")

SLUG = re.compile(r"[a-z0-9_]{1,24}")
# paths the web app already serves under /stream/ or /logo/ plus words that would confuse the UI
RESERVED = {"api", "static", "stream", "logo", "p", "i", "v", "auth", "login", "setup", "playlist", "epg", "healthz",
            "all", "new"}


class ChannelError(ValueError):
    """A refused channel operation. `status` is the HTTP status the API answers with."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class Channel:
    """One linear channel: its settings view, schedule and broadcaster."""

    def __init__(self, slug: str, settings: ChannelSettings, sched: Scheduler, broadcaster: Broadcaster,
                 legacy: bool | None = None, enabled: bool = True) -> None:
        self.slug, self.settings, self.sched, self.broadcaster = slug, settings, sched, broadcaster
        self.kind = str(getattr(settings, "kind", "music"))     # music | jellyfin
        self.legacy = bool(getattr(settings, "primary", False)) if legacy is None else bool(legacy)
        self.enabled = enabled

    def info(self) -> dict[str, Any]:
        """Channel identity for the playlist / guide."""
        return {**self.settings["channel"], "slug": self.slug, "legacy": self.legacy, "kind": self.kind}


def default_channel(channels: dict[str, Channel]) -> Channel | None:
    """The channel a request without ?channel= is about: the original one if it is running, else the first."""
    for ch in channels.values():
        if ch.legacy:
            return ch
    return next(iter(channels.values()), None)


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return s[:24].strip("_")


class ChannelStore:
    """The `channels` table."""

    def __init__(self, db: Database) -> None:
        self.db = db

    @staticmethod
    def _row(r) -> dict[str, Any]:
        d = dict(r)
        try:
            d["preset"] = json.loads(d.get("preset") or "{}")
        except ValueError:
            d["preset"] = {}
        try:
            d["source"] = json.loads(d.get("source") or "{}")
        except ValueError:
            d["source"] = {}
        d["kind"] = d.get("kind") or "music"
        for k in ("enabled", "archived", "legacy"):
            d[k] = bool(d[k])
        return d

    def rows(self, archived: bool | None = None) -> list[dict[str, Any]]:
        where, args = "", ()
        if archived is not None:
            where, args = " WHERE archived=?", (1 if archived else 0,)
        return [self._row(r) for r in self.db.q(f"SELECT * FROM channels{where} ORDER BY position, slug", args)]

    def get(self, slug: str) -> dict[str, Any] | None:
        r = self.db.one("SELECT * FROM channels WHERE slug=?", (slug,))
        return self._row(r) if r else None

    def insert(self, slug: str, preset: dict[str, Any], enabled: bool = True, kind: str = "music",
               source: dict[str, Any] | None = None) -> dict[str, Any]:
        pos = (self.db.one("SELECT COALESCE(MAX(position), -1) + 1 AS p FROM channels") or {"p": 0})["p"]
        now = time.time()
        self.db.x("INSERT INTO channels(slug, enabled, archived, legacy, position, preset, created_at, updated_at, kind, source) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (slug, 1 if enabled else 0, 0, 0, pos, json.dumps(preset), now, now, kind, json.dumps(source or {})))
        return self.get(slug) or {}

    def set_source(self, slug: str, source: dict[str, Any]) -> None:
        self.db.x("UPDATE channels SET source=?, updated_at=? WHERE slug=?", (json.dumps(source), time.time(), slug))

    def set(self, slug: str, **flags: bool) -> None:
        for k, v in flags.items():
            if k not in ("enabled", "archived"):
                raise ValueError(k)
            self.db.x(f"UPDATE channels SET {k}=?, updated_at=? WHERE slug=?", (1 if v else 0, time.time(), slug))

    def remove(self, slug: str) -> None:
        self.db.x("DELETE FROM channels WHERE slug=?", (slug,))


class ChannelRegistry:
    """Builds, starts and stops the running channels, and owns the rules for changing them."""

    def __init__(self, *, cfg: Config, db: Database, base: Settings, lib, yt, caps: FFmpegCaps, audience,
                 channels: dict[str, Channel]) -> None:
        self.cfg, self.db, self.base, self.lib, self.yt, self.caps = cfg, db, base, lib, yt, caps
        self.audience, self.channels = audience, channels      # `channels` is the app-wide dict, filled in place
        self.store = ChannelStore(db)
        self.catalogue: Catalogue | None = None     # set by create_app: the libraries a channel is assigned to
        self.styles: Styles | None = None           # set by create_app: the programming styles
        self.assets: Assets | None = None           # set by create_app: idents, bumpers and promos per channel
        self.jellyfin: Jellyfin | None = None       # set by create_app: the Jellyfin server, if one is configured
        self.jf_sync: JellyfinSync | None = None

    # -- start-up ------------------------------------------------------------
    def load(self) -> None:
        for row in self.store.rows(archived=False):
            self._start(row)

    def _view(self, row: dict[str, Any]) -> ChannelSettings:
        return ChannelSettings(self.base, {**row["preset"], "slug": row["slug"], "kind": row.get("kind", "music")},
                               primary=row["legacy"])

    def _start(self, row: dict[str, Any]) -> Channel:
        slug, legacy = row["slug"], row["legacy"]
        view = self._view(row)
        sched = Scheduler(self.db, view, channel=slug, legacy=legacy)
        bc = Broadcaster(self.cfg, self.db, view, sched, self.lib, self.yt, slug=slug, caps=self.caps, legacy=legacy)
        bc.audience = self.audience
        bc.jellyfin = self.jellyfin
        ch = Channel(slug, view, sched, bc, legacy=legacy, enabled=row["enabled"])
        self.channels[slug] = ch
        return ch

    def known(self) -> dict[str, str]:
        """{slug: name} of every channel that is not archived."""
        return {s: str(c.settings["channel"]["name"]) for s, c in self.channels.items()}

    # -- listing -------------------------------------------------------------
    def describe(self, row: dict[str, Any]) -> dict[str, Any]:
        """A row as the management API shows it (works for archived channels, which are not running)."""
        ch = self.channels.get(row["slug"])
        eff = ch.settings.all() if ch else self._view(row).all()
        c = eff["channel"]
        out = {"slug": row["slug"], "name": c["name"], "id": c["id"], "number": c.get("number"),
               "description": c.get("epg_description", ""), "group": c.get("group", ""),
               "enabled": row["enabled"], "archived": row["archived"], "legacy": row["legacy"],
               "running": ch is not None, "created_at": row["created_at"], "kind": row.get("kind", "music")}
        if out["kind"] == "jellyfin":
            out["jellyfin"] = dict(row.get("source") or {})
        libs = [{"id": r["id"], "name": r["name"], "slug": r["slug"], "tracks": r["tracks"], "playable": r["playable"]}
                for r in (self.catalogue.channel_libraries(row["slug"]) if self.catalogue else [])]
        out["libraries"] = libs
        out["assets"] = (self.db.one("SELECT COUNT(*) c FROM channel_assets WHERE channel=?", (row["slug"],)) or {"c": 0})["c"]
        view = ch.settings if ch else self._view(row)
        st = view.style_row()
        out["style"] = {"id": st["id"], "name": st["name"]} if st else None
        base = view.schedule_base()
        out["overrides"] = sorted(k for k, v in view.overrides().items() if k not in base or base[k] != v)
        out["warnings"] = ([] if any(x["playable"] for x in libs) else
                           ["no library is assigned: this channel has nothing to play and shows its holding slate"
                            if not libs else "its libraries have no playable tracks: the channel shows its holding slate"])
        if out["kind"] == "jellyfin" and not (self.jellyfin and self.jellyfin.configured):
            out["warnings"].append("Jellyfin is not configured (JELLYFIN_URL and JELLYFIN_API_KEY): nothing can be played")
        if ch:
            st = ch.broadcaster.status()
            np = ch.sched.now_playing()
            out.update(state=st["state"], clients=st["clients"],
                       now_playing={k: np[k] for k in ("artist", "title", "category")} if np else None)
        return out

    # -- creating ------------------------------------------------------------
    def _all_channel_settings(self) -> list[dict[str, Any]]:
        return [self._view(r).all()["channel"] for r in self.store.rows()]

    def _unique_slug(self, wanted: str) -> str:
        taken = {r["slug"] for r in self.store.rows()}
        base = wanted or "channel"
        slug, n = base, 2
        while slug in taken or slug in RESERVED:
            suffix = f"_{n}"
            slug, n = base[: 24 - len(suffix)] + suffix, n + 1
        return slug

    def _check_slug(self, slug: str) -> None:
        if not SLUG.fullmatch(slug):
            raise ChannelError("slug must be 1 to 24 characters: lowercase letters, digits and underscores")
        if slug in RESERVED:
            raise ChannelError(f"{slug!r} is reserved")
        if self.store.get(slug):
            raise ChannelError(f"a channel with the slug {slug!r} already exists", 409)

    async def create(self, name: str, slug: str = "", number: int | None = None, description: str = "",
                     source: str = "", enabled: bool = True, libraries: list | None = None, kind: str = "music",
                     jellyfin: dict[str, Any] | None = None) -> dict[str, Any]:
        """A new channel, from scratch or (source=slug) as a copy of an existing one's identity, schedule and
        interaction settings and logo. `libraries` (ids or slugs) says what it plays from; left out, a copy shares its
        source's libraries and a new channel gets the default library. Pass [] for none (it then holds on its slate).

        kind="jellyfin" makes a channel that plays programmes from Jellyfin picked by tag (`jellyfin` = {tags, tag_mode,
        types}); copying one gives a Jellyfin channel with the same tags unless new ones are passed."""
        name = (name or "").strip()
        if not name or len(name) > 60:
            raise ChannelError("give the channel a name (up to 60 characters)")
        kind = (kind or "music").strip().lower()
        if kind not in KINDS:
            raise ChannelError(f"kind must be one of: {', '.join(KINDS)}")
        if source:
            src_row = self.store.get(source)
            if src_row and src_row.get("kind") == "jellyfin":
                kind, jellyfin = "jellyfin", jellyfin or src_row.get("source")
            elif src_row and kind == "jellyfin":
                raise ChannelError("a Jellyfin channel cannot be copied from a music channel: create it from scratch")
        if slug:
            slug = slug.strip().lower()
            self._check_slug(slug)
        else:
            slug = self._unique_slug(slugify(name))
        taken = self._all_channel_settings()
        if number is None:
            number = max([int(c.get("number") or 0) for c in taken] + [399]) + 1
        elif any(int(c.get("number") or 0) == int(number) for c in taken):
            raise ChannelError(f"channel number {number} is already used", 409)
        tvg = f"{slug}.tv"
        n = 2
        while any(c.get("id") == tvg for c in taken):
            tvg, n = f"{slug}{n}.tv", n + 1
        identity = {"name": name, "id": tvg, "number": int(number), "epg_title": f"Non Stop {name}",
                    "epg_description": description.strip() or "Non-stop music videos."}
        if kind == "jellyfin":
            return await self._create_jellyfin(slug, identity, description, enabled, jellyfin, source)
        preset: dict[str, Any] = {"channel": identity, "schedule": {}, "interaction": {}}
        src_logo = None
        style_id: int | None = None
        style_over: dict[str, Any] = {}
        if source:
            src = self.store.get(source)
            if not src:
                raise ChannelError(f"no such channel to copy: {source}", 404)
            src_view = self.channels[source].settings if source in self.channels else self._view(src)
            eff = src_view.all()
            for sec in CHANNEL_SECTIONS:
                preset[sec] = {**json.loads(json.dumps(eff[sec])), **(identity if sec == "channel" else {})}
            src_style = src_view.style_row()
            if src_style:                  # follow the same style, with the same overrides, not a frozen copy of both
                style_id = int(src_style["id"])
                style_over = src_view.overrides()
                preset["schedule"] = {}
            preset["channel"].update(epg_description=description.strip() or eff["channel"].get("epg_description", ""))
            src_ch = self.channels.get(source)
            if src_ch is not None and src_ch.broadcaster.custom_logo_path.is_file():
                src_logo = src_ch.broadcaster.custom_logo_path
        if libraries is not None and not isinstance(libraries, list):
            raise ChannelError("libraries must be a list")
        lib_ids: list[int] = []
        if libraries is not None:
            for ref in libraries:
                lid = resolve_library(self.db, ref)
                if lid is None:
                    raise ChannelError(f"no such library: {ref}", 404)
                lib_ids.append(lid)
        elif source:
            lib_ids = [int(r["library_id"]) for r in self.db.q("SELECT library_id FROM channel_libraries WHERE channel=?", (source,))]
        else:
            default = self.db.default_library_id()
            lib_ids = [default] if default is not None else []
        row = self.store.insert(slug, preset, enabled)
        if style_id is not None:
            self.db.x("UPDATE channels SET style_id=? WHERE slug=?", (style_id, slug))
            if style_over:
                self.db.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          (f"{slug}:schedule", json.dumps(style_over)))
        for lid in dict.fromkeys(lib_ids):
            self.db.x("INSERT INTO channel_libraries(channel, library_id) VALUES(?,?)", (slug, lid))
        ch = self._start(row)
        if self.assets is not None:     # a copy airs what its source airs; a blank channel what every channel shares
            if source:
                self.assets.copy_all(source, slug)
            else:
                self.assets.attach(slug, self.assets.shared_ids(exclude=slug))
        if src_logo is not None:
            shutil.copyfile(src_logo, ch.broadcaster.custom_logo_path)
        ch.sched.ensure()
        await self.ensure_ident(ch)
        log.info("channel created", extra={"channel": slug, "copied_from": source or None})
        return self.describe(row)

    async def ensure_ident(self, ch: Channel) -> None:
        """The channel's built-in ident (rendered from its logo), once."""
        from . import ident
        cfg = self.cfg
        if ch.kind == "jellyfin" or not (cfg.builtin_ident and cfg.have_ffmpeg()):
            return                      # a Jellyfin channel airs no idents
        key = "builtin_ident" if ch.legacy else f"builtin_ident:{ch.slug}"
        if self.db.meta_get(key) is not None:
            return
        path = await ident.ensure_builtin_ident(cfg.ffmpeg, ch.broadcaster.logo_path, cfg.media_dir, ch.slug, ch.legacy)
        if path:
            self.lib.add_record({"source": "local", "location": ident.rel_path(ch.slug, ch.legacy),
                                 "title": "Station ident (built-in)", "artist": ch.settings["channel"]["name"],
                                 "duration": ident.SECONDS, "category": "ident", "status": "ok", "weight": 0.5,
                                 "channels": ch.slug}, via="builtin")
            self.db.meta_set(key, "1")

    # -- Jellyfin channels ---------------------------------------------------
    def _jf(self) -> tuple[Jellyfin, JellyfinSync]:
        if not (self.jellyfin and self.jellyfin.configured and self.jf_sync):
            raise ChannelError("Jellyfin is not configured: set JELLYFIN_URL and JELLYFIN_API_KEY and restart", 400)
        return self.jellyfin, self.jf_sync

    async def _create_jellyfin(self, slug: str, identity: dict[str, Any], description: str, enabled: bool,
                               jellyfin: dict[str, Any] | None, copy_of: str) -> dict[str, Any]:
        jf, sync = self._jf()
        try:
            src = clean_source(jellyfin or {})
        except ValueError as e:
            raise ChannelError(str(e)) from e
        try:
            programmes = await jf.fetch(src["tags"], src["tag_mode"], src["types"])
        except JellyfinError as e:
            raise ChannelError(str(e), e.status) from e
        identity.update(group="Jellyfin", epg_title=identity["name"],
                        epg_description=description.strip() or f"Programmes tagged {', '.join(src['tags'])} on Jellyfin.")
        preset: dict[str, Any] = {"channel": identity, "schedule": dict(JELLYFIN_SCHEDULE), "interaction": {"enabled": False}}
        row = self.store.insert(slug, preset, enabled, kind="jellyfin", source=src)
        ch = self._start(row)
        src_logo = None
        if copy_of:
            other = self.channels.get(copy_of)
            if other is not None and other.broadcaster.custom_logo_path.is_file():
                src_logo = other.broadcaster.custom_logo_path
        if src_logo is not None:
            shutil.copyfile(src_logo, ch.broadcaster.custom_logo_path)
        else:
            await self.ensure_logo(ch)
        await self._apply_jellyfin(slug, identity["name"], src, programmes, replan=True)
        ch.sched.ensure()
        log.info("jellyfin channel created", extra={"channel": slug, "tags": src["tags"]})
        return self.describe(self.store.get(slug) or row)

    async def _apply_jellyfin(self, slug: str, name: str, src: dict[str, Any], programmes, replan: bool,
                              keep_if_empty: bool = False) -> dict[str, Any]:
        _, sync = self._jf()
        res = await sync.sync(slug, name, src, replan=replan, keep_if_empty=keep_if_empty, programmes=programmes)
        if not res.get("skipped"):
            self.store.set_source(slug, {**src, "synced_at": time.time(), "matched": res["matched"], "hours": res["hours"]})
        return res

    async def sync_jellyfin(self, slug: str, settings: dict[str, Any] | None = None,
                            background: bool = False) -> dict[str, Any]:
        """Re-read the channel's tags from Jellyfin. With `settings` ({tags, tag_mode, types}) the channel is also
        pointed at different tags, which re-plans its whole schedule. `background` is the periodic refresh: it never
        empties a channel because of one empty answer."""
        row = self.store.get(slug)
        if not row:
            raise ChannelError(f"no such channel: {slug}", 404)
        if row.get("kind") != "jellyfin":
            raise ChannelError("only a Jellyfin channel has tags to sync")
        jf, _ = self._jf()
        old = row.get("source") or {}
        try:
            src = clean_source({**old, **settings}) if settings is not None else clean_source(old)
        except ValueError as e:
            raise ChannelError(str(e)) from e
        changed = any(src[k] != old.get(k) for k in ("tags", "tag_mode", "types"))
        try:
            programmes = await jf.fetch(src["tags"], src["tag_mode"], src["types"])
        except JellyfinError as e:
            raise ChannelError(str(e), e.status) from e
        name = str(self._view(row).all()["channel"]["name"])
        res = await self._apply_jellyfin(slug, name, src, programmes, replan=changed, keep_if_empty=background and not changed)
        return {**res, "channel": self.describe(self.store.get(slug) or row)}

    async def ensure_logo(self, ch: Channel) -> None:
        """A channel with no logo of its own gets a plain wordmark of its name, so it never wears another channel's."""
        bc = ch.broadcaster
        if bc.custom_logo_path.is_file() or not self.cfg.have_ffmpeg():
            return
        font = bc._caption_font()
        if font:
            await render_text_logo(self.cfg.ffmpeg, font, str(ch.settings["channel"]["name"]), bc.custom_logo_path,
                                   self.cfg.data_dir)

    # -- changing ------------------------------------------------------------
    def update(self, slug: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Name, number, guide id, description and group (the identity section). Everything else is edited through
        the settings API, which is per channel already."""
        row = self.store.get(slug)
        if not row:
            raise ChannelError(f"no such channel: {slug}", 404)
        patch: dict[str, Any] = {}
        for src, dest in (("name", "name"), ("id", "id"), ("number", "number"), ("group", "group"),
                          ("description", "epg_description"), ("epg_title", "epg_title")):
            if src in fields:
                patch[dest] = fields[src]
        others = [self._view(r).all()["channel"] for r in self.store.rows() if r["slug"] != slug]
        if "id" in patch and any(c.get("id") == str(patch["id"]).strip() for c in others):
            raise ChannelError("that channel ID (tvg-id) is already used by another channel", 409)
        if "number" in patch and any(int(c.get("number") or 0) == int(patch["number"]) for c in others):
            raise ChannelError(f"channel number {patch['number']} is already used", 409)
        if patch:
            ch = self.channels.get(slug)
            view = ch.settings if ch else self._view(row)
            view.update({"channel": patch})
        if "enabled" in fields:
            self.set_enabled(slug, bool(fields["enabled"]))
        return self.describe(self.store.get(slug) or row)

    def set_enabled(self, slug: str, enabled: bool) -> None:
        if not self.store.get(slug):
            raise ChannelError(f"no such channel: {slug}", 404)
        self.store.set(slug, enabled=enabled)
        ch = self.channels.get(slug)
        if ch:
            ch.enabled = enabled
            if not enabled:
                ch.broadcaster.skip()

    async def archive(self, slug: str) -> dict[str, Any]:
        """Stop the channel and take it out of service. Its settings, timeline, assets and audience data stay."""
        row = self.store.get(slug)
        if not row:
            raise ChannelError(f"no such channel: {slug}", 404)
        if sum(1 for r in self.store.rows(archived=False)) <= 1 and not row["archived"]:
            raise ChannelError("keep at least one active channel")
        await self._stop(slug)
        self.store.set(slug, archived=True)
        log.info("channel archived", extra={"channel": slug})
        return self.describe(self.store.get(slug) or row)

    async def restore(self, slug: str) -> dict[str, Any]:
        row = self.store.get(slug)
        if not row:
            raise ChannelError(f"no such channel: {slug}", 404)
        if row["archived"]:
            self.store.set(slug, archived=False)
            row = self.store.get(slug) or row
            ch = self._start(row)
            ch.sched.ensure()
        return self.describe(row)

    async def _stop(self, slug: str) -> None:
        ch = self.channels.pop(slug, None)
        if ch is not None:
            await ch.broadcaster.stop()

    async def delete(self, slug: str, confirm: str = "", force: bool = False) -> None:
        """Remove a channel for good: its row, settings, timeline, logo and audience data. Tracks, libraries and
        assets are never deleted (an asset or track limited to this channel simply airs nowhere until re-assigned)."""
        row = self.store.get(slug)
        if not row:
            raise ChannelError(f"no such channel: {slug}", 404)
        if row["legacy"]:
            raise ChannelError("the original channel cannot be deleted; archive it instead")
        if confirm != slug:
            raise ChannelError(f"type the channel's slug ({slug}) to confirm the deletion")
        ch = self.channels.get(slug)
        if ch is not None and ch.broadcaster.clients and not force:
            raise ChannelError(f"{len(ch.broadcaster.clients)} viewer(s) are watching it now; retry with force to disconnect them", 409)
        if len(self.store.rows(archived=False)) <= 1 and not row["archived"]:
            raise ChannelError("keep at least one active channel")
        await self._stop(slug)
        d = self.db
        with d.tx():
            for sec in CHANNEL_SECTIONS:
                d.x("DELETE FROM settings WHERE key=?", (f"{slug}:{sec}",))
            d.x("DELETE FROM poll_votes WHERE poll_id IN (SELECT id FROM polls WHERE channel=?)", (slug,))
            d.x("DELETE FROM poll_choices WHERE poll_id IN (SELECT id FROM polls WHERE channel=?)", (slug,))
            for t in ("polls", "messages", "requests"):
                d.x(f"DELETE FROM {t} WHERE channel=?", (slug,))
            d.x("DELETE FROM channel_libraries WHERE channel=?", (slug,))
            d.x("DELETE FROM channel_assets WHERE channel=?", (slug,))
            if SLUG.fullmatch(slug):
                d.x(f"DROP TABLE IF EXISTS timeline_{slug}")
            self.store.remove(slug)
        if row.get("kind") == "jellyfin" and self.jf_sync is not None:
            self.jf_sync.forget(slug)
        self.base.gen += 1
        for f in (self.cfg.data_dir / f"logo_{slug}.png", *self.cfg.data_dir.glob(f"caption*_{slug}.txt")):
            f.unlink(missing_ok=True)
        d.library_version += 1
        log.info("channel deleted", extra={"channel": slug})


__all__ = ["Channel", "ChannelError", "ChannelRegistry", "ChannelStore", "default_channel"]
