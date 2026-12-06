"""Channel assets (idents, bumpers, promos per channel) and per-channel branding."""
import json
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.db import SCHEMA_VERSION, open_db
from app.main import create_app
from app.settings import BRANDING_KEYS
from app.youtube import StreamInput, YouTube

from .conftest import login, make_config, populate, vid

BUILTIN = ["kerrang", "scuzz", "prock"]


async def serve(tmp_path, fake, videos=40, interstitials=0):
    cfg = make_config(tmp_path)
    app = create_app(cfg, yt=YouTube(extractor=fake))
    if not app["db"].one("SELECT 1 FROM items LIMIT 1"):
        populate(app["db"], videos=videos, artists=20, interstitials=interstitials)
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


def ident(client, n, channels="", category="ident", added_via=""):
    return client.app["db"].insert_item(source="youtube", video_id=vid(70000 + n), title=f"Ident {n}", artist="Station",
                                        duration=10, category=category, status="ok", channels=channels, added_via=added_via)


def inter_ids(client, slug):
    return {i["id"] for i in client.app["channels"][slug].sched._pools()[1]}


# ------------------------------------------------------------- migration
async def test_upgrade_keeps_every_channels_interstitials(tmp_path):
    cfg = make_config(tmp_path)
    cfg.ensure_dirs()
    db = open_db(cfg)
    populate(db, videos=20, artists=10, interstitials=0)
    mk = lambda n, ch, cat="ident": db.insert_item(source="youtube", video_id=vid(70000 + n), title=f"I{n}", artist="S",  # noqa: E731
                                                  duration=10, category=cat, status="ok", channels=ch)
    everyone, only_k, two, promo_all = mk(1, ""), mk(2, "kerrang"), mk(3, "scuzz,prock"), mk(4, "", "promo")
    vote = db.insert_item(source="system", location="v", title="vote", duration=10, category="vote", status="ok", channels="scuzz")
    want = {"kerrang": {everyone, only_k, promo_all}, "scuzz": {everyone, two, promo_all}, "prock": {everyone, two, promo_all}}
    # a version-6 database: no asset table
    db.x("DROP TABLE channel_assets")
    db.x("UPDATE meta SET value='6' WHERE key='schema_version'")
    db.close()
    app = create_app(cfg, yt=YouTube(extractor=lambda *a, **k: {}))
    try:
        assert app["db"].schema_version() == SCHEMA_VERSION
        for slug in BUILTIN:
            assert {i["id"] for i in app["channels"][slug].sched._pools()[1]} == want[slug], slug
        assert not app["db"].one("SELECT 1 FROM channel_assets WHERE item_id=?", (vote,))     # the voting ident is not an asset
        assert app["db"].one("SELECT channels FROM items WHERE id=?", (two,))["channels"] == "scuzz,prock"   # old column kept
    finally:
        app["db"].close()


async def test_old_style_channel_lists_still_attach_new_items(client):
    a, b, c = ident(client, 1), ident(client, 2, "scuzz"), ident(client, 3, "kerrang,prock", "bumper")
    assert client.app["db"].asset_channels(a) == sorted(BUILTIN)
    assert client.app["db"].asset_channels(b) == ["scuzz"] and client.app["db"].asset_channels(c) == ["kerrang", "prock"]
    assert inter_ids(client, "scuzz") == {a, b} and inter_ids(client, "prock") == {a, c}


# ----------------------------------------------------------- attach and detach
async def test_an_asset_is_added_once_and_attached_to_many_channels(client):
    a = ident(client, 1, "kerrang")
    r = await client.put(f"/api/assets/{a}/channels", json={"channels": ["kerrang", "scuzz"]})
    assert (await r.json())["channels"] == ["kerrang", "scuzz"]
    assert a in inter_ids(client, "scuzz") and a not in inter_ids(client, "prock")
    assert client.app["db"].one("SELECT COUNT(*) c FROM items WHERE id=?", (a,))["c"] == 1
    r = await client.post("/api/channels/prock/assets", json={"ids": [a, 999999]})
    assert (await r.json())["attached"] == 1
    again = await client.post("/api/channels/prock/assets", json={"ids": [a]})
    assert (await again.json())["attached"] == 0
    assert sorted(client.app["db"].asset_channels(a)) == ["kerrang", "prock", "scuzz"]
    # the item's own channel list follows
    assert client.app["db"].item(a)["channels"] == "kerrang,prock,scuzz"
    row = (await jget(client, "/api/assets"))["assets"][0]
    assert row["attached"] == ["kerrang", "prock", "scuzz"]


async def test_detaching_keeps_the_asset_and_replans_the_channel(client):
    a = ident(client, 1)
    s = client.app["channels"]["scuzz"].sched
    s.rebuild()
    r = await client.post("/api/channels/scuzz/assets/detach", json={"ids": [a]})
    assert (await r.json())["detached"] == 1
    assert a not in inter_ids(client, "scuzz") and a in inter_ids(client, "kerrang")
    assert client.app["db"].item(a)                                         # still there
    queued = {r["item_id"] for r in s.db.q("SELECT item_id FROM timeline WHERE state='scheduled' AND start>?", (time.time(),))}
    assert a not in queued
    assert (await client.post("/api/channels/ghost/assets/detach", json={"ids": [a]})).status == 404


async def test_only_interstitials_can_be_attached(client):
    video = client.app["db"].one("SELECT id FROM items WHERE category='music_video' LIMIT 1")["id"]
    r = await client.post("/api/channels/scuzz/assets", json={"ids": [video]})
    assert (await r.json())["attached"] == 0
    assert (await client.put(f"/api/assets/{video}/channels", json={"channels": ["scuzz"]})).status == 404
    a = ident(client, 1)
    assert (await client.put(f"/api/assets/{a}/channels", json={"channels": ["ghost"]})).status == 404
    assert (await client.put(f"/api/assets/{a}/channels", json={"channels": "scuzz"})).status == 400
    assert (await client.post("/api/channels/scuzz/assets", json={"ids": ["x"]})).status == 400


async def test_an_asset_attached_to_one_channel_never_airs_on_another(client):
    only = ident(client, 1, "scuzz")
    for n in range(2, 6):
        ident(client, n)                                                    # everywhere
    for slug in ("kerrang", "scuzz", "prock"):
        s = client.app["channels"][slug].sched
        s.rebuild()
        aired = {r["item_id"] for r in s.db.q("SELECT item_id FROM timeline")}
        assert (only in aired) <= (slug == "scuzz")
    assert only not in inter_ids(client, "kerrang") and only in inter_ids(client, "scuzz")


async def test_listing_filters(client):
    a, b = ident(client, 1, "scuzz"), ident(client, 2, "prock", "bumper")
    ident(client, 3, "kerrang", "promo")
    client.app["db"].set_asset_channels(client.app["db"].one("SELECT id FROM items WHERE title='Ident 3'")["id"], [])
    allr = await jget(client, "/api/assets")
    assert allr["total"] == 3
    assert [x["id"] for x in (await jget(client, "/api/assets?channel=scuzz"))["assets"]] == [a]
    assert [x["id"] for x in (await jget(client, "/api/assets?category=bumper"))["assets"]] == [b]
    assert [x["title"] for x in (await jget(client, "/api/assets?unattached=1"))["assets"]] == ["Ident 3"]
    assert [x["id"] for x in (await jget(client, "/api/channels/prock/assets"))["assets"]] == [b]
    assert (await client.get("/api/assets?channel=ghost")).status == 404
    items = {i["id"]: i for i in (await jget(client, "/api/items?category=interstitials"))["items"]}
    assert items[a]["channels"] == "scuzz" and items[b]["channels"] == "prock"
    only_scuzz = (await jget(client, "/api/items?category=interstitials&channel=scuzz"))["items"]
    assert [i["id"] for i in only_scuzz] == [a]


async def test_the_items_api_edits_attachments_through_the_channel_list(client):
    a = ident(client, 1)
    r = await client.patch(f"/api/items/{a}", json={"channels": "prock"})
    assert r.status == 200 and client.app["db"].asset_channels(a) == ["prock"]
    r = await client.post("/api/items/bulk", json={"action": "update", "ids": [a], "patch": {"channels": "kerrang,scuzz"}})
    assert r.status == 200 and client.app["db"].asset_channels(a) == ["kerrang", "scuzz"]
    # re-filing an ident as a music video detaches it; deleting the item removes its attachments
    await client.patch(f"/api/items/{a}", json={"category": "music_video"})
    assert client.app["db"].asset_channels(a) == []
    b = ident(client, 2)
    await client.delete(f"/api/items/{b}")
    assert not client.app["db"].one("SELECT 1 FROM channel_assets WHERE item_id=?", (b,))


# ---------------------------------------------------------------- channels
async def test_a_new_channel_starts_with_what_every_channel_shares(client):
    shared, only_k = ident(client, 1), ident(client, 2, "kerrang")
    own = ident(client, 3, "kerrang", added_via="builtin")
    r = await client.post("/api/channels", json={"name": "Fresh"})
    c = (await r.json())["channel"]
    assert inter_ids(client, "fresh") == {shared} and c["assets"] == 1
    assert only_k not in inter_ids(client, "fresh") and own not in inter_ids(client, "fresh")


async def test_a_copy_airs_what_its_source_airs_except_the_sources_own_ident(client):
    a, b = ident(client, 1, "scuzz"), ident(client, 2, "scuzz", "bumper")
    own = ident(client, 3, "scuzz", added_via="builtin")
    r = await client.post("/api/channels/scuzz/duplicate", json={"name": "Scuzz Two"})
    assert r.status == 201
    assert inter_ids(client, "scuzz_two") == {a, b} and own not in inter_ids(client, "scuzz_two")
    assert inter_ids(client, "scuzz") == {a, b, own}


async def test_deleting_or_archiving_a_channel_never_deletes_assets(client):
    a = ident(client, 1)
    await client.post("/api/channels", json={"name": "Temp"})
    assert "temp" in client.app["db"].asset_channels(ident(client, 2, "temp"))
    await client.post("/api/channels/temp/archive")
    assert client.app["db"].one("SELECT 1 FROM channel_assets WHERE channel='temp'")        # archive keeps them
    await client.post("/api/channels/temp/restore")
    assert (await client.delete("/api/channels/temp?confirm=temp")).status == 200
    assert not client.app["db"].one("SELECT 1 FROM channel_assets WHERE channel='temp'")
    assert client.app["db"].item(a) and client.app["db"].one("SELECT COUNT(*) c FROM items WHERE title LIKE 'Ident %'")["c"] == 2


async def test_the_asset_api_needs_a_session(client):
    anon = TestClient(client.server)
    for method, path in (("get", "/api/assets"), ("put", "/api/assets/1/channels"), ("get", "/api/channels/scuzz/assets"),
                         ("post", "/api/channels/scuzz/assets")):
        assert (await getattr(anon, method)(path)).status in (401, 403), path


# ---------------------------------------------------------------- branding
async def test_a_channel_can_have_its_own_look(client):
    r = await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {
        "logo_opacity": 0.5, "caption_color": "#FF0000", "caption_seconds": 12, "logo_margin_x": 60}}})
    assert r.status == 200
    sc, kr = client.app["channels"]["scuzz"].settings, client.app["channels"]["kerrang"].settings
    assert sc["stream"]["logo_opacity"] == 0.5 and sc["stream"]["caption_color"] == "#FF0000" and sc["stream"]["caption_seconds"] == 12
    assert kr["stream"]["logo_opacity"] == 0.85 and kr["stream"]["caption_color"] == "#FFFFFF"      # others keep the shared look
    assert sc["stream"]["width"] == kr["stream"]["width"]                                           # everything else is shared
    # the settings API shows the shared stream, so saving it can never copy one channel's look onto all of them
    got = (await jget(client, "/api/settings?channel=scuzz"))["settings"]
    assert got["stream"]["logo_opacity"] == 0.85 and got["channel"]["branding"]["logo_opacity"] == 0.5
    # a new patch replaces the whole look; an empty one removes it
    await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {"caption_seconds": 3}}})
    assert sc["stream"]["logo_opacity"] == 0.85 and sc["stream"]["caption_seconds"] == 3
    await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {}}})
    assert sc["stream"]["caption_seconds"] == kr["stream"]["caption_seconds"]
    # the shared setting still reaches a channel that does not override it
    await client.put("/api/settings?channel=kerrang", json={"stream": {"logo_opacity": 0.6}})
    assert sc["stream"]["logo_opacity"] == 0.6 and kr["stream"]["logo_opacity"] == 0.6


async def test_the_encoder_command_uses_the_channels_own_look(client):
    await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {
        "logo_opacity": 0.5, "caption_color": "#FF0000", "caption_box_color": "#0000FF"}}})
    src = [StreamInput(url="https://x.invalid/v.m3u8")]
    cap = ("Some Band", "Some Song", 1.0, 6.0)
    scuzz = " ".join(client.app["channels"]["scuzz"].broadcaster.build_cmd(src, 0.0, 10.0, 0.0, caption=cap))
    kerrang = " ".join(client.app["channels"]["kerrang"].broadcaster.build_cmd(src, 0.0, 10.0, 0.0, caption=cap))
    assert "colorchannelmixer=aa=0.500" in scuzz and "colorchannelmixer=aa=0.850" in kerrang
    assert "service_provider=Scuzz 00s" in scuzz and "service_provider=Kerrang! TV 00s" in kerrang
    if client.app["channels"]["scuzz"].broadcaster._caption_font():
        assert "fontcolor=#FF0000" in scuzz and "boxcolor=#0000FF@0.78" in scuzz
        assert "fontcolor=#0000FF" in scuzz                                                       # the title line is inverted
        assert "fontcolor=#FFFFFF" in kerrang and "boxcolor=#000000@0.78" in kerrang


async def test_a_copied_channel_keeps_the_look_of_its_source(client):
    await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {"caption_color": "#00FF00"}}})
    r = await client.post("/api/channels/scuzz/duplicate", json={"name": "Scuzz Two"})
    assert r.status == 201
    assert client.app["channels"]["scuzz_two"].settings["stream"]["caption_color"] == "#00FF00"
    r = await client.post("/api/channels", json={"name": "Blank"})
    assert client.app["channels"]["blank"].settings["stream"]["caption_color"] == "#FFFFFF"


@pytest.mark.parametrize("bad", [
    {"nonsense": 1}, {"caption_color": "red"}, {"caption_box_color": "#12345"}, {"logo_opacity": 2},
    {"logo_width_pct": 0}, {"caption_seconds": 1}, {"logo_enabled": "yes"}, {"caption_enabled": 1}, {"width": 100}])
async def test_a_bad_look_is_refused(client, bad):
    r = await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": bad}})
    assert r.status == 400, bad
    assert (await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": [1]}})).status == 400


async def test_the_shared_caption_colours_are_validated_too(client):
    assert (await client.put("/api/settings", json={"stream": {"caption_color": "blue"}})).status == 400
    assert (await client.put("/api/settings", json={"stream": {"caption_color": "#00AAFF"}})).status == 200
    assert client.app["channels"]["prock"].settings["stream"]["caption_color"] == "#00AAFF"


def test_every_branding_key_is_a_real_stream_setting():
    from app.settings import DEFAULTS
    assert BRANDING_KEYS <= set(DEFAULTS["stream"])
    assert json.dumps(sorted(BRANDING_KEYS))


async def test_end_caption_settings_validate_and_can_be_a_channel_look(client):
    r = await client.put("/api/settings", json={"stream": {"caption_end_before": 1}})
    assert r.status == 400
    r = await client.put("/api/settings", json={"stream": {"caption_end_enabled": "yes"}})
    assert r.status == 400
    r = await client.put("/api/settings?channel=scuzz", json={"channel": {"branding": {
        "caption_end_enabled": True, "caption_end_before": 15, "caption_end_seconds": 6}}})
    assert r.status == 200
    s = client.app["channels"]["scuzz"].settings["stream"]
    assert (s["caption_end_enabled"], s["caption_end_before"], s["caption_end_seconds"]) == (True, 15, 6)
    assert client.app["channels"]["prock"].settings["stream"]["caption_end_enabled"] is False   # other channels keep the shared look
