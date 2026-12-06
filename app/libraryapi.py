"""Library endpoints: /api/libraries and a channel's library assignment. Session and CSRF come from the auth middleware."""
from __future__ import annotations

from typing import Any

from aiohttp import web

from .catalogue import Catalogue, CatalogueError
from .web import body

P = "/api/libraries"
REF = "{ref:[A-Za-z0-9_-]+}"


def _cat(request: web.Request) -> Catalogue:
    return request.app["catalogue"]


def _jr(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status)


async def libs_list(request: web.Request) -> web.Response:
    c = _cat(request)
    return _jr({"libraries": c.libraries(), "default": c.default_id()})


async def libs_create(request: web.Request) -> web.Response:
    d = await body(request)
    row = _cat(request).create(str(d.get("name") or ""), description=str(d.get("description") or ""),
                               slug=str(d.get("slug") or ""), genre=str(d.get("genre") or ""),
                               era=str(d.get("era") or ""), artwork_url=str(d.get("artwork_url") or ""))
    return _jr({"library": row}, 201)


async def libs_import(request: web.Request) -> web.Response:
    d = await body(request)
    data = d.get("export", d)
    return _jr(_cat(request).import_(data, name=str(d.get("name") or ""), into=d.get("into")), 201)


async def libs_get(request: web.Request) -> web.Response:
    return _jr({"library": _cat(request).get(request.match_info["ref"])})


async def libs_update(request: web.Request) -> web.Response:
    return _jr({"library": _cat(request).update(request.match_info["ref"], await body(request))})


async def libs_duplicate(request: web.Request) -> web.Response:
    d = await body(request) if request.can_read_body else {}
    return _jr({"library": _cat(request).duplicate(request.match_info["ref"], str(d.get("name") or ""))}, 201)


async def libs_delete(request: web.Request) -> web.Response:
    _cat(request).delete(request.match_info["ref"], force=request.query.get("force") == "1")
    return _jr({"ok": True})


async def libs_tracks(request: web.Request) -> web.Response:
    q = request.query
    res = _cat(request).tracks(
        request.match_info["ref"], q=q.get("q", "").strip(), status=q.get("status", ""), genre=q.get("genre", ""),
        enabled=q.get("enabled", ""), sort=q.get("sort", "artist"), limit=min(int(q.get("limit", 100)), 1000),
        offset=int(q.get("offset", 0)))
    return _jr(res)


async def libs_tracks_add(request: web.Request) -> web.Response:
    d = await body(request)
    return _jr({"added": _cat(request).add_tracks(request.match_info["ref"], d.get("ids"))})


async def libs_tracks_remove(request: web.Request) -> web.Response:
    d = await body(request)
    return _jr({"removed": _cat(request).remove_tracks(request.match_info["ref"], d.get("ids"))})


async def libs_tracks_copy(request: web.Request) -> web.Response:
    d = await body(request)
    if d.get("to") in (None, ""):
        raise CatalogueError("say which library to copy to ('to')")
    return _jr({"added": _cat(request).copy_tracks(request.match_info["ref"], d["to"], d.get("ids"))})


async def libs_tracks_move(request: web.Request) -> web.Response:
    d = await body(request)
    if d.get("to") in (None, ""):
        raise CatalogueError("say which library to move to ('to')")
    return _jr({"added": _cat(request).move_tracks(request.match_info["ref"], d["to"], d.get("ids"))})


async def libs_stats(request: web.Request) -> web.Response:
    return _jr({"stats": _cat(request).stats(request.match_info["ref"])})


async def libs_duplicates(request: web.Request) -> web.Response:
    return _jr({"groups": _cat(request).duplicates(request.match_info["ref"])})


async def catalogue_duplicates(request: web.Request) -> web.Response:
    return _jr({"groups": _cat(request).duplicates()})


async def libs_export(request: web.Request) -> web.Response:
    data = _cat(request).export(request.match_info["ref"])
    slug = data["library"]["slug"]
    return web.json_response(data, headers={"Content-Disposition": f'attachment; filename="library-{slug}.json"'})


async def channel_libs_get(request: web.Request) -> web.Response:
    return _jr({"libraries": _cat(request).channel_libraries(request.match_info["slug"])})


async def channel_libs_put(request: web.Request) -> web.Response:
    d = await body(request)
    return _jr({"libraries": _cat(request).assign(request.match_info["slug"], d.get("libraries"))})


def setup_library_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(P, libs_list)
    r.add_post(P, libs_create)
    r.add_post(P + "/import", libs_import)
    r.add_get(P + "/" + REF, libs_get)
    r.add_patch(P + "/" + REF, libs_update)
    r.add_delete(P + "/" + REF, libs_delete)
    r.add_post(P + "/" + REF + "/duplicate", libs_duplicate)
    r.add_get(P + "/" + REF + "/tracks", libs_tracks)
    r.add_post(P + "/" + REF + "/tracks", libs_tracks_add)
    r.add_post(P + "/" + REF + "/tracks/remove", libs_tracks_remove)
    r.add_post(P + "/" + REF + "/tracks/copy", libs_tracks_copy)
    r.add_post(P + "/" + REF + "/tracks/move", libs_tracks_move)
    r.add_get(P + "/" + REF + "/stats", libs_stats)
    r.add_get(P + "/" + REF + "/duplicates", libs_duplicates)
    r.add_get(P + "/" + REF + "/export", libs_export)
    r.add_get("/api/catalogue/duplicates", catalogue_duplicates)
    r.add_get("/api/channels/{slug:[a-z0-9_]+}/libraries", channel_libs_get)
    r.add_put("/api/channels/{slug:[a-z0-9_]+}/libraries", channel_libs_put)
