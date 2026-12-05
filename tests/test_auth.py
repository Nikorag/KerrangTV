"""Authentication: nothing administrative is reachable without a session."""
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import admin as admin_cli
from app.auth import hash_password, verify_password
from app.main import create_app
from app.youtube import YouTube

from .conftest import ADMIN_PASSWORD, ADMIN_USER, login, make_config


@pytest.fixture
async def anon(tmp_path, fake):
    """A running app with an administrator account but no signed-in session."""
    app = create_app(make_config(tmp_path), yt=YouTube(extractor=fake))
    c = TestClient(TestServer(app))
    await c.start_server()
    app["auth"].create_user(ADMIN_USER, ADMIN_PASSWORD)
    yield c
    await c.close()


ADMIN_GETS = ["/api/status", "/api/items", "/api/schedule", "/api/settings", "/api/export", "/api/search?q=x",
              "/api/jobs/1", "/static/index.html"]


async def test_admin_endpoints_reject_anonymous_requests(anon):
    for path in ADMIN_GETS:
        r = await anon.get(path)
        assert r.status in (401, 403), path
    for method, path in (("post", "/api/items"), ("post", "/api/schedule/skip"), ("put", "/api/settings"),
                         ("post", "/api/schedule/rebuild"), ("post", "/api/check"), ("delete", "/api/logo"),
                         ("delete", "/api/items/1"), ("post", "/api/items/bulk"), ("post", "/api/import/urls")):
        r = await getattr(anon, method)(path, json={})
        assert r.status == 401, (method, path)
    r = await anon.get("/", allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "/login"
    assert (await anon.post("/api/auth/logout")).status == 401


async def test_streams_playlist_and_login_page_stay_public(anon):
    for path in ("/playlist.m3u", "/epg.xml", "/healthz", "/logo.png", "/logo/scuzz.png", "/login", "/p/login.js"):
        assert (await anon.get(path)).status == 200, path
    assert (await anon.head("/stream/prock.ts")).status == 200
    st = await (await anon.get("/api/auth/state")).json()
    assert st == {"setup_required": False, "authenticated": False, "password_min_length": 10, "oidc": None, "password_login": True}


async def test_login_wrong_credentials_and_success_sets_a_hardened_cookie(anon):
    for creds in ({"username": ADMIN_USER, "password": "nope"}, {"username": "ghost", "password": "nope"},
                  {"username": "", "password": ""}, {}):
        assert (await anon.post("/api/auth/login", json=creds)).status == 401
    assert (await anon.get("/api/status")).status == 401
    r = await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD})
    assert r.status == 200
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie and "Max-Age=43200" in cookie
    assert "Secure" not in cookie                         # plain http on the test server
    assert (await anon.get("/api/status")).status == 200
    assert (await anon.get("/", allow_redirects=False)).status == 200


async def test_cookie_is_secure_behind_an_https_proxy(anon):
    r = await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
                        headers={"X-Forwarded-Proto": "https"})
    assert "Secure" in r.headers["Set-Cookie"]
    anon.app["cfg"].cookie_secure = "false"
    r = await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
                        headers={"X-Forwarded-Proto": "https"})
    assert "Secure" not in r.headers["Set-Cookie"]


async def test_login_is_rate_limited_per_client_and_per_account(anon):
    for _ in range(5):
        assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": "bad"})).status == 401
    r = await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD})
    assert r.status == 429 and int(r.headers["Retry-After"]) > 0          # even the right password is refused now
    # a different client address is not blocked by the per-address bucket, but the account bucket still holds
    r = await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
                        headers={"X-Forwarded-For": "203.0.113.9"})
    assert r.status == 429
    # ...and a client that keeps guessing other names is stopped by its own address
    for i in range(5):
        await anon.post("/api/auth/login", json={"username": f"user{i}", "password": "x"})
    r = await anon.post("/api/auth/login", json={"username": "someone", "password": "x"})
    assert r.status == 429


async def test_rate_limit_window_expires(anon):
    auth = anon.app["auth"]
    t = [1000.0]
    auth.clock = auth.limiter.clock = lambda: t[0]
    for _ in range(5):
        await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": "bad"})
    assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD})).status == 429
    t[0] += 16 * 60
    assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD})).status == 200


async def test_session_expires(anon):
    auth = anon.app["auth"]
    t = [2000.0]
    auth.clock = lambda: t[0]
    await login(anon)
    assert (await anon.get("/api/status")).status == 200
    t[0] += 11.9 * 3600
    assert (await anon.get("/api/status")).status == 200
    t[0] += 0.2 * 3600
    assert (await anon.get("/api/status")).status == 401
    assert anon.app["db"].one("SELECT COUNT(*) c FROM sessions")["c"] == 0      # expired row is removed


async def test_logout_ends_the_session(anon):
    await login(anon)
    assert (await anon.post("/api/auth/logout")).status == 200
    assert (await anon.get("/api/status")).status == 401


async def test_csrf_token_and_origin_are_required_for_changes(anon):
    info = await login(anon)
    del anon.session.headers["X-CSRF-Token"]
    assert (await anon.post("/api/schedule/skip")).status == 403
    assert (await anon.put("/api/settings", json={"stream": {"fps": 30}}, headers={"X-CSRF-Token": "wrong"})).status == 403
    good = {"X-CSRF-Token": info["csrf"]}
    assert (await anon.put("/api/settings", json={"stream": {"fps": 30}}, headers=good)).status == 200
    evil = {**good, "Origin": "https://evil.example"}
    assert (await anon.put("/api/settings", json={"stream": {"fps": 31}}, headers=evil)).status == 403
    same = {**good, "Origin": f"http://127.0.0.1:{anon.port}"}
    assert (await anon.put("/api/settings", json={"stream": {"fps": 31}}, headers=same)).status == 200
    assert (await anon.get("/api/status")).status == 200          # reads need no token
    assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD},
                            headers={"Origin": "https://evil.example"})).status == 403


async def test_login_requires_json(anon):
    r = await anon.post("/api/auth/login", data="username=admin&password=x")
    assert r.status == 415


async def test_security_headers(anon):
    r = await anon.get("/login")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["X-Frame-Options"] == "DENY"
    assert "script-src 'self'" in r.headers["Content-Security-Policy"] and "unsafe-inline" not in r.headers["Content-Security-Policy"]
    r = await anon.get("/api/auth/state")
    assert r.headers["Cache-Control"] == "no-store"


async def test_change_password_ends_other_sessions_and_checks_current(anon):
    await login(anon)
    other = TestClient(TestServer(anon.app))
    await other.start_server()
    try:
        await login(other)
        assert (await other.get("/api/status")).status == 200
        r = await anon.post("/api/auth/password", json={"current": "wrong", "new": "another-long-password"})
        assert r.status == 403
        r = await anon.post("/api/auth/password", json={"current": ADMIN_PASSWORD, "new": "short"})
        assert r.status == 400
        r = await anon.post("/api/auth/password", json={"current": ADMIN_PASSWORD, "new": "another-long-password"})
        assert r.status == 200
        assert (await anon.get("/api/status")).status == 200          # this session survives
        assert (await other.get("/api/status")).status == 401         # the other one is gone
        assert (await anon.post("/api/auth/logout")).status == 200
        assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": ADMIN_PASSWORD})).status == 401
        assert (await anon.post("/api/auth/login", json={"username": ADMIN_USER, "password": "another-long-password"})).status == 200
    finally:
        await other.close()


async def test_first_run_setup_with_one_time_token(tmp_path, fake):
    app = create_app(make_config(tmp_path), yt=YouTube(extractor=fake))
    c = TestClient(TestServer(app))
    await c.start_server()
    try:
        token = app["auth"].setup_token
        assert token and (await (await c.get("/api/auth/state")).json())["setup_required"] is True
        r = await c.get("/", allow_redirects=False)
        assert r.status == 302 and r.headers["Location"] == "/setup"
        assert (await c.get("/api/status")).status == 401
        assert (await c.post("/api/auth/login", json={"username": "admin", "password": "admin"})).status == 401
        body = {"username": "alice", "password": "a-long-enough-password"}
        assert (await c.post("/api/auth/setup", json={**body, "token": "wrong"})).status == 403
        assert (await c.post("/api/auth/setup", json={**body, "token": token, "password": "short"})).status == 400
        r = await c.post("/api/auth/setup", json={**body, "token": token})
        assert r.status == 200 and (await c.get("/api/status")).status == 200      # signed in straight away
        assert app["auth"].setup_token is None
        # setup is closed for good, even with the old token
        r = await c.post("/api/auth/setup", json={**body, "token": token, "username": "mallory"})
        assert r.status == 409 and app["auth"].user_count() == 1
    finally:
        await c.close()


async def test_admin_from_environment_only_when_no_users_exist(tmp_path, fake):
    cfg = make_config(tmp_path)
    cfg.admin_user, cfg.admin_password = "operator", "legacy-pass"
    app = create_app(cfg, yt=YouTube(extractor=fake))
    app["auth"].bootstrap()
    assert [u["username"] for u in app["auth"].users()] == ["operator"] and app["auth"].setup_token is None
    cfg.admin_user, cfg.admin_password = "someone-else", "other-pass"
    app["auth"].bootstrap()                                   # changing the variables later does not add or reset anyone
    assert [u["username"] for u in app["auth"].users()] == ["operator"]
    assert verify_password("legacy-pass", app["db"].one("SELECT pw_hash FROM users")["pw_hash"])
    app["db"].close()


async def test_passwords_are_stored_as_salted_scrypt(anon):
    row = anon.app["db"].one("SELECT pw_hash FROM users")
    assert row["pw_hash"].startswith("scrypt$") and ADMIN_PASSWORD not in row["pw_hash"]
    assert hash_password("same") != hash_password("same")
    assert verify_password("same", hash_password("same")) and not verify_password("other", hash_password("same"))
    assert not verify_password("x", "garbage")
    await login(anon)
    sid = anon.app["db"].one("SELECT id FROM sessions")["id"]
    assert sid not in str(anon.session.cookie_jar.filter_cookies(anon.make_url("/")))     # only the hash is stored


def test_cli_creates_and_resets_users(tmp_path, monkeypatch, capsys):
    cfg = make_config(tmp_path)
    monkeypatch.setenv("ADMIN_NEW_PASSWORD", "cli-created-password")
    assert admin_cli.run(["create-user", "carol"], cfg) == 0
    assert admin_cli.run(["create-user", "carol"], cfg) == 1                      # duplicate
    monkeypatch.setenv("ADMIN_NEW_PASSWORD", "cli-second-password")
    assert admin_cli.run(["reset-password", "carol"], cfg) == 0
    assert admin_cli.run(["reset-password", "nobody"], cfg) == 1
    assert admin_cli.run(["list-users"], cfg) == 0 and "carol" in capsys.readouterr().out
    assert admin_cli.run(["bogus"], cfg) == 2
    assert admin_cli.run(["delete-user", "carol"], cfg) == 1                      # never delete the last administrator
