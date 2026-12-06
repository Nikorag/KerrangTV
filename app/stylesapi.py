"""Programming style endpoints: /api/styles and a channel's style. Session and CSRF come from the auth middleware."""
from __future__ import annotations

from aiohttp import web

from .styles import Styles
from .web import body

P = "/api/styles"
SID = "{id:\\d+}"
CH = "/api/channels/{slug:[a-z0-9_]+}/style"


def _st(request: web.Request) -> Styles:
    return request.app["styles"]


async def styles_list(request: web.Request) -> web.Response:
    return web.json_response({"styles": _st(request).listing()})


async def styles_create(request: web.Request) -> web.Response:
    d = await body(request)
    row = _st(request).create(str(d.get("name") or ""), str(d.get("description") or ""), d.get("config"),
                              from_channel=str(d.get("from_channel") or ""), from_style=d.get("from_style"))
    return web.json_response({"style": row}, status=201)


async def styles_get(request: web.Request) -> web.Response:
    return web.json_response({"style": _st(request).get(request.match_info["id"])})


async def styles_update(request: web.Request) -> web.Response:
    return web.json_response({"style": _st(request).update(request.match_info["id"], await body(request))})


async def styles_duplicate(request: web.Request) -> web.Response:
    d = await body(request) if request.can_read_body else {}
    return web.json_response({"style": _st(request).duplicate(request.match_info["id"], str(d.get("name") or ""))}, status=201)


async def styles_delete(request: web.Request) -> web.Response:
    _st(request).delete(request.match_info["id"])
    return web.json_response({"ok": True})


async def channel_style_get(request: web.Request) -> web.Response:
    return web.json_response(_st(request).channel_style(request.match_info["slug"]))


async def channel_style_put(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response(_st(request).assign(request.match_info["slug"], d.get("style"),
                                                 reset_overrides=bool(d.get("reset_overrides"))))


async def channel_style_reset(request: web.Request) -> web.Response:
    return web.json_response(_st(request).reset_overrides(request.match_info["slug"]))


def setup_style_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(P, styles_list)
    r.add_post(P, styles_create)
    r.add_get(P + "/" + SID, styles_get)
    r.add_patch(P + "/" + SID, styles_update)
    r.add_delete(P + "/" + SID, styles_delete)
    r.add_post(P + "/" + SID + "/duplicate", styles_duplicate)
    r.add_get(CH, channel_style_get)
    r.add_put(CH, channel_style_put)
    r.add_post(CH + "/reset", channel_style_reset)
