"""Audience voting: lifecycle, one vote per viewer, tie-breaks and exactly where the winner airs."""
import asyncio
import random

import pytest

from app.audience import Audience, AudienceError


def timeline(rig, slug="kerrang"):
    table = "timeline" if slug == "kerrang" else f"timeline_{slug}"
    return [dict(r) for r in rig.db.q(
        f"SELECT t.*, i.category, i.artist FROM {table} t JOIN items i ON i.id=t.item_id WHERE t.state='scheduled' ORDER BY t.start")]


def open_poll(rig, slug="kerrang", **kw):
    p = rig.aud.create_poll(slug, ident=False, now=rig.clock.t, **kw)
    return rig.aud.poll(p["id"])


def vote(rig, poll, pos, n, t=None):
    return rig.aud.cast_vote(poll["token"], pos, rig.dev(n), rig.ip(n), now=rig.clock.t if t is None else t)


def test_poll_offers_distinct_eligible_tracks_for_that_channel(rig):
    p = open_poll(rig)
    ch = rig.aud._choices(p["id"])
    assert len(ch) == 3 and len({c["artist"] for c in ch}) == 3
    eligible = {v["id"] for v in rig.channels["kerrang"].sched.eligible_videos()}
    assert all(c["item_id"] in eligible for c in ch)
    assert p["status"] == "open" and p["closes_at"] == rig.clock.t + 150


def test_poll_choices_respect_channel_weights_and_channel_tags(rig):
    rig.db.x("UPDATE items SET genre='metal' WHERE id<=60 AND category='music_video'")
    rig.db.x("UPDATE items SET genre='ska-punk' WHERE id>60 AND category='music_video'")      # weight 0 on Scuzz
    rig.db.x("UPDATE items SET channels='prock' WHERE id<=10")                               # P-Rock only
    rig.db.library_version += 1
    for _ in range(6):
        p = open_poll(rig, "scuzz")
        for c in rig.aud._choices(p["id"]):
            it = rig.db.item(c["item_id"])
            assert it["genre"] == "metal" and it["channels"] in ("", "scuzz") and it["id"] > 10
        rig.aud.close_poll(p["id"], now=rig.clock.t)


def test_only_one_active_poll_per_channel_but_channels_are_independent(rig):
    open_poll(rig)
    with pytest.raises(AudienceError) as e:
        open_poll(rig)
    assert e.value.code == "poll_active"
    other = open_poll(rig, "prock")
    assert other["channel"] == "prock"


def test_one_vote_per_device_and_duplicates_are_rejected(rig):
    p = open_poll(rig)
    assert vote(rig, p, 2, 1)["voted"] == 2
    with pytest.raises(AudienceError) as e:
        vote(rig, p, 3, 1)                                                  # same device, different choice
    assert e.value.code == "already_voted" and e.value.extra["voted"] == 2
    assert rig.db.one("SELECT COUNT(*) c FROM poll_votes")["c"] == 1
    vote(rig, p, 3, 2)
    assert [c["votes"] for c in rig.aud.tally(p["id"])] == [0, 1, 1]


def test_invalid_choice_and_network_cap(rig):
    p = open_poll(rig)
    with pytest.raises(AudienceError) as e:
        vote(rig, p, 9, 1)
    assert e.value.code == "bad_choice"
    cap = rig.channels["kerrang"].settings["interaction"]["votes_per_network"]
    for n in range(cap):
        rig.aud.cast_vote(p["token"], 1, rig.dev(100 + n), rig.ip(1), now=rig.clock.t)
    with pytest.raises(AudienceError) as e:
        rig.aud.cast_vote(p["token"], 1, rig.dev(999), rig.ip(1), now=rig.clock.t)
    assert e.value.code == "network_limit"
    rig.aud.cast_vote(p["token"], 1, rig.dev(999), rig.ip(2), now=rig.clock.t)       # another network is fine


def test_expired_and_unknown_polls_reject_votes(rig):
    p = open_poll(rig)
    with pytest.raises(AudienceError) as e:
        vote(rig, p, 1, 1, t=p["closes_at"] + 1)
    assert e.value.code == "closed"
    with pytest.raises(AudienceError) as e:
        rig.aud.cast_vote("nope", 1, rig.dev(1), rig.ip(1))
    assert e.value.status == 404
    rig.clock.t = p["closes_at"] + 1
    rig.aud.tick(rig.clock.t)
    assert rig.aud.poll(p["id"])["status"] == "closed"
    with pytest.raises(AudienceError) as e:
        vote(rig, p, 1, 5)
    assert e.value.code == "closed"


def test_votes_are_isolated_between_channels(rig):
    a, b = open_poll(rig), open_poll(rig, "scuzz")
    vote(rig, a, 1, 1)
    assert rig.aud.tally(b["id"]) and all(c["votes"] == 0 for c in rig.aud.tally(b["id"]))
    assert rig.aud.poll_public(a)["channel"]["slug"] == "kerrang" and rig.aud.poll_public(b)["channel"]["slug"] == "scuzz"


def test_winner_airs_right_after_the_next_scheduled_song_and_nothing_before_it_moves(rig):
    p = open_poll(rig)
    for n in range(4):
        vote(rig, p, 2, n)
    vote(rig, p, 1, 10)
    before = timeline(rig)
    cur_id = before[0]["id"]
    nxt = next(r for r in before[1:] if r["category"] == "music_video")
    winner_item = rig.aud._choices(p["id"])[1]["item_id"]
    rig.clock.t = p["closes_at"] + 0.5
    rig.aud.tick(rig.clock.t)
    done = rig.aud.poll(p["id"])
    assert done["status"] == "closed" and done["outcome"] == "queued" and done["total_votes"] == 5
    after = timeline(rig)
    assert after[0]["id"] != 0 and [r["id"] for r in after if r["start"] <= nxt["start"]] == \
        [r["id"] for r in before if r["start"] <= nxt["start"]]                 # everything up to and including "next" unchanged
    i = [r["id"] for r in after].index(nxt["id"])
    assert after[i + 1]["origin"] == "vote" and after[i + 1]["item_id"] == winner_item
    assert after[i + 1]["start"] == pytest.approx(nxt["start"] + nxt["duration"])
    assert all(abs(a["start"] + a["duration"] - b["start"]) < 1e-6 for a, b in zip(after, after[1:]))   # still contiguous
    assert done["winner_row"] == after[i + 1]["id"]
    del cur_id


def test_the_winner_never_interrupts_the_song_on_air(rig):
    """Closing mid-song: the current row keeps its exact start and length."""
    p = open_poll(rig)
    vote(rig, p, 1, 1)
    rig.clock.t = p["closes_at"] + 0.5
    cur, _ = rig.channels["kerrang"].sched.current(rig.clock.t)
    snap = (cur["id"], cur["start"], cur["duration"])
    rig.aud.tick(rig.clock.t)
    cur2, _ = rig.channels["kerrang"].sched.current(rig.clock.t)
    assert (cur2["id"], cur2["start"], cur2["duration"]) == snap


def test_tie_goes_to_the_choice_that_reached_the_count_first_then_lowest_position(rig):
    p = open_poll(rig)
    t = rig.clock.t
    vote(rig, p, 3, 1, t + 1); vote(rig, p, 2, 2, t + 2)                    # 1 each: choice 3 got there first
    vote(rig, p, 2, 3, t + 3); vote(rig, p, 3, 4, t + 4)                    # 2 each: choice 3 reached 2 at t+4, choice 2 at t+3
    rig.aud.close_poll(p["id"], now=t + 10)
    done = rig.aud.poll(p["id"])
    win = rig.db.one("SELECT position FROM poll_choices WHERE id=?", (done["winner_choice"],))["position"]
    assert win == 2                                                          # choice 2 reached two votes first
    # identical timestamps fall back to the lowest position
    q = open_poll(rig, "prock")
    vote(rig, q, 3, 5, t + 1); vote(rig, q, 1, 6, t + 1)
    rig.aud.close_poll(q["id"], now=t + 10)
    assert rig.db.one("SELECT position FROM poll_choices WHERE id=?", (rig.aud.poll(q["id"])["winner_choice"],))["position"] == 1


def test_zero_votes_and_below_threshold_queue_nothing(rig):
    p = open_poll(rig)
    before = timeline(rig)
    rig.aud.close_poll(p["id"], now=rig.clock.t + 150)
    d = rig.aud.poll(p["id"])
    assert d["outcome"] == "no_votes" and d["winner_choice"] is None and d["winner_row"] is None
    assert [r["id"] for r in timeline(rig)] == [r["id"] for r in before]
    q = open_poll(rig, min_votes=3)
    vote(rig, q, 1, 1); vote(rig, q, 1, 2)
    rig.aud.close_poll(q["id"], now=rig.clock.t + 150)
    assert rig.aud.poll(q["id"])["outcome"] == "below_threshold" and not any(r["origin"] == "vote" for r in timeline(rig))


def test_winner_that_is_about_to_play_is_not_repeated(rig):
    p = open_poll(rig)
    next_vid = next(r for r in timeline(rig)[1:] if r["category"] == "music_video")["item_id"]
    rig.db.x("UPDATE poll_choices SET item_id=? WHERE poll_id=? AND position=1", (next_vid, p["id"]))
    vote(rig, p, 1, 1)
    rig.aud.close_poll(p["id"], now=rig.clock.t + 1)
    assert rig.aud.poll(p["id"])["outcome"] == "already_scheduled" and not any(r["origin"] == "vote" for r in timeline(rig))


def test_unavailable_winner_yields_to_the_runner_up(rig):
    p = open_poll(rig)
    ch = rig.aud._choices(p["id"])
    vote(rig, p, 1, 1); vote(rig, p, 1, 2); vote(rig, p, 2, 3)
    rig.db.x("UPDATE items SET status='unavailable' WHERE id=?", (ch[0]["item_id"],))
    rig.db.library_version += 1
    rig.aud.close_poll(p["id"], now=rig.clock.t + 1)
    done = rig.aud.poll(p["id"])
    assert done["outcome"] == "queued"
    assert rig.db.one("SELECT item_id FROM timeline WHERE id=?", (done["winner_row"],))["item_id"] == ch[1]["item_id"]


def test_poll_with_ident_opens_when_the_ident_starts_and_closes_on_its_deadline(rig):
    sched = rig.channels["kerrang"].sched
    p = rig.aud.create_poll("kerrang", ident=True, now=rig.clock.t)
    assert p["status"] == "scheduled" and p["ident_id"]
    row = sched.rows([p["ident_id"]])[p["ident_id"]]
    assert row["origin"] == "vote_ident" and row["duration"] == 20
    with pytest.raises(AudienceError) as e:
        vote(rig, p, 1, 1)
    assert e.value.code == "not_open"
    rig.aud.tick(row["start"] - 1)
    assert rig.aud.poll(p["id"])["status"] == "scheduled"
    rig.clock.t = row["start"] + 1
    rig.aud.tick(rig.clock.t)
    d = rig.aud.poll(p["id"])
    assert d["status"] == "open" and d["closes_at"] == pytest.approx(row["start"] + 150)
    vote(rig, d, 3, 1)
    rig.aud.tick(d["closes_at"] + 1)
    assert rig.aud.poll(p["id"])["status"] == "closed"


def test_ident_that_never_airs_cancels_the_poll(rig):
    p = rig.aud.create_poll("kerrang", ident=True, now=rig.clock.t)
    rig.channels["kerrang"].sched.mark({"id": p["ident_id"], "start": rig.clock.t, "duration": 20, "item_id": 1}, "failed", "x")
    rig.aud.tick(rig.clock.t + 1)
    assert rig.aud.poll(p["id"])["status"] == "cancelled" and rig.aud.active_poll("kerrang") is None


def test_restart_between_close_and_placement_still_places_the_winner(rig):
    p = open_poll(rig)
    vote(rig, p, 2, 1)
    # simulate a crash right after the poll was closed with a winner but before it was queued
    t = rig.aud.tally(p["id"])
    rig.db.x("UPDATE polls SET status='closed', closed_at=?, total_votes=1, winner_choice=?, outcome='' WHERE id=?",
             (rig.clock.t, t[1]["id"], p["id"]))
    rig.aud.tick(rig.clock.t)
    assert rig.aud.poll(p["id"])["outcome"] == "queued"
    rig.aud.tick(rig.clock.t + 1)                                            # and a second tick does not queue it twice
    assert sum(r["origin"] == "vote" for r in timeline(rig)) == 1


def test_open_poll_survives_a_restart_and_closes_by_stored_deadline(rig, tmp_path):
    p = open_poll(rig)
    vote(rig, p, 1, 1)
    again = Audience(rig.db, rig.cfg, rig.base, rig.channels, rig.aud.auth, rig.aud.limiter, rig.clock, random.Random(1))
    rig.clock.t = p["closes_at"] + 5
    again.tick(rig.clock.t)
    assert again.poll(p["id"])["status"] == "closed" and again.poll(p["id"])["total_votes"] == 1


def test_automatic_polls_follow_the_gap_config_and_need_viewers_and_a_public_url(rig):
    ch = rig.channels["kerrang"]
    rig.base_cfg = ch.settings.update({"interaction": {"vote_min_gap_minutes": 10, "vote_max_gap_minutes": 20}})
    rig.aud.tick(rig.clock.t)                                               # first tick only schedules the first poll
    nxt = rig.aud.next_poll_at("kerrang")
    assert 10 * 60 <= nxt - rig.clock.t <= 20 * 60 and rig.aud.active_poll("kerrang") is None
    rig.clock.t = nxt + 1
    rig.aud.tick(rig.clock.t)
    assert rig.aud.active_poll("kerrang") is None                           # nobody is watching: no poll
    ch.broadcaster.clients.add(object())
    rig.aud.tick(rig.clock.t)
    poll = rig.aud.active_poll("kerrang")
    assert poll and poll["source"] == "auto" and poll["ident_id"]
    assert 10 * 60 <= rig.aud.next_poll_at("kerrang") - rig.clock.t <= 20 * 60
    # per-channel switch and URL requirement
    rig.clock.t += 30 * 60
    rig.aud.cancel_poll(poll["id"], rig.clock.t)
    ch.settings.update({"interaction": {"vote_enabled": False}})
    rig.aud.tick(rig.clock.t)
    assert rig.aud.active_poll("kerrang") is None
    ch.settings.update({"interaction": {"vote_enabled": True}})
    rig.cfg.audience_public_url = ""
    assert rig.aud.base_url() is None
    rig.aud.tick(rig.clock.t)
    assert rig.aud.active_poll("kerrang") is None


def test_tracks_are_not_offered_again_in_following_polls(rig):
    seen = set()
    for _ in range(4):
        p = open_poll(rig)
        ids = {c["item_id"] for c in rig.aud._choices(p["id"])}
        assert not (ids & seen)
        seen |= ids
        rig.aud.close_poll(p["id"], now=rig.clock.t)


def test_manual_poll_with_chosen_tracks_and_ineligible_tracks_refused(rig):
    elig = [v["id"] for v in rig.channels["kerrang"].sched.eligible_videos()][:3]
    p = rig.aud.create_poll("kerrang", ident=False, item_ids=elig, now=rig.clock.t)
    assert [c["item_id"] for c in rig.aud._choices(p["id"])] == elig
    rig.aud.cancel_poll(p["id"])
    inter = rig.db.one("SELECT id FROM items WHERE category='ident'")["id"]
    with pytest.raises(AudienceError):
        rig.aud.create_poll("kerrang", ident=False, item_ids=[elig[0], inter], now=rig.clock.t)


def test_results_visible_only_after_close_and_only_if_enabled(rig):
    p = open_poll(rig)
    vote(rig, p, 1, 1)
    assert "results" not in rig.aud.poll_public(rig.aud.poll(p["id"]), rig.dev(1))
    assert rig.aud.poll_public(rig.aud.poll(p["id"]), rig.dev(1))["voted"] == 1
    rig.aud.close_poll(p["id"], now=rig.clock.t + 1)
    pub = rig.aud.poll_public(rig.aud.poll(p["id"]), rig.dev(1))
    assert pub["results"][0]["votes"] == 1 and pub["results"][0]["winner"] is True
    q = open_poll(rig, "scuzz", show_results=False)
    vote(rig, q, 1, 1)
    rig.aud.close_poll(q["id"], now=rig.clock.t + 1)
    assert "results" not in rig.aud.poll_public(rig.aud.poll(q["id"]))


async def test_concurrent_votes_from_one_device_count_once(rig):
    p = open_poll(rig)

    async def go(pos):
        await asyncio.sleep(0)
        try:
            return vote(rig, p, pos, 1)
        except AudienceError as e:
            return e.code
    res = await asyncio.gather(*(go(1 + i % 3) for i in range(30)))
    assert sum(isinstance(r, dict) for r in res) == 1 and res.count("already_voted") == 29
    assert rig.db.one("SELECT COUNT(*) c FROM poll_votes")["c"] == 1


def test_rebuild_keeps_the_promised_winner_and_ident(rig):
    p = open_poll(rig)
    vote(rig, p, 1, 1)
    rig.aud.close_poll(p["id"], now=rig.clock.t + 1)
    assert any(r["origin"] == "vote" for r in timeline(rig))
    rig.channels["kerrang"].sched.rebuild()
    tl = timeline(rig)
    assert sum(r["origin"] == "vote" for r in tl) == 1
    assert all(abs(a["start"] + a["duration"] - b["start"]) < 1e-6 for a, b in zip(tl, tl[1:]))
