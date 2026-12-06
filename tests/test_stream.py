"""End-to-end streaming tests against real ffmpeg, using locally generated
clips (no YouTube access needed)."""
import asyncio
import json
import random
import subprocess
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.main import create_app
from app.youtube import YouTube

from .conftest import login, make_config, needs_ffmpeg

pytestmark = needs_ffmpeg

FAST = {"stream": {"width": 320, "height": 180, "preset": "ultrafast", "video_bitrate_k": 300, "idle_timeout": 1,
                   "stall_timeout": 5}}


async def start(tmp_path, fake, settings=None):
    app = create_app(make_config(tmp_path), yt=YouTube(extractor=fake))
    app["settings"].update({**FAST, **(settings or {})} if not settings or "stream" not in settings
                           else {**settings, "stream": {**FAST["stream"], **settings["stream"]}})
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    return c


def add_local(app, path, title, category="music_video", artist=None, duration=None):
    dur = duration or float(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)]).decode())
    item_id, _ = app["lib"].add_record({"source": "local", "location": str(path), "title": title,
                                        "artist": artist or title, "duration": dur, "category": category, "status": "ok"})
    return item_id


async def read_stream(client, seconds, path="/stream.ts"):
    resp = await client.get(path)
    assert resp.status == 200 and resp.headers["Content-Type"] == "video/mp2t"
    data = bytearray()
    end = time.time() + seconds
    try:
        while time.time() < end:
            try:
                chunk = await asyncio.wait_for(resp.content.readany(), 6)
            except TimeoutError:
                break
            if not chunk:
                break
            data += chunk
    finally:
        resp.close()
    return bytes(data)


def assert_ts(data):
    assert len(data) > 188 * 50, f"only {len(data)} bytes received"
    usable = len(data) - len(data) % 188        # the HTTP read may end mid-packet when we hang up
    assert all(data[i] == 0x47 for i in range(0, usable, 188)), "TS sync byte lost: stream is not packet aligned"


def test_tsclock_measures_stream_end_and_handles_wrap(tmp_path, clips):
    from app.streamer import PTS_WRAP, TsClock
    for offset in (0.0, 1234.5, PTS_WRAP - 2.0, 3 * PTS_WRAP + 100.0):      # incl. across the 26.5 h wrap
        out = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(clips["a"]), "-c", "copy",
                              "-muxdelay", "0", "-muxpreload", "0", "-output_ts_offset", f"{offset % PTS_WRAP:.3f}",
                              "-f", "mpegts", "pipe:1"], capture_output=True, check=True).stdout
        clock = TsClock(offset, 25)
        for i in range(0, len(out), 188 * 100):
            clock.feed(out[i:i + 188 * 100])
        assert clock.seen and 3.95 < clock.end < 4.15, (offset, clock.end)
    junk = TsClock(0.0)
    junk.feed(bytes([0x47, 0x40, 0x00, 0x10]) + b"\xff" * 184)             # PSI-looking packet: ignored
    junk.feed(b"")
    assert not junk.seen and junk.end == 0.0


def probe(data, tmp_path, name="cap.ts"):
    f = tmp_path / name
    f.write_bytes(data)
    out = json.loads(subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_streams", "-show_entries", "packet=pts_time,dts_time,stream_index,flags", "-of", "json", str(f)]))
    streams = {s["codec_type"]: s for s in out["streams"]}
    vidx = streams["video"]["index"]
    vpts = [float(p["pts_time"]) for p in out["packets"] if p["stream_index"] == vidx and "pts_time" in p]
    vdts = [float(p["dts_time"]) for p in out["packets"] if p["stream_index"] == vidx and "dts_time" in p]
    assert vdts == sorted(vdts), "video DTS stepped backwards"
    assert len(set(vpts)) == len(vpts), "duplicate video timestamps (items overlap)"
    apts = [float(p["pts_time"]) for p in out["packets"] if p["stream_index"] != vidx and "pts_time" in p]
    return streams, sorted(vpts), apts


async def test_continuous_stream_across_items(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    app = c.app
    try:
        for name in ("a", "b", "c"):
            add_local(app, clips[name], f"Clip {name}")
        add_local(app, clips["ident"], "Ident", "ident")
        data = await read_stream(c, 15)
        assert_ts(data)
        streams, vpts, apts = probe(data, tmp_path)
        assert streams["video"]["codec_name"] == "h264" and streams["audio"]["codec_name"] == "aac"
        assert (streams["video"]["width"], streams["video"]["height"]) == (320, 180)
        from collections import Counter
        deltas = Counter(round(b - a, 3) for a, b in zip(vpts, vpts[1:]))
        assert deltas.most_common(1)[0][0] == 0.04 and deltas[0.04] > 0.95 * len(vpts)     # steady 25 fps
        # one unbroken programme: timestamps keep rising through every item boundary, no resets, no holes
        assert vpts[-1] - vpts[0] > 11
        gaps = [b - a for a, b in zip(vpts, vpts[1:])]
        assert max(gaps) < 0.2, f"timestamp hole of {max(gaps):.2f}s at an item boundary"
        assert apts == sorted(apts), "audio timestamps stepped backwards at an item boundary"
        assert max(b - a for a, b in zip(apts, apts[1:])) < 0.1
        bc = app["broadcaster"]
        assert bc.items_played >= 3 and bc.failures == 0
        hist = app["sched"].history(20)
        assert sum(h["state"] == "aired" for h in hist) >= 3
        assert any(h["category"] == "ident" for h in hist + app["sched"].upcoming(5) + [app["sched"].now_playing()])
        assert app["db"].one("SELECT SUM(play_count) s FROM items")["s"] >= 3
        # encoder shuts down once the last viewer has gone
        for _ in range(60):
            if bc.state == "idle":
                break
            await asyncio.sleep(0.1)
        assert bc.state == "idle" and bc.proc is None
        st = await (await c.get("/api/status")).json()
        assert st["stream"]["state"] == "idle" and st["stream"]["healthy"]
    finally:
        await c.close()


async def test_missing_item_is_skipped_and_flagged(tmp_path, fake, clips):
    c = await start(tmp_path, fake, {"schedule": {"interstitial_every": 0}})
    app = c.app
    try:
        bad = add_local(app, tmp_path / "does-not-exist.mp4", "Gone", duration=4)
        app["sched"].ensure()                       # only the broken item exists: it is first in the timeline
        for name in ("a", "b", "c"):
            add_local(app, clips[name], f"Clip {name}")
        data = await read_stream(c, 7)
        assert_ts(data)
        streams, vpts, _ = probe(data, tmp_path)
        assert vpts[-1] - vpts[0] > 4               # good videos played straight away
        item = app["db"].item(bad)
        assert item["status"] == "unavailable" and item["fail_count"] == 1
        assert any(h["state"] == "failed" and h["item_id"] == bad for h in app["sched"].history(20))
        assert bad not in [u["item_id"] for u in app["sched"].upcoming(50)]
        assert app["broadcaster"].failures >= 1 and app["broadcaster"].items_played >= 1
    finally:
        await c.close()


async def test_expired_url_is_re_resolved(tmp_path, fake, clips):
    """First resolution hands back a dead URL (as an expired googlevideo link
    would be); the streamer must force a fresh resolve and carry on."""
    c = await start(tmp_path, fake)
    app = c.app
    try:
        v = fake.add(1, duration=4, url=str(tmp_path / "expired.mp4"))
        orig = fake.__call__

        def flaky(url, opts):
            info = orig(url, opts)
            if sum(1 for u, _ in fake.calls if v in u) >= 2:
                info["url"] = str(clips["a"])       # the re-resolved URL works
            return info

        app["yt"]._extract_impl = flaky
        app["lib"].add_record({"video_id": v, "artist": "A", "title": "T", "duration": 4, "status": "ok"})
        data = await read_stream(c, 6)
        assert_ts(data)
        _, vpts, _ = probe(data, tmp_path)
        assert vpts[-1] - vpts[0] > 2.5
        assert sum(1 for u, _ in fake.calls if v in u) >= 2
        bc = app["broadcaster"]
        assert bc.ffmpeg_restarts >= 1 and bc.items_played >= 1
        item = app["db"].item_by_video(v)
        assert item["status"] == "ok" and item["fail_count"] == 0
    finally:
        await c.close()


async def test_network_outage_shows_slate_then_recovers(tmp_path, fake, clips):
    c = await start(tmp_path, fake, {"schedule": {"interstitial_every": 0, "repeat_minutes": 0, "artist_gap": 0}})
    app = c.app
    try:
        for n, name in enumerate(("a", "b", "c")):
            v = fake.add(n, duration=4, url=str(clips[name]))
            app["lib"].add_record({"video_id": v, "artist": f"A{n}", "title": "T", "duration": 4, "status": "ok"})
        fake.fail_all = "ERROR: Unable to download webpage: <urlopen error [Errno -3] Temporary failure in name resolution>"
        asyncio.get_running_loop().call_later(3, lambda: setattr(fake, "fail_all", None))
        data = await read_stream(c, 20)
        assert_ts(data)                              # players stayed connected throughout
        bc = app["broadcaster"]
        assert bc.failures >= 3                      # the outage was noticed...
        assert bc.items_played >= 1                  # ...and the channel came back by itself
        assert any("slate" in str(e) or e["kind"] == "error" for e in bc.events)
        # an outage must not poison the library
        assert app["db"].one("SELECT COUNT(*) c FROM items WHERE status!='ok' OR fail_count>0")["c"] == 0
        streams, vpts, _ = probe(data, tmp_path)
        assert streams["video"]["codec_name"] == "h264" and vpts[-1] - vpts[0] > 8
    finally:
        await c.close()


async def test_item_benched_after_repeated_failures(tmp_path, fake, clips):
    c = await start(tmp_path, fake, {"schedule": {"interstitial_every": 0, "repeat_minutes": 0, "artist_gap": 0},
                                     "checks": {"fail_threshold": 2}})
    app = c.app
    try:
        bad = fake.add(1, duration=4, url=str(tmp_path / "always-broken.mp4"))
        app["lib"].add_record({"video_id": bad, "artist": "Bad", "title": "Bad", "duration": 4, "status": "ok"})
        app["sched"].ensure()
        add_local(app, clips["a"], "Good")
        data = await read_stream(c, 16)
        assert_ts(data)
        item = app["db"].item_by_video(bad)
        assert item["status"] == "error" and "benched" in item["status_detail"]
        assert app["broadcaster"].items_played >= 2 # the good clip keeps the channel alive
    finally:
        await c.close()


async def test_empty_library_serves_holding_slate(tmp_path, fake):
    c = await start(tmp_path, fake)
    try:
        data = await read_stream(c, 5)
        assert_ts(data)
        streams, vpts, _ = probe(data, tmp_path)
        assert streams["video"]["codec_name"] == "h264" and len(vpts) > 50
        assert c.app["broadcaster"].failures == 0
    finally:
        await c.close()


async def test_multiple_clients_share_one_encoder(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    app = c.app
    try:
        add_local(app, clips["long"], "Long")
        t1 = asyncio.create_task(read_stream(c, 8))
        await asyncio.sleep(3)
        bc = app["broadcaster"]
        pid = bc.proc.pid
        t2 = asyncio.create_task(read_stream(c, 5))          # joins mid-stream
        t3 = asyncio.create_task(read_stream(c, 5, "/stream"))
        await asyncio.sleep(2)
        assert len(bc.clients) == 3 and bc.proc.pid == pid   # same ffmpeg serves everyone
        st = await (await c.get("/api/status")).json()
        assert st["stream"]["clients"] == 3 and st["stream"]["state"] == "playing" and st["stream"]["bitrate_kbps"] > 0
        d1, d2, d3 = await asyncio.gather(t1, t2, t3)
        for i, d in enumerate((d1, d2, d3)):
            assert_ts(d)
            streams, vpts, _ = probe(d, tmp_path, f"c{i}.ts")
            assert streams["video"]["codec_name"] == "h264" and "audio" in streams
        _, late_pts, _ = probe(d2, tmp_path, "late.ts")
        assert late_pts[0] > 2.0                             # late joiner got live position, not a restart
        app["settings"].update({"stream": {"max_clients": 1}})
        ta = asyncio.create_task(read_stream(c, 2))
        await asyncio.sleep(0.5)
        assert (await c.get("/stream.ts")).status == 503     # over the limit: refused politely
        await ta
    finally:
        await c.close()


async def test_joining_mid_programme_and_reconnect(tmp_path, fake, clips):
    c = await start(tmp_path, fake, {"stream": {"idle_timeout": 0}})
    app = c.app
    try:
        add_local(app, clips["long"], "Long")
        app["sched"].ensure()
        app["db"].x("UPDATE timeline SET start = start - 15")    # we are 15s into a 40s video
        data = await read_stream(c, 4)
        assert_ts(data)
        bc = app["broadcaster"]
        ev = [e for e in bc.events if e["kind"] == "session"]
        assert ev
        np = app["sched"].now_playing()
        assert 17 < np["position"] < 24                          # timeline not reset by tuning in
        for _ in range(80):                                      # encoder winds down once the viewer has gone
            if bc.state == "idle":
                break
            await asyncio.sleep(0.1)
        assert bc.state == "idle"
        again = await read_stream(c, 3)                          # Dispatcharr reconnecting
        assert_ts(again)
        np2 = app["sched"].now_playing()
        assert np2["id"] == np["id"] and np2["position"] > np["position"] + 3
    finally:
        await c.close()


async def test_seek_offset_passed_to_ffmpeg(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    try:
        bc = c.app["broadcaster"]
        from app.youtube import StreamInput
        cmd = bc.build_cmd([StreamInput(url="https://x.invalid/v.m3u8", headers={"User-Agent": "UA", "Accept": "*/*"}, has_audio=False),
                            StreamInput(url="https://x.invalid/a.m3u8", has_video=False)], seek=83.25, duration=120.5, ts_offset=4321.5)
        s = " ".join(cmd)
        assert s.count("-ss 83.250") == 2 and "-t 120.500" in s and "-output_ts_offset 4321.500" in s
        assert "-user_agent UA" in s and "-map 1:a:0?" in s and "[0:v:0]scale=320:180" in s
        assert "-f mpegts pipe:1" in s and "-c:v libx264" in s and "overlay=W-w-28:22" in s
        assert cmd.index("-re") < cmd.index("-i")                # real-time pacing on the inputs
    finally:
        await c.close()


async def test_copy_mode_remuxes_without_reencoding(tmp_path, fake, clips):
    c = await start(tmp_path, fake, {"stream": {"mode": "copy", "width": 854, "height": 480}})
    app = c.app
    try:
        add_local(app, clips["long"], "Long")
        cmd = app["broadcaster"].build_cmd([__import__("app.youtube").youtube.StreamInput(url=str(clips["long"]))], 0, 10, 0)
        assert "-c copy" in " ".join(cmd) and "libx264" not in cmd and "-filter_complex" not in cmd
        data = await read_stream(c, 5)
        assert_ts(data)
        streams, vpts, _ = probe(data, tmp_path)
        # source resolution preserved = the video was not re-encoded
        assert (streams["video"]["width"], streams["video"]["height"]) == (320, 180) and len(vpts) > 60
    finally:
        await c.close()


async def test_logo_is_burned_into_top_right_corner(tmp_path, fake):
    pytest.importorskip("PIL")
    from PIL import Image
    from app.youtube import StreamInput
    black = tmp_path / "black.mp4"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=black:s=640x360:r=25:d=1",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest", "-c:v", "libx264", "-c:a", "aac", str(black)], check=True)
    c = await start(tmp_path, fake, {"stream": {"width": 640, "height": 360, "logo_width_pct": 20, "logo_margin_x": 30,
                                                "logo_margin_y": 20, "logo_opacity": 1.0}})
    try:
        bc = c.app["broadcaster"]

        def frame(name):
            cmd = bc.build_cmd([StreamInput(url=str(black))], 0, 1, 0)
            cmd = [x for x in cmd if x != "-re"]
            cmd[-1] = str(tmp_path / f"{name}.ts")
            subprocess.run(cmd + ["-y"], check=True, capture_output=True)
            png = tmp_path / f"{name}.png"
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(tmp_path / f"{name}.ts"),
                            "-frames:v", "1", str(png)], check=True)
            return Image.open(png).convert("L")

        def bright(img, box):
            px = img.crop(box).tobytes()
            return sum(p > 128 for p in px)

        img = frame("logo")
        lw = 128                                             # 20% of 640
        right = (640 - 30 - lw, 20, 640 - 30, 20 + 40)
        assert bright(img, right) > 150                      # white logo pixels where configured
        assert bright(img, (0, 0, 320, 360)) == 0            # nothing on the left half
        assert bright(img, (320, 180, 640, 360)) == 0        # nothing in the bottom right
        assert bright(img, (640 - 28, 0, 640, 360)) == 0     # the margin is respected
        c.app["settings"].update({"stream": {"logo_margin_x": 200}})
        moved = frame("moved")
        assert bright(moved, right) < bright(img, right) and bright(moved, (640 - 200 - lw, 20, 640 - 200, 60)) > 150
        c.app["settings"].update({"stream": {"logo_enabled": False}})
        assert bright(frame("nologo"), (0, 0, 640, 360)) == 0
    finally:
        await c.close()


async def test_restart_resumes_schedule_and_stream(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    for name in ("a", "b", "c", "long"):
        add_local(c.app, clips[name], f"Clip {name}")
    add_local(c.app, clips["ident"], "Ident", "ident")
    c.app["sched"].ensure()
    c.app["db"].x("UPDATE timeline SET start = start - 1")
    before = await (await c.get("/api/schedule")).json()
    await read_stream(c, 3)
    played = c.app["db"].one("SELECT SUM(play_count) s FROM items")["s"] or 0
    await c.close()                                          # graceful shutdown: ffmpeg stopped, DB closed
    assert not subprocess.run(["pgrep", "-f", str(clips["a"].parent)], capture_output=True).stdout

    c2 = await start(tmp_path, fake)                         # same data directory
    try:
        # history needs the first item to be over; under load the restart can beat it
        await asyncio.sleep(max(0.0, before["now_playing"]["end"] + 1.2 - time.time()))
        after = await (await c2.get("/api/schedule")).json()
        assert after["now_playing"] is not None
        assert (await (await c2.get("/api/items")).json())["total"] == 5
        ids_before = [u["id"] for u in before["upcoming"]]
        ids_after = [after["now_playing"]["id"]] + [u["id"] for u in after["upcoming"]]
        assert set(ids_before) & set(ids_after)              # the planned schedule survived
        assert len(after["history"]) >= 1                    # and so did the history
        assert (c2.app["db"].one("SELECT SUM(play_count) s FROM items")["s"] or 0) >= played
        assert c2.app["settings"]["stream"]["width"] == 320  # settings persisted
        assert_ts(await read_stream(c2, 4))
    finally:
        await c2.close()


@pytest.mark.slow
async def test_soak_long_running_with_random_failures(tmp_path, fake, clips):
    """Several minutes of continuous play over ~240 items with random source
    failures and YouTube outages. Run with: pytest -m slow"""
    rnd = random.Random(7)
    c = await start(tmp_path, fake)
    app = c.app
    try:
        names = ["a", "b", "c"]
        for n in range(240):
            broken = rnd.random() < 0.08
            url = str(tmp_path / "gone.mp4") if broken else str(clips[names[n % 3]])
            v = fake.add(n, duration=4, url=url)
            app["lib"].add_record({"video_id": v, "artist": f"Artist {n % 60}", "title": f"Song {n}", "duration": 4,
                                   "status": "ok", "genre": "punk", "year": 2004})
        for n in range(6):
            add_local(app, clips["ident"], f"Ident {n}", "ident") if n == 0 else app["lib"].add_record(
                {"video_id": fake.add(1000 + n, duration=2, url=str(clips["ident"])), "artist": "K", "title": f"Ident {n}",
                 "duration": 2, "category": "ident", "status": "ok"})

        async def chaos():
            while True:
                await asyncio.sleep(rnd.uniform(20, 40))
                fake.fail_all = "ERROR: Unable to download webpage: timed out"
                await asyncio.sleep(rnd.uniform(2, 5))
                fake.fail_all = None

        task = asyncio.create_task(chaos())
        seconds = 180
        data = await read_stream(c, seconds)
        task.cancel()
        assert_ts(data)
        _, vpts, _ = probe(data, tmp_path)
        assert vpts[-1] - vpts[0] > seconds * 0.85           # effectively no dead air
        assert max(b - a for a, b in zip(vpts, vpts[1:])) < 1.0
        bc = app["broadcaster"]
        assert bc.items_played > 25 and bc.state == "playing" or bc.state == "slate"
        aired = [h for h in app["sched"].history(500) if h["state"] == "aired" and h["category"] == "music_video"]
        assert len({h["item_id"] for h in aired}) == len(aired)   # no repeats
    finally:
        await c.close()


async def test_end_caption_is_independent_of_the_start_caption(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    try:
        bc, st = c.app["broadcaster"], c.app["settings"]
        item = {"category": "music_video", "artist": "Band", "title": "Song"}
        assert bc._caption_end(item, 0, 200) is None                           # off by default
        assert [w[2:] for w in bc._captions(item, 0, 200)] == [(5.0, 13.0)]    # unchanged: start caption only
        st.update({"stream": {"caption_end_enabled": True, "caption_end_before": 20, "caption_end_seconds": 8}})
        assert bc._caption_end(item, 0, 200) == ("Band", "Song", 180.0, 188.0)  # 20 s before the end, 8 s long
        assert [w[2:] for w in bc._captions(item, 0, 200)] == [(5.0, 13.0), (180.0, 188.0)]
        assert bc._caption_end(item, 150, 200)[2:] == (30.0, 38.0)             # times are relative to this ffmpeg run
        assert bc._caption_end(item, 187, 200) is None                         # joined after it: no replay
        assert bc._caption_end({**item, "category": "ident"}, 0, 200) is None
        st.update({"stream": {"caption_end_before": 4, "caption_end_seconds": 30}})
        assert bc._caption_end(item, 0, 200)[2:] == (196.0, 199.0)             # never past the last second
        st.update({"stream": {"caption_enabled": False, "caption_end_before": 20, "caption_end_seconds": 8}})
        assert [w[2:] for w in bc._captions(item, 0, 200)] == [(180.0, 188.0)]  # the end one works on its own
        st.update({"stream": {"caption_enabled": True}})
        assert bc._caption_end(item, 0, 24) is None                            # would sit on the start caption
        assert [w[2:] for w in bc._captions(item, 0, 24)] == [(5.0, 13.0)]
        from app.youtube import StreamInput
        both = [("Band", "Song", 0.5, 2.0), ("Band", "Song", 3.0, 4.5)]
        cmd = bc.build_cmd([StreamInput(url=str(clips["long"]))], 0, 5, 0, caption=both)
        if bc._caption_font():
            fc = cmd[cmd.index("-filter_complex") + 1]
            assert fc.count("drawtext=") == 4 and fc.count("between(t,3.00,4.50)") == 2
            cmd[cmd.index("pipe:1")] = str(tmp_path / "cap2.ts")
            p = subprocess.run([x for x in cmd if x != "-re"], capture_output=True, text=True)
            assert p.returncode == 0, p.stderr
    finally:
        await c.close()


async def test_caption_shown_at_start_of_music_videos_only(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    try:
        bc = c.app["broadcaster"]
        item = {"category": "music_video", "artist": "Fake: Band's", "title": "100% [Song], yes"}
        assert bc._caption(item, 0, 200) == ("Fake: Band's", "100% [Song], yes", 5.0, 13.0)
        assert bc._caption(item, 9, 200)[2:] == (0.0, 4.0)        # joined during the caption: rest of it
        assert bc._caption(item, 12, 200) is None                 # joined after it: no replay
        assert bc._caption({**item, "category": "ident"}, 0, 200) is None
        assert bc._caption(item, 0, 6) is None                    # too short to fit one
        from app.youtube import StreamInput
        cmd = bc.build_cmd([StreamInput(url=str(clips["long"]))], 0, 4, 0, caption=("Fake: Band's", "100% [Song], yes", 0.5, 3.0))
        if bc._caption_font():
            fc = cmd[cmd.index("-filter_complex") + 1]
            assert fc.count("drawtext=") == 2 and "Fake" not in fc     # text travels by file, not in the filter
            assert (c.app["cfg"].data_dir / "caption0.txt").read_text() == "FAKE: BAND'S"
            cmd[cmd.index("pipe:1")] = str(tmp_path / "cap.ts")
            p = subprocess.run([x for x in cmd if x != "-re"], capture_output=True, text=True)
            assert p.returncode == 0, p.stderr
        c.app["settings"].update({"stream": {"caption_enabled": False}})
        assert bc._caption(item, 0, 200) is None
    finally:
        await c.close()


async def test_skip_while_item_is_still_starting_drops_that_item(tmp_path, fake, clips):
    """Skip pressed before the first picture (source still being looked up) must
    change what is streamed, not just the schedule."""
    c = await start(tmp_path, fake)
    app = c.app
    try:
        for name in ("a", "b", "c", "long"):
            add_local(app, clips[name], f"Clip {name}")
        bc, sched = app["broadcaster"], app["sched"]
        real_inputs, calls = bc._inputs, []

        async def slow_inputs(item, force):
            calls.append(item["title"])
            if len(calls) == 1:
                await asyncio.sleep(1.0)
            return await real_inputs(item, force)
        bc._inputs = slow_inputs
        reader = asyncio.create_task(read_stream(c, 4))
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.02)
        assert calls and bc.state != "playing"
        first = bc.current["entry_id"]
        bc.skip()
        assert_ts(await reader)
        row = app["db"].one("SELECT state FROM timeline WHERE id=?", (first,))
        assert row["state"] == "skipped"
        assert len(calls) >= 2 and bc.current["entry_id"] != first       # the stream moved on to the next item
        assert sched.now_playing()["id"] == bc.current["entry_id"]        # and agrees with the schedule
        assert bc.failures == 0
    finally:
        await c.close()


# ------------------------------------------------------------------ radio (audio-only feed)
def stream_kinds(path):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name",
                                   "-of", "json", str(path)])
    return [(s["codec_type"], s["codec_name"]) for s in json.loads(out)["streams"]]


def test_extractor_lifts_the_aac_out_of_a_transport_stream_without_touching_it(tmp_path):
    from app.radio import AdtsExtractor
    ts = tmp_path / "in.ts"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "3", "-c:v", "libx264",
                    "-c:a", "aac", "-f", "mpegts", str(ts)], check=True)
    ref = tmp_path / "ref.aac"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(ts), "-vn", "-c:a", "copy", "-f", "adts", str(ref)], check=True)
    data, ex = ts.read_bytes(), AdtsExtractor()
    got = b"".join(ex.feed(data[i:i + 188 * 50]) for i in range(0, len(data), 188 * 50))
    assert ex.audio_pid is not None and got[:2] in (b"\xff\xf1", b"\xff\xf9")
    want = ref.read_bytes()
    assert got == want[:len(got)] and len(got) > 0.9 * len(want)             # the same bytes ffmpeg would copy, bar the last PES
    # a listener joining part-way gets whole frames from the next PES on
    late = AdtsExtractor()
    late.feed(data[:188 * 2])                                              # the PAT and PMT, which a live stream repeats
    mid = b"".join(late.feed(data[i:i + 188]) for i in range(188 * (len(data) // 188 // 2), len(data), 188))
    assert mid[:2] in (b"\xff\xf1", b"\xff\xf9") and mid in want


def test_icy_metadata_is_interleaved_every_interval():
    from app.radio import ICY_INTERVAL, IcyMuxer
    m = IcyMuxer()
    out = m.feed(b"a" * (ICY_INTERVAL * 2 + 10), "Band - Song")
    n = out[ICY_INTERVAL] * 16
    assert out[ICY_INTERVAL + 1:ICY_INTERVAL + 1 + n].rstrip(b"\0") == b"StreamTitle='Band - Song';"
    assert out[ICY_INTERVAL + 1 + n + ICY_INTERVAL] == 0                      # unchanged title: just a zero byte
    assert len(out) == ICY_INTERVAL * 2 + 10 + 1 + n + 1


async def test_radio_feed_is_the_channels_audio_with_no_video(tmp_path, fake, clips):
    c = await start(tmp_path, fake)
    try:
        add_local(c.app, clips["long"], "Radio Song", artist="Radio Band", duration=40)
        tv = await c.get("/stream.ts")                               # a viewer is already watching
        radio = await c.get("/radio.aac", headers={"Icy-MetaData": "1"})
        assert radio.status == 200 and radio.headers["Content-Type"] == "audio/aac"
        assert radio.headers["icy-metaint"] and radio.headers["icy-name"]
        assert (await c.head("/radio/scuzz.aac")).status == 200 and (await c.get("/radio/nope.aac")).status == 404
        got, end = bytearray(), time.time() + 8
        while time.time() < end and len(got) < 60000:
            got += await asyncio.wait_for(radio.content.readany(), 8)
        assert c.app["channels"]["kerrang"].broadcaster.status()["radio_listeners"] == 1
        radio.close(); tv.close()
        assert got[:2] in (b"\xff\xf1", b"\xff\xf9")
        raw, metaint = bytearray(), int(radio.headers["icy-metaint"])
        i = 0
        while i + metaint < len(got):                                  # strip the ICY blocks, as a player would
            raw += got[i:i + metaint]
            i += metaint
            i += 1 + got[i] * 16
        f = tmp_path / "radio.aac"
        f.write_bytes(bytes(raw))
        assert stream_kinds(f) == [("audio", "aac")]
    finally:
        await c.close()

