"""A small but real OpenID Connect provider for the tests: discovery, authorize (auto-approves), token (checks the
PKCE verifier and the client secret, signs an RS256 ID token), JWKS and userinfo."""
from __future__ import annotations

import base64
import hashlib
import time
import uuid

import jwt
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa

CLIENT_ID, CLIENT_SECRET = "kerrang-tv", "s3cret"


def _key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class MockIdP:
    def __init__(self) -> None:
        self.key, self.other_key = _key(), _key()
        self.kid = "key-1"
        self.sub = "user-1"
        self.claims: dict = {"email": "alice@example.com", "email_verified": True, "name": "Alice"}
        self.in_token = True                  # False: leave email etc. for the userinfo endpoint
        self.codes: dict[str, dict] = {}
        self.issuer = ""
        self.tamper: dict = {}                # nonce / aud / iss / exp / sign_with / alg / kid overrides for the next token
        self.token_status = 200
        self.seen: dict = {}
        self.app = web.Application()
        r = self.app.router
        r.add_get("/.well-known/openid-configuration", self.discovery)
        r.add_get("/authorize", self.authorize)
        r.add_post("/token", self.token)
        r.add_get("/jwks", self.jwks)
        r.add_get("/userinfo", self.userinfo)
        self.server = TestServer(self.app)
        self.discovery_issuer: str | None = None
        self.auth_methods: list[str] | None = None      # advertised token_endpoint_auth_methods_supported
        self.basic_only_header_ignored = False          # emulate a provider that only reads the form body

    async def start(self) -> str:
        await self.server.start_server()
        self.issuer = str(self.server.make_url("")).rstrip("/")
        return self.issuer

    async def close(self) -> None:
        await self.server.close()

    # -- endpoints --------------------------------------------------------
    async def discovery(self, request):
        return web.json_response({
            "issuer": self.discovery_issuer or self.issuer,
            "authorization_endpoint": self.issuer + "/authorize", "token_endpoint": self.issuer + "/token",
            "jwks_uri": self.issuer + "/jwks", "userinfo_endpoint": self.issuer + "/userinfo",
            "id_token_signing_alg_values_supported": ["RS256"], "code_challenge_methods_supported": ["S256"],
            **({"token_endpoint_auth_methods_supported": self.auth_methods} if self.auth_methods else {})})

    async def authorize(self, request):
        q = request.query
        self.seen["authorize"] = dict(q)
        if q.get("client_id") != CLIENT_ID or q.get("response_type") != "code":
            return web.Response(status=400, text="bad request")
        code = uuid.uuid4().hex
        self.codes[code] = {"nonce": q.get("nonce"), "challenge": q.get("code_challenge"), "method": q.get("code_challenge_method"),
                            "redirect_uri": q.get("redirect_uri")}
        raise web.HTTPFound(q["redirect_uri"] + "?" + f"code={code}&state={q.get('state', '')}")

    def _basic_ok(self, request, form) -> bool:
        h = request.headers.get("Authorization", "")
        if h.startswith("Basic ") and not self.basic_only_header_ignored:
            return base64.b64decode(h[6:]).decode() == f"{CLIENT_ID}:{CLIENT_SECRET}"
        return form.get("client_secret") == CLIENT_SECRET

    async def token(self, request):
        form = await request.post()
        self.seen["token"] = dict(form)
        if self.token_status != 200:
            return web.json_response({"error": "server_error"}, status=self.token_status)
        saved = self.codes.pop(form.get("code", ""), None)
        if not saved or not self._basic_ok(request, form):
            return web.json_response({"error": "invalid_grant"}, status=400)
        if form.get("redirect_uri") != saved["redirect_uri"]:
            return web.json_response({"error": "invalid_grant", "error_description": "redirect_uri"}, status=400)
        digest = base64.urlsafe_b64encode(hashlib.sha256(form.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
        if saved["method"] != "S256" or digest != saved["challenge"]:
            return web.json_response({"error": "invalid_grant", "error_description": "PKCE"}, status=400)
        return web.json_response({"access_token": "at-" + uuid.uuid4().hex, "token_type": "Bearer",
                                  "id_token": self.id_token(saved["nonce"])})

    def id_token(self, nonce: str | None) -> str:
        now = int(time.time())
        t = self.tamper
        claims = {"iss": t.get("iss", self.issuer), "aud": t.get("aud", CLIENT_ID), "sub": self.sub,
                  "iat": now, "exp": t.get("exp", now + 300), "nonce": t.get("nonce", nonce)}
        if self.in_token:
            claims.update(self.claims)
        headers = {"kid": t.get("kid", self.kid)}
        alg = t.get("alg", "RS256")
        if alg == "none":
            return jwt.encode(claims, None, algorithm="none", headers=headers)
        if alg == "HS256":                    # key-confusion attack: sign with the public key as an HMAC secret
            from cryptography.hazmat.primitives import serialization
            pub = self.key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
            import hmac
            import json
            h = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT", "kid": self.kid}).encode()).rstrip(b"=")
            p = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
            sig = base64.urlsafe_b64encode(hmac.new(pub, h + b"." + p, hashlib.sha256).digest()).rstrip(b"=")
            return (h + b"." + p + b"." + sig).decode()
        signer = self.other_key if t.get("sign_with") == "other" else self.key
        return jwt.encode(claims, signer, algorithm=alg, headers=headers)

    async def jwks(self, request):
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        jwk.update(kid=self.kid, use="sig", alg="RS256")
        return web.json_response({"keys": [jwk]})

    async def userinfo(self, request):
        if not request.headers.get("Authorization", "").startswith("Bearer at-"):
            return web.Response(status=401)
        return web.json_response({"sub": self.sub, **self.claims})
