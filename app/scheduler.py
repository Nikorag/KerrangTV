"""Linear channel scheduling.

The channel is a persistent *timeline*: a contiguous list of (item, start,
duration) rows in SQLite, pinned to wall-clock (UTC epoch) time. "What is on
now" is simply the row whose interval contains the current time, whether or
not anybody is watching - which is what makes this a TV channel rather than a
playlist. The timeline is topped up ahead of time, so upcoming items are known
and survive restarts.

Selection (rotation) rules:
  * weighted random choice: item weight x genre weight x artist weight x
    year weight (the genre/artist weights are what give each channel its
    flavour; a genre weighted 0 never airs there)
  * a video is not repeated inside `repeat_minutes`
  * the same artist does not appear within the previous `artist_gap` items
  * one interstitial after every `interstitial_every` music videos, never
    more than `interstitial_max_consecutive` in a row
  * optional themed blocks restrict the pool by genre/artist/year for a
    time-of-day window in the channel's timezone
If the rules leave no candidates (small library), they are relaxed step by
step rather than leaving dead air.
"""
from __future__ import annotations

import logging
import random
import re
import time
from datetime import datetime
from collections.abc import Callable
from zoneinfo import ZoneInfo

from .db import Database, ensure_timeline_columns
from .settings import INTERSTITIAL_CATEGORIES, PRIMARY, Settings

log = logging.getLogger("scheduler")

ELIGIBLE = "enabled=1 AND status IN ('ok','unchecked') AND duration>0"
AUDIENCE_ORIGINS = ("vote", "request")          # rows the audience put on the timeline (the vote ident is separate)


def _artist_key(a: str) -> str:
    return (a or "").strip().lower()


def _in_window(b: dict, ts: float, tz: ZoneInfo) -> bool:
    """Is `ts` inside the block/daypart's days and start-end window (which may wrap past midnight)?"""
    dt = datetime.fromtimestamp(ts, tz)
    minute, dow = dt.hour * 60 + dt.minute, dt.weekday()
    s, e = _hhmm(b.get("start", "00:00")), _hhmm(b.get("end", "00:00"))
    days = b.get("days") or list(range(7))
    if s < e:
        return s <= minute < e and dow in days
    # wraps past midnight: the part after midnight belongs to the previous day
    return (minute >= s and dow in days) or (minute < e and (dow - 1) % 7 in days)


def _hhmm(s: str) -> int:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        return 0


class _TimelineDB:
    """Each channel has its own timeline table. The scheduler's SQL is written
    against `timeline`; for the other channels the name is swapped here."""

    def __init__(self, db: Database, table: str) -> None:
        self._db, self._table = db, table

    def _sql(self, sql: str) -> str:
        return re.sub(r"\btimeline\b", self._table, sql)

    def q(self, sql: str, args=()):
        return self._db.q(self._sql(sql), args)

    def one(self, sql: str, args=()):
        return self._db.one(self._sql(sql), args)

    def x(self, sql: str, args=()):
        return self._db.x(self._sql(sql), args)

    def __getattr__(self, name: str):
        return getattr(self._db, name)


def create_timeline_table(db: Database, table: str) -> None:
    """The timeline of a channel other than the primary one (the primary's is part of the base schema)."""
    db.x(f"CREATE TABLE IF NOT EXISTS {table} (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, "
         "start REAL NOT NULL, duration REAL NOT NULL, state TEXT NOT NULL DEFAULT 'scheduled', "
         "note TEXT NOT NULL DEFAULT '', origin TEXT NOT NULL DEFAULT '', ref INTEGER)")
    db.x(f"CREATE INDEX IF NOT EXISTS {table}_start ON {table}(start)")
    ensure_timeline_columns(db)


def timeline_table(channel: str, legacy: bool | None = None) -> str:
    """The original channel's timeline is the base-schema table; every other channel has timeline_<slug>."""
    legacy = channel == PRIMARY if legacy is None else legacy
    return "timeline" if legacy else f"timeline_{channel}"


class Scheduler:
    def __init__(self, db: Database, settings: Settings, rng: random.Random | None = None,
                 clock: Callable[[], float] = time.time, channel: str = PRIMARY, legacy: bool | None = None) -> None:
        if not re.fullmatch(r"[a-z0-9_]{1,24}", channel):
            raise ValueError(f"bad channel slug {channel!r}")
        self.channel = channel
        self.table = timeline_table(channel, legacy)
        if self.table != "timeline":
            create_timeline_table(db, self.table)
            db = _TimelineDB(db, self.table)   # type: ignore[assignment]
        self.db, self.settings = db, settings
        self.rng = rng or random.Random()
        self.clock = clock
        self._pool_version = -1
        self._videos: list[dict] = []
        self._inters: list[dict] = []
        self.kind = str(getattr(settings, "kind", "music"))     # music | jellyfin

    # -- candidate pools ----------------------------------------------------
    def _pools(self) -> tuple[list[dict], list[dict]]:
        if self._pool_version != self.db.library_version:
            if not self.db.one("SELECT 1 FROM channel_libraries WHERE channel=?", (self.channel,)):
                # no library assigned: nothing plays (not even idents), so the channel holds on its slate
                self._videos, self._inters = [], []
                self._pool_version = self.db.library_version
                return self._videos, self._inters
            cols = "id, artist, title, genre, year, weight, duration, category, channels, video_id"
            marks = ",".join("?" * len(INTERSTITIAL_CATEGORIES))
            if self.kind == "jellyfin":
                # programmes from the channel's own library, and never an ident, bumper or promo, whatever is attached
                self._videos = [dict(d) for d in self.db.q(
                    f"SELECT {cols} FROM items WHERE category='programme' AND {ELIGIBLE} AND weight>0 AND id IN "
                    "(SELECT li.item_id FROM library_items li JOIN channel_libraries cl ON cl.library_id=li.library_id "
                    "WHERE cl.channel=?)", (self.channel,))]
                self._inters = []
                self._pool_version = self.db.library_version
                return self._videos, self._inters

            def mine(rows) -> list[dict]:
                # an item with no channel list belongs to every channel
                return [d for d in map(dict, rows) if not d["channels"] or self.channel in d["channels"].split(",")]
            # the library boundary: a channel plays music videos only from the libraries assigned to it
            self._videos = mine(self.db.q(
                f"SELECT {cols} FROM items WHERE category='music_video' AND {ELIGIBLE} AND weight>0 AND id IN "
                "(SELECT li.item_id FROM library_items li JOIN channel_libraries cl ON cl.library_id=li.library_id "
                "WHERE cl.channel=?)", (self.channel,)))
            # idents, bumpers and promos: only those attached to this channel
            self._inters = [dict(d) for d in self.db.q(
                f"SELECT {cols} FROM items WHERE category IN ({marks}) AND {ELIGIBLE} AND weight>0 AND id IN "
                "(SELECT item_id FROM channel_assets WHERE channel=?)", (*INTERSTITIAL_CATEGORIES, self.channel))]
            self._pool_version = self.db.library_version
        return self._videos, self._inters

    # -- themed blocks ------------------------------------------------------
    def active_block(self, ts: float) -> dict | None:
        cfg = self.settings["schedule"]
        blocks = [b for b in cfg.get("blocks") or [] if b.get("enabled")]
        if not blocks:
            return None
        tz = self._tz(cfg)
        for b in blocks:
            if _in_window(b, ts, tz):
                return b
        return None

    def _tz(self, cfg: dict) -> ZoneInfo:
        try:
            return ZoneInfo(cfg.get("timezone") or "UTC")
        except Exception:  # noqa: BLE001
            return ZoneInfo("UTC")

    def _cfg_at(self, ts: float) -> dict:
        """The schedule settings with the dayparts that are active at `ts` attached (soft, time-of-day weighting)."""
        cfg = self.settings["schedule"]
        dps = [d for d in cfg.get("dayparts") or [] if d.get("enabled", True)]
        if not dps:
            return cfg
        tz = self._tz(cfg)
        active = [d for d in dps if _in_window(d, ts, tz)]
        return {**cfg, "_dayparts": active} if active else cfg

    @staticmethod
    def _allowed(it: dict, cfg: dict) -> bool:
        """The style's hard exclusions: an excluded genre, artist or video never airs."""
        if cfg.get("exclude_genres") and (it["genre"] or "").lower() in {g.lower() for g in cfg["exclude_genres"]}:
            return False
        if cfg.get("exclude_artists") and _artist_key(it["artist"]) in {_artist_key(a) for a in cfg["exclude_artists"]}:
            return False
        return not (cfg.get("exclude_tracks") and it.get("video_id") in set(cfg["exclude_tracks"]))

    @staticmethod
    def _in_block(it: dict, b: dict) -> bool:
        genres = [g.lower() for g in b.get("genres") or []]
        artists = [_artist_key(a) for a in b.get("artists") or []]
        if genres and (it["genre"] or "").lower() not in genres:
            return False
        if artists and _artist_key(it["artist"]) not in artists:
            return False
        yf, yt = int(b.get("year_from") or 0), int(b.get("year_to") or 0)
        if yf and (not it["year"] or it["year"] < yf):
            return False
        if yt and (not it["year"] or it["year"] > yt):
            return False
        return True

    # -- selection ----------------------------------------------------------
    def _weight(self, it: dict, cfg: dict) -> float:
        w = float(it["weight"] or 0)
        w *= float((cfg.get("genre_weights") or {}).get(it["genre"] or "", 1.0))
        aw = cfg.get("artist_weights")
        if aw:
            key = _artist_key(it["artist"])
            w *= float(next((v for k, v in aw.items() if _artist_key(k) == key), 1.0))
        if it["year"]:
            for band in cfg.get("year_weights") or []:
                if int(band.get("from", 0)) <= it["year"] <= int(band.get("to", 9999)):
                    w *= float(band.get("weight", 1.0))
                    break
        if cfg.get("decade_weights") and it["year"]:
            dw = cfg["decade_weights"]
            dec = it["year"] // 10 * 10
            w *= float(dw.get(f"{dec}s", dw.get(str(dec), 1.0)))
        if cfg.get("track_weights") and it.get("video_id"):
            w *= float(cfg["track_weights"].get(it["video_id"], 1.0))
        for dp in cfg.get("_dayparts") or ():
            w *= float((dp.get("genre_weights") or {}).get(it["genre"] or "", 1.0))
            if dp.get("artist_weights"):
                key = _artist_key(it["artist"])
                w *= float(next((v for k, v in dp["artist_weights"].items() if _artist_key(k) == key), 1.0))
            if it["year"] and dp.get("decade_weights"):
                dw = dp["decade_weights"]
                dec = it["year"] // 10 * 10
                w *= float(dw.get(f"{dec}s", dw.get(str(dec), 1.0)))
        return max(w, 0.0)

    def _choose(self, cands: list[dict], cfg: dict) -> dict | None:
        if not cands:
            return None
        weights = [self._weight(c, cfg) for c in cands]
        if sum(weights) <= 0:
            return self.rng.choice(cands)
        return self.rng.choices(cands, weights=weights, k=1)[0]

    def pick(self, at: float, recent: list[dict]) -> dict | None:
        """Choose the item to air at time `at`. `recent` is the preceding
        timeline, oldest first, each {item_id, artist, category, start}."""
        cfg = self._cfg_at(at)
        videos, inters = self._pools()
        videos = [v for v in videos if self._allowed(v, cfg)]
        if not videos and not inters:
            return None
        # weight 0 means "never on this channel" - unless that would leave nothing at all
        videos = [v for v in videos if self._weight(v, cfg) > 0] or videos

        trailing_inter = 0
        for r in reversed(recent):
            if r["category"] in INTERSTITIAL_CATEGORIES:
                trailing_inter += 1
            else:
                break
        since_inter = 0
        for r in reversed(recent):
            if r["category"] in INTERSTITIAL_CATEGORIES:
                break
            since_inter += 1

        every = int(cfg.get("interstitial_every") or 0)
        max_consec = max(1, int(cfg.get("interstitial_max_consecutive") or 1))
        want_inter = False
        if inters and every > 0:
            if trailing_inter == 0:
                want_inter = since_inter >= every and bool(recent)
            elif trailing_inter < max_consec:
                want_inter = self.rng.random() < 0.5
        if not videos:
            want_inter = bool(inters)

        if want_inter:
            window = float(cfg.get("interstitial_repeat_minutes") or 0) * 60
            recent_ids = {r["item_id"] for r in recent if at - r["start"] < window}
            last_inter = next((r["item_id"] for r in reversed(recent) if r["category"] in INTERSTITIAL_CATEGORIES), None)
            c = [i for i in inters if i["id"] not in recent_ids]
            if not c:
                c = [i for i in inters if i["id"] != last_inter] or inters
            return self._choose(c, cfg)

        pool = videos
        block = self.active_block(at)
        if block:
            themed = [v for v in videos if self._in_block(v, block)]
            if len(themed) >= 5:
                pool = themed

        gap = int(cfg.get("artist_gap") or 0)
        recent_videos = [r for r in recent if r["category"] not in INTERSTITIAL_CATEGORIES]
        recent_artists = {_artist_key(r["artist"]) for r in recent_videos[-gap:]} if gap else set()
        recent_artists.discard("")
        window = float(cfg.get("repeat_minutes") or 0) * 60
        last_id = recent_videos[-1]["item_id"] if recent_videos else None   # never the same video twice running

        def cands(win: float, artists: set[str]) -> list[dict]:
            played = {r["item_id"] for r in recent if at - r["start"] < win}
            return [v for v in pool if v["id"] not in played and _artist_key(v["artist"]) not in artists]

        # relaxation ladder: full rules -> shorter repeat window -> no artist rule -> anything
        for win, artists in ((window, recent_artists), (window / 2, recent_artists), (window / 4, recent_artists),
                             (window / 4, set()), (0, recent_artists), (0, set())):
            c = cands(win, artists)
            if c:
                if len(c) > 1:
                    c = [v for v in c if v["id"] != last_id] or c
                return self._choose(c, cfg)
        c = [v for v in pool if v["id"] != last_id] or pool or videos
        return self._choose(c, cfg)

    # -- timeline -----------------------------------------------------------
    def _recent(self, before: float, limit: int = 400) -> list[dict]:
        rows = self.db.q(
            "SELECT t.item_id, t.start, t.origin, COALESCE(i.artist,'') artist, COALESCE(i.category,'music_video') category "
            "FROM timeline t LEFT JOIN items i ON i.id=t.item_id "
            "WHERE t.start < ? AND t.state IN ('scheduled','aired') ORDER BY t.start DESC LIMIT ?", (before, limit))
        return [dict(r) for r in reversed(rows)]

    def _row(self, r) -> dict | None:
        return dict(r) if r else None

    def _tail_end(self) -> float | None:
        r = self.db.one("SELECT start+duration e FROM timeline WHERE state IN ('scheduled','aired') ORDER BY start DESC LIMIT 1")
        return r["e"] if r else None

    def ensure(self, now: float | None = None) -> None:
        """Make sure the timeline covers `now` and extends `lookahead_items` ahead.
        Handles first start, long downtime and clock jumps."""
        now = self.clock() if now is None else now
        cfg = self.settings["schedule"]
        with self.db.tx():
            cur = self.db.one(
                "SELECT id FROM timeline WHERE state IN ('scheduled','aired') AND start<=? AND start+duration>? "
                "ORDER BY start DESC LIMIT 1", (now, now))
            if not cur:
                # Nothing covers 'now' (fresh DB, downtime longer than the lookahead, or the
                # clock moved). Drop any stale future rows and restart the timeline here.
                self.db.x("DELETE FROM timeline WHERE start > ? AND state='scheduled'", (now,))
                cursor = now
            else:
                cursor = self._tail_end() or now
            hours = float(cfg.get("lookahead_hours") or 0)
            if hours > 0:
                # plan by the clock (a guide that always reaches `hours` ahead), not by the number of items
                horizon = now + hours * 3600
                need = self.MAX_PLAN_ITEMS if cursor < horizon else 0
            else:
                horizon = float("inf")
                ahead = self.db.one("SELECT COUNT(*) c FROM timeline WHERE start>? AND state='scheduled'", (now,))["c"]
                need = int(cfg.get("lookahead_items") or 20) - ahead
            if not cur:
                need = max(need, 1)
            if need <= 0:
                return
            recent = self._recent(cursor + 0.001)
            for _ in range(need):
                if cursor >= horizon and cur:
                    break
                it = self.pick(cursor, recent)
                if not it:
                    break
                self.db.x("INSERT INTO timeline(item_id, start, duration) VALUES(?,?,?)", (it["id"], cursor, it["duration"]))
                recent.append({"item_id": it["id"], "artist": it["artist"], "category": it["category"], "start": cursor,
                               "origin": ""})
                cursor += it["duration"]
                if cursor >= horizon:
                    break

    MAX_PLAN_ITEMS = 3000          # a safety stop for the by-the-clock plan (programmes are never this short)

    def current(self, now: float | None = None) -> tuple[dict | None, float]:
        """(timeline row joined with its item, seconds into it) for `now`."""
        now = self.clock() if now is None else now
        self.ensure(now)
        r = self.db.one(
            "SELECT * FROM timeline WHERE state IN ('scheduled','aired') AND start<=? AND start+duration>? "
            "ORDER BY start DESC LIMIT 1", (now, now))
        if not r:
            return None, 0.0
        return self._join(dict(r)), max(0.0, now - r["start"])

    def _join(self, row: dict) -> dict:
        it = self.db.item(row["item_id"])
        row["item"] = it
        return row

    def next_after(self, entry: dict) -> dict | None:
        self.ensure(max(self.clock(), entry["start"]))
        r = self.db.one("SELECT * FROM timeline WHERE state='scheduled' AND start>? ORDER BY start LIMIT 1", (entry["start"],))
        if not r:
            self.ensure()
            r = self.db.one("SELECT * FROM timeline WHERE state='scheduled' AND start>? ORDER BY start LIMIT 1", (entry["start"],))
        return self._join(dict(r)) if r else None

    def _reflow(self, after_start: float, cursor: float) -> None:
        """Re-pack every scheduled row after `after_start` to begin at `cursor`."""
        rows = self.db.q("SELECT id, duration FROM timeline WHERE state='scheduled' AND start>? ORDER BY start", (after_start,))
        for r in rows:
            self.db.x("UPDATE timeline SET start=? WHERE id=?", (cursor, r["id"]))
            cursor += r["duration"]

    def anchor(self, entry: dict, start: float) -> dict:
        """The streamer is starting `entry` at real time `start` (from its first
        frame). Pin the timeline to reality so guide, UI and stream agree."""
        with self.db.tx():
            prev = self.db.one("SELECT id, start, state FROM timeline WHERE start<? AND id<>? ORDER BY start DESC LIMIT 1",
                               (entry["start"], entry["id"]))
            if prev and prev["state"] in ("scheduled", "aired") and start > prev["start"] \
                    and abs(start - entry["start"]) < 300:
                # close the gap/overlap so history shows what really happened
                self.db.x("UPDATE timeline SET duration=? WHERE id=?", (start - prev["start"], prev["id"]))
            # re-pack everything after this entry first (the entry itself is not
            # matched because its start still equals the old value), then move it
            self._reflow(entry["start"], start + entry["duration"])
            self.db.x("UPDATE timeline SET start=? WHERE id=?", (start, entry["id"]))
        entry["start"] = start
        return entry

    def set_duration(self, entry: dict, duration: float) -> None:
        """Correct an entry's length (metadata was wrong) and re-pack what follows."""
        if duration <= 0 or abs(duration - entry["duration"]) < 0.5:
            return
        with self.db.tx():
            self.db.x("UPDATE timeline SET duration=? WHERE id=?", (duration, entry["id"]))
            self._reflow(entry["start"], entry["start"] + duration)
        entry["duration"] = duration

    def mark(self, entry: dict, state: str, note: str = "", now: float | None = None) -> None:
        """Record the outcome of an entry. Failed/skipped entries give their
        remaining time back: the following items move up to `now`."""
        now = self.clock() if now is None else now
        with self.db.tx():
            if state == "aired":
                self.db.x("UPDATE timeline SET state='aired', note=? WHERE id=?", (note, entry["id"]))
                self.db.x("UPDATE items SET play_count=play_count+1, last_played=? WHERE id=?", (now, entry["item_id"]))
            else:
                elapsed = max(0.0, min(now - entry["start"], entry["duration"]))
                self.db.x("UPDATE timeline SET state=?, note=?, duration=? WHERE id=?", (state, note[:300], elapsed, entry["id"]))
                self._reflow(entry["start"], max(now, entry["start"]))

    def skip_current(self) -> bool:
        entry, _ = self.current()
        if not entry:
            return False
        self.mark(entry, "skipped", "skipped from the management UI")
        self.ensure()
        return True

    def rebuild(self) -> None:
        """Throw away everything not yet on air and re-plan (after settings or
        library changes)."""
        now = self.clock()
        with self.db.tx():
            # Audience rows (a vote winner, an approved request, a voting ident) were promised on air:
            # they survive a re-plan and are packed up against what is playing now.
            self.db.x("DELETE FROM timeline WHERE state='scheduled' AND start>? AND origin=''", (now,))
            cur = self.db.one("SELECT start, duration FROM timeline WHERE state IN ('scheduled','aired') AND start<=? "
                              "ORDER BY start DESC LIMIT 1", (now,))
            if cur:
                self._reflow(cur["start"], cur["start"] + cur["duration"])
        self._pool_version = -1
        self.ensure(now)

    def drop_item(self, item_id: int) -> None:
        """Remove an item's future airings (it was disabled, deleted or failed)."""
        now = self.clock()
        with self.db.tx():
            rows = self.db.q("SELECT id FROM timeline WHERE item_id=? AND state='scheduled' AND start>?", (item_id, now))
            if not rows:
                return
            self.db.x("DELETE FROM timeline WHERE item_id=? AND state='scheduled' AND start>?", (item_id, now))
            cur = self.db.one("SELECT start, duration FROM timeline WHERE state IN ('scheduled','aired') AND start<=? "
                              "ORDER BY start DESC LIMIT 1", (now,))
            if cur:
                self._reflow(cur["start"], cur["start"] + cur["duration"])
        self.ensure(now)

    # -- audience placement -------------------------------------------------
    def eligible_videos(self) -> list[dict]:
        """Music videos that may air on this channel right now: what the rotation itself could pick
        (channel tag, enabled, available, weight above zero here). Audience features offer only these."""
        cfg = self._cfg_at(self.clock())
        videos, _ = self._pools()
        return [v for v in videos if self._allowed(v, cfg) and self._weight(v, cfg) > 0]

    def _slot_rows(self, now: float) -> tuple[dict | None, list[dict]]:
        """The entry on air and the scheduled rows after it, with what they are."""
        cur = self.db.one("SELECT * FROM timeline WHERE state IN ('scheduled','aired') AND start<=? AND start+duration>? "
                          "ORDER BY start DESC LIMIT 1", (now, now))
        floor = cur["start"] if cur else now
        rows = self.db.q(
            "SELECT t.id, t.item_id, t.start, t.duration, t.origin, t.ref, COALESCE(i.artist,'') artist, "
            "COALESCE(i.category,'') category FROM timeline t LEFT JOIN items i ON i.id=t.item_id "
            "WHERE t.state='scheduled' AND t.start>? ORDER BY t.start", (floor,))
        return (dict(cur) if cur else None), [dict(r) for r in rows]

    def _slot_ok(self, item: dict, cur: dict | None, rows: list[dict], idx: int, rules: dict, now: float) -> bool:
        """May `item` be placed right after rows[idx] without bending the normal scheduling rules?"""
        key = _artist_key(item["artist"])
        gap = int(rules.get("artist_gap") or 0)
        every = max(1, int(rules.get("every") or 1))
        window = float(rules.get("repeat_minutes") or 0) * 60
        past = [r for r in self._recent(now + 0.001) if r["category"] == "music_video"]
        before = past + [r for r in rows[:idx + 1] if r["category"] == "music_video"]
        after = [r for r in rows[idx + 1:] if r["category"] == "music_video"]
        if gap and key:
            if key in {_artist_key(r["artist"]) for r in before[-gap:]}:
                return False
            if key in {_artist_key(r["artist"]) for r in after[:gap]}:
                return False
        if any(r["item_id"] == item["id"] for r in rows[:idx + 1]):
            return False                                     # already queued ahead of this slot
        if window and any(r["item_id"] == item["id"] and now - r["start"] < window for r in past):
            return False
        if every > 1:                                        # spaced out from other audience picks
            if any(r.get("origin") in AUDIENCE_ORIGINS for r in before[-(every - 1):]):
                return False
            if any(r["origin"] in AUDIENCE_ORIGINS for r in after[:every - 1]):
                return False
        return True

    def insert_priority(self, item_id: int, origin: str, ref: int | None = None, position: int = 1,
                        rules: dict | None = None, duration: float | None = None, now: float | None = None) -> dict | None:
        """Put `item_id` on the timeline directly after the `position`-th upcoming music video, i.e.
        position 1 = "right after the next scheduled song finishes". The entry on air and everything
        already ahead of that point are untouched; the rows behind it move back by its length, all in
        one transaction. With `rules` (requests) the first position at or beyond `position` that
        respects artist gap / repeat window / spacing is used, and None is returned if there is none.
        Later normal airings of the same item are removed so it does not repeat straight away."""
        now = self.clock() if now is None else now
        item = self.db.item(item_id)
        if not item:
            return None
        self.ensure(now)
        length = float(duration or item["duration"] or 0)
        if length <= 0:
            return None
        with self.db.tx():
            cur, rows = self._slot_rows(now)
            vids = [i for i, r in enumerate(rows) if r["category"] == "music_video"]
            chosen: int | None = None
            if rules is None:
                chosen = vids[position - 1] if len(vids) >= position else (len(rows) - 1 if rows else -1)
            else:
                for p in range(position, len(vids) + 1):
                    if self._slot_ok(item, cur, rows, vids[p - 1], rules, now):
                        chosen = vids[p - 1]
                        break
            if chosen is None:
                return None
            if chosen >= 0:
                at = rows[chosen]["start"] + rows[chosen]["duration"]
                behind = [r["id"] for r in rows[chosen + 1:]]
            else:
                at = (cur["start"] + cur["duration"]) if cur else now
                behind = [r["id"] for r in rows]
            for rid in behind:
                self.db.x("UPDATE timeline SET start=start+? WHERE id=?", (length, rid))
            cur_ins = self.db.x("INSERT INTO timeline(item_id, start, duration, origin, ref) VALUES(?,?,?,?,?)",
                                (item_id, at, length, origin, ref))
            row_id = int(cur_ins.lastrowid or 0)
            if item["category"] == "music_video":
                self.db.x("DELETE FROM timeline WHERE item_id=? AND state='scheduled' AND origin='' AND start>?",
                          (item_id, at))
            self._reflow(at, at + length)
        self.ensure(now)
        return {"id": row_id, "item_id": item_id, "start": at, "duration": length, "origin": origin, "ref": ref}

    def remove_row(self, row_id: int, now: float | None = None) -> bool:
        """Take a not-yet-started row off the timeline and close the gap."""
        now = self.clock() if now is None else now
        with self.db.tx():
            r = self.db.one("SELECT id, start FROM timeline WHERE id=? AND state='scheduled' AND start>?", (row_id, now))
            if not r:
                return False
            self.db.x("DELETE FROM timeline WHERE id=?", (row_id,))
            prev = self.db.one("SELECT start, duration FROM timeline WHERE state IN ('scheduled','aired') AND start<? "
                               "ORDER BY start DESC LIMIT 1", (r["start"],))
            if prev:
                self._reflow(prev["start"], prev["start"] + prev["duration"])
        self.ensure(now)
        return True

    def rows(self, ids: list[int]) -> dict[int, dict]:
        """State of specific timeline rows (audience bookkeeping); missing ids mean the row is gone."""
        if not ids:
            return {}
        marks = ",".join("?" * len(ids))
        return {r["id"]: dict(r) for r in self.db.q(
            f"SELECT id, state, start, duration, origin, ref FROM timeline WHERE id IN ({marks})", ids)}

    def last_aired(self, item_id: int) -> float | None:
        r = self.db.one("SELECT MAX(start) s FROM timeline WHERE item_id=? AND state IN ('scheduled','aired') AND start<=?",
                        (item_id, self.clock()))
        return r["s"] if r and r["s"] else None

    # -- views --------------------------------------------------------------
    def _view(self, rows) -> list[dict]:
        out = []
        for r in rows:
            d = dict(r)
            d["end"] = d["start"] + d["duration"]
            out.append(d)
        return out

    _VIEW_SQL = ("SELECT t.id, t.item_id, t.start, t.duration, t.state, t.note, t.origin, t.ref, i.title, i.artist, i.category, "
                 "i.genre, i.year, i.thumbnail, i.video_id, i.source FROM timeline t LEFT JOIN items i ON i.id=t.item_id ")

    def upcoming(self, limit: int = 15, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        return self._view(self.db.q(self._VIEW_SQL + "WHERE t.state='scheduled' AND t.start>? ORDER BY t.start LIMIT ?", (now, limit)))

    def history(self, limit: int = 50, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        return self._view(self.db.q(self._VIEW_SQL + "WHERE t.start+t.duration<=? OR t.state IN ('failed','skipped') "
                                    "ORDER BY t.start DESC LIMIT ?", (now, limit)))

    def guide(self, hours: float, now: float | None = None, back: float = 3600.0) -> list[dict]:
        """What the guide shows for a Jellyfin channel: every planned programme from `back` seconds ago to `hours` ahead,
        with what Jellyfin told us about it (series, season, episode, overview, genres)."""
        now = self.clock() if now is None else now
        rows = self.db.q(
            "SELECT t.start, t.duration, i.title, i.artist, i.year, i.genre, m.kind, m.series, m.season, m.episode, "
            "m.overview, m.genres FROM timeline t LEFT JOIN items i ON i.id=t.item_id "
            "LEFT JOIN jellyfin_meta m ON m.item_id=t.item_id WHERE t.state IN ('scheduled','aired') "
            "AND t.start+t.duration>? AND t.start<? ORDER BY t.start", (now - back, now + hours * 3600))
        return [dict(r) for r in rows]

    def now_playing(self, now: float | None = None) -> dict | None:
        now = self.clock() if now is None else now
        rows = self._view(self.db.q(self._VIEW_SQL + "WHERE t.state IN ('scheduled','aired') AND t.start<=? AND t.start+t.duration>? "
                                    "ORDER BY t.start DESC LIMIT 1", (now, now)))
        if not rows:
            return None
        rows[0]["position"] = now - rows[0]["start"]
        return rows[0]

    def prune(self, keep_days: float = 14) -> None:
        self.db.x("DELETE FROM timeline WHERE start < ?", (self.clock() - keep_days * 86400,))
