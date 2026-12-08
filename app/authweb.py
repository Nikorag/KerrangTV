"""HTTP side of authentication: session middleware, CSRF, security headers and
the /api/auth endpoints."""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlencode, urlparse

from aiohttp import web

from .auth import COOKIE, AuthError, AuthService, client_ip, is_private
from .oidc import COOKIE as OIDC_COOKIE, LOGIN_TTL, OidcError

log = logging.getLogger("auth")
PUBLIC_DIR = Path(__file__).parent / "public"

# Reachable without a session. Everything else - the control room, /api/*, /static/ - needs one.
OPEN_PATHS = {"/mcp", "/playlist.m3u", "/radio.m3u", "/radio.aac", "/epg.xml", "/stream.ts", "/stream", "/healthz", "/logo.png",
              "/login", "/setup", "/auth/oidc/login", "/auth/oidc/callback", "/api/auth/state", "/api/auth/login", "/api/auth/setup", "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png"}
# Players cannot log in (streams, logos); /api/v1/public, /i/, /v/ and /p/ are the audience's.
OPEN_PREFIXES = ("/stream/", "/radio/", "/logo/", "/api/v1/public/", "/i/", "/v/", "/p/")
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
SESSION_KEY = web.AppKey("session", dict)


def is_feed(path: str) -> bool:
    """The endpoints IPTV players use. Open to sessions, but every request must carry ?apikey=."""
    return path in ("/playlist.m3u", "/radio.m3u", "/radio.aac", "/epg.xml", "/stream.ts", "/stream") or path.startswith(("/stream/", "/radio/"))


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


_ADMIN_CSP = ("default-src 'self'; img-src 'self' data: blob: https://i.ytimg.com; style-src 'self' 'unsafe-inline'; "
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
    elif request.path.startswith(("/p/", "/static/")):
        # our own scripts and styles: always revalidate (they have ETags), so an upgrade is never half-applied
        h.setdefault("Cache-Control", "no-cache, max-age=0, must-revalidate")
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
    cfg, oidc = request.app["cfg"], request.app["oidc"]
    out = {"setup_required": auth.user_count() == 0 and not (oidc.enabled and cfg.oidc_only), "authenticated": sess is not None,
           "password_min_length": cfg.password_min_length,
           "password_login": not (oidc.enabled and cfg.oidc_only),
           "oidc": {"name": cfg.oidc_name, "url": "/auth/oidc/login"} if oidc.enabled else None}
    if sess:
        out.update(username=sess["username"], csrf=sess["csrf"], expires_at=sess["expires_at"],
                   sso=auth.is_sso(sess["user_id"]))
    return web.json_response(out)


def _password_login_off(request: web.Request) -> bool:
    return bool(request.app["oidc"].enabled and request.app["cfg"].oidc_only)


async def api_login(request: web.Request) -> web.Response:
    auth: AuthService = request.app["auth"]
    if not _origin_ok(request):
        return deny(request, 403, "cross-origin request refused")
    if _password_login_off(request):
        return deny(request, 403, "password sign-in is switched off: use single sign-on")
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
    if _password_login_off(request):
        return deny(request, 403, "password sign-in is switched off: use single sign-on")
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
        if auth.is_sso(sess["user_id"]):
            raise AuthError("this account signs in through single sign-on; change the password with your provider")
        data = await _json(request)
        if not auth.verify_user(sess["user_id"], str(data.get("current", ""))):
            raise AuthError("current password is wrong", 403)
        auth.set_password(sess["user_id"], str(data.get("new", "")), keep_session=request.cookies.get(COOKIE))
    except AuthError as e:
        return _fail(e)
    return web.json_response({"ok": True})


# ----------------------------------------------------------- OIDC sign-in ---
def _redirect_uri(request: web.Request) -> str:
    cfg = request.app["cfg"]
    if cfg.oidc_redirect_url:
        return cfg.oidc_redirect_url
    from .web import base_url                     # same address logic as the playlist: PUBLIC_URL, else the request's
    return base_url(request) + "/auth/oidc/callback"


def _sso_failed(request: web.Request, msg: str) -> web.Response:
    resp = web.HTTPFound("/login?" + urlencode({"error": msg}))
    resp.del_cookie(OIDC_COOKIE, path="/auth/oidc")
    raise resp


def _sso_throttled(request: web.Request) -> bool:
    auth: AuthService = request.app["auth"]
    ip = auth.mac("ip", client_ip(request, request.app["cfg"]))
    return auth.limiter.hit(f"oidc:ip:{ip}", 30, 600) > 0


async def oidc_login(request: web.Request) -> web.Response:
    oidc = request.app["oidc"]
    if not oidc.enabled:
        raise web.HTTPNotFound(text="single sign-on is not configured")
    if _sso_throttled(request):
        return _sso_failed(request, "Too many sign-in attempts. Try again in a few minutes.")
    try:
        url, cookie = await oidc.begin(_redirect_uri(request))
    except OidcError as e:
        log.error("OIDC begin failed: %s", e)
        return _sso_failed(request, e.public)
    resp = web.HTTPFound(url)
    resp.set_cookie(OIDC_COOKIE, cookie, max_age=LOGIN_TTL, httponly=True, samesite="Lax", secure=is_https(request),
                    path="/auth/oidc")
    raise resp


async def oidc_callback(request: web.Request) -> web.Response:
    app = request.app
    oidc, auth = app["oidc"], app["auth"]
    if not oidc.enabled:
        raise web.HTTPNotFound(text="single sign-on is not configured")
    if _sso_throttled(request):
        return _sso_failed(request, "Too many sign-in attempts. Try again in a few minutes.")
    try:
        claims = await oidc.finish(dict(request.query), request.cookies.get(OIDC_COOKIE))
        rule = oidc.authorize(claims)
        user_id, username = auth.sso_user(oidc.link(str(claims["sub"])), oidc.display_name(claims))
        token, _info = auth.start_session(user_id, username)
    except OidcError as e:
        log.warning("OIDC sign-in refused: %s", e)
        return _sso_failed(request, e.public)
    log.info("OIDC sign-in allowed", extra={"user": username, "rule": rule})
    # A 200 page that moves on by itself, rather than a 302: the session cookie is SameSite=Strict, and a redirect
    # that began at the provider's site would be sent on without it.
    resp = web.Response(text='<!DOCTYPE html><meta charset="utf-8"><meta http-equiv="refresh" content="0;url=/">'
                             '<title>Signed in</title><a href="/">Continue to the control room</a>',
                        content_type="text/html")
    _set_cookie(request, resp, token)
    resp.del_cookie(OIDC_COOKIE, path="/auth/oidc")
    return resp


async def page_login(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(PUBLIC_DIR / "login.html")


def setup_auth_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/login", page_login)
    r.add_get("/setup", page_login)
    r.add_get("/auth/oidc/login", oidc_login)
    r.add_get("/auth/oidc/callback", oidc_callback)
    r.add_get("/api/auth/state", api_state)
    r.add_post("/api/auth/login", api_login)
    r.add_post("/api/auth/setup", api_setup)
    r.add_post("/api/auth/logout", api_logout)
    r.add_post("/api/auth/password", api_password)
