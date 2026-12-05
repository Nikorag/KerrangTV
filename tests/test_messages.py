"""Text-in messages: validation, safety, moderation and what reaches the on-air ticker."""
import pytest

from app.audience import AudienceError
from app.textutil import clean_text, ticker_text


def send(rig, body="Hello from Leeds", nick="Sam", n=1, slug="kerrang", t=None):
    return rig.aud.submit_message(slug, nick, body, rig.dev(n), rig.ip(n), now=rig.clock.t if t is None else t)


def settle(rig, seconds=3600):
    rig.clock.t += seconds


def set_cfg(rig, slug="kerrang", **kw):
    rig.channels[slug].settings.update({"interaction": kw})


def test_message_is_held_for_moderation_by_default_and_not_shown(rig):
    m = send(rig)
    assert m["moderated"] is True
    row = rig.db.one("SELECT status FROM messages WHERE id=?", (m["id"],))
    assert row["status"] == "pending"
    settle(rig, 600)
    assert rig.aud.claim_ticker("kerrang", rig.clock.t) == []


def test_approved_message_reaches_the_ticker_rejected_and_deleted_never_do(rig):
    ids = [send(rig, f"message number {i}", n=i)["id"] for i in range(3)]
    settle(rig, 120)                                                   # past each viewer's cooldown and the min age
    rig.aud.moderate([ids[0]], "approved", "admin", rig.clock.t)
    rig.aud.moderate([ids[1]], "rejected", "admin", rig.clock.t)
    rig.aud.moderate([ids[2]], "approved", "admin", rig.clock.t)
    rig.aud.moderate([ids[2]], "deleted", "admin", rig.clock.t)
    settle(rig, 60)
    got = rig.aud.claim_ticker("kerrang", rig.clock.t)
    assert [m["id"] for m in got] == [ids[0]]


def test_auto_approve_is_per_channel_and_profanity_still_holds(rig):
    set_cfg(rig, "scuzz", auto_approve=True)
    a = send(rig, "Slipknot forever", slug="scuzz")
    b = send(rig, "this is some shit", slug="scuzz", n=2)
    c = send(rig, "Slipknot forever", n=3)                             # kerrang keeps manual moderation
    st = lambda m: rig.db.one("SELECT status, flagged FROM messages WHERE id=?", (m["id"],))  # noqa: E731
    assert st(a)["status"] == "approved" and not a["moderated"]
    assert st(b)["status"] == "pending" and st(b)["flagged"] == 1      # flagged: a human decides even with auto-approve
    assert st(c)["status"] == "pending"


def test_profanity_actions_mask_and_reject(rig):
    set_cfg(rig, profanity_action="mask")
    m = send(rig, "what the fuck is this")
    assert "fuck" not in m["body"].lower() and "****" in m["body"]
    set_cfg(rig, profanity_action="reject")
    with pytest.raises(AudienceError) as e:
        send(rig, "you absolute wanker", n=2)
    assert e.value.code == "profanity"
    set_cfg(rig, profanity_filter=False)
    send(rig, "you absolute wanker", n=3)                              # filter off: only moderation remains


def test_extra_blocked_words_come_from_settings(rig):
    rig.base.update({"audience": {"extra_blocked_words": ["Gnarbus"]}})
    set_cfg(rig, profanity_action="reject")
    with pytest.raises(AudienceError):
        send(rig, "hello g n a r b u s")


def test_length_and_input_validation(rig):
    limit = rig.channels["kerrang"].settings["interaction"]["message_max_chars"]
    assert limit == 160
    send(rig, "x" * 159 + "y")
    with pytest.raises(AudienceError) as e:
        send(rig, "x" * 161, n=2)
    assert e.value.code == "too_long"
    for bad in ("", "   ", "\n\t", "<b></b>", "<script></script>", "...", "​​", None, 12345 if False else "a"):
        with pytest.raises(AudienceError):
            send(rig, bad, n=3)
    set_cfg(rig, message_max_chars=40)
    with pytest.raises(AudienceError):
        send(rig, "y" * 41, n=4)


def test_html_and_script_injection_is_stripped_to_plain_text(rig):
    m = send(rig, "<script>alert(1)</script>Rock on <b>loud</b> <img src=x onerror=alert(2)> <3", nick="<i>Dave</i><script>")
    assert "<" not in m["body"].replace("<3", "") and "script" not in m["body"].lower().replace("alert", "")
    assert m["body"] == "alert(1)Rock on loud <3" and m["nick"] == "Dave"
    assert clean_text("a\x00b‮evil​", 20) == "abevil"        # control and bidi characters are removed
    # ffmpeg expansion sequences and path tricks are inert text (and the ticker reads them with expansion off)
    m = send(rig, "%{pts} \\x41 ${HOME} ' : ,", n=2)
    assert "%{pts}" in m["body"] and ticker_text(m["body"]).startswith("%{pts}")


def test_non_latin_text_is_transliterated_for_the_on_air_font():
    assert ticker_text("Café über — “ok” 日本") == 'Cafe uber - "ok"'
    assert ticker_text("日本") == ""


def test_unprintable_only_messages_are_refused(rig):
    with pytest.raises(AudienceError) as e:
        send(rig, "日本語")
    assert e.value.code == "unprintable"


def test_cooldown_and_hourly_limit_per_viewer(rig):
    send(rig, "first message")
    with pytest.raises(AudienceError) as e:
        send(rig, "second message")
    assert e.value.code == "rate_limited" and e.value.status == 429 and 0 < e.value.retry_after <= 60
    settle(rig, 61)
    send(rig, "second message")
    for i in range(4):
        settle(rig, 61)
        send(rig, f"message {i + 3}")
    settle(rig, 61)
    with pytest.raises(AudienceError) as e:                            # 6 per hour reached
        send(rig, "one too many")
    assert e.value.code == "rate_limited"
    settle(rig, 3600)
    send(rig, "an hour later")


def test_network_wide_limit_stops_one_address_cycling_devices(rig):
    set_cfg(rig, message_cooldown_seconds=0, messages_per_hour=2)      # 4x per address = 8
    for n in range(8):
        rig.aud.submit_message("kerrang", "x", f"unique text {n}", rig.dev(n), rig.ip(5), now=rig.clock.t)
    with pytest.raises(AudienceError) as e:
        rig.aud.submit_message("kerrang", "x", "unique text 99", rig.dev(99), rig.ip(5), now=rig.clock.t)
    assert e.value.code == "rate_limited"
    rig.aud.submit_message("kerrang", "x", "unique text 99", rig.dev(99), rig.ip(6), now=rig.clock.t)


def test_rejected_input_does_not_burn_the_viewers_rate_limit(rig):
    with pytest.raises(AudienceError):
        send(rig, "")
    send(rig, "this one is fine")


def test_duplicates_are_detected_ignoring_case_spacing_and_punctuation(rig):
    set_cfg(rig, message_cooldown_seconds=0)
    send(rig, "Kerrang rules!!")
    with pytest.raises(AudienceError) as e:
        send(rig, "  kerrang   RULES ", n=2)
    assert e.value.code == "duplicate"
    send(rig, "Kerrang rules!!", slug="prock", n=3)                   # another channel is separate
    settle(rig, 3601)
    send(rig, "Kerrang rules!!", n=4)                                  # outside the window


def test_blocked_nickname_is_silently_rejected_and_pending_ones_removed(rig):
    first = send(rig, "pending one", nick="Trouble Maker")
    rig.aud.block("nick", "trouble_maker!")
    assert rig.db.one("SELECT status FROM messages WHERE id=?", (first["id"],))["status"] == "rejected"
    later = send(rig, "i am back", nick="TROUBLE-maker", n=2)
    assert later["moderated"] is True                                  # sender sees nothing different
    assert rig.db.one("SELECT status, reason FROM messages WHERE id=?", (later["id"],))["reason"] == "blocked"
    settle(rig, 600)
    assert rig.aud.claim_ticker("kerrang", rig.clock.t) == []
    bid = rig.aud.blocks()[0]["id"]
    rig.aud.unblock(bid)
    assert send(rig, "now allowed", nick="Trouble Maker", n=3)["id"]


def test_block_device_from_a_message(rig):
    m = send(rig, "spammy", n=7)
    rig.aud.block_message_sender(m["id"], "device")
    settle(rig, 120)
    later = send(rig, "more spam", n=7)
    assert rig.db.one("SELECT reason FROM messages WHERE id=?", (later["id"],))["reason"] == "blocked"


def test_messages_stay_on_their_own_channel(rig):
    set_cfg(rig, "scuzz", auto_approve=True, ticker_min_age=0)
    set_cfg(rig, auto_approve=True, ticker_min_age=0)
    send(rig, "hello scuzz", slug="scuzz", n=1)
    send(rig, "hello kerrang", slug="kerrang", n=2)
    got_k = rig.aud.claim_ticker("kerrang", rig.clock.t + 1)
    got_s = rig.aud.claim_ticker("scuzz", rig.clock.t + 1)
    assert [m["body"] for m in got_k] == ["hello kerrang"] and [m["body"] for m in got_s] == ["hello scuzz"]
    assert rig.aud.claim_ticker("prock", rig.clock.t + 1) == []


def test_ticker_respects_min_age_ttl_display_count_and_does_not_repeat_straight_away(rig):
    set_cfg(rig, auto_approve=True, message_cooldown_seconds=0, ticker_min_age=30, ticker_max_displays=2,
            ticker_ttl_minutes=60, ticker_max_messages=2, messages_per_hour=50)
    for i in range(5):
        send(rig, f"message {i} from the crowd", n=i)
    t0 = rig.clock.t
    assert rig.aud.claim_ticker("kerrang", t0 + 10) == []              # too fresh
    a = rig.aud.claim_ticker("kerrang", t0 + 31)
    assert len(a) == 2                                                  # at most ticker_max_messages per appearance
    b = rig.aud.claim_ticker("kerrang", t0 + 32)
    assert len(b) == 2 and not {m["id"] for m in a} & {m["id"] for m in b}   # unseen ones first, no immediate repeat
    c = rig.aud.claim_ticker("kerrang", t0 + 33)
    assert len(c) == 1                                                  # only the fifth was never shown
    d = rig.aud.claim_ticker("kerrang", t0 + 33 + 130)                  # after the repeat gap, second showings
    assert len(d) == 2 and all(m["shown_count"] == 1 for m in d)
    shown = {r["id"]: r["shown_count"] for r in rig.db.q("SELECT id, shown_count FROM messages")}
    assert max(shown.values()) <= 2
    for _ in range(10):
        rig.aud.claim_ticker("kerrang", t0 + 400 + _ * 130)
    assert max(r["shown_count"] for r in rig.db.q("SELECT shown_count FROM messages")) == 2   # never beyond max_displays
    assert rig.aud.claim_ticker("kerrang", t0 + 61 * 60) == []         # expired


def test_ticker_disabled_or_text_in_disabled_shows_nothing(rig):
    set_cfg(rig, auto_approve=True, ticker_min_age=0)
    send(rig, "visible?")
    set_cfg(rig, ticker_enabled=False)
    assert rig.aud.claim_ticker("kerrang", rig.clock.t + 1) == []
    set_cfg(rig, ticker_enabled=True, messages_enabled=False)
    assert rig.aud.claim_ticker("kerrang", rig.clock.t + 1) == []
    with pytest.raises(AudienceError) as e:
        send(rig, "anyone there", n=9)
    assert e.value.status == 403


def test_ticker_every_nth_video(rig):
    set_cfg(rig, ticker_every_videos=3)
    assert [rig.aud.ticker_due("kerrang") for _ in range(6)] == [False, False, True, False, False, True]


def test_moderation_listing_and_counts(rig):
    set_cfg(rig, message_cooldown_seconds=0, messages_per_hour=50)
    ids = [send(rig, f"hello number {i}", n=i)["id"] for i in range(4)]
    rig.aud.moderate(ids[:2], "approved", "me", rig.clock.t)
    listing = rig.aud.messages("kerrang")
    assert listing["counts"] == {"pending": 2, "approved": 2}
    assert [m["status"] for m in listing["messages"]][:2] == ["pending", "pending"]      # the queue to deal with comes first
    assert rig.aud.messages("scuzz")["messages"] == []
    with pytest.raises(AudienceError):
        rig.aud.moderate(ids, "published")


def test_privacy_identifiers_are_hashed_and_expire(rig):
    m = send(rig, "privacy test")
    row = rig.db.one("SELECT ip_hash, device_hash FROM messages WHERE id=?", (m["id"],))
    assert row["ip_hash"] and "10.0.0.1" not in row["ip_hash"] and len(row["ip_hash"]) == 32
    rig.clock.t += 25 * 3600
    rig.aud.prune(rig.clock.t)
    row = rig.db.one("SELECT ip_hash, device_hash FROM messages WHERE id=?", (m["id"],))
    assert row["ip_hash"] is None and row["device_hash"] is None
    rig.clock.t += 15 * 86400
    rig.aud.prune(rig.clock.t)
    assert rig.db.one("SELECT COUNT(*) c FROM messages")["c"] == 1                  # pending is kept for review a while longer
    rig.clock.t += 8 * 86400
    rig.aud.prune(rig.clock.t)
    assert rig.db.one("SELECT COUNT(*) c FROM messages")["c"] == 0
