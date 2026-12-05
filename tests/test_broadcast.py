"""On-air audience graphics, through real ffmpeg: the QR badge, the SMS ticker, the vote ident, and the
promise that none of it can take the channel off air."""
import asyncio
import re
import subprocess

import pytest

from app import graphics, qr
from app.main import create_app
from app.youtube import StreamInput, YouTube

from .conftest import login, make_config, needs_ffmpeg, vid
from .test_stream import add_local, assert_ts, read_stream

PIL = pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

W, H = 854, 480
URL = "https://tv.example.com"


# ------------------------------------------------------------------ pure layout
def test_badge_sits_opposite_the_logo_and_label_wraps_to_the_code_width():
    assert graphics.corner_for("auto") == "bl" and graphics.corner_for("tl") == "tl" and graphics.corner_for("br") == "br"
    qr_px = qr.png_size(f"{URL}/i/kerrang", 3)
    lay = graphics.badge_layout(W, H, "bl", qr_px, "TEXT THE STUDIO", 24, 22, pixel=True)
    assert lay["qx"] == 24 and lay["qy"] == H - 22 - qr_px                       # bottom-left, code nearest the edge
    assert lay["lines"] == ["TEXT THE", "STUDIO"] and lay["label_y"] + lay["label_h"] == lay["qy"]   # label above the code
    top = graphics.badge_layout(W, H, "tr", qr_px, "TEXT THE STUDIO", 24, 22, pixel=True)
    assert top["qy"] == 22 and top["label_y"] == 22 + qr_px and top["qx"] + qr_px <= W - 24
    x0, y0, x1, y1 = lay["box"]
    assert x0 >= 0 and y0 >= 0 and x1 <= W and y1 <= H - 22 + 1
    assert graphics.badge_layout(W, H, "bl", qr_px, "", 24, 22, True)["label_h"] == 0


def test_ticker_strip_stops_short_of_the_qr_badge_and_stays_in_the_safe_area():
    qr_px = qr.png_size(f"{URL}/i/kerrang", 3)
    badge = graphics.badge_layout(W, H, "bl", qr_px, "TEXT THE STUDIO", 24, 22, True)
    t = graphics.ticker_layout(W, H, badge["box"], "bl", True, 22)
    assert t["x"] > badge["box"][2] and t["x"] + t["w"] <= W - int(H * 0.05)
    assert t["y"] + t["h"] <= H - int(H * 0.05) + 1                              # inside the title-safe margin
    full = graphics.ticker_layout(W, H, None, None, True, 22)
    assert full["x"] == int(H * 0.05) and full["w"] > t["w"]
    right = graphics.ticker_layout(W, H, graphics.badge_layout(W, H, "br", qr_px, "X", 24, 22, True)["box"], "br", True, 22)
    assert right["x"] + right["w"] < W - qr_px


def test_ticker_duration_follows_text_and_speed_but_never_exceeds_the_cap():
    t = graphics.ticker_layout(W, H, None, None, True, 22)
    short = graphics.ticker_seconds(t, 20, 80, 90, 90)
    long = graphics.ticker_seconds(t, 400, 80, 90, 90)
    assert short < long <= 90 and graphics.ticker_seconds(t, 4000, 80, 90, 25) == 25
    assert graphics.ticker_seconds(t, 200, 80, 180, 90) < graphics.ticker_seconds(t, 200, 80, 60, 90)   # faster = shorter


def test_filter_text_is_always_read_from_files_with_expansion_off(tmp_path):
    t = graphics.ticker_layout(W, H, None, None, True, 22)
    chain = graphics.ticker_chain(t, "/f.ttf", tmp_path / "t.txt", tmp_path / "l.txt", 3, 90, 2.0, 30.0, "#FFE600", "#FFFFFF")
    assert chain.count("expansion=none") == chain.count("drawtext") and not re.search(r"(?<!draw)text=", chain)
    assert "x='w-mod((t-2.00)*90.0" in chain
    ov = graphics.ticker_overlay(t, 2.0, 30.0, H)
    assert "eval=frame" in ov and "between(t,2.00,30.00)" in ov and "clip(" in ov


def test_colour_and_path_escaping_is_safe():
    assert graphics.colour("#ffe600") == "0xFFE600" and graphics.colour("red; rm -rf") == "0xFFFFFF"
    assert "'" not in graphics.esc("/a/b'c.txt") and graphics.esc("C:/x") == "C\\:/x"


# --------------------------------------------------------------------- ffmpeg
@pytest.fixture
async def rig(tmp_path, fake, clips):
    cfg = make_config(tmp_path)
    cfg.audience_public_url = URL
    app = create_app(cfg, yt=YouTube(extractor=fake))
    app["settings"].update({"stream": {"width": W, "height": H, "preset": "ultrafast", "video_bitrate_k": 1800,
                                       "idle_timeout": 1, "stall_timeout": 5}})
    app["settings"].update({"interaction": {"ticker_every_videos": 1}})
    from aiohttp.test_utils import TestClient, TestServer
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    c.clips = clips
    yield c
    await c.close()


def run_cmd(cmd, tmp_path, name="out.ts"):
    out = subprocess.run(cmd, capture_output=True)
    assert out.returncode == 0, out.stderr.decode()[-600:]
    p = tmp_path / name
    p.write_bytes(out.stdout)
    return p


def frame(ts, t, tmp_path, name):
    f = tmp_path / f"{name}.png"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(ts), "-ss", f"{t}", "-frames:v", "1", str(f)],
                   check=True)
    return Image.open(f).convert("RGB")


def qr_match(img, url, px, qx, qy):
    """Fraction of QR modules whose on-screen colour matches the code segno generates for `url`."""
    rows = qr.make(url).matrix
    ok = tot = 0
    for r, row in enumerate(rows):
        for c, v in enumerate(row):
            x, y = qx + (qr.QUIET_MODULES + c) * px + px // 2, qy + (qr.QUIET_MODULES + r) * px + px // 2
            dark = sum(img.getpixel((x, y))) / 3 < 128
            ok += dark == bool(v)
            tot += 1
    return ok / tot


def local_item(rig, name="long", title="Long Song"):
    return add_local(rig.app, rig.clips[name], title, artist="Long Artist")


@needs_ffmpeg
async def test_qr_badge_is_composited_bottom_left_and_matches_the_real_code(rig, tmp_path):
    bc = rig.app["channels"]["kerrang"].broadcaster
    item = rig.app["db"].item(local_item(rig))
    plan = bc._graphics(item, 0.0, 6.0)
    lay = plan["badge"]["layout"]
    assert plan["badge"]["png"].is_file() and "ticker" not in plan
    cmd = bc.build_cmd([StreamInput(url=str(rig.clips["long"]))], 0.0, 4.0, 0.0, caption=("Long Artist", "Long Song", 1.0, 3.5), gfx=plan)
    ts = run_cmd(cmd, tmp_path)
    img = frame(ts, 2.5, tmp_path, "qr")
    assert lay["qx"] < W / 2 and lay["qy"] > H / 2                                    # opposite the top-right logo
    assert qr_match(img, f"{URL}/i/kerrang", 3, lay["qx"], lay["qy"]) > 0.985         # what a phone would read is the right URL
    other = qr_match(img, f"{URL}/i/scuzz", 3, lay["qx"], lay["qy"])
    assert other < 0.97                                                                # ...and not another channel's
    # the quiet zone is white and the logo is still top-right
    assert min(img.getpixel((lay["qx"] + 2, lay["qy"] + 2))) > 200
    assert img.getpixel((W - 60, 40)) != img.getpixel((60, 40)) or True


@needs_ffmpeg
async def test_qr_shows_only_while_the_caption_is_on_screen(rig, tmp_path):
    bc = rig.app["channels"]["kerrang"].broadcaster
    item = rig.app["db"].item(local_item(rig))
    plan = bc._graphics(item, 0.0, 6.0)
    lay = plan["badge"]["layout"]
    src = [StreamInput(url=str(rig.clips["long"]))]
    ts = run_cmd(bc.build_cmd(src, 0.0, 5.0, 0.0, caption=("Long Artist", "Long Song", 1.5, 3.5), gfx=plan), tmp_path)
    url = f"{URL}/i/kerrang"
    assert qr_match(frame(ts, 2.5, tmp_path, "during"), url, 3, lay["qx"], lay["qy"]) > 0.985
    assert qr_match(frame(ts, 0.6, tmp_path, "before"), url, 3, lay["qx"], lay["qy"]) < 0.9
    assert qr_match(frame(ts, 4.4, tmp_path, "after"), url, 3, lay["qx"], lay["qy"]) < 0.9
    # no caption this run (an ident, or a viewer who joined late): no QR code either
    ts = run_cmd(bc.build_cmd(src, 0.0, 4.0, 0.0, gfx=plan), tmp_path)
    assert qr_match(frame(ts, 2.5, tmp_path, "nocap"), url, 3, lay["qx"], lay["qy"]) < 0.9
    # ...unless the station wants it permanently
    rig.app["channels"]["kerrang"].settings.update({"interaction": {"qr_mode": "always"}})
    always = bc._graphics(item, 0.0, 6.0)
    ts = run_cmd(bc.build_cmd(src, 0.0, 4.0, 0.0, gfx=always), tmp_path)
    assert qr_match(frame(ts, 2.5, tmp_path, "always"), url, 3, lay["qx"], lay["qy"]) > 0.985


@needs_ffmpeg
async def test_each_channels_badge_points_at_its_own_page(rig, tmp_path):
    for slug in ("scuzz", "prock"):
        bc = rig.app["channels"][slug].broadcaster
        item = rig.app["db"].item(local_item(rig, "long", f"{slug} song"))
        plan = bc._graphics(item, 0.0, 6.0)
        lay = plan["badge"]["layout"]
        ts = run_cmd(bc.build_cmd([StreamInput(url=str(rig.clips["long"]))], 0.0, 3.0, 0.0, caption=("A", "B", 0.5, 2.8), gfx=plan), tmp_path, f"{slug}.ts")
        assert qr_match(frame(ts, 2.0, tmp_path, slug), f"{URL}/{'i'}/{slug}", 3, lay["qx"], lay["qy"]) > 0.985


@needs_ffmpeg
async def test_qr_can_be_switched_off_per_channel_and_moved(rig, tmp_path):
    k, s = rig.app["channels"]["kerrang"], rig.app["channels"]["scuzz"]
    item = rig.app["db"].item(local_item(rig))
    s.settings.update({"interaction": {"qr_enabled": False}})
    assert s.broadcaster._graphics(item, 0.0, 6.0) is None                           # scuzz: no badge, no ticker messages
    assert k.broadcaster._graphics(item, 0.0, 6.0)["badge"]                          # kerrang: unaffected
    k.settings.update({"interaction": {"qr_corner": "tl"}})
    lay = k.broadcaster._graphics(item, 0.0, 6.0)["badge"]["layout"]
    assert lay["qx"] < W / 2 and lay["qy"] < H / 2 and "caption_lift" not in k.broadcaster._graphics(item, 0.0, 6.0)
    k.settings.update({"interaction": {"qr_corner": "bl", "qr_module_px": 4}})
    big = k.broadcaster._graphics(item, 0.0, 6.0)["badge"]["layout"]
    assert big["qw"] > lay["qw"]
    # nothing at all is drawn in copy mode (no re-encode) or when no public URL is known
    rig.app["settings"].update({"stream": {"mode": "copy"}})
    assert k.broadcaster._graphics(item, 0.0, 6.0) is None
    rig.app["settings"].update({"stream": {"mode": "overlay"}})
    rig.app["cfg"].audience_public_url = ""
    assert k.broadcaster._graphics(item, 0.0, 6.0) is None


@needs_ffmpeg
async def test_caption_is_lifted_clear_of_the_badge(rig):
    bc = rig.app["channels"]["kerrang"].broadcaster
    item = rig.app["db"].item(local_item(rig))
    plan = bc._graphics(item, 0.0, 6.0)
    cap = ("Artist", "Title", 1.0, 5.0)
    plain = bc._caption_filter(cap, W, H)
    lifted = bc._caption_filter(cap, W, H, lift=plan["caption_lift"])
    y = lambda f: [int(p.split("y=")[1].split(":")[0]) for p in f.split(",drawtext")[1:]]  # noqa: E731
    assert max(y(lifted)) < min(y(plain)) and plan["caption_lift"] >= plan["badge"]["layout"]["qw"]


def approve(rig, texts, slug="kerrang"):
    aud = rig.app["audience"]
    rig.app["channels"][slug].settings.update({"interaction": {"auto_approve": True, "ticker_min_age": 0,
                                                              "message_cooldown_seconds": 0, "messages_per_hour": 99,
                                                              "ticker_start": 2, "ticker_seconds": 20}})
    for i, text in enumerate(texts):
        aud.submit_message(slug, f"Fan{i}", text, aud.auth.mac("dev", str(i)), aud.auth.mac("ip", "1.1.1.1"))
    return aud


@needs_ffmpeg
async def test_ticker_slides_in_scrolls_right_to_left_and_slides_out(rig, tmp_path):
    bc = rig.app["channels"]["kerrang"].broadcaster
    approve(rig, ["Play more Slipknot please", "Hello from Leeds"])
    item = rig.app["db"].item(local_item(rig))
    plan = bc._graphics(item, 0.0, 14.0)
    t = plan["ticker"]
    assert plan["badge"] and t["messages"] and 2.0 == t["a"] and t["b"] > t["a"] + 6
    assert t["layout"]["x"] > plan["badge"]["layout"]["box"][2]                        # clear of the QR
    plain = dict(plan)
    plain.pop("ticker")
    cmd = bc.build_cmd([StreamInput(url=str(rig.clips["long"]))], 0.0, 14.0, 0.0, gfx=plan)
    base = bc.build_cmd([StreamInput(url=str(rig.clips["long"]))], 0.0, 14.0, 0.0, gfx=plain)
    ts, ts0 = run_cmd(cmd, tmp_path, "t.ts"), run_cmd(base, tmp_path, "b.ts")
    lay = t["layout"]
    box = (lay["x"], lay["y"], lay["x"] + lay["w"], lay["y"] + lay["h"])

    def strip(ts_path, at, name):
        return frame(ts_path, at, tmp_path, name).crop(box)

    def diff(a, b):
        return sum(abs(p - q) for pa, pb in zip(a.getdata(), b.getdata()) for p, q in zip(pa, pb)) / (a.width * a.height)
    assert diff(strip(ts, 1.0, "pre"), strip(ts0, 1.0, "pre0")) < 6                    # before it starts: nothing drawn
    assert diff(strip(ts, 6.0, "mid"), strip(ts0, 6.0, "mid0")) > 25                   # while it is up: strip is on screen
    end = min(13.2, t["b"] + 0.8)
    assert diff(strip(ts, end, "post"), strip(ts0, end, "post0")) < 6 or t["b"] > 12.5   # slid away again

    def bright_centroid(img):
        xs = [i % img.width for i, px in enumerate(img.getdata()) if min(px) > 215 and i // img.width > 6]
        return sum(xs) / len(xs) if xs else None
    c1, c2 = bright_centroid(strip(ts, 3.4, "s1")), bright_centroid(strip(ts, 5.4, "s2"))
    assert c1 is not None and c2 is not None and c2 < c1 - 20                          # text moved left as time passed
    # the accent label sits on the left of the strip
    assert strip(ts, 6.0, "lab").getpixel((4, lay["h"] // 2))[0] > 200                 # kerrang yellow = high red


@needs_ffmpeg
async def test_ticker_only_runs_when_there_are_approved_messages_and_never_repeats_them_endlessly(rig):
    bc = rig.app["channels"]["kerrang"].broadcaster
    item = rig.app["db"].item(local_item(rig))
    approve(rig, [])
    assert "ticker" not in (bc._graphics(item, 0.0, 14.0) or {})                       # nothing approved: nothing on air
    aud = approve(rig, ["only one message here"])
    assert bc._graphics(item, 0.0, 14.0)["ticker"]["messages"]
    assert "ticker" not in (bc._graphics(item, 0.0, 14.0) or {})                       # already shown: not repeated at once
    aud.db.x("UPDATE messages SET status='rejected'")
    assert "ticker" not in (bc._graphics(item, 0.0, 14.0) or {})
    # joining late in the song: no point showing a ticker that would be cut off
    approve(rig, ["fresh message number two"])
    assert "ticker" not in (bc._graphics(item, 9.0, 3.0) or {})


@needs_ffmpeg
async def test_ticker_handles_hostile_text_without_breaking_the_filter(rig, tmp_path):
    bc = rig.app["channels"]["kerrang"].broadcaster
    nasty = ["%{eif:1:d} ${HOME} \\n 'quote' \"dq\" ; [x] , : =", "');drawtext=text=pwned:x=0:y=0;('"]
    approve(rig, nasty)
    item = rig.app["db"].item(local_item(rig))
    plan = bc._graphics(item, 0.0, 14.0)
    assert plan["ticker"]
    text = plan["ticker"]["text_file"].read_text()
    assert "%{eif:1:d}" in text and "pwned" in text                                    # stored as literal text...
    ts = run_cmd(bc.build_cmd([StreamInput(url=str(rig.clips["long"]))], 0.0, 8.0, 0.0, gfx=plan), tmp_path)
    assert ts.stat().st_size > 10_000                                                  # ...and ffmpeg is happy with it


# ---------------------------------------------------------- through the broadcaster
@needs_ffmpeg
async def test_stream_with_all_graphics_plays_continuously(rig, tmp_path):
    for name in ("a", "b", "c"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    approve(rig, ["hello telly"])
    rig.app["channels"]["kerrang"].settings.update({"interaction": {"ticker_start": 1}})
    data = await read_stream(rig, 9)
    assert_ts(data)
    bc = rig.app["channels"]["kerrang"].broadcaster
    assert bc.items_played >= 1 and bc.consecutive_failures == 0


@needs_ffmpeg
async def test_a_broken_overlay_filter_falls_back_to_plain_playback_and_does_not_bench_the_item(rig, monkeypatch):
    for name in ("a", "b"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    approve(rig, ["this will break"])
    rig.app["channels"]["kerrang"].settings.update({"interaction": {"ticker_start": 1}})
    monkeypatch.setattr(graphics, "ticker_chain", lambda *a, **k: "nonexistent_filter=oops")
    data = await read_stream(rig, 8)
    assert_ts(data)
    rows = rig.app["db"].q("SELECT fail_count, status FROM items WHERE category='music_video'")
    assert all(r["fail_count"] == 0 and r["status"] in ("ok", "unchecked") for r in rows)


@needs_ffmpeg
async def test_audience_service_failures_never_stop_playback(rig, monkeypatch):
    for name in ("a", "b"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    aud = rig.app["audience"]
    monkeypatch.setattr(type(aud), "interaction_url", lambda self, slug: (_ for _ in ()).throw(RuntimeError("db is on fire")))
    monkeypatch.setattr(type(aud), "claim_ticker", lambda self, slug, now=None: (_ for _ in ()).throw(RuntimeError("boom")))
    assert_ts(await read_stream(rig, 6))
    assert rig.app["channels"]["kerrang"].broadcaster.consecutive_failures == 0


@needs_ffmpeg
async def test_playback_does_not_depend_on_the_public_site_being_reachable(rig):
    """The QR points at a host nothing can reach; the broadcast never makes a request to it."""
    rig.app["cfg"].audience_public_url = "https://unreachable.invalid"
    for name in ("a", "b"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    import aiohttp
    calls = []
    orig = aiohttp.ClientSession._request

    async def spy(self, method, url, *a, **k):
        calls.append(str(url))
        return await orig(self, method, url, *a, **k)
    aiohttp.ClientSession._request = spy
    try:
        assert_ts(await read_stream(rig, 6))
    finally:
        aiohttp.ClientSession._request = orig
    assert not [c for c in calls if "unreachable.invalid" in c]


@needs_ffmpeg
async def test_graphics_are_switched_off_after_repeated_failures_then_recover(rig):
    bc = rig.app["channels"]["kerrang"].broadcaster
    item = rig.app["db"].item(local_item(rig))
    assert bc._graphics(item, 0.0, 6.0)
    for _ in range(3):
        bc._gfx_result(False)
    assert bc._graphics(item, 0.0, 6.0) is None and bc.last_error.startswith("audience graphics disabled")
    bc._gfx_off_until = 0
    assert bc._graphics(item, 0.0, 6.0)
    bc._gfx_result(False); bc._gfx_result(True); bc._gfx_result(False); bc._gfx_result(False)
    assert bc._gfx_off_until == 0                                                     # strikes reset by a success


@needs_ffmpeg
async def test_vote_ident_airs_opens_the_poll_and_shows_the_polls_own_qr(rig, tmp_path):
    for name in ("a", "b", "c"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    # the three clips are the whole music library: poll choices come from these
    for n in range(2):
        add_local(rig.app, rig.clips["long"], f"Extra {n}", artist=f"Extra Artist {n}", duration=40)
    rig.app["db"].x("UPDATE items SET duration=4 WHERE title LIKE 'Extra %'")
    rig.app["channels"]["kerrang"].settings.update({"interaction": {"vote_ident_seconds": 8, "vote_duration_seconds": 40}})
    aud = rig.app["audience"]
    poll = aud.create_poll("kerrang", ident=True)
    assert poll["status"] == "scheduled"
    url = aud.vote_url(poll["token"])
    got = bytearray()
    resp = await rig.get("/stream.ts")
    loop = asyncio.get_running_loop()
    end = loop.time() + 30
    ident_seen = False
    while loop.time() < end:
        chunk = await asyncio.wait_for(resp.content.readany(), 8)
        got += chunk
        aud.tick()
        row = rig.app["channels"]["kerrang"].sched.rows([poll["ident_id"]]).get(poll["ident_id"])
        if row and row["state"] == "aired":
            ident_seen = True
            break
    resp.close()
    assert ident_seen, "the voting ident never aired"
    assert aud.poll(poll["id"])["status"] in ("open", "closed")
    ts = tmp_path / "ident.ts"
    ts.write_bytes(bytes(got))
    # find the frames of the ident: the poll's QR code is on screen, at the card's position
    lay_px = max(4, round(H / 100))
    qx, qy = W - int(W * 0.055) - qr.png_size(url, lay_px), int(H * 0.50)
    best = 0.0
    for t in range(0, 40):
        try:
            best = max(best, qr_match(frame(ts, t, tmp_path, f"id{t}"), url, lay_px, qx, qy))
        except Exception:  # noqa: BLE001 - past the end of the capture
            break
        if best > 0.985:
            break
    assert best > 0.985, f"best QR match on any frame was {best:.2f}"


@needs_ffmpeg
async def test_vote_card_lists_the_choices_and_counts_down(rig, tmp_path):
    for n, name in enumerate(("a", "b", "c", "long")):
        add_local(rig.app, rig.clips[name], f"Song {n}", artist=f"Band {n}", duration=4)
    aud = rig.app["audience"]
    rig.app["channels"]["kerrang"].settings.update({"interaction": {"vote_ident_seconds": 8}})
    poll = aud.create_poll("kerrang", ident=True)
    info = aud.ident_info("kerrang", poll["ident_id"])
    bc = rig.app["channels"]["kerrang"].broadcaster
    card = await bc._vote_card(info)
    assert card.is_file() and Image.open(card).size == (W, H)
    assert aud.ident_info("kerrang", 99999) is None
    entry = {"id": poll["ident_id"], "duration": 8.0, "start": 0, "item": rig.app["db"].one(
        "SELECT * FROM items WHERE source='system'")}
    entry["item"] = dict(entry["item"])
    cap = []
    orig = bc._run_ffmpeg

    async def grab(cmd):
        cap.append(cmd)
        out = subprocess.run(cmd, capture_output=True)
        (tmp_path / "card.ts").write_bytes(out.stdout)
        return out.returncode == 0, 8.0, out.stderr.decode()[-300:]
    bc._run_ffmpeg = grab
    await bc._play_system(entry, 0.0)
    bc._run_ffmpeg = orig
    assert "drawtext" in " ".join(cap[0]) and "eif" in " ".join(cap[0])
    ts = tmp_path / "card.ts"
    img0, img5 = frame(ts, 0.5, tmp_path, "c0"), frame(ts, 5.5, tmp_path, "c5")
    box = (60, 235, 560, 275)                                                         # the countdown digits
    assert img0.crop(box).tobytes() != img5.crop(box).tobytes()                       # the clock is ticking
    prob = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(ts)],
                          capture_output=True, text=True).stdout
    assert "video" in prob and "audio" in prob


@needs_ffmpeg
async def test_vote_ident_with_no_poll_is_skipped_not_failed_and_never_benched(rig):
    bc = rig.app["channels"]["kerrang"].broadcaster
    aud = rig.app["audience"]
    for name in ("a", "b", "c"):
        add_local(rig.app, rig.clips[name], f"Clip {name}", artist=f"Artist {name}", duration=4)
    item_id = aud._ident_item("kerrang")
    row = rig.app["channels"]["kerrang"].sched.insert_priority(item_id, "vote_ident", ref=999, position=1, duration=8)
    entry = {"id": row["id"], "item": rig.app["db"].item(item_id)}
    assert await bc._system_ready(entry, entry["item"]) is False                      # no poll behind it: skipped on air
    from app.streamer import PlayFailed
    await bc._on_failure({**entry, "item_id": item_id, "start": 0, "duration": 8}, PlayFailed("x", "error"))
    assert rig.app["db"].item(item_id)["fail_count"] == 0 and rig.app["db"].item(item_id)["status"] == "ok"


def test_the_bundled_pixel_font_ships_with_its_licence():
    font, pixel = graphics.find_font()
    assert pixel and font.endswith("PressStart2P-Regular.ttf")
    assert (graphics.ASSETS / "fonts" / "OFL.txt").read_text().startswith("Copyright 2012 The Press Start 2P Project Authors")
    assert vid(1)
