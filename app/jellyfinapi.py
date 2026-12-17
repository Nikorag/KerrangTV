"""Jellyfin endpoints: /api/jellyfin. Session and CSRF are enforced by the auth middleware (a new route is private by
default). Creating a Jellyfin channel is `POST /api/channels` with `kind: "jellyfin"` (see channelsapi.py)."""
from __future__ import annotations

from aiohttp import web

from .jellyfin import TAG_MODES, TYPES, JellyfinError, clean_source
from .web import body

P = "/api/jellyfin"


def _jf(request: web.Request):
    return request.app["jellyfin"]


def _need(request: web.Request):
    jf = _jf(request)
    if not jf.configured:
        raise JellyfinError("Jellyfin is not configured: set JELLYFIN_URL and JELLYFIN_API_KEY and restart", 400)
    return jf


async def _wrap(coro):
    try:
        return await coro
    except JellyfinError as e:
        return web.json_response({"error": str(e)}, status=e.status)


async def status(request: web.Request) -> web.Response:
    """Is Jellyfin set up, and does the key work? Never returns the key or any part of the URL but the host."""
    jf = _jf(request)
    out = {"configured": jf.configured, "host": jf.host, "tag_modes": list(TAG_MODES), "types": list(TYPES)}
    if jf.configured:
        try:
            out.update(ok=True, **await jf.info())
        except JellyfinError as e:
            out.update(ok=False, error=str(e))
    return web.json_response(out)


async def tags(request: web.Request) -> web.Response:
    async def go():
        return web.json_response({"tags": await _need(request).tags()})
    return await _wrap(go())


async def preview(request: web.Request) -> web.Response:
    """What a set of tags would play, before a channel is made: how many programmes, how many hours, a sample."""
    d = await body(request)
    src = clean_source(d)

    async def go():
        progs = await _need(request).fetch(src["tags"], src["tag_mode"], src["types"])
        return web.json_response({
            "source": src, "programmes": len(progs), "hours": round(sum(p.seconds for p in progs) / 3600, 1),
            "movies": sum(p.kind == "Movie" for p in progs), "episodes": sum(p.kind == "Episode" for p in progs),
            "sample": [f"{p.series + ' - ' if p.series else ''}{p.name}" for p in progs[:12]]})
    return await _wrap(go())


async def channel_set(request: web.Request) -> web.Response:
    """Point a Jellyfin channel at different tags (or the same ones): re-reads Jellyfin and re-plans its schedule."""
    d = await body(request)
    return web.json_response(await request.app["registry"].sync_jellyfin(request.match_info["slug"], d))


async def channel_sync(request: web.Request) -> web.Response:
    """Re-read the channel's tags now (it also happens by itself every half hour)."""
    return web.json_response(await request.app["registry"].sync_jellyfin(request.match_info["slug"]))


def setup_jellyfin_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(P, status)
    r.add_get(P + "/tags", tags)
    r.add_post(P + "/preview", preview)
    r.add_put("/api/channels/{slug:[a-z0-9_]+}/jellyfin", channel_set)
    r.add_post("/api/channels/{slug:[a-z0-9_]+}/jellyfin/sync", channel_sync)
