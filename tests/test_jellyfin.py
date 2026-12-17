"""Jellyfin channels: programmes picked by tag, a 48 hour guide, the channel logo on the feed, and none of the music
channel extras (idents, bumpers, promos, audience participation). Jellyfin itself is a small fake server."""
import asyncio
import re
import time
import xml.etree.ElementTree as ET

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from app.channels import ChannelError
from app.db import SCHEMA_VERSION
from app.jellyfin import Jellyfin, JellyfinError, clean_source
from app.main import create_app
from app.youtube import YouTube

from .conftest import login, make_config, needs_ffmpeg, populate

JF_KEY = "jellyfin-secret-key-0000"
TICKS = 10_000_000


class FakeJellyfin:
    """Just enough of Jellyfin's API: /System/Info, /Items/Filters, /Items (types, tags, parent, paging) and the stream."""

    def __init__(self) -> None:
        self.items: list[dict] = []
        self.down = False
        self.requests: list[tuple[str, dict, dict]] = []
        self.clip: bytes | None = None
        self.stream_headers: list[dict] = []
        app = web.Application()
        app.router.add_get("/System/Info", self.info)
        app.router.add_get("/Items/Filters", self.filters)
        app.router.add_get("/Items", self.list)
        app.router.add_get("/Videos/{id}/stream", self.stream)
        self.server = TestServer(app)

    # -- data
    def movie(self, jid, name, minutes, tags=(), year=1999, genres=("Comedy",), overview=""):
        self.items.append({"Id": jid, "Name": name, "Type": "Movie", "RunTimeTicks": int(minutes * 60 * TICKS), "Tags": list(tags),
                           "ProductionYear": year, "Genres": list(genres), "Overview": overview or f"About {name}."})

    def series(self, jid, name, tags=()):
        self.items.append({"Id": jid, "Name": name, "Type": "Series", "Tags": list(tags), "Genres": [], "RunTimeTicks": 0})

    def episode(self, jid, series_id, series_name, season, number, minutes, tags=(), name=None):
        self.items.append({"Id": jid, "ParentId": series_id, "Type": "Episode", "SeriesName": series_name,
                           "Name": name or f"{series_name} {season}x{number}", "ParentIndexNumber": season, "IndexNumber": number,
                           "RunTimeTicks": int(minutes * 60 * TICKS), "Tags": list(tags), "Genres": ["Comedy"],
                           "Overview": "An episode.", "ProductionYear": 2004})

    # -- handlers
    def _check(self, request):
        auth = request.headers.get("X-Emby-Token") or ""
        if "api_key" in request.query or "ApiKey" in request.query:
            raise web.HTTPBadRequest(text="the key must not be in the URL")
        if self.down:
            raise web.HTTPServiceUnavailable()
        if auth != JF_KEY or JF_KEY not in request.headers.get("Authorization", ""):
            raise web.HTTPUnauthorized()

    async def info(self, request):
        self._check(request)
        return web.json_response({"ServerName": "Test Jelly", "Version": "10.9.0"})

    async def filters(self, request):
        self._check(request)
        tags = sorted({t for i in self.items for t in i.get("Tags", [])})
        return web.json_response({"Tags": tags, "Genres": ["Comedy"]})

    async def list(self, request):
        self._check(request)
        q = request.query
        self.requests.append(("/Items", dict(q), dict(request.headers)))
        types = [t for t in q.get("IncludeItemTypes", "").split(",") if t]
        tags = [t.lower() for t in q.get("Tags", "").split("|") if t]
        rows = [i for i in self.items if (not types or i["Type"] in types)
                and (not q.get("ParentId") or i.get("ParentId") == q["ParentId"])
                and (not tags or {t.lower() for t in i.get("Tags", [])} & set(tags))]
        start, limit = int(q.get("StartIndex", 0)), int(q.get("Limit", 100))
        return web.json_response({"Items": rows[start:start + limit], "TotalRecordCount": len(rows)})

    async def stream(self, request):
        self.stream_headers.append(dict(request.headers))
        self._check(request)
        if not self.clip:
            raise web.HTTPNotFound()
        return web.FileResponse(self.clip)        # honours Range, so ffmpeg can seek


@pytest.fixture
async def jf():
    j = FakeJellyfin()
    await j.server.start_server()
    j.movie("m1", "Kids Movie One", 90, ["kids"])
    j.movie("m2", "Kids Movie Two", 100, ["kids", "classic"], year=1985)
    j.movie("m3", "Grown Up Movie", 120, ["adult"])
    j.movie("m4", "Untagged", 80)
    j.series("s1", "Kids Show", ["kids"])
    for n in range(1, 5):
        j.episode(f"e1{n}", "s1", "Kids Show", 1, n, 22)           # the episodes carry no tag: the series does
    j.series("s2", "Adult Show", ["adult"])
    j.episode("e21", "s2", "Adult Show", 1, 1, 45)
    yield j
    await j.server.close()


def make_cfg(tmp_path, jf, **kw):
    cfg = make_config(tmp_path)
    cfg.jellyfin_url = str(jf.server.make_url("")).rstrip("/")
    cfg.jellyfin_api_key = JF_KEY
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


async def serve(tmp_path, fake, jf, populate_music=True, **kw):
    app = create_app(make_cfg(tmp_path, jf, **kw), yt=YouTube(extractor=fake))
    if populate_music:
        populate(app["db"], videos=40, artists=20)
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    return c


@pytest.fixture
async def client(tmp_path, fake, jf):
    c = await serve(tmp_path, fake, jf)
    yield c
    await c.close()


async def make_channel(client, name="Kids TV", tags=("kids",), mode="any", **kw):
    r = await client.post("/api/channels", json={"name": name, "kind": "jellyfin",
                                                 "jellyfin": {"tags": list(tags), "tag_mode": mode, **kw}})
    body = await r.json()
    assert r.status == 201, body
    return body["channel"]


def titles(client, slug):
    return {r["title"] for r in client.app["db"].q(
        "SELECT i.title FROM items i JOIN library_items li ON li.item_id=i.id JOIN libraries l ON l.id=li.library_id "
        "WHERE l.slug=?", (f"jellyfin-{slug}",))}


# ------------------------------------------------------------------ the Jellyfin client
def test_clean_source_validates():
    assert clean_source({"tags": [" Kids ", "kids", "Classic"]}) == {"tags": ["Kids", "Classic"], "tag_mode": "any",
                                                                  "types": ["Movie", "Episode", "Video"]}
    assert clean_source({"tags": "a, b", "tag_mode": "ALL", "types": ["Movie"]})["tag_mode"] == "all"
    for bad in ({}, {"tags": []}, {"tags": [3]}, {"tags": ["a|b"]}, {"tags": ["a"], "tag_mode": "some"},
                {"tags": ["a"], "types": ["Song"]}, "kids"):
        with pytest.raises(ValueError):
            clean_source(bad)


async def test_fetch_any_all_and_series(jf):
    c = Jellyfin(str(jf.server.make_url("")), JF_KEY)
    try:
        got = {p.name for p in await c.fetch(["kids"])}
        assert got == {"Kids Movie One", "Kids Movie Two"} | {f"Kids Show 1x{n}" for n in range(1, 5)}
        assert {p.name for p in await c.fetch(["kids", "adult"], "any")} >= {"Grown Up Movie", "Adult Show 1x1", "Kids Movie One"}
        assert {p.name for p in await c.fetch(["kids", "classic"], "all")} == {"Kids Movie Two"}
        assert {p.name for p in await c.fetch(["kids"], types=["Movie"])} == {"Kids Movie One", "Kids Movie Two"}
        ep = next(p for p in await c.fetch(["kids"]) if p.name == "Kids Show 1x2")
        assert (ep.series, ep.season, ep.episode, ep.kind, ep.seconds) == ("Kids Show", 1, 2, "Episode", 22 * 60)
        assert (await c.tags()) == ["adult", "classic", "kids"]
    finally:
        await c.close()


async def test_fetch_pages_and_skips_items_without_a_length(jf):
    for n in range(7):
        jf.movie(f"bulk{n}", f"Bulk {n}", 30, ["bulk"])
    jf.movie("nolen", "No Length", 0, ["bulk"])
    jf.items.append({"Id": "virt", "Name": "Missing", "Type": "Movie", "LocationType": "Virtual", "Tags": ["bulk"],
                     "RunTimeTicks": 100 * TICKS})
    import app.jellyfin as J
    old, J.PAGE = J.PAGE, 3
    try:
        c = Jellyfin(str(jf.server.make_url("")), JF_KEY)
        got = await c.fetch(["bulk"])
        await c.close()
    finally:
        J.PAGE = old
    assert sorted(p.name for p in got) == [f"Bulk {n}" for n in range(7)]


async def test_errors_are_reported_not_raised_raw(jf):
    bad = Jellyfin(str(jf.server.make_url("")), "wrong-key")
    with pytest.raises(JellyfinError, match="refused the API key"):
        await bad.info()
    await bad.close()
    jf.down = True
    c = Jellyfin(str(jf.server.make_url("")), JF_KEY)
    with pytest.raises(JellyfinError, match="answered 503"):
        await c.tags()
    assert not await c.reachable()
    await c.close()
    with pytest.raises(JellyfinError, match="not configured"):
        await Jellyfin("", "").tags()


# ------------------------------------------------------------------ creating a channel
async def test_status_and_tags_endpoints_never_leak_the_key(client):
    r = await client.get("/api/jellyfin")
    d = await r.json()
    assert d["configured"] and d["ok"] and d["name"] == "Test Jelly" and JF_KEY not in await_text(d)
    assert (await (await client.get("/api/jellyfin/tags")).json())["tags"] == ["adult", "classic", "kids"]
    p = await (await client.post("/api/jellyfin/preview", json={"tags": ["kids"]})).json()
    assert (p["programmes"], p["movies"], p["episodes"]) == (6, 2, 4) and p["hours"] > 3


def await_text(d):
    return str(d)


async def test_a_channel_plays_only_what_carries_the_tag(client):
    ch = await make_channel(client)
    assert ch["kind"] == "jellyfin" and ch["slug"] == "kids_tv" and ch["number"] == 403 and ch["group"] == "Jellyfin"
    assert ch["jellyfin"]["tags"] == ["kids"] and ch["jellyfin"]["matched"] == 6 and not ch["warnings"]
    assert titles(client, "kids_tv") == {"Kids Movie One", "Kids Movie Two"} | {f"Kids Show 1x{n}" for n in range(1, 5)}
    # what is planned is only from that set, and only programmes
    rows = client.app["db"].q("SELECT i.title, i.category, i.source FROM timeline_kids_tv t JOIN items i ON i.id=t.item_id")
    assert rows and {r["category"] for r in rows} == {"programme"} and {r["source"] for r in rows} == {"jellyfin"}
    assert all(r["title"] in titles(client, "kids_tv") for r in rows)
    # a programme library is not music-library content
    lib = await (await client.get("/api/items?limit=500")).json()
    assert lib["items"] and not [i for i in lib["items"] if i.get("source") == "jellyfin"]
    assert "Jellyfin: Kids TV" in [x["name"] for x in (await (await client.get("/api/libraries")).json())["libraries"]]


async def test_the_guide_is_planned_48_hours_ahead(client):
    await make_channel(client)
    now = time.time()
    rows = client.app["db"].q("SELECT start, duration FROM timeline_kids_tv WHERE state='scheduled' ORDER BY start")
    assert rows[0]["start"] <= now + 1 and rows[-1]["start"] + rows[-1]["duration"] >= now + 48 * 3600
    for a, b in zip(rows, rows[1:]):
        assert b["start"] == pytest.approx(a["start"] + a["duration"], abs=0.01)         # contiguous: no holes in the guide
    # and it keeps reaching 48 h ahead as time passes (the ticker's top-up)
    sched = client.app["channels"]["kids_tv"].sched
    sched.ensure(now + 5 * 3600)
    last = client.app["db"].one("SELECT MAX(start+duration) e FROM timeline_kids_tv")["e"]
    assert last >= now + 53 * 3600


async def test_the_xmltv_guide_lists_each_programme(client):
    await make_channel(client)
    root = ET.fromstring(await (await client.get("/epg.xml")).text())
    ids = [c.get("id") for c in root.findall("channel")]
    assert "kids_tv.tv" in ids and "kerrang00s.tv" in ids
    progs = [p for p in root.findall("programme") if p.get("channel") == "kids_tv.tv"]
    fmt = lambda s: time.mktime(time.strptime(s[:14], "%Y%m%d%H%M%S")) - time.timezone      # noqa: E731
    starts, stops = [fmt(p.get("start")) for p in progs], [fmt(p.get("stop")) for p in progs]
    assert starts[0] <= time.time() and stops[-1] >= time.time() + 48 * 3600 - 5
    assert all(abs(stops[i] - starts[i + 1]) < 2 for i in range(len(progs) - 1))
    ep = next(p for p in progs if p.findtext("sub-title", "").startswith("Kids Show 1x"))
    assert ep.findtext("title") == "Kids Show" and ep.findtext("desc") == "An episode."
    assert re.fullmatch(r"S01E0[1-4]", ep.find("episode-num[@system='onscreen']").text)
    assert ep.find("episode-num[@system='xmltv_ns']").text.startswith("0.")
    mv = next(p for p in progs if p.findtext("title", "").startswith("Kids Movie"))
    assert mv.findtext("desc").startswith("About Kids Movie") and mv.findtext("category") == "Comedy" and mv.findtext("date")
    # music channels keep their hour-long blocks
    assert {p.findtext("title") for p in root.findall("programme") if p.get("channel") == "kerrang00s.tv"} == {"Non Stop Kerrang TV"}
    # the playlist lists it like any channel, with its own logo and stream
    m3u = await (await client.get("/playlist.m3u")).text()
    assert 'tvg-id="kids_tv.tv"' in m3u and "/stream/kids_tv.ts" in m3u and "/logo/kids_tv.png" in m3u


async def test_never_idents_adverts_or_audience_even_when_attached(client):
    ch = await make_channel(client)
    app, db = client.app, client.app["db"]
    # force the issue: idents, bumpers and promos attached by hand to the channel's tables, then re-planned
    for r in db.q("SELECT id, category FROM items WHERE category IN ('ident','bumper','promo','interstitial')"):
        db.x("INSERT INTO channel_assets(channel, item_id, role) VALUES('kids_tv', ?, ?)", (r["id"], r["category"]))
    db.library_version += 1
    sched = app["channels"]["kids_tv"].sched
    sched.rebuild()
    cats = {r["category"] for r in db.q("SELECT i.category FROM timeline_kids_tv t JOIN items i ON i.id=t.item_id")}
    assert cats == {"programme"}
    assert not [r for r in db.q("SELECT 1 FROM items WHERE added_via='builtin' AND channels='kids_tv'")]
    assert ch["assets"] == 0
    # the API will not attach any
    ident = db.one("SELECT id FROM items WHERE category='ident'")["id"]
    r = await client.post("/api/channels/kids_tv/assets", json={"ids": [ident]})
    assert r.status == 400 and "Jellyfin channel" in (await r.json())["error"]
    r = await client.put(f"/api/assets/{ident}/channels", json={"channels": ["kids_tv", "scuzz"]})
    assert r.status == 400
    # a new ident with no channel list goes to the music channels only
    new = db.insert_item(source="youtube", video_id="vidIDENT001", title="New", artist="x", duration=9, category="ident", status="ok")
    assert "kids_tv" not in db.asset_channels(new) and "scuzz" in db.asset_channels(new)
    # audience participation: off, and stays off when somebody switches it on everywhere
    aud = app["audience"]
    assert not aud.enabled("kids_tv")
    aud.set_enabled(None, True)
    cfg = aud.icfg("kids_tv")
    assert not any(cfg[k] for k in aud.SWITCHES) and not aud.enabled("kids_tv") and aud.enabled("scuzz")
    r = await client.put("/api/settings?channel=kids_tv", json={"interaction": {"enabled": True, "qr_enabled": True}})
    assert not aud.enabled("kids_tv")
    # nothing public works either: no messages, no requests, and an administrator cannot start a poll
    r = await client.post("/api/v1/public/channels/kids_tv/messages", json={"nick": "a", "text": "hello there"})
    assert r.status in (403, 409, 422) and not db.one("SELECT 1 FROM messages WHERE channel='kids_tv'")
    r = await client.post("/api/v1/admin/audience/polls", json={"channel": "kids_tv"})
    assert r.status == 409 and "no audience participation" in (await r.json())["error"]
    assert not db.one("SELECT 1 FROM polls WHERE channel='kids_tv'")
    assert app["channels"]["kids_tv"].broadcaster._graphics(db.item(db.one("SELECT item_id FROM timeline_kids_tv")["item_id"]), 0, 60) is None


async def test_new_music_channels_still_get_the_shared_idents(client):
    await make_channel(client)
    assert client.app["db"].one("SELECT COUNT(*) c FROM channel_assets WHERE channel='kerrang'")["c"] > 0
    r = await client.post("/api/channels", json={"name": "Fresh"})
    assert r.status == 201
    n = client.app["db"].one("SELECT COUNT(*) c FROM channel_assets WHERE channel='fresh'")["c"]
    assert n == client.app["db"].one("SELECT COUNT(*) c FROM channel_assets WHERE channel='kerrang'")["c"]


async def test_the_logo_is_on_the_feed_whatever_the_shared_stream_mode(client):
    await make_channel(client)
    app = client.app
    app["settings"].update({"stream": {"mode": "copy"}})
    kerrang, jelly = app["channels"]["kerrang"], app["channels"]["kids_tv"]
    assert kerrang.settings["stream"]["mode"] == "copy" and jelly.settings["stream"]["mode"] == "overlay"
    from app.youtube import StreamInput
    cmd = jelly.broadcaster.build_cmd([StreamInput(url="http://x/v")], 0.0, 30.0, 0.0)
    assert "libx264" in cmd and "-filter_complex" in cmd
    logo = str(jelly.broadcaster.logo_path)
    assert logo in cmd and "overlay=W-w-" in " ".join(cmd) and cmd.count("-i") == 2
    assert "copy" not in cmd


@needs_ffmpeg
async def test_a_channel_without_a_logo_gets_a_wordmark_not_someone_elses(client):
    await make_channel(client, name="Movie Night")
    bc = client.app["channels"]["movie_night"].broadcaster
    assert bc.custom_logo_path.is_file() and bc.logo_path == bc.custom_logo_path
    assert bc.custom_logo_path.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert (await client.get("/logo/movie_night.png")).headers["Content-Type"] == "image/png"
    # resetting an uploaded logo brings the wordmark back rather than falling through to the bundled one
    await client.delete("/api/logo?channel=movie_night")
    assert bc.custom_logo_path.is_file()


async def test_it_needs_jellyfin_to_be_configured_and_sensible_tags(tmp_path, fake, jf):
    c = await serve(tmp_path, fake, jf, populate_music=False)
    try:
        for body in ({"name": "X", "kind": "jellyfin"}, {"name": "X", "kind": "jellyfin", "jellyfin": {"tags": []}},
                     {"name": "X", "kind": "plasma"}):
            assert (await c.post("/api/channels", json=body)).status == 400
        jf.down = True
        r = await c.post("/api/channels", json={"name": "X", "kind": "jellyfin", "jellyfin": {"tags": ["kids"]}})
        assert r.status == 502 and "503" in (await r.json())["error"]
        assert "x" not in (await (await c.get("/api/channels")).json())["channels"][0]["slug"]
        assert not c.app["db"].one("SELECT 1 FROM channels WHERE slug='x'")           # nothing half-made
    finally:
        await c.close()
    off = TestClient(TestServer(create_app(make_config(tmp_path / "off"), yt=YouTube(extractor=fake))))
    await off.start_server()
    await login(off)
    try:
        r = await off.post("/api/channels", json={"name": "X", "kind": "jellyfin", "jellyfin": {"tags": ["kids"]}})
        assert r.status == 400 and "not configured" in (await r.json())["error"]
        assert (await (await off.get("/api/jellyfin")).json()) == {"configured": False, "host": "", "tag_modes": ["any", "all"],
                                                                    "types": ["Movie", "Episode", "Video"]}
    finally:
        await off.close()


async def test_an_empty_tag_still_makes_the_channel_with_a_warning(client):
    ch = await make_channel(client, tags=("nothing-has-this",))
    assert ch["jellyfin"]["matched"] == 0 and ch["warnings"]
    assert client.app["channels"]["kids_tv"].sched.now_playing() is None


# ------------------------------------------------------------------ keeping in step with Jellyfin
async def test_changing_the_tags_replans_and_a_resync_adds_and_removes(client, jf):
    await make_channel(client)
    app, db = client.app, client.app["db"]
    reg, _sched = app["registry"], app["channels"]["kids_tv"].sched
    before_ids = [r["id"] for r in db.q("SELECT id FROM timeline_kids_tv WHERE state='scheduled'")]

    # a film is added and tagged: it joins the library; the plan people have seen is not reshuffled
    jf.movie("m9", "Brand New Kids Film", 95, ["kids"])
    res = await reg.sync_jellyfin("kids_tv")
    assert res["added"] == 1 and res["removed"] == 0 and "Brand New Kids Film" in titles(client, "kids_tv")
    assert [r["id"] for r in db.q("SELECT id FROM timeline_kids_tv WHERE state='scheduled'")][:len(before_ids)] == before_ids

    # a film is untagged: it leaves the library and every upcoming slot it had
    jf.items = [i for i in jf.items if i["Id"] != "m1"]
    res = await reg.sync_jellyfin("kids_tv")
    assert res["removed"] == 1 and "Kids Movie One" not in titles(client, "kids_tv")
    gone = db.one("SELECT id FROM items WHERE location='m1'")["id"]
    assert not db.one("SELECT 1 FROM timeline_kids_tv WHERE item_id=? AND state='scheduled' AND start>?", (gone, time.time()))
    assert db.one("SELECT enabled FROM items WHERE id=?", (gone,))["enabled"] == 0

    # different tags: re-planned from scratch, and the stored settings follow
    r = await client.put("/api/channels/kids_tv/jellyfin", json={"tags": ["adult"]})
    d = await r.json()
    assert r.status == 200 and d["channel"]["jellyfin"]["tags"] == ["adult"]
    assert titles(client, "kids_tv") == {"Grown Up Movie", "Adult Show 1x1"}
    played = {r["title"] for r in db.q("SELECT i.title FROM timeline_kids_tv t JOIN items i ON i.id=t.item_id "
                                       "WHERE t.state='scheduled' AND t.start>?", (time.time() + 5,))}
    assert played <= {"Grown Up Movie", "Adult Show 1x1"} and played
    r = await client.put("/api/channels/kids_tv/jellyfin", json={"tags": []})
    assert r.status == 400


async def test_the_background_refresh_never_empties_a_channel_by_mistake(client, jf):
    await make_channel(client)
    reg, db = client.app["registry"], client.app["db"]
    n = db.one("SELECT COUNT(*) c FROM library_items li JOIN libraries l ON l.id=li.library_id WHERE l.slug='jellyfin-kids_tv'")["c"]
    jf.items = []                                  # an odd, empty answer from the server
    res = await reg.sync_jellyfin("kids_tv", background=True)
    assert res.get("skipped") and db.one(
        "SELECT COUNT(*) c FROM library_items li JOIN libraries l ON l.id=li.library_id WHERE l.slug='jellyfin-kids_tv'")["c"] == n
    jf.down = True                                 # an unreachable server changes nothing either
    with pytest.raises(ChannelError):
        await reg.sync_jellyfin("kids_tv", background=True)
    assert db.one("SELECT COUNT(*) c FROM library_items li JOIN libraries l ON l.id=li.library_id WHERE l.slug='jellyfin-kids_tv'")["c"] == n
    assert (await client.post("/api/channels/kerrang/jellyfin/sync")).status == 400       # not a Jellyfin channel


async def test_programmes_survive_a_restart_and_deleting_the_channel_cleans_up(tmp_path, fake, jf):
    c = await serve(tmp_path, fake, jf)
    await make_channel(c)
    db = c.app["db"]
    start = db.one("SELECT MIN(start) s, COUNT(*) n FROM timeline_kids_tv")
    await c.close()
    c = await serve(tmp_path, fake, jf, populate_music=False)
    try:
        ch = (await (await c.get("/api/channels")).json())["channels"]
        assert [x["kind"] for x in ch] == ["music", "music", "music", "jellyfin"]
        assert c.app["channels"]["kids_tv"].kind == "jellyfin" and c.app["channels"]["kids_tv"].settings["schedule"]["interstitial_every"] == 0
        assert c.app["db"].one("SELECT MIN(start) s FROM timeline_kids_tv")["s"] == start["s"]       # the plan was kept
        r = await c.delete("/api/channels/kids_tv?confirm=kids_tv")
        assert r.status == 200
        d = c.app["db"]
        assert not d.one("SELECT 1 FROM libraries WHERE slug='jellyfin-kids_tv'")
        assert not d.one("SELECT 1 FROM items WHERE source='jellyfin'") and not d.one("SELECT 1 FROM jellyfin_meta")
        assert d.one("SELECT COUNT(*) c FROM items WHERE category='music_video'")["c"] == 40         # music untouched
    finally:
        await c.close()


async def test_duplicating_copies_the_tags_and_a_music_channel_cannot_become_jellyfin(client):
    await make_channel(client)
    r = await client.post("/api/channels/kids_tv/duplicate", json={"name": "Kids TV 2"})
    d = (await r.json())["channel"]
    assert r.status == 201 and d["kind"] == "jellyfin" and d["jellyfin"]["tags"] == ["kids"]
    r = await client.post("/api/channels", json={"name": "Bad", "kind": "jellyfin", "copy_of": "scuzz", "jellyfin": {"tags": ["kids"]}})
    assert r.status == 400


# ------------------------------------------------------------------ playing
async def test_playback_uses_the_original_file_with_the_key_in_a_header(client, jf):
    await make_channel(client)
    bc = client.app["channels"]["kids_tv"].broadcaster
    item = client.app["db"].item(client.app["db"].one("SELECT id FROM items WHERE location='m1'")["id"])
    inputs, dur = await bc._inputs(item, False)
    assert inputs[0].url.endswith("/Videos/m1/stream?static=true") and JF_KEY not in inputs[0].url
    assert inputs[0].headers["X-Emby-Token"] == JF_KEY and dur == 0.0
    cmd = bc.build_cmd(inputs, 0.0, 60.0, 0.0)
    assert "-headers" in cmd and JF_KEY in cmd[cmd.index("-headers") + 1] and "-reconnect" in cmd


@needs_ffmpeg
async def test_a_viewer_gets_a_transport_stream_from_jellyfin(tmp_path, fake, jf, clips):
    jf.clip = clips["long"]
    c = await serve(tmp_path, fake, jf, populate_music=False)
    try:
        c.app["settings"].update({"stream": {"width": 320, "height": 180, "preset": "ultrafast", "video_bitrate_k": 300,
                                             "idle_timeout": 1, "stall_timeout": 8}})
        jf.items = []
        jf.movie("clip", "The Clip", 40 / 60, ["demo"])           # 40 seconds, like the clip
        await make_channel(c, name="Demo", tags=("demo",))
        resp = await c.get("/stream/demo.ts")
        assert resp.status == 200 and resp.headers["Content-Type"] == "video/mp2t"
        data = bytearray()
        end = time.time() + 6
        try:
            while time.time() < end and len(data) < 188 * 400:
                try:
                    chunk = await asyncio.wait_for(resp.content.readany(), 8)
                except TimeoutError:
                    break
                if not chunk:
                    break
                data += chunk
        finally:
            resp.close()
        usable = len(data) - len(data) % 188
        assert usable > 188 * 100 and all(data[i] == 0x47 for i in range(0, usable, 188))
        assert any(h.get("X-Emby-Token") == JF_KEY for h in jf.stream_headers)               # ffmpeg sent the key as a header
        assert all("api_key" not in h.get("Host", "") for h in jf.stream_headers)
        np = c.app["channels"]["demo"].sched.now_playing()
        assert np and np["title"] == "The Clip"
    finally:
        await c.close()


async def test_jellyfin_trouble_does_not_bench_programmes(client, jf):
    """If Jellyfin is down when playback fails, the programme is not marked broken."""
    await make_channel(client)
    from app.streamer import PlayFailed
    bc = client.app["channels"]["kids_tv"].broadcaster
    db = client.app["db"]
    iid = db.one("SELECT id FROM items WHERE location='m1'")["id"]
    entry = {"id": 1, "item_id": iid, "item": db.item(iid), "start": time.time(), "duration": 60}
    for _ in range(5):
        await bc._on_failure(entry, PlayFailed("server gone", transient=True))
    bc.consecutive_failures = 0
    assert db.item(iid)["status"] == "ok" and db.item(iid)["fail_count"] == 0


# ------------------------------------------------------------------ the schedule itself
def test_planning_48_hours_of_a_big_library_is_quick(db, settings, clock):
    import random
    from app.scheduler import Scheduler
    from app.settings import JELLYFIN_SCHEDULE, ChannelSettings
    db.x("INSERT INTO channels(slug, enabled, archived, legacy, position, preset, created_at, updated_at, kind) "
         "VALUES('big',1,0,0,9,'{}',0,0,'jellyfin')")
    lid = db.x("INSERT INTO libraries(slug, name, created_at, updated_at) VALUES('jellyfin-big','x',0,0)").lastrowid
    db.x("INSERT INTO channel_libraries(channel, library_id) VALUES('big', ?)", (lid,))
    rng = random.Random(5)
    for n in range(3000):
        i = db.insert_item(source="jellyfin", location=f"j{n}", title=f"T{n}", artist=f"Show {n % 120}",
                           duration=rng.choice((600, 1320, 1500, 2700)), category="programme", status="ok")
        db.x("INSERT INTO library_items(library_id, item_id, added_at) VALUES(?,?,0)", (lid, i))
    view = ChannelSettings(settings, {"slug": "big", "kind": "jellyfin", "channel": {}, "schedule": dict(JELLYFIN_SCHEDULE),
                                      "interaction": {}})
    sch = Scheduler(db, view, rng=random.Random(1), clock=clock, channel="big")
    t = time.perf_counter()
    sch.ensure()
    took = time.perf_counter() - t
    last = db.one("SELECT MAX(start+duration) e, COUNT(*) n FROM timeline_big")
    assert last["e"] >= clock.t + 48 * 3600 and last["n"] > 100
    assert took < 3.0, f"planning 48 h of a 3000 programme library took {took:.1f}s (it blocks the event loop)"


def test_the_schema_upgrade_adds_kind_and_source(tmp_path):
    from .conftest import new_db
    d = new_db(tmp_path / "old.db")
    try:
        assert d.schema_version() == SCHEMA_VERSION >= 9
        assert {"kind", "source"} <= d.columns("channels") and d.columns("jellyfin_meta")
        assert {r["kind"] for r in d.q("SELECT kind FROM channels")} == {"music"}
    finally:
        d.close()
