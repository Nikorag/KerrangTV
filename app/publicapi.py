"""The audience-facing endpoints: /i/<channel> (text-in page), /v/<poll> (vote page) and
/api/v1/public/*. Nothing here can reach an administrative function: handlers only call the
Audience service's viewer-side methods, and the session middleware never applies to this prefix."""
from __future__ import annotations

import asyncio
import functools
import logging
import re
import secrets
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from .audience import AudienceError
from .auth import client_ip
from .authweb import is_https

log = logging.getLogger("public")
PUBLIC_DIR = Path(__file__).parent / "public"
DEVICE_COOKIE = "kd"
MAX_BODY = 2048
ART_HOST = re.compile(r"https://i\.ytimg\.com/vi/[A-Za-z0-9_-]{6,20}/[A-Za-z0-9_.]+\.jpg")
SLUG = r"{slug:[a-z0-9_]{1,24}}"


def _fail(e: AudienceError) -> web.Response:
    out = {"error": str(e), "code": e.code, **e.extra}
    headers = {}
    if e.retry_after:
        out["retry_after"] = int(e.retry_after) + 1
        headers["Retry-After"] = str(int(e.retry_after) + 1)
    return web.json_response(out, status=e.status, headers=headers)


class Viewer:
    """Who is asking, as keyed hashes only: a device cookie (survives address changes) and the network address."""

    def __init__(self, request: web.Request) -> None:
        app = request.app
        auth = app["auth"]
        raw = request.cookies.get(DEVICE_COOKIE, "")
        self.fresh = not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", raw)
        self.cookie = secrets.token_urlsafe(18) if self.fresh else raw
        self.device = auth.mac("dev", self.cookie)
        self.ip = auth.mac("ip", client_ip(request, app["cfg"]))


def public(handler):
    """Wrap a viewer endpoint: per-viewer throttle, device cookie, audience errors as JSON."""
    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.Response:
        app = request.app
        v = Viewer(request)
        request["viewer"] = v
        per_min = int(app["audience"].acfg()["public_requests_per_minute"])
        wait = max(app["limiter"].hit(f"pub:d:{v.device}", per_min, 60), app["limiter"].hit(f"pub:n:{v.ip}", per_min * 6, 60))
        try:
            if wait:
                raise AudienceError("slow down a little", 429, "rate_limited", retry_after=wait)
            resp = await handler(request)
        except AudienceError as e:
            resp = _fail(e)
        resp.headers.setdefault("Cache-Control", "no-store")
        if v.fresh:
            resp.set_cookie(DEVICE_COOKIE, v.cookie, max_age=400 * 86400, httponly=True, samesite="Lax",
                            secure=is_https(request), path="/")
        return resp
    return wrapper


async def _json(request: web.Request) -> dict:
    if "json" not in request.headers.get("Content-Type", "").lower():
        raise AudienceError("send JSON (Content-Type: application/json)", 415, "bad_type")
    if (request.content_length or 0) > MAX_BODY:
        raise AudienceError("request too large", 413, "too_large")
    try:
        raw = await request.content.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise AudienceError("request too large", 413, "too_large")
        import json
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        raise AudienceError("request body must be JSON", 400, "bad_json") from e
    if not isinstance(data, dict):
        raise AudienceError("request body must be a JSON object", 400, "bad_json")
    return data


def _str(data: dict, key: str, limit: int = 600) -> str:
    v = data.get(key, "")
    if v is None:
        return ""
    if not isinstance(v, (str, int, float)) or isinstance(v, bool):
        raise AudienceError(f"{key} must be text", 422, "bad_type")
    return str(v)[:limit]


def _channel(request: web.Request) -> str:
    slug = request.match_info["slug"]
    request.app["audience"].channel(slug)               # 404 for unknown channels
    return slug


# ------------------------------------------------------------------ pages ----
async def page_interact(request: web.Request) -> web.StreamResponse:
    _channel(request)
    return web.FileResponse(PUBLIC_DIR / "phone.html", headers={"Cache-Control": "no-cache"})


async def page_vote(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(PUBLIC_DIR / "vote.html", headers={"Cache-Control": "no-cache"})


# -------------------------------------------------------------------- API ----
@public
async def api_info(request: web.Request) -> web.Response:
    aud = request.app["audience"]
    slug = _channel(request)
    ch = aud.channel(slug)
    cfg = aud.icfg(slug)
    poll = aud.active_poll(slug)
    return web.json_response({
        "slug": slug, "name": ch.settings["channel"]["name"], "number": ch.settings["channel"]["number"],
        "accent": cfg["ticker_color"], "enabled": aud.enabled(slug),
        "messages": {"enabled": bool(cfg["messages_enabled"]), "max_chars": int(cfg["message_max_chars"]),
                     "nick_max": int(cfg["nick_max_chars"]), "moderated": not cfg["auto_approve"]},
        "requests": {"enabled": bool(cfg["requests_enabled"])},
        "vote": {"open_token": poll["token"] if poll and poll["status"] == "open" else None},
    })


@public
async def api_message(request: web.Request) -> web.Response:
    aud, v = request.app["audience"], request["viewer"]
    slug = _channel(request)
    data = await _json(request)
    out = aud.submit_message(slug, _str(data, "nick", 100), _str(data, "message", 5000), v.device, v.ip)
    return web.json_response({"ok": True, "moderated": out["moderated"],
                              "message": "Message sent! It'll be on screen once the studio has had a look."
                              if out["moderated"] else "Message sent! Watch the screen."})


@public
async def api_tracks(request: web.Request) -> web.Response:
    aud = request.app["audience"]
    slug = _channel(request)
    if not aud.icfg(slug)["requests_enabled"]:
        raise AudienceError("requests are switched off on this channel", 403, "disabled")
    return web.json_response({"tracks": aud.search_tracks(slug, request.query.get("q", "")[:80])})


@public
async def api_request_song(request: web.Request) -> web.Response:
    aud, v = request.app["audience"], request["viewer"]
    slug = _channel(request)
    data = await _json(request)
    try:
        item_id = int(data.get("item_id") or "")
    except (TypeError, ValueError) as e:
        raise AudienceError("choose a track", 422, "bad_track") from e
    return web.json_response({"ok": True, **aud.request_song(slug, item_id, _str(data, "nick", 100), v.device, v.ip)})


@public
async def api_request_artist(request: web.Request) -> web.Response:
    aud, v = request.app["audience"], request["viewer"]
    slug = _channel(request)
    data = await _json(request)
    return web.json_response({"ok": True, **aud.request_artist(slug, _str(data, "artist", 200), _str(data, "nick", 100),
                                                               v.device, v.ip)})


@public
async def api_poll_get(request: web.Request) -> web.Response:
    aud, v = request.app["audience"], request["viewer"]
    p = aud.poll_by_token(request.match_info["token"])
    if not p:
        raise AudienceError("this vote is not available", 404, "no_poll")
    return web.json_response(aud.poll_public(p, v.device))


@public
async def api_poll_vote(request: web.Request) -> web.Response:
    aud, v = request.app["audience"], request["viewer"]
    data = await _json(request)
    try:
        pos = int(str(data["choice"])) if data.get("choice") is not None else -1
    except (TypeError, ValueError) as e:
        raise AudienceError("choose one of the songs", 422, "bad_choice") from e
    out = aud.cast_vote(request.match_info["token"], pos, v.device, v.ip)
    return web.json_response({"ok": True, **out})


# -------------------------------------------------------------- album art ----
_art_fail: dict[int, float] = {}
_art_locks: dict[int, asyncio.Lock] = {}


async def api_art(request: web.Request) -> web.StreamResponse:
    """The video's thumbnail, fetched by this server (never by the viewer's browser) and cached on disk."""
    app = request.app
    try:
        item_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPNotFound() from None
    item = app["db"].item(item_id)
    if not item or item["category"] != "music_video" or item["source"] == "system":
        raise web.HTTPNotFound()
    cache = app["cfg"].data_dir / "art"
    cache.mkdir(parents=True, exist_ok=True)
    path = cache / f"{item_id}.jpg"
    headers = {"Cache-Control": "public, max-age=86400"}
    if path.is_file():
        return web.FileResponse(path, headers=headers)
    url = item.get("thumbnail") or ""
    if not ART_HOST.fullmatch(url) or _art_fail.get(item_id, 0) > time.time():
        raise web.HTTPNotFound()
    async with _art_locks.setdefault(item_id, asyncio.Lock()):
        if not path.is_file():
            try:
                timeout = aiohttp.ClientTimeout(total=6)
                async with aiohttp.ClientSession(timeout=timeout) as s, s.get(url) as r:
                    data = await r.read() if r.status == 200 and r.content_type.startswith("image/") else b""
                if not data or len(data) > 2_000_000:
                    raise ValueError("no image")
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(data)
                tmp.replace(path)
            except Exception:  # noqa: BLE001
                _art_fail[item_id] = time.time() + 600           # do not hammer the source when it is unreachable
                raise web.HTTPNotFound() from None
    return web.FileResponse(path, headers=headers)


def setup_public_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/i/" + SLUG, page_interact)
    r.add_get("/v/{token:[A-Za-z0-9_-]{6,40}}", page_vote)
    p = "/api/v1/public"
    r.add_get(f"{p}/channels/{SLUG}", api_info)
    r.add_post(f"{p}/channels/{SLUG}/messages", api_message)
    r.add_get(f"{p}/channels/{SLUG}/tracks", api_tracks)
    r.add_post(f"{p}/channels/{SLUG}/requests/song", api_request_song)
    r.add_post(f"{p}/channels/{SLUG}/requests/artist", api_request_artist)
    r.add_get(p + "/polls/{token:[A-Za-z0-9_-]{6,40}}", api_poll_get)
    r.add_post(p + "/polls/{token:[A-Za-z0-9_-]{6,40}}/vote", api_poll_vote)
    r.add_get(p + "/art/{id:\\d+}", api_art)
