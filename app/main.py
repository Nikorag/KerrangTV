"""Application assembly, background tasks and entry point."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import __version__
from .config import Config
from .db import Database, open_db
from .oidc import Oidc
from .library import Library
from .logsetup import setup as setup_logging
from .channels import Channel, ChannelError, ChannelRegistry, default_channel
from .settings import Settings
from .streamer import FFmpegCaps
from .audience import Audience
from .auth import AuthService
from .authweb import auth_middleware, security_headers
from .ratelimit import RateLimiter
from .adminapi import setup_admin_routes
from .assets import Assets
from .assetsapi import setup_asset_routes
from .catalogue import Catalogue
from .curation.service import Curation
from .curationapi import setup_curation_routes
from .channelsapi import setup_channel_routes
from .jellyfin import Jellyfin, JellyfinSync
from .jellyfinapi import setup_jellyfin_routes
from .libraryapi import setup_library_routes
from .styles import Styles
from .mcp import setup_mcp_routes
from .stylesapi import setup_style_routes
from .web import error_middleware, setup_routes
from .youtube import YouTube

log = logging.getLogger("main")
SEED_DIR = Path(__file__).parent / "seed"
SEED_FILE = SEED_DIR / "library.json"


class SysMon:
    """CPU / memory of this process plus its ffmpeg children."""

    def __init__(self) -> None:
        try:
            import psutil
            self.psutil = psutil
            self.proc = psutil.Process(os.getpid())
            self.proc.cpu_percent(None)
        except Exception:  # noqa: BLE001
            self.psutil = None
        self._children: dict[int, Any] = {}
        self.data: dict[str, Any] = {"cpu_percent": 0.0, "rss_mb": 0.0, "ffmpeg_cpu_percent": 0.0, "ffmpeg_rss_mb": 0.0,
                                     "cores": os.cpu_count() or 1}

    def sample(self) -> None:
        if not self.psutil:
            return
        ps = self.psutil
        try:
            cpu = self.proc.cpu_percent(None)
            rss = self.proc.memory_info().rss
            fcpu, frss, seen = 0.0, 0, {}
            for c in self.proc.children(recursive=True):
                p = self._children.get(c.pid)
                if p is None:
                    p = c
                    p.cpu_percent(None)          # first call primes the counter
                else:
                    fcpu += p.cpu_percent(None)
                frss += p.memory_info().rss
                seen[c.pid] = p
            self._children = seen
            self.data.update(cpu_percent=round(cpu, 1), rss_mb=round(rss / 1048576, 1),
                             ffmpeg_cpu_percent=round(fcpu, 1), ffmpeg_rss_mb=round(frss / 1048576, 1),
                             system_cpu_percent=ps.cpu_percent(None),
                             system_mem_percent=ps.virtual_memory().percent,
                             load1=round(os.getloadavg()[0], 2))
        except Exception:  # noqa: BLE001 - processes come and go
            pass

    def snapshot(self) -> dict[str, Any]:
        return dict(self.data)


async def _ticker(app: web.Application) -> None:
    """Keeps the timeline topped up even when nobody is watching, samples
    resource usage and prunes old history."""
    n = 0
    while True:
        try:
            for ch in list(app["channels"].values()):
                if not ch.enabled:
                    continue
                ch.sched.ensure()
                if n % 720 == 0:
                    ch.sched.prune()
            if n % 12 == 0:
                app["auth"].purge()
            app["sysmon"].sample()
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        n += 1
        await asyncio.sleep(5)


async def _audience_loop(app: web.Application) -> None:
    """Closes polls on their deadline, queues approved requests, prunes old audience data. All state is in
    SQLite, so a restart simply carries on; a failure here never touches playback."""
    while True:
        try:
            app["audience"].tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("audience loop failed")
        await asyncio.sleep(3)


JELLYFIN_REFRESH_SECONDS = 30 * 60


async def _jellyfin_loop(app: web.Application) -> None:
    """Keeps every Jellyfin channel's programmes in step with the server: films added or tagged since, and programmes
    that were deleted or untagged. A server that cannot be reached changes nothing (the channel keeps its plan)."""
    await asyncio.sleep(30)
    while True:
        try:
            if app["jellyfin"].configured:
                for ch in list(app["channels"].values()):
                    if ch.kind == "jellyfin" and ch.enabled:
                        try:
                            res = await app["registry"].sync_jellyfin(ch.slug, background=True)
                            if res.get("added") or res.get("removed"):
                                log.info("jellyfin channel refreshed", extra={"channel": ch.slug, "added": res.get("added"),
                                                                              "removed": res.get("removed")})
                        except ChannelError as e:
                            log.warning("jellyfin refresh failed", extra={"channel": ch.slug, "reason": str(e)})
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("jellyfin refresh failed")
        await asyncio.sleep(JELLYFIN_REFRESH_SECONDS)


async def _checker(app: web.Application) -> None:
    """Periodic availability checks: a small batch of the most overdue items."""
    lib: Library = app["lib"]
    settings: Settings = app["settings"]
    await asyncio.sleep(45)
    while True:
        c = settings["checks"]
        try:
            if c["enabled"]:
                res = await lib.check_batch(None, int(c["batch_size"]))
                if res.get("checked") or res.get("transient"):
                    log.info("availability check", extra=res)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("availability check failed")
        await asyncio.sleep(max(60, float(c["interval_minutes"]) * 60))


def _seed(app: web.Application) -> None:
    """Load the bundled library once, then any later seed batches (library_*.json)
    once each - so an existing install picks up new batches on upgrade without
    re-adding things the user deleted from earlier ones."""
    cfg: Config = app["cfg"]
    db: Database = app["db"]
    lib: Library = app["lib"]
    if not cfg.seed:
        return
    fresh = db.meta_get("seeded") is None
    if fresh:
        if db.one("SELECT COUNT(*) c FROM items")["c"] == 0 and SEED_FILE.is_file():
            n = lib.seed(SEED_FILE)
            log.info("seeded library", extra={"items": n})
        db.meta_set("seeded", str(int(time.time())))
    for f in sorted(SEED_DIR.glob("library_*.json")):
        key = f"seeded:{f.stem}"
        if db.meta_get(key) is None:
            n = lib.seed(f)
            log.info("seeded library batch", extra={"file": f.name, "items": n})
            db.meta_set(key, str(int(time.time())))


async def _startup(app: web.Application) -> None:
    cfg: Config = app["cfg"]
    lib: Library = app["lib"]
    _seed(app)
    app["curation"].recover()
    app["auth"].bootstrap()
    if cfg.have_ffmpeg():
        await app["caps"].probe(cfg.ffmpeg)
        for ch in list(app["channels"].values()):
            await app["registry"].ensure_ident(ch)
            if ch.kind == "jellyfin":
                await app["registry"].ensure_logo(ch)
    else:
        log.error("ffmpeg not found - the stream endpoint will not work", extra={"ffmpeg": cfg.ffmpeg})
    on_air = {}
    for ch in app["channels"].values():
        ch.sched.ensure()
        np = ch.sched.now_playing()
        on_air[ch.slug] = f"{np['artist']} - {np['title']}" if np else None
    log.info("channels ready", extra={"version": __version__, "port": cfg.port, "library": lib.counts(),
                                      "now_playing": on_air})
    app["bg"] = []
    if cfg.background_tasks:
        app["bg"] = [asyncio.create_task(_ticker(app), name="ticker"),
                     asyncio.create_task(_checker(app), name="checker"),
                     asyncio.create_task(_audience_loop(app), name="audience"),
                     asyncio.create_task(_jellyfin_loop(app), name="jellyfin")]


async def _cleanup(app: web.Application) -> None:
    log.info("shutting down")
    for t in app.get("bg", []):
        t.cancel()
    await asyncio.gather(*app.get("bg", []), return_exceptions=True)
    await app["lib"].jobs.cancel()
    await app["curation"].shutdown()
    await app["jellyfin"].close()
    await asyncio.gather(*(ch.broadcaster.stop() for ch in app["channels"].values()), return_exceptions=True)
    app["db"].close()


def create_app(cfg: Config | None = None, yt: YouTube | None = None) -> web.Application:
    cfg = cfg or Config.from_env()
    cfg.ensure_dirs()
    app = web.Application(middlewares=[security_headers, error_middleware, auth_middleware], client_max_size=32 * 1024 * 1024)
    db = open_db(cfg)
    base = Settings(db)
    yt = yt or YouTube(cookies_file=cfg.cookies_file, extra_opts=cfg.ytdlp_opts)
    lib = Library(db, base, yt, cfg.media_dir, cfg.ffprobe, cfg.ffmpeg)
    caps = FFmpegCaps()                 # probed once, shared by every channel
    channels: dict[str, Channel] = {}   # filled by the registry from the `channels` table, and changed at runtime

    def drop_everywhere(item_id: int) -> None:
        for ch in channels.values():
            ch.sched.drop_item(item_id)
    lib.on_unavailable = drop_everywhere   # a video found dead is pulled from every upcoming schedule
    limiter = RateLimiter(db)
    auth = AuthService(db, cfg, limiter)
    oidc = Oidc(cfg, lambda: auth.secret)
    audience = Audience(db, cfg, base, channels, auth, limiter)
    registry = ChannelRegistry(cfg=cfg, db=db, base=base, lib=lib, yt=yt, caps=caps, audience=audience, channels=channels)
    lib.known_channels = registry.known
    catalogue = Catalogue(db, lib, channels)
    registry.catalogue = catalogue
    styles = Styles(db, base, channels)
    registry.styles = styles
    assets = Assets(db, channels)
    registry.assets = assets
    jellyfin = Jellyfin(cfg.jellyfin_url, cfg.jellyfin_api_key)
    registry.jellyfin = jellyfin
    registry.jf_sync = JellyfinSync(db, jellyfin, channels)
    curation = Curation(db, lib, yt, cfg)
    registry.load()
    if not channels:
        raise RuntimeError("no active channel: restore one with the channels API or from an earlier database backup")
    primary = default_channel(channels)
    assert primary is not None
    # "settings" is the shared view (stream / checks / audience sections); "sched" / "broadcaster" are the default
    # channel's, kept for single-channel callers
    app.update(cfg=cfg, db=db, settings=base, yt=yt, lib=lib, channels=channels, caps=caps, registry=registry, catalogue=catalogue, styles=styles, assets=assets, curation=curation, jellyfin=jellyfin,
               sched=primary.sched, broadcaster=primary.broadcaster, drop_item=drop_everywhere,
               sysmon=SysMon(), started=time.time(), limiter=limiter, auth=auth, oidc=oidc, audience=audience)
    setup_routes(app)
    setup_admin_routes(app)
    setup_channel_routes(app)
    setup_jellyfin_routes(app)
    setup_library_routes(app)
    setup_style_routes(app)
    setup_asset_routes(app)
    setup_curation_routes(app)
    setup_mcp_routes(app)
    app.on_startup.append(_startup)
    app.on_cleanup.append(_cleanup)
    return app


def main() -> None:
    cfg = Config.from_env()
    setup_logging(cfg.log_level)
    # run_app installs SIGINT/SIGTERM handlers and runs on_cleanup: ffmpeg is
    # terminated, clients are released and SQLite is checkpointed before exit.
    web.run_app(create_app(cfg), host=cfg.host, port=cfg.port, print=None, access_log=None, shutdown_timeout=5)


if __name__ == "__main__":
    main()
