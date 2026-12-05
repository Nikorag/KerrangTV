import asyncio
import json
from pathlib import Path

import pytest

from app.library import IngestError, parse_duration, parse_manifest

from .conftest import vid

SEED = Path(__file__).resolve().parent.parent / "app" / "seed" / "library.json"


async def wait(job, timeout=10):
    for _ in range(int(timeout * 50)):
        if job["finished"]:
            return job
        await asyncio.sleep(0.02)
    raise AssertionError(f"job did not finish: {job}")


async def test_add_single_url_extracts_metadata(lib, fake, db):
    v = fake.add(1, title="Feeder - Buck Rogers (Official Video)", duration=193)
    item, res = await lib.add_youtube(f"https://www.youtube.com/watch?v={v}", {"genre": "alt-rock"})
    assert res == "added"
    assert (item["artist"], item["title"], item["duration"], item["genre"]) == ("Feeder", "Buck Rogers", 193, "alt-rock")
    assert item["status"] == "ok" and item["category"] == "music_video" and item["last_checked"]
    assert item["thumbnail"].startswith("https://i.ytimg.com/vi/") and item["year"] == 2009 and item["weight"] == 1.0


async def test_duplicates_are_detected_across_url_forms(lib, fake, db):
    v = fake.add(1)
    await lib.add_youtube(f"https://www.youtube.com/watch?v={v}")
    for form in (f"https://youtu.be/{v}", f"https://www.youtube.com/embed/{v}", v, f"https://music.youtube.com/watch?v={v}&list=PLabcdefghijk"):
        _, res = await lib.add_youtube(form)
        assert res == "duplicate"
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == 1


@pytest.mark.parametrize("bad", ["", "hello", "https://vimeo.com/1", "https://www.youtube.com/watch?v=tooshort"])
async def test_invalid_urls_rejected(lib, bad):
    with pytest.raises(IngestError):
        await lib.add_youtube(bad)


async def test_unavailable_video_rejected_on_add_but_transient_errors_kept(lib, fake, db):
    fake.fail[vid(1)] = "ERROR: [youtube] x: Private video"
    with pytest.raises(IngestError, match="private"):
        await lib.add_youtube(vid(1))
    assert db.one("SELECT COUNT(*) c FROM items")["c"] == 0
    fake.fail[vid(2)] = "ERROR: Unable to download webpage: timed out"
    item, res = await lib.add_youtube(vid(2))            # network down: keep it, validate later
    assert res == "added" and item["status"] == "unchecked" and item["duration"] == 0


async def test_import_url_list_mixed(lib, fake, db):
    a, b = fake.add(1), fake.add(2)
    fake.fail[vid(3)] = "ERROR: [youtube] x: Video unavailable"
    text = f"https://youtu.be/{a}\nhttps://www.youtube.com/watch?v={b}, https://youtu.be/{a}\nnot-a-url\n{vid(3)}"
    job = await wait(lib.import_urls(text, {"category": "promo"}))
    assert (job["added"], job["duplicates"], len(job["errors"])) == (2, 1, 2)
    assert {r["category"] for r in db.q("SELECT category FROM items")} == {"promo"}


async def test_import_playlist(lib, fake, db):
    fake.playlists["PLtestplaylist00001"] = [
        {"id": vid(n), "title": f"Band {n} - Tune {n} (Official Video)", "channel": f"Band{n}", "duration": 180 + n} for n in range(30)
    ] + [{"id": vid(5), "title": "dup", "duration": 1}, None]
    job = await wait(lib.import_playlist("https://www.youtube.com/playlist?list=PLtestplaylist00001", {"genre": "emo"}))
    assert (job["added"], job["duplicates"], job["errors"]) == (30, 1, [])
    row = db.item_by_video(vid(3))
    assert (row["artist"], row["title"], row["duration"], row["genre"], row["status"]) == ("Band 3", "Tune 3", 183, "emo", "unchecked")
    assert len(fake.calls) == 1                           # one flat playlist request, not one per video
    with pytest.raises(IngestError):
        lib.import_playlist("https://www.youtube.com/watch?v=" + vid(1))


async def test_import_manifest_csv_and_json(lib, fake, db):
    fake.add(50, title="Lookup Band - Looked Up", duration=222)
    csv_text = ("url,artist,title,year,genre,category,weight,duration\n"
                f"https://youtu.be/{vid(1)},Korn,Here to Stay,2002,nu-metal,music_video,2,4:30\n"
                f"{vid(2)},Kerrang,Ident one,,,ident,,12\n"
                f"https://youtu.be/{vid(50)},,,,,,,\n"
                "garbage,,,,,,,\n")
    job = await wait(lib.import_manifest(csv_text))
    assert (job["added"], len(job["errors"])) == (3, 1) and "row 4" in job["errors"][0]
    korn = db.item_by_video(vid(1))
    assert (korn["artist"], korn["duration"], korn["weight"], korn["year"], korn["genre"]) == ("Korn", 270, 2.0, 2002, "nu-metal")
    assert db.item_by_video(vid(2))["category"] == "ident"
    assert db.item_by_video(vid(50))["title"] == "Looked Up"   # missing metadata fetched from YouTube
    js = json.dumps({"items": [{"video_id": vid(3), "artist": "A", "title": "T", "duration": 100, "category": "Station Bumper"},
                               {"video_id": vid(1), "artist": "dup", "title": "dup", "duration": 5}]})
    job = await wait(lib.import_manifest(js))
    assert (job["added"], job["duplicates"]) == (1, 1)
    assert db.item_by_video(vid(3))["category"] == "bumper"


def test_manifest_parsing_errors():
    for bad in ("", "{not json", '{"nope": 1}', "just,a,header\n"):
        with pytest.raises(IngestError):
            parse_manifest(bad)
    assert parse_duration("3:05") == 185 and parse_duration("1:00:01") == 3601 and parse_duration("abc") == 0


def test_export_roundtrip(lib, db):
    lib.add_record({"video_id": vid(1), "artist": "A", "title": "T", "duration": 100, "genre": "punk", "year": 2004})
    exported = json.dumps(lib.export())
    db.x("DELETE FROM items")
    rows = parse_manifest(exported)
    lib.add_record(rows[0])
    r = db.item_by_video(vid(1))
    assert (r["artist"], r["genre"], r["year"], r["duration"]) == ("A", "punk", 2004, 100)


def test_bundled_seed_has_200_plus_valid_unique_videos(lib, db):
    data = json.loads(SEED.read_text())
    ids = [i["video_id"] for i in data["items"]]
    assert len(ids) == len(set(ids))
    n = lib.seed(SEED)
    c = lib.counts()
    assert n == len(ids) and c["videos"] >= 200 and c["interstitials"] >= 1
    assert db.one("SELECT COUNT(*) c FROM items WHERE duration<=0 OR title='' OR artist=''")["c"] == 0
    years = [r["year"] for r in db.q("SELECT year FROM items WHERE category='music_video'")]
    assert sum(2000 <= y <= 2009 for y in years) / len(years) > 0.8     # it is a 2000s channel
    assert lib.seed(SEED) == 0                                           # idempotent


async def test_availability_check_flags_and_repairs(lib, fake, db):
    for n in range(1, 6):
        fake.add(n, duration=200)
        lib.add_record({"video_id": vid(n), "artist": f"A{n}", "title": f"T{n}", "duration": 200})
    fake.fail[vid(1)] = "ERROR: [youtube] x: Private video"
    fake.fail[vid(2)] = "ERROR: [youtube] x: Video unavailable. This video has been removed by the uploader"
    fake.fail[vid(3)] = "ERROR: [youtube] x: Sign in to confirm your age"
    fake.videos[vid(4)]["duration"] = 333                 # library metadata was wrong
    res = await lib.check_batch(None, limit=10, pause=0)
    assert res == {"checked": 5, "ok": 2, "problems": 3, "transient": 0}
    st = {r["video_id"]: r for r in db.q("SELECT * FROM items")}
    assert (st[vid(1)]["status"], st[vid(2)]["status"], st[vid(3)]["status"]) == ("private", "deleted", "age_restricted")
    assert st[vid(4)]["status"] == "ok" and st[vid(4)]["duration"] == 333
    assert all(r["last_checked"] for r in st.values())
    assert lib.counts()["unavailable"] == 3
    # a video that comes back is restored
    del fake.fail[vid(1)]
    await lib.check_batch([st[vid(1)]["id"]], pause=0)
    assert db.item_by_video(vid(1))["status"] == "ok"


async def test_rate_limiting_never_marks_videos_unavailable(lib, fake, db):
    for n in range(1, 8):
        fake.add(n)
        lib.add_record({"video_id": vid(n), "artist": "A", "title": "T", "duration": 200, "status": "ok"})
    fake.fail_all = "ERROR: [youtube] x: Sign in to confirm you’re not a bot"
    res = await lib.check_batch(None, limit=10, pause=0)
    assert res["checked"] == 0 and res["transient"] == 1             # stopped immediately
    assert db.one("SELECT COUNT(*) c FROM items WHERE status!='ok'")["c"] == 0
    assert "backing off" in (await lib.check_batch(None, limit=10, pause=0))["skipped"]
    fake.fail_all = "ERROR: Unable to download webpage: Temporary failure in name resolution"
    lib.yt.rate_limited_until = 0
    res = await lib.check_batch(None, limit=10, pause=0)             # network outage
    assert res["checked"] == 0 and res["transient"] == 3
    assert db.one("SELECT COUNT(*) c FROM items WHERE status!='ok'")["c"] == 0


async def test_local_scan(lib, db, clips, tmp_path):
    import shutil
    (lib.media_dir / "idents").mkdir(parents=True)
    (lib.media_dir / "videos").mkdir()
    shutil.copy(clips["ident"], lib.media_dir / "idents" / "Kerrang ident 2004.mp4")
    shutil.copy(clips["a"], lib.media_dir / "videos" / "Hundred Reasons - Silver.mp4")
    (lib.media_dir / "idents" / "broken.mp4").write_bytes(b"not a video")
    (lib.media_dir / "notes.txt").write_text("ignored")
    res = await lib.scan_local()
    assert res == {"added": 2, "duplicates": 0, "unreadable": 1}
    rows = {r["title"]: r for r in db.q("SELECT * FROM items")}
    assert rows["Kerrang ident 2004"]["category"] == "ident" and 1.5 < rows["Kerrang ident 2004"]["duration"] < 2.5
    assert (rows["Silver"]["artist"], rows["Silver"]["category"], rows["Silver"]["status"]) == ("Hundred Reasons", "music_video", "ok")
    assert (await lib.scan_local())["duplicates"] == 2
    (lib.media_dir / "idents" / "Kerrang ident 2004.mp4").unlink()
    assert await lib.check_item(dict(rows["Kerrang ident 2004"])) == "unavailable"
