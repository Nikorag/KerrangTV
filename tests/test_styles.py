"""Programming styles: reusable schedule settings, per-channel overrides, the new style fields, and the upgrade."""
import json
import random
import time
from datetime import datetime, UTC

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.db import SCHEMA_VERSION, open_db
from app.main import create_app
from app.scheduler import Scheduler
from app.settings import CHANNELS, DEFAULTS, _merge, validate_style_config
from app.youtube import YouTube

from .conftest import Clock, login, make_config, populate, vid

BUILTIN = ["kerrang", "scuzz", "prock"]


async def serve(tmp_path, fake, videos=60, artists=20):
    cfg = make_config(tmp_path)
    app = create_app(cfg, yt=YouTube(extractor=fake))
    if not app["db"].one("SELECT 1 FROM items LIMIT 1"):
        populate(app["db"], videos=videos, artists=artists)
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    return c


@pytest.fixture
async def client(tmp_path, fake):
    c = await serve(tmp_path, fake)
    yield c
    await c.close()


async def jget(client, path):
    r = await client.get(path)
    assert r.status == 200, await r.text()
    return await r.json()


async def mk(client, name, config=None, **kw):
    r = await client.post("/api/styles", json={"name": name, "config": config or {}, **kw})
    assert r.status == 201, await r.text()
    return (await r.json())["style"]


async def follow(client, slug, style, **kw):
    r = await client.put(f"/api/channels/{slug}/style", json={"style": style, **kw})
    assert r.status == 200, await r.text()
    return await r.json()


def sched_of(client, slug):
    return client.app["channels"][slug].settings["schedule"]


def queued(client, slug, col="genre"):
    s = client.app["channels"][slug].sched
    rows = s.db.q(f"SELECT i.{col} v FROM timeline t JOIN items i ON i.id=t.item_id WHERE t.state='scheduled' "
                  "AND t.start>? AND i.category='music_video'", (time.time(),))      # what is on air now finishes first
    return [r["v"] for r in rows]


# ----------------------------------------------------------- the upgrade
async def test_existing_channels_become_styles_with_the_same_schedule(tmp_path):
    cfg = make_config(tmp_path)
    cfg.ensure_dirs()
    db = open_db(cfg)
    populate(db, videos=30, artists=10)
    saved = {"artist_gap": 17, "genre_weights": {"emo": 9.0}}
    # a version-5 database: no styles, schedules saved the old way (whole section under the channel's key)
    want = {}
    for c in CHANNELS:
        slug = c["slug"]
        key = "schedule" if slug == "kerrang" else f"{slug}:schedule"
        base = _merge(json.loads(json.dumps(DEFAULTS["schedule"])), c.get("schedule") or {})
        if slug in ("kerrang", "scuzz"):
            want[slug] = _merge(base, saved)
            db.x("INSERT INTO settings(key,value) VALUES(?,?)", (key, json.dumps(want[slug])))
        else:
            want[slug] = base
    db.x("DELETE FROM channels WHERE 1=0")
    db.x("DROP TABLE styles")
    db.x("ALTER TABLE channels DROP COLUMN style_id")
    db.x("UPDATE meta SET value='5' WHERE key='schema_version'")
    db.close()
    app = create_app(cfg, yt=YouTube(extractor=lambda *a, **k: {}))
    try:
        db = app["db"]
        assert db.schema_version() == SCHEMA_VERSION
        names = {r["slug"]: r["name"] for r in db.q("SELECT c.slug, s.name FROM channels c JOIN styles s ON s.id=c.style_id")}
        assert names == {"kerrang": "Kerrang! TV 00s", "scuzz": "Scuzz 00s", "prock": "P-Rock 00s"}
        for slug in BUILTIN:
            assert app["channels"][slug].settings["schedule"] == want[slug], slug       # identical to before
            assert app["channels"][slug].settings.overrides() == {}
        # the saved rows were folded into the styles, which hold only what differs from the defaults
        cfg_k = json.loads(db.one("SELECT s.config FROM styles s JOIN channels c ON c.style_id=s.id WHERE c.slug='kerrang'")["config"])
        assert cfg_k["artist_gap"] == 17 and "lookahead_items" not in cfg_k
        assert not db.one("SELECT 1 FROM settings WHERE key IN ('schedule','scuzz:schedule')")
    finally:
        app["db"].close()


async def test_a_fresh_install_starts_with_a_style_per_channel(client):
    rows = (await jget(client, "/api/styles"))["styles"]
    assert sorted(s["channels"][0] for s in rows) == sorted(BUILTIN) and all(len(s["channels"]) == 1 for s in rows)
    ch = {c["slug"]: c for c in (await jget(client, "/api/channels"))["channels"]}
    assert ch["scuzz"]["style"]["name"] == "Scuzz 00s" and ch["scuzz"]["overrides"] == []
    assert sched_of(client, "scuzz")["genre_weights"]["metal"] == 3.0                      # Scuzz is still Scuzz


# ------------------------------------------------------------ style rules
async def test_style_names_copies_and_deletion(client):
    a = await mk(client, "Weekend Warriors", {"artist_gap": 9}, description="loud")
    assert a["config"] == {"artist_gap": 9} and a["channels"] == [] and a["description"] == "loud"
    assert (await client.post("/api/styles", json={"name": "weekend warriors"})).status == 409
    assert (await client.post("/api/styles", json={"name": " "})).status == 400
    dup = (await (await client.post(f"/api/styles/{a['id']}/duplicate", json={})).json())["style"]
    assert dup["name"] == "Weekend Warriors (copy)" and dup["config"] == {"artist_gap": 9}
    r = await client.patch(f"/api/styles/{a['id']}", json={"name": "Renamed", "config": {"artist_gap": 4}})
    assert (await r.json())["style"]["config"] == {"artist_gap": 4}
    assert (await client.patch(f"/api/styles/{a['id']}", json={"name": "Scuzz 00s"})).status == 409
    # from an existing channel's current schedule
    cp = await mk(client, "Like Scuzz", from_channel="scuzz")
    assert cp["config"]["genre_weights"]["metal"] == 3.0 and cp["config"]["interstitial_every"] == 5
    assert "timezone" not in cp["config"]
    cp2 = await mk(client, "Like Like Scuzz", from_style=cp["id"])
    assert cp2["config"] == cp["config"]
    assert (await client.get("/api/styles/9999")).status == 404
    # a style channels follow cannot be deleted
    await follow(client, "prock", a["id"])
    r = await client.delete(f"/api/styles/{a['id']}")
    assert r.status == 409 and "prock" in (await r.json())["error"]
    await follow(client, "prock", None)
    assert (await client.delete(f"/api/styles/{a['id']}")).status == 200


async def test_the_style_api_needs_a_session(client):
    anon = TestClient(client.server)
    for method, path in (("get", "/api/styles"), ("post", "/api/styles"), ("get", "/api/channels/scuzz/style"),
                         ("put", "/api/channels/scuzz/style")):
        assert (await getattr(anon, method)(path)).status in (401, 403), path


# ------------------------------------------------------ reuse and overrides
async def test_one_style_shared_by_two_channels(client):
    s = await mk(client, "Shared", {"artist_gap": 11, "exclude_genres": ["punk"]})
    await follow(client, "scuzz", s["id"])
    await follow(client, "prock", s["id"], reset_overrides=True)
    for slug in ("scuzz", "prock"):
        assert sched_of(client, slug)["artist_gap"] == 11
        assert "punk" not in queued(client, slug)
    # editing the style reaches both, and each re-plans
    r = await client.patch(f"/api/styles/{s['id']}", json={"config": {"artist_gap": 5, "exclude_genres": ["metal"]}})
    assert r.status == 200
    for slug in ("scuzz", "prock"):
        assert sched_of(client, slug)["artist_gap"] == 5
        assert "metal" not in queued(client, slug)
    assert sorted((await jget(client, f"/api/styles/{s['id']}"))["style"]["channels"]) == ["prock", "scuzz"]
    # the third channel is untouched
    assert sched_of(client, "kerrang")["artist_gap"] == DEFAULTS["schedule"]["artist_gap"]


async def test_a_channel_override_wins_and_stays_small(client):
    s = await mk(client, "Base", {"artist_gap": 11, "repeat_minutes": 100})
    await follow(client, "scuzz", s["id"], reset_overrides=True)
    await follow(client, "prock", s["id"], reset_overrides=True)
    r = await client.put("/api/settings?channel=scuzz", json={"schedule": {"artist_gap": 2}})
    assert r.status == 200
    assert sched_of(client, "scuzz")["artist_gap"] == 2 and sched_of(client, "prock")["artist_gap"] == 11
    info = await jget(client, "/api/channels/scuzz/style")
    assert info["overrides"] == ["artist_gap"] and info["style"]["id"] == s["id"]       # only the difference is kept
    stored = json.loads(client.app["db"].one("SELECT value FROM settings WHERE key='scuzz:schedule'")["value"])
    assert stored == {"artist_gap": 2}
    # a later change to the style still reaches the channel, except where it overrides
    await client.patch(f"/api/styles/{s['id']}", json={"config": {"artist_gap": 7, "repeat_minutes": 50}})
    assert sched_of(client, "scuzz")["repeat_minutes"] == 50 and sched_of(client, "scuzz")["artist_gap"] == 2
    assert sched_of(client, "prock")["artist_gap"] == 7
    # setting it back to the style's value drops the override
    await client.put("/api/settings?channel=scuzz", json={"schedule": {"artist_gap": 7}})
    assert (await jget(client, "/api/channels/scuzz/style"))["overrides"] == []
    # reset clears them all
    await client.put("/api/settings?channel=scuzz", json={"schedule": {"artist_gap": 3, "repeat_minutes": 9}})
    assert (await jget(client, "/api/channels/scuzz/style"))["overrides"] == ["artist_gap", "repeat_minutes"]
    r = await client.post("/api/channels/scuzz/style/reset")
    assert (await r.json())["overrides"] == [] and sched_of(client, "scuzz")["artist_gap"] == 7


async def test_the_original_channel_overrides_the_same_way(client):
    r = await client.put("/api/settings", json={"schedule": {"artist_gap": 3}})
    assert r.status == 200
    assert sched_of(client, "kerrang")["artist_gap"] == 3
    assert json.loads(client.app["db"].one("SELECT value FROM settings WHERE key='schedule'")["value"]) == {"artist_gap": 3}
    got = (await jget(client, "/api/settings"))["settings"]["schedule"]
    assert got["artist_gap"] == 3 and got["interstitial_every"] == DEFAULTS["schedule"]["interstitial_every"]


async def test_a_channel_with_no_style_uses_the_defaults_and_can_still_be_edited(client):
    await client.post("/api/channels", json={"name": "Plain"})
    assert sched_of(client, "plain") == DEFAULTS["schedule"]
    await client.put("/api/settings?channel=plain", json={"schedule": {"artist_gap": 1}})
    assert sched_of(client, "plain")["artist_gap"] == 1
    ch = {c["slug"]: c for c in (await jget(client, "/api/channels"))["channels"]}
    assert ch["plain"]["style"] is None and ch["plain"]["overrides"] == ["artist_gap"]
    s = await mk(client, "Later", {"artist_gap": 8})
    await follow(client, "plain", s["id"])                         # overrides are kept when a style is assigned
    assert sched_of(client, "plain")["artist_gap"] == 1
    await follow(client, "plain", None)
    assert (await client.put("/api/channels/plain/style", json={"style": 999})).status == 404
    assert (await client.put("/api/channels/ghost/style", json={"style": None})).status == 404


async def test_a_copied_channel_follows_the_same_style_with_the_same_overrides(client):
    await client.put("/api/settings?channel=scuzz", json={"schedule": {"artist_gap": 2}})
    r = await client.post("/api/channels/scuzz/duplicate", json={"name": "Scuzz Two"})
    assert r.status == 201
    c = (await r.json())["channel"]
    assert c["style"]["name"] == "Scuzz 00s" and c["overrides"] == ["artist_gap"]
    assert sched_of(client, "scuzz_two") == sched_of(client, "scuzz")
    # deleting that channel leaves the style (and the other channel) alone
    assert (await client.delete("/api/channels/scuzz_two?confirm=scuzz_two")).status == 200
    assert client.app["db"].one("SELECT 1 FROM styles WHERE name='Scuzz 00s'")
    assert not client.app["db"].one("SELECT 1 FROM settings WHERE key='scuzz_two:schedule'")


# ----------------------------------------------- a style never reaches a library
async def test_a_style_cannot_name_libraries_and_cannot_widen_a_channels_music(client):
    for bad in ({"libraries": ["main"]}, {"library": 1}, {"nonsense": 1}):
        r = await client.post("/api/styles", json={"name": "Sneaky", "config": bad})
        assert r.status == 400, bad
    assert "libraries" in (await (await client.post("/api/styles", json={"name": "Sneaky", "config": {"libraries": [1]}})).json())["error"]
    s = await mk(client, "Wide", {"genre_weights": {"metal": 100}})
    lib = (await (await client.post("/api/libraries", json={"name": "Small"})).json())["library"]["id"]
    ids = [r["id"] for r in client.app["db"].q("SELECT id FROM items WHERE category='music_video' LIMIT 5")]
    await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
    await client.put("/api/channels/prock/libraries", json={"libraries": [lib]})
    await follow(client, "prock", s["id"])
    assert {i["id"] for i in client.app["channels"]["prock"].sched._pools()[0]} == set(ids)
    assert "libraries" not in sched_of(client, "prock")
    with pytest.raises(ValueError):
        validate_style_config({"libraries": [1]})


# ------------------------------------------------------------ new fields
def make_sched(db, settings, cfg, clock=None):
    settings.update({"schedule": cfg})
    clock = clock or Clock()
    return Scheduler(db, settings, rng=random.Random(5), clock=clock), clock


def test_exclusions_are_hard(db, settings):
    populate(db, videos=60, artists=20)
    banned_vid = vid(0)
    s, clock = make_sched(db, settings, {"exclude_genres": ["punk"], "exclude_artists": ["artist 1"],
                                         "exclude_tracks": [banned_vid], "interstitial_every": 0})
    seen = []
    for _ in range(6):
        s.ensure()
        clock.t += 3600
    rows = db.q("SELECT i.genre, i.artist, i.video_id FROM timeline t JOIN items i ON i.id=t.item_id")
    seen = [dict(r) for r in rows]
    assert len(seen) > 20
    assert not [r for r in seen if r["genre"] == "punk" or r["artist"].lower() == "artist 1" or r["video_id"] == banned_vid]
    # audience offers obey the same exclusions
    assert not [v for v in s.eligible_videos() if v["genre"] == "punk" or v["video_id"] == banned_vid]


def test_excluding_everything_leaves_nothing_to_air(db, settings):
    populate(db, videos=12, artists=6, interstitials=0)
    s, _ = make_sched(db, settings, {"exclude_genres": ["nu-metal", "pop-punk", "emo", "alt-rock", "metal", "punk"]})
    assert s.pick(1_750_000_000, []) is None


def test_decade_and_track_weights(db, settings):
    populate(db, videos=30, artists=10)
    s, _ = make_sched(db, settings, {"decade_weights": {"2000s": 4, "2010": 0}, "track_weights": {vid(3): 0.5},
                                     "year_weights": []})
    cfg = s._cfg_at(1_750_000_000)
    by = {r["video_id"]: dict(r) for r in db.q("SELECT * FROM items WHERE category='music_video'")}
    assert s._weight(by[vid(0)], cfg) == pytest.approx(4.0)           # year 2000
    assert s._weight(by[vid(3)], cfg) == pytest.approx(2.0)           # decade 4x, track 0.5x
    db.update_item(by[vid(1)]["id"], year=2012)
    assert s._weight({**by[vid(1)], "year": 2012}, cfg) == 0.0        # 2010s switched off
    db.update_item(by[vid(2)]["id"], year=1995)
    assert s._weight({**by[vid(2)], "year": 1995}, cfg) == 1.0        # unlisted decade: unchanged


def test_dayparts_weekend_and_late_night(db, settings):
    populate(db, videos=30, artists=10)
    sun_afternoon = datetime(2025, 6, 15, 15, 0, tzinfo=UTC).timestamp()      # a Sunday
    mon_afternoon = sun_afternoon + 86400
    mon_2am = datetime(2025, 6, 16, 2, 0, tzinfo=UTC).timestamp()             # Sunday night's tail
    tue_2am = mon_2am + 86400
    s, _ = make_sched(db, settings, {"timezone": "UTC", "year_weights": [], "dayparts": [
        {"name": "Weekend", "days": [5, 6], "start": "00:00", "end": "00:00", "genre_weights": {"metal": 5}},
        {"name": "Late night", "days": list(range(7)), "start": "23:00", "end": "05:00",
         "genre_weights": {"emo": 3}, "artist_weights": {"Artist 4": 2}, "decade_weights": {"2000s": 0.5}},
        {"name": "Off", "enabled": False, "genre_weights": {"punk": 0}}]})
    item = {"genre": "metal", "artist": "Artist 4", "year": 2003, "weight": 1.0}
    emo = {"genre": "emo", "artist": "Artist 4", "year": 2003, "weight": 1.0}
    w = lambda it, ts: s._weight(it, s._cfg_at(ts))  # noqa: E731
    assert w(item, sun_afternoon) == pytest.approx(5.0)                    # weekend
    assert w(item, mon_afternoon) == pytest.approx(1.0)                    # weekday daytime: nothing applies
    assert w(emo, mon_2am) == pytest.approx(3 * 2 * 0.5)                   # late night, past midnight, on a Monday
    assert w(emo, tue_2am) == pytest.approx(3 * 2 * 0.5)
    assert w({**emo, "genre": "punk"}, sun_afternoon) == pytest.approx(1.0)  # the disabled daypart does nothing
    # Sunday 02:00 is both: Saturday night's late night (day before = Saturday, in [0..6]) and Sunday's weekend
    sun_2am = sun_afternoon - 13 * 3600
    assert w({**item, "genre": "metal"}, sun_2am) == pytest.approx(5.0 * 2 * 0.5)


def test_styles_without_the_new_fields_schedule_as_before(db, settings, clock):
    populate(db, videos=60, artists=20)
    cfg = settings["schedule"]
    for k in ("decade_weights", "track_weights", "dayparts", "exclude_genres", "exclude_artists", "exclude_tracks"):
        assert not cfg[k]
    s = Scheduler(db, settings, rng=random.Random(9), clock=clock)
    assert s._cfg_at(clock.t) is s.settings["schedule"]                  # no copy, no daypart work
    s.ensure()
    assert s.now_playing()


@pytest.mark.parametrize("bad", [
    {"decade_weights": {"nineties": 1}}, {"decade_weights": {"1990s": -1}}, {"track_weights": {"x": "a"}},
    {"exclude_genres": "punk"}, {"exclude_artists": [1]}, {"exclude_tracks": {"a": 1}},
    {"dayparts": "weekend"}, {"dayparts": [{"start": "25:00"}]}, {"dayparts": [{"days": [7]}]},
    {"dayparts": [{"genre_weights": {"x": -1}}]}, {"dayparts": [1]}, {"artist_gap": -1}])
async def test_bad_style_settings_are_refused(client, bad):
    r = await client.post("/api/styles", json={"name": "Bad", "config": bad})
    assert r.status == 400, bad
    s = await mk(client, "Fine")
    assert (await client.patch(f"/api/styles/{s['id']}", json={"config": bad})).status == 400
    assert (await client.put("/api/settings?channel=scuzz", json={"schedule": bad})).status == 400
