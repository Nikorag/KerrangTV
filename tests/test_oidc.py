"""OpenID Connect sign-in for the control room, against a real (mock) provider."""
import time
from urllib.parse import parse_qs, urlparse

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.config import Config
from app.main import create_app
from app.youtube import YouTube

from .conftest import make_config, populate
from .oidc_idp import CLIENT_ID, CLIENT_SECRET, MockIdP

RAW = {"X-Test-Raw": "1"}


@pytest.fixture
async def idp():
    p = MockIdP()
    await p.start()
    yield p
    await p.close()


async def serve(tmp_path, fake, idp, **over):
    cfg = make_config(tmp_path)
    for k, v in {"oidc_issuer": idp.issuer, "oidc_client_id": CLIENT_ID, "oidc_client_secret": CLIENT_SECRET,
                 "oidc_allowed_emails": "alice@example.com", **over}.items():
        setattr(cfg, k, v)
    app = create_app(cfg, yt=YouTube(extractor=fake))
    if not app["db"].one("SELECT 1 FROM items LIMIT 1"):
        populate(app["db"], videos=30, artists=15)
    c = TestClient(TestServer(app))
    await c.start_server()
    return c


@pytest.fixture
async def client(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp)
    yield c
    await c.close()


async def start(client, idp):
    """Steps 1-2: our /auth/oidc/login, then the provider's authorize endpoint. Returns the callback path+query."""
    r = await client.get("/auth/oidc/login", allow_redirects=False)
    assert r.status == 302, await r.text()
    async with aiohttp.ClientSession() as s, s.get(r.headers["Location"], allow_redirects=False) as a:
        assert a.status == 302
        cb = a.headers["Location"]
    u = urlparse(cb)
    return u.path + "?" + u.query


async def signin(client, idp):
    """The whole dance. Returns the callback response (a 200 page when signed in, a 302 to /login when refused)."""
    return await client.get(await start(client, idp), allow_redirects=False)


async def signed_in(client) -> bool:
    return (await client.get("/api/status", headers=RAW)).status == 200


def why(resp) -> str:
    assert resp.status == 302 and resp.headers["Location"].startswith("/login?error="), (resp.status, resp.headers)
    return parse_qs(urlparse(resp.headers["Location"]).query)["error"][0]


# ------------------------------------------------------------------ happy path
async def test_sign_in_creates_a_session_and_an_sso_account(client, idp):
    st = await (await client.get("/api/auth/state")).json()
    assert st["oidc"] == {"name": "Single sign-on", "url": "/auth/oidc/login"} and st["password_login"] is True
    r = await signin(client, idp)
    assert r.status == 200 and 'http-equiv="refresh"' in await r.text()
    assert "kerrang_session" in r.cookies and r.cookies["kerrang_session"]["samesite"] == "Strict"
    assert await signed_in(client)
    st = await (await client.get("/api/auth/state")).json()
    assert st["authenticated"] and st["username"] == "oidc:alice@example.com" and st["sso"] is True
    # a normal signed-in administrator: CSRF is enforced and works
    assert (await client.post("/api/schedule/rebuild", headers={"X-Test-Raw": "1"})).status == 403
    assert (await client.post("/api/schedule/rebuild", headers={"X-CSRF-Token": st["csrf"]})).status == 200


async def test_the_authorize_request_uses_pkce_state_and_nonce(client, idp):
    await start(client, idp)
    a = idp.seen["authorize"]
    assert a["code_challenge_method"] == "S256" and len(a["code_challenge"]) >= 43
    assert a["scope"] == "openid profile email" and a["client_id"] == CLIENT_ID
    assert len(a["state"]) >= 24 and len(a["nonce"]) >= 24 and a["redirect_uri"].endswith("/auth/oidc/callback")
    login = await client.get("/auth/oidc/login", allow_redirects=False)
    c = login.cookies["kerrang_oidc"]
    assert c["httponly"] and c["samesite"] == "Lax" and c["path"] == "/auth/oidc"
    other = parse_qs(urlparse(login.headers["Location"]).query)
    assert other["state"][0] != a["state"] and other["nonce"][0] != a["nonce"]       # fresh every time


async def test_the_configured_redirect_url_wins(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_redirect_url="https://tv.example.com/auth/oidc/callback")
    try:
        r = await c.get("/auth/oidc/login", allow_redirects=False)
        assert parse_qs(urlparse(r.headers["Location"]).query)["redirect_uri"] == ["https://tv.example.com/auth/oidc/callback"]
    finally:
        await c.close()


async def test_the_same_person_keeps_the_same_account(client, idp):
    await signin(client, idp)
    db = client.app["db"]
    first = db.one("SELECT id FROM users")["id"]
    await client.post("/api/auth/logout", headers={"X-CSRF-Token": (await (await client.get("/api/auth/state")).json())["csrf"]})
    assert not await signed_in(client)
    idp.claims["email"] = "alice@example.com"
    await signin(client, idp)
    assert db.one("SELECT COUNT(*) c FROM users")["c"] == 1 and db.one("SELECT id FROM users")["id"] == first


async def test_a_changed_email_updates_the_label_and_a_clash_gets_a_suffix(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_allowed_domains="example.com", oidc_allowed_emails="")
    try:
        db = c.app["db"]
        await signin(c, idp)
        idp.claims["email"] = "alice.new@example.com"
        await signin(c, idp)
        assert [r["username"] for r in db.q("SELECT username FROM users")] == ["oidc:alice.new@example.com"]
        idp.sub = "user-2"                                             # a different person with the same label
        await signin(c, idp)
        names = sorted(r["username"] for r in db.q("SELECT username FROM users"))
        assert len(names) == 2 and names[0] == "oidc:alice.new@example.com" and names[1].startswith("oidc:alice.new@example.com#")
    finally:
        await c.close()


async def test_sso_accounts_have_no_password_and_cannot_change_one(client, idp):
    await signin(client, idp)
    st = await (await client.get("/api/auth/state")).json()
    r = await client.post("/api/auth/password", json={"current": "x", "new": "a-new-password-1"}, headers={"X-CSRF-Token": st["csrf"]})
    assert r.status == 400 and "single sign-on" in (await r.json())["error"]
    anon = TestClient(client.server)
    for guess in ("", "!oidc|", "password"):
        r = await anon.post("/api/auth/login", json={"username": "oidc:alice@example.com", "password": guess})
        assert r.status == 401
    await anon.close()


async def test_local_sign_in_still_works_alongside(client, idp):
    client.app["auth"].create_user("admin", "a-strong-password-1")
    r = await client.post("/api/auth/login", json={"username": "admin", "password": "a-strong-password-1"})
    assert r.status == 200 and await signed_in(client)


# ------------------------------------------------------------ who may sign in
@pytest.mark.parametrize("over,claims,sub,ok", [
    ({"oidc_allowed_emails": "ALICE@example.com"}, {}, "u", True),                                 # case-insensitive
    ({"oidc_allowed_emails": "bob@example.com"}, {}, "u", False),
    ({"oidc_allowed_emails": "", "oidc_allowed_domains": "example.com"}, {}, "u", True),
    ({"oidc_allowed_emails": "", "oidc_allowed_domains": "@example.com, other.org"}, {}, "u", True),
    ({"oidc_allowed_emails": "", "oidc_allowed_domains": "example.org"}, {}, "u", False),
    ({"oidc_allowed_emails": "", "oidc_allowed_domains": "ample.com"}, {}, "u", False),            # not a suffix match
    ({"oidc_allowed_emails": "", "oidc_allowed_subjects": "u-77"}, {}, "u-77", True),
    ({"oidc_allowed_emails": "", "oidc_allowed_subjects": "u-77"}, {}, "u-78", False),
    ({"oidc_allowed_emails": "", "oidc_allowed_groups": "tv-admins"}, {"groups": ["staff", "tv-admins"]}, "u", True),
    ({"oidc_allowed_emails": "", "oidc_allowed_groups": "tv-admins"}, {"groups": "tv-admins"}, "u", True),
    ({"oidc_allowed_emails": "", "oidc_allowed_groups": "tv-admins"}, {"groups": ["staff"]}, "u", False),
    ({"oidc_allowed_emails": "", "oidc_allowed_groups": "tv-admins"}, {}, "u", False),
    ({"oidc_allowed_emails": "", "oidc_allowed_groups": "x", "oidc_groups_claim": "roles"}, {"roles": ["x"]}, "u", True),
    ({"oidc_allowed_emails": "nobody@example.com", "oidc_allowed_groups": "g"}, {"groups": ["g"]}, "u", True),    # any one rule
    ({"oidc_allowed_emails": "alice@example.com"}, {"email_verified": False}, "u", False),         # unverified email
    ({"oidc_allowed_emails": "alice@example.com", "oidc_require_verified_email": False}, {"email_verified": False}, "u", True),
    ({"oidc_allowed_emails": "alice@example.com"}, {"email_verified": "true"}, "u", True),
])
async def test_allow_list_rules(tmp_path, fake, idp, over, claims, sub, ok):
    c = await serve(tmp_path, fake, idp, **over)
    try:
        idp.sub = sub
        idp.claims.update(claims)
        r = await signin(c, idp)
        if ok:
            assert r.status == 200 and await signed_in(c)
        else:
            assert "not allowed" in why(r) and not await signed_in(c)
            assert c.app["db"].one("SELECT COUNT(*) c FROM users")["c"] == 0                      # nothing is created for a refusal
    finally:
        await c.close()


async def test_email_from_the_userinfo_endpoint_is_used_when_the_token_omits_it(client, idp):
    idp.in_token = False
    r = await signin(client, idp)
    assert r.status == 200 and await signed_in(client)


async def test_without_any_allow_rule_oidc_is_off(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_allowed_emails="")
    try:
        assert not c.app["oidc"].enabled and "no one is allowed" in c.app["oidc"].problem
        assert (await (await c.get("/api/auth/state")).json())["oidc"] is None
        assert (await c.get("/auth/oidc/login", allow_redirects=False)).status == 404
        assert (await c.get("/auth/oidc/callback?code=x&state=y", allow_redirects=False)).status == 404
    finally:
        await c.close()


@pytest.mark.parametrize("over,msg", [
    ({"oidc_client_id": ""}, "OIDC_CLIENT_ID"),
    ({"oidc_issuer": "http://id.example.com"}, "https"),
    ({"oidc_issuer": "ftp://id.example.com"}, "OIDC_ISSUER"),
    ({"oidc_client_auth": "magic"}, "OIDC_CLIENT_AUTH"),
])
async def test_bad_configuration_switches_oidc_off_with_a_reason(tmp_path, fake, idp, over, msg):
    c = await serve(tmp_path, fake, idp, **over)
    try:
        assert not c.app["oidc"].enabled and msg in c.app["oidc"].problem
    finally:
        await c.close()


async def test_plain_http_issuer_is_allowed_on_request(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_issuer="http://id.internal.example", oidc_allow_http=True)
    try:
        assert c.app["oidc"].enabled
    finally:
        await c.close()


# ------------------------------------------------------------------- attacks
async def test_callback_without_the_login_cookie_is_refused(client, idp):
    cb = await start(client, idp)
    fresh = TestClient(client.server)                                  # another browser: no cookie
    try:
        assert "expired" in why(await fresh.get(cb, allow_redirects=False))
        assert not await signed_in(fresh)
    finally:
        await fresh.close()


async def test_a_wrong_state_is_refused(client, idp):
    cb = await start(client, idp)
    bad = cb.replace("state=", "state=x")
    assert "could not be verified" in why(await client.get(bad, allow_redirects=False))
    assert not await signed_in(client)


async def test_a_tampered_or_garbage_login_cookie_is_refused(client, idp):
    cb = await start(client, idp)
    base = str(client.server.make_url(""))
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as s:       # no genuine cookie in this browser
        for value in ("garbage", "a.b", ".", "x"):
            async with s.get(base.rstrip("/") + cb, allow_redirects=False, headers={"Cookie": "kerrang_oidc=" + value}) as r:
                assert r.status == 302 and r.headers["Location"].startswith("/login?error=")
    assert not await signed_in(client)


async def test_an_expired_login_attempt_is_refused(client, idp):
    cb = await start(client, idp)
    client.app["oidc"].clock = lambda: time.time() + 3600
    assert "expired" in why(await client.get(cb, allow_redirects=False))


async def test_a_code_cannot_be_used_twice(client, idp):
    cb = await start(client, idp)
    assert (await client.get(cb, allow_redirects=False)).status == 200
    await client.post("/api/auth/logout", headers={"X-CSRF-Token": (await (await client.get("/api/auth/state")).json())["csrf"]})
    # replay the same callback with the (now deleted) cookie restored
    again = await client.get(cb, allow_redirects=False)
    assert again.status == 302 and not await signed_in(client)


@pytest.mark.parametrize("tamper", [
    {"nonce": "somebody-elses-nonce"},
    {"aud": "another-client"},
    {"iss": "https://evil.example.com"},
    {"exp": int(time.time()) - 3600},
    {"sign_with": "other"},                      # signed by a key the provider does not publish
    {"alg": "none"},
    {"alg": "HS256"},                            # signed with the public key as an HMAC secret
    {"kid": "no-such-key"},
])
async def test_forged_or_wrong_id_tokens_are_refused(client, idp, tamper):
    idp.tamper = tamper
    r = await signin(client, idp)
    assert "not valid" in why(r) or "could not be verified" in why(r)
    assert not await signed_in(client) and client.app["db"].one("SELECT COUNT(*) c FROM users")["c"] == 0


async def test_provider_errors_and_outages_give_a_friendly_message(client, idp):
    await client.get("/auth/oidc/login", allow_redirects=False)           # sets the login cookie
    assert "refused" in why(await client.get("/auth/oidc/callback?error=access_denied&state=x", allow_redirects=False))
    idp.token_status = 500
    assert "refused the code" in why(await client.get(await start(client, idp), allow_redirects=False))
    idp.token_status = 200
    cb = await start(client, idp)
    await idp.close()
    assert "could not be reached" in why(await client.get(cb, allow_redirects=False))
    assert not await signed_in(client)


async def test_discovery_must_report_the_configured_issuer(tmp_path, fake, idp):
    idp.discovery_issuer = "https://someone-else.example.com"
    c = await serve(tmp_path, fake, idp)
    try:
        r = await c.get("/auth/oidc/login", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"].startswith("/login?error=")
    finally:
        await c.close()


async def test_sign_in_attempts_are_rate_limited(client, idp):
    codes = [(await client.get("/auth/oidc/login", allow_redirects=False)).status for _ in range(32)]
    assert codes[:30] == [302] * 30 and codes[30:] == [302, 302]
    last = await client.get("/auth/oidc/login", allow_redirects=False)
    assert "Too many" in why(last)


# ------------------------------------------------------------------ SSO only
async def test_sso_only_turns_password_sign_in_off(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_only=True)
    try:
        st = await (await c.get("/api/auth/state")).json()
        assert st["password_login"] is False and st["setup_required"] is False and st["oidc"]
        r = await c.post("/api/auth/login", json={"username": "admin", "password": "whatever-123"})
        assert r.status == 403
        assert (await c.post("/api/auth/setup", json={"token": "x", "username": "admin", "password": "whatever-123"})).status == 403
        assert (await signin(c, idp)).status == 200 and await signed_in(c)                  # SSO still works
    finally:
        await c.close()


async def test_sso_only_is_ignored_when_oidc_itself_is_off(tmp_path, fake, idp):
    c = await serve(tmp_path, fake, idp, oidc_only=True, oidc_allowed_emails="")
    try:
        c.app["auth"].create_user("admin", "a-strong-password-1")
        assert (await c.post("/api/auth/login", json={"username": "admin", "password": "a-strong-password-1"})).status == 200
    finally:
        await c.close()


# -------------------------------------------------------------------- config
def test_oidc_settings_come_from_the_environment(monkeypatch, tmp_path):
    f = tmp_path / "secret"
    f.write_text("from-file\n")
    for k, v in {"OIDC_ISSUER": "https://id.example.com/realms/main/", "OIDC_CLIENT_ID": "tv", "OIDC_CLIENT_SECRET_FILE": str(f),
                 "OIDC_ALLOWED_DOMAINS": "a.com,b.com", "OIDC_ONLY": "true", "OIDC_NAME": "Acme",
                 "OIDC_REQUIRE_VERIFIED_EMAIL": "false", "OIDC_GROUPS_CLAIM": "roles"}.items():
        monkeypatch.setenv(k, v)
    c = Config.from_env()
    assert c.oidc_issuer == "https://id.example.com/realms/main" and c.oidc_client_secret == "from-file"
    assert (c.oidc_only, c.oidc_name, c.oidc_require_verified_email, c.oidc_groups_claim) == (True, "Acme", False, "roles")
    assert c.oidc_scopes == "openid profile email" and c.oidc_client_auth == "auto"


async def test_login_assets_are_revalidated_so_upgrades_apply(client):
    for path in ("/p/login.js", "/p/login.css"):
        r = await client.get(path)
        assert r.status == 200 and r.headers["Cache-Control"].startswith("no-cache"), path
    assert "max-age=0" in (await client.get("/p/login.js")).headers["Cache-Control"]


async def test_client_secret_goes_in_the_body_unless_basic_is_advertised(tmp_path, fake, idp):
    idp.basic_only_header_ignored = True                      # like Pocket ID: reads the form body only, advertises nothing
    c = await serve(tmp_path, fake, idp)
    try:
        assert (await signin(c, idp)).status == 200 and idp.seen["token"].get("client_secret") == CLIENT_SECRET
    finally:
        await c.close()
    idp.basic_only_header_ignored, idp.auth_methods = False, ["client_secret_basic", "client_secret_post"]
    c = await serve(tmp_path, fake, idp)
    try:
        assert (await signin(c, idp)).status == 200 and "client_secret" not in idp.seen["token"]
    finally:
        await c.close()


async def test_control_room_csp_allows_youtube_thumbnails_but_the_public_pages_do_not(client):
    client.app["auth"].create_user("admin", "a-strong-password-1")
    await client.post("/api/auth/login", json={"username": "admin", "password": "a-strong-password-1"})
    admin_csp = (await client.get("/")).headers["Content-Security-Policy"]
    assert "img-src 'self' data: blob: https://i.ytimg.com;" in admin_csp and "script-src 'self' 'unsafe-inline'" in admin_csp
    assert "ytimg" not in (await client.get("/login")).headers["Content-Security-Policy"]
