import asyncio
import base64

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.main import create_app
from app.youtube import YouTube

from .conftest import make_config, populate, vid


@pytest.fixture
async def client(tmp_path, fake):
    app = create_app(make_config(tmp_path), yt=YouTube(extractor=fake))
    c = TestClient(TestServer(app))
    await c.start_server()
    c.fake = fake
    yield c
    await c.close()


async def job_done(client, job):
    for _ in range(300):
        job = (await (await client.get(f"/api/jobs/{job['id']}")).json())["job"]
        if job["finished"]:
            return job
        await asyncio.sleep(0.02)
    raise AssertionError("job did not finish")


async def test_health_and_iptv_endpoints(client):
    r = await client.get("/healthz")
    assert r.status == 200 and (await r.json())["status"] == "ok"
    r = await client.get("/playlist.m3u")
    text = await r.text()
    assert r.status == 200 and "mpegurl" in r.headers["Content-Type"] and text.startswith("#EXTM3U")
    base = f"http://127.0.0.1:{client.port}"
    assert f"{base}/stream.ts" in text and f'url-tvg="{base}/epg.xml"' in text
    r = await client.get("/epg.xml")
    assert r.status == 200 and "xml" in r.headers["Content-Type"] and "Non Stop Kerrang TV" in await r.text()
    r = await client.get("/logo.png")
    assert r.status == 200 and (await r.read())[:8] == b"\x89PNG\r\n\x1a\n"
    r = await client.get("/")
    assert r.status == 200 and "Control Room" in await r.text()


async def test_public_url_and_forwarded_headers(client):
    r = await client.get("/playlist.m3u", headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "tv.example.org"})
    assert "https://tv.example.org/stream.ts" in await r.text()
    client.app["cfg"].public_url = "http://10.0.0.5:9000"
    assert "http://10.0.0.5:9000/stream.ts" in await (await client.get("/playlist.m3u")).text()
    assert 'channel="kerrang00s.tv"' in await (await client.get("/epg.xml")).text()


async def test_stream_head_request_does_not_start_encoder(client):
    r = await client.head("/stream.ts")
    assert r.status == 200 and r.headers["Content-Type"] == "video/mp2t"
    assert client.app["broadcaster"].state == "idle" and not client.app["broadcaster"].clients


async def test_status_with_empty_library(client):
    d = await (await client.get("/api/status")).json()
    assert d["now_playing"] is None and d["upcoming"] == [] and d["counts"]["total"] == 0
    assert d["stream"]["state"] == "idle" and "cpu_percent" in d["system"] and "rss_mb" in d["system"]


async def test_add_edit_disable_delete_item(client):
    v = client.fake.add(1, title="Ash - Burn Baby Burn (Official Video)", duration=210)
    r = await client.post("/api/items", json={"url": f"https://youtu.be/{v}", "genre": "alt-rock"})
    assert r.status == 201
    item = (await r.json())["item"]
    assert (item["artist"], item["title"]) == ("Ash", "Burn Baby Burn")
    assert (await client.post("/api/items", json={"url": v})).status == 200         # duplicate
    r = await client.post("/api/items", json={"url": "https://example.com/nope"})
    assert r.status == 400 and "valid YouTube" in (await r.json())["error"]

    r = await client.patch(f"/api/items/{item['id']}", json={"title": "Burn Baby Burn!", "year": 2001, "weight": 2.5,
                                                              "category": "promo", "enabled": False})
    got = (await r.json())["item"]
    assert (got["title"], got["year"], got["weight"], got["category"], got["enabled"]) == ("Burn Baby Burn!", 2001, 2.5, "promo", 0)
    assert (await client.patch(f"/api/items/{item['id']}", json={"category": "nonsense"})).status == 400
    assert (await client.patch(f"/api/items/{item['id']}", json={"weight": -1})).status == 400
    assert (await client.patch("/api/items/99999", json={"title": "x"})).status == 404

    d = await (await client.get("/api/items?enabled=0")).json()
    assert d["total"] == 1
    assert (await client.delete(f"/api/items/{item['id']}")).status == 200
    assert (await (await client.get("/api/items")).json())["total"] == 0


async def test_library_search_filter_sort_paginate(client):
    populate(client.app["db"], videos=120, interstitials=8)
    client.app["db"].x("UPDATE items SET status='deleted' WHERE id<=5")
    d = await (await client.get("/api/items?limit=50&offset=100")).json()
    assert d["total"] == 128 and len(d["items"]) == 28
    assert (await (await client.get("/api/items?category=interstitials")).json())["total"] == 8
    assert (await (await client.get("/api/items?category=ident")).json())["total"] == 2
    assert (await (await client.get("/api/items?status=problem")).json())["total"] == 5
    assert (await (await client.get("/api/items?genre=emo")).json())["total"] == 20
    d = await (await client.get("/api/items?q=Song 11&sort=title")).json()
    assert [i["title"] for i in d["items"]] == ["Song 11", "Song 110", "Song 111", "Song 112", "Song 113", "Song 114",
                                                "Song 115", "Song 116", "Song 117", "Song 118", "Song 119"]
    s = await (await client.get("/api/status")).json()
    assert s["counts"]["unavailable"] == 5 and s["counts"]["videos_available"] == 115 and s["counts"]["interstitials"] == 8
    assert s["now_playing"] and len(s["upcoming"]) == 10


async def test_bulk_actions(client):
    populate(client.app["db"], videos=10, interstitials=0)
    ids = [i["id"] for i in (await (await client.get("/api/items")).json())["items"]][:4]
    await client.post("/api/items/bulk", json={"ids": ids, "action": "update", "patch": {"category": "bumper", "enabled": False}})
    d = await (await client.get("/api/items?category=bumper&enabled=0")).json()
    assert d["total"] == 4
    await client.post("/api/items/bulk", json={"ids": ids[:2], "action": "delete"})
    assert (await (await client.get("/api/items")).json())["total"] == 8
    assert (await client.post("/api/items/bulk", json={"ids": [], "action": "delete"})).status == 400
    for i in ids[2:]:
        client.fake.fail[vid(i - 1)] = "ERROR: Private video"
    r = await client.post("/api/items/bulk", json={"ids": ids[2:], "action": "check"})
    job = await job_done(client, (await r.json())["job"])
    assert job["result"]["problems"] == 2
    assert (await (await client.get("/api/items?status=private")).json())["total"] == 2
    # videos found dead are pulled from the upcoming schedule straight away
    upcoming = (await (await client.get("/api/schedule?upcoming=100")).json())["upcoming"]
    assert upcoming and not set(ids[2:]) & {u["item_id"] for u in upcoming}


async def test_import_endpoints_and_search(client):
    f = client.fake
    f.playlists["PLtestplaylist00001"] = [{"id": vid(n), "title": f"B{n} - S{n}", "duration": 200} for n in range(12)]
    r = await client.post("/api/import/playlist", json={"url": "https://www.youtube.com/playlist?list=PLtestplaylist00001"})
    assert r.status == 202
    assert (await job_done(client, (await r.json())["job"]))["added"] == 12
    assert (await client.post("/api/import/playlist", json={"url": "nope"})).status == 400
    f.add(100); f.add(101)
    r = await client.post("/api/import/urls", json={"text": f"{vid(100)}\n{vid(101)}\n{vid(1)}", "category": "ident"})
    job = await job_done(client, (await r.json())["job"])
    assert (job["added"], job["duplicates"]) == (2, 1)
    r = await client.post("/api/import/manifest", json={"text": f"url,title,artist,duration\n{vid(200)},T,A,99\n"})
    assert (await job_done(client, (await r.json())["job"]))["added"] == 1
    assert (await client.post("/api/import/manifest", json={"text": "{broken"})).status == 400
    f.search_results = [{"id": vid(1), "title": "B1 - S1", "duration": 200}, {"id": vid(300), "title": "New - One", "duration": 100}]
    res = (await (await client.get("/api/search?q=anything")).json())["results"]
    assert [(x["video_id"], x["in_library"]) for x in res] == [(vid(1), True), (vid(300), False)]
    assert (await client.get("/api/search?q=")).status == 400
    exp = await (await client.get("/api/export")).json()
    assert len(exp["items"]) == 15


async def test_settings_roundtrip_validation_and_persistence(client, tmp_path, fake):
    s = (await (await client.get("/api/settings")).json())
    assert s["settings"]["channel"]["epg_title"] == "Non Stop Kerrang TV" and "music_video" in s["meta"]["categories"]
    r = await client.put("/api/settings", json={"stream": {"logo_width_pct": 20, "logo_margin_x": 40},
                                                "schedule": {"interstitial_every": 4}, "channel": {"name": "K! TV"}})
    assert r.status == 200
    for bad in ({"stream": {"mode": "magic"}}, {"stream": {"width": 853}}, {"stream": {"logo_opacity": 3}},
                {"schedule": {"timezone": "Mars/Olympus"}}, {"channel": {"id": " "}}, {"stream": {"fps": "fast"}},
                {"stream": "x"}):
        r = await client.put("/api/settings", json=bad)
        assert r.status == 400, bad
    assert "K! TV" in await (await client.get("/playlist.m3u")).text()
    # a second app instance on the same data directory sees the saved settings
    app2 = create_app(make_config(tmp_path), yt=YouTube(extractor=fake))
    st = app2["settings"].all()
    assert (st["stream"]["logo_width_pct"], st["stream"]["logo_margin_x"], st["schedule"]["interstitial_every"]) == (20, 40, 4)
    assert st["stream"]["width"] == 854                        # untouched defaults still present
    app2["db"].close()


async def test_schedule_endpoints(client):
    populate(client.app["db"], videos=60)
    d = await (await client.get("/api/schedule")).json()
    first = d["now_playing"]["id"]
    assert len(d["upcoming"]) >= 19
    await client.post("/api/schedule/skip")
    d = await (await client.get("/api/schedule")).json()
    assert d["now_playing"]["id"] != first and d["history"][0]["state"] == "skipped"
    assert (await client.post("/api/schedule/rebuild")).status == 200


async def test_admin_auth_protects_ui_but_not_iptv(tmp_path, fake):
    cfg = make_config(tmp_path)
    cfg.admin_user, cfg.admin_password = "operator", "s3cret"
    c = TestClient(TestServer(create_app(cfg, yt=YouTube(extractor=fake))))
    await c.start_server()
    try:
        for open_path in ("/playlist.m3u", "/epg.xml", "/healthz", "/logo.png"):
            assert (await c.get(open_path)).status == 200
        assert (await c.get("/api/status")).status == 401
        assert (await c.get("/")).status == 401
        bad = {"Authorization": "Basic " + base64.b64encode(b"operator:wrong").decode()}
        assert (await c.get("/api/status", headers=bad)).status == 401
        good = {"Authorization": "Basic " + base64.b64encode(b"operator:s3cret").decode()}
        assert (await c.get("/api/status", headers=good)).status == 200
    finally:
        await c.close()


async def test_logo_upload_and_reset(client, tmp_path):
    pytest.importorskip("PIL")
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (300, 100), (255, 0, 0, 128)).save(buf, "PNG")
    r = await client.post("/api/logo", data=buf.getvalue())
    assert r.status == 200
    custom = client.app["cfg"].data_dir / "logo.png"
    assert custom.is_file() and client.app["broadcaster"].logo_path == custom
    assert (await client.post("/api/logo", data=b"this is not an image")).status == 400
    assert custom.is_file()                                    # a bad upload does not destroy the current logo
    await client.delete("/api/logo")
    assert not custom.exists() and client.app["broadcaster"].logo_path.name == "logo.png"
