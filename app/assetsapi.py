"""Channel asset endpoints: /api/assets and /api/channels/{slug}/assets. Session and CSRF come from the auth middleware."""
from __future__ import annotations

from aiohttp import web

from .assets import Assets
from .web import body

CH = "/api/channels/{slug:[a-z0-9_]+}/assets"


def _a(request: web.Request) -> Assets:
    return request.app["assets"]


async def assets_list(request: web.Request) -> web.Response:
    q = request.query
    return web.json_response(_a(request).listing(
        category=q.get("category", ""), q=q.get("q", "").strip(), channel=q.get("channel", ""),
        unattached=q.get("unattached") == "1", limit=min(int(q.get("limit", 100)), 1000), offset=int(q.get("offset", 0))))


async def asset_channels_put(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"channels": _a(request).set_channels(int(request.match_info["id"]), d.get("channels"))})


async def channel_assets_get(request: web.Request) -> web.Response:
    return web.json_response(_a(request).listing(channel=request.match_info["slug"], category=request.query.get("category", ""),
                                                 limit=1000))


async def channel_assets_attach(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"attached": _a(request).attach(request.match_info["slug"], d.get("ids"))})


async def channel_assets_detach(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"detached": _a(request).detach(request.match_info["slug"], d.get("ids"))})


async def channel_assets_copy(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"attached": _a(request).copy_all(str(d.get("from") or ""), request.match_info["slug"])})


def setup_asset_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/assets", assets_list)
    r.add_put("/api/assets/{id:\\d+}/channels", asset_channels_put)
    r.add_get(CH, channel_assets_get)
    r.add_post(CH, channel_assets_attach)
    r.add_post(CH + "/detach", channel_assets_detach)
    r.add_post(CH + "/copy", channel_assets_copy)
