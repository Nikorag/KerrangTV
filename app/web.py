"""HTTP layer: IPTV endpoints, JSON API and the management UI."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from aiohttp import web

from . import __version__, iptv
from . import radio as radio_mod
from .audience import AudienceError
from .authweb import setup_auth_routes
from .publicapi import setup_public_routes
from .library import IngestError, norm_channels
from .catalogue import CatalogueError, resolve_library
from .channels import ChannelError, default_channel
from .curation.service import CurationError
from .styles import StyleError
from .jellyfin import JellyfinError
from .settings import CATEGORIES, CHANNEL_SECTIONS, GENRES, STATUSES
from .youtube import YouTubeError

log = logging.getLogger("web")
STATIC = Path(__file__).parent / "static"
PUBLIC = Path(__file__).parent / "public"
FONT = Path(__file__).parent / "assets" / "fonts" / "PressStart2P-Regular.ttf"


def channel(request: web.Request):
    """The channel a request is about: /stream/{slug}.ts, ?channel=slug, else the primary."""
    slug = request.match_info.get("slug") or request.query.get("channel")
    ch = request.app["channels"].get(slug) if slug else default_channel(request.app["channels"])
    if ch is None:
        raise web.HTTPNotFound(text=f"no such channel: {slug}")
    return ch


def base_url(request: web.Request) -> str:
    cfg = request.app["cfg"]
    if cfg.public_url:
        return cfg.public_url
    scheme = request.headers.get("X-Forwarded-Proto", request.scheme)
    host = request.headers.get("X-Forwarded-Host", request.host)
    return f"{scheme}://{host}"


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except AudienceError as e:
        return web.json_response({"error": str(e), "code": e.code, **e.extra}, status=e.status)
    except (ChannelError, CatalogueError, StyleError, CurationError, JellyfinError) as e:
        return web.json_response({"error": str(e)}, status=e.status)
    except (IngestError, ValueError) as e:
        return web.json_response({"error": str(e)}, status=400)
    except YouTubeError as e:
        return web.json_response({"error": f"YouTube: {e.status} - {e.detail}"}, status=502)
    except Exception:  # noqa: BLE001
        log.exception("unhandled error", extra={"path": request.path})
        return web.json_response({"error": "internal error"}, status=500)


async def body(request: web.Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError) as e:
        raise ValueError("request body must be JSON") from e
    if not isinstance(data, dict):
        raise ValueError("request body must be a JSON object")
    return data


# ---------------------------------------------------------------- IPTV ------
def _infos(request: web.Request) -> list[dict]:
    """Every channel, or just ?channel=slug, in channel-number order."""
    chans = request.app["channels"]
    picked = [channel(request)] if request.query.get("channel") else list(chans.values())
    return sorted((c.info() for c in picked if c.enabled), key=lambda i: int(i.get("number") or 0))


async def playlist(request: web.Request) -> web.Response:
    text = iptv.m3u(_infos(request), base_url(request), request.app["auth"].api_key)
    return web.Response(text=text, content_type="audio/x-mpegurl", charset="utf-8",
                        headers={"Cache-Control": "no-cache"})


async def radio_playlist(request: web.Request) -> web.Response:
    text = iptv.radio_m3u(_infos(request), base_url(request), request.app["auth"].api_key)
    return web.Response(text=text, content_type="audio/x-mpegurl", charset="utf-8", headers={"Cache-Control": "no-cache"})


async def epg(request: web.Request) -> web.Response:
    infos = _infos(request)
    programmes: dict[str, list[dict]] = {}
    for info in infos:
        if info.get("kind") == "jellyfin":     # a Jellyfin channel's guide lists what is really planned, title by title
            ch = request.app["channels"][info["slug"]]
            ch.sched.ensure()
            programmes[str(info["id"])] = [iptv.programme_entry(r) for r in ch.sched.guide(max(48, int(info.get("epg_hours") or 48)))]
    text = iptv.xmltv(infos, base_url(request), programmes=programmes)
    return web.Response(text=text, content_type="application/xml", charset="utf-8",
                        headers={"Cache-Control": "no-cache"})


async def logo(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(channel(request).broadcaster.logo_path, headers={"Cache-Control": "max-age=300"})


async def stream(request: web.Request) -> web.StreamResponse:
    headers = {"Content-Type": "video/mp2t", "Cache-Control": "no-cache, no-store", "Connection": "close",
               "Access-Control-Allow-Origin": "*"}
    ch = channel(request)                      # 404 for an unknown channel, HEAD included
    if not ch.enabled:
        raise web.HTTPNotFound(text="this channel is switched off")
    bc = ch.broadcaster
    if request.method == "HEAD":
        return web.Response(status=200, headers=headers)
    client = bc.add_client(request.remote or "?", request.headers.get("User-Agent", ""))
    if client is None:
        return web.Response(status=503, text="too many clients", headers={"Retry-After": "10"})
    resp = web.StreamResponse(status=200, headers=headers)
    try:
        await resp.prepare(request)
        while True:
            try:
                chunk = await asyncio.wait_for(client.q.get(), timeout=60)
            except TimeoutError:
                break                   # broadcaster produced nothing for a minute: let the player reconnect
            if chunk is None:
                break
            await resp.write(chunk)
            client.bytes += len(chunk)
    except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
        pass
    finally:
        bc.remove_client(client)
    return resp


async def radio(request: web.Request) -> web.StreamResponse:
    """Audio only: the AAC from the channel's own stream, as an internet-radio feed. Sends ICY now-playing text
    to players that ask for it (Icy-MetaData: 1)."""
    ch = channel(request)
    if not ch.enabled:
        raise web.HTTPNotFound(text="this channel is switched off")
    bc = ch.broadcaster
    icy = request.headers.get("Icy-MetaData") == "1"
    headers = {"Content-Type": "audio/aac", "Cache-Control": "no-cache, no-store", "Connection": "close",
               "Access-Control-Allow-Origin": "*", "icy-name": str(ch.info().get("name") or ch.slug)}
    if icy:
        headers["icy-metaint"] = str(radio_mod.ICY_INTERVAL)
    if request.method == "HEAD":
        return web.Response(status=200, headers=headers)
    client = bc.add_client(request.remote or "?", request.headers.get("User-Agent", ""), audio=True)
    if client is None:
        return web.Response(status=503, text="too many clients", headers={"Retry-After": "10"})
    mux = radio_mod.IcyMuxer() if icy else None
    resp = web.StreamResponse(status=200, headers=headers)
    try:
        await resp.prepare(request)
        while True:
            try:
                chunk = await asyncio.wait_for(client.q.get(), timeout=60)
            except TimeoutError:
                break
            if chunk is None:
                break
            if mux:
                cur = bc.current or {}
                chunk = mux.feed(chunk, " - ".join(x for x in (cur.get("artist"), cur.get("title")) if x))
            await resp.write(chunk)
            client.bytes += len(chunk)
    except (ConnectionResetError, ConnectionError, asyncio.CancelledError):
        pass
    finally:
        bc.remove_client(client)
    return resp


async def healthz(request: web.Request) -> web.Response:
    app = request.app
    st = {slug: ch.broadcaster.status() for slug, ch in app["channels"].items()}
    try:
        app["db"].one("SELECT 1")
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False
    ok = db_ok and all(x["healthy"] for x in st.values())
    busy = [x["state"] for x in st.values() if x["state"] != "idle"]
    return web.json_response({"status": "ok" if ok else "degraded", "db": db_ok, "stream": busy[0] if busy else "idle",
                              "clients": sum(x["clients"] for x in st.values()),
                              "channels": {slug: x["state"] for slug, x in st.items()},
                              "version": __version__}, status=200 if ok else 503)


# ---------------------------------------------------------------- API -------
def _channel_summary(request: web.Request) -> list[dict[str, Any]]:
    out = []
    for ch in request.app["channels"].values():
        info, np, st = ch.info(), ch.sched.now_playing(), ch.broadcaster.status()
        out.append({"slug": ch.slug, "name": info["name"], "number": info.get("number"),
                    "enabled": ch.enabled, "legacy": ch.legacy,
                    "state": st["state"], "healthy": st["healthy"], "clients": st["clients"],
                    "now_playing": {k: np[k] for k in ("artist", "title", "category")} if np else None,
                    "stream": iptv.keyed(base_url(request) + iptv.stream_path(info), request.app["auth"].api_key),
                    "radio": iptv.keyed(base_url(request) + iptv.radio_path(info), request.app["auth"].api_key), "logo": iptv.logo_url(info, base_url(request))})
    return sorted(out, key=lambda c: int(c["number"] or 0))


async def api_status(request: web.Request) -> web.Response:
    app = request.app
    ch = channel(request)
    sched, lib, bc = ch.sched, app["lib"], ch.broadcaster
    for c in app["channels"].values():
        c.sched.ensure()
    from urllib.parse import urlsplit
    key = app["auth"].api_key
    u = urlsplit(base_url(request))
    app["audience"].observe(u.scheme, u.netloc)          # last-resort QR base URL when none is configured
    return web.json_response({
        "now": time.time(), "version": __version__, "uptime": time.time() - app["started"],
        "channel": ch.slug, "channels": _channel_summary(request),
        "now_playing": sched.now_playing(), "upcoming": sched.upcoming(10), "counts": lib.counts(),
        "stream": bc.status(), "system": app["sysmon"].snapshot(), "checks": {**lib.check_state,
        "rate_limited_until": app["yt"].rate_limited_until if app["yt"].rate_limited_until > time.time() else None},
        "block": (sched.active_block(time.time()) or {}).get("name"),
        "urls": {"m3u": iptv.keyed(base_url(request) + "/playlist.m3u", key), "radio_m3u": iptv.keyed(base_url(request) + "/radio.m3u", key), "epg": iptv.keyed(base_url(request) + "/epg.xml", key),
                 "stream": iptv.keyed(base_url(request) + iptv.stream_path(ch.info()), key), "apikey": key},
        "ffmpeg": app["cfg"].have_ffmpeg(),
    })


async def api_items(request: web.Request) -> web.Response:
    qp = request.query
    lib_ref = qp.get("library", "")
    lib_id = None
    if lib_ref and lib_ref != "none":
        lib_id = resolve_library(request.app["db"], lib_ref)
        if lib_id is None:
            raise web.HTTPNotFound(text="no such library")
    res = request.app["lib"].list_items(
        q=qp.get("q", "").strip(), category=qp.get("category", ""), status=qp.get("status", ""),
        genre=qp.get("genre", ""), enabled=qp.get("enabled", ""), sort=qp.get("sort", "artist"),
        limit=min(int(qp.get("limit", 100)), 1000), offset=int(qp.get("offset", 0)),
        channel=channel(request).slug if qp.get("channel") else "", library=lib_id, unassigned=lib_ref == "none")
    return web.json_response(res)


async def api_item_add(request: web.Request) -> web.Response:
    data = await body(request)
    over = {k: data.get(k) for k in ("title", "artist", "year", "genre", "category", "weight", "channels", "library")}
    item, res = await request.app["lib"].add_youtube(str(data.get("url") or ""), over, via="url")
    for c in request.app["channels"].values():
        c.sched.ensure()
    return web.json_response({"result": res, "item": item}, status=201 if res == "added" else 200)


def _clean_patch(data: dict[str, Any], known: dict[str, str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in ("title", "artist", "genre"):
        if k in data:
            out[k] = str(data[k] or "").strip()[:300]
    if "genre" in out:
        out["genre"] = out["genre"].lower()
    if "category" in data:
        if data["category"] not in CATEGORIES:
            raise ValueError(f"category must be one of {', '.join(CATEGORIES)}")
        out["category"] = data["category"]
    if "year" in data:
        y = data["year"]
        out["year"] = int(y) if y not in (None, "") else None
        if out["year"] is not None and not 1900 < out["year"] < 2100:
            raise ValueError("year out of range")
    if "weight" in data:
        out["weight"] = float(data["weight"])
        if not 0 <= out["weight"] <= 100:
            raise ValueError("weight must be between 0 and 100")
    if "duration" in data:
        out["duration"] = float(data["duration"])
        if out["duration"] < 0:
            raise ValueError("duration must be positive")
    if "enabled" in data:
        out["enabled"] = 1 if data["enabled"] else 0
    if "channels" in data:
        out["channels"] = norm_channels(data["channels"], known)
    if data.get("status") in ("ok", "unchecked"):      # manual "mark as fine / recheck"
        out.update(status=data["status"], status_detail="", fail_count=0)
    return out


async def api_item_patch(request: web.Request) -> web.Response:
    app = request.app
    item_id = int(request.match_info["id"])
    if not app["db"].item(item_id):
        raise web.HTTPNotFound(text="no such item")
    patch = _clean_patch(await body(request), request.app["registry"].known())
    before = app["db"].item(item_id)
    app["db"].update_item(item_id, **patch)
    if patch.get("enabled") == 0 or patch.get("channels", before["channels"]) != before["channels"]:
        app["drop_item"](item_id)       # no longer allowed (everywhere, or on some channel): re-plan around it
    return web.json_response({"item": app["db"].item(item_id)})


async def api_item_delete(request: web.Request) -> web.Response:
    app = request.app
    item_id = int(request.match_info["id"])
    app["drop_item"](item_id)
    app["db"].delete_item(item_id)
    return web.json_response({"deleted": item_id})


async def api_items_bulk(request: web.Request) -> web.Response:
    app = request.app
    data = await body(request)
    ids = [int(i) for i in data.get("ids") or []]
    action = data.get("action")
    if not ids:
        raise ValueError("no items selected")
    if action == "delete":
        for i in ids:
            app["drop_item"](i)
            app["db"].delete_item(i)
    elif action == "check":
        return web.json_response({"job": app["lib"].start_check(ids)})
    elif action == "update":
        patch = _clean_patch(data.get("patch") or {}, request.app["registry"].known())
        if not patch:
            raise ValueError("nothing to update")
        for i in ids:
            app["db"].update_item(i, **patch)
            if patch.get("enabled") == 0 or "channels" in patch:
                app["drop_item"](i)
    else:
        raise ValueError("unknown action")
    return web.json_response({"ok": True, "count": len(ids)})


async def api_import(request: web.Request) -> web.Response:
    app = request.app
    kind = request.match_info["kind"]
    data = await body(request)
    over = {k: data.get(k) for k in ("genre", "category", "weight", "year", "artist", "channels", "library")}
    lib = app["lib"]
    if data.get("library") not in (None, "") and resolve_library(app["db"], data["library"]) is None:
        raise ValueError(f"no such library: {data['library']}")
    if kind == "urls":
        job = lib.import_urls(str(data.get("text") or ""), over)
    elif kind == "playlist":
        job = lib.import_playlist(str(data.get("url") or ""), over)
    elif kind == "manifest":
        job = lib.import_manifest(str(data.get("text") or ""), str(data.get("format") or "auto"), library=data.get("library"))
    elif kind == "local":
        return web.json_response({"result": await lib.scan_local(str(data.get("category") or "ident"))})
    else:
        raise web.HTTPNotFound()
    return web.json_response({"job": job}, status=202)


async def api_job(request: web.Request) -> web.Response:
    job = request.app["lib"].jobs.jobs.get(request.match_info["id"])
    if not job:
        raise web.HTTPNotFound(text="no such job")
    return web.json_response({"job": job})


async def api_search(request: web.Request) -> web.Response:
    q = request.query.get("q", "").strip()
    if not q:
        raise ValueError("missing search query")
    app = request.app
    results = await app["yt"].search(q, int(request.query.get("limit", 12)))
    for r in results:
        r["in_library"] = bool(app["db"].item_by_video(r["video_id"]))
    return web.json_response({"results": results})


async def api_stills_get(request: web.Request) -> web.Response:
    return web.json_response(request.app["lib"].stills())


async def api_stills_scan(request: web.Request) -> web.Response:
    data = await body(request) if request.can_read_body else {}
    scope = "all" if data.get("scope") == "all" else "unscanned"
    ids = data.get("ids")
    if ids is not None:
        ids = [int(i) for i in ids]
    return web.json_response({"job": request.app["lib"].start_still_scan(ids, scope)}, status=202)


async def api_stills_keep(request: web.Request) -> web.Response:
    data = await body(request)
    ids = [int(i) for i in data.get("ids") or []]
    request.app["lib"].keep_stills(ids)
    return web.json_response({"ok": True, "count": len(ids)})


async def api_check(request: web.Request) -> web.Response:
    app = request.app
    data = await body(request) if request.can_read_body else {}
    scope = data.get("scope", "due")
    if scope == "problem":
        ids = [r["id"] for r in app["db"].q("SELECT id FROM items WHERE status NOT IN ('ok','unchecked') AND source NOT IN ('system','jellyfin') LIMIT 200")]
        job = app["lib"].start_check(ids)
    elif scope == "all":
        ids = [r["id"] for r in app["db"].q("SELECT id FROM items WHERE source NOT IN ('system','jellyfin') ORDER BY last_checked IS NOT NULL, last_checked")]
        job = app["lib"].start_check(ids)
    else:
        job = app["lib"].start_check(None, int(data.get("limit") or 25))
    return web.json_response({"job": job}, status=202)


async def api_schedule(request: web.Request) -> web.Response:
    sched = channel(request).sched
    sched.ensure()
    return web.json_response({"now": time.time(), "channel": sched.channel, "now_playing": sched.now_playing(),
                              "upcoming": sched.upcoming(int(request.query.get("upcoming", 30))),
                              "history": sched.history(int(request.query.get("history", 60)))})


async def api_skip(request: web.Request) -> web.Response:
    channel(request).broadcaster.skip()
    return web.json_response({"ok": True})


async def api_rebuild(request: web.Request) -> web.Response:
    channel(request).sched.rebuild()
    return web.json_response({"ok": True})


async def api_settings_get(request: web.Request) -> web.Response:
    ch = channel(request)
    facets = request.app["lib"].facets()
    facets["genres"] = sorted(set(GENRES) | set(facets["genres"]))
    return web.json_response({"settings": ch.settings.all(), "channel": ch.slug,
                              "meta": {"categories": CATEGORIES, "statuses": STATUSES, **facets,
                                       "channels": [{"slug": c.slug, "name": c.settings["channel"]["name"], "enabled": c.enabled, "kind": c.kind}
                                                    for c in request.app["channels"].values()],
                                       "per_channel_sections": list(CHANNEL_SECTIONS)}})


async def api_settings_put(request: web.Request) -> web.Response:
    app = request.app
    ch = channel(request)
    patch = await body(request)
    new_id = str((patch.get("channel") or {}).get("id") or "").strip() if isinstance(patch.get("channel"), dict) else ""
    if new_id and any(c is not ch and c.settings["channel"]["id"] == new_id for c in app["channels"].values()):
        raise ValueError("channel.id is already used by another channel")
    new = ch.settings.update(patch)
    if "schedule" in patch:
        ch.sched.rebuild()
    return web.json_response({"settings": new})


async def api_logo_upload(request: web.Request) -> web.Response:
    """Accept a PNG (or anything ffmpeg can decode, e.g. SVG on builds with
    librsvg) and store it as a normalised transparent PNG."""
    app = request.app
    data = await request.read()
    if not data or len(data) > 8 * 1024 * 1024:
        raise ValueError("logo must be between 1 byte and 8 MB")
    dest = channel(request).broadcaster.custom_logo_path
    tmp_in = app["cfg"].data_dir / "logo.upload"
    tmp_out = app["cfg"].data_dir / "logo.new.png"
    tmp_in.write_bytes(data)
    try:
        p = await asyncio.create_subprocess_exec(
            app["cfg"].ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp_in),
            "-vf", "scale='min(1000,iw)':-1,format=rgba", "-frames:v", "1", "-f", "image2", "-c:v", "png", str(tmp_out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), 30)
        if p.returncode != 0 or not tmp_out.is_file():
            raise ValueError("could not read that image - upload a transparent PNG "
                             f"({err.decode('utf-8', 'replace').strip()[-120:]})")
        tmp_out.replace(dest)
    finally:
        tmp_in.unlink(missing_ok=True)
        tmp_out.unlink(missing_ok=True)
    return web.json_response({"ok": True})


async def api_logo_reset(request: web.Request) -> web.Response:
    ch = channel(request)
    ch.broadcaster.custom_logo_path.unlink(missing_ok=True)
    if ch.kind == "jellyfin":
        await request.app["registry"].ensure_logo(ch)      # never fall back to another channel's logo
    return web.json_response({"ok": True})


async def api_export(request: web.Request) -> web.Response:
    data = request.app["lib"].export()
    return web.Response(text=json.dumps(data, indent=1, ensure_ascii=False), content_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="kerrang-library.json"'})


async def index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


ICONS = {"/favicon.ico": ("favicon.ico", "image/x-icon"), "/favicon.svg": ("favicon.svg", "image/svg+xml"),
         "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png")}


def _icon(path: str):
    name, ctype = ICONS[path]
    async def handler(request: web.Request) -> web.StreamResponse:
        return web.FileResponse(Path(__file__).parent / "assets" / name,
                                headers={"Content-Type": ctype, "Cache-Control": "public, max-age=86400"})
    return handler


async def pixel_font(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(FONT, headers={"Cache-Control": "public, max-age=86400"})


def setup_routes(app: web.Application) -> None:
    r = app.router
    setup_auth_routes(app)
    setup_public_routes(app)
    r.add_get("/", index)
    r.add_get("/playlist.m3u", playlist)
    r.add_get("/epg.xml", epg)
    r.add_get("/logo.png", logo)
    r.add_get("/logo/{slug:[a-z0-9_]+}.png", logo)
    r.add_get("/radio.aac", radio)           # audio-only feed of each channel
    r.add_get("/radio/{slug:[a-z0-9_]+}.aac", radio)
    r.add_get("/radio.m3u", radio_playlist)
    r.add_get("/stream.ts", stream)          # add_get also answers HEAD
    r.add_get("/stream", stream)
    r.add_get("/stream/{slug:[a-z0-9_]+}.ts", stream)
    r.add_get("/stream/{slug:[a-z0-9_]+}", stream)
    r.add_get("/healthz", healthz)
    r.add_get("/api/status", api_status)
    r.add_get("/api/items", api_items)
    r.add_post("/api/items", api_item_add)
    r.add_post("/api/items/bulk", api_items_bulk)
    r.add_patch("/api/items/{id:\\d+}", api_item_patch)
    r.add_delete("/api/items/{id:\\d+}", api_item_delete)
    r.add_post("/api/import/{kind}", api_import)
    r.add_get("/api/jobs/{id}", api_job)
    r.add_get("/api/search", api_search)
    r.add_post("/api/check", api_check)
    r.add_get("/api/stills", api_stills_get)
    r.add_post("/api/stills/scan", api_stills_scan)
    r.add_post("/api/stills/keep", api_stills_keep)
    r.add_get("/api/schedule", api_schedule)
    r.add_post("/api/schedule/skip", api_skip)
    r.add_post("/api/schedule/rebuild", api_rebuild)
    r.add_get("/api/settings", api_settings_get)
    r.add_put("/api/settings", api_settings_put)
    r.add_post("/api/logo", api_logo_upload)
    r.add_delete("/api/logo", api_logo_reset)
    r.add_get("/api/export", api_export)
    for icon in ICONS:
        r.add_get(icon, _icon(icon))
    r.add_static("/static/", STATIC)
    r.add_static("/p/", PUBLIC)
    r.add_get("/p/PressStart2P.ttf", pixel_font)
