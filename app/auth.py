"""Administrator authentication: users, password hashing, sessions, CSRF.

* Passwords: scrypt with a per-user random salt (stdlib, no extra dependency).
* Sessions: an opaque random token in an HttpOnly, SameSite=Strict cookie. Only
  its SHA-256 is stored, so a leaked database cannot be replayed. Every session
  has an absolute expiry (SESSION_HOURS) and its own CSRF token.
* Login is throttled per client address and per account, and costs the same
  time whether or not the account exists.
* No account is ever created from a default: the first administrator is made
  with a one-time setup token printed in the log, the ADMIN_USER/ADMIN_PASSWORD
  environment (only while there are no users), or `python -m app.admin`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
import time
from collections.abc import Callable

from .config import Config
from .ratelimit import RateLimiter

log = logging.getLogger("auth")
COOKIE = "kerrang_session"
_N, _R, _P = 2 ** 15, 8, 1
USERNAME_RE = re.compile(r"[A-Za-z0-9_.@-]{3,64}")


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def hash_password(password: str, n: int = _N) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=_R, p=_P, maxmem=128 * 1024 * 1024, dklen=32)
    return f"scrypt${n}${_R}${_P}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, want = stored.split("$")
        if scheme != "scrypt":
            return False
        dk = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                            maxmem=128 * 1024 * 1024, dklen=len(base64.b64decode(want)))
        return hmac.compare_digest(dk, base64.b64decode(want))
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password("dummy-password-for-timing")   # verified against when the account does not exist


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def is_private(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def client_ip(request, cfg: Config) -> str:
    """The viewer's address. Forwarding headers are honoured only when the direct
    peer is a proxy we trust (TRUST_PROXY=true, or auto and the peer is on a
    private/loopback address - i.e. Docker's bridge, a tunnel daemon, nginx)."""
    peer = request.remote or ""
    mode = cfg.trust_proxy
    trust = mode == "true" or (mode == "auto" and is_private(peer))
    if trust:
        for header in ("CF-Connecting-IP", "X-Real-IP"):
            v = request.headers.get(header, "").strip()
            if v and _valid_ip(v):
                return v
        fwd = request.headers.get("X-Forwarded-For", "")
        for part in fwd.split(","):               # left-most valid entry is the original client
            v = part.strip()
            if v and _valid_ip(v):
                return v
    return peer


def _valid_ip(v: str) -> bool:
    try:
        ipaddress.ip_address(v)
        return True
    except ValueError:
        return False


class AuthService:
    def __init__(self, db, cfg: Config, limiter: RateLimiter, clock: Callable[[], float] = time.time) -> None:
        self.db, self.cfg, self.limiter, self.clock = db, cfg, limiter, clock
        self.setup_token: str | None = None
        self._secret = ""
        self._api_key = ""

    # ------------------------------------------------------------ secrets / hashing
    @property
    def secret(self) -> str:
        if not self._secret:
            self._secret = self.cfg.secret_key or self.db.meta_get("secret_key") or ""
            if not self._secret:
                self._secret = secrets.token_hex(32)
                self.db.meta_set("secret_key", self._secret)
        return self._secret

    @property
    def api_key(self) -> str:
        """The key players must send as ?apikey=. From API_KEY if set, otherwise generated on first run and kept."""
        if not self._api_key:
            self._api_key = self.cfg.api_key or self.db.meta_get("api_key") or ""
            if not self._api_key:
                self._api_key = secrets.token_urlsafe(24)
                self.db.meta_set("api_key", self._api_key)
                log.warning("generated an API key for the playlist, guide and streams (shown in the control room; "
                            "set API_KEY to choose your own)", extra={"api_key": self._api_key})
        return self._api_key

    def api_key_ok(self, supplied: str) -> bool:
        return bool(supplied) and hmac.compare_digest(supplied.encode(), self.api_key.encode())

    def mac(self, purpose: str, value: str) -> str:
        """Keyed hash used for viewer/device/network identifiers: not reversible, not linkable across purposes."""
        return hmac.new(self.secret.encode(), f"{purpose}|{value}".encode(), hashlib.sha256).hexdigest()[:32]

    # ------------------------------------------------------------ users
    def user_count(self) -> int:
        return int(self.db.one("SELECT COUNT(*) c FROM users")["c"])

    def users(self) -> list[dict]:
        return [dict(r) for r in self.db.q("SELECT id, username, created_at, last_login FROM users ORDER BY id")]

    def _check_password(self, password: str, username: str = "", minimum: int | None = None) -> None:
        need = self.cfg.password_min_length if minimum is None else minimum
        if len(password) < need:
            raise AuthError(f"password must be at least {need} characters")
        if len(password) > 256:
            raise AuthError("password is too long")
        if username and password.lower() == username.lower():
            raise AuthError("password must not be the username")

    def create_user(self, username: str, password: str, *, minimum: int | None = None) -> int:
        username = username.strip()
        if not USERNAME_RE.fullmatch(username):
            raise AuthError("username must be 3-64 letters, digits or . _ @ -")
        self._check_password(password, username, minimum)
        if self.db.one("SELECT 1 FROM users WHERE lower(username)=lower(?)", (username,)):
            raise AuthError("that username is taken", 409)
        cur = self.db.x("INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)",
                        (username, hash_password(password), self.clock()))
        log.info("admin user created", extra={"user": username})
        return int(cur.lastrowid or 0)

    def set_password(self, user_id: int, password: str, keep_session: str | None = None) -> None:
        row = self.db.one("SELECT username FROM users WHERE id=?", (user_id,))
        if not row:
            raise AuthError("no such user", 404)
        self._check_password(password, row["username"])
        self.db.x("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(password), user_id))
        # every other session of this user ends: a changed password must lock out a thief
        self.db.x("DELETE FROM sessions WHERE user_id=? AND id<>?", (user_id, _sha(keep_session) if keep_session else ""))

    def delete_user(self, username: str) -> None:
        if self.user_count() <= 1:
            raise AuthError("cannot delete the last administrator")
        self.db.x("DELETE FROM users WHERE lower(username)=lower(?)", (username,))

    def bootstrap(self) -> None:
        """Called at startup. Never overwrites: only acts while there are no users."""
        _ = self.api_key                # generate (and log) it now, so it is in the first startup logs
        if self.user_count():
            self.setup_token = None
            return
        if self.cfg.admin_password:
            user = (self.cfg.admin_user or "admin").strip() or "admin"
            if not USERNAME_RE.fullmatch(user):
                user = "admin"
            self.create_user(user, self.cfg.admin_password, minimum=1)
            log.warning("created the administrator from ADMIN_USER/ADMIN_PASSWORD; you can remove those variables now "
                        "(change the password in the control room)", extra={"user": user})
            self.setup_token = None
            return
        self.setup_token = secrets.token_urlsafe(18)
        log.warning("NO ADMINISTRATOR YET. Open /setup and enter this one-time token to create one",
                    extra={"setup_token": self.setup_token})

    def setup(self, token: str, username: str, password: str, ip: str) -> int:
        wait = self.limiter.hit(f"setup:{ip}", 10, 900)
        if wait:
            raise AuthError("too many attempts, try again later", 429, wait)
        if self.user_count():
            raise AuthError("setup is already complete", 409)
        if not self.setup_token or not hmac.compare_digest(token.strip(), self.setup_token):
            raise AuthError("invalid setup token", 403)
        uid = self.create_user(username, password)
        self.setup_token = None
        return uid

    # ------------------------------------------------------------ login / sessions
    def login(self, username: str, password: str, ip_hash: str) -> tuple[str, dict]:
        lim, window = self.cfg.login_max_attempts, self.cfg.login_window_minutes * 60
        key = username.strip().lower()[:64]
        ip_bucket, user_bucket = f"login:ip:{ip_hash}", f"login:user:{key}"
        wait = max(self.limiter.peek(ip_bucket, lim, window), self.limiter.peek(user_bucket, lim, window))
        if wait > 0:
            raise AuthError("too many failed attempts, try again later", 429, wait)
        row = self.db.one("SELECT * FROM users WHERE lower(username)=lower(?)", (username.strip(),))
        ok = verify_password(password, row["pw_hash"] if row else _DUMMY)   # same work either way
        if not (row and ok):
            self.limiter.record(ip_bucket)
            self.limiter.record(user_bucket)
            log.warning("login failed", extra={"user": key[:32], "client": ip_hash[:8]})
            raise AuthError("wrong username or password", 401)
        self.limiter.clear(user_bucket)
        return self.start_session(row["id"], row["username"])

    def start_session(self, user_id: int, username: str) -> tuple[str, dict]:
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        now = self.clock()
        self.db.x("INSERT INTO sessions(id, user_id, csrf, created_at, expires_at) VALUES(?,?,?,?,?)",
                  (_sha(token), user_id, csrf, now, now + self.cfg.session_hours * 3600))
        self.db.x("UPDATE users SET last_login=? WHERE id=?", (now, user_id))
        log.info("login", extra={"user": username})
        return token, {"username": username, "csrf": csrf, "expires_at": now + self.cfg.session_hours * 3600}

    def sso_user(self, link: str, display: str) -> tuple[int, str]:
        """The account for an OIDC identity, created on first sign-in. `link` identifies the person (issuer + subject);
        the username is only a label (`oidc:alice@example.com`) and is kept in step with the provider."""
        name = "oidc:" + display
        row = self.db.one("SELECT id, username FROM users WHERE pw_hash=?", (link,))
        if row:
            if row["username"] != name and not self.db.one("SELECT 1 FROM users WHERE lower(username)=lower(?) AND id<>?",
                                                           (name, row["id"])):
                self.db.x("UPDATE users SET username=? WHERE id=?", (name, row["id"]))
                return row["id"], name
            return row["id"], row["username"]
        if self.db.one("SELECT 1 FROM users WHERE lower(username)=lower(?)", (name,)):
            name = f"{name[:50]}#{link[-6:]}"                       # same label, different person
        cur = self.db.x("INSERT INTO users(username, pw_hash, created_at) VALUES(?,?,?)", (name, link, self.clock()))
        log.info("admin user created through single sign-on", extra={"user": name})
        return int(cur.lastrowid or 0), name

    def is_sso(self, user_id: int) -> bool:
        row = self.db.one("SELECT pw_hash FROM users WHERE id=?", (user_id,))
        return bool(row) and str(row["pw_hash"]).startswith("!oidc|")

    def session(self, token: str | None) -> dict | None:
        if not token:
            return None
        row = self.db.one("SELECT s.*, u.username FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.id=?",
                          (_sha(token),))
        if not row:
            return None
        if row["expires_at"] <= self.clock():
            self.db.x("DELETE FROM sessions WHERE id=?", (row["id"],))
            return None
        return dict(row)

    def logout(self, token: str | None) -> None:
        if token:
            self.db.x("DELETE FROM sessions WHERE id=?", (_sha(token),))

    def purge(self) -> None:
        self.db.x("DELETE FROM sessions WHERE expires_at<=?", (self.clock(),))
        self.limiter.prune()

    def verify_user(self, user_id: int, password: str) -> bool:
        row = self.db.one("SELECT pw_hash FROM users WHERE id=?", (user_id,))
        return bool(row) and verify_password(password, row["pw_hash"])
