"""AI curation endpoints: /api/ai/*. Session and CSRF come from the auth middleware. With no key or model configured
every one of them still answers (status says why it is off); only starting or resuming a job is refused."""
from __future__ import annotations

from aiohttp import web

from .curation.service import Curation
from .web import body

JOB = "/api/ai/jobs/{id:\\d+}"
CAND = "/api/ai/candidates/{id:\\d+}"


def _c(request: web.Request) -> Curation:
    return request.app["curation"]


async def ai_status(request: web.Request) -> web.Response:
    return web.json_response(_c(request).status())


async def ai_settings(request: web.Request) -> web.Response:
    d = await body(request)
    _c(request).set_model(str(d.get("model") or ""))
    return web.json_response(_c(request).status())


async def jobs_list(request: web.Request) -> web.Response:
    return web.json_response({"jobs": _c(request).jobs(), "status": _c(request).status()})


async def jobs_create(request: web.Request) -> web.Response:
    d = await body(request)
    job = _c(request).create(str(d.get("prompt") or ""), d.get("target", 50), d.get("library"), d.get("controls"))
    return web.json_response({"job": job}, status=202)


async def jobs_get(request: web.Request) -> web.Response:
    return web.json_response({"job": _c(request).job(request.match_info["id"])})


async def jobs_delete(request: web.Request) -> web.Response:
    _c(request).delete(request.match_info["id"])
    return web.json_response({"ok": True})


async def jobs_cancel(request: web.Request) -> web.Response:
    return web.json_response({"job": _c(request).cancel(request.match_info["id"])})


async def jobs_resume(request: web.Request) -> web.Response:
    d = await body(request) if request.can_read_body else {}
    return web.json_response({"job": _c(request).resume(request.match_info["id"], d.get("target"))}, status=202)


async def cands_list(request: web.Request) -> web.Response:
    q = request.query
    batch = int(q["batch"]) if q.get("batch") else None
    return web.json_response(_c(request).candidates(request.match_info["id"], q.get("status", ""), batch,
                                                    min(int(q.get("limit", 200)), 1000), int(q.get("offset", 0))))


async def cands_status(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"changed": _c(request).set_status(request.match_info["id"], d.get("ids"), str(d.get("status") or ""))})


async def jobs_approve_verified(request: web.Request) -> web.Response:
    return web.json_response({"approved": _c(request).approve_verified(request.match_info["id"])})


async def jobs_import(request: web.Request) -> web.Response:
    d = await body(request) if request.can_read_body else {}
    return web.json_response(_c(request).import_approved(request.match_info["id"], d.get("library"), d.get("ids")))


async def cand_patch(request: web.Request) -> web.Response:
    return web.json_response({"candidate": _c(request).update_candidate(request.match_info["id"], await body(request))})


async def cand_alternatives(request: web.Request) -> web.Response:
    return web.json_response({"alternatives": await _c(request).alternatives(request.match_info["id"])})


async def cand_replace(request: web.Request) -> web.Response:
    d = await body(request)
    return web.json_response({"candidate": await _c(request).replace_video(request.match_info["id"], str(d.get("video_id") or ""))})


def setup_curation_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/ai/status", ai_status)
    r.add_put("/api/ai/settings", ai_settings)
    r.add_get("/api/ai/jobs", jobs_list)
    r.add_post("/api/ai/jobs", jobs_create)
    r.add_get(JOB, jobs_get)
    r.add_delete(JOB, jobs_delete)
    r.add_post(JOB + "/cancel", jobs_cancel)
    r.add_post(JOB + "/resume", jobs_resume)
    r.add_get(JOB + "/candidates", cands_list)
    r.add_post(JOB + "/candidates/status", cands_status)
    r.add_post(JOB + "/approve-verified", jobs_approve_verified)
    r.add_post(JOB + "/import", jobs_import)
    r.add_patch(CAND, cand_patch)
    r.add_post(CAND + "/alternatives", cand_alternatives)
    r.add_post(CAND + "/replace", cand_replace)
