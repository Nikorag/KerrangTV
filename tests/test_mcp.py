"""The /mcp endpoint: off by default, bearer-token only, and a full create-library -> curate -> import round trip."""
import asyncio
from dataclasses import replace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.main import create_app
from app.youtube import YouTube

from .conftest import make_config
from .test_curation import S, CuratorYT, Scripted, _nosleep

TOKEN = "mcp-test-token-0123456789abcdef"
H = {"Authorization": f"Bearer {TOKEN}"}


async def boot(tmp_path, yt, provider=None, token=TOKEN):
    app = create_app(replace(make_config(tmp_path), mcp_token=token), yt=YouTube(extractor=yt))
    cur = app["curation"]
    cur.sleep, cur.pace = _nosleep, 0
    if provider is not None:
        cur.provider_override = provider
    c = TestClient(TestServer(app))
    await c.start_server()
    return c       # deliberately not signed in: /mcp must not need a session


async def rpc(c, method, params=None, rid=1, headers=H):
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, headers=headers)
    assert r.status == 200, await r.text()
    return await r.json()


async def tool(c, _tool, **args):
    res = (await rpc(c, "tools/call", {"name": _tool, "arguments": args}))["result"]
    import json
    text = res["content"][0]["text"]
    return res.get("isError", False), (json.loads(text) if not res.get("isError") else text)


@pytest.fixture
async def make(tmp_path):
    made = []

    async def go(**kw):
        c = await boot(tmp_path, kw.pop("yt", None) or CuratorYT(), **kw)
        made.append(c)
        return c
    yield go
    for c in made:
        await c.close()


async def test_off_without_a_token(make):
    c = await make(token="")
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=H)
    assert r.status == 404


async def test_token_required(make):
    c = await make()
    for h in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}):
        r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=h)
        assert r.status == 401
    r = await c.get("/mcp", headers=H)
    assert r.status == 405
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={**H, "Origin": "http://evil.example"})
    assert r.status == 403


async def test_handshake_and_tool_list(make):
    c = await make()
    init = (await rpc(c, "initialize", {"protocolVersion": "2025-06-18"}))["result"]
    assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"]
    r = await c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=H)
    assert r.status == 202
    tools = {t["name"]: t for t in (await rpc(c, "tools/list"))["result"]["tools"]}
    assert {"create_library", "start_curation", "list_candidates", "import_approved"} <= set(tools)
    assert tools["start_curation"]["inputSchema"]["required"] == ["prompt"]
    assert (await rpc(c, "nope"))["error"]["code"] == -32601
    assert (await rpc(c, "tools/call", {"name": "nope"}))["error"]["code"] == -32602


async def test_tool_errors_are_results_not_failures(make):
    c = await make()
    err, text = await tool(c, "start_curation", prompt="UK pop")          # no OPENAI key configured
    assert err and "not set up" in text
    err, text = await tool(c, "create_library", name="")
    assert err
    err, text = await tool(c, "get_curation_job", job_id=999)
    assert err and "no such" in text.lower()


async def test_create_library_curate_review_and_import(make):
    yt = CuratorYT()
    yt.song(1, "Robbie Williams", "Angels")
    yt.song(2, "Spice Girls", "Wannabe")
    yt.song(3, "Girls Aloud", "Sound of the Underground")
    prov = Scripted([[S("Robbie Williams", "Angels", 1997, "pop"), S("Spice Girls", "Wannabe", 1996, "pop"),
                      S("Girls Aloud", "Sound of the Underground", 2002, "pop")]])
    c = await make(yt=yt, provider=prov)
    err, st = await tool(c, "curation_status")
    assert not err and st["available"]

    err, made = await tool(c, "create_library", name="UK Pop 1995-2010", era="1995-2010", genre="pop")
    assert not err
    lib = made["library"]["slug"]
    assert lib in [x["slug"] for x in (await tool(c, "list_libraries"))[1]["libraries"]]

    err, started = await tool(c, "start_curation", prompt="UK pop 1995 to 2010", target=3, library=lib,
                              controls={"year_from": 1995, "year_to": 2010})
    assert not err
    jid = started["job"]["id"]
    for _ in range(600):
        job = (await tool(c, "get_curation_job", job_id=jid))[1]["job"]
        if job["status"] in ("completed", "failed", "cancelled"):
            break
        await asyncio.sleep(0.01)
    assert job["status"] == "completed", job

    err, cands = await tool(c, "list_candidates", job_id=jid)
    assert cands["total"] == 3 and all("alternatives" in x and "thumbnail" not in x for x in cands["candidates"])
    # nothing is in the library before approval and import
    assert (await tool(c, "list_tracks", library=lib))[1]["total"] == 0

    err, ap = await tool(c, "approve_verified", job_id=jid)
    assert ap["approved"] == 3
    err, imp = await tool(c, "import_approved", job_id=jid)
    assert not err and imp["imported"] == 3, imp
    tracks = (await tool(c, "list_tracks", library=lib))[1]
    assert tracks["total"] == 3
    assert {t["artist"] for t in tracks["tracks"]} == {"Robbie Williams", "Spice Girls", "Girls Aloud"}


async def test_agent_names_tracks_without_a_provider(make):
    yt = CuratorYT()
    yt.song(1, "Robbie Williams", "Angels")
    yt.song(2, "Spice Girls", "Wannabe")
    c = await make(yt=yt)                                                  # no OpenAI key, no model
    assert not (await tool(c, "curation_status"))[1]["available"]
    lib = (await tool(c, "create_library", name="UK Pop"))[1]["library"]["slug"]
    # an unfindable song and a duplicate in the list are handled; extra keys (a made-up video id) are ignored
    err, sub = await tool(c, "submit_tracks", library=lib, description="UK pop", tracks=[
        {"artist": "Robbie Williams", "title": "Angels", "year": 1997, "genre": "pop", "video_id": "FAKEFAKE123"},
        {"artist": "Robbie Williams", "title": "Angels"},
        {"artist": "Nobody", "title": "Not A Real Song"},
        {"artist": "Spice Girls", "title": "Wannabe", "year": 1996}])
    assert not err, sub
    jid = sub["job"]["id"]
    for _ in range(600):
        job = (await tool(c, "get_curation_job", job_id=jid))[1]["job"]
        if job["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.01)
    assert job["status"] == "completed" and job["kind"] == "agent" and job["usage"].get("requests", 0) == 0, job
    assert "names" not in job["params"]
    cands = (await tool(c, "list_candidates", job_id=jid))[1]["candidates"]
    by = {x["title"]: x for x in cands}
    assert by["Angels"]["status"] == "proposed" and by["Wannabe"]["status"] == "proposed"
    assert by["Not A Real Song"]["status"] == "rejected" and len(cands) == 3
    assert (await tool(c, "approve_verified", job_id=jid))[1]["approved"] == 2
    assert (await tool(c, "import_approved", job_id=jid))[1]["imported"] == 2
    assert (await tool(c, "list_tracks", library=lib))[1]["total"] == 2

    # more names for the finished job; ones it already has are ignored
    yt.song(3, "Girls Aloud", "Sound of the Underground")
    err, sub = await tool(c, "submit_tracks", job_id=jid, tracks=[{"artist": "Spice Girls", "title": "Wannabe"},
                                                                   {"artist": "Girls Aloud", "title": "Sound of the Underground"}])
    assert not err, sub
    for _ in range(600):
        job = (await tool(c, "get_curation_job", job_id=jid))[1]["job"]
        if job["status"] in ("completed", "failed"):
            break
        await asyncio.sleep(0.01)
    assert job["status"] == "completed" and job["counts"].get("proposed") == 1, job
    err, text = await tool(c, "submit_tracks", job_id=jid, tracks=[{"artist": "Girls Aloud", "title": "Sound of the Underground"}])
    assert err and "already has" in text
    err, text = await tool(c, "submit_tracks", tracks=[])
    assert err
    err, text = await tool(c, "submit_tracks", tracks=[{"artist": "x"}])
    assert err
    err, text = await tool(c, "submit_tracks", job_id=999, tracks=[{"artist": "a", "title": "b"}])
    assert err
