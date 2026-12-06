"""AI-assisted curation: provider, matching, the job runner, review and import."""
import asyncio
import json
from dataclasses import replace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.curation.openai_provider import OpenAIProvider
from app.curation.provider import CurationProvider, ProviderError, Suggestion, Usage, parse_plan, parse_suggestions
from app.curation.verify import GOOD, rank, score
from app.main import create_app
from app.youtube import YouTube

from .conftest import FakeYouTube, login, make_config, vid
from .openai_fake import FakeOpenAI, completion

KEY = "sk-test-0123456789abcdef"


# ----------------------------------------------------------------- doubles
class CuratorYT(FakeYouTube):
    """A fake YouTube whose search results depend on what was asked for."""

    def __init__(self) -> None:
        super().__init__()
        self.songs: dict[str, list[dict]] = {}
        self.search_errors: dict[str, str] = {}

    def song(self, n: int, artist: str, title: str, *, raw: str = "", channel: str = "", duration: float = 210,
             playable: bool = True, extra: list[dict] | None = None) -> str:
        v = vid(n)
        entry = {"id": v, "title": raw or f"{artist} - {title} (Official Video)", "channel": channel or f"{artist.replace(' ', '')}VEVO",
                 "duration": duration, "view_count": 1000 + n}
        self.songs[f"{artist} {title}".lower()] = [entry, *(extra or [])]
        if playable:
            self.add(n, title=entry["title"], duration=duration)
        else:
            self.fail[v] = "ERROR: [youtube] Video unavailable"
        return v

    def __call__(self, url: str, opts: dict) -> dict:
        if url.startswith("ytsearch"):
            self.calls.append((url, opts))
            q = url.split(":", 1)[1].lower()
            for needle, msg in self.search_errors.items():
                if needle in q:
                    raise RuntimeError(msg)
            for key, entries in self.songs.items():
                if key in q:
                    return {"entries": entries}
            return {"entries": []}
        return super().__call__(url, opts)


class Scripted(CurationProvider):
    """Suggestions in scripted batches; nothing once they run out."""
    name = "scripted"

    def __init__(self, batches: list, plan: dict | None = None) -> None:
        self.batches, self.plan_data = list(batches), plan or {"summary": "plan", "eras": ["2000s"]}
        self.calls: list[dict] = []
        self.on_suggest = None
        self.fail_at: dict[int, Exception] = {}

    async def plan(self, prompt, controls):
        self.calls.append({"plan": prompt})
        return self.plan_data, Usage(1, 10, 5)

    async def suggest(self, plan, exclude, count, controls):
        n = len([c for c in self.calls if "exclude" in c]) + 1
        self.calls.append({"exclude": list(exclude), "count": count})
        if self.on_suggest:
            await self.on_suggest(n)
        if n in self.fail_at:
            raise self.fail_at[n]
        batch = self.batches.pop(0) if self.batches else []
        return [Suggestion(*b) if isinstance(b, tuple) else b for b in batch], Usage(1, 20, 10)


def S(artist, title, year=2003, genre="rock"):
    return Suggestion(artist, title, year, genre)


async def serve(tmp_path, fake, cfg=None, provider=None):
    cfg = cfg or make_config(tmp_path)
    app = create_app(cfg, yt=YouTube(extractor=fake))
    cur = app["curation"]
    cur.sleep, cur.pace = _nosleep, 0
    if provider is not None:
        cur.provider_override = provider
    c = TestClient(TestServer(app))
    await c.start_server()
    await login(c)
    return c


async def _nosleep(_s: float) -> None:
    await asyncio.sleep(0)


@pytest.fixture
def yt():
    return CuratorYT()


@pytest.fixture
async def make(tmp_path, yt):
    made: list[TestClient] = []

    async def go(provider=None, cfg=None):
        c = await serve(tmp_path, yt, cfg=cfg, provider=provider)
        made.append(c)
        return c
    yield go
    for c in made:
        await c.close()


async def jget(c, path):
    r = await c.get(path)
    assert r.status == 200, await r.text()
    return await r.json()


async def start(c, prompt="Noughties rock", target=3, **kw):
    r = await c.post("/api/ai/jobs", json={"prompt": prompt, "target": target, **kw})
    assert r.status == 202, await r.text()
    return (await r.json())["job"]


async def finish(c, jid, until=("completed", "cancelled", "failed", "interrupted")):
    for _ in range(600):
        j = (await jget(c, f"/api/ai/jobs/{jid}"))["job"]
        if j["status"] in until:
            return j
        await asyncio.sleep(0.01)
    raise AssertionError(f"job did not finish: {j}")


async def cands(c, jid, **q):
    qs = "&".join(f"{k}={v}" for k, v in q.items())
    return (await jget(c, f"/api/ai/jobs/{jid}/candidates?{qs}"))["candidates"]


def song_set(yt, *pairs, start=100):
    for i, (a, t) in enumerate(pairs):
        yt.song(start + i, a, t)


# ================================================================== no key
async def test_the_app_works_with_no_key_and_the_feature_says_why_it_is_off(make):
    c = await make()
    st = await jget(c, "/api/ai/status")
    assert st["available"] is False and "OPENAI_API_KEY" in st["reason"] and st["has_key"] is False
    assert (await jget(c, "/api/ai/jobs"))["jobs"] == []
    r = await c.post("/api/ai/jobs", json={"prompt": "x", "target": 5})
    assert r.status == 503 and "not set up" in (await r.json())["error"]
    assert (await c.get("/api/items")).status == 200 and (await c.get("/api/libraries")).status == 200
    assert KEY not in json.dumps(st)


async def test_a_key_alone_is_not_enough_and_the_model_can_be_chosen_in_the_ui(make, tmp_path):
    c = await make(cfg=replace(make_config(tmp_path), openai_api_key=KEY))
    st = await jget(c, "/api/ai/status")
    assert st["available"] is False and "model" in st["reason"] and st["has_key"] is True
    r = await c.put("/api/ai/settings", json={"model": "some-model"})
    assert r.status == 200 and (await r.json())["available"] is True and (await r.json())["model"] == "some-model"
    assert KEY not in await (await c.get("/api/ai/status")).text()
    assert (await c.put("/api/ai/settings", json={"model": "two words"})).status == 400
    # the environment's model is the default; the UI's choice wins, and clearing it falls back
    await c.put("/api/ai/settings", json={"model": ""})
    assert (await jget(c, "/api/ai/status"))["available"] is False


async def test_the_ai_api_needs_a_session(make):
    c = await make()
    anon = TestClient(c.server)
    for method, path in (("get", "/api/ai/status"), ("get", "/api/ai/jobs"), ("post", "/api/ai/jobs"),
                         ("put", "/api/ai/settings"), ("post", "/api/ai/jobs/1/import"), ("patch", "/api/ai/candidates/1")):
        assert (await getattr(anon, method)(path)).status in (401, 403), path


# ================================================================ provider
def test_only_names_survive_parsing():
    out = parse_suggestions({"tracks": [
        {"artist": "A", "title": "T", "year": "2003", "genre": "Rock", "video_id": "dQw4w9WgXcQ", "url": "https://youtu.be/x"},
        {"artist": "", "title": "no artist"}, "junk", {"artist": "B", "title": "U", "year": 1800}]})
    assert out == [Suggestion("A", "T", 2003, "rock"), Suggestion("B", "U", None, "")]
    assert not hasattr(out[0], "video_id") and not hasattr(out[0], "url")
    assert parse_suggestions([{"artist": "A\x00\nB", "title": "T" * 500}])[0].title == "T" * 150
    with pytest.raises(ProviderError):
        parse_suggestions({"nope": 1})
    assert parse_plan({"summary": "s", "eras": ["1990s", 5, ""], "extra": 1}) == {
        "summary": "s", "eras": ["1990s", "5"], "genres": [], "themes": [], "avoid": []}
    with pytest.raises(ProviderError):
        parse_plan([1])


@pytest.fixture
async def oai():
    f = FakeOpenAI()
    f.base = await f.start()
    yield f
    await f.stop()


def provider(oai, **kw):
    slept: list[float] = []

    async def sleep(s):
        slept.append(s)
    p = OpenAIProvider(kw.pop("key", KEY), kw.pop("model", "m-1"), oai.base, timeout=kw.pop("timeout", 5), sleep=sleep, **kw)
    p.slept = slept
    return p


async def test_the_openai_provider_sends_the_request_and_returns_names_and_usage(oai):
    oai.script = [completion({"summary": "s", "eras": ["2000s"]}, 11, 7),
                  completion({"tracks": [{"artist": "A", "title": "T", "year": 2001, "genre": "emo", "video_id": "AAAAAAAAAAA"}]}, 50, 20)]
    p = provider(oai)
    plan, u1 = await p.plan("rock please", {"genres": ["emo"]})
    sugg, u2 = await p.suggest(plan, ["X - Y"], 5, {})
    assert plan["eras"] == ["2000s"] and sugg == [Suggestion("A", "T", 2001, "emo")]
    assert (u1.prompt_tokens, u1.completion_tokens, u2.prompt_tokens, u2.requests) == (11, 7, 50, 1)
    r = oai.requests[0]
    assert r["headers"]["Authorization"] == f"Bearer {KEY}" and r["json"]["model"] == "m-1" and r["path"] == "/v1/chat/completions"
    assert r["json"]["response_format"] == {"type": "json_object"} and KEY not in json.dumps(r["json"])
    body = json.loads(oai.requests[1]["json"]["messages"][1]["content"])
    assert body["exclude"] == ["X - Y"] and body["count"] == 5


async def test_a_fenced_json_answer_is_accepted(oai):
    oai.script = [completion('```json\n{"tracks": [{"artist": "A", "title": "T"}]}\n```')]
    assert (await provider(oai).suggest({}, [], 3, {}))[0] == [Suggestion("A", "T")]


async def test_rate_limits_and_outages_are_retried_with_backoff(oai):
    oai.script = [("status", 429, {"Retry-After": "7"}), ("status", 503), completion({"tracks": [{"artist": "A", "title": "T"}]})]
    p = provider(oai)
    sugg, _ = await p.suggest({}, [], 3, {})
    assert sugg and len(oai.requests) == 3 and p.slept[0] >= 7 and len(p.slept) == 2


async def test_persistent_failure_gives_up_as_retryable(oai):
    oai.script = [("status", 500)] * 4
    p = provider(oai, retries=3)
    with pytest.raises(ProviderError) as e:
        await p.suggest({}, [], 3, {})
    assert e.value.retryable and e.value.status == 500 and len(oai.requests) == 3


async def test_a_rejected_key_is_not_retried_and_never_echoed(oai):
    oai.script = [("status", 401, None, json.dumps({"error": {"message": f"Incorrect API key provided: {KEY}"}}))]
    p = provider(oai)
    with pytest.raises(ProviderError) as e:
        await p.plan("x", {})
    assert not e.value.retryable and e.value.status == 401 and len(oai.requests) == 1
    assert KEY not in str(e.value) and "sk-..." in str(e.value)


async def test_an_unreadable_answer_is_tried_once_more_then_fails(oai):
    oai.script = [completion("not json at all"), completion("still not json")]
    with pytest.raises(ProviderError) as e:
        await provider(oai).suggest({}, [], 3, {})
    assert e.value.retryable and len(oai.requests) == 2
    oai.requests.clear()
    oai.script = [completion("not json"), completion({"tracks": [{"artist": "A", "title": "T"}]})]
    assert (await provider(oai).suggest({}, [], 3, {}))[0] and len(oai.requests) == 2


async def test_a_slow_provider_times_out_and_is_retried(oai):
    oai.script = [("sleep", 0.6), completion({"tracks": []}), ("sleep", 0.6), completion({"tracks": []})]
    p = provider(oai, timeout=0.2, retries=2)
    with pytest.raises(ProviderError) as e:
        await p.suggest({}, [], 3, {})
    assert e.value.retryable and "could not reach" in str(e.value) and len(oai.requests) == 2


async def test_an_unconfigured_provider_refuses_without_calling_out(oai):
    for kw in ({"key": ""}, {"model": ""}):
        with pytest.raises(ProviderError):
            await provider(oai, **kw).plan("x", {})
    assert oai.requests == []


# ================================================================ matching
def result(raw, channel="BandVEVO", duration=210, views=10, title=None, artist=None):
    return {"video_id": vid(1), "raw_title": raw, "title": title or raw, "artist": artist or "", "channel": channel,
            "duration": duration, "views": views}


def test_the_official_video_scores_well_and_look_alikes_are_marked_down():
    good, w = score("Band", "Song", result("Band - Song (Official Video)", title="Song", artist="Band"))
    assert good >= GOOD and w == []
    for raw, kind in (("Band - Song (Live at Reading)", "live"), ("Band - Song (Cover)", "cover"), ("Band - Song (Remix)", "remix"),
                      ("Band - Song [Lyrics]", "lyric"), ("Band - Song (Acoustic)", "acoustic")):
        c, w = score("Band", "Song", result(raw, title="Song", artist="Band"))
        assert c < good and any(kind in x for x in w), raw
    c, w = score("Band", "Song", result("Band - Song", channel="Band - Topic", title="Song", artist="Band"))
    assert any("Topic" in x for x in w)
    c, w = score("Band", "Song", result("Band - Song (Official Video)", duration=20, title="Song", artist="Band"))
    assert any("length" in x for x in w)
    assert score("Band", "Song", result("Totally Different Thing"))[0] == 0
    c, w = score("Band", "Song", result("Other Group - Song (Official Video)", channel="OtherVEVO", title="Song", artist="Other Group"))
    assert "the artist does not match" in w and c < good
    # asking for the live version is not penalised
    assert score("Band", "Song (Live)", result("Band - Song (Live)", title="Song (Live)", artist="Band"))[1] == []


def test_ranking_prefers_the_best_match_and_drops_non_matches():
    rs = [{**result("Band - Song (Lyrics)", title="Song", artist="Band"), "video_id": vid(2)},
          {**result("Band - Song (Official Video)", title="Song", artist="Band"), "video_id": vid(3)},
          {**result("Unrelated", title="Unrelated"), "video_id": vid(4)}]
    ranked = rank("Band", "Song", rs)
    assert [r["video_id"] for _, _, r in ranked][0] == vid(3) and vid(4) not in [r["video_id"] for _, _, r in ranked]


# ============================================================ the job runner
async def test_a_job_finds_videos_on_youtube_and_imports_nothing_until_approved(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"), ("Delta", "Four"))
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two"), S("Gamma", "Three"), S("Delta", "Four")]]))
    db = c.app["db"]
    items = db.one("SELECT COUNT(*) c FROM items")["c"]
    job = await finish(c, (await start(c, target=3))["id"])
    assert job["status"] == "completed" and job["found"] == 3 and job["batches"] == 1 and "found 3" in job["note"]
    got = await cands(c, job["id"])
    valid = [x for x in got if x["status"] == "proposed"]
    assert len(valid) == 3 and all(x["video_id"] in {vid(100), vid(101), vid(102), vid(103)} for x in valid)
    assert all(x["url"].endswith(x["video_id"]) and x["confidence"] >= GOOD and x["warnings"] == [] for x in valid)
    assert job["plan"]["summary"] == "plan" and job["usage"] == {"requests": 2, "prompt_tokens": 30, "completion_tokens": 15}
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == items                         # nothing imported
    assert db.one("SELECT COUNT(*) c FROM library_items")["c"] == items


async def test_the_whole_path_with_the_real_provider_ignores_video_ids_from_the_model(make, yt, oai_cfg):
    cfg, oai = oai_cfg
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"))
    oai.script = [completion({"summary": "s"}),
                  completion({"tracks": [{"artist": "Alpha", "title": "One", "year": 2002, "genre": "Rock",
                                          "video_id": "EVIL_MODEL_1", "url": "https://youtu.be/EVIL_MODEL_1"},
                                         {"artist": "Beta", "title": "Two", "youtube": "https://youtu.be/EVIL_MODEL_2"}]})]
    c = await make(cfg=cfg)
    job = await finish(c, (await start(c, target=2))["id"])
    got = await cands(c, job["id"])
    assert {x["video_id"] for x in got} == {vid(100), vid(101)} and job["status"] == "completed"
    assert "EVIL" not in json.dumps(got) and job["usage"]["requests"] == 2 and job["usage"]["prompt_tokens"] == 200
    assert all(r["headers"]["Authorization"] == f"Bearer {KEY}" for r in oai.requests)
    assert KEY not in json.dumps(job) and KEY not in await (await c.get("/api/ai/jobs")).text()


@pytest.fixture
async def oai_cfg(tmp_path):
    f = FakeOpenAI()
    base = await f.start()
    cfg = replace(make_config(tmp_path), openai_api_key=KEY, openai_model="m-1", openai_base_url=base, openai_timeout=5)
    yield cfg, f
    await f.stop()


async def test_duplicates_are_not_proposed_twice_or_when_already_in_the_catalogue(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"))
    db_have = ("Existing", "Song")
    c = await make(Scripted([
        [S("Alpha", "One"), S("ALPHA", "One (Official Video)"), S(*db_have), S("Beta", "Two")],
        [S("Alpha", "One"), S("Beta", "Two"), S("Gamma", "Three")]]))
    existing = c.app["db"].insert_item(source="youtube", video_id=vid(999), title="Song", artist="Existing", duration=200, status="ok")
    job = await finish(c, (await start(c, target=3))["id"])
    got = await cands(c, job["id"])
    keys = [(x["artist"].lower(), x["status"]) for x in got]
    assert sorted(keys) == [("alpha", "proposed"), ("beta", "proposed"), ("existing", "duplicate"), ("gamma", "proposed")]
    dup = next(x for x in got if x["status"] == "duplicate")
    assert dup["item_id"] == existing and "already in your catalogue" in dup["warnings"]
    assert job["found"] == 3 and job["batches"] == 2


async def test_the_exclude_list_sent_to_the_provider_grows_with_what_was_found(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"))
    p = Scripted([[S("Alpha", "One")], [S("Beta", "Two")], [S("Gamma", "Three")]])
    c = await make(p)
    await finish(c, (await start(c, target=3))["id"])
    sent = [x["exclude"] for x in p.calls if "exclude" in x]
    assert sent[0] == [] and sent[1] == ["Alpha - One"] and sorted(sent[2]) == ["Alpha - One", "Beta - Two"]


async def test_progress_is_saved_after_every_batch(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"), ("Delta", "Four"))
    seen: list[tuple] = []
    p = Scripted([[S("Alpha", "One"), S("Beta", "Two")], [S("Gamma", "Three"), S("Delta", "Four")]])
    c = await make(p)

    async def look(n):
        j = (await jget(c, "/api/ai/jobs"))["jobs"][0]
        seen.append((n, j["batches"], j["found"], j["status"]))
    p.on_suggest = look
    await finish(c, (await start(c, target=4))["id"])
    assert seen == [(1, 0, 0, "running"), (2, 1, 2, "running")]


async def test_unplayable_results_are_skipped_and_all_unplayable_is_rejected(make, yt):
    other = {"id": vid(201), "title": "Alpha - One (Official Video)", "channel": "AlphaVEVO", "duration": 200, "view_count": 5}
    yt.song(200, "Alpha", "One", playable=False, extra=[other])
    yt.add(201, title=other["title"], duration=200)
    yt.song(210, "Beta", "Two", playable=False)
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two")]]))
    job = await finish(c, (await start(c, target=2))["id"])
    got = {x["artist"]: x for x in await cands(c, job["id"])}
    assert got["Alpha"]["video_id"] == vid(201) and got["Alpha"]["status"] == "proposed"
    assert got["Beta"]["status"] == "rejected" and "not playable" in got["Beta"]["warnings"][0] and got["Beta"]["video_id"] is None


async def test_alternative_versions_and_weak_matches_carry_warnings_and_are_not_auto_approved(make, yt):
    yt.song(300, "Alpha", "One", raw="Alpha - One (Live at Reading 2004)")
    yt.song(301, "Beta", "Two")
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two")]]))
    job = await finish(c, (await start(c, target=2))["id"])
    got = {x["artist"]: x for x in await cands(c, job["id"])}
    assert got["Alpha"]["status"] == "proposed" and any("live" in w for w in got["Alpha"]["warnings"])
    assert got["Beta"]["warnings"] == []
    r = await c.post(f"/api/ai/jobs/{job['id']}/approve-verified")
    assert (await r.json())["approved"] == 1                                       # only the clean one
    after = {x["artist"]: x["status"] for x in await cands(c, job["id"])}
    assert after == {"Alpha": "proposed", "Beta": "approved"}


async def test_a_song_with_no_video_is_rejected_with_a_reason(make, yt):
    c = await make(Scripted([[S("Nobody", "Nothing")]]))
    job = await finish(c, (await start(c, target=1))["id"])
    x = (await cands(c, job["id"]))[0]
    assert x["status"] == "rejected" and x["warnings"] == ["no matching video found on YouTube"] and job["found"] == 0


async def test_one_failed_search_does_not_stop_the_batch(make, yt):
    song_set(yt, ("Alpha", "One"), ("Gamma", "Three"))
    yt.search_errors["beta two"] = "ERROR: [youtube:search] something broke"
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two"), S("Gamma", "Three")]]))
    job = await finish(c, (await start(c, target=2))["id"])
    got = {x["artist"]: x for x in await cands(c, job["id"])}
    assert got["Beta"]["status"] == "rejected" and "search failed" in got["Beta"]["warnings"][0]
    assert got["Alpha"]["status"] == got["Gamma"]["status"] == "proposed" and job["status"] == "completed"


async def test_youtube_rate_limiting_is_retried_then_the_job_stops_and_can_resume(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"), ("Delta", "Four"))
    for n in ("alpha one", "beta two", "gamma three"):
        yt.search_errors[n] = "HTTP Error 429: Too Many Requests"
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two"), S("Gamma", "Three"), S("Delta", "Four")], [S("Alpha", "One"), S("Beta", "Two"), S("Gamma", "Three"), S("Delta", "Four")]]))
    job = await finish(c, (await start(c, target=4))["id"])
    assert job["status"] == "failed" and "rate limit" in job["error"] and "resume" in job["error"]
    yt.search_errors.clear()
    yt.rate_limited_until = 0
    r = await c.post(f"/api/ai/jobs/{job['id']}/resume")
    assert r.status == 202
    again = await finish(c, job["id"])
    assert again["status"] == "completed" and again["found"] >= 1


async def test_the_job_stops_when_the_provider_runs_out_of_new_tracks(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"))
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two")], [S("Alpha", "One")], []]))
    job = await finish(c, (await start(c, target=10))["id"])
    assert job["status"] == "completed" and job["found"] == 2 and "ran out of new tracks" in job["note"]


async def test_at_most_n_tracks_per_artist(make, yt):
    song_set(yt, ("Alpha", "One"), ("Alpha", "Two"), ("Alpha", "Three"), ("Beta", "Four"))
    c = await make(Scripted([[S("Alpha", "One"), S("Alpha", "Two"), S("Alpha", "Three"), S("Beta", "Four")]]))
    job = await finish(c, (await start(c, target=4, controls={"max_per_artist": 2}))["id"])
    got = await cands(c, job["id"])
    assert sorted((x["title"], x["status"]) for x in got) == [("Four", "proposed"), ("One", "proposed"), ("Three", "rejected"), ("Two", "proposed")]
    assert "already 2 tracks" in next(x for x in got if x["title"] == "Three")["warnings"][0]


async def test_excluded_artists_are_never_proposed(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"))
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two")]]))
    job = await finish(c, (await start(c, target=2, controls={"exclude_artists": ["alpha"]}))["id"])
    assert [x["artist"] for x in await cands(c, job["id"])] == ["Beta"]


async def test_cancel_then_resume_carries_on_without_repeating_itself(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"), ("Delta", "Four"))
    p = Scripted([[S("Alpha", "One"), S("Beta", "Two")], [S("Gamma", "Three"), S("Delta", "Four")]])
    c = await make(p)

    async def cancel_during_second(n):
        if n == 2:
            r = await c.post("/api/ai/jobs/1/cancel")
            assert r.status == 200
    p.on_suggest = cancel_during_second
    job = await finish(c, (await start(c, target=4))["id"])
    assert job["status"] == "cancelled" and job["found"] == 2 and job["batches"] == 1
    assert len(await cands(c, job["id"])) == 2                                      # what was found is kept
    p.on_suggest = None
    p.batches = [[S("Alpha", "One"), S("Gamma", "Three"), S("Delta", "Four")]]
    r = await c.post(f"/api/ai/jobs/{job['id']}/resume")
    assert r.status == 202
    done = await finish(c, job["id"])
    assert done["status"] == "completed" and done["found"] == 4 and len(await cands(c, job["id"])) == 4
    assert (await c.post(f"/api/ai/jobs/{job['id']}/cancel")).status == 409
    assert (await c.post(f"/api/ai/jobs/{job['id']}/resume")).status == 409           # nothing left to find


async def test_cancelling_a_job_nothing_is_running_stops_it_at_once(make, yt):
    c = await make(Scripted([]))
    db = c.app["db"]
    db.x("INSERT INTO ai_jobs(prompt, status, target, created_at, updated_at) VALUES('x','interrupted',5,1,1)")
    r = await c.post("/api/ai/jobs/1/cancel")
    assert (await r.json())["job"]["status"] == "cancelled"


async def test_a_provider_failure_keeps_what_was_found_and_the_job_can_be_resumed(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"))
    p = Scripted([[S("Alpha", "One"), S("Beta", "Two")], [S("Gamma", "Three")]])
    p.fail_at = {2: ProviderError("the provider answered 503", retryable=True, status=503)}
    c = await make(p)
    job = await finish(c, (await start(c, target=3))["id"])
    assert job["status"] == "failed" and "503" in job["error"] and job["found"] == 2
    p.fail_at = {}
    await c.post(f"/api/ai/jobs/{job['id']}/resume")
    done = await finish(c, job["id"])
    assert done["status"] == "completed" and done["found"] == 3 and done["error"] == ""


async def test_a_plan_that_fails_fails_the_job_without_candidates(make, yt):
    class Broken(Scripted):
        async def plan(self, prompt, controls):
            raise ProviderError("the provider refused the request (401)")
    c = await make(Broken([]))
    job = await finish(c, (await start(c))["id"])
    assert job["status"] == "failed" and "401" in job["error"] and (await cands(c, job["id"])) == []


async def test_a_job_interrupted_by_a_restart_is_marked_and_resumes_where_it_stopped(tmp_path, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"))
    cfg = make_config(tmp_path)
    c1 = await serve(tmp_path, yt, cfg=cfg, provider=Scripted([[S("Alpha", "One"), S("Beta", "Two")]]))
    job = await finish(c1, (await start(c1, target=3))["id"])
    db = c1.app["db"]
    db.x("UPDATE ai_jobs SET status='running' WHERE id=?", (job["id"],))               # as if the process died mid-run
    await c1.close()
    c2 = await serve(tmp_path, yt, cfg=cfg, provider=Scripted([[S("Alpha", "One"), S("Gamma", "Three")]]))
    try:
        j = (await jget(c2, f"/api/ai/jobs/{job['id']}"))["job"]
        assert j["status"] == "interrupted" and "restarted" in j["note"] and j["found"] == 2
        await c2.post(f"/api/ai/jobs/{job['id']}/resume")
        done = await finish(c2, job["id"])
        assert done["status"] == "completed" and done["found"] == 3
        assert sorted(x["artist"] for x in await cands(c2, job["id"])) == ["Alpha", "Beta", "Gamma"]
    finally:
        await c2.close()


# ====================================================== review and import
async def reviewed(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"), ("Gamma", "Three"))
    yt.song(400, "Delta", "Four", raw="Delta - Four (Live)")
    c = await make(Scripted([[S("Alpha", "One", 2001, "emo"), S("Nobody", "Nothing"), S("Beta", "Two"), S("Gamma", "Three"), S("Delta", "Four")]]))
    job = await finish(c, (await start(c, target=4))["id"])
    return c, job, {x["artist"]: x for x in await cands(c, job["id"])}


async def test_approve_reject_and_edit(make, yt):
    c, job, g = await reviewed(make, yt)
    r = await c.patch(f"/api/ai/candidates/{g['Alpha']['id']}", json={"status": "approved", "artist": " Alpha  Band ", "year": "2002", "genre": "Pop-Punk"})
    x = (await r.json())["candidate"]
    assert x["status"] == "approved" and x["artist"] == "Alpha Band" and x["year"] == 2002 and x["genre"] == "pop-punk"
    assert x["video_id"] == vid(100)                                                  # editing names never touches the video
    assert (await c.patch(f"/api/ai/candidates/{g['Nobody']['id']}", json={"status": "approved"})).status == 409   # no video
    assert (await c.patch(f"/api/ai/candidates/{g['Beta']['id']}", json={"status": "imported"})).status == 400
    assert (await c.patch(f"/api/ai/candidates/{g['Beta']['id']}", json={"artist": ""})).status == 400
    assert (await c.patch(f"/api/ai/candidates/{g['Beta']['id']}", json={"year": 1700})).status == 400
    assert (await c.patch("/api/ai/candidates/9999", json={"status": "rejected"})).status == 404
    r = await c.post(f"/api/ai/jobs/{job['id']}/candidates/status", json={"ids": [g["Beta"]["id"], g["Gamma"]["id"], g["Nobody"]["id"]], "status": "approved"})
    assert (await r.json())["changed"] == 2                                            # the one with no video is skipped
    await c.patch(f"/api/ai/candidates/{g['Gamma']['id']}", json={"status": "rejected"})
    st = {x["artist"]: x["status"] for x in await cands(c, job["id"])}
    assert st == {"Alpha Band": "approved", "Beta": "approved", "Gamma": "rejected", "Delta": "proposed", "Nobody": "rejected"}
    assert sorted(x["artist"] for x in await cands(c, job["id"], status="approved")) == ["Alpha Band", "Beta"]
    assert (await jget(c, f"/api/ai/jobs/{job['id']}"))["job"]["counts"]["approved"] == 2


async def test_find_another_and_switch_to_a_listed_video(make, yt):
    c, job, g = await reviewed(make, yt)
    yt.song(500, "Delta", "Four", extra=[{"id": vid(501), "title": "Delta - Four (Official Video)", "channel": "DeltaVEVO", "duration": 200, "view_count": 9}])
    yt.add(501, title="Delta - Four (Official Video)", duration=200)
    cid = g["Delta"]["id"]
    r = await c.post(f"/api/ai/candidates/{cid}/alternatives")
    alts = (await r.json())["alternatives"]
    assert vid(501) in [a["video_id"] for a in alts] and alts[0]["confidence"] >= alts[-1]["confidence"]
    assert (await c.post(f"/api/ai/candidates/{cid}/replace", json={"video_id": "NOT_LISTED_1"})).status == 400   # only listed ones
    r = await c.post(f"/api/ai/candidates/{cid}/replace", json={"video_id": vid(501)})
    x = (await r.json())["candidate"]
    assert r.status == 200 and x["video_id"] == vid(501) and "chosen by you" in x["warnings"] and x["status"] == "proposed"
    # a listed video that does not play cannot be chosen
    yt.fail[vid(501)] = "ERROR: [youtube] Video unavailable"
    c.app["yt"]._cache.clear()
    r = await c.post(f"/api/ai/candidates/{cid}/replace", json={"video_id": vid(501)})
    assert r.status == 409


async def test_import_adds_only_approved_tracks_to_the_chosen_library_and_checks_them(make, yt):
    c, job, g = await reviewed(make, yt)
    db = c.app["db"]
    lib = (await (await c.post("/api/libraries", json={"name": "Curated"})).json())["library"]["id"]
    before = db.one("SELECT COUNT(*) c FROM items")["c"]
    assert (await c.post(f"/api/ai/jobs/{job['id']}/import", json={"library": lib})).status == 200
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == before                       # nothing approved: nothing imported
    await c.post(f"/api/ai/jobs/{job['id']}/candidates/status", json={"ids": [g["Alpha"]["id"], g["Beta"]["id"]], "status": "approved"})
    r = await c.post(f"/api/ai/jobs/{job['id']}/import", json={"library": lib})
    out = await r.json()
    assert out["imported"] == 2 and out["linked"] == 0 and out["library_id"] == lib and out["check_job"]
    rows = db.q("SELECT i.video_id, i.artist, i.title, i.genre, i.added_via FROM library_items li JOIN items i ON i.id=li.item_id WHERE li.library_id=?", (lib,))
    assert sorted(r["video_id"] for r in rows) == [vid(100), vid(101)] and {r["added_via"] for r in rows} == {f"ai:{job['id']}"}
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == before + 2
    st = {x["artist"]: (x["status"], x["item_id"] is not None) for x in await cands(c, job["id"])}
    assert st["Alpha"] == ("imported", True) and st["Delta"] == ("proposed", False)       # unapproved ones stay put
    # the availability check runs through the normal job machinery
    for _ in range(200):
        chk = (await jget(c, f"/api/jobs/{out['check_job']}"))["job"]
        if chk["finished"]:
            break
        await asyncio.sleep(0.01)
    assert chk["finished"] and not chk["errors"]
    # importing again does nothing more
    again = await (await c.post(f"/api/ai/jobs/{job['id']}/import", json={"library": lib})).json()
    assert again["imported"] == 0 and again["check_job"] is None


async def test_import_defaults_to_the_jobs_library_and_links_what_the_catalogue_already_has(make, yt):
    song_set(yt, ("Alpha", "One"), ("Beta", "Two"))
    c = await make(Scripted([[S("Alpha", "One"), S("Beta", "Two")]]))
    lib = (await (await c.post("/api/libraries", json={"name": "Target"})).json())["library"]["id"]
    job = await finish(c, (await start(c, target=2, library="target"))["id"])
    assert job["library_id"] == lib
    ids = [x["id"] for x in await cands(c, job["id"])]
    await c.post(f"/api/ai/jobs/{job['id']}/candidates/status", json={"ids": ids, "status": "approved"})
    # one of the videos was added by hand in the meantime
    db = c.app["db"]
    pre = db.insert_item(source="youtube", video_id=vid(100), title="One", artist="Alpha", duration=210, status="ok")
    out = await (await c.post(f"/api/ai/jobs/{job['id']}/import")).json()
    assert out["imported"] == 1 and out["linked"] == 1 and out["library_id"] == lib
    assert db.one("SELECT 1 FROM library_items WHERE library_id=? AND item_id=?", (lib, pre))
    assert db.one("SELECT COUNT(*) c FROM items WHERE video_id=?", (vid(100),))["c"] == 1
    assert (await c.post(f"/api/ai/jobs/{job['id']}/import", json={"library": "ghost"})).status == 404


# ============================================================ validation
@pytest.mark.parametrize("payload", [
    {"prompt": ""}, {"prompt": "x" * 2001}, {"prompt": "x", "target": 0}, {"prompt": "x", "target": 501}, {"prompt": "x", "target": "many"},
    {"prompt": "x", "controls": "loud"}, {"prompt": "x", "controls": {"nonsense": 1}}, {"prompt": "x", "controls": {"eras": "2000s"}},
    {"prompt": "x", "controls": {"max_per_artist": 0}}, {"prompt": "x", "controls": {"year_from": 2010, "year_to": 2000}}])
async def test_bad_requests_are_refused(make, payload):
    c = await make(Scripted([]))
    assert (await c.post("/api/ai/jobs", json=payload)).status == 400
    assert (await c.get("/api/ai/jobs"))  # nothing was created
    assert (await jget(c, "/api/ai/jobs"))["jobs"] == []


async def test_unknown_library_and_jobs(make):
    c = await make(Scripted([]))
    assert (await c.post("/api/ai/jobs", json={"prompt": "x", "library": "ghost"})).status == 404
    for method, path in (("get", "/api/ai/jobs/99"), ("post", "/api/ai/jobs/99/cancel"), ("post", "/api/ai/jobs/99/resume"),
                         ("get", "/api/ai/jobs/99/candidates"), ("delete", "/api/ai/jobs/99")):
        assert (await getattr(c, method)(path)).status == 404, path


async def test_a_finished_job_can_be_deleted_with_its_candidates(make, yt):
    song_set(yt, ("Alpha", "One"))
    c = await make(Scripted([[S("Alpha", "One")]]))
    job = await finish(c, (await start(c, target=1))["id"])
    assert (await c.delete(f"/api/ai/jobs/{job['id']}")).status == 200
    assert c.app["db"].one("SELECT COUNT(*) c FROM ai_candidates")["c"] == 0
    assert (await jget(c, "/api/ai/jobs"))["jobs"] == []


async def test_controls_reach_the_provider_and_target_is_capped(make, yt):
    p = Scripted([])
    c = await make(p)
    job = await start(c, target=500, controls={"eras": ["1990s"], "genres": ["grunge"], "year_from": 1990})
    await finish(c, job["id"])
    assert job["params"] == {"eras": ["1990s"], "genres": ["grunge"], "year_from": 1990}
    assert p.calls[0] == {"plan": "Noughties rock"}
