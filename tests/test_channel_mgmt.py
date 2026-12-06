"""Channels as data: create, edit, duplicate, switch off, archive, delete, and the upgrade from the fixed three."""
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.db import SCHEMA_VERSION, open_db
from app.main import create_app
from app.youtube import YouTube

from .conftest import API_KEY, PG_URL, login, make_config, populate

BUILTIN = ["kerrang", "scuzz", "prock"]


async def serve(tmp_path, fake, cfg=None, seed=True):
    cfg = cfg or make_config(tmp_path)
    app = create_app(cfg, yt=YouTube(extractor=fake))
    if seed and not app["db"].one("SELECT 1 FROM items LIMIT 1"):
        populate(app["db"], videos=40, artists=20)
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    return c


@pytest.fixture
async def client(tmp_path, fake):
    c = await serve(tmp_path, fake)
    yield c
    await c.close()


async def names(client, path="/playlist.m3u"):
    text = await (await client.get(f"{path}?apikey={API_KEY}")).text()
    return text


async def listing(client):
    return {c["slug"]: c for c in (await (await client.get("/api/channels")).json())["channels"]}


# --------------------------------------------------------------- the built-ins
async def test_the_built_in_channels_come_from_the_table(client):
    ch = await listing(client)
    assert list(ch) == BUILTIN and ch["kerrang"]["legacy"] and not ch["scuzz"]["legacy"]
    assert [c["number"] for c in ch.values()] == [400, 401, 402] and all(c["enabled"] and c["running"] for c in ch.values())
    assert set(client.app["channels"]) == set(BUILTIN)
    assert client.app["channels"]["kerrang"].legacy and client.app["db"].one("SELECT COUNT(*) c FROM channels")["c"] == 3
    # the original channel keeps its original URLs
    text = await names(client)
    assert "/stream.ts" in text and "/stream/scuzz.ts" in text and "/stream/prock.ts" in text


# -------------------------------------------------------------------- creating
async def test_create_a_fourth_channel_without_a_restart(client):
    r = await client.post("/api/channels", json={"name": "80s Hip Hop TV", "description": "Old school."})
    assert r.status == 201
    c = (await r.json())["channel"]
    assert c["slug"] == "80s_hip_hop_tv" and c["number"] == 403 and c["id"] == "80s_hip_hop_tv.tv"
    assert c["running"] and c["description"] == "Old school."
    ch = client.app["channels"]["80s_hip_hop_tv"]
    assert ch.enabled and not ch.legacy and ch.sched.now_playing()            # it schedules at once
    assert ch.sched.table == "timeline_80s_hip_hop_tv"
    # it is in the playlist and the guide, on its own stream URL
    text = await names(client)
    assert "80s Hip Hop TV" in text and "/stream/80s_hip_hop_tv.ts" in text
    assert "80s Hip Hop TV" in await names(client, "/epg.xml") or "80s_hip_hop_tv.tv" in await names(client, "/epg.xml")
    assert (await client.head(f"/stream/80s_hip_hop_tv.ts?apikey={API_KEY}")).status in (200, 503)
    st = await (await client.get("/api/status?channel=80s_hip_hop_tv")).json()
    assert st["channel"] == "80s_hip_hop_tv" and len(st["channels"]) == 4
    assert (await client.get("/api/settings?channel=80s_hip_hop_tv")).status == 200
    # the new channel has neutral programming, not Kerrang's
    s = (await (await client.get("/api/settings?channel=80s_hip_hop_tv")).json())["settings"]
    assert s["channel"]["epg_title"] == "Non Stop 80s Hip Hop TV" and "rock" not in s["channel"]["epg_description"].lower()


async def test_ten_more_channels_run_side_by_side(client):
    for i in range(10):
        r = await client.post("/api/channels", json={"name": f"Test Station {i}"})
        assert r.status == 201, await r.text()
    chans = client.app["channels"]
    assert len(chans) == 13
    assert len({c.sched.table for c in chans.values()}) == 13
    assert len({c.settings["channel"]["number"] for c in chans.values()}) == 13
    assert len({c.settings["channel"]["id"] for c in chans.values()}) == 13
    for c in chans.values():
        c.sched.ensure()
        assert c.sched.now_playing()
    # a timeline row on one channel never shows on another
    a, b = chans["test_station_0"], chans["test_station_1"]
    db = client.app["db"]
    before = db.one(f"SELECT COUNT(*) c FROM {b.sched.table}")["c"]
    a.sched.rebuild()
    assert db.one(f"SELECT COUNT(*) c FROM {b.sched.table}")["c"] == before


async def test_creation_rules(client):
    post = lambda **kw: client.post("/api/channels", json=kw)          # noqa: E731
    assert (await post(name="")).status == 400
    assert (await post(name="x" * 61)).status == 400
    assert (await post(name="Dup", slug="scuzz")).status == 409
    assert (await post(name="Dup", slug="Bad Slug!")).status == 400
    assert (await post(name="Dup", slug="stream")).status == 400                 # reserved
    assert (await post(name="Dup", number=401)).status == 409                    # number already used
    assert (await post(name="Dup", number="abc")).status == 400
    r = await post(name="Scuzz")                                                  # the name may repeat; the slug cannot
    assert r.status == 201 and (await r.json())["channel"]["slug"] == "scuzz_2"
    assert (await client.post("/api/channels", data="not json", headers={"Content-Type": "application/json"})).status == 400


async def test_channels_api_needs_a_session(client):
    anon = TestClient(client.server)
    try:
        assert (await anon.get("/api/channels")).status == 401
        assert (await anon.post("/api/channels", json={"name": "x"})).status == 401
    finally:
        await anon.close()


# --------------------------------------------------------------------- editing
async def test_edit_a_channel_and_keep_it_across_a_restart(tmp_path, fake):
    cfg = make_config(tmp_path)
    c = await serve(tmp_path, fake, cfg)
    try:
        r = await c.patch("/api/channels/scuzz", json={"name": "Scuzz Heavy", "number": 450, "description": "Loud.", "group": "Rock"})
        assert r.status == 200
        got = (await r.json())["channel"]
        assert (got["name"], got["number"], got["description"], got["group"]) == ("Scuzz Heavy", 450, "Loud.", "Rock")
        assert (await c.patch("/api/channels/scuzz", json={"id": "kerrang00s.tv"})).status == 409
        assert (await c.patch("/api/channels/scuzz", json={"number": 400})).status == 409
        assert (await c.patch("/api/channels/nope", json={"name": "x"})).status == 404
        await c.post("/api/channels", json={"name": "Persisted"})
    finally:
        await c.close()
    c = await serve(tmp_path, fake, cfg)                                           # same database, new process
    try:
        ch = await listing(c)
        assert ch["scuzz"]["name"] == "Scuzz Heavy" and ch["scuzz"]["number"] == 450 and "persisted" in ch and len(ch) == 4
    finally:
        await c.close()


# ------------------------------------------------------------------ duplicating
async def test_duplicate_copies_identity_settings_and_logo(client):
    src = client.app["channels"]["scuzz"]
    src.settings.update({"schedule": {"artist_gap": 9, "genre_weights": {"metal": 7.0}}, "interaction": {"ticker_label": "SCUZZ TXT"}})
    src.broadcaster.custom_logo_path.write_bytes(b"\x89PNG fake")
    r = await client.post("/api/channels/scuzz/duplicate", json={"name": "Scuzz Two"})
    assert r.status == 201
    c = (await r.json())["channel"]
    assert c["slug"] == "scuzz_two" and c["number"] == 403 and c["id"] != "scuzz00s.tv"
    new = client.app["channels"]["scuzz_two"]
    assert new.settings["schedule"]["genre_weights"] == {"metal": 7.0} and new.settings["schedule"]["artist_gap"] == 9
    assert new.settings["interaction"]["ticker_label"] == "SCUZZ TXT" and new.settings["channel"]["name"] == "Scuzz Two"
    assert new.broadcaster.custom_logo_path.read_bytes() == b"\x89PNG fake" and new.broadcaster.custom_logo_path != src.broadcaster.custom_logo_path
    new.settings.update({"schedule": {"artist_gap": 1}})                            # independent from then on
    assert src.settings["schedule"]["artist_gap"] == 9
    assert (await client.post("/api/channels/nope/duplicate", json={"name": "x"})).status == 404
    assert (await client.post("/api/channels/kerrang/duplicate", json={"name": "From the original"})).status == 201


# ------------------------------------------------------------ switching off
async def test_a_disabled_channel_is_kept_but_off_air(client):
    r = await client.patch("/api/channels/prock", json={"enabled": False})
    assert (await r.json())["channel"]["enabled"] is False
    text = await names(client)
    assert "P-Rock" not in text and "Scuzz" in text
    assert (await client.get(f"/stream/prock.ts?apikey={API_KEY}")).status == 404
    assert "prock" in await listing(client) and "prock" in client.app["channels"]       # still editable
    assert (await client.get("/api/settings?channel=prock")).status == 200
    await client.patch("/api/channels/prock", json={"enabled": True})
    assert "P-Rock" in await names(client)


# ---------------------------------------------------------------- archiving
async def test_archive_keeps_everything_and_restore_brings_it_back(client):
    ch = client.app["channels"]["scuzz"]
    ch.settings.update({"schedule": {"artist_gap": 13}})
    db = client.app["db"]
    rows = db.one("SELECT COUNT(*) c FROM timeline_scuzz")["c"]
    items = db.one("SELECT COUNT(*) c FROM items")["c"]
    r = await client.post("/api/channels/scuzz/archive")
    assert r.status == 200 and (await r.json())["channel"]["archived"]
    assert "scuzz" not in client.app["channels"] and "Scuzz" not in await names(client)
    assert (await client.get(f"/stream/scuzz.ts?apikey={API_KEY}")).status == 404
    listed = await listing(client)
    assert listed["scuzz"]["archived"] and not listed["scuzz"]["running"] and listed["scuzz"]["name"]
    assert db.one("SELECT COUNT(*) c FROM timeline_scuzz")["c"] == rows and db.one("SELECT COUNT(*) c FROM items")["c"] == items
    assert (await client.get("/api/status?channel=scuzz")).status == 404
    r = await client.post("/api/channels/scuzz/restore")
    assert r.status == 200 and "scuzz" in client.app["channels"]
    assert client.app["channels"]["scuzz"].settings["schedule"]["artist_gap"] == 13
    assert "Scuzz" in await names(client)


async def test_the_last_active_channel_cannot_be_archived(client):
    assert (await client.post("/api/channels/scuzz/archive")).status == 200
    assert (await client.post("/api/channels/prock/archive")).status == 200
    r = await client.post("/api/channels/kerrang/archive")
    assert r.status == 400 and "at least one" in (await r.json())["error"]
    assert "kerrang" in client.app["channels"]


# ----------------------------------------------------------------- deleting
async def test_delete_needs_confirmation_and_leaves_tracks_alone(client):
    await client.post("/api/channels", json={"name": "Temp"})
    db = client.app["db"]
    items = db.one("SELECT COUNT(*) c FROM items")["c"]
    assert (await client.delete("/api/channels/temp")).status == 400
    assert (await client.delete("/api/channels/temp?confirm=wrong")).status == 400
    assert (await client.delete("/api/channels/kerrang?confirm=kerrang")).status == 400       # the original: archive instead
    assert (await client.delete("/api/channels/nope?confirm=nope")).status == 404
    client.app["channels"]["temp"].settings.update({"schedule": {"artist_gap": 5}})
    assert db.one("SELECT 1 FROM settings WHERE key='temp:schedule'")
    r = await client.delete("/api/channels/temp?confirm=temp")
    assert r.status == 200
    assert "temp" not in client.app["channels"] and "temp" not in await listing(client)
    assert not db.one("SELECT 1 FROM settings WHERE key='temp:schedule'") and not db.one("SELECT 1 FROM channels WHERE slug='temp'")
    assert "timeline_temp" not in db.tables("timeline")
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == items and len(client.app["channels"]) == 3
    assert (await client.post("/api/channels", json={"name": "Temp"})).status == 201          # the slug is free again


async def test_delete_refuses_while_people_are_watching_unless_forced(client):
    await client.post("/api/channels", json={"name": "Busy"})
    bc = client.app["channels"]["busy"].broadcaster
    bc.clients.add(object())
    r = await client.delete("/api/channels/busy?confirm=busy")
    assert r.status == 409 and "watching" in (await r.json())["error"]
    bc.clients.clear()
    assert (await client.delete("/api/channels/busy?confirm=busy")).status == 200


# --------------------------------------------------- items follow the channels
async def test_items_can_be_limited_to_a_new_channel(client):
    await client.post("/api/channels", json={"name": "Niche"})
    r = await client.post("/api/items/bulk", json={"action": "update", "ids": [1, 2], "patch": {"channels": "niche"}})
    assert r.status == 200
    db = client.app["db"]
    assert db.one("SELECT channels FROM items WHERE id=1")["channels"] == "niche"
    niche, scuzz = client.app["channels"]["niche"], client.app["channels"]["scuzz"]
    assert 1 in {i["id"] for i in niche.sched._pools()[0]} and 1 not in {i["id"] for i in scuzz.sched._pools()[0]}
    r = await client.post("/api/items/bulk", json={"action": "update", "ids": [3], "patch": {"channels": "ghost"}})
    assert r.status == 400


# ---------------------------------------------------------------- migration
async def test_upgrade_from_the_fixed_three_channels(tmp_path):
    cfg = make_config(tmp_path)
    cfg.ensure_dirs()
    db = open_db(cfg)
    populate(db, videos=30, artists=10)
    db.x("INSERT INTO settings(key,value) VALUES('scuzz:schedule','{\"artist_gap\": 17}')")
    db.x("UPDATE meta SET value='3' WHERE key='schema_version'")
    db.x("DROP TABLE channels")
    items = db.one("SELECT COUNT(*) c FROM items")["c"]
    db.close()
    db = open_db(cfg)                                                           # the upgrade
    try:
        rows = db.q("SELECT slug, legacy, enabled, archived FROM channels ORDER BY position")
        assert [(r["slug"], bool(r["legacy"]), bool(r["enabled"]), bool(r["archived"])) for r in rows] == \
            [("kerrang", True, True, False), ("scuzz", False, True, False), ("prock", False, True, False)]
        assert db.schema_version() == SCHEMA_VERSION and db.one("SELECT COUNT(*) c FROM items")["c"] == items
        # what was saved is kept: it now lives in the channel's style
        assert '"artist_gap": 17' in db.one("SELECT s.config FROM styles s JOIN channels c ON c.style_id=s.id "
                                            "WHERE c.slug='scuzz'")["config"]
    finally:
        db.close()
    if not PG_URL:
        assert (cfg.data_dir / f"kerrang.db.pre-v{SCHEMA_VERSION}").is_file()        # a safety copy was taken first
