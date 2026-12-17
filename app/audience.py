"""Audience interaction: voting polls, text-in messages and song/artist requests.

Everything here is persistent (SQLite) and driven by `tick()`, so a restart
loses nothing: polls close and are decided by their stored deadline, approved
requests wait for a slot, the ticker draws on the message table. Nothing in this
module is ever on the playback path - the streamer asks for graphics inside a
try/except and plays on regardless.
"""
from __future__ import annotations

import difflib
import logging
import random
import re
import secrets
import time
from typing import Any
from collections.abc import Callable
from urllib.parse import urlparse

from .db import IntegrityError
from .textutil import Profanity, clean_text, norm_key, ticker_text

log = logging.getLogger("audience")
VOTE_ITEM_PREFIX = "vote-ident:"
OPEN_STATES = ("pending", "unmatched", "approved", "scheduled")
LIVE_REQUEST_STATES = ("pending", "approved", "scheduled")


class AudienceError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "", retry_after: float = 0.0, **extra: Any) -> None:
        super().__init__(message)
        self.status, self.code, self.retry_after, self.extra = status, code or "error", retry_after, extra


def usable_base(url: str) -> bool:
    """A base URL a phone could reach: not loopback, not a bare Docker/Compose service name."""
    try:
        u = urlparse(url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme not in ("http", "https") or not host or host in ("localhost", "0.0.0.0", "::1") or host.startswith("127."):
        return False
    if re.fullmatch(r"[0-9.]+", host) or ":" in host:
        return True                                     # an IP address
    return "." in host                                  # single-label names are container hostnames


class Audience:
    def __init__(self, db, cfg, base_settings, channels: dict, auth, limiter,
                 clock: Callable[[], float] = time.time, rng: random.Random | None = None) -> None:
        self.db, self.cfg, self.base_settings = db, cfg, base_settings
        self.channels, self.auth, self.limiter, self.clock = channels, auth, limiter, clock
        self.rng = rng or random.Random()
        self._prof: tuple[tuple[str, ...], Profanity] | None = None
        self._ticker_n: dict[str, int] = {}
        self._last_prune = 0.0

    # ------------------------------------------------------------------ config
    SWITCHES = ("qr_enabled", "messages_enabled", "ticker_enabled", "requests_enabled", "vote_enabled")

    def enabled(self, slug: str) -> bool:
        return bool(self.channel(slug).settings["interaction"].get("enabled", True))

    def icfg(self, slug: str) -> dict:
        """The channel's interaction settings as they apply right now: with the master switch off,
        every audience feature reads as off."""
        cfg = self.channel(slug).settings["interaction"]
        if cfg.get("enabled", True):
            return cfg
        return {**cfg, **dict.fromkeys(self.SWITCHES, False)}

    def set_enabled(self, slug: str | None, on: bool, now: float | None = None) -> list[str]:
        """Switch audience participation on or off for one channel, or all of them. Switching off also
        cancels a poll that is still running, so nothing audience-driven is left queued."""
        now = self.clock() if now is None else now
        slugs = [slug] if slug else list(self.channels)
        for s in slugs:
            self.channel(s).settings.update({"interaction": {"enabled": bool(on)}})
            if not on:
                for p in [dict(r) for r in self.db.q("SELECT id FROM polls WHERE channel=? AND status IN ('scheduled','open')", (s,))]:
                    self._cancel(p["id"], "audience participation was switched off", now)
        return slugs

    def acfg(self) -> dict:
        return self.base_settings["audience"]

    def channel(self, slug: str):
        ch = self.channels.get(slug)
        if ch is None:
            raise AudienceError("no such channel", 404, "no_channel")
        return ch

    def channel_name(self, slug: str) -> str:
        return self.channel(slug).settings["channel"]["name"]

    def profanity(self) -> Profanity:
        extra = tuple(self.acfg().get("extra_blocked_words") or ())
        if self._prof is None or self._prof[0] != extra:
            self._prof = (extra, Profanity(list(extra)))
        return self._prof[1]

    # ---------------------------------------------------------------- base URL
    def base_url(self) -> str | None:
        for candidate in (self.acfg().get("public_url"), self.cfg.audience_public_url, self.cfg.public_url,
                          self.db.meta_get("observed_base_url")):
            c = (candidate or "").strip().rstrip("/")
            if c and usable_base(c):
                return c
        return None

    def base_source(self) -> str:
        for name, candidate in (("setting", self.acfg().get("public_url")), ("AUDIENCE_PUBLIC_URL", self.cfg.audience_public_url),
                                ("PUBLIC_URL", self.cfg.public_url), ("observed", self.db.meta_get("observed_base_url"))):
            c = (candidate or "").strip().rstrip("/")
            if c and usable_base(c):
                return name
        return "none"

    def observe(self, scheme: str, host: str) -> None:
        """Remember the address the administrator reached the control room on, as a last-resort base URL."""
        url = f"{scheme}://{host}"
        if usable_base(url) and self.db.meta_get("observed_base_url") != url:
            self.db.meta_set("observed_base_url", url)

    def interaction_url(self, slug: str) -> str | None:
        b = self.base_url()
        return f"{b}/i/{slug}" if b else None

    def vote_url(self, token: str) -> str | None:
        b = self.base_url()
        return f"{b}/v/{token}" if b else None

    # ============================================================== POLLS =====
    def _ident_item(self, slug: str) -> int:
        loc = VOTE_ITEM_PREFIX + slug
        row = self.db.one("SELECT id FROM items WHERE source='system' AND location=?", (loc,))
        seconds = float(self.icfg(slug)["vote_ident_seconds"])
        if row:
            self.db.x("UPDATE items SET duration=?, artist=? WHERE id=?", (seconds, self.channel_name(slug), row["id"]))
            return int(row["id"])
        return self.db.insert_item(source="system", location=loc, title="Audience vote", artist=self.channel_name(slug),
                                   duration=seconds, category="vote", status="ok", enabled=1, weight=0, channels=slug,
                                   added_via="system")

    def active_poll(self, slug: str) -> dict | None:
        r = self.db.one("SELECT * FROM polls WHERE channel=? AND status IN ('scheduled','open') ORDER BY id DESC LIMIT 1", (slug,))
        return dict(r) if r else None

    def _choices(self, poll_id: int) -> list[dict]:
        return [dict(r) for r in self.db.q("SELECT * FROM poll_choices WHERE poll_id=? ORDER BY position", (poll_id,))]

    def _pick_choices(self, slug: str, n: int, now: float) -> list[dict]:
        ch = self.channel(slug)
        cfg = self.icfg(slug)
        sched_cfg = ch.settings["schedule"]
        pool = ch.sched.eligible_videos()
        recent_polls = [r["id"] for r in self.db.q("SELECT id FROM polls WHERE channel=? ORDER BY id DESC LIMIT ?",
                                                    (slug, int(cfg["vote_cooldown_polls"])))]
        offered: set[int] = set()
        if recent_polls:
            marks = ",".join("?" * len(recent_polls))
            offered = {r["item_id"] for r in self.db.q(f"SELECT item_id FROM poll_choices WHERE poll_id IN ({marks})", recent_polls)}
        soon = {r["item_id"] for r in ch.sched.upcoming(limit=6, now=now)}
        np = ch.sched.now_playing(now)
        if np:
            soon.add(np["item_id"])
        window = float(sched_cfg.get("repeat_minutes") or 0) * 60 / 2
        soon |= {r["item_id"] for r in ch.sched.history(limit=40, now=now) if now - r["start"] < window}
        for avoid in (offered | soon, soon, set()):                  # relax the rules rather than fail
            cands = [v for v in pool if v["id"] not in avoid]
            if len({v["artist"].strip().lower() for v in cands}) >= n:
                break
        picked: list[dict] = []
        used: set[str] = set()
        while cands and len(picked) < n:
            pickable = [c for c in cands if c["artist"].strip().lower() not in used]
            if not pickable:
                break
            weights = [max(ch.sched._weight(c, sched_cfg), 0.0001) for c in pickable]
            c = self.rng.choices(pickable, weights=weights, k=1)[0]
            picked.append(c)
            used.add(c["artist"].strip().lower())
            cands = [x for x in cands if x["id"] != c["id"]]
        return picked

    def create_poll(self, slug: str, *, source: str = "auto", ident: bool = True, duration: float | None = None,
                    min_votes: int | None = None, show_results: bool | None = None, item_ids: list[int] | None = None,
                    now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        ch = self.channel(slug)
        cfg = self.icfg(slug)
        if getattr(ch, "kind", "music") != "music":
            raise AudienceError("this channel has no audience participation (it plays programmes from Jellyfin)", 409, "no_audience")
        if self.active_poll(slug):
            raise AudienceError("this channel already has an active poll", 409, "poll_active")
        n = int(cfg["vote_choices"])
        if item_ids:
            eligible = {v["id"]: v for v in ch.sched.eligible_videos()}
            if len(set(item_ids)) != len(item_ids) or not 2 <= len(item_ids) <= 5:
                raise AudienceError("choose between 2 and 5 different tracks")
            bad = [i for i in item_ids if i not in eligible]
            if bad:
                raise AudienceError("those tracks are not eligible on this channel", 422, "ineligible")
            picks = [eligible[i] for i in item_ids]
        else:
            picks = self._pick_choices(slug, n, now)
            if len(picks) < 2:
                raise AudienceError("not enough eligible tracks on this channel for a poll", 409, "not_enough_tracks")
        dur = float(duration or cfg["vote_duration_seconds"])
        token = secrets.token_urlsafe(9)
        try:
            with self.db.tx():
                cur = self.db.x(
                    "INSERT INTO polls(channel, token, status, source, created_at, duration, min_votes, show_results) "
                    "VALUES(?,?,?,?,?,?,?,?)",
                    (slug, token, "scheduled", source, now, dur, int(min_votes or cfg["vote_min_votes"]),
                     int(cfg["vote_show_results"] if show_results is None else bool(show_results))))
                pid = int(cur.lastrowid or 0)
                for pos, v in enumerate(picks, 1):
                    self.db.x("INSERT INTO poll_choices(poll_id, position, item_id, artist, title) VALUES(?,?,?,?,?)",
                              (pid, pos, v["id"], v["artist"], v["title"]))
        except IntegrityError as e:                          # the one-active-poll index
            raise AudienceError("this channel already has an active poll", 409, "poll_active") from e
        if ident:
            row = ch.sched.insert_priority(self._ident_item(slug), "vote_ident", ref=pid, position=1,
                                           duration=float(cfg["vote_ident_seconds"]), now=now)
            if row is None:
                self._cancel(pid, "could not schedule the voting ident", now)
                raise AudienceError("could not schedule the voting ident", 409, "no_slot")
            self.db.x("UPDATE polls SET ident_id=? WHERE id=?", (row["id"], pid))
        else:
            self._open(pid, now)
        log.info("poll created", extra={"channel": slug, "poll": pid, "source": source, "ident": bool(ident),
                                        "choices": [p["id"] for p in picks]})
        return self.poll(pid)

    def poll(self, poll_id: int) -> dict:
        r = self.db.one("SELECT * FROM polls WHERE id=?", (poll_id,))
        if not r:
            raise AudienceError("no such poll", 404, "no_poll")
        return dict(r)

    def poll_by_token(self, token: str) -> dict | None:
        r = self.db.one("SELECT * FROM polls WHERE token=?", (token,))
        return dict(r) if r else None

    def _open(self, pid: int, now: float, start: float | None = None) -> None:
        p = self.poll(pid)
        opens = min(now, start) if start is not None else now
        # the clock starts at the ident, but never already expired when we notice it late
        closes = max(opens + p["duration"], now + 30)
        self.db.x("UPDATE polls SET status='open', opens_at=?, closes_at=? WHERE id=? AND status='scheduled'", (opens, closes, pid))

    def _cancel(self, pid: int, note: str, now: float) -> None:
        self.db.x("UPDATE polls SET status='cancelled', outcome='cancelled', closed_at=?, note=? WHERE id=? "
                  "AND status IN ('scheduled','open')", (now, note[:200], pid))
        p = self.poll(pid)
        if p["ident_id"]:
            self.channel(p["channel"]).sched.remove_row(p["ident_id"], now)

    def cancel_poll(self, pid: int, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        p = self.poll(pid)
        if p["status"] not in ("scheduled", "open"):
            raise AudienceError("that poll is already finished", 409, "poll_finished")
        self._cancel(pid, "cancelled by an administrator", now)
        return self.poll(pid)

    def close_poll(self, pid: int, now: float | None = None) -> dict:
        """Administrator closes a poll early: it is decided exactly as if its time had run out."""
        now = self.clock() if now is None else now
        p = self.poll(pid)
        if p["status"] == "scheduled":
            self._cancel(pid, "closed before it opened", now)
        elif p["status"] == "open":
            self._finalise(pid, now)
        else:
            raise AudienceError("that poll is already finished", 409, "poll_finished")
        return self.poll(pid)

    # -- votes
    def cast_vote(self, token: str, position: int, device_hash: str, ip_hash: str, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        p = self.poll_by_token(token)
        if not p:
            raise AudienceError("no such poll", 404, "no_poll")
        if p["status"] == "scheduled":
            raise AudienceError("voting has not opened yet", 409, "not_open")
        if p["status"] != "open" or now >= (p["closes_at"] or 0):
            raise AudienceError("voting has closed", 410, "closed")
        choice = self.db.one("SELECT * FROM poll_choices WHERE poll_id=? AND position=?", (p["id"], position))
        if not choice:
            raise AudienceError("that is not one of the choices", 422, "bad_choice")
        cap = int(self.icfg(p["channel"])["votes_per_network"])
        try:
            with self.db.tx():
                prior = self.db.one("SELECT v.id, c.position FROM poll_votes v JOIN poll_choices c ON c.id=v.choice_id "
                                    "WHERE v.poll_id=? AND v.device_hash=?", (p["id"], device_hash))
                if prior:
                    raise AudienceError("you have already voted in this poll", 409, "already_voted", voted=prior["position"])
                same_net = self.db.one("SELECT COUNT(*) c FROM poll_votes WHERE poll_id=? AND ip_hash=?", (p["id"], ip_hash))["c"]
                if same_net >= cap:
                    raise AudienceError("too many votes from this network", 429, "network_limit")
                self.db.x("INSERT INTO poll_votes(poll_id, choice_id, device_hash, ip_hash, created_at) VALUES(?,?,?,?,?)",
                          (p["id"], choice["id"], device_hash, ip_hash, now))
        except IntegrityError as e:                          # a concurrent duplicate hit the UNIQUE index
            raise AudienceError("you have already voted in this poll", 409, "already_voted") from e
        return {"voted": position, "artist": choice["artist"], "title": choice["title"], "closes_at": p["closes_at"]}

    def tally(self, pid: int) -> list[dict]:
        """Per choice: votes and the time its latest vote arrived (used to break ties)."""
        rows = self.db.q(
            "SELECT c.id, c.position, c.item_id, c.artist, c.title, COUNT(v.id) votes, MAX(v.created_at) reached "
            "FROM poll_choices c LEFT JOIN poll_votes v ON v.choice_id=c.id WHERE c.poll_id=? GROUP BY c.id "
            "ORDER BY c.position", (pid,))
        return [dict(r) for r in rows]

    @staticmethod
    def ranking(tally: list[dict]) -> list[dict]:
        """Most votes first. Ties go to the choice that reached that count first (its last vote is earliest),
        then to the lower position - fully deterministic."""
        return sorted(tally, key=lambda c: (-c["votes"], c["reached"] if c["reached"] is not None else 0, c["position"]))

    def _finalise(self, pid: int, now: float) -> None:
        with self.db.tx():
            p = self.db.one("SELECT * FROM polls WHERE id=?", (pid,))
            if not p or p["status"] != "open":
                return
            t = self.tally(pid)
            total = sum(c["votes"] for c in t)
            win = self.ranking(t)[0] if total else None
            outcome, winner = "", None
            if total == 0:
                outcome = "no_votes"
            elif total < p["min_votes"] or win is None:
                outcome = "below_threshold"
            else:
                winner = win["id"]                                  # placement happens next, outside this transaction
            self.db.x("UPDATE polls SET status='closed', closed_at=?, total_votes=?, outcome=?, winner_choice=? WHERE id=?",
                      (now, total, outcome, winner, pid))
        if winner:
            self._place_winner(pid, now)

    def _place_winner(self, pid: int, now: float) -> None:
        p = self.poll(pid)
        ch = self.channel(p["channel"])
        ranked = [c for c in self.ranking(self.tally(pid)) if c["votes"] > 0]
        eligible = {v["id"] for v in ch.sched.eligible_videos()}
        np = ch.sched.now_playing(now)
        ahead = [r["item_id"] for r in ch.sched.upcoming(limit=2, now=now)]
        outcome, row_id, chosen = "unavailable", None, None
        for c in ranked:                                            # a winner that went missing yields to the runner-up
            if c["item_id"] not in eligible:
                continue
            if (np and np["item_id"] == c["item_id"]) or c["item_id"] in ahead:
                outcome, chosen = "already_scheduled", c               # it is playing or about to: do not repeat it
                break
            row = ch.sched.insert_priority(c["item_id"], "vote", ref=pid, position=1, now=now)
            if row:
                outcome, row_id, chosen = "queued", row["id"], c
                break
        self.db.x("UPDATE polls SET outcome=?, winner_row=?, winner_choice=? WHERE id=?",
                  (outcome, row_id, chosen["id"] if chosen else p["winner_choice"], pid))
        log.info("poll decided", extra={"channel": p["channel"], "poll": pid, "outcome": outcome,
                                        "winner": chosen["item_id"] if chosen else None})

    def ident_info(self, slug: str, row_id: int) -> dict | None:
        """What the voting ident on timeline row `row_id` should show, or None when its poll is gone."""
        r = self.db.one("SELECT * FROM polls WHERE channel=? AND ident_id=? AND status IN ('scheduled','open')", (slug, row_id))
        url = self.vote_url(r["token"]) if r else None
        if not r or not url:
            return None
        return {"token": r["token"], "url": url, "duration": r["duration"], "poll_id": r["id"],
                "choices": [{"artist": c["artist"], "title": c["title"]} for c in self._choices(r["id"])]}

    # ---------------------------------------------------------------- views
    def poll_public(self, p: dict, device_hash: str | None = None, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        ch = self.channel(p["channel"])
        choices = self._choices(p["id"])
        out: dict[str, Any] = {
            "token": p["token"], "status": p["status"], "outcome": p["outcome"], "closes_at": p["closes_at"],
            "seconds_left": max(0, int((p["closes_at"] or 0) - now)) if p["status"] == "open" else 0,
            "channel": {"slug": p["channel"], "name": ch.settings["channel"]["name"],
                        "accent": self.icfg(p["channel"])["ticker_color"]},
            "choices": [{"position": c["position"], "artist": c["artist"], "title": c["title"],
                         "art": f"/api/v1/public/art/{c['item_id']}"} for c in choices],
            "voted": None,
        }
        if device_hash:
            v = self.db.one("SELECT c.position FROM poll_votes v JOIN poll_choices c ON c.id=v.choice_id "
                            "WHERE v.poll_id=? AND v.device_hash=?", (p["id"], device_hash))
            out["voted"] = v["position"] if v else None
        if p["status"] == "closed" and p["show_results"]:
            t = self.tally(p["id"])
            total = sum(c["votes"] for c in t) or 1
            out["results"] = [{"position": c["position"], "votes": c["votes"], "percent": round(100 * c["votes"] / total),
                               "winner": c["id"] == p["winner_choice"]} for c in t]
            out["total_votes"] = p["total_votes"]
        return out

    def poll_admin(self, p: dict) -> dict:
        t = self.tally(p["id"])
        return {**{k: p[k] for k in ("id", "channel", "token", "status", "source", "created_at", "opens_at", "closes_at",
                                     "closed_at", "duration", "min_votes", "outcome", "total_votes", "note", "winner_row")},
                "show_results": bool(p["show_results"]),
                "url": self.vote_url(p["token"]),
                "choices": [{"position": c["position"], "item_id": c["item_id"], "artist": c["artist"], "title": c["title"],
                             "votes": c["votes"], "winner": c["id"] == p["winner_choice"]} for c in t]}

    def polls(self, slug: str | None = None, status: str | None = None, limit: int = 30) -> list[dict]:
        where, args = [], []
        if slug:
            where.append("channel=?"); args.append(slug)
        if status == "active":
            where.append("status IN ('scheduled','open')")
        elif status:
            where.append("status=?"); args.append(status)
        sql = "SELECT * FROM polls" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        return [self.poll_admin(dict(r)) for r in self.db.q(sql, (*args, int(limit)))]

    def next_poll_at(self, slug: str) -> float | None:
        v = self.db.meta_get(f"poll_next:{slug}")
        return float(v) if v else None

    def _schedule_next_poll(self, slug: str, now: float) -> None:
        cfg = self.icfg(slug)
        lo, hi = float(cfg["vote_min_gap_minutes"]), max(float(cfg["vote_min_gap_minutes"]), float(cfg["vote_max_gap_minutes"]))
        self.db.meta_set(f"poll_next:{slug}", str(now + self.rng.uniform(lo, hi) * 60))

    # ============================================================ MESSAGES ====
    def _viewer_limits(self, kind: str, device: str, ip: str, per_hour: int, cooldown: float = 0) -> list[tuple[str, int, float]]:
        out = []
        if cooldown > 0:
            out.append((f"{kind}:cd:{device}", 1, cooldown))
        out.append((f"{kind}:h:d:{device}", per_hour, 3600))
        out.append((f"{kind}:h:n:{ip}", per_hour * 4, 3600))         # a whole household or venue may share an address
        return out

    def _check_limits(self, buckets: list[tuple[str, int, float]]) -> None:
        wait = max((self.limiter.peek(b, lim, win) for b, lim, win in buckets), default=0.0)
        if wait > 0:
            raise AudienceError("you are sending too quickly, please wait a little", 429, "rate_limited", retry_after=wait)

    def _is_blocked(self, nick: str, device: str) -> bool:
        key = re.sub(r"[^a-z0-9]", "", nick.lower())
        return bool(self.db.one("SELECT 1 FROM blocks WHERE (kind='nick' AND value=?) OR (kind='device' AND value=?)",
                                (key, device)))

    def submit_message(self, slug: str, nick: str, body: str, device: str, ip: str, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        self.channel(slug)
        cfg = self.icfg(slug)
        if not cfg["messages_enabled"]:
            raise AudienceError("text-in is switched off on this channel", 403, "disabled")
        buckets = self._viewer_limits("msg", device, ip, int(cfg["messages_per_hour"]), float(cfg["message_cooldown_seconds"]))
        self._check_limits(buckets)
        nick_c = clean_text(nick, int(cfg["nick_max_chars"])) or "Anon"
        text = clean_text(body, 4000)
        if len(text) > int(cfg["message_max_chars"]):
            raise AudienceError(f"messages are limited to {cfg['message_max_chars']} characters", 422, "too_long")
        if len(text) < 2 or not re.search(r"\w", text):
            raise AudienceError("type a message first", 422, "empty")
        if not ticker_text(text):
            raise AudienceError("messages need some letters or numbers the TV can show", 422, "unprintable")
        key = norm_key(text)
        window = float(cfg["duplicate_window_minutes"]) * 60
        if window and self.db.one("SELECT 1 FROM messages WHERE channel=? AND norm_hash=? AND status<>'deleted' AND created_at>?",
                                  (slug, key, now - window)):
            raise AudienceError("that message has already been sent", 409, "duplicate")
        flagged, status, reason = 0, "pending", ""
        if cfg["profanity_filter"]:
            hits = self.profanity().hits(f"{nick_c} {text}")
            if hits:
                action = cfg["profanity_action"]
                if action == "reject":
                    raise AudienceError("that message contains words we cannot show", 422, "profanity")
                if action == "mask":
                    text, nick_c = self.profanity().mask(text), self.profanity().mask(nick_c)
                else:
                    flagged, reason = 1, "profanity"
        if self._is_blocked(nick_c, device):
            status, reason = "rejected", "blocked"                  # looks like success to the sender
        elif cfg["auto_approve"] and not flagged:
            status = "approved"
        cur = self.db.x(
            "INSERT INTO messages(channel, nick, body, status, reason, created_at, approved_at, device_hash, ip_hash, "
            "norm_hash, flagged) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (slug, nick_c, text, status, reason, now, now if status == "approved" else None, device, ip, key, flagged))
        for b, _lim, _win in buckets:
            self.limiter.record(b)
        return {"id": int(cur.lastrowid or 0), "nick": nick_c, "body": text, "moderated": status != "approved"}

    def messages(self, slug: str | None = None, status: str | None = None, limit: int = 100, offset: int = 0) -> dict:
        where, args = [], []
        if slug:
            where.append("channel=?"); args.append(slug)
        if status:
            where.append("status=?"); args.append(status)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.db.q(f"SELECT id, channel, nick, body, status, reason, created_at, approved_at, moderated_at, moderated_by, "
                         f"flagged, shown_count, last_shown_at FROM messages{w} ORDER BY "
                         f"CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC LIMIT ? OFFSET ?",
                         (*args, int(limit), int(offset)))
        counts = {r["status"]: r["c"] for r in self.db.q(
            "SELECT status, COUNT(*) c FROM messages" + (" WHERE channel=?" if slug else "") + " GROUP BY status",
            (slug,) if slug else ())}
        return {"messages": [dict(r) for r in rows], "counts": counts}

    def moderate(self, ids: list[int], status: str, by: str = "", now: float | None = None) -> int:
        if status not in ("approved", "rejected", "deleted"):
            raise AudienceError("status must be approved, rejected or deleted")
        now = self.clock() if now is None else now
        n = 0
        with self.db.tx():
            for mid in ids:
                cur = self.db.x(
                    "UPDATE messages SET status=?, moderated_at=?, moderated_by=?, "
                    "approved_at=CASE WHEN ?='approved' THEN ? ELSE approved_at END WHERE id=?",
                    (status, now, by, status, now, int(mid)))
                n += cur.rowcount
        return n

    def block(self, kind: str, value: str, note: str = "", now: float | None = None) -> int:
        if kind not in ("nick", "device"):
            raise AudienceError("block kind must be nick or device")
        key = re.sub(r"[^a-z0-9]", "", value.lower()) if kind == "nick" else value
        if not key:
            raise AudienceError("nothing to block")
        now = self.clock() if now is None else now
        self.db.x("INSERT INTO blocks(kind, value, note, created_at) VALUES(?,?,?,?) ON CONFLICT DO NOTHING", (kind, key, note[:100], now))
        if kind == "nick":
            for r in self.db.q("SELECT id, nick FROM messages WHERE status IN ('pending','approved')"):
                if re.sub(r"[^a-z0-9]", "", r["nick"].lower()) == key:
                    self.db.x("UPDATE messages SET status='rejected', reason='blocked', moderated_at=? WHERE id=?", (now, r["id"]))
        else:
            self.db.x("UPDATE messages SET status='rejected', reason='blocked', moderated_at=? WHERE device_hash=? "
                      "AND status IN ('pending','approved')", (now, value))
        return int(self.db.one("SELECT id FROM blocks WHERE kind=? AND value=?", (kind, key))["id"])

    def block_message_sender(self, message_id: int, kind: str = "nick") -> int:
        m = self.db.one("SELECT nick, device_hash FROM messages WHERE id=?", (message_id,))
        if not m:
            raise AudienceError("no such message", 404)
        if kind == "device":
            if not m["device_hash"]:
                raise AudienceError("that sender's identifier has already been discarded")
            return self.block("device", m["device_hash"], f"from message {message_id}")
        return self.block("nick", m["nick"], f"from message {message_id}")

    def unblock(self, block_id: int) -> None:
        self.db.x("DELETE FROM blocks WHERE id=?", (block_id,))

    def blocks(self) -> list[dict]:
        return [dict(r) for r in self.db.q("SELECT id, kind, CASE kind WHEN 'device' THEN substr(value,1,8)||'…' "
                                           "ELSE value END value, note, created_at FROM blocks ORDER BY id DESC")]

    def claim_ticker(self, slug: str, now: float | None = None) -> list[dict]:
        """The approved messages for the next on-air appearance. Claiming marks them shown, so the same
        message is not repeated beyond `ticker_max_displays` and never twice in a row."""
        now = self.clock() if now is None else now
        cfg = self.icfg(slug)
        if not (cfg["ticker_enabled"] and cfg["messages_enabled"]):
            return []
        rows = self.db.q(
            "SELECT id, nick, body, norm_hash, shown_count FROM messages WHERE channel=? AND status='approved' "
            "AND shown_count<? AND approved_at<=? AND approved_at>? AND (last_shown_at IS NULL OR last_shown_at<?) "
            "ORDER BY shown_count, approved_at, id LIMIT 50",
            (slug, int(cfg["ticker_max_displays"]), now - float(cfg["ticker_min_age"]),
             now - float(cfg["ticker_ttl_minutes"]) * 60, now - 120))
        out, seen = [], set()
        for r in rows:
            if r["norm_hash"] in seen:
                continue
            seen.add(r["norm_hash"])
            out.append(dict(r))
            if len(out) >= int(cfg["ticker_max_messages"]):
                break
        for m in out:
            self.db.x("UPDATE messages SET shown_count=shown_count+1, last_shown_at=? WHERE id=?", (now, m["id"]))
        return out

    def ticker_due(self, slug: str) -> bool:
        """Every Nth music video (ticker_every_videos); counted in memory, harmless to reset on restart."""
        n = self._ticker_n.get(slug, 0) + 1
        self._ticker_n[slug] = n
        return n % max(1, int(self.icfg(slug)["ticker_every_videos"])) == 0

    # ============================================================ REQUESTS ====
    def _eligible(self, slug: str) -> dict[int, dict]:
        return {v["id"]: v for v in self.channel(slug).sched.eligible_videos()}

    def search_tracks(self, slug: str, q: str, limit: int = 8) -> list[dict]:
        q = clean_text(q, 60).lower()
        if len(q) < 2:
            return []
        words = q.split()
        scored = []
        for v in self.channel(slug).sched.eligible_videos():
            hay = f"{v['artist']} {v['title']}".lower()
            if all(w in hay for w in words):
                rank = 0 if v["artist"].lower().startswith(q) or v["title"].lower().startswith(q) else 1
                scored.append((rank, v["artist"].lower(), v["title"].lower(), v))
        scored.sort(key=lambda t: t[:3])
        return [{"id": v["id"], "artist": v["artist"], "title": v["title"], "year": v["year"],
                 "art": f"/api/v1/public/art/{v['id']}"} for *_, v in scored[:limit]]

    def _request_gate(self, slug: str, device: str, ip: str, now: float) -> tuple[dict, list]:
        cfg = self.icfg(slug)
        self.channel(slug)
        if not cfg["requests_enabled"]:
            raise AudienceError("requests are switched off on this channel", 403, "disabled")
        buckets = self._viewer_limits("req", device, ip, int(cfg["requests_per_hour"]), float(cfg["request_cooldown_seconds"]))
        self._check_limits(buckets)
        pending = self.db.one("SELECT COUNT(*) c FROM requests WHERE channel=? AND status IN ('pending','unmatched')", (slug,))["c"]
        if pending >= int(cfg["request_max_pending"]):
            raise AudienceError("the request queue is full right now, try again later", 503, "queue_full")
        return cfg, buckets

    def request_song(self, slug: str, item_id: int, nick: str, device: str, ip: str, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        cfg, buckets = self._request_gate(slug, device, ip, now)
        item = self._eligible(slug).get(int(item_id))
        if not item:
            raise AudienceError("that track is not available on this channel", 422, "ineligible")
        nick_c = clean_text(nick, int(cfg["nick_max_chars"])) or "Anon"
        window = float(cfg["request_repeat_minutes"]) * 60
        last = self.channel(slug).sched.last_aired(item["id"])
        if window and last and now - last < window:
            raise AudienceError("that track played very recently, request something else", 409, "played_recently")
        dup = self.db.one("SELECT id FROM requests WHERE channel=? AND item_id=? AND status IN ('pending','approved','scheduled') "
                          "AND duplicate_of IS NULL ORDER BY id LIMIT 1", (slug, item["id"]))
        if dup and self.db.one("SELECT 1 FROM requests WHERE (id=? OR duplicate_of=?) AND device_hash=?", (dup["id"], dup["id"], device)):
            raise AudienceError("you already asked for that one", 409, "duplicate")
        status = "duplicate" if dup else ("approved" if cfg["request_auto_approve"] else "pending")
        cur = self.db.x("INSERT INTO requests(channel, kind, item_id, nick, status, created_at, device_hash, ip_hash, duplicate_of) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (slug, "song", item["id"], nick_c, status, now, device, ip, dup["id"] if dup else None))
        for b, _l, _w in buckets:
            self.limiter.record(b)
        return {"id": int(cur.lastrowid or 0), "status": "duplicate" if dup else "received",
                "artist": item["artist"], "title": item["title"],
                "message": "Already requested - your vote has been counted." if dup else "Request received."}

    @staticmethod
    def _artist_norm(a: str) -> str:
        a = re.sub(r"[^a-z0-9 ]", "", ticker_text(a).lower())
        a = re.sub(r"^(the|a) ", "", a.strip())
        return re.sub(r"\s+", " ", a)

    def match_artist(self, slug: str, query: str) -> str:
        """The library's own spelling of the artist the viewer meant, or '' if nothing is close enough."""
        names: dict[str, str] = {}
        for v in self.channel(slug).sched.eligible_videos():
            if v["artist"]:
                names.setdefault(self._artist_norm(v["artist"]), v["artist"])
        q = self._artist_norm(query)
        if not q:
            return ""
        if q in names:
            return names[q]
        close = difflib.get_close_matches(q, list(names), n=1, cutoff=0.84)
        return names[close[0]] if close else ""

    def request_artist(self, slug: str, artist: str, nick: str, device: str, ip: str, now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        cfg, buckets = self._request_gate(slug, device, ip, now)
        query = clean_text(artist, 60)
        if len(query) < 2:
            raise AudienceError("type the name of a band or artist", 422, "empty")
        nick_c = clean_text(nick, int(cfg["nick_max_chars"])) or "Anon"
        matched = self.match_artist(slug, query)
        if matched:
            dup = self.db.one("SELECT id FROM requests WHERE channel=? AND kind='artist' AND matched_artist=? AND "
                              "status IN ('pending','approved','scheduled') AND duplicate_of IS NULL ORDER BY id LIMIT 1",
                              (slug, matched))
            if dup and self.db.one("SELECT 1 FROM requests WHERE (id=? OR duplicate_of=?) AND device_hash=?", (dup["id"], dup["id"], device)):
                raise AudienceError("you already asked for them", 409, "duplicate")
            status = "duplicate" if dup else ("approved" if cfg["request_auto_approve"] else "pending")
        else:
            dup, status = None, "unmatched"                         # always reviewed by a person
        cur = self.db.x("INSERT INTO requests(channel, kind, artist_query, matched_artist, nick, status, created_at, "
                        "device_hash, ip_hash, duplicate_of) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (slug, "artist", query, matched, nick_c, status, now, device, ip, dup["id"] if dup else None))
        for b, _l, _w in buckets:
            self.limiter.record(b)
        msg = ("Already requested - your vote has been counted." if dup else
               "Request received." if matched else "We don't have them yet - the studio will take a look.")
        return {"id": int(cur.lastrowid or 0), "status": "unmatched" if not matched else ("duplicate" if dup else "received"),
                "matched": matched, "message": msg}

    def requests(self, slug: str | None = None, status: str | None = None, limit: int = 200) -> dict:
        where, args = [], []
        if slug:
            where.append("r.channel=?"); args.append(slug)
        if status == "open":
            where.append("r.status IN ('pending','unmatched','approved','scheduled')")
        elif status:
            where.append("r.status=?"); args.append(status)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        rows = self.db.q(
            "SELECT r.id, r.channel, r.kind, r.item_id, r.artist_query, r.matched_artist, r.nick, r.status, r.priority, "
            "r.created_at, r.moderated_at, r.moderated_by, r.placed_at, r.note, r.duplicate_of, i.artist, i.title, "
            "(SELECT COUNT(*) FROM requests d WHERE d.duplicate_of=r.id) extra_votes "
            f"FROM requests r LEFT JOIN items i ON i.id=r.item_id{w} "
            "ORDER BY CASE r.status WHEN 'pending' THEN 0 WHEN 'unmatched' THEN 1 WHEN 'approved' THEN 2 "
            "WHEN 'scheduled' THEN 3 ELSE 4 END, r.priority DESC, r.created_at LIMIT ?", (*args, int(limit)))
        counts = {r["status"]: r["c"] for r in self.db.q(
            "SELECT status, COUNT(*) c FROM requests" + (" WHERE channel=?" if slug else "") + " GROUP BY status",
            (slug,) if slug else ())}
        return {"requests": [dict(r) for r in rows], "counts": counts}

    def moderate_request(self, rid: int, action: str, by: str = "", artist: str | None = None,
                         now: float | None = None) -> dict:
        now = self.clock() if now is None else now
        r = self.db.one("SELECT * FROM requests WHERE id=?", (rid,))
        if not r:
            raise AudienceError("no such request", 404)
        if action == "approve":
            if r["status"] in ("played", "scheduled", "removed"):
                raise AudienceError("that request can no longer be approved", 409)
            if r["status"] == "duplicate":
                raise AudienceError(f"this is another vote for request #{r['duplicate_of']}; approve that one", 409)
            matched = r["matched_artist"]
            if r["kind"] == "artist":
                if artist:                                          # the administrator resolves an unmatched request
                    matched = self.match_artist(r["channel"], artist) or ""
                    if not matched:
                        raise AudienceError("that artist is not in this channel's library", 422)
                if not matched:
                    raise AudienceError("choose which library artist this request is for", 422, "needs_artist")
            self.db.x("UPDATE requests SET status='approved', matched_artist=?, moderated_at=?, moderated_by=? WHERE id=?",
                      (matched, now, by, rid))
        elif action == "reject":
            self.db.x("UPDATE requests SET status='rejected', moderated_at=?, moderated_by=? WHERE id=?", (now, by, rid))
        elif action == "remove":
            if r["status"] == "scheduled" and r["placed_row"]:
                self.channel(r["channel"]).sched.remove_row(r["placed_row"], now)
            self.db.x("UPDATE requests SET status='removed', moderated_at=?, moderated_by=?, placed_row=NULL WHERE id=?",
                      (now, by, rid))
        elif action == "prioritise":
            self.db.x("UPDATE requests SET priority=priority+1 WHERE id=?", (rid,))
        elif action == "deprioritise":
            self.db.x("UPDATE requests SET priority=MAX(0, priority-1) WHERE id=?", (rid,))
        else:
            raise AudienceError("unknown action")
        return dict(self.db.one("SELECT * FROM requests WHERE id=?", (rid,)))

    def _pick_for_artist(self, slug: str, artist: str, now: float) -> int | None:
        ch = self.channel(slug)
        cands = [v for v in ch.sched.eligible_videos() if v["artist"].strip().lower() == artist.strip().lower()]
        if not cands:
            return None
        cands.sort(key=lambda v: ch.sched.last_aired(v["id"]) or 0)       # the one that has not aired for longest
        return cands[0]["id"]

    def _reconcile_requests(self, slug: str, now: float) -> None:
        ch = self.channel(slug)
        rows = [dict(r) for r in self.db.q("SELECT * FROM requests WHERE channel=? AND status='scheduled'", (slug,))]
        if not rows:
            return
        found = ch.sched.rows([r["placed_row"] for r in rows if r["placed_row"]])
        for r in rows:
            tr = found.get(r["placed_row"])
            if tr is None:
                new, note = "approved", "its slot disappeared, queued again"
            elif tr["state"] == "aired":
                new, note = "played", ""
            elif tr["state"] in ("failed", "skipped"):
                new, note = "failed", f"the slot was {tr['state']}"
            elif tr["start"] + tr["duration"] < now:
                new, note = "approved", "aired while nobody was watching, queued again"
            else:
                continue
            self.db.x("UPDATE requests SET status=?, note=?, placed_row=CASE WHEN ?='approved' THEN NULL ELSE placed_row END "
                      "WHERE id=?", (new, note, new, r["id"]))

    def _place_requests(self, slug: str, now: float) -> None:
        cfg = self.icfg(slug)
        ch = self.channel(slug)
        if not cfg["requests_enabled"] or not getattr(ch.broadcaster, "clients", None):
            return                                                   # nobody to play it for
        rules = {"artist_gap": int(ch.settings["schedule"].get("artist_gap") or 0),
                 "every": int(cfg["request_every_videos"]),
                 "repeat_minutes": float(cfg["request_repeat_minutes"])}
        for r in self.db.q("SELECT * FROM requests WHERE channel=? AND status='approved' "
                           "ORDER BY priority DESC, created_at, id LIMIT 5", (slug,)):
            item_id = r["item_id"] if r["kind"] == "song" else self._pick_for_artist(slug, r["matched_artist"], now)
            if not item_id or item_id not in self._eligible(slug):
                if r["kind"] == "song":
                    self.db.x("UPDATE requests SET status='rejected', note='no longer available' WHERE id=?", (r["id"],))
                continue
            row = ch.sched.insert_priority(item_id, "request", ref=r["id"], position=int(cfg["request_min_ahead"]),
                                           rules=rules, now=now)
            if row:
                self.db.x("UPDATE requests SET status='scheduled', placed_at=?, placed_row=?, placed_item=? WHERE id=?",
                          (now, row["id"], item_id, r["id"]))
                log.info("request scheduled", extra={"channel": slug, "request": r["id"], "item": item_id})
            return                                                   # at most one placement per tick; spacing rules do the rest

    # =============================================================== TICK =====
    def tick(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        for slug in self.channels:
            try:
                self._tick_channel(slug, now)
            except Exception:  # noqa: BLE001 - one channel's trouble must not stop the others
                log.exception("audience tick failed", extra={"channel": slug})
        if now - self._last_prune > 600:
            self._last_prune = now
            try:
                self.prune(now)
            except Exception:  # noqa: BLE001
                log.exception("audience prune failed")

    def _tick_channel(self, slug: str, now: float) -> None:
        ch = self.channel(slug)
        cfg = self.icfg(slug)
        for p in [dict(r) for r in self.db.q("SELECT * FROM polls WHERE channel=? AND status IN ('scheduled','open')", (slug,))]:
            if not self.enabled(slug):
                self._cancel(p["id"], "audience participation was switched off", now)
                continue
            if p["status"] == "scheduled":
                row = ch.sched.rows([p["ident_id"]]).get(p["ident_id"]) if p["ident_id"] else None
                if row is None or row["state"] in ("failed", "skipped"):
                    self._cancel(p["id"], "the voting ident did not air", now)
                elif row["start"] <= now:
                    if now > row["start"] + row["duration"] + 120:
                        self._cancel(p["id"], "the voting ident was missed", now)
                    else:
                        self._open(p["id"], now, row["start"])
            elif now >= p["closes_at"]:
                self._finalise(p["id"], now)
        for p in [dict(r) for r in self.db.q("SELECT * FROM polls WHERE channel=? AND status='closed' AND outcome='' "
                                             "AND winner_choice IS NOT NULL", (slug,))]:
            self._place_winner(p["id"], now)                        # a restart between closing and placing
        self._maybe_start_poll(slug, cfg, ch, now)
        self._reconcile_requests(slug, now)
        self._place_requests(slug, now)

    def _maybe_start_poll(self, slug: str, cfg: dict, ch, now: float) -> None:
        if not cfg["vote_enabled"] or not self.base_url() or self.active_poll(slug):
            return
        nxt = self.next_poll_at(slug)
        if nxt is None:
            self._schedule_next_poll(slug, now)
            return
        if now < nxt or not getattr(ch.broadcaster, "clients", None):
            return                                                   # only run polls while someone is watching
        try:
            self.create_poll(slug, source="auto", now=now)
        except AudienceError as e:
            log.info("poll not started", extra={"channel": slug, "reason": str(e)})
            self.db.meta_set(f"poll_next:{slug}", str(now + 600))
            return
        self._schedule_next_poll(slug, now)

    # ============================================================== STATS =====
    def stats(self, slug: str | None = None) -> dict:
        sc, sa = (" WHERE channel=?", (slug,)) if slug else ("", ())

        def count(table: str, extra: str = "") -> int:
            where = (sc + (" AND " + extra if extra else "")) if slug else (" WHERE " + extra if extra else "")
            return int(self.db.one(f"SELECT COUNT(*) c FROM {table}{where}", sa)["c"])
        and_ch = " AND r.channel=?" if slug else ""
        top_songs = [dict(r) for r in self.db.q(
            "SELECT i.artist, i.title, COUNT(*) requests FROM requests r JOIN items i ON i.id=r.item_id "
            f"WHERE r.kind='song' AND r.status<>'rejected'{and_ch} GROUP BY r.item_id, i.artist, i.title "
            "ORDER BY requests DESC, i.artist LIMIT 10", sa)]
        top_artists = [dict(r) for r in self.db.q(
            "SELECT artist, SUM(n) requests FROM ("
            " SELECT i.artist artist, COUNT(*) n FROM requests r JOIN items i ON i.id=r.item_id "
            f" WHERE r.kind='song' AND r.status<>'rejected'{and_ch} GROUP BY i.artist"
            " UNION ALL SELECT r.matched_artist, COUNT(*) FROM requests r "
            f" WHERE r.kind='artist' AND r.matched_artist<>'' AND r.status<>'rejected'{and_ch} GROUP BY r.matched_artist"
            ") GROUP BY artist ORDER BY requests DESC, artist LIMIT 10", sa + sa)]
        return {
            "polls": {"total": count("polls"), "active": count("polls", "status IN ('scheduled','open')"),
                      "closed": count("polls", "status='closed'"),
                      "votes": int(self.db.one("SELECT COUNT(*) c FROM poll_votes v JOIN polls p ON p.id=v.poll_id"
                                               + (" WHERE p.channel=?" if slug else ""), sa)["c"])},
            "messages": {s: count("messages", f"status='{s}'") for s in ("pending", "approved", "rejected", "deleted")},
            "requests": {s: count("requests", f"status='{s}'")
                         for s in ("pending", "unmatched", "approved", "scheduled", "played", "rejected", "removed", "failed", "duplicate")},
            "top_songs": top_songs, "top_artists": top_artists,
        }

    # ============================================================ PRIVACY =====
    def prune(self, now: float | None = None) -> None:
        """Raw viewer identifiers do not outlive `ip_retention_hours`; records do not outlive `retention_days`."""
        now = self.clock() if now is None else now
        a = self.acfg()
        ip_cut = now - float(a["ip_retention_hours"]) * 3600
        cut = now - float(a["retention_days"]) * 86400
        self.db.x("UPDATE messages SET ip_hash=NULL, device_hash=NULL WHERE created_at<? AND (ip_hash IS NOT NULL OR device_hash IS NOT NULL)", (ip_cut,))
        self.db.x("UPDATE requests SET ip_hash=NULL, device_hash=NULL WHERE created_at<? AND (ip_hash IS NOT NULL OR device_hash IS NOT NULL)", (ip_cut,))
        self.db.x("UPDATE poll_votes SET ip_hash=NULL, device_hash='x'||id WHERE created_at<? AND poll_id IN "
                  "(SELECT id FROM polls WHERE status IN ('closed','cancelled'))", (ip_cut,))
        self.db.x("DELETE FROM messages WHERE created_at<? AND status<>'pending'", (cut,))
        self.db.x("DELETE FROM messages WHERE created_at<?", (cut - 7 * 86400,))
        self.db.x("DELETE FROM requests WHERE created_at<? AND status NOT IN ('pending','unmatched','approved','scheduled')", (cut,))
        self.db.x("DELETE FROM polls WHERE created_at<? AND status IN ('closed','cancelled')", (cut,))
