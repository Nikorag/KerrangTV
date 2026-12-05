"""Song and artist requests: eligibility, matching, review queue and scheduler placement."""
import pytest

from app.audience import AudienceError

from .test_voting import timeline


def set_cfg(rig, slug="kerrang", **kw):
    rig.channels[slug].settings.update({"interaction": kw})


def req_song(rig, item_id, n=1, slug="kerrang", nick="Sam"):
    return rig.aud.request_song(slug, item_id, nick, rig.dev(n), rig.ip(n), now=rig.clock.t)


def req_artist(rig, name, n=1, slug="kerrang"):
    return rig.aud.request_artist(slug, name, "Sam", rig.dev(n), rig.ip(n), now=rig.clock.t)


def eligible(rig, slug="kerrang"):
    return rig.channels[slug].sched.eligible_videos()


def status(rig, rid):
    return rig.db.one("SELECT status FROM requests WHERE id=?", (rid,))["status"]


def watch(rig, slug="kerrang"):
    rig.channels[slug].broadcaster.clients.add(object())


def far_track(rig, slug="kerrang"):
    """An eligible track that is not about to air and whose artist is not close to the schedule."""
    ch = rig.channels[slug]
    soon = {r["item_id"] for r in timeline(rig, slug)}
    soon_artists = {r["artist"] for r in timeline(rig, slug)}
    return next(v for v in eligible(rig, slug) if v["id"] not in soon and v["artist"] not in soon_artists and ch)


def test_song_search_returns_only_eligible_tracks_with_artwork_links(rig):
    rig.db.x("UPDATE items SET title='Zebra Anthem', artist='Zed Band' WHERE id=5")
    rig.db.x("UPDATE items SET title='Zebra Hidden', artist='Zed Band', enabled=0 WHERE id=6")
    rig.db.x("UPDATE items SET title='Zebra Other', artist='Zed Band', channels='prock' WHERE id=7")
    rig.db.x("UPDATE items SET title='Zebra Ident', category='ident' WHERE id=121")
    rig.db.x("UPDATE items SET genre='punk' WHERE id IN (5,6,7)")
    rig.db.library_version += 1
    res = rig.aud.search_tracks("kerrang", "zebra")
    assert [r["title"] for r in res] == ["Zebra Anthem"]
    assert res[0]["art"] == "/api/v1/public/art/5" and res[0]["artist"] == "Zed Band"
    assert [r["title"] for r in rig.aud.search_tracks("prock", "zebra")] == ["Zebra Anthem", "Zebra Other"]
    assert rig.aud.search_tracks("kerrang", "z") == [] and rig.aud.search_tracks("kerrang", "  ") == []
    assert rig.aud.search_tracks("kerrang", "zed zebra")[0]["title"] == "Zebra Anthem"      # words match across artist and title


def test_requests_only_for_existing_eligible_content(rig):
    rig.db.x("UPDATE items SET channels='prock' WHERE id=5")
    rig.db.x("UPDATE items SET status='unavailable' WHERE id=6")
    rig.db.x("UPDATE items SET genre='ska-punk' WHERE id=7")                    # weighted 0 on Scuzz
    rig.db.x("UPDATE items SET genre='punk' WHERE id=5")
    rig.db.library_version += 1
    for item_id in (5, 6, 99999, 121):                                          # wrong channel, unavailable, unknown, an ident
        with pytest.raises(AudienceError) as e:
            req_song(rig, item_id)
        assert e.value.code == "ineligible"
    with pytest.raises(AudienceError):
        req_song(rig, 7, slug="scuzz")
    assert req_song(rig, 5, slug="prock")["status"] == "received"


def test_song_request_enters_the_review_queue_by_default(rig):
    t = eligible(rig)[0]
    r = req_song(rig, t["id"])
    assert r["artist"] == t["artist"] and status(rig, r["id"]) == "pending"
    set_cfg(rig, request_auto_approve=True)
    r2 = req_song(rig, eligible(rig)[5]["id"], n=2)
    assert status(rig, r2["id"]) == "approved"


def test_duplicate_requests_become_votes_for_the_original(rig):
    t = eligible(rig)[0]["id"]
    a = req_song(rig, t, n=1)
    rig.clock.t += 130
    b = req_song(rig, t, n=2)
    assert b["status"] == "duplicate" and status(rig, b["id"]) == "duplicate"
    rig.clock.t += 130
    with pytest.raises(AudienceError) as e:
        req_song(rig, t, n=2)                                                   # same viewer again
    assert e.value.code == "duplicate"
    with pytest.raises(AudienceError):
        req_song(rig, t, n=1)                                                   # the original requester too
    listing = rig.aud.requests("kerrang")["requests"]
    original = next(r for r in listing if r["id"] == a["id"])
    assert original["extra_votes"] == 1
    with pytest.raises(AudienceError):
        rig.aud.moderate_request(b["id"], "approve")                            # only the original is approved


def test_artist_requests_match_the_library_or_go_to_review(rig):
    rig.db.x("UPDATE items SET artist='The Bouncing Souls' WHERE id=3")
    rig.db.x("UPDATE items SET artist='Hot Water Music' WHERE id=4")
    rig.db.library_version += 1
    for typed in ("the bouncing souls", "Bouncing Souls", "BOUNCING  SOULS!", "Bouncin Souls", "hot water music"):
        r = req_artist(rig, typed, n=hash(typed) % 1000)
        assert r["matched"] in ("The Bouncing Souls", "Hot Water Music") and r["status"] in ("received", "duplicate"), typed
    miss = req_artist(rig, "Totally Unknown Band", n=900)
    assert miss["status"] == "unmatched" and miss["matched"] == ""
    assert "studio" in miss["message"]
    row = rig.db.one("SELECT status, matched_artist, artist_query FROM requests WHERE id=?", (miss["id"],))
    assert (row["status"], row["matched_artist"], row["artist_query"]) == ("unmatched", "", "Totally Unknown Band")
    set_cfg(rig, request_auto_approve=True)
    assert status(rig, req_artist(rig, "Totally Different Unknown", n=901)["id"]) == "unmatched"   # never auto-approved
    with pytest.raises(AudienceError):
        req_artist(rig, "x", n=902)


def test_admin_can_resolve_an_unmatched_artist_or_reject_and_prioritise(rig):
    rig.db.x("UPDATE items SET artist='Hot Water Music' WHERE id=4")
    rig.db.library_version += 1
    miss = req_artist(rig, "Hot Watr Muzik Band", n=5)
    assert miss["status"] == "unmatched"
    with pytest.raises(AudienceError) as e:
        rig.aud.moderate_request(miss["id"], "approve")
    assert e.value.code == "needs_artist"
    with pytest.raises(AudienceError):
        rig.aud.moderate_request(miss["id"], "approve", artist="Nobody At All")
    out = rig.aud.moderate_request(miss["id"], "approve", "admin", artist="Hot Water Music", now=rig.clock.t)
    assert out["status"] == "approved" and out["matched_artist"] == "Hot Water Music" and out["moderated_by"] == "admin"
    other = req_song(rig, eligible(rig)[9]["id"], n=6)
    assert rig.aud.moderate_request(other["id"], "reject")["status"] == "rejected"
    assert rig.aud.moderate_request(miss["id"], "prioritise")["priority"] == 1


def test_per_viewer_rate_limits_and_pending_cap(rig):
    req_song(rig, eligible(rig)[0]["id"], n=1)
    with pytest.raises(AudienceError) as e:
        req_song(rig, eligible(rig)[1]["id"], n=1)
    assert e.value.code == "rate_limited"
    set_cfg(rig, request_max_pending=2, request_cooldown_seconds=0, requests_per_hour=100)
    req_song(rig, eligible(rig)[2]["id"], n=2)
    with pytest.raises(AudienceError) as e:
        req_song(rig, eligible(rig)[3]["id"], n=3)
    assert e.value.code == "queue_full" and e.value.status == 503


def test_recently_played_tracks_cannot_be_requested(rig):
    cur, _ = rig.channels["kerrang"].sched.current(rig.clock.t)
    on_air = cur["item_id"]
    with pytest.raises(AudienceError) as e:
        req_song(rig, on_air)
    assert e.value.code == "played_recently"


def approve_and_tick(rig, rid, slug="kerrang"):
    rig.aud.moderate_request(rid, "approve", "admin", now=rig.clock.t)
    rig.aud.tick(rig.clock.t)


def test_approved_request_is_inserted_after_the_next_song_without_interrupting_anything(rig):
    watch(rig)
    t = far_track(rig)
    r = req_song(rig, t["id"])
    before = timeline(rig)
    cur, _ = rig.channels["kerrang"].sched.current(rig.clock.t)
    approve_and_tick(rig, r["id"])
    assert status(rig, r["id"]) == "scheduled"
    after = timeline(rig)
    row = next(x for x in after if x["origin"] == "request")
    idx = [x["id"] for x in after].index(row["id"])
    assert row["item_id"] == t["id"] and row["ref"] == r["id"]
    # the entry on air and the next scheduled song are exactly as they were: never earlier than 2 videos ahead
    videos_before = [x for x in after[:idx] if x["category"] == "music_video"]
    assert len(videos_before) >= 2 and after[0]["id"] == cur["id"] and after[0]["start"] == before[0]["start"]
    assert [x["id"] for x in after[:2]] == [x["id"] for x in before[:2]]
    assert all(abs(a["start"] + a["duration"] - b["start"]) < 1e-6 for a, b in zip(after, after[1:]))


def test_requests_wait_when_nobody_is_watching(rig):
    r = req_song(rig, far_track(rig)["id"])
    approve_and_tick(rig, r["id"])
    assert status(rig, r["id"]) == "approved" and not any(x["origin"] == "request" for x in timeline(rig))
    watch(rig)
    rig.aud.tick(rig.clock.t)
    assert status(rig, r["id"]) == "scheduled"


def test_requests_keep_artist_separation_and_spacing_between_audience_picks(rig):
    watch(rig)
    set_cfg(rig, request_cooldown_seconds=0, requests_per_hour=100, request_every_videos=6)
    tl = timeline(rig)
    near = next(x for x in tl[3:] if x["category"] == "music_video")            # an artist already scheduled soon
    same_artist = next(v for v in eligible(rig) if v["artist"] == near["artist"] and v["id"] != near["item_id"])
    r = req_song(rig, same_artist["id"], n=1)
    approve_and_tick(rig, r["id"])
    after = timeline(rig)
    assert status(rig, r["id"]) == "scheduled"
    vids = [x for x in after if x["category"] == "music_video"]
    k = next(i for i, x in enumerate(vids) if x["origin"] == "request")
    gap = rig.channels["kerrang"].settings["schedule"]["artist_gap"]
    window = [x["artist"] for x in vids[max(0, k - gap):k] + vids[k + 1:k + 1 + gap]]
    assert same_artist["artist"] not in window                                  # never bunched with the same artist
    # a second request cannot land within 6 videos of the first
    r2 = req_song(rig, far_track(rig)["id"], n=2)
    approve_and_tick(rig, r2["id"])
    rig.clock.t += 5
    rig.aud.tick(rig.clock.t)
    vids = [x for x in timeline(rig) if x["category"] == "music_video"]
    pos = [i for i, x in enumerate(vids) if x["origin"] == "request"]
    assert len(pos) == 2 and pos[1] - pos[0] >= 6


def test_artist_request_plays_a_track_by_that_artist(rig):
    watch(rig)
    artist = far_track(rig)["artist"]
    r = req_artist(rig, artist)
    approve_and_tick(rig, r["id"])
    row = next(x for x in timeline(rig) if x["origin"] == "request")
    assert row["artist"] == artist and status(rig, r["id"]) == "scheduled"
    assert rig.db.one("SELECT placed_item FROM requests WHERE id=?", (r["id"],))["placed_item"] == row["item_id"]


def test_requests_are_per_channel(rig):
    watch(rig, "prock")
    t = far_track(rig, "prock")
    r = req_song(rig, t["id"], slug="prock")
    rig.aud.moderate_request(r["id"], "approve", "a", now=rig.clock.t)
    rig.aud.tick(rig.clock.t)
    assert any(x["origin"] == "request" for x in timeline(rig, "prock"))
    assert not any(x["origin"] == "request" for x in timeline(rig, "kerrang"))
    assert not any(x["origin"] == "request" for x in timeline(rig, "scuzz"))
    assert rig.aud.requests("kerrang")["requests"] == [] and len(rig.aud.requests("prock")["requests"]) == 1


def test_priority_decides_which_request_goes_first(rig):
    watch(rig)
    set_cfg(rig, request_cooldown_seconds=0, requests_per_hour=100)
    a = req_song(rig, far_track(rig)["id"], n=1)
    rest = [v for v in eligible(rig) if v["id"] != rig.db.one("SELECT item_id FROM requests WHERE id=?", (a["id"],))["item_id"]]
    soon = {x["artist"] for x in timeline(rig)}
    b = req_song(rig, next(v for v in rest if v["artist"] not in soon and v["artist"] != rig.db.one(
        "SELECT i.artist FROM requests r JOIN items i ON i.id=r.item_id WHERE r.id=?", (a["id"],))["artist"])["id"], n=2)
    rig.aud.moderate_request(a["id"], "approve", now=rig.clock.t)
    rig.aud.moderate_request(b["id"], "approve", now=rig.clock.t)
    rig.aud.moderate_request(b["id"], "prioritise")
    rig.aud.tick(rig.clock.t)
    assert status(rig, b["id"]) == "scheduled" and status(rig, a["id"]) == "approved"


def test_request_lifecycle_played_failed_removed_and_requeued(rig):
    watch(rig)
    sched = rig.channels["kerrang"].sched
    set_cfg(rig, request_cooldown_seconds=0, requests_per_hour=100, request_every_videos=1)
    ids = []
    taken = set()
    for n in range(4):
        t = next(v for v in eligible(rig) if v["id"] not in taken and v["id"] not in {x["item_id"] for x in timeline(rig)}
                 and v["artist"] not in {x["artist"] for x in timeline(rig)})
        taken.add(t["id"])
        r = req_song(rig, t["id"], n=n)
        approve_and_tick(rig, r["id"])
        ids.append(r["id"])
        assert status(rig, r["id"]) == "scheduled"
    rows = {rid: rig.db.one("SELECT placed_row FROM requests WHERE id=?", (rid,))["placed_row"] for rid in ids}
    tl = lambda rid: sched.rows([rows[rid]]).get(rows[rid])  # noqa: E731
    sched.mark({**tl(ids[0]), "item_id": 1}, "aired", now=rig.clock.t)
    sched.mark({**tl(ids[1]), "item_id": 1}, "failed", "boom", now=rig.clock.t)
    rig.aud.moderate_request(ids[2], "remove", "admin", now=rig.clock.t)
    rig.db.x("DELETE FROM timeline WHERE id=?", (rows[ids[3]],))              # the slot vanished (e.g. rebuild/prune)
    rig.aud.tick(rig.clock.t)
    assert status(rig, ids[0]) == "played" and status(rig, ids[1]) == "failed"
    assert status(rig, ids[2]) == "removed" and sched.rows([rows[ids[2]]]) == {}
    assert status(rig, ids[3]) in ("approved", "scheduled")                    # back in the queue (and possibly re-slotted)


def test_request_that_aired_unwatched_is_queued_again(rig):
    watch(rig)
    r = req_song(rig, far_track(rig)["id"])
    approve_and_tick(rig, r["id"])
    row = rig.db.one("SELECT placed_row FROM requests WHERE id=?", (r["id"],))["placed_row"]
    tr = rig.channels["kerrang"].sched.rows([row])[row]
    rig.channels["kerrang"].broadcaster.clients.clear()
    rig.clock.t = tr["start"] + tr["duration"] + 5
    rig.aud.tick(rig.clock.t)
    assert status(rig, r["id"]) == "approved"


def test_removing_a_scheduled_request_closes_the_gap(rig):
    watch(rig)
    r = req_song(rig, far_track(rig)["id"])
    approve_and_tick(rig, r["id"])
    n = len(timeline(rig))
    rig.aud.moderate_request(r["id"], "remove", now=rig.clock.t)
    tl = timeline(rig)
    assert not any(x["origin"] == "request" for x in tl)
    assert all(abs(a["start"] + a["duration"] - b["start"]) < 1e-6 for a, b in zip(tl, tl[1:])) and len(tl) >= n - 1


def test_request_statistics_and_history(rig):
    set_cfg(rig, request_cooldown_seconds=0, requests_per_hour=100)
    t = far_track(rig)
    req_song(rig, t["id"], n=1)
    req_song(rig, t["id"], n=2)
    req_song(rig, t["id"], n=3)
    req_artist(rig, t["artist"], n=4)
    req_artist(rig, "Nobody Known", n=5)
    s = rig.aud.stats("kerrang")
    assert s["top_songs"][0]["requests"] == 3 and s["top_songs"][0]["title"] == t["title"]
    assert s["top_artists"][0]["artist"] == t["artist"] and s["top_artists"][0]["requests"] == 4
    assert s["requests"]["unmatched"] == 1 and s["requests"]["pending"] == 2 and s["requests"]["duplicate"] == 2
    assert rig.aud.stats("scuzz")["top_songs"] == []
    hist = rig.aud.requests("kerrang")["requests"]
    assert len(hist) == 5 and hist[0]["status"] in ("pending", "unmatched")
