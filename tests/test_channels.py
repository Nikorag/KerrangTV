"""Three channels from one library: Kerrang (primary), Scuzz (heavier), P-Rock (punk)."""
import base64
import collections
import random
import sqlite3

from aiohttp.test_utils import TestClient, TestServer

from app import iptv
from app.db import DB
from app.library import IngestError, Library, norm_channels
from app.main import create_app
from app.scheduler import Scheduler
from app.settings import CHANNELS, ChannelSettings, Settings
from app.youtube import YouTube

from .conftest import fill, make_config, vid
from .test_iptv import BASE, NOW, parse_m3u, xml_root
from .test_stream import add_local, assert_ts, read_stream, start

SLUGS = ["kerrang", "scuzz", "prock"]
HEAVY = {"metal", "metalcore", "nu-metal", "industrial"}
PUNK = {"punk", "ska-punk", "pop-punk"}
MIX = ["alt-rock", "pop-punk", "nu-metal", "metal", "post-hardcore", "punk", "emo", "indie-rock", "hard-rock", "rock",
       "industrial", "metalcore", "ska-punk"]


def views(db):
    base = Settings(db)
    return {c["slug"]: ChannelSettings(base, c) for c in CHANNELS}


def mixed_library(db, n=390):
    for i in range(n):
        db.insert_item(source="youtube", video_id=vid(i), title=f"Song {i}", artist=f"Artist {i % 130}", duration=200,
                       year=2000 + i % 10, genre=MIX[i % len(MIX)], category="music_video", status="ok")
    for n, slug in enumerate(SLUGS):
        for k in range(2):
            db.insert_item(source="youtube", video_id=vid(900000 + n * 10 + k), title=f"{slug} ident {k}",
                           artist=slug, duration=8, category="ident", status="ok", channels=slug)


# ------------------------------------------------------------- settings -----
def test_channels_have_distinct_identities_and_share_stream_settings(db):
    v = views(db)
    assert [c["slug"] for c in CHANNELS] == SLUGS
    ids = [v[s]["channel"]["id"] for s in SLUGS]
    assert ids == ["kerrang00s.tv", "scuzz00s.tv", "prock00s.tv"]
    assert len({v[s]["channel"]["number"] for s in SLUGS}) == 3 and len({v[s]["channel"]["name"] for s in SLUGS}) == 3
    assert v["kerrang"]["channel"]["epg_title"] == "Non Stop Kerrang TV"
    assert v["scuzz"]["schedule"]["genre_weights"]["metal"] > 1 > v["scuzz"]["schedule"]["genre_weights"]["pop-punk"]
    assert v["prock"]["schedule"]["genre_weights"]["punk"] > 1 and v["prock"]["schedule"]["genre_weights"]["metal"] == 0
    assert v["kerrang"]["schedule"]["genre_weights"] == {}
    v["scuzz"].update({"stream": {"width": 640, "height": 360}})          # stream settings are shared
    assert {v[s]["stream"]["width"] for s in SLUGS} == {640}


def test_channel_settings_are_independent_and_persist(db):
    v = views(db)
    v["scuzz"].update({"channel": {"name": "Scuzz!"}, "schedule": {"artist_gap": 2, "genre_weights": {"metal": 9}}})
    v["kerrang"].update({"schedule": {"artist_gap": 11}})
    again = views(db)                                                      # a fresh process reading the same DB
    assert again["scuzz"]["channel"]["name"] == "Scuzz!" and again["scuzz"]["channel"]["id"] == "scuzz00s.tv"
    assert (again["kerrang"]["schedule"]["artist_gap"], again["scuzz"]["schedule"]["artist_gap"],
            again["prock"]["schedule"]["artist_gap"]) == (11, 2, 6)
    assert again["scuzz"]["schedule"]["genre_weights"] == {"metal": 9}     # weight maps are replaced whole
    assert again["scuzz"]["schedule"]["year_weights"][1]["to"] == 2010     # rest of the preset kept
    assert again["kerrang"]["channel"]["name"] == "Kerrang! TV 00s"
    # the primary channel still uses the original single-channel keys
    assert {r["key"] for r in db.q("SELECT key FROM settings")} == {"schedule", "scuzz:channel", "scuzz:schedule"}


# ------------------------------------------------------------ scheduling ----
def test_each_channel_has_its_own_flavour_and_timeline(db, clock):
    mixed_library(db)
    v = views(db)
    scheds = {s: Scheduler(db, v[s], rng=random.Random(7), clock=clock, channel=s) for s in SLUGS}
    t0 = clock.t
    rows = {}
    for s in SLUGS:
        clock.t = t0
        fill(scheds[s], clock, 12)
        rows[s] = [dict(r) for r in db.q(
            f"SELECT t.*, i.genre, i.category, i.channels, i.artist FROM {scheds[s].table} t "
            "JOIN items i ON i.id=t.item_id ORDER BY t.start")]
    assert len({scheds[s].table for s in SLUGS}) == 3 and scheds["kerrang"].table == "timeline"
    share = {}
    for s in SLUGS:
        vids = [r for r in rows[s] if r["category"] == "music_video"]
        assert len(vids) > 150
        g = collections.Counter(r["genre"] for r in vids)
        share[s] = (sum(g[x] for x in HEAVY) / len(vids), sum(g[x] for x in PUNK) / len(vids))
        # idents never leak between channels, and each channel does get its own
        idents = {r["channels"] for r in rows[s] if r["category"] == "ident"}
        assert idents == {s}
        # contiguous, like any timeline
        assert all(abs(a["start"] + a["duration"] - b["start"]) < 1e-6 for a, b in zip(rows[s], rows[s][1:]))
    assert share["scuzz"][0] > 0.6 > share["kerrang"][0] > share["prock"][0]
    assert share["prock"][1] > 0.65 > share["kerrang"][1] > share["scuzz"][1]
    prock_genres = {r["genre"] for r in rows["prock"] if r["category"] == "music_video"}
    assert not prock_genres & HEAVY and "hard-rock" not in prock_genres          # weight 0 = never
    assert "indie-rock" not in {r["genre"] for r in rows["scuzz"]}
    # the channels are not copies of each other
    assert [r["item_id"] for r in rows["kerrang"][:30]] != [r["item_id"] for r in rows["scuzz"][:30]]


def test_zero_weight_everything_still_plays_rather_than_dead_air(db, clock):
    for i in range(6):
        db.insert_item(source="youtube", video_id=vid(i), title=f"S{i}", artist=f"A{i}", duration=200, genre="metal",
                       category="music_video", status="ok")
    s = Scheduler(db, views(db)["prock"], rng=random.Random(1), clock=clock, channel="prock")
    s.ensure()
    assert s.now_playing() is not None


def test_artist_weights_and_item_channel_lists(db, clock):
    for i in range(40):
        db.insert_item(source="youtube", video_id=vid(i), title=f"S{i}", artist="Slipknot" if i < 4 else f"A{i}",
                       duration=200, genre="metal", category="music_video", status="ok",
                       channels="kerrang" if i >= 36 else "")
    v = views(db)
    v["scuzz"].update({"schedule": {"artist_weights": {"slipknot": 30}, "artist_gap": 1, "repeat_minutes": 15,
                                    "interstitial_every": 0}})
    s = Scheduler(db, v["scuzz"], rng=random.Random(3), clock=clock, channel="scuzz")
    fill(s, clock, 8)
    rows = db.q(f"SELECT i.artist, i.channels FROM {s.table} t JOIN items i ON i.id=t.item_id")
    assert sum(r["artist"] == "Slipknot" for r in rows) / len(rows) > 0.3        # 10% of the pool, heavily boosted
    assert all(r["channels"] == "" for r in rows)                                # kerrang-only videos stay off Scuzz


def test_norm_channels():
    assert norm_channels(None) == norm_channels("") == norm_channels("all") == ""
    assert norm_channels("Scuzz") == "scuzz" and norm_channels("kerrang, p-rock") == "kerrang,prock"
    assert norm_channels(["prock", "scuzz", "kerrang"]) == ""                    # every channel = no restriction
    try:
        norm_channels("mtv2")
    except IngestError as e:
        assert "unknown channel" in str(e)
    else:
        raise AssertionError("unknown channel accepted")


def test_single_channel_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL DEFAULT 'youtube', video_id TEXT,
          location TEXT, title TEXT NOT NULL DEFAULT '', artist TEXT NOT NULL DEFAULT '', duration REAL NOT NULL DEFAULT 0,
          thumbnail TEXT NOT NULL DEFAULT '', year INTEGER, genre TEXT NOT NULL DEFAULT '',
          category TEXT NOT NULL DEFAULT 'music_video', weight REAL NOT NULL DEFAULT 1.0, enabled INTEGER NOT NULL DEFAULT 1,
          status TEXT NOT NULL DEFAULT 'unchecked', status_detail TEXT NOT NULL DEFAULT '', last_checked REAL,
          fail_count INTEGER NOT NULL DEFAULT 0, play_count INTEGER NOT NULL DEFAULT 0, last_played REAL,
          added_at REAL NOT NULL, added_via TEXT NOT NULL DEFAULT '');
        INSERT INTO items(video_id, title, category, added_at) VALUES ('aaaaaaaaaaa', 'Song', 'music_video', 1),
          ('bbbbbbbbbbb', 'Kerrang ident', 'ident', 1), ('ccccccccccc', 'Kerrang promo', 'promo', 1);
    """)
    con.commit()
    con.close()
    db = DB(path)
    try:
        got = {r["title"]: r["channels"] for r in db.q("SELECT title, channels FROM items")}
        assert got == {"Song": "", "Kerrang ident": "kerrang", "Kerrang promo": "kerrang"}
        DB(path).close()                                                       # second open: nothing left to migrate
    finally:
        db.close()


# ------------------------------------------------------------ guide ---------
def infos(db):
    v = views(db)
    return [{**v[s]["channel"], "slug": s} for s in SLUGS]


def test_m3u_lists_three_channels_with_their_own_urls(db):
    chans = parse_m3u(iptv.m3u(infos(db), BASE))
    assert [c[1] for c in chans] == ["Kerrang! TV 00s", "Scuzz 00s", "P-Rock 00s"]
    assert [c[2] for c in chans] == [f"{BASE}/stream.ts", f"{BASE}/stream/scuzz.ts", f"{BASE}/stream/prock.ts"]
    assert [c[0]["tvg-logo"] for c in chans] == [f"{BASE}/logo.png", f"{BASE}/logo/scuzz.png", f"{BASE}/logo/prock.png"]
    assert [c[0]["tvg-chno"] for c in chans] == ["400", "401", "402"]
    assert len({c[0]["tvg-id"] for c in chans}) == 3


def test_xmltv_has_a_guide_for_every_channel(db):
    root = xml_root(iptv.xmltv(infos(db), BASE, NOW))                          # also validates against the DTD
    ids = [c.get("id") for c in root.findall("channel")]
    assert ids == [c[0]["tvg-id"] for c in parse_m3u(iptv.m3u(infos(db), BASE))]
    titles = collections.defaultdict(set)
    count = collections.Counter()
    for p in root.findall("programme"):
        titles[p.get("channel")].add(p.find("title").text)
        count[p.get("channel")] += 1
    assert dict(titles) == {"kerrang00s.tv": {"Non Stop Kerrang TV"}, "scuzz00s.tv": {"Non Stop Scuzz"},
                            "prock00s.tv": {"Non Stop P-Rock"}}
    assert len(set(count.values())) == 1 and count["scuzz00s.tv"] >= 49


# ------------------------------------------------------------ HTTP ----------
async def test_api_serves_and_controls_each_channel(tmp_path, fake):
    c = await start(tmp_path, fake)
    app = c.app
    try:
        mixed_library(app["db"], 130)
        text = await (await c.get("/playlist.m3u")).text()
        base = str(c.make_url("")).rstrip("/")
        assert [x[2] for x in parse_m3u(text)] == [f"{base}/stream.ts", f"{base}/stream/scuzz.ts", f"{base}/stream/prock.ts"]
        assert len(parse_m3u(await (await c.get("/playlist.m3u?channel=prock")).text())) == 1
        assert len(xml_root(await (await c.get("/epg.xml")).text()).findall("channel")) == 3
        for path, status in (("/stream/scuzz.ts", 200), ("/stream/prock.ts", 200), ("/stream/mtv.ts", 404),
                             ("/logo/scuzz.png", 200), ("/logo/prock.png", 200), ("/logo/mtv.png", 404)):
            assert (await (c.head(path) if "stream" in path else c.get(path))).status == status, path
        logos = {s: await (await c.get("/logo.png" if s == "kerrang" else f"/logo/{s}.png")).read() for s in SLUGS}
        assert len(set(logos.values())) == 3 and all(b[:8] == b"\x89PNG\r\n\x1a\n" for b in logos.values())

        st = await (await c.get("/api/status?channel=scuzz")).json()
        assert st["channel"] == "scuzz" and [x["slug"] for x in st["channels"]] == SLUGS
        assert st["urls"]["stream"].endswith("/stream/scuzz.ts") and st["stream"]["channel"] == "scuzz"
        assert all(x["now_playing"] for x in st["channels"])
        assert (await c.get("/api/status?channel=mtv")).status == 404
        on = {s: (await (await c.get(f"/api/schedule?channel={s}")).json()) for s in SLUGS}
        assert len({tuple(u["item_id"] for u in on[s]["upcoming"][:8]) for s in SLUGS}) == 3

        # settings: per-channel sections stay with the channel; ids must stay unique
        r = await c.put("/api/settings?channel=prock", json={"channel": {"name": "P-Rock!"}, "schedule": {"artist_gap": 3}})
        assert r.status == 200
        got = {s: (await (await c.get(f"/api/settings?channel={s}")).json()) for s in SLUGS}
        assert [got[s]["settings"]["channel"]["name"] for s in SLUGS] == ["Kerrang! TV 00s", "Scuzz 00s", "P-Rock!"]
        assert [got[s]["settings"]["schedule"]["artist_gap"] for s in SLUGS] == [6, 6, 3]
        assert [x["slug"] for x in got["scuzz"]["meta"]["channels"]] == SLUGS
        assert (await c.put("/api/settings?channel=scuzz", json={"channel": {"id": "kerrang00s.tv"}})).status == 400

        # skipping one channel leaves the others alone
        before = {s: app["channels"][s].sched.now_playing()["id"] for s in SLUGS}
        assert (await c.post("/api/schedule/skip?channel=scuzz")).status == 200
        after = {s: app["channels"][s].sched.now_playing()["id"] for s in SLUGS}
        assert after["scuzz"] != before["scuzz"] and after["kerrang"] == before["kerrang"] and after["prock"] == before["prock"]

        # restricting an item to one channel removes it from the others' upcoming schedule
        target = (await (await c.get("/api/schedule?channel=kerrang")).json())["upcoming"][3]["item_id"]
        r = await c.patch(f"/api/items/{target}", json={"channels": ["prock"]})
        assert r.status == 200 and (await r.json())["item"]["channels"] == "prock"
        up = (await (await c.get("/api/schedule?channel=kerrang&upcoming=200")).json())["upcoming"]
        assert target not in [u["item_id"] for u in up]
        assert (await c.patch(f"/api/items/{target}", json={"channels": "mtv"})).status == 400
        n_all = (await (await c.get("/api/items")).json())["total"]
        n_scuzz = (await (await c.get("/api/items?channel=scuzz")).json())["total"]
        assert n_all - n_scuzz == 5                                            # 4 other-channel idents + the item above
        h = await (await c.get("/healthz")).json()
        assert h["status"] == "ok" and set(h["channels"]) == set(SLUGS)
    finally:
        await c.close()


async def test_per_channel_streams_need_no_login(tmp_path, fake):
    cfg = make_config(tmp_path)
    cfg.admin_user, cfg.admin_password = "admin", "pw"
    c = TestClient(TestServer(create_app(cfg, yt=YouTube(extractor=fake))))
    await c.start_server()
    try:
        assert (await c.head("/stream/scuzz.ts")).status == 200 and (await c.get("/logo/prock.png")).status == 200
        assert (await c.get("/api/status?channel=scuzz")).status == 401
        ok = {"Authorization": "Basic " + base64.b64encode(b"admin:pw").decode()}
        assert (await c.get("/api/status?channel=scuzz", headers=ok)).status == 200
    finally:
        await c.close()


async def test_logo_upload_is_per_channel(tmp_path, fake):
    c = await start(tmp_path, fake)
    try:
        before = await (await c.get("/logo.png")).read()
        png = (c.app["channels"]["prock"].broadcaster.logo_path).read_bytes()
        assert (await c.post("/api/logo?channel=scuzz", data=png)).status == 200
        assert (c.app["cfg"].data_dir / "logo_scuzz.png").is_file() and not (c.app["cfg"].data_dir / "logo.png").exists()
        assert await (await c.get("/logo.png")).read() == before
        assert (await c.delete("/api/logo?channel=scuzz")).status == 200
        assert c.app["channels"]["scuzz"].broadcaster.logo_path.name == "logo_scuzz.png"
        assert c.app["channels"]["scuzz"].broadcaster.logo_path.parent.name == "assets"
    finally:
        await c.close()


async def test_two_channels_stream_at_once_and_idle_ones_cost_nothing(tmp_path, fake, clips):
    import asyncio
    c = await start(tmp_path, fake)
    app = c.app
    try:
        for name in ("a", "b", "c", "long"):
            add_local(app, clips[name], f"Clip {name}")
        scuzz, kerrang = await asyncio.gather(read_stream(c, 5, "/stream/scuzz.ts"), read_stream(c, 5, "/stream.ts"))
        assert_ts(scuzz)
        assert_ts(kerrang)
        chans = app["channels"]
        assert chans["scuzz"].broadcaster.bytes_out > 0 and chans["kerrang"].broadcaster.bytes_out > 0
        assert chans["prock"].broadcaster.state == "idle" and chans["prock"].broadcaster.task is None
        assert chans["scuzz"].broadcaster.failures == 0 and chans["kerrang"].broadcaster.failures == 0
        cmd = chans["scuzz"].broadcaster.slate_cmd(1, 0)
        assert any("logo_scuzz.png" in x for x in cmd)
    finally:
        await c.close()


def test_later_seed_batches_are_merged_once(tmp_path, fake, monkeypatch):
    import json

    from app import main
    seed_dir = tmp_path / "seed"
    seed_dir.mkdir()
    item = lambda n, **kw: {"source": "youtube", "video_id": vid(n), "title": f"S{n}", "artist": "A", "duration": 200, **kw}  # noqa: E731
    (seed_dir / "library.json").write_text(json.dumps({"items": [item(1), item(2, category="ident", channels="kerrang")]}))
    monkeypatch.setattr(main, "SEED_DIR", seed_dir)
    monkeypatch.setattr(main, "SEED_FILE", seed_dir / "library.json")
    cfg = make_config(tmp_path)
    cfg.seed = True

    def boot():
        app = create_app(cfg, yt=YouTube(extractor=fake))
        main._seed(app)
        rows = {r["video_id"]: r["channels"] for r in app["db"].q("SELECT video_id, channels FROM items")}
        return app, rows
    app, rows = boot()
    assert rows == {vid(1): "", vid(2): "kerrang"}
    app["db"].delete_item(app["db"].item_by_video(vid(1))["id"])               # the user removes a seeded video
    app["db"].close()
    (seed_dir / "library_v2.json").write_text(json.dumps({"items": [item(1), item(3, genre="punk")]}))
    app, rows = boot()                                                         # upgrade: a new batch has appeared
    assert set(rows) == {vid(1), vid(2), vid(3)}
    app["db"].delete_item(app["db"].item_by_video(vid(3))["id"])
    app["db"].close()
    app, rows = boot()                                                         # next start: batch is not re-applied
    assert set(rows) == {vid(1), vid(2)}
    app["db"].close()
