import random
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo

from app.scheduler import Scheduler
from app.settings import INTERSTITIAL_CATEGORIES

from .conftest import fill, populate, vid

INTER = set(INTERSTITIAL_CATEGORIES)


def contiguous(rows):
    return all(abs(a["start"] + a["duration"] - b["start"]) < 1e-3 for a, b in zip(rows, rows[1:]))


def test_empty_library_schedules_nothing(sched):
    sched.ensure()
    assert sched.current() == (None, 0.0) and sched.upcoming() == [] and sched.now_playing() is None


def test_timeline_is_contiguous_and_covers_now(db, sched, clock):
    populate(db)
    rows = fill(sched, clock, 24)
    assert len(rows) > 300 and contiguous(rows)
    entry, offset = sched.current()
    assert entry["start"] <= clock.t < entry["start"] + entry["duration"] and offset == clock.t - entry["start"]
    assert len(sched.upcoming(50)) >= 20                      # lookahead maintained


def test_no_repeat_within_window(db, sched, clock):
    populate(db)
    rows = [r for r in fill(sched, clock, 48) if r["category"] == "music_video"]
    window = sched.settings["schedule"]["repeat_minutes"] * 60
    last = {}
    for r in rows:
        if r["item_id"] in last:
            assert r["start"] - last[r["item_id"]] >= window, "video repeated too soon"
        last[r["item_id"]] = r["start"]
    assert len(last) > 200                                    # and the whole library gets used


def test_artist_diversity(db, sched, clock):
    populate(db, videos=240, artists=40)
    rows = [r for r in fill(sched, clock, 24) if r["category"] == "music_video"]
    gap = sched.settings["schedule"]["artist_gap"]
    for i, r in enumerate(rows):
        assert r["artist"] not in [p["artist"] for p in rows[max(0, i - gap):i]], f"artist repeated within {gap} items"


def test_interstitials_inserted_at_configured_frequency_never_consecutive(db, sched, clock):
    populate(db)
    rows = fill(sched, clock, 24)
    cats = [r["category"] in INTER for r in rows]
    assert not any(a and b for a, b in zip(cats, cats[1:])), "two interstitials in a row"
    runs, run = [], 0
    for is_inter in cats:
        if is_inter:
            runs.append(run)
            run = 0
        else:
            run += 1
    assert set(runs[1:]) == {3} and runs[0] == 3              # exactly every 3 videos
    inter_ids = [r["item_id"] for r in rows if r["category"] in INTER]
    assert len(set(inter_ids)) == 8                           # all interstitials rotate
    assert not any(a == b for a, b in zip(inter_ids, inter_ids[1:]))


def test_interstitial_frequency_and_bursts_configurable(db, sched, clock, settings):
    populate(db)
    settings.update({"schedule": {"interstitial_every": 0}})
    assert all(r["category"] == "music_video" for r in fill(sched, clock, 6))
    settings.update({"schedule": {"interstitial_every": 5, "interstitial_max_consecutive": 2}})
    sched.rebuild()
    rows = fill(sched, clock, 24)[-200:]
    cats = "".join("I" if r["category"] in INTER else "v" for r in rows)
    assert "III" not in cats and "II" in cats and "vvvvvv" not in cats


def test_genre_and_year_weighting(db, sched, clock, settings):
    populate(db, videos=600, artists=300)
    settings.update({"schedule": {"genre_weights": {"nu-metal": 4.0, "punk": 0.0},
                                  "year_weights": [{"from": 2005, "to": 2009, "weight": 0.25}, {"from": 0, "to": 9999, "weight": 1.0}]}})
    rows = [r for r in fill(sched, clock, 24) if r["category"] == "music_video"]
    g = Counter(r["genre"] for r in rows)
    assert g["punk"] == 0
    assert g["nu-metal"] > 2 * g["emo"]
    early, late = sum(r["year"] < 2005 for r in rows), sum(r["year"] >= 2005 for r in rows)
    assert early > 2 * late


def test_item_weight_and_zero_weight(db, sched, clock):
    populate(db, videos=240, artists=240)
    db.x("UPDATE items SET weight=0 WHERE video_id=?", (vid(0),))
    db.x("UPDATE items SET weight=3 WHERE CAST(substr(video_id,4) AS INTEGER) BETWEEN 1 AND 60")
    db.library_version += 1
    rows = [r for r in fill(sched, clock, 48) if r["category"] == "music_video"]
    heavy = {r["id"] for r in db.q("SELECT id FROM items WHERE weight=3")}
    zero = db.item_by_video(vid(0))["id"]
    plays = Counter(r["item_id"] for r in rows)
    assert plays[zero] == 0
    h = sum(plays[i] for i in heavy) / 60
    n = sum(v for k, v in plays.items() if k not in heavy) / 179
    assert h > 1.4 * n


def test_disabled_and_unavailable_items_never_scheduled(db, sched, clock):
    populate(db)
    db.x("UPDATE items SET enabled=0 WHERE id % 5 = 0")
    db.x("UPDATE items SET status='deleted' WHERE id % 5 = 1")
    db.x("UPDATE items SET status='age_restricted' WHERE id % 5 = 2")
    db.library_version += 1
    rows = fill(sched, clock, 12)
    assert rows and all(r["item_id"] % 5 in (3, 4) for r in rows)


def test_small_library_relaxes_rules_instead_of_stalling(db, sched, clock):
    populate(db, videos=3, interstitials=1, artists=1)
    rows = fill(sched, clock, 3)
    assert len(rows) > 30 and contiguous(rows)
    vids = [r["item_id"] for r in rows if r["category"] == "music_video"]
    assert not any(a == b for a, b in zip(vids, vids[1:]))    # still never back-to-back


def test_single_item_library(db, sched, clock):
    populate(db, videos=1, interstitials=0)
    assert len(fill(sched, clock, 1)) >= 15


def test_only_interstitials(db, sched, clock):
    populate(db, videos=0, interstitials=3)
    assert len(fill(sched, clock, 0.2)) >= 20


def test_themed_block_restricts_pool_in_channel_timezone(db, sched, clock, settings):
    populate(db)
    settings.update({"schedule": {"timezone": "Europe/London", "blocks": [
        {"name": "Nu-Metal Hour", "enabled": True, "days": [4], "start": "21:00", "end": "22:00", "genres": ["nu-metal"]}]}})
    tz = ZoneInfo("Europe/London")
    clock.t = datetime(2025, 7, 4, 18, 0, tzinfo=tz).timestamp()     # a Friday, BST (UTC+1)
    rows = fill(sched, clock, 6)
    in_block = [r for r in rows if r["category"] == "music_video"
                and datetime.fromtimestamp(r["start"], tz).hour == 21 and datetime.fromtimestamp(r["start"], tz).weekday() == 4]
    outside = [r for r in rows if r["category"] == "music_video" and datetime.fromtimestamp(r["start"], tz).hour in (19, 22)]
    assert len(in_block) >= 8 and all(r["genre"] == "nu-metal" for r in in_block)
    assert len({r["genre"] for r in outside}) > 2
    assert sched.active_block(datetime(2025, 7, 4, 21, 30, tzinfo=tz).timestamp())["name"] == "Nu-Metal Hour"
    assert sched.active_block(datetime(2025, 7, 5, 21, 30, tzinfo=tz).timestamp()) is None


def test_block_wrapping_midnight(db, sched, settings):
    settings.update({"schedule": {"timezone": "UTC", "blocks": [
        {"name": "Late", "enabled": True, "days": [5], "start": "23:00", "end": "01:00", "genres": ["metal"]}]}})
    utc = ZoneInfo("UTC")
    assert sched.active_block(datetime(2025, 7, 5, 23, 30, tzinfo=utc).timestamp())            # Saturday night
    assert sched.active_block(datetime(2025, 7, 6, 0, 30, tzinfo=utc).timestamp())             # ...into Sunday
    assert not sched.active_block(datetime(2025, 7, 5, 0, 30, tzinfo=utc).timestamp())         # not Friday night
    assert not sched.active_block(datetime(2025, 7, 6, 1, 0, tzinfo=utc).timestamp())


def test_restart_recovers_same_position(db, settings, clock):
    populate(db)
    s1 = Scheduler(db, settings, rng=random.Random(1), clock=clock)
    s1.ensure()
    clock.t += 1000
    before, off1 = s1.current()
    upcoming = [u["id"] for u in s1.upcoming(10)]
    # "restart": a brand new scheduler (different RNG state) over the same database
    clock.t += 30
    s2 = Scheduler(db, settings, rng=random.Random(999), clock=clock)
    after, off2 = s2.current()
    if after["id"] == before["id"]:
        assert abs(off2 - off1 - 30) < 1e-6
    else:
        assert after["id"] == upcoming[0]
    assert [u["id"] for u in s2.upcoming(10)][-5:] == upcoming[-5:] or after["id"] == upcoming[0]


def test_long_downtime_restarts_timeline_at_now(db, sched, clock):
    populate(db)
    sched.ensure()
    clock.t += 5 * 86400                                      # server was off for five days
    entry, offset = sched.current()
    assert entry and offset < 1.0 and entry["start"] == clock.t
    assert contiguous([dict(r) for r in db.q("SELECT * FROM timeline WHERE start>=? ORDER BY start", (clock.t,))])


def test_clock_jumping_backwards_recovers(db, sched, clock):
    populate(db)
    fill(sched, clock, 2)
    clock.t -= 10 * 86400                                     # clock reset / wrong RTC
    entry, _ = sched.current()
    assert entry and entry["start"] == clock.t
    assert db.one("SELECT COUNT(*) c FROM timeline WHERE state='scheduled' AND start>?", (clock.t + 86400,))["c"] == 0
    assert len(sched.upcoming(50)) >= 19


def test_failed_item_gives_time_back_and_schedule_moves_up(db, sched, clock):
    populate(db)
    sched.ensure()
    entry, _ = sched.current()
    nxt = sched.next_after(entry)
    clock.t += 5
    sched.mark(entry, "failed", "boom")
    cur, off = sched.current()
    assert cur["id"] == nxt["id"] and off == 0 and cur["start"] == clock.t
    hist = sched.history(5)
    assert hist[0]["state"] == "failed" and hist[0]["note"] == "boom" and abs(hist[0]["duration"] - 5) < 1e-6
    rows = [dict(r) for r in db.q("SELECT * FROM timeline WHERE state='scheduled' ORDER BY start")]
    assert contiguous(rows)


def test_anchor_pins_timeline_to_real_playback(db, sched, clock):
    populate(db)
    sched.ensure()
    entry, _ = sched.current()
    nxt = sched.next_after(entry)
    late = nxt["start"] + 7.5                                 # previous item actually ended 7.5s late
    sched.anchor(nxt, late)
    rows = [dict(r) for r in db.q("SELECT * FROM timeline ORDER BY start")]
    assert contiguous(rows) and rows[1]["id"] == nxt["id"] and rows[1]["start"] == late
    assert abs(rows[0]["duration"] - (entry["duration"] + 7.5)) < 1e-6


def test_set_duration_fixes_wrong_metadata(db, sched, clock):
    populate(db)
    sched.ensure()
    entry, _ = sched.current()
    sched.set_duration(entry, entry["duration"] + 60)
    assert contiguous([dict(r) for r in db.q("SELECT * FROM timeline ORDER BY start")])


def test_drop_item_removes_future_airings(db, sched, clock):
    populate(db, videos=6, interstitials=0, artists=6)
    sched.ensure()
    victim = sched.upcoming(3)[2]["item_id"]
    db.update_item(victim, enabled=0)
    sched.drop_item(victim)
    up = sched.upcoming(100)
    assert victim not in [u["item_id"] for u in up] and len(up) >= 20
    assert contiguous([dict(r) for r in db.q("SELECT * FROM timeline ORDER BY start")])


def test_skip_and_rebuild(db, sched, clock):
    populate(db)
    sched.ensure()
    clock.t += 30
    first, _ = sched.current()
    assert sched.skip_current()
    second, off = sched.current()
    assert second["id"] != first["id"] and off == 0
    sched.rebuild()
    again, _ = sched.current()
    assert again["id"] == second["id"]                         # what is on air survives a re-plan
    assert len(sched.upcoming(50)) >= 20


def test_history_and_play_counts(db, sched, clock):
    populate(db)
    sched.ensure()
    e, _ = sched.current()
    sched.mark(e, "aired")
    clock.t += e["duration"] + 1
    h = sched.history(10)
    assert h[0]["id"] == e["id"] and h[0]["state"] == "aired" and h[0]["title"]
    assert db.item(e["item_id"])["play_count"] == 1
    clock.t += 30 * 86400
    sched.prune(keep_days=14)
    assert db.one("SELECT COUNT(*) c FROM timeline WHERE start<?", (clock.t - 15 * 86400,))["c"] == 0


def test_anchor_after_skip_does_not_stretch_earlier_history(db, sched, clock):
    populate(db)
    sched.ensure()
    first, _ = sched.current()
    sched.mark(first, "aired")
    second = sched.next_after(first)
    clock.t = second["start"]
    sched.anchor(second, clock.t)
    clock.t += 90
    sched.mark(second, "skipped", "skipped")                 # skipped 90s in
    third = sched.next_after(second)
    sched.anchor(third, clock.t)
    rows = {r["id"]: dict(r) for r in db.q("SELECT * FROM timeline")}
    assert abs(rows[first["id"]]["duration"] - first["duration"]) < 1e-6      # untouched
    assert abs(rows[second["id"]]["duration"] - 90) < 1e-6
    assert rows[third["id"]]["start"] == clock.t
