"""Libraries: shared tracks, the channel boundary, management API, statistics, duplicates, import/export, migration."""
import asyncio
import json
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.catalogue import norm_text, track_key
from app.db import SCHEMA_VERSION, _m5_libraries, open_db
from app.main import create_app
from app.youtube import YouTube

from .conftest import PG_URL, login, make_config, populate, vid

BUILTIN = ["kerrang", "scuzz", "prock"]


async def serve(tmp_path, fake, videos=40, artists=20):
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


async def mk(client, name, **kw):
    r = await client.post("/api/libraries", json={"name": name, **kw})
    assert r.status == 201, await r.text()
    return (await r.json())["library"]


def ids_of(client, slug):
    return {i["id"] for i in client.app["channels"][slug].sched._pools()[0]}


def item_ids(client, n, start=0):
    rows = client.app["db"].q("SELECT id FROM items WHERE category='music_video' ORDER BY id LIMIT ? OFFSET ?", (n, start))
    return [r["id"] for r in rows]


async def job_done(client, job):
    for _ in range(300):
        job = (await (await client.get(f"/api/jobs/{job['id']}")).json())["job"]
        if job["finished"]:
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("job did not finish")


# ------------------------------------------------------------------ defaults
async def test_a_fresh_install_has_a_main_library_assigned_to_every_channel(client):
    libs = (await jget(client, "/api/libraries"))
    assert [(l["slug"], l["tracks"]) for l in libs["libraries"]] == [("main", 40)] and libs["default"] == libs["libraries"][0]["id"]
    assert libs["libraries"][0]["channels"] == sorted(BUILTIN)
    # interstitials are not library tracks
    db = client.app["db"]
    assert db.one("SELECT COUNT(*) c FROM library_items")["c"] == 40


async def test_new_tracks_join_the_default_library_unless_told_otherwise(client):
    db = client.app["db"]
    a = db.insert_item(source="youtube", video_id=vid(5001), title="A", artist="X", duration=100, status="ok")
    other = (await mk(client, "Other"))["id"]
    b = db.insert_item(source="youtube", video_id=vid(5002), title="B", artist="X", duration=100, status="ok", libraries=[other])
    c = db.insert_item(source="youtube", video_id=vid(5003), title="C", artist="X", duration=100, status="ok", libraries=[])
    i = db.insert_item(source="local", location="x.mp4", title="id", duration=5, category="ident", status="ok")

    def libs(item):
        return {r["library_id"] for r in db.q("SELECT library_id FROM library_items WHERE item_id=?", (item,))}
    main = db.default_library_id()
    assert libs(a) == {main} and libs(b) == {other} and libs(c) == set() and libs(i) == set()
    res = await jget(client, "/api/items?library=none")
    assert [x["id"] for x in res["items"]] == [c]                   # the one track no channel can play


async def test_an_ident_refiled_as_a_music_video_joins_the_default_library(client):
    db = client.app["db"]
    i = db.insert_item(source="local", location="y.mp4", title="id", duration=5, category="ident", status="ok")
    db.update_item(i, category="music_video")
    assert db.one("SELECT 1 FROM library_items WHERE item_id=?", (i,))


# ---------------------------------------------------------- the channel boundary
async def test_a_channel_plays_only_from_its_assigned_libraries(client):
    ids = item_ids(client, 40)
    a = (await mk(client, "Rock"))["id"]
    b = (await mk(client, "Pop"))["id"]
    await client.post(f"/api/libraries/{a}/tracks", json={"ids": ids[:10]})
    await client.post(f"/api/libraries/{b}/tracks", json={"ids": ids[10:20]})
    r = await client.put("/api/channels/scuzz/libraries", json={"libraries": [a]})
    assert r.status == 200
    await client.put("/api/channels/prock/libraries", json={"libraries": ["pop"]})
    assert ids_of(client, "scuzz") == set(ids[:10]) and ids_of(client, "prock") == set(ids[10:20])
    assert ids_of(client, "kerrang") == set(ids)                    # still the main library
    # what actually goes to air respects the same boundary, including the plan made before the change
    for slug, want in (("scuzz", set(ids[:10])), ("prock", set(ids[10:20]))):
        s = client.app["channels"][slug].sched
        on_air = s.now_playing()["id"]          # what was already playing when the library changed finishes first
        rows = s.db.q("SELECT item_id FROM timeline WHERE state='scheduled' AND start>?", (time.time(),))
        music = ({r["item_id"] for r in rows} & set(ids)) - {on_air}
        assert music and music <= want, (slug, music - want)


async def test_a_library_no_channel_uses_never_airs(client):
    ids = item_ids(client, 40)
    spare = (await mk(client, "Spare"))["id"]
    await client.post(f"/api/libraries/{spare}/tracks", json={"ids": ids[:5]})
    await client.post("/api/libraries/main/tracks/remove", json={"ids": ids[:5]})
    for slug in BUILTIN:
        assert not (ids_of(client, slug) & set(ids[:5]))


async def test_a_channel_with_no_library_holds_on_its_slate_never_everything(client):
    r = await client.post("/api/channels", json={"name": "Empty", "libraries": []})
    assert r.status == 201
    c = (await r.json())["channel"]
    assert c["libraries"] == [] and "no library" in c["warnings"][0]
    ch = client.app["channels"]["empty"]
    assert ids_of(client, "empty") == set() and ch.sched.now_playing() is None
    assert ch.sched.pick(time.time(), []) is None
    # even with idents available it does not air them on their own
    assert any(client.app["db"].q("SELECT 1 FROM items WHERE category='ident'")) and ch.sched.now_playing() is None
    # an assigned library with nothing playable in it is called out too
    lib = (await mk(client, "Nothing yet"))["id"]
    r = await client.put("/api/channels/empty/libraries", json={"libraries": [lib]})
    assert r.status == 200
    c = (await jget(client, "/api/channels"))["channels"]
    empty = next(x for x in c if x["slug"] == "empty")
    assert "no playable tracks" in empty["warnings"][0]
    # adding tracks makes it play with no restart
    await client.post(f"/api/libraries/{lib}/tracks", json={"ids": item_ids(client, 6)})
    ch.sched.ensure()
    assert ch.sched.now_playing()["id"] in item_ids(client, 6)


async def test_new_channels_get_the_default_library_a_copy_shares_its_source(client):
    r = await client.post("/api/channels", json={"name": "Plain"})
    assert [l["slug"] for l in (await r.json())["channel"]["libraries"]] == ["main"]
    lib = (await mk(client, "Special"))["id"]
    await client.put("/api/channels/plain/libraries", json={"libraries": [lib]})
    r = await client.post("/api/channels/plain/duplicate", json={"name": "Plain Two"})
    assert [l["slug"] for l in (await r.json())["channel"]["libraries"]] == ["special"]
    r = await client.post("/api/channels/plain/duplicate", json={"name": "Plain Three", "libraries": ["main"]})
    assert [l["slug"] for l in (await r.json())["channel"]["libraries"]] == ["main"]      # the dialog can pick others
    r = await client.post("/api/channels", json={"name": "Chosen", "libraries": ["main", lib]})
    assert sorted(l["slug"] for l in (await r.json())["channel"]["libraries"]) == ["main", "special"]
    r = await client.post("/api/channels", json={"name": "Bad", "libraries": ["nope"]})
    assert r.status == 404


async def test_channels_sharing_a_library_keep_separate_timelines(client):
    k, s = client.app["channels"]["kerrang"].sched, client.app["channels"]["scuzz"].sched
    assert ids_of(client, "kerrang") == ids_of(client, "scuzz") and k.table != s.table
    kn, sn = k.now_playing(), s.now_playing()
    assert kn and sn
    s.skip_current()
    assert k.now_playing()["id"] == kn["id"]                         # skipping on one channel leaves the other alone
    assert s.db.one("SELECT COUNT(*) c FROM timeline WHERE state='scheduled'")["c"] > 0


# --------------------------------------------------------- shared tracks
async def test_a_track_in_two_libraries_is_one_row(client):
    db = client.app["db"]
    ids = item_ids(client, 5)
    lib = (await mk(client, "Second"))["id"]
    r = await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
    assert (await r.json())["added"] == 5
    again = await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
    assert (await again.json())["added"] == 0                        # already there
    assert db.one("SELECT COUNT(*) c FROM items WHERE category='music_video'")["c"] == 40
    assert {i["id"] for i in (await jget(client, f"/api/libraries/{lib}/tracks"))["items"]} == set(ids)
    # editing the shared track shows in both
    await client.patch(f"/api/items/{ids[0]}", json={"title": "Renamed"})
    first = (await jget(client, f"/api/libraries/{lib}/tracks?q=Renamed"))["items"]
    main = (await jget(client, "/api/libraries/main/tracks?q=Renamed"))["items"]
    assert [i["id"] for i in first] == [i["id"] for i in main] == [ids[0]]


async def test_copy_move_and_remove_tracks(client):
    ids = item_ids(client, 6)
    a, b = (await mk(client, "A"))["id"], (await mk(client, "B"))["id"]
    await client.post(f"/api/libraries/{a}/tracks", json={"ids": ids})
    r = await client.post(f"/api/libraries/{a}/tracks/copy", json={"to": b, "ids": ids[:3]})
    assert (await r.json())["added"] == 3
    r = await client.post(f"/api/libraries/{a}/tracks/move", json={"to": "b", "ids": ids[3:5]})
    assert (await r.json())["added"] == 2
    held = lambda lib: {i["id"] for i in client.app["db"].q(f"SELECT item_id id FROM library_items WHERE library_id={lib}")}  # noqa: E731
    assert held(a) == {ids[0], ids[1], ids[2], ids[5]} and held(b) == set(ids[:5])
    r = await client.post(f"/api/libraries/{a}/tracks/remove", json={"ids": [ids[0], 99999]})
    assert (await r.json())["removed"] == 1
    assert (await client.post(f"/api/libraries/{a}/tracks/move", json={"to": a, "ids": ids})).status == 400
    assert (await client.post(f"/api/libraries/{a}/tracks/move", json={"ids": ids})).status == 400
    assert (await client.post(f"/api/libraries/{a}/tracks", json={"ids": ["x"]})).status == 400


async def test_removing_tracks_replans_the_channels_that_used_them(client):
    ids = item_ids(client, 40)
    lib = (await mk(client, "Only these"))["id"]
    await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids[:8]})
    await client.put("/api/channels/scuzz/libraries", json={"libraries": [lib]})
    s = client.app["channels"]["scuzz"].sched

    def queued():
        rows = s.db.q("SELECT item_id FROM timeline WHERE state='scheduled' AND start>?", (time.time(),))
        return {r["item_id"] for r in rows} & set(ids)
    assert queued() and queued() <= set(ids[:8])
    gone = list(ids[:6])
    await client.post(f"/api/libraries/{lib}/tracks/remove", json={"ids": gone})
    assert queued() and not (queued() & set(gone)) and queued() <= set(ids[6:8])


async def test_deleting_a_library_keeps_the_tracks(client):
    db = client.app["db"]
    ids = item_ids(client, 4)
    lib = (await mk(client, "Temp"))["id"]
    await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
    await client.put("/api/channels/scuzz/libraries", json={"libraries": [lib, "main"]})
    r = await client.delete(f"/api/libraries/{lib}")
    assert r.status == 409 and "scuzz" in (await r.json())["error"]
    assert (await client.delete(f"/api/libraries/{lib}?force=1")).status == 200
    assert db.one("SELECT COUNT(*) c FROM items WHERE category='music_video'")["c"] == 40
    assert not db.one("SELECT 1 FROM channel_libraries WHERE library_id=?", (lib,))
    assert not db.one("SELECT 1 FROM library_items WHERE library_id=?", (lib,))
    assert (await client.get(f"/api/libraries/{lib}")).status == 404
    assert ids_of(client, "scuzz")                                   # it still has the main library


async def test_deleting_the_default_library_hands_the_role_on(client):
    db = client.app["db"]
    other = (await mk(client, "Other"))["id"]
    main = db.default_library_id()
    assert (await client.delete(f"/api/libraries/{main}?force=1")).status == 200
    assert db.default_library_id() == other


async def test_deleting_an_item_removes_it_from_its_libraries(client):
    db = client.app["db"]
    i = item_ids(client, 1)[0]
    await client.delete(f"/api/items/{i}")
    assert not db.one("SELECT 1 FROM library_items WHERE item_id=?", (i,))


async def test_duplicate_a_library_shares_its_tracks(client):
    ids = item_ids(client, 7)
    a = (await mk(client, "Source", genre="Rock", description="d"))["id"]
    await client.post(f"/api/libraries/{a}/tracks", json={"ids": ids})
    r = await client.post(f"/api/libraries/{a}/duplicate", json={})
    new = (await r.json())["library"]
    assert new["name"] == "Source (copy)" and new["tracks"] == 7 and new["genre"] == "rock" and new["channels"] == []
    assert client.app["db"].one("SELECT COUNT(*) c FROM items WHERE category='music_video'")["c"] == 40


# ------------------------------------------------------------ library rules
async def test_library_names_slugs_and_edits(client):
    lib = await mk(client, "Heavy Metal 90s!")
    assert lib["slug"] == "heavy-metal-90s"
    assert (await mk(client, "Heavy Metal 90s"))["slug"] == "heavy-metal-90s-2"
    assert (await client.post("/api/libraries", json={"name": ""})).status == 400
    assert (await client.post("/api/libraries", json={"name": "x", "slug": "Bad Slug"})).status == 400
    assert (await client.post("/api/libraries", json={"name": "x", "slug": "main"})).status == 409
    r = await client.patch(f"/api/libraries/{lib['id']}", json={"name": "Metal", "era": "1990s", "artwork_url": "https://i.ytimg.com/a.jpg"})
    got = (await r.json())["library"]
    assert got["name"] == "Metal" and got["era"] == "1990s" and got["slug"] == "heavy-metal-90s"
    assert (await client.patch(f"/api/libraries/{lib['id']}", json={"slug": "main"})).status == 409
    assert (await client.patch(f"/api/libraries/{lib['id']}", json={"name": " "})).status == 400
    r = await client.patch(f"/api/libraries/{lib['id']}", json={"default": True})
    assert (await jget(client, "/api/libraries"))["default"] == lib["id"]
    assert (await client.get("/api/libraries/ghost")).status == 404
    assert (await client.put("/api/channels/ghost/libraries", json={"libraries": []})).status == 404
    assert (await client.put("/api/channels/scuzz/libraries", json={"libraries": "main"})).status == 400


async def test_the_library_api_needs_a_session(client):
    anon = TestClient(client.server)             # same server, no session cookie
    for method, path in (("get", "/api/libraries"), ("post", "/api/libraries"), ("get", "/api/libraries/main/tracks"),
                         ("put", "/api/channels/scuzz/libraries"), ("get", "/api/libraries/main/export")):
        assert (await getattr(anon, method)(path)).status in (401, 403), path


# ---------------------------------------------------------------- statistics
async def test_library_statistics(client):
    db = client.app["db"]
    ids = item_ids(client, 40)
    db.update_item(ids[0], enabled=0)
    db.update_item(ids[1], status="unavailable")
    st = (await jget(client, "/api/libraries/main/stats"))["stats"]
    assert st["tracks"] == 40 and st["playable"] == 38 and st["disabled"] == 1 and st["unavailable"] == 1
    assert st["artists"] == 20 and st["hours"] > 2 and dict(st["decades"])["2000s"] == 40
    assert sum(n for _, n in st["genres"]) == 40 and len(st["top_artists"]) == 10 and st["channels"] == sorted(BUILTIN)
    assert (await jget(client, "/api/libraries"))["libraries"][0]["playable"] == 38


# ------------------------------------------------------- duplicate detection
def test_titles_are_compared_without_noise():
    assert norm_text("Song (Official Video) [HD]") == "song"
    assert track_key("Metallica", "Metallica - One (Official Music Video)") == track_key("METALLICA", "One")
    assert track_key("Sigur Rós", "Hoppípolla") == track_key("Sigur Ros", "Hoppipolla")
    assert track_key("", "") == "" and track_key("A", "One") != track_key("A", "Two")


async def test_duplicate_versions_are_found_within_a_library_and_across_the_catalogue(client):
    db = client.app["db"]
    mine = (await mk(client, "Mine"))["id"]
    a = db.insert_item(source="youtube", video_id=vid(7001), title="One", artist="Metallica", duration=300, status="ok", libraries=[mine])
    b = db.insert_item(source="youtube", video_id=vid(7002), title="One (Official Video)", artist="metallica", duration=310,
                       status="ok", libraries=[mine])
    c = db.insert_item(source="youtube", video_id=vid(7003), title="One", artist="Metallica", duration=305, status="ok", libraries=[])
    groups = (await jget(client, f"/api/libraries/{mine}/duplicates"))["groups"]
    assert [sorted(i["id"] for i in g) for g in groups] == [[a, b]]
    allg = (await jget(client, "/api/catalogue/duplicates"))["groups"]
    assert [sorted(i["id"] for i in g) for g in allg] == [[a, b, c]]
    assert {s["id"] for s in client.app["catalogue"].similar("METALLICA", "One")} == {a, b, c}
    assert client.app["catalogue"].similar("Nobody", "Nothing") == []


# ---------------------------------------------------------- import and export
async def test_export_and_import_round_trip(client):
    ids = item_ids(client, 6)
    lib = (await mk(client, "Packed", description="six", genre="rock"))["id"]
    await client.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
    r = await client.get(f"/api/libraries/{lib}/export")
    assert r.status == 200 and "library-packed.json" in r.headers["Content-Disposition"]
    data = await r.json()
    assert len(data["tracks"]) == 6 and data["library"]["name"] == "Packed"
    # importing it again into a new library links the same tracks: nothing is stored twice
    r = await client.post("/api/libraries/import", json={"export": data, "name": "Packed again"})
    out = await r.json()
    assert r.status == 201 and out["added"] == 0 and out["linked"] == 6 and out["library"]["tracks"] == 6
    assert client.app["db"].one("SELECT COUNT(*) c FROM items WHERE category='music_video'")["c"] == 40
    # a library moved to another install brings its tracks
    fresh = {"library": {"name": "Moved"}, "tracks": [
        {"source": "youtube", "video_id": vid(8001), "title": "New", "artist": "Band", "duration": 200, "year": 1999},
        {"source": "youtube", "video_id": "bad id", "title": "Broken"}, 5]}
    r = await client.post("/api/libraries/import", json=fresh)
    out = await r.json()
    assert out["added"] == 1 and len(out["errors"]) == 2 and out["library"]["name"] == "Moved"
    assert (await client.post("/api/libraries/import", json={"nope": 1})).status == 400
    # into an existing library
    r = await client.post("/api/libraries/import", json={"export": fresh, "into": lib})
    assert (await r.json())["linked"] == 1


async def test_imports_can_target_a_library(client):
    db = client.app["db"]
    lib = (await mk(client, "Target"))["id"]
    manifest = json.dumps([{"source": "youtube", "video_id": vid(n), "title": f"T{n}", "artist": "Z", "duration": 180}
                           for n in (8101, 8102)])
    r = await client.post("/api/import/manifest", json={"text": manifest, "library": lib})
    job = await job_done(client, (await r.json())["job"])
    assert job["added"] == 2
    held = {x["video_id"] for x in (await jget(client, f"/api/libraries/{lib}/tracks"))["items"]}
    assert held == {vid(8101), vid(8102)}
    assert not db.one("SELECT 1 FROM library_items WHERE library_id=? AND item_id=(SELECT id FROM items WHERE video_id=?)",
                      (db.default_library_id(), vid(8101)))
    # a track the catalogue already has is shared in, not added twice
    other = (await mk(client, "Other target"))["id"]
    r = await client.post("/api/import/manifest", json={"text": manifest, "library": other})
    job = await job_done(client, (await r.json())["job"])
    assert job["added"] == 0 and job["duplicates"] == 2
    assert len((await jget(client, f"/api/libraries/{other}/tracks"))["items"]) == 2
    assert db.one("SELECT COUNT(*) c FROM items WHERE video_id IN (?,?)", (vid(8101), vid(8102)))["c"] == 2
    assert (await client.post("/api/import/manifest", json={"text": manifest, "library": "ghost"})).status == 400


async def test_adding_one_video_by_url_into_a_library(client, fake):
    v = fake.add(9001)
    lib = (await mk(client, "Singles"))["id"]
    r = await client.post("/api/items", json={"url": f"https://youtu.be/{v}", "library": lib})
    assert r.status in (200, 201), await r.text()
    assert [i["video_id"] for i in (await jget(client, f"/api/libraries/{lib}/tracks"))["items"]] == [v]
    assert not client.app["db"].one("SELECT 1 FROM library_items WHERE library_id=? AND item_id=(SELECT id FROM items WHERE video_id=?)",
                                    (client.app["db"].default_library_id(), v))
    r = await client.post("/api/items", json={"url": f"https://youtu.be/{v}", "library": "ghost"})
    assert r.status == 400


# ------------------------------------------------------------------- channels
async def test_deleting_a_channel_keeps_libraries_and_tracks(client):
    db = client.app["db"]
    r = await client.post("/api/channels", json={"name": "Doomed"})
    assert r.status == 201
    n = db.one("SELECT COUNT(*) c FROM channel_libraries WHERE channel='doomed'")["c"]
    assert n == 1
    assert (await client.delete("/api/channels/doomed?confirm=doomed")).status == 200
    assert not db.one("SELECT 1 FROM channel_libraries WHERE channel='doomed'")
    assert db.one("SELECT COUNT(*) c FROM libraries")["c"] == 1
    assert db.one("SELECT COUNT(*) c FROM library_items")["c"] == 40


async def test_an_archived_channel_keeps_its_libraries(client):
    lib = (await mk(client, "Kept"))["id"]
    await client.post("/api/channels", json={"name": "Shelved", "libraries": [lib]})
    await client.post("/api/channels/shelved/archive")
    rows = {c["slug"]: c for c in (await jget(client, "/api/channels"))["channels"]}
    assert [l["id"] for l in rows["shelved"]["libraries"]] == [lib]
    await client.post("/api/channels/shelved/restore")
    assert "shelved" in client.app["channels"]


# --------------------------------------------------------------------- scale
async def test_a_five_thousand_track_library(tmp_path, fake):
    c = await serve(tmp_path, fake, videos=5000, artists=400)
    try:
        t0 = time.time()
        lib = (await mk(c, "Big"))["id"]
        ids = item_ids(c, 5000)
        r = await c.post(f"/api/libraries/{lib}/tracks", json={"ids": ids})
        assert (await r.json())["added"] == 5000
        page = await jget(c, f"/api/libraries/{lib}/tracks?limit=50&offset=4950&sort=title")
        assert page["total"] == 5000 and len(page["items"]) == 50
        assert (await jget(c, f"/api/libraries/{lib}/stats"))["stats"]["tracks"] == 5000
        assert len((await jget(c, f"/api/libraries/{lib}/tracks?q=Song 49"))["items"]) > 0
        await c.put("/api/channels/scuzz/libraries", json={"libraries": [lib]})
        assert len(ids_of(c, "scuzz")) == 5000
        assert time.time() - t0 < 60
    finally:
        await c.close()


# ----------------------------------------------------------------- migration
async def test_upgrade_gives_every_channel_the_same_music_it_had(tmp_path):
    cfg = make_config(tmp_path)
    cfg.ensure_dirs()
    db = open_db(cfg)
    populate(db, videos=30, artists=10)
    db.x("INSERT INTO settings(key,value) VALUES('scuzz:schedule','{\"artist_gap\": 17}')")
    before = {r["id"] for r in db.q("SELECT id FROM items WHERE category='music_video'")}
    idents = {r["id"] for r in db.q("SELECT id FROM items WHERE category<>'music_video'")}
    # put it back as it was at schema version 4: no library tables
    for t in ("libraries", "library_items", "channel_libraries"):
        db.x(f"DROP TABLE {t}")
    db.x("DELETE FROM meta WHERE key='default_library'")
    db.x("UPDATE meta SET value='4' WHERE key='schema_version'")
    db.close()
    db = open_db(cfg)                                                           # the upgrade
    try:
        assert db.schema_version() == SCHEMA_VERSION
        libs = db.q("SELECT id, slug, name FROM libraries")
        assert [(r["slug"], r["name"]) for r in libs] == [("main", "Main library")]
        held = {r["item_id"] for r in db.q("SELECT item_id FROM library_items")}
        assert held == before and not (held & idents)
        assert {(r["channel"]) for r in db.q("SELECT channel FROM channel_libraries")} == set(BUILTIN)
        assert db.default_library_id() == libs[0]["id"]
        assert db.one("SELECT COUNT(*) c FROM items")["c"] == len(before) + len(idents)
        _m5_libraries(db)                                                       # running it again changes nothing
        assert db.one("SELECT COUNT(*) c FROM libraries")["c"] == 1
        assert db.one("SELECT COUNT(*) c FROM library_items")["c"] == len(before)
        assert db.one("SELECT COUNT(*) c FROM channel_libraries")["c"] == 3
    finally:
        db.close()
    # and the application sees the same pools for all three channels as before
    from app.main import create_app as mk_app
    app = mk_app(cfg, yt=YouTube(extractor=lambda *a, **k: {}))
    try:
        for slug in BUILTIN:
            assert {i["id"] for i in app["channels"][slug].sched._pools()[0]} == before
    finally:
        app["db"].close()


async def test_upgrade_from_the_original_three_channel_layout_in_one_step(tmp_path):
    cfg = make_config(tmp_path)
    cfg.ensure_dirs()
    db = open_db(cfg)
    populate(db, videos=12, artists=6)
    for t in ("channels", "libraries", "library_items", "channel_libraries"):
        db.x(f"DROP TABLE {t}")
    db.x("DELETE FROM meta WHERE key='default_library'")
    db.x("UPDATE meta SET value='3' WHERE key='schema_version'")
    db.close()
    db = open_db(cfg)
    try:
        assert db.one("SELECT COUNT(*) c FROM library_items")["c"] == 12
        assert db.one("SELECT COUNT(*) c FROM channel_libraries")["c"] == 3
    finally:
        db.close()
    if not PG_URL:
        assert (cfg.data_dir / f"kerrang.db.pre-v{SCHEMA_VERSION}").is_file()
