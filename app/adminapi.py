"""Administrator endpoints for the Audience Interaction section: /api/v1/admin/audience/*.
Everything here requires a session (and a CSRF token for changes) via the auth middleware."""
from __future__ import annotations

import time

from aiohttp import web

from . import qr
from .audience import AudienceError
from .web import body, channel

P = "/api/v1/admin/audience"


def _aud(request: web.Request):
    return request.app["audience"]


def _by(request: web.Request) -> str:
    s = request.get("session")
    return s["username"] if s else ""


def _opt_channel(request: web.Request) -> str | None:
    return channel(request).slug if request.query.get("channel") else None


def _fail(e: AudienceError) -> web.Response:
    return web.json_response({"error": str(e), "code": e.code, **e.extra}, status=e.status)


def admin(handler):
    async def wrapper(request: web.Request) -> web.Response:
        try:
            return await handler(request)
        except AudienceError as e:
            return _fail(e)
    wrapper.__name__ = handler.__name__
    return wrapper


def _qr_state(aud, slug: str) -> dict:
    cfg = aud.icfg(slug)
    url = aud.interaction_url(slug)
    out = {"enabled": bool(cfg["qr_enabled"]), "url": url, "active": bool(cfg["qr_enabled"] and url), "corner": cfg["qr_corner"]}
    if url:
        out["modules"] = qr.modules(url)
        out["pixels"] = qr.png_size(url, int(cfg["qr_module_px"]))
        out["png"] = f"/api/v1/admin/audience/qr/{slug}.png"
    return out


@admin
async def overview(request: web.Request) -> web.Response:
    aud = _aud(request)
    now = time.time()
    warnings = []
    base = aud.base_url()
    src = aud.base_source()
    if not base:
        warnings.append("No public address is known, so QR codes and voting are switched off. Set the public base URL "
                        "(Broadcast Graphics tab, AUDIENCE_PUBLIC_URL or PUBLIC_URL).")
    elif src == "observed":
        warnings.append(f"Using the address you opened this page on ({base}) because no public base URL is configured. "
                        "Set one so the QR codes keep working for viewers away from this network.")
    elif base.startswith("http://") and not request.app["cfg"].public_url.startswith("http://192.") \
            and not base.split("//")[1].startswith(("10.", "192.168.", "172.")):
        warnings.append("The public base URL is plain http: phones on mobile data may not reach it, and browsers warn on forms. "
                        "Prefer https (a reverse proxy or Cloudflare Tunnel).")
    channels = {}
    for slug, ch in request.app["channels"].items():
        cfg = ch.settings["interaction"]
        active = aud.active_poll(slug)
        nxt = aud.next_poll_at(slug)
        channels[slug] = {
            "enabled": aud.enabled(slug),
            "name": ch.settings["channel"]["name"], "viewers": len(getattr(ch.broadcaster, "clients", ())),
            "qr": _qr_state(aud, slug),
            "voting": {"enabled": bool(cfg["vote_enabled"]), "active": aud.poll_admin(active) if active else None,
                       "next_at": nxt, "next_in": max(0, nxt - now) if nxt else None},
            "messages": {"enabled": bool(cfg["messages_enabled"]), "auto_approve": bool(cfg["auto_approve"]),
                         **aud.messages(slug, limit=0)["counts"]},
            "requests": {"enabled": bool(cfg["requests_enabled"]), **aud.requests(slug, limit=0)["counts"]},
        }
    return web.json_response({"base_url": base, "base_source": src, "warnings": warnings, "channels": channels,
                              "stats": aud.stats(_opt_channel(request))})


@admin
async def set_enabled(request: web.Request) -> web.Response:
    """Master switch for audience participation: one channel (`channel`) or all of them (omitted)."""
    aud = _aud(request)
    data = await body(request)
    if not isinstance(data.get("enabled"), bool):
        raise ValueError("enabled must be true or false")
    slug = str(data["channel"]) if data.get("channel") else None
    if slug:
        aud.channel(slug)
    slugs = aud.set_enabled(slug, data["enabled"])
    return web.json_response({"enabled": data["enabled"], "channels": slugs})


@admin
async def polls_list(request: web.Request) -> web.Response:
    aud = _aud(request)
    return web.json_response({"polls": aud.polls(_opt_channel(request), request.query.get("status") or None,
                                                 min(int(request.query.get("limit", 30)), 200))})


@admin
async def polls_create(request: web.Request) -> web.Response:
    aud = _aud(request)
    data = await body(request)
    slug = str(data.get("channel") or channel(request).slug)
    ids = data.get("item_ids")
    if ids is not None and (not isinstance(ids, list) or any(not isinstance(i, int) or isinstance(i, bool) for i in ids)):
        raise ValueError("item_ids must be a list of track ids")
    p = aud.create_poll(slug, source="manual", ident=bool(data.get("ident", True)),
                        duration=float(data["duration"]) if data.get("duration") else None,
                        min_votes=int(data["min_votes"]) if data.get("min_votes") else None,
                        show_results=data.get("show_results"), item_ids=ids)
    return web.json_response({"poll": aud.poll_admin(p)}, status=201)


@admin
async def polls_close(request: web.Request) -> web.Response:
    aud = _aud(request)
    return web.json_response({"poll": aud.poll_admin(aud.close_poll(int(request.match_info["id"])))})


@admin
async def polls_cancel(request: web.Request) -> web.Response:
    aud = _aud(request)
    return web.json_response({"poll": aud.poll_admin(aud.cancel_poll(int(request.match_info["id"])))})


@admin
async def polls_candidates(request: web.Request) -> web.Response:
    """Search the channel's eligible tracks, for hand-picking a poll."""
    aud = _aud(request)
    slug = channel(request).slug
    return web.json_response({"tracks": aud.search_tracks(slug, request.query.get("q", ""), 12)})


@admin
async def messages_list(request: web.Request) -> web.Response:
    aud = _aud(request)
    return web.json_response(aud.messages(_opt_channel(request), request.query.get("status") or None,
                                          min(int(request.query.get("limit", 100)), 500), int(request.query.get("offset", 0))))


@admin
async def messages_moderate(request: web.Request) -> web.Response:
    aud = _aud(request)
    data = await body(request)
    ids = data.get("ids")
    if not isinstance(ids, list) or not ids or any(not isinstance(i, int) or isinstance(i, bool) for i in ids):
        raise ValueError("ids must be a list of message ids")
    return web.json_response({"changed": aud.moderate(ids, str(data.get("status", "")), _by(request))})


@admin
async def messages_block(request: web.Request) -> web.Response:
    aud = _aud(request)
    data = await body(request)
    bid = aud.block_message_sender(int(request.match_info["id"]), str(data.get("kind", "nick")))
    return web.json_response({"block": bid})


@admin
async def blocks_list(request: web.Request) -> web.Response:
    return web.json_response({"blocks": _aud(request).blocks()})


@admin
async def blocks_add(request: web.Request) -> web.Response:
    data = await body(request)
    bid = _aud(request).block("nick", str(data.get("nick", "")), str(data.get("note", "")))
    return web.json_response({"block": bid}, status=201)


@admin
async def blocks_delete(request: web.Request) -> web.Response:
    _aud(request).unblock(int(request.match_info["id"]))
    return web.json_response({"ok": True})


@admin
async def requests_list(request: web.Request) -> web.Response:
    aud = _aud(request)
    return web.json_response(aud.requests(_opt_channel(request), request.query.get("status") or None,
                                          min(int(request.query.get("limit", 200)), 1000)))


@admin
async def requests_action(request: web.Request) -> web.Response:
    aud = _aud(request)
    data = await body(request) if request.can_read_body else {}
    row = aud.moderate_request(int(request.match_info["id"]), request.match_info["action"], _by(request),
                               artist=str(data["artist"]) if data.get("artist") else None)
    return web.json_response({"request": {k: row[k] for k in ("id", "status", "priority", "matched_artist")}})


@admin
async def stats(request: web.Request) -> web.Response:
    return web.json_response(_aud(request).stats(_opt_channel(request)))


@admin
async def qr_interaction(request: web.Request) -> web.Response:
    aud = _aud(request)
    slug = request.match_info["slug"]
    aud.channel(slug)
    url = aud.interaction_url(slug)
    if not url:
        raise web.HTTPNotFound(text="no public URL configured")
    return web.Response(body=qr.png(url, 6), content_type="image/png", headers={"Cache-Control": "no-store"})


@admin
async def qr_poll(request: web.Request) -> web.Response:
    aud = _aud(request)
    p = aud.poll(int(request.match_info["id"]))
    url = aud.vote_url(p["token"])
    if not url:
        raise web.HTTPNotFound(text="no public URL configured")
    return web.Response(body=qr.png(url, 6), content_type="image/png", headers={"Cache-Control": "no-store"})


def setup_admin_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(P, overview)
    r.add_post(P + "/enabled", set_enabled)
    r.add_get(P + "/polls", polls_list)
    r.add_post(P + "/polls", polls_create)
    r.add_get(P + "/polls/candidates", polls_candidates)
    r.add_post(P + "/polls/{id:\\d+}/close", polls_close)
    r.add_post(P + "/polls/{id:\\d+}/cancel", polls_cancel)
    r.add_get(P + "/messages", messages_list)
    r.add_post(P + "/messages/moderate", messages_moderate)
    r.add_post(P + "/messages/{id:\\d+}/block", messages_block)
    r.add_get(P + "/blocks", blocks_list)
    r.add_post(P + "/blocks", blocks_add)
    r.add_delete(P + "/blocks/{id:\\d+}", blocks_delete)
    r.add_get(P + "/requests", requests_list)
    r.add_post(P + "/requests/{id:\\d+}/{action:approve|reject|remove|prioritise|deprioritise}", requests_action)
    r.add_get(P + "/stats", stats)
    r.add_get(P + "/qr/{slug:[a-z0-9_]+}.png", qr_interaction)
    r.add_get(P + "/qr/poll/{id:\\d+}.png", qr_poll)
