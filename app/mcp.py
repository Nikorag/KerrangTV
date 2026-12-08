"""An MCP (Model Context Protocol) endpoint at /mcp, so a local agent can do what the control room's AI curation can:
create a library, start a curation job from a description, review what it found, and import the approved tracks.

Streamable-HTTP transport, JSON-RPC over POST, no SDK. It is OFF unless MCP_TOKEN is set; every request must then carry
`Authorization: Bearer <token>`. The token is an administrator credential: it is not a session, so there is no CSRF and
no cookie. The tools call the same services as the web API, so every rule there (names only from the model, YouTube
decides the video id, nothing imported before approval) applies unchanged.
"""
from __future__ import annotations

import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlparse

from aiohttp import web

from . import __version__
from .catalogue import Catalogue, CatalogueError
from .curation.service import Curation, CurationError

log = logging.getLogger("mcp")
PROTOCOL = "2025-06-18"
KNOWN = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BODY = 256 * 1024
_str = {"type": "string"}
_int = {"type": "integer"}


class ToolError(Exception):
    """Shown to the agent as a tool result with isError set, so it can read the reason and adjust."""


# ---------------------------------------------------------------- helpers ---
def _cand(c: dict[str, Any]) -> dict[str, Any]:
    """A candidate as the agent needs to review it (no thumbnails, and the alternatives only counted)."""
    keys = ("id", "artist", "title", "year", "genre", "status", "confidence", "warnings", "found_title", "channel", "url", "duration")
    out = {k: c.get(k) for k in keys}
    out["alternatives"] = len(c.get("alternatives") or [])
    return out


def _job(j: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "kind", "prompt", "status", "target", "found", "library_id", "note", "error", "plan", "usage", "counts", "running", "params")
    out = {k: j.get(k) for k in keys if k in j}
    if isinstance(out.get("params"), dict):
        out["params"] = {k: v for k, v in out["params"].items() if k != "names"}     # the supplied list can be long
    return out


def _lib(c: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in c.items() if k not in ("artwork_url",)}


class Tools:
    """Each method is a tool; `SPEC` below describes them to the agent."""

    def __init__(self, cur: Curation, cat: Catalogue) -> None:
        self.cur, self.cat = cur, cat

    # -- libraries
    async def list_libraries(self, a: dict) -> Any:
        return {"libraries": [_lib(x) for x in self.cat.libraries()], "default": self.cat.default_id()}

    async def create_library(self, a: dict) -> Any:
        row = self.cat.create(str(a.get("name") or ""), description=str(a.get("description") or ""), genre=str(a.get("genre") or ""),
                              era=str(a.get("era") or ""))
        return {"library": _lib(row)}

    async def list_tracks(self, a: dict) -> Any:
        res = self.cat.tracks(a.get("library"), q=str(a.get("search") or ""), limit=min(int(a.get("limit") or 50), 200),
                              offset=int(a.get("offset") or 0), sort="artist")
        items = res.get("items") or res.get("tracks") or []
        return {"total": res.get("total"), "tracks": [{k: i.get(k) for k in ("id", "artist", "title", "year", "genre", "status")} for i in items]}

    # -- AI curation
    async def curation_status(self, a: dict) -> Any:
        return self.cur.status()

    async def start_curation(self, a: dict) -> Any:
        job = self.cur.create(str(a.get("prompt") or ""), a.get("target", 50), a.get("library"), a.get("controls"))
        return {"job": _job(job), "next": "poll get_curation_job until status is completed (or failed), then list_candidates"}

    async def submit_tracks(self, a: dict) -> Any:
        if a.get("job_id") not in (None, ""):
            job = self.cur.add_names(a["job_id"], a.get("tracks"))
        else:
            job = self.cur.create_from_names(a.get("tracks"), a.get("library"), a.get("controls"), str(a.get("description") or ""))
        return {"job": _job(job), "next": "poll get_curation_job until status is completed, then list_candidates"}

    async def list_curation_jobs(self, a: dict) -> Any:
        return {"jobs": [_job(j) for j in self.cur.jobs()]}

    async def get_curation_job(self, a: dict) -> Any:
        return {"job": _job(self.cur.job(a.get("job_id")))}

    async def cancel_curation(self, a: dict) -> Any:
        return {"job": _job(self.cur.cancel(a.get("job_id")))}

    async def resume_curation(self, a: dict) -> Any:
        return {"job": _job(self.cur.resume(a.get("job_id"), a.get("target")))}

    async def list_candidates(self, a: dict) -> Any:
        res = self.cur.candidates(a.get("job_id"), status=str(a.get("status") or ""), limit=min(int(a.get("limit") or 100), 200),
                                  offset=int(a.get("offset") or 0))
        return {"total": res["total"], "candidates": [_cand(c) for c in res["candidates"]]}

    async def set_candidate_status(self, a: dict) -> Any:
        status = str(a.get("status") or "")
        if status not in ("approved", "rejected", "proposed"):
            raise ToolError("status must be approved, rejected or proposed")
        return {"changed": self.cur.set_status(a.get("job_id"), a.get("ids"), status)}

    async def approve_verified(self, a: dict) -> Any:
        return {"approved": self.cur.approve_verified(a.get("job_id"))}

    async def edit_candidate(self, a: dict) -> Any:
        fields = {k: a[k] for k in ("artist", "title", "year", "genre") if k in a}
        return {"candidate": _cand(self.cur.update_candidate(a.get("candidate_id"), fields))}

    async def find_alternatives(self, a: dict) -> Any:
        alts = await self.cur.alternatives(a.get("candidate_id"))
        keep = ("video_id", "title", "channel", "duration", "confidence", "warnings", "url")
        return {"alternatives": [{k: x.get(k) for k in keep} for x in alts]}

    async def use_alternative(self, a: dict) -> Any:
        return {"candidate": _cand(await self.cur.replace_video(a.get("candidate_id"), str(a.get("video_id") or "")))}

    async def import_approved(self, a: dict) -> Any:
        return self.cur.import_approved(a.get("job_id"), a.get("library"), a.get("ids"))


_JOB = {"job_id": _int}
_REQ = ["job_id"]
SPEC: list[tuple[str, str, dict[str, Any], list[str]]] = [
    ("list_libraries", "List the libraries (id, slug, name, track count) and which is the default.", {}, []),
    ("create_library", "Create an empty library. Returns it, including its id and slug, to pass to start_curation.",
     {"name": _str, "description": _str, "genre": _str, "era": _str}, ["name"]),
    ("list_tracks", "List tracks already in a library (id or slug).", {"library": _str, "search": _str, "limit": _int, "offset": _int}, ["library"]),
    ("curation_status", "Whether AI curation is set up on the server (needs OPENAI_API_KEY and a model), and which model.", {}, []),
    ("start_curation",
     "Start a background job: the server's language model suggests tracks for the description, each is found on YouTube and scored. "
     "Nothing is added to a library yet. Poll get_curation_job, then review candidates and import.",
     {"prompt": {"type": "string", "description": "What the library should contain, e.g. 'UK pop 1995-2010, big radio hits'"},
      "target": {"type": "integer", "description": "How many tracks (1-500, default 50)"},
      "library": {"type": "string", "description": "Library id or slug to import into later (create it first)"},
      "controls": {"type": "object", "description": "Optional: eras[], genres[], exclude_artists[], max_per_artist (1-20), year_from, year_to"}},
     ["prompt"]),
    ("submit_tracks",
     "Curate WITHOUT the server's language model: you name the tracks, the server finds each on YouTube, scores the match and "
     "queues it for review, exactly like start_curation. No OpenAI key is needed. Use real songs you are confident exist; give "
     "artist and title (year and genre help). Up to 500 per job. Pass job_id to add more tracks to an earlier submit_tracks job "
     "that has finished. Note max_per_artist defaults to 3: raise it in controls if you want more by one artist.",
     {"tracks": {"type": "array", "items": {"type": "object", "properties": {"artist": _str, "title": _str, "year": _int, "genre": _str},
                                            "required": ["artist", "title"]}},
      "library": {"type": "string", "description": "Library id or slug to import into later (create it first)"},
      "description": {"type": "string", "description": "A label for the job"},
      "controls": {"type": "object", "description": "Optional: max_per_artist (1-20), exclude_artists[], year_from, year_to"},
      "job_id": {"type": "integer", "description": "Add to this existing submit_tracks job instead of starting one"}},
     ["tracks"]),
    ("list_curation_jobs", "Recent curation jobs, newest first.", {}, []),
    ("get_curation_job", "A job's progress: status (queued/running/completed/failed/cancelled/interrupted), found vs target, plan, token usage, "
     "and the number of candidates in each status.", _JOB, _REQ),
    ("cancel_curation", "Stop a running job at the next track; what it found is kept.", _JOB, _REQ),
    ("resume_curation", "Continue a cancelled, failed or interrupted job; give a larger target to ask for more.", {**_JOB, "target": _int}, _REQ),
    ("list_candidates", "The tracks a job found, best match first. status: proposed, approved, rejected, imported, duplicate. "
     "Check warnings and confidence; a candidate with warnings is a weak or alternative-version match.",
     {**_JOB, "status": _str, "limit": _int, "offset": _int}, _REQ),
    ("approve_verified", "Approve every proposed candidate with a good score and no warnings. Returns how many.", _JOB, _REQ),
    ("set_candidate_status", "Approve, reject or reset candidates by id.",
     {**_JOB, "ids": {"type": "array", "items": _int}, "status": {"type": "string", "enum": ["approved", "rejected", "proposed"]}},
     ["job_id", "ids", "status"]),
    ("edit_candidate", "Correct a candidate's artist, title, year or genre.",
     {"candidate_id": _int, "artist": _str, "title": _str, "year": _int, "genre": _str}, ["candidate_id"]),
    ("find_alternatives", "Search YouTube again for a candidate and list other videos to choose from.", {"candidate_id": _int}, ["candidate_id"]),
    ("use_alternative", "Switch a candidate to one of the videos find_alternatives listed.", {"candidate_id": _int, "video_id": _str},
     ["candidate_id", "video_id"]),
    ("import_approved", "Add the approved tracks to a library (default: the job's library) and start the availability check. "
     "This is the step that changes the library.",
     {**_JOB, "library": _str, "ids": {"type": "array", "items": _int}}, _REQ),
]


# ---------------------------------------------------------------- JSON-RPC --
def _ok(rid: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _err(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _text(data: Any, is_error: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": data if isinstance(data, str) else json.dumps(data, indent=1, default=str)}]}
    if is_error:
        out["isError"] = True
    return out


async def _call(tools: Tools, name: str, args: Any) -> dict[str, Any]:
    fn: Callable[[dict], Awaitable[Any]] | None = getattr(tools, name, None) if name in {s[0] for s in SPEC} else None
    if fn is None:
        raise KeyError(name)
    if not isinstance(args, dict):
        return _text("arguments must be an object", True)
    try:
        return _text(await fn(args))
    except (ToolError, CurationError, CatalogueError) as e:
        return _text(str(e), True)
    except (ValueError, TypeError) as e:
        return _text(f"bad arguments: {e}", True)
    except Exception as e:  # noqa: BLE001  - a YouTube or provider failure should reach the agent, not become a 500
        log.warning("mcp tool failed", extra={"tool": name, "error": type(e).__name__})
        return _text(f"{name} failed: {str(e)[:300] or type(e).__name__}", True)


async def _dispatch(tools: Tools, msg: Any) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _err(msg.get("id") if isinstance(msg, dict) else None, -32600, "invalid request")
    method, rid, params = msg["method"], msg.get("id"), msg.get("params") or {}
    if "id" not in msg:
        return None                                    # a notification (initialized, cancelled): nothing to answer
    if method == "initialize":
        want = params.get("protocolVersion") if isinstance(params, dict) else None
        return _ok(rid, {"protocolVersion": want if want in KNOWN else PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                         "serverInfo": {"name": "kerrang-tv", "version": __version__},
                         "instructions": "Build and curate music libraries. Typical flow: create_library, then submit_tracks with songs you name (or "
                                         "start_curation to have the server's own model suggest them), poll get_curation_job, "
                                         "list_candidates, approve_verified (and fix or reject the rest), import_approved."})
    if method == "ping":
        return _ok(rid, {})
    if method == "tools/list":
        return _ok(rid, {"tools": [{"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r}}
                                   for n, d, p, r in SPEC]})
    if method == "tools/call" and isinstance(params, dict):
        try:
            return _ok(rid, await _call(tools, str(params.get("name")), params.get("arguments") or {}))
        except KeyError:
            return _err(rid, -32602, f"unknown tool: {params.get('name')}")
    return _err(rid, -32601, f"method not found: {method}")


# ---------------------------------------------------------------- HTTP ------
def _allowed(request: web.Request) -> bool:
    """A browser page on another site must not be able to drive this (DNS rebinding): an Origin, if sent, has to be this host."""
    origin = request.headers.get("Origin")
    return not origin or urlparse(origin).netloc == request.host


async def mcp_endpoint(request: web.Request) -> web.Response:
    token: str = request.app["cfg"].mcp_token
    if not token:
        raise web.HTTPNotFound()
    supplied = request.headers.get("Authorization", "")
    supplied = supplied[7:].strip() if supplied.lower().startswith("bearer ") else ""
    if not supplied or not hmac.compare_digest(supplied.encode(), token.encode()):
        log.warning("mcp: bad token", extra={"client": request.remote})
        return web.json_response({"error": "a valid bearer token is required"}, status=401, headers={"WWW-Authenticate": "Bearer"})
    if not _allowed(request):
        return web.json_response({"error": "cross-origin request refused"}, status=403)
    if request.method != "POST":
        return web.Response(status=405, headers={"Allow": "POST"})     # no server-initiated stream
    if (request.content_length or 0) > MAX_BODY:
        return web.json_response(_err(None, -32600, "request too large"), status=413)
    try:
        data = json.loads(await request.read())
    except (ValueError, UnicodeDecodeError):
        return web.json_response(_err(None, -32700, "parse error"), status=400)
    tools = Tools(request.app["curation"], request.app["catalogue"])
    if isinstance(data, list):
        replies = [r for m in data if (r := await _dispatch(tools, m)) is not None]
        return web.json_response(replies) if replies else web.Response(status=202)
    reply = await _dispatch(tools, data)
    return web.json_response(reply) if reply is not None else web.Response(status=202)


def setup_mcp_routes(app: web.Application) -> None:
    app.router.add_route("*", "/mcp", mcp_endpoint)
