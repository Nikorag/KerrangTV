"""Channel management endpoints: /api/channels. Session and CSRF are enforced by the auth middleware."""
from __future__ import annotations

from typing import Any

from aiohttp import web

from .web import body

P = "/api/channels"


def _reg(request: web.Request):
    return request.app["registry"]


def _int_or_none(v: Any) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(v)
    except (TypeError, ValueError) as e:
        raise ValueError("channel number must be a whole number") from e


async def channels_list(request: web.Request) -> web.Response:
    reg = _reg(request)
    rows = [reg.describe(r) for r in reg.store.rows()]
    rows.sort(key=lambda c: (c["archived"], int(c["number"] or 0), c["slug"]))
    return web.json_response({"channels": rows})


async def channels_create(request: web.Request) -> web.Response:
    d = await body(request)
    row = await _reg(request).create(
        name=str(d.get("name") or ""), slug=str(d.get("slug") or ""), number=_int_or_none(d.get("number")),
        description=str(d.get("description") or ""), source=str(d.get("copy_of") or ""),
        enabled=bool(d.get("enabled", True)), libraries=d.get("libraries"), kind=str(d.get("kind") or "music"),
        jellyfin=d.get("jellyfin"))
    return web.json_response({"channel": row}, status=201)


async def channels_update(request: web.Request) -> web.Response:
    d = await body(request)
    if "number" in d:
        d["number"] = _int_or_none(d["number"])
        if d["number"] is None:
            raise ValueError("channel number must be a whole number")
    return web.json_response({"channel": _reg(request).update(request.match_info["slug"], d)})


async def channels_duplicate(request: web.Request) -> web.Response:
    d = await body(request)
    row = await _reg(request).create(
        name=str(d.get("name") or ""), slug=str(d.get("slug") or ""), number=_int_or_none(d.get("number")),
        description=str(d.get("description") or ""), source=request.match_info["slug"], libraries=d.get("libraries"),
        jellyfin=d.get("jellyfin"))
    return web.json_response({"channel": row}, status=201)


async def channels_archive(request: web.Request) -> web.Response:
    return web.json_response({"channel": await _reg(request).archive(request.match_info["slug"])})


async def channels_restore(request: web.Request) -> web.Response:
    return web.json_response({"channel": await _reg(request).restore(request.match_info["slug"])})


async def channels_delete(request: web.Request) -> web.Response:
    q = request.query
    await _reg(request).delete(request.match_info["slug"], confirm=q.get("confirm", ""), force=q.get("force") == "1")
    return web.json_response({"ok": True})


def setup_channel_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(P, channels_list)
    r.add_post(P, channels_create)
    r.add_patch(P + "/{slug:[a-z0-9_]+}", channels_update)
    r.add_post(P + "/{slug:[a-z0-9_]+}/duplicate", channels_duplicate)
    r.add_post(P + "/{slug:[a-z0-9_]+}/archive", channels_archive)
    r.add_post(P + "/{slug:[a-z0-9_]+}/restore", channels_restore)
    r.add_delete(P + "/{slug:[a-z0-9_]+}", channels_delete)
