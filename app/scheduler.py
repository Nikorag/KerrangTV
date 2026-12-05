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
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .db import DB
from .settings import INTERSTITIAL_CATEGORIES, PRIMARY, Settings

log = logging.getLogger("scheduler")

ELIGIBLE = "enabled=1 AND status IN ('ok','unchecked') AND duration>0"


def _artist_key(a: str) -> str:
    return (a or "").strip().lower()


def _hhmm(s: str) -> int:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        return 0


class _TimelineDB:
    """Each channel has its own timeline table. The scheduler's SQL is written
    against `timeline`; for the other channels the name is swapped here."""

    def __init__(self, db: DB, table: str) -> None:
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


def timeline_table(channel: str) -> str:
    return "timeline" if channel == PRIMARY else f"timeline_{channel}"


class Scheduler:
    def __init__(self, db: DB, settings: Settings, rng: random.Random | None = None,
                 clock: Callable[[], float] = time.time, channel: str = PRIMARY) -> None:
        if not re.fullmatch(r"[a-z0-9_]{1,24}", channel):
            raise ValueError(f"bad channel slug {channel!r}")
        self.channel = channel
        self.table = timeline_table(channel)
        if self.table != "timeline":
            db.x(f"CREATE TABLE IF NOT EXISTS {self.table} (id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL, "
                 "start REAL NOT NULL, duration REAL NOT NULL, state TEXT NOT NULL DEFAULT 'scheduled', "
                 "note TEXT NOT NULL DEFAULT '')")
            db.x(f"CREATE INDEX IF NOT EXISTS {self.table}_start ON {self.table}(start)")
            db = _TimelineDB(db, self.table)   # type: ignore[assignment]
        self.db, self.settings = db, settings
        self.rng = rng or random.Random()
        self.clock = clock
        self._pool_version = -1
        self._videos: list[dict] = []
        self._inters: list[dict] = []

    # -- candidate pools ----------------------------------------------------
    def _pools(self) -> tuple[list[dict], list[dict]]:
        if self._pool_version != self.db.library_version:
            cols = "id, artist, title, genre, year, weight, duration, category, channels"
            marks = ",".join("?" * len(INTERSTITIAL_CATEGORIES))

            def mine(rows) -> list[dict]:
                # an item with no channel list belongs to every channel
                return [d for d in map(dict, rows) if not d["channels"] or self.channel in d["channels"].split(",")]
            self._videos = mine(self.db.q(
                f"SELECT {cols} FROM items WHERE category='music_video' AND {ELIGIBLE} AND weight>0"))
            self._inters = mine(self.db.q(
                f"SELECT {cols} FROM items WHERE category IN ({marks}) AND {ELIGIBLE} AND weight>0",
                INTERSTITIAL_CATEGORIES))
            self._pool_version = self.db.library_version
        return self._videos, self._inters

    # -- themed blocks ------------------------------------------------------
    def active_block(self, ts: float) -> dict | None:
        cfg = self.settings["schedule"]
        blocks = [b for b in cfg.get("blocks") or [] if b.get("enabled")]
        if not blocks:
            return None
        try:
            tz = ZoneInfo(cfg.get("timezone") or "UTC")
        except Exception:  # noqa: BLE001
            tz = ZoneInfo("UTC")
        dt = datetime.fromtimestamp(ts, tz)
        minute, dow = dt.hour * 60 + dt.minute, dt.weekday()
        for b in blocks:
            s, e = _hhmm(b.get("start", "00:00")), _hhmm(b.get("end", "00:00"))
            days = b.get("days") or list(range(7))
            if s < e:
                hit = s <= minute < e and dow in days
            else:  # wraps past midnight: the part after midnight belongs to the previous day
                hit = (minute >= s and dow in days) or (minute < e and (dow - 1) % 7 in days)
            if hit:
                return b
        return None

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
        cfg = self.settings["schedule"]
        videos, inters = self._pools()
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
            "SELECT t.item_id, t.start, COALESCE(i.artist,'') artist, COALESCE(i.category,'music_video') category "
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
            ahead = self.db.one("SELECT COUNT(*) c FROM timeline WHERE start>? AND state='scheduled'", (now,))["c"]
            need = int(cfg.get("lookahead_items") or 20) - ahead
            if not cur:
                need = max(need, 1)
            if need <= 0:
                return
            recent = self._recent(cursor + 0.001)
            for _ in range(need):
                it = self.pick(cursor, recent)
                if not it:
                    break
                self.db.x("INSERT INTO timeline(item_id, start, duration) VALUES(?,?,?)", (it["id"], cursor, it["duration"]))
                recent.append({"item_id": it["id"], "artist": it["artist"], "category": it["category"], "start": cursor})
                cursor += it["duration"]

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
            self.db.x("DELETE FROM timeline WHERE state='scheduled' AND start>?", (now,))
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

    # -- views --------------------------------------------------------------
    def _view(self, rows) -> list[dict]:
        out = []
        for r in rows:
            d = dict(r)
            d["end"] = d["start"] + d["duration"]
            out.append(d)
        return out

    _VIEW_SQL = ("SELECT t.id, t.item_id, t.start, t.duration, t.state, t.note, i.title, i.artist, i.category, "
                 "i.genre, i.year, i.thumbnail, i.video_id, i.source FROM timeline t LEFT JOIN items i ON i.id=t.item_id ")

    def upcoming(self, limit: int = 15, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        return self._view(self.db.q(self._VIEW_SQL + "WHERE t.state='scheduled' AND t.start>? ORDER BY t.start LIMIT ?", (now, limit)))

    def history(self, limit: int = 50, now: float | None = None) -> list[dict]:
        now = self.clock() if now is None else now
        return self._view(self.db.q(self._VIEW_SQL + "WHERE t.start+t.duration<=? OR t.state IN ('failed','skipped') "
                                    "ORDER BY t.start DESC LIMIT ?", (now, limit)))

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
