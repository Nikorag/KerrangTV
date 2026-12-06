"""The playlist, guide and streams need ?apikey=; everything else is unchanged."""
import pytest
from aiohttp.test_utils import TestClient, TestServer

from app import iptv
from app.main import create_app
from app.youtube import YouTube

from .conftest import API_KEY, login, make_config, populate

RAW = {"X-Test-Raw": "1"}                  # send the request exactly as written (see conftest)
FEEDS = ("/playlist.m3u", "/radio.m3u", "/radio.aac", "/radio/scuzz.aac", "/epg.xml", "/stream.ts", "/stream/scuzz.ts", "/stream/prock.ts", "/stream")


async def serve(tmp_path, fake, **cfg):
    c = make_config(tmp_path)
    for k, v in cfg.items():
        setattr(c, k, v)
    app = create_app(c, yt=YouTube(extractor=fake))
    if not app["db"].one("SELECT 1 FROM items LIMIT 1"):
        populate(app["db"], videos=60, artists=30)
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


@pytest.fixture
async def client(tmp_path, fake):
    c = await serve(tmp_path, fake)
    yield c
    await c.close()


async def test_every_channel_endpoint_refuses_requests_without_the_key(client):
    for path in FEEDS:
        for bad in ("", "?apikey=", "?apikey=wrong", f"?apikey={API_KEY}x", f"?apikey={API_KEY[:-1]}", "?key=" + API_KEY):
            for method in (client.get, client.head):
                r = await method(path + bad, headers=RAW)
                assert r.status == 401, (method.__name__, path, bad)
        assert (await client.get(path + f"?apikey={API_KEY}", headers=RAW)).status in (200, 503) or path == "/stream"
    # a signed-in administrator does not get around it either
    await login(client)
    assert (await client.get("/playlist.m3u", headers=RAW)).status == 401
    assert (await client.get(f"/playlist.m3u?apikey={API_KEY}", headers=RAW)).status == 200


async def test_the_key_works_alongside_other_parameters_and_in_any_position(client):
    r = await client.get(f"/playlist.m3u?channel=prock&apikey={API_KEY}", headers=RAW)
    assert r.status == 200 and text_count(await r.text()) == 1
    assert (await client.get(f"/epg.xml?apikey={API_KEY}&channel=scuzz", headers=RAW)).status == 200


def text_count(text):
    return text.count("#EXTINF")


async def test_playlist_embeds_the_key_in_every_stream_and_guide_url(client):
    text = await (await client.get("/playlist.m3u")).text()
    streams = [ln for ln in text.splitlines() if ln.startswith("http")]
    assert len(streams) == 3 and all(ln.endswith(f"?apikey={API_KEY}") for ln in streams)
    assert text.count(f"/epg.xml?apikey={API_KEY}") == 2             # url-tvg and x-tvg-url
    assert iptv.keyed("http://h/x?channel=a", "k y") == "http://h/x?channel=a&apikey=k%20y"
    assert iptv.keyed("http://h/x", "") == "http://h/x"


async def test_everything_else_does_not_need_the_key(client):
    for path in ("/healthz", "/logo.png", "/logo/scuzz.png", "/login", "/p/login.js", "/api/v1/public/channels/kerrang", "/i/kerrang"):
        assert (await client.get(path, headers=RAW)).status == 200, path
    assert (await client.get("/api/status", headers=RAW)).status == 401           # the control room still needs its login


async def test_the_control_room_shows_the_key_and_keyed_urls(client):
    await login(client)
    st = await (await client.get("/api/status")).json()
    assert st["urls"]["apikey"] == API_KEY
    assert st["urls"]["m3u"].endswith(f"/playlist.m3u?apikey={API_KEY}") and st["urls"]["epg"].endswith(f"?apikey={API_KEY}")
    assert all(c["stream"].endswith(f"?apikey={API_KEY}") for c in st["channels"])


async def test_a_key_is_generated_on_first_run_and_kept(tmp_path, fake):
    c = await serve(tmp_path, fake, api_key="")
    try:
        key = c.app["auth"].api_key
        assert len(key) >= 24 and key != API_KEY
        assert (await c.get(f"/epg.xml?apikey={key}", headers=RAW)).status == 200
        assert (await c.get(f"/epg.xml?apikey={API_KEY}", headers=RAW)).status == 401
    finally:
        await c.close()
    c = await serve(tmp_path, fake, api_key="")                           # same data directory: same key
    try:
        assert c.app["auth"].api_key == key
    finally:
        await c.close()


async def test_the_environment_variable_wins_over_the_stored_key(tmp_path, fake, monkeypatch):
    c = await serve(tmp_path, fake, api_key="")
    stored = c.app["auth"].api_key
    await c.close()
    c = await serve(tmp_path, fake, api_key="my-own-key")
    try:
        assert (await c.get("/epg.xml?apikey=my-own-key", headers=RAW)).status == 200
        assert (await c.get(f"/epg.xml?apikey={stored}", headers=RAW)).status == 401
    finally:
        await c.close()


def test_the_key_is_read_from_the_environment(monkeypatch):
    from app.config import Config
    monkeypatch.setenv("API_KEY", "  from-env  ")
    assert Config.from_env().api_key == "from-env"
