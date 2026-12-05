"""The audience-facing and administrator HTTP APIs, end to end through the real app."""
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.main import create_app
from app.youtube import YouTube

from .conftest import login, make_config, populate

PUB = "/api/v1/public"
ADM = "/api/v1/admin/audience"


@pytest.fixture
async def env(tmp_path, fake):
    cfg = make_config(tmp_path)
    cfg.audience_public_url = "https://tv.example.com"
    app = create_app(cfg, yt=YouTube(extractor=fake))
    populate(app["db"], videos=120, artists=60)
    admin = TestClient(TestServer(app))
    await admin.start_server()
    await login(admin)
    for ch in app["channels"].values():
        ch.sched.ensure()
    clients = []

    async def viewer():
        c = TestClient(admin.server)                       # same server, its own cookie jar = its own phone
        clients.append(c)
        return c

    admin.viewer = viewer
    admin.cfg = cfg
    yield admin
    for c in clients:
        await c.close()
    await admin.close()


def jpost(c, path, data, **kw):
    return c.post(path, json=data, **kw)


async def test_public_endpoints_need_no_login_but_admin_ones_do(env):
    v = await env.viewer()
    assert (await v.get(f"{PUB}/channels/kerrang")).status == 200
    assert (await v.get("/i/kerrang")).status == 200
    for path in (ADM, f"{ADM}/polls", f"{ADM}/messages", f"{ADM}/requests", f"{ADM}/stats", f"{ADM}/blocks",
                 f"{ADM}/qr/kerrang.png", f"{ADM}/polls/candidates"):
        assert (await v.get(path)).status == 401, path
    for path, body in ((f"{ADM}/polls", {"channel": "kerrang"}), (f"{ADM}/messages/moderate", {"ids": [1], "status": "approved"}),
                       (f"{ADM}/requests/1/approve", {}), (f"{ADM}/polls/1/close", {}), (f"{ADM}/blocks", {"nick": "x"}),
                       ("/api/settings", {})):
        r = await v.post(path, json=body) if path != "/api/settings" else await v.put(path, json=body)
        assert r.status == 401, path
    assert (await v.delete(f"{ADM}/blocks/1")).status == 401


async def test_admin_api_needs_csrf_token_for_changes(env):
    tok = env.session.headers.pop("X-CSRF-Token")
    assert (await env.get(f"{ADM}/messages")).status == 200
    assert (await jpost(env, f"{ADM}/polls", {"channel": "kerrang"})).status == 403
    assert (await jpost(env, f"{ADM}/messages/moderate", {"ids": [1], "status": "approved"})).status == 403
    env.session.headers["X-CSRF-Token"] = tok
    assert (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False})).status == 201


async def test_channel_info_for_the_phone_page(env):
    v = await env.viewer()
    d = await (await v.get(f"{PUB}/channels/scuzz")).json()
    assert d["name"] == "Scuzz 00s" and d["accent"] == "#FF2A2A" and d["messages"]["max_chars"] == 160
    assert d["vote"]["open_token"] is None
    assert (await v.get(f"{PUB}/channels/nope")).status == 404
    assert (await v.get("/i/nope")).status == 404
    r = await v.get("/i/kerrang")
    assert "text/html" in r.headers["Content-Type"] and "script-src 'self'" in r.headers["Content-Security-Policy"]
    assert "unsafe-inline" not in r.headers["Content-Security-Policy"]
    assert (await v.get("/p/phone.js")).status == 200 and (await v.get("/p/PressStart2P.ttf")).status == 200


async def test_message_flow_over_http_moderation_and_ticker(env):
    v = await env.viewer()
    r = await jpost(v, f"{PUB}/channels/kerrang/messages", {"nick": "Dave", "message": "Play more Slipknot!"})
    d = await r.json()
    assert r.status == 200 and d["ok"] and d["moderated"] is True and "kd" in {c.key for c in v.session.cookie_jar}
    q = (await (await env.get(f"{ADM}/messages?channel=kerrang&status=pending")).json())
    assert [m["body"] for m in q["messages"]] == ["Play more Slipknot!"] and "ip_hash" not in q["messages"][0]
    assert (await (await env.get(f"{ADM}/messages?channel=scuzz")).json())["messages"] == []
    mid = q["messages"][0]["id"]
    assert (await jpost(env, f"{ADM}/messages/moderate", {"ids": [mid], "status": "approved"})).status == 200
    env.app["channels"]["kerrang"].settings.update({"interaction": {"ticker_min_age": 0}})
    got = env.app["audience"].claim_ticker("kerrang", env.app["audience"].clock() + 1)
    assert [m["body"] for m in got] == ["Play more Slipknot!"]
    assert (await jpost(env, f"{ADM}/messages/moderate", {"ids": [], "status": "approved"})).status == 400
    assert (await jpost(env, f"{ADM}/messages/moderate", {"ids": [mid], "status": "bogus"})).status == 400


async def test_public_input_is_validated_strictly(env):
    v = await env.viewer()
    url = f"{PUB}/channels/kerrang/messages"
    assert (await v.post(url, data="nick=a&message=hello there")).status == 415
    assert (await v.post(url, data="{not json", headers={"Content-Type": "application/json"})).status == 400
    assert (await v.post(url, data="[1,2]", headers={"Content-Type": "application/json"})).status == 400
    assert (await v.post(url, data='{"message": "' + "a" * 3000 + '"}', headers={"Content-Type": "application/json"})).status == 413
    assert (await jpost(v, url, {"nick": ["x"], "message": "hello there"})).status == 422
    assert (await jpost(v, url, {"nick": "a", "message": {"$gt": ""}})).status == 422
    assert (await jpost(v, url, {"nick": "a", "message": "x" * 200})).status == 422
    assert (await jpost(v, url, {"nick": "a", "message": "<script>"})).status == 422
    assert (await jpost(v, f"{PUB}/channels/kerrang/requests/song", {"item_id": "abc"})).status == 422
    assert (await jpost(v, f"{PUB}/channels/kerrang/requests/song", {"item_id": 999999})).status == 422
    assert (await jpost(v, f"{PUB}/polls/zzzzzzzz/vote", {"choice": "x"})).status == 422
    assert (await jpost(v, f"{PUB}/channels/ghost/messages", {"message": "hello"})).status == 404


async def test_public_throttle_per_viewer(env):
    env.app["audience"].base_settings.update({"audience": {"public_requests_per_minute": 5}})
    v = await env.viewer()
    codes = [(await v.get(f"{PUB}/channels/kerrang")).status for _ in range(8)]
    assert codes[:5] == [200] * 5 and set(codes[5:]) == {429}
    r = await v.get(f"{PUB}/channels/kerrang")
    assert int(r.headers["Retry-After"]) >= 1


async def test_voting_over_http_one_vote_per_device_and_results_after_close(env):
    r = await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False, "duration": 60})
    poll = (await r.json())["poll"]
    assert poll["status"] == "open" and poll["url"] == f"https://tv.example.com/v/{poll['token']}"
    assert (await (await env.get(f"{PUB}/channels/kerrang" if False else f"{ADM}/polls?status=active")).json())["polls"][0]["id"] == poll["id"]
    a, b = await env.viewer(), await env.viewer()
    st = await (await a.get(f"{PUB}/polls/{poll['token']}")).json()
    assert st["status"] == "open" and len(st["choices"]) == 3 and st["voted"] is None and "results" not in st
    assert st["choices"][0]["art"].startswith("/api/v1/public/art/") and 0 < st["seconds_left"] <= 60
    assert (await (await a.get(f"{PUB}/channels/kerrang")).json())["vote"]["open_token"] == poll["token"]
    r = await jpost(a, f"{PUB}/polls/{poll['token']}/vote", {"choice": 2})
    assert r.status == 200 and (await r.json())["voted"] == 2
    r = await jpost(a, f"{PUB}/polls/{poll['token']}/vote", {"choice": 3})        # same phone, other choice
    assert r.status == 409 and (await r.json())["code"] == "already_voted"
    assert (await (await a.get(f"{PUB}/polls/{poll['token']}")).json())["voted"] == 2
    assert (await jpost(b, f"{PUB}/polls/{poll['token']}/vote", {"choice": 2})).status == 200
    assert (await jpost(b, f"{PUB}/polls/{poll['token']}/vote", {"choice": 7})).status == 422
    # an administrator closes it: decided like a normal close, results now visible to viewers
    closed = (await (await jpost(env, f"{ADM}/polls/{poll['id']}/close", {})).json())["poll"]
    assert closed["status"] == "closed" and closed["total_votes"] == 2 and closed["outcome"] == "queued"
    assert [c["votes"] for c in closed["choices"]] == [0, 2, 0] and closed["choices"][1]["winner"]
    st = await (await a.get(f"{PUB}/polls/{poll['token']}")).json()
    assert st["status"] == "closed" and [x["percent"] for x in st["results"]] == [0, 100, 0]
    assert (await jpost(a, f"{PUB}/polls/{poll['token']}/vote", {"choice": 1})).status in (409, 410)
    assert (await (await a.get(f"{PUB}/polls/nonexistent1")).json())["code"] == "no_poll"
    assert (await jpost(env, f"{ADM}/polls/{poll['id']}/close", {})).status == 409


async def test_admin_can_create_hand_picked_polls_and_cancel_them(env):
    cands = (await (await env.get(f"{ADM}/polls/candidates?q=song&channel=kerrang")).json())["tracks"]
    assert 2 <= len(cands) <= 12
    ids = [c["id"] for c in cands[:3]]
    r = await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False, "item_ids": ids, "min_votes": 4})
    p = (await r.json())["poll"]
    assert [c["item_id"] for c in p["choices"]] == ids and p["min_votes"] == 4
    assert (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False})).status == 409    # one active per channel
    assert (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "item_ids": ["x"]})).status == 400
    r = await jpost(env, f"{ADM}/polls/{p['id']}/cancel", {})
    assert (await r.json())["poll"]["status"] == "cancelled"
    hist = (await (await env.get(f"{ADM}/polls?channel=kerrang")).json())["polls"]
    assert hist[0]["status"] == "cancelled"
    assert (await jpost(env, f"{ADM}/polls", {"channel": "nope"})).status == 404


async def test_requests_over_http_search_submit_review_and_stats(env):
    v = await env.viewer()
    env.app["channels"]["kerrang"].settings.update({"interaction": {"request_repeat_minutes": 0}})   # item 11 may be on air
    env.app["db"].x("UPDATE items SET title='Mudslide Anthem', artist='Mud Band' WHERE id=11")
    env.app["db"].library_version += 1
    res = (await (await v.get(f"{PUB}/channels/kerrang/tracks?q=mudslide")).json())["tracks"]
    assert [t["title"] for t in res] == ["Mudslide Anthem"]
    r = await jpost(v, f"{PUB}/channels/kerrang/requests/song", {"item_id": res[0]["id"], "nick": "Kim"})
    d = await r.json()
    assert r.status == 200 and d["artist"] == "Mud Band"
    r = await jpost(await env.viewer(), f"{PUB}/channels/kerrang/requests/artist", {"artist": "Nonexistent Noise", "nick": "Lee"})
    assert (await r.json())["status"] == "unmatched"
    listing = await (await env.get(f"{ADM}/requests?channel=kerrang")).json()
    assert listing["counts"] == {"pending": 1, "unmatched": 1}
    song = next(x for x in listing["requests"] if x["kind"] == "song")
    assert (await jpost(env, f"{ADM}/requests/{song['id']}/prioritise", {})).status == 200
    r = await jpost(env, f"{ADM}/requests/{song['id']}/approve", {})
    assert r.status == 200 and (await r.json())["request"]["status"] == "approved"
    unmatched = next(x for x in listing["requests"] if x["kind"] == "artist")
    assert (await jpost(env, f"{ADM}/requests/{unmatched['id']}/approve", {})).status == 422        # needs an artist
    assert (await jpost(env, f"{ADM}/requests/{unmatched['id']}/reject", {})).status == 200
    assert (await jpost(env, f"{ADM}/requests/99999/approve", {})).status == 404
    st = await (await env.get(f"{ADM}/stats?channel=kerrang")).json()
    assert st["top_songs"][0]["title"] == "Mudslide Anthem" and st["requests"]["approved"] == 1
    # requests are switched off per channel
    env.app["channels"]["scuzz"].settings.update({"interaction": {"requests_enabled": False}})
    assert (await v.get(f"{PUB}/channels/scuzz/tracks?q=song")).status == 403


async def test_requests_never_play_immediately_they_only_queue(env):
    env.app["audience"].channels["kerrang"].broadcaster.clients.add(object())
    sched = env.app["channels"]["kerrang"].sched
    before = sched.now_playing()
    v = await env.viewer()
    tracks = (await (await v.get(f"{PUB}/channels/kerrang/tracks?q=song")).json())["tracks"]
    soon = {r["item_id"] for r in sched.upcoming(8)}
    pick = next(t for t in tracks if t["id"] not in soon and t["id"] != before["item_id"])
    d = await (await jpost(v, f"{PUB}/channels/kerrang/requests/song", {"item_id": pick["id"], "nick": "x"})).json()
    assert d["ok"]
    rid = (await (await env.get(f"{ADM}/requests?channel=kerrang")).json())["requests"][0]["id"]
    await jpost(env, f"{ADM}/requests/{rid}/approve", {})
    env.app["audience"].tick()
    after = sched.now_playing()
    assert after["id"] == before["id"] and after["start"] == before["start"]          # what is on air is untouched
    up = sched.upcoming(20)
    idx = next(i for i, r in enumerate(up) if r["origin"] == "request")
    assert idx >= 2


async def test_blocks_via_api(env):
    v = await env.viewer()
    await jpost(v, f"{PUB}/channels/kerrang/messages", {"nick": "Spammer", "message": "buy cheap watches now"})
    mid = (await (await env.get(f"{ADM}/messages")).json())["messages"][0]["id"]
    assert (await jpost(env, f"{ADM}/messages/{mid}/block", {"kind": "nick"})).status == 200
    blocks = (await (await env.get(f"{ADM}/blocks")).json())["blocks"]
    assert blocks[0]["kind"] == "nick" and blocks[0]["value"] == "spammer"
    assert (await (await env.get(f"{ADM}/messages")).json())["messages"][0]["status"] == "rejected"
    assert (await jpost(env, f"{ADM}/blocks", {"nick": "Another One"})).status == 201
    assert (await env.delete(f"{ADM}/blocks/{blocks[0]['id']}")).status == 200
    assert (await jpost(env, f"{ADM}/blocks", {"nick": "!!!"})).status == 400


async def test_overview_reports_qr_state_warnings_and_png(env):
    d = await (await env.get(ADM)).json()
    assert d["base_url"] == "https://tv.example.com" and d["base_source"] == "AUDIENCE_PUBLIC_URL" and d["warnings"] == []
    k = d["channels"]["kerrang"]
    assert k["qr"]["active"] and k["qr"]["url"] == "https://tv.example.com/i/kerrang" and k["qr"]["pixels"] > 60
    assert d["channels"]["scuzz"]["qr"]["url"].endswith("/i/scuzz")
    png = await env.get(f"{ADM}/qr/kerrang.png")
    assert png.status == 200 and (await png.read())[:4] == b"\x89PNG"
    assert (await env.get(f"{ADM}/qr/ghost.png")).status == 404
    # no usable public address: features switch off and the dashboard says why
    env.admin_cfg = env.app["cfg"]
    env.app["cfg"].audience_public_url = ""
    d = await (await env.get(ADM)).json()
    assert d["base_url"] is None and d["warnings"] and not d["channels"]["kerrang"]["qr"]["active"]
    assert (await env.get(f"{ADM}/qr/kerrang.png")).status == 404
    env.app["cfg"].public_url = "http://kerrang-tv-00s:8080"                              # a Docker hostname is never used
    assert (await (await env.get(ADM)).json())["base_url"] is None
    env.app["cfg"].public_url = "http://192.168.1.50:8080"
    d = await (await env.get(ADM)).json()
    assert d["base_url"] == "http://192.168.1.50:8080" and d["base_source"] == "PUBLIC_URL"


async def test_public_url_setting_overrides_environment_and_changes_qr_target(env):
    r = await env.put("/api/settings", json={"audience": {"public_url": "https://tv.mydomain.org"}})
    assert r.status == 200
    d = await (await env.get(ADM)).json()
    assert d["base_url"] == "https://tv.mydomain.org" and d["base_source"] == "setting"
    assert d["channels"]["prock"]["qr"]["url"] == "https://tv.mydomain.org/i/prock"
    assert (await env.put("/api/settings", json={"audience": {"public_url": "javascript:alert(1)"}})).status == 400


async def test_art_proxy_serves_cached_images_and_refuses_everything_else(env):
    v = await env.viewer()
    db = env.app["db"]
    db.x("UPDATE items SET thumbnail='https://evil.example/x.jpg' WHERE id=3")
    assert (await v.get(f"{PUB}/art/3")).status == 404                                  # only the thumbnail host is fetched
    assert (await v.get(f"{PUB}/art/99999")).status == 404
    ident = db.one("SELECT id FROM items WHERE category='ident'")["id"]
    assert (await v.get(f"{PUB}/art/{ident}")).status == 404                            # not music
    art = env.cfg.data_dir / "art"
    art.mkdir(parents=True, exist_ok=True)
    (art / "4.jpg").write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    r = await v.get(f"{PUB}/art/4")
    assert r.status == 200 and (await r.read()).startswith(b"\xff\xd8") and "max-age" in r.headers["Cache-Control"]


async def test_viewer_without_cookies_cannot_stuff_the_ballot_from_one_network(env):
    p = (await (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False})).json())["poll"]
    cap = env.app["channels"]["kerrang"].settings["interaction"]["votes_per_network"]
    codes = []
    for _ in range(cap + 3):
        fresh = await env.viewer()                                                       # a new cookie jar every time
        codes.append((await jpost(fresh, f"{PUB}/polls/{p['token']}/vote", {"choice": 1})).status)
    assert codes[:cap] == [200] * cap and set(codes[cap:]) == {429}


async def test_forwarded_headers_only_trusted_from_private_proxies(env):
    p = (await (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False})).json())["poll"]
    cap = env.app["channels"]["kerrang"].settings["interaction"]["votes_per_network"]
    # the test client is on loopback = a trusted proxy in 'auto' mode, so distinct CF-Connecting-IP values are distinct networks
    ok = 0
    for i in range(cap + 2):
        c = await env.viewer()
        r = await jpost(c, f"{PUB}/polls/{p['token']}/vote", {"choice": 1}, headers={"CF-Connecting-IP": f"198.51.100.{i + 1}"})
        ok += r.status == 200
    assert ok == cap + 2
    env.cfg.trust_proxy = "false"                                                        # ...but not when forwarding is not trusted
    p2 = (await (await jpost(env, f"{ADM}/polls/{p['id']}/cancel", {})).json())["poll"]
    p3 = (await (await jpost(env, f"{ADM}/polls", {"channel": "kerrang", "ident": False})).json())["poll"]
    codes = []
    for i in range(cap + 1):
        c = await env.viewer()
        codes.append((await jpost(c, f"{PUB}/polls/{p3['token']}/vote", {"choice": 1}, headers={"X-Forwarded-For": f"203.0.113.{i + 1}"})).status)
    assert p2["status"] == "cancelled" and codes[-1] == 429


async def test_admin_page_ships_the_audience_tab(env):
    page = await (await env.get("/")).text()
    assert 'id="audience"' in page and "/static/audience.js" in page
    js = await env.get("/static/audience.js")
    assert js.status == 200 and "AUD" in await js.text()


async def test_stills_api_is_private_and_lists_flagged_items(env):
    assert (await (await env.viewer()).get("/api/stills")).status == 401
    d = await (await env.get("/api/stills")).json()
    assert d["items"] == [] and d["unscanned"] > 0 and d["running"] is False
    r = await jpost(env, "/api/stills/scan", {"ids": []})
    assert r.status == 202 and (await r.json())["job"]["kind"] == "stills"
    env.app["db"].x("INSERT INTO stills(item_id, verdict, motion, changed, samples, scanned_at) VALUES(11,'still',0.2,0,7,1)")
    assert [i["id"] for i in (await (await env.get("/api/stills")).json())["items"]] == [11]
    await jpost(env, "/api/stills/keep", {"ids": [11]})
    assert (await (await env.get("/api/stills")).json())["items"] == []


async def test_master_switch_turns_all_audience_participation_off_and_on(env):
    v = await env.viewer()
    p = (await (await jpost(env, f"{ADM}/polls", {"channel": "kerrang"})).json())["poll"]
    ov = await (await env.get(ADM)).json()
    assert all(c["enabled"] for c in ov["channels"].values())
    # one channel off: its poll is cancelled, its phone page and submissions are closed, the others carry on
    r = await jpost(env, f"{ADM}/enabled", {"channel": "kerrang", "enabled": False})
    assert r.status == 200 and (await r.json())["channels"] == ["kerrang"]
    assert (await env.get(f"{ADM}/polls?channel=kerrang")).status == 200
    assert (await (await env.get(f"{ADM}/polls?channel=kerrang")).json())["polls"][0]["status"] == "cancelled"
    assert (await v.get(f"{PUB}/channels/kerrang")).status == 200
    info = await (await v.get(f"{PUB}/channels/kerrang")).json()
    assert info["enabled"] is False and not info["messages"]["enabled"] and not info["requests"]["enabled"]
    assert (await jpost(v, f"{PUB}/channels/kerrang/messages", {"nick": "Kim", "text": "hello"})).status in (403, 409, 422, 503)
    assert (await (await v.get(f"{PUB}/channels/scuzz")).json())["enabled"] is True
    ov = await (await env.get(ADM)).json()
    assert ov["channels"]["kerrang"]["enabled"] is False and ov["channels"]["kerrang"]["qr"]["active"] is False
    assert ov["channels"]["scuzz"]["enabled"] is True
    # nothing is drawn on screen while it is off
    k = env.app["channels"]["kerrang"]
    assert k.broadcaster._graphics({"category": "music_video", "source": "local"}, 0.0, 30.0) is None
    # everything off, then everything on again; the individual feature settings are untouched
    await jpost(env, f"{ADM}/enabled", {"enabled": False})
    assert not any(c["enabled"] for c in (await (await env.get(ADM)).json())["channels"].values())
    await jpost(env, f"{ADM}/enabled", {"enabled": True})
    ov = await (await env.get(ADM)).json()
    assert all(c["enabled"] and c["qr"]["active"] for c in ov["channels"].values())
    assert k.settings["interaction"]["messages_enabled"] is True
    assert (await jpost(env, f"{ADM}/enabled", {"enabled": "yes"})).status == 400
    assert (await jpost(env, f"{ADM}/enabled", {"channel": "nope", "enabled": False})).status == 404
    del p
