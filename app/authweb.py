"""HTTP side of authentication: session middleware, CSRF, security headers and
the /api/auth endpoints."""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

from .auth import COOKIE, AuthError, AuthService, client_ip, is_private

log = logging.getLogger("auth")
PUBLIC_DIR = Path(__file__).parent / "public"

# Reachable without a session. Everything else - the control room, /api/*, /static/ - needs one.
OPEN_PATHS = {"/playlist.m3u", "/epg.xml", "/stream.ts", "/stream", "/healthz", "/logo.png",
              "/login", "/setup", "/api/auth/state", "/api/auth/login", "/api/auth/setup", "/favicon.ico"}
# Players cannot log in (streams, logos); /api/v1/public, /i/, /v/ and /p/ are the audience's.
OPEN_PREFIXES = ("/stream/", "/logo/", "/api/v1/public/", "/i/", "/v/", "/p/")
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
SESSION_KEY = web.AppKey("session", dict)


def is_feed(path: str) -> bool:
    """The endpoints IPTV players use. Open to sessions, but every request must carry ?apikey=."""
    return path in ("/playlist.m3u", "/epg.xml", "/stream.ts", "/stream") or path.startswith("/stream/")


def is_open(path: str) -> bool:
    return path in OPEN_PATHS or path.startswith(OPEN_PREFIXES)


def is_https(request: web.Request) -> bool:
    cfg = request.app["cfg"]
    if cfg.cookie_secure in ("true", "false"):
        return cfg.cookie_secure == "true"
    if request.scheme == "https":
        return True
    trusted = cfg.trust_proxy == "true" or (cfg.trust_proxy == "auto" and is_private(request.remote or ""))
    return trusted and request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


def _origin_ok(request: web.Request) -> bool:
    origin = request.headers.get("Origin")
    if not origin or origin == "null":
        return origin is None                  # "null" origins (sandboxed frames, file://) are refused
    host = urlparse(origin).netloc.lower()
    allowed = {request.host.lower()}
    fwd = request.headers.get("X-Forwarded-Host")
    if fwd and request.app["cfg"].trust_proxy != "false":
        allowed.add(fwd.split(",")[0].strip().lower())
    pub = request.app["cfg"].public_url
    if pub:
        allowed.add(urlparse(pub).netloc.lower())
    return host in allowed


def deny(request: web.Request, status: int, message: str, **extra) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


@web.middleware
async def auth_middleware(request: web.Request, handler):
    auth: AuthService = request.app["auth"]
    token = request.cookies.get(COOKIE)
    sess = auth.session(token) if token else None
    request["session"] = sess
    if is_feed(request.path) and not auth.api_key_ok(request.query.get("apikey", "")):
        return deny(request, 401, "a valid apikey query parameter is required")
    if is_open(request.path):
        return await handler(request)
    if request.method in UNSAFE and not _origin_ok(request):
        return deny(request, 403, "cross-origin request refused")
    if sess is None:
        if request.path.startswith("/api/"):
            return deny(request, 401, "authentication required", login="/setup" if not auth.user_count() else "/login")
        if request.method in ("GET", "HEAD") and (request.path == "/" or request.path == "/index.html"):
            raise web.HTTPFound("/login" if auth.user_count() else "/setup")
        return web.Response(status=401, text="authentication required")
    if request.method in UNSAFE:
        sent = request.headers.get("X-CSRF-Token", "")
        import hmac
        if not hmac.compare_digest(sent, sess["csrf"]):
            return deny(request, 403, "missing or invalid CSRF token")
    return await handler(request)


_ADMIN_CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
              "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
              "form-action 'self'")
_PUBLIC_CSP = ("default-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
               "font-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


@web.middleware
async def security_headers(request: web.Request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        resp = e
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "no-referrer")
    ctype = h.get("Content-Type", "")
    # FileResponse sets its type only when sent, so pages are recognised by path as well
    is_page = ctype.startswith("text/html") or request.path in ("/", "/login", "/setup") \
        or request.path.endswith(".html") or request.path.startswith(("/i/", "/v/"))
    if is_page:
        h.setdefault("X-Frame-Options", "DENY")
        public = request.path.startswith(("/i/", "/v/", "/p/", "/login", "/setup"))
        h.setdefault("Content-Security-Policy", _PUBLIC_CSP if public else _ADMIN_CSP)
    if request.path.startswith("/api/") or is_page:
        h.setdefault("Cache-Control", "no-store")
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


# ---------------------------------------------------------------- handlers ---
async def _json(request: web.Request) -> dict:
    if "json" not in request.headers.get("Content-Type", "").lower():
        raise AuthError("send JSON (Content-Type: application/json)", 415)
    try:
        data = await request.json()
    except ValueError as e:
        raise AuthError("request body must be JSON") from e
    if not isinstance(data, dict):
        raise AuthError("request body must be a JSON object")
    return data


def _set_cookie(request: web.Request, resp: web.Response, token: str) -> None:
    cfg = request.app["cfg"]
    resp.set_cookie(COOKIE, token, max_age=int(cfg.session_hours * 3600), httponly=True, samesite="Strict",
                    secure=is_https(request), path="/")


def _fail(e: AuthError) -> web.Response:
    headers = {"Retry-After": str(int(e.retry_after) + 1)} if e.retry_after else {}
    return web.json_response({"error": str(e), **({"retry_after": int(e.retry_after) + 1} if e.retry_after else {})},
                             status=e.status, headers=headers)


async def api_state(request: web.Request) -> web.Response:
    auth: AuthService = request.app["auth"]
    sess = request["session"]
    out = {"setup_required": auth.user_count() == 0, "authenticated": sess is not None,
           "password_min_length": request.app["cfg"].password_min_length}
    if sess:
        out.update(username=sess["username"], csrf=sess["csrf"], expires_at=sess["expires_at"])
    return web.json_response(out)


async def api_login(request: web.Request) -> web.Response:
    auth: AuthService = request.app["auth"]
    if not _origin_ok(request):
        return deny(request, 403, "cross-origin request refused")
    try:
        data = await _json(request)
        ip_hash = auth.mac("ip", client_ip(request, request.app["cfg"]))
        token, info = auth.login(str(data.get("username", "")), str(data.get("password", "")), ip_hash)
    except AuthError as e:
        return _fail(e)
    resp = web.json_response({"username": info["username"], "csrf": info["csrf"], "expires_at": info["expires_at"]})
    _set_cookie(request, resp, token)
    return resp


async def api_setup(request: web.Request) -> web.Response:
    auth: AuthService = request.app["auth"]
    if not _origin_ok(request):
        return deny(request, 403, "cross-origin request refused")
    try:
        data = await _json(request)
        ip = client_ip(request, request.app["cfg"])
        auth.setup(str(data.get("token", "")), str(data.get("username", "")), str(data.get("password", "")),
                   auth.mac("ip", ip))
        token, info = auth.login(str(data.get("username", "")), str(data.get("password", "")), auth.mac("ip", ip))
    except AuthError as e:
        return _fail(e)
    resp = web.json_response({"username": info["username"], "csrf": info["csrf"], "expires_at": info["expires_at"]})
    _set_cookie(request, resp, token)
    return resp


async def api_logout(request: web.Request) -> web.Response:
    request.app["auth"].logout(request.cookies.get(COOKIE))
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


async def api_password(request: web.Request) -> web.Response:
    auth: AuthService = request.app["auth"]
    sess = request["session"]
    try:
        data = await _json(request)
        if not auth.verify_user(sess["user_id"], str(data.get("current", ""))):
            raise AuthError("current password is wrong", 403)
        auth.set_password(sess["user_id"], str(data.get("new", "")), keep_session=request.cookies.get(COOKIE))
    except AuthError as e:
        return _fail(e)
    return web.json_response({"ok": True})


async def page_login(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(PUBLIC_DIR / "login.html")


def setup_auth_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/login", page_login)
    r.add_get("/setup", page_login)
    r.add_get("/api/auth/state", api_state)
    r.add_post("/api/auth/login", api_login)
    r.add_post("/api/auth/setup", api_setup)
    r.add_post("/api/auth/logout", api_logout)
    r.add_post("/api/auth/password", api_password)
