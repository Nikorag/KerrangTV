"""Application assembly, background tasks and entry point."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import __version__, ident
from .config import Config
from .db import Database, open_db
from .oidc import Oidc
from .library import Library
from .logsetup import setup as setup_logging
from .scheduler import Scheduler
from .settings import CHANNELS, PRIMARY, ChannelSettings, Settings
from .streamer import Broadcaster, FFmpegCaps
from .audience import Audience
from .auth import AuthService
from .authweb import auth_middleware, security_headers
from .ratelimit import RateLimiter
from .adminapi import setup_admin_routes
from .web import error_middleware, setup_routes
from .youtube import YouTube

log = logging.getLogger("main")
SEED_DIR = Path(__file__).parent / "seed"
SEED_FILE = SEED_DIR / "library.json"


class Channel:
    """One linear channel: its settings view, schedule and broadcaster."""

    def __init__(self, slug: str, settings: ChannelSettings, sched: Scheduler, broadcaster: Broadcaster) -> None:
        self.slug, self.settings, self.sched, self.broadcaster = slug, settings, sched, broadcaster

    def info(self) -> dict[str, Any]:
        """Channel identity for the playlist / guide."""
        return {**self.settings["channel"], "slug": self.slug}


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
            for ch in app["channels"].values():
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
    db: Database = app["db"]
    lib: Library = app["lib"]
    _seed(app)
    app["auth"].bootstrap()
    if cfg.have_ffmpeg():
        await app["caps"].probe(cfg.ffmpeg)
        for ch in app["channels"].values() if cfg.builtin_ident else ():
            key = "builtin_ident" if ch.slug == PRIMARY else f"builtin_ident:{ch.slug}"
            if db.meta_get(key) is not None:
                continue
            path = await ident.ensure_builtin_ident(cfg.ffmpeg, ch.broadcaster.logo_path, cfg.media_dir, ch.slug)
            if path:
                lib.add_record({"source": "local", "location": ident.rel_path(ch.slug),
                                "title": "Station ident (built-in)", "artist": ch.settings["channel"]["name"],
                                "duration": ident.SECONDS, "category": "ident", "status": "ok", "weight": 0.5,
                                "channels": ch.slug}, via="builtin")
                db.meta_set(key, "1")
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
                     asyncio.create_task(_audience_loop(app), name="audience")]


async def _cleanup(app: web.Application) -> None:
    log.info("shutting down")
    for t in app.get("bg", []):
        t.cancel()
    await asyncio.gather(*app.get("bg", []), return_exceptions=True)
    await app["lib"].jobs.cancel()
    await asyncio.gather(*(ch.broadcaster.stop() for ch in app["channels"].values()), return_exceptions=True)
    app["db"].close()


def create_app(cfg: Config | None = None, yt: YouTube | None = None) -> web.Application:
    cfg = cfg or Config.from_env()
    cfg.ensure_dirs()
    app = web.Application(middlewares=[security_headers, error_middleware, auth_middleware], client_max_size=32 * 1024 * 1024)
    db = open_db(cfg)
    base = Settings(db)
    yt = yt or YouTube(cookies_file=cfg.cookies_file, extra_opts=cfg.ytdlp_opts)
    views = {c["slug"]: ChannelSettings(base, c) for c in CHANNELS}
    settings = views[PRIMARY]
    lib = Library(db, settings, yt, cfg.media_dir, cfg.ffprobe, cfg.ffmpeg)
    caps = FFmpegCaps()                 # probed once, shared by every channel
    channels: dict[str, Channel] = {}
    for slug, view in views.items():
        sched = Scheduler(db, view, channel=slug)
        channels[slug] = Channel(slug, view, sched, Broadcaster(cfg, db, view, sched, lib, yt, slug=slug, caps=caps))

    def drop_everywhere(item_id: int) -> None:
        for ch in channels.values():
            ch.sched.drop_item(item_id)
    lib.on_unavailable = drop_everywhere   # a video found dead is pulled from every upcoming schedule
    primary = channels[PRIMARY]
    limiter = RateLimiter(db)
    auth = AuthService(db, cfg, limiter)
    oidc = Oidc(cfg, lambda: auth.secret)
    audience = Audience(db, cfg, base, channels, auth, limiter)
    for ch in channels.values():
        ch.broadcaster.audience = audience
    # "settings" / "sched" / "broadcaster" are the primary channel's, kept for single-channel callers
    app.update(cfg=cfg, db=db, settings=settings, yt=yt, lib=lib, channels=channels, caps=caps,
               sched=primary.sched, broadcaster=primary.broadcaster, drop_item=drop_everywhere,
               sysmon=SysMon(), started=time.time(), limiter=limiter, auth=auth, oidc=oidc, audience=audience)
    setup_routes(app)
    setup_admin_routes(app)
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
