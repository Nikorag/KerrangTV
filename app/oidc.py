"""OpenID Connect sign-in for the control room (authorization-code flow with PKCE).

Configuration is by environment (see docs/OIDC.md). What this module guarantees:

* The provider is found through its discovery document, and the document's `issuer` must equal OIDC_ISSUER.
* The login attempt (state, nonce, PKCE verifier) lives in a short-lived, signed, HttpOnly cookie, so nothing is
  stored server-side and a callback without the matching cookie is refused.
* The ID token's signature is checked against the provider's JWKS (RS/PS/ES algorithms only, never `none` or HMAC),
  and so are `iss`, `aud`, `exp`, `iat` and the nonce.
* Who may sign in is an explicit allow-list (emails, domains, subject ids, groups). With no rule configured OIDC is
  switched off rather than letting everyone the provider knows in.
* A verified email is required to match on email or domain (OIDC_REQUIRE_VERIFIED_EMAIL).
* An OIDC administrator is a normal `users` row in its own namespace (`oidc:...`) with no password, so it can never
  collide with, or be mistaken for, a local account.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode, urlparse

import aiohttp

from .config import Config

log = logging.getLogger("oidc")
COOKIE = "kerrang_oidc"
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"]
LOGIN_TTL = 600
LEEWAY = 60
MARK = "!oidc|"                                    # users.pw_hash of an OIDC account: never a valid scrypt hash


class OidcError(Exception):
    """A sign-in that must not proceed. `public` is safe to show the user; the full reason goes to the log."""

    def __init__(self, public: str, detail: str = "") -> None:
        super().__init__(detail or public)
        self.public = public


def _csv(v: str) -> list[str]:
    return [x.strip() for x in (v or "").replace(";", ",").split(",") if x.strip()]


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Oidc:
    def __init__(self, cfg: Config, secret: Callable[[], str], clock: Callable[[], float] = time.time) -> None:
        self.cfg, self._secret, self.clock = cfg, secret, clock
        self._disc: tuple[float, dict] | None = None
        self._jwks: tuple[float, dict] | None = None
        self.problem = self._check()
        if cfg.oidc_issuer:
            if self.problem:
                log.error("OIDC sign-in is switched off: %s", self.problem)
            else:
                log.info("OIDC sign-in enabled", extra={"issuer": cfg.oidc_issuer, "password_login": not cfg.oidc_only})

    # ------------------------------------------------------------------ config
    def _check(self) -> str:
        c = self.cfg
        if not c.oidc_issuer:
            return ""
        if not c.oidc_client_id:
            return "OIDC_CLIENT_ID is not set"
        u = urlparse(c.oidc_issuer)
        if u.scheme not in ("https", "http") or not u.netloc:
            return "OIDC_ISSUER must be a URL such as https://id.example.com/realms/main"
        if u.scheme == "http" and u.hostname not in ("localhost", "127.0.0.1", "::1") and not c.oidc_allow_http:
            return "OIDC_ISSUER must be https (set OIDC_ALLOW_HTTP=true only for testing)"
        if c.oidc_client_auth not in ("auto", "basic", "post"):
            return "OIDC_CLIENT_AUTH must be auto, basic or post"
        if not (self.emails or self.domains or self.subjects or self.groups):
            return ("no one is allowed to sign in: set at least one of OIDC_ALLOWED_EMAILS, OIDC_ALLOWED_DOMAINS, "
                    "OIDC_ALLOWED_SUBJECTS or OIDC_ALLOWED_GROUPS")
        return ""

    @property
    def emails(self) -> list[str]:
        return [x.lower() for x in _csv(self.cfg.oidc_allowed_emails)]

    @property
    def domains(self) -> list[str]:
        return [x.lower().lstrip("@") for x in _csv(self.cfg.oidc_allowed_domains)]

    @property
    def subjects(self) -> list[str]:
        return _csv(self.cfg.oidc_allowed_subjects)

    @property
    def groups(self) -> list[str]:
        return _csv(self.cfg.oidc_allowed_groups)

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.oidc_issuer) and not self.problem

    # --------------------------------------------------------------- provider
    async def _get_json(self, url: str, **kw) -> dict:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as s, s.get(url, **kw) as r:
            if r.status != 200:
                raise OidcError("The sign-in provider could not be reached.", f"GET {url} -> {r.status}")
            return await r.json(content_type=None)

    async def discovery(self) -> dict:
        now = self.clock()
        if self._disc and now - self._disc[0] < 3600:
            return self._disc[1]
        url = self.cfg.oidc_issuer + "/.well-known/openid-configuration"
        try:
            doc = await self._get_json(url)
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            raise OidcError("The sign-in provider could not be reached.", f"discovery failed: {e}") from e
        if str(doc.get("issuer", "")).rstrip("/") != self.cfg.oidc_issuer:
            raise OidcError("The sign-in provider is misconfigured.",
                            f"discovery issuer {doc.get('issuer')!r} does not match OIDC_ISSUER")
        for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not doc.get(k):
                raise OidcError("The sign-in provider is misconfigured.", f"discovery document has no {k}")
        self._disc = (now, doc)
        return doc

    async def _keys(self, force: bool = False) -> dict:
        now = self.clock()
        if not force and self._jwks and now - self._jwks[0] < 3600:
            return self._jwks[1]
        doc = await self.discovery()
        try:
            jwks = await self._get_json(doc["jwks_uri"])
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            raise OidcError("The sign-in provider could not be reached.", f"jwks failed: {e}") from e
        self._jwks = (now, jwks)
        return jwks

    # ------------------------------------------------------------- the dance
    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret().encode(), payload.encode(), hashlib.sha256).hexdigest()

    async def begin(self, redirect_uri: str) -> tuple[str, str]:
        """(URL to send the browser to, value of the signed login cookie)."""
        doc = await self.discovery()
        state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        challenge = _b64(hashlib.sha256(verifier.encode()).digest())
        payload = _b64(json.dumps({"s": state, "n": nonce, "v": verifier, "r": redirect_uri,
                                   "x": self.clock() + LOGIN_TTL}).encode())
        params = {"response_type": "code", "client_id": self.cfg.oidc_client_id, "redirect_uri": redirect_uri,
                  "scope": self.cfg.oidc_scopes, "state": state, "nonce": nonce,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return doc["authorization_endpoint"] + sep + urlencode(params), payload + "." + self._sign(payload)

    def _open_cookie(self, value: str | None) -> dict:
        try:
            payload, sig = (value or "").rsplit(".", 1)
            if not hmac.compare_digest(sig, self._sign(payload)):
                raise ValueError("bad signature")
            data = json.loads(_unb64(payload))
        except (ValueError, TypeError, KeyError) as e:
            raise OidcError("Your sign-in attempt expired. Please try again.", f"missing or invalid login cookie: {e}") from e
        if data.get("x", 0) < self.clock():
            raise OidcError("Your sign-in attempt expired. Please try again.", "login cookie expired")
        return data

    async def finish(self, query: dict[str, str], cookie: str | None) -> dict[str, Any]:
        """Check the provider's answer and return the verified identity claims."""
        saved = self._open_cookie(cookie)
        if query.get("error"):
            raise OidcError("The sign-in provider refused the request.",
                            f"provider error {query.get('error')}: {query.get('error_description', '')}")
        if not hmac.compare_digest(str(query.get("state", "")), saved["s"]):
            raise OidcError("Your sign-in attempt could not be verified. Please try again.", "state mismatch")
        code = query.get("code")
        if not code:
            raise OidcError("The sign-in provider did not return a code.", "no code in callback")
        doc = await self.discovery()
        tokens = await self._exchange(doc, code, saved)
        idt = tokens.get("id_token")
        if not idt:
            raise OidcError("The sign-in provider did not return an identity.", "token response has no id_token")
        claims = await self._verify(idt)
        if not hmac.compare_digest(str(claims.get("nonce", "")), saved["n"]):
            raise OidcError("Your sign-in attempt could not be verified. Please try again.", "nonce mismatch")
        # some providers leave email / groups out of the ID token: ask the userinfo endpoint
        wants = ("email", self.cfg.oidc_groups_claim)
        if doc.get("userinfo_endpoint") and tokens.get("access_token") and any(k not in claims for k in wants):
            try:
                info = await self._get_json(doc["userinfo_endpoint"],
                                            headers={"Authorization": "Bearer " + tokens["access_token"]})
                if info.get("sub") == claims.get("sub"):
                    for k, v in info.items():
                        claims.setdefault(k, v)
            except (TimeoutError, OidcError, aiohttp.ClientError, ValueError) as e:
                log.warning("userinfo lookup failed: %s", e)
        return claims

    async def _exchange(self, doc: dict, code: str, saved: dict) -> dict:
        form = {"grant_type": "authorization_code", "code": code, "redirect_uri": saved["r"],
                "code_verifier": saved["v"], "client_id": self.cfg.oidc_client_id}
        auth = None
        if self.cfg.oidc_client_secret:
            mode = self.cfg.oidc_client_auth
            if mode == "auto":      # Basic only when the provider says it takes it; some (Pocket ID) ignore it and list nothing
                mode = "basic" if "client_secret_basic" in (doc.get("token_endpoint_auth_methods_supported") or []) else "post"
            if mode == "post":
                form["client_secret"] = self.cfg.oidc_client_secret
            else:
                auth = aiohttp.BasicAuth(self.cfg.oidc_client_id, self.cfg.oidc_client_secret)
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as s, \
                    s.post(doc["token_endpoint"], data=form, auth=auth, headers={"Accept": "application/json"}) as r:
                body = await r.json(content_type=None)
                if r.status != 200 or "error" in body:
                    raise OidcError("The sign-in provider refused the code.",
                                    f"token endpoint {r.status}: {body.get('error')} {body.get('error_description', '')}")
                return body
        except (TimeoutError, aiohttp.ClientError, ValueError) as e:
            raise OidcError("The sign-in provider could not be reached.", f"token request failed: {e}") from e

    async def _verify(self, token: str) -> dict:
        import jwt
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as e:
            raise OidcError("The identity from the provider was not valid.", f"unreadable id_token: {e}") from e
        alg = header.get("alg")
        if alg not in ALGORITHMS:
            raise OidcError("The identity from the provider was not valid.", f"id_token algorithm {alg!r} is not allowed")
        kid = header.get("kid")
        for attempt in (0, 1):                                  # a rotated key: refetch the key set once
            keys = (await self._keys(force=bool(attempt))).get("keys", [])
            match = [k for k in keys if (not kid or k.get("kid") == kid) and k.get("use", "sig") == "sig"]
            if match or attempt:
                break
        if not match:
            raise OidcError("The identity from the provider was not valid.", f"no signing key for kid {kid!r}")
        try:
            key = jwt.PyJWK.from_dict(match[0]).key
            return jwt.decode(token, key, algorithms=[alg], audience=self.cfg.oidc_client_id, issuer=self.cfg.oidc_issuer,
                              leeway=LEEWAY, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
        except jwt.PyJWTError as e:
            raise OidcError("The identity from the provider was not valid.", f"id_token rejected: {e}") from e

    # -------------------------------------------------------------- who may in
    def authorize(self, claims: dict[str, Any]) -> str:
        """Why this identity is allowed (a short rule name), or raises OidcError."""
        if str(claims.get("sub", "")) in self.subjects:
            return "subject"
        email = str(claims.get("email") or "").strip().lower()
        verified = claims.get("email_verified") in (True, "true", "True", 1)
        if email and (verified or not self.cfg.oidc_require_verified_email):
            if email in self.emails:
                return "email"
            if "@" in email and email.rsplit("@", 1)[1] in self.domains:
                return "domain"
        have = claims.get(self.cfg.oidc_groups_claim)
        have = [have] if isinstance(have, str) else [str(x) for x in (have or []) if isinstance(x, (str, int))]
        if self.groups and set(self.groups) & set(have):
            return "group"
        raise OidcError("This account is not allowed to manage the channels.",
                        f"sign-in refused for sub={claims.get('sub')!r} email={email!r} verified={verified}")

    def display_name(self, claims: dict[str, Any]) -> str:
        who = claims.get("email") or claims.get("preferred_username") or claims.get("name") or claims.get("sub")
        return "".join(ch for ch in str(who) if ch.isprintable())[:60]

    def link(self, sub: str) -> str:
        """What identifies this person in users.pw_hash (issuer + subject, hashed)."""
        return MARK + hashlib.sha256(f"{self.cfg.oidc_issuer}|{sub}".encode()).hexdigest()[:40]
