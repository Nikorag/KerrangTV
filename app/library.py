"""Content library: ingestion, de-duplication, manifests, availability checks."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import stills
from .db import Database
from .settings import CATEGORIES, CHANNELS, INTERSTITIAL_CATEGORIES, Settings
from .catalogue import resolve_library
from .youtube import YouTube, YouTubeError, parse_playlist_id, parse_video_id, thumb_url, watch_url

log = logging.getLogger("library")

MEDIA_EXT = {".mp4", ".mkv", ".mov", ".ts", ".m4v", ".webm", ".avi", ".mpg", ".mpeg", ".flv"}


class IngestError(ValueError):
    pass


def norm_category(c: Any) -> str:
    c = str(c or "music_video").strip().lower().replace(" ", "_").replace("-", "_")
    aliases = {"video": "music_video", "videos": "music_video", "music_videos": "music_video", "music": "music_video", "musicvideo": "music_video", "idents": "ident",
               "bumpers": "bumper", "station_bumper": "bumper", "advert": "promo", "ad": "promo",
               "promotional": "promo", "promos": "promo", "interstitials": "interstitial"}
    c = aliases.get(c, c)
    return c if c in CATEGORIES else "other"


def norm_channels(v: Any, known_names: dict[str, str] | None = None) -> str:
    """'' (every channel) or a comma-separated list of known channel slugs.
    Accepts a list, or text split on commas/spaces/semicolons/pipes. `known_names` maps each channel's slug to its
    name (the channels that exist now); a name or slug both match."""
    if v is None:
        return ""
    parts = v if isinstance(v, (list, tuple)) else re.split(r"[,;|\s]+", str(v))
    if known_names is None:
        known_names = {c["slug"]: str(c.get("channel", {}).get("name") or c["slug"]) for c in CHANNELS}
    known = list(known_names)
    alias = {"p-rock": "prock", "p_rock": "prock", "kerrang!": "kerrang", "all": "", "*": ""}
    for slug, name in known_names.items():
        alias.setdefault(re.sub(r"[^a-z0-9]+", "", name.lower()), slug)
    out = []
    for raw in parts:
        slug = str(raw).strip().lower()
        slug = alias.get(slug, alias.get(re.sub(r"[^a-z0-9]+", "", slug), slug))
        if not slug:
            continue
        if slug not in known:
            raise IngestError(f"unknown channel {raw!r} (channels: {', '.join(known)})")
        if slug not in out:
            out.append(slug)
    return "" if len(out) == len(known) else ",".join(out)


def _num(v: Any, default: float | None = None) -> float | None:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def parse_duration(v: Any) -> float:
    """Accept seconds, 'm:ss' or 'h:mm:ss'."""
    if isinstance(v, (int, float)):
        return max(0.0, float(v))
    s = str(v or "").strip()
    if re.match(r"^\d+(:\d{1,2}){1,2}$", s):
        total = 0.0
        for part in s.split(":"):
            total = total * 60 + int(part)
        return total
    return max(0.0, _num(s, 0.0) or 0.0)


def parse_manifest(text: str, fmt: str = "auto") -> list[dict[str, Any]]:
    """Parse a JSON or CSV manifest into a list of raw item dicts."""
    text = (text or "").lstrip("﻿").strip()
    if not text:
        raise IngestError("manifest is empty")
    if fmt == "auto":
        fmt = "json" if text[0] in "[{" else "csv"
    if fmt == "json":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise IngestError(f"invalid JSON: {e}") from e
        if isinstance(data, dict):
            data = data.get("items")
        if not isinstance(data, list):
            raise IngestError("JSON manifest must be a list or an object with an 'items' list")
        return [d for d in data if isinstance(d, dict)]
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        raise IngestError("CSV manifest has no rows (a header line is required)")
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in rows]


class Jobs:
    """In-memory progress tracking for long imports (polled by the UI)."""

    def __init__(self) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.tasks: set[asyncio.Task] = set()

    def new(self, kind: str, total: int = 0) -> dict[str, Any]:
        j = {"id": uuid.uuid4().hex[:12], "kind": kind, "total": total, "done": 0, "added": 0, "duplicates": 0,
             "errors": [], "finished": False, "started": time.time()}
        self.jobs[j["id"]] = j
        for old in sorted(self.jobs.values(), key=lambda x: x["started"])[:-30]:
            self.jobs.pop(old["id"], None)
        return j

    def spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    async def cancel(self) -> None:
        for t in list(self.tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


class Library:
    def __init__(self, db: Database, settings: Settings, yt: YouTube, media_dir: Path, ffprobe: str = "ffprobe",
                 ffmpeg: str = "ffmpeg") -> None:
        self.ffmpeg = ffmpeg
        self.db, self.settings, self.yt = db, settings, yt
        self.media_dir = Path(media_dir)
        self.ffprobe = ffprobe
        self.jobs = Jobs()
        self.still_state = {"running": False}
        self.check_state = {"running": False, "last_run": None, "last_result": "", "checked_total": 0}
        self.on_unavailable = None      # callback(item_id): lets the scheduler drop future airings
        # {slug: name} of the channels that exist now (set by the channel registry); None = the built-in three
        self.known_channels: Callable[[], dict[str, str] | None] = lambda: None

    # -- queries ------------------------------------------------------------
    def list_items(self, q: str = "", category: str = "", status: str = "", genre: str = "", enabled: str = "",
                   sort: str = "artist", limit: int = 100, offset: int = 0, channel: str = "",
                   library: int | None = None, unassigned: bool = False) -> dict[str, Any]:
        where: list[str] = ["source NOT IN ('system','jellyfin')"]    # the voting ident and Jellyfin programmes are not library content
        args: list[Any] = []
        if unassigned:      # music videos in no library: no channel can play them
            where.append("category='music_video' AND id NOT IN (SELECT item_id FROM library_items)")
        if library is not None:
            where.append("id IN (SELECT item_id FROM library_items WHERE library_id=?)")
            args.append(int(library))
        if channel:
            # interstitials follow their attachments; music videos the item's own channel list
            where.append("((category IN ('ident','bumper','interstitial','promo') AND id IN "
                         "(SELECT item_id FROM channel_assets WHERE channel=?)) OR (category NOT IN "
                         "('ident','bumper','interstitial','promo') AND (channels = '' OR (',' || channels || ',') LIKE ?)))")
            args += [channel, f"%,{channel},%"]
        if q:
            where.append("(title LIKE ? OR artist LIKE ? OR video_id = ?)")
            args += [f"%{q}%", f"%{q}%", q]
        if category == "interstitials":
            where.append("category IN ('ident','bumper','interstitial','promo')")
        elif category:
            where.append("category = ?"); args.append(category)
        if status == "problem":
            where.append("status NOT IN ('ok','unchecked')")
        elif status:
            where.append("status = ?"); args.append(status)
        if genre:
            where.append("genre = ?"); args.append(genre)
        if enabled in ("0", "1"):
            where.append("enabled = ?"); args.append(int(enabled))
        order = {"artist": "artist COLLATE NOCASE, title COLLATE NOCASE", "title": "title COLLATE NOCASE",
                 "year": "year, artist COLLATE NOCASE", "added": "added_at DESC, id DESC", "plays": "play_count DESC",
                 "duration": "duration", "checked": "last_checked", "status": "status, artist COLLATE NOCASE"}.get(sort, "artist COLLATE NOCASE")
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = self.db.one(f"SELECT COUNT(*) c FROM items{w}", args)["c"]
        rows = [dict(r) for r in self.db.q(f"SELECT * FROM items{w} ORDER BY {order} LIMIT ? OFFSET ?",
                                           (*args, int(limit), int(offset)))]
        inter = [r["id"] for r in rows if r["category"] in INTERSTITIAL_CATEGORIES]
        if inter:       # an ident's channel list is what it is attached to
            marks = ",".join("?" * len(inter))
            att: dict[int, list[str]] = {}
            for a in self.db.q(f"SELECT item_id, channel FROM channel_assets WHERE item_id IN ({marks}) ORDER BY channel", inter):
                att.setdefault(a["item_id"], []).append(a["channel"])
            for r in rows:
                if r["id"] in att or r["category"] in INTERSTITIAL_CATEGORIES:
                    r["channels"] = ",".join(att.get(r["id"], []))
        return {"total": total, "items": rows}

    def counts(self) -> dict[str, int]:
        r = self.db.one("""
            SELECT COUNT(*) total,
              SUM(CASE WHEN category='music_video' THEN 1 ELSE 0 END) videos,
              SUM(CASE WHEN category='music_video' AND enabled=1 AND status IN ('ok','unchecked') AND duration>0 THEN 1 ELSE 0 END) videos_available,
              SUM(CASE WHEN category IN ('ident','bumper','interstitial','promo') THEN 1 ELSE 0 END) interstitials,
              SUM(CASE WHEN category IN ('ident','bumper','interstitial','promo') AND enabled=1 AND status IN ('ok','unchecked') AND duration>0 THEN 1 ELSE 0 END) interstitials_available,
              SUM(CASE WHEN status NOT IN ('ok','unchecked') THEN 1 ELSE 0 END) unavailable,
              SUM(CASE WHEN status='unchecked' THEN 1 ELSE 0 END) unchecked,
              SUM(CASE WHEN enabled=0 THEN 1 ELSE 0 END) disabled
            FROM items WHERE source NOT IN ('system','jellyfin')""")
        return {k: int(r[k] or 0) for k in r.keys()}

    def facets(self) -> dict[str, list]:
        return {
            "genres": [r["genre"] for r in self.db.q("SELECT DISTINCT genre FROM items WHERE genre<>'' AND source NOT IN ('system','jellyfin') ORDER BY genre")],
            "categories": CATEGORIES,
        }

    def export(self) -> dict[str, Any]:
        keys = ("source", "video_id", "location", "title", "artist", "duration", "year", "genre", "category",
                "weight", "enabled", "status", "channels")
        return {"version": 1, "exported_at": time.time(),
                "items": [{k: r[k] for k in keys} for r in self.db.q("SELECT * FROM items WHERE source NOT IN ('system','jellyfin') ORDER BY artist, title")]}

    # -- insertion ----------------------------------------------------------
    def _target(self, library: Any) -> int | None:
        """The library a new track is meant for (id or slug); None means the default library."""
        if library in (None, ""):
            return None
        lid = resolve_library(self.db, library)
        if lid is None:
            raise IngestError(f"no such library: {library}")
        return lid

    def _join(self, item: dict[str, Any] | int, target: int | None) -> None:
        """A track that is already in the catalogue is shared into the target library rather than added again."""
        row = item if isinstance(item, dict) else self.db.item(item)
        if target is not None and row and row["category"] == "music_video":
            self.db.link_item(row["id"], [target])

    def add_record(self, rec: dict[str, Any], via: str = "manual", library: Any = None) -> tuple[int | None, str]:
        """Insert a fully described item into a library (`library`, or rec["library"], else the default one).
        Returns (id, 'added'|'duplicate'); a duplicate is linked into that library, not stored twice."""
        target = self._target(library if library not in (None, "") else rec.get("library"))
        source = str(rec.get("source") or "youtube").lower()
        vid = None
        location = None
        if source == "youtube":
            vid = parse_video_id(str(rec.get("video_id") or rec.get("id") or "")) or parse_video_id(str(rec.get("url") or ""))
            if not vid:
                raise IngestError(f"invalid YouTube URL or id: {rec.get('url') or rec.get('video_id') or ''!r}")
            found = self.db.item_by_video(vid)
            if found:
                self._join(found, target)
                return found["id"], "duplicate"
        elif source in ("local", "url"):
            location = str(rec.get("location") or rec.get("path") or rec.get("url") or "").strip()
            if not location:
                raise IngestError("local/url items need a location")
            if source == "url" and not re.match(r"^https?://", location):
                raise IngestError("url items need an http(s) location")
            dup = self.db.one("SELECT id FROM items WHERE source=? AND location=?", (source, location))
            if dup:
                self._join(dup["id"], target)
                return dup["id"], "duplicate"
        else:
            raise IngestError(f"unknown source {source!r}")
        year = _num(rec.get("year"))
        weight = _num(rec.get("weight"), 1.0)
        enabled = rec.get("enabled", 1)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() not in ("0", "false", "no", "")
        status = str(rec.get("status") or ("unchecked" if source == "youtube" else "ok"))
        item_id = self.db.insert_item(
            source=source, video_id=vid, location=location,
            title=str(rec.get("title") or "").strip()[:300], artist=str(rec.get("artist") or "").strip()[:200],
            duration=parse_duration(rec.get("duration")), thumbnail=rec.get("thumbnail") or (thumb_url(vid) if vid else ""),
            year=int(year) if year and 1900 < year < 2100 else None,
            genre=str(rec.get("genre") or "").strip().lower()[:60], category=norm_category(rec.get("category")),
            weight=max(0.0, min(float(weight if weight is not None else 1.0), 100.0)), enabled=1 if enabled else 0,
            status=status if status in ("ok", "unchecked") else "unchecked",
            status_detail="", added_via=via, channels=norm_channels(rec.get("channels"), self.known_channels()),
            libraries=None if target is None else [target],
        )
        return item_id, "added"

    async def add_youtube(self, url: str, overrides: dict[str, Any] | None = None, via: str = "url") -> tuple[dict, str]:
        """Add one YouTube video, fetching and validating its metadata."""
        vid = parse_video_id(url)
        if not vid:
            raise IngestError(f"not a valid YouTube video URL: {url.strip()[:120]!r}")
        o = {k: v for k, v in (overrides or {}).items() if v not in (None, "")}
        existing = self.db.item_by_video(vid)
        if existing:
            self._join(existing, self._target(o.get("library")))
            return existing, "duplicate"
        try:
            meta = await self.yt.metadata(vid)
        except YouTubeError as e:
            if e.transient:
                # YouTube is unreachable/rate limiting: keep the item, validate later.
                meta = {"title": "", "artist": "", "duration": 0, "year": None, "status": "unchecked", "status_detail": e.detail}
            else:
                raise IngestError(f"{vid}: {e.status} - {e.detail}") from e
        rec = {"source": "youtube", "video_id": vid, "title": meta["title"], "artist": meta["artist"],
               "duration": meta["duration"], "year": meta.get("year") or meta.get("upload_year"), **o}
        item_id, _ = self.add_record(rec, via=via)
        self.db.update_item(item_id, status=meta["status"], status_detail=meta.get("status_detail") or "",
                            last_checked=time.time() if meta["status"] != "unchecked" else None)
        return self.db.item(item_id), "added"

    # -- bulk imports (background jobs) -------------------------------------
    def import_urls(self, text: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        urls = [u for u in re.split(r"[\s,]+", text or "") if u]
        job = self.jobs.new("urls", len(urls))

        async def run() -> None:
            for u in urls:
                try:
                    if parse_playlist_id(u) and not parse_video_id(u):
                        await self._import_playlist(u, overrides, job)
                    else:
                        _, res = await self.add_youtube(u, overrides, via="list")
                        job["added" if res == "added" else "duplicates"] += 1
                except (IngestError, YouTubeError) as e:
                    job["errors"].append(str(e)[:300])
                job["done"] += 1
                await asyncio.sleep(0.5)
            job["finished"] = True

        self.jobs.spawn(self._guard(run(), job))
        return job

    def import_playlist(self, url: str, overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        if not parse_playlist_id(url):
            raise IngestError("not a valid YouTube playlist URL")
        job = self.jobs.new("playlist")

        async def run() -> None:
            await self._import_playlist(url, overrides, job)
            job["finished"] = True

        self.jobs.spawn(self._guard(run(), job))
        return job

    async def _import_playlist(self, url: str, overrides: dict[str, Any] | None, job: dict[str, Any]) -> None:
        pl = await self.yt.playlist(url)
        job["title"] = pl["title"]
        entries = pl["entries"]
        job["total"] += len(entries)
        o = {k: v for k, v in (overrides or {}).items() if v not in (None, "")}
        for e in entries:
            try:
                # Flat playlist data already has title/duration; the availability
                # checker validates each video later without hammering YouTube now.
                _, res = self.add_record({"source": "youtube", **e, **o}, via=f"playlist:{pl['title'][:60]}")
                job["added" if res == "added" else "duplicates"] += 1
            except IngestError as err:
                job["errors"].append(str(err)[:300])
            job["done"] += 1
        await asyncio.sleep(0)

    def import_manifest(self, text: str, fmt: str = "auto", via: str = "manifest", library: Any = None) -> dict[str, Any]:
        rows = parse_manifest(text, fmt)
        if library not in (None, ""):
            self._target(library)                # fail now, not row by row
            rows = [{**r, "library": library} for r in rows]
        job = self.jobs.new("manifest", len(rows))

        async def run() -> None:
            for i, rec in enumerate(rows):
                try:
                    src = str(rec.get("source") or "youtube").lower()
                    has_meta = bool(rec.get("title")) and parse_duration(rec.get("duration")) > 0
                    if src == "youtube" and not has_meta:
                        url = str(rec.get("url") or rec.get("video_id") or rec.get("id") or "")
                        _, res = await self.add_youtube(url, rec, via=via)
                        await asyncio.sleep(0.5)
                    else:
                        _, res = self.add_record(rec, via=via)
                    job["added" if res == "added" else "duplicates"] += 1
                except (IngestError, YouTubeError) as e:
                    job["errors"].append(f"row {i + 1}: {e}"[:300])
                job["done"] += 1
                if i % 50 == 0:
                    await asyncio.sleep(0)
            job["finished"] = True

        self.jobs.spawn(self._guard(run(), job))
        return job

    async def _guard(self, coro, job: dict[str, Any]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("import job failed")
            job["errors"].append(str(e)[:300])
        finally:
            job["finished"] = True

    def seed(self, path: Path) -> int:
        """Load the bundled manifest on first start (synchronous, no network)."""
        rows = parse_manifest(Path(path).read_text(encoding="utf-8"), "json")
        added = 0
        with self.db.tx():
            for rec in rows:
                try:
                    _, res = self.add_record(rec, via="seed")
                    added += res == "added"
                except IngestError as e:
                    log.warning("seed row skipped: %s", e)
        return added

    # -- local media --------------------------------------------------------
    async def probe_duration(self, path: str) -> float:
        try:
            p = await asyncio.create_subprocess_exec(
                self.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 30)
            return max(0.0, float(out.decode().strip() or 0))
        except (TimeoutError, OSError, ValueError):
            return 0.0

    async def scan_local(self, category: str = "ident") -> dict[str, int]:
        """Register media files found under MEDIA_DIR. Sub-folder names matching a
        category (idents/, bumpers/, promos/, videos/ ...) set the category."""
        added = dup = bad = 0
        for f in sorted(self.media_dir.rglob("*")):
            if not f.is_file() or f.suffix.lower() not in MEDIA_EXT:
                continue
            rel = str(f.relative_to(self.media_dir))
            if self.db.one("SELECT 1 FROM items WHERE source='local' AND location=?", (rel,)):
                dup += 1
                continue
            dur = await self.probe_duration(str(f))
            if dur <= 0:
                bad += 1
                continue
            cat = norm_category(f.parent.name) if f.parent != self.media_dir else norm_category(category)
            if cat == "other" and f.parent != self.media_dir:
                cat = norm_category(category)
            stem = f.stem.replace("_", " ")
            artist, _, title = stem.partition(" - ")
            if not title:
                artist, title = ("" if cat == "music_video" else "Station"), stem
            self.add_record({"source": "local", "location": rel, "title": title, "artist": artist, "duration": dur,
                             "category": cat, "status": "ok"}, via="local-scan")
            added += 1
        return {"added": added, "duplicates": dup, "unreadable": bad}

    def local_path(self, item: dict) -> Path:
        p = Path(item["location"])
        return p if p.is_absolute() else self.media_dir / p

    # -- availability -------------------------------------------------------
    async def check_item(self, item: dict) -> str:
        """Re-validate one item and persist the result. Returns the new status,
        or 'transient' when YouTube could not be asked (nothing is changed)."""
        now = time.time()
        if item["source"] == "local":
            ok = self.local_path(item).is_file()
            self.db.update_item(item["id"], status="ok" if ok else "unavailable",
                                status_detail="" if ok else "file missing", last_checked=now,
                                fail_count=0 if ok else item["fail_count"])
            if not ok:
                self._gone(item)
            return "ok" if ok else "unavailable"
        if item["source"] != "youtube":
            self.db.update_item(item["id"], last_checked=now)
            return item["status"]
        try:
            meta = await self.yt.metadata(item["video_id"])
        except YouTubeError as e:
            if e.transient:
                return "transient"
            self.db.update_item(item["id"], status=e.status, status_detail=e.detail, last_checked=now)
            log.info("item unavailable", extra={"item": item["id"], "video": item["video_id"], "status": e.status})
            self._gone(item)
            return e.status
        upd: dict[str, Any] = {"status": meta["status"], "status_detail": meta.get("status_detail") or "",
                               "last_checked": now}
        if meta["status"] == "ok":
            upd["fail_count"] = 0
        if meta["duration"] > 0 and abs(meta["duration"] - (item["duration"] or 0)) > 1:
            upd["duration"] = meta["duration"]          # fix wrong/missing metadata
        if not item["title"] and meta["title"]:
            upd["title"] = meta["title"]
        if not item["artist"] and meta["artist"]:
            upd["artist"] = meta["artist"]
        if not item["year"] and (meta.get("year") or meta.get("upload_year")):
            upd["year"] = meta.get("year") or meta.get("upload_year")
        if not item["thumbnail"]:
            upd["thumbnail"] = meta["thumbnail"]
        self.db.update_item(item["id"], **upd)
        if meta["status"] != "ok":
            self._gone(item)
        return meta["status"]

    def _gone(self, item: dict) -> None:
        if self.on_unavailable and item["status"] in ("ok", "unchecked"):
            try:
                self.on_unavailable(item["id"])
            except Exception:  # noqa: BLE001
                log.exception("on_unavailable hook failed")

    async def check_batch(self, ids: list[int] | None = None, limit: int = 6, pause: float = 1.5) -> dict[str, Any]:
        """Check specific items, or the `limit` most overdue ones."""
        if self.check_state["running"]:
            return {"skipped": "a check is already running"}
        if ids is None and time.time() < self.yt.rate_limited_until:
            return {"skipped": "backing off after YouTube rate limiting"}
        self.check_state["running"] = True
        res = {"checked": 0, "ok": 0, "problems": 0, "transient": 0}
        try:
            if ids is not None:
                rows = [self.db.item(i) for i in ids]
                rows = [r for r in rows if r]
            else:
                cutoff = time.time() - self.settings["checks"]["recheck_hours"] * 3600
                rows = [dict(r) for r in self.db.q(
                    "SELECT * FROM items WHERE source NOT IN ('system','jellyfin') AND (last_checked IS NULL OR last_checked < ?) "
                    "ORDER BY (status='unchecked') DESC, last_checked IS NOT NULL, last_checked LIMIT ?", (cutoff, limit))]
            for i, item in enumerate(rows):
                st = await self.check_item(item)
                if st == "transient":
                    res["transient"] += 1
                    if time.time() < self.yt.rate_limited_until or res["transient"] >= 3:
                        break       # stop hammering; try again next cycle
                else:
                    res["checked"] += 1
                    res["ok" if st == "ok" else "problems"] += 1
                if i < len(rows) - 1:
                    await asyncio.sleep(pause)
        finally:
            self.check_state.update(running=False, last_run=time.time(), last_result=json.dumps(res))
            self.check_state["checked_total"] += res["checked"]
        return res

    # -- still-image videos ---------------------------------------------------
    async def _still_source(self, item: dict) -> tuple[str, dict[str, str]] | None:
        """Something ffmpeg can seek in cheaply: the local file, or YouTube's smallest video-only stream."""
        if item["source"] == "local":
            p = self.local_path(item)
            return (str(p), {}) if p.is_file() else None
        if item["source"] == "youtube" and item["video_id"]:
            info = await self.yt._extract(watch_url(item["video_id"]),
                                          format="wv*[height>=144][vcodec^=avc1]/wv*[height>=144]/w[height>=144]/w")
            f = (info.get("requested_formats") or [info])[0]
            return (f["url"], dict(f.get("http_headers") or info.get("http_headers") or {})) if f.get("url") else None
        return None

    async def scan_still(self, item: dict) -> str:
        """Analyse one item and remember the verdict. Returns still | moving | unknown | transient."""
        try:
            src = await self._still_source(item)
        except YouTubeError as e:
            if e.transient:
                return "transient"
            src = None
        if not src:
            return "unknown"
        res = await stills.analyse(self.ffmpeg, src[0], float(item["duration"] or 0), src[1])
        old = self.db.one("SELECT kept FROM stills WHERE item_id=?", (item["id"],))
        self.db.x("INSERT INTO stills(item_id, verdict, motion, changed, samples, scanned_at, kept) VALUES(?,?,?,?,?,?,?) "
                  "ON CONFLICT(item_id) DO UPDATE SET verdict=excluded.verdict, motion=excluded.motion, changed=excluded.changed, "
                  "samples=excluded.samples, scanned_at=excluded.scanned_at, kept=excluded.kept",
                  (item["id"], res["verdict"], res["motion"], res["changed"], res["samples"], time.time(),
                   old["kept"] if old and res["verdict"] == "still" else 0))
        return res["verdict"]

    def still_candidates(self, scope: str = "unscanned") -> list[dict]:
        where = "i.source IN ('youtube','local') AND i.category='music_video'"
        if scope != "all":
            where += " AND s.item_id IS NULL"
        return [dict(r) for r in self.db.q(
            f"SELECT i.* FROM items i LEFT JOIN stills s ON s.item_id=i.id WHERE {where} ORDER BY i.id")]

    def start_still_scan(self, ids: list[int] | None = None, scope: str = "unscanned") -> dict[str, Any]:
        rows = [r for r in (self.db.item(i) for i in ids) if r] if ids is not None else self.still_candidates(scope)
        job = self.jobs.new("stills", len(rows))
        job["found"] = 0

        async def run() -> None:
            if self.still_state["running"]:
                job["errors"].append("a scan is already running")
                job["finished"] = True
                return
            self.still_state["running"] = True
            transient = 0
            try:
                for item in rows:
                    v = await self.scan_still(dict(item))
                    if v == "transient":
                        transient += 1
                        if time.time() < self.yt.rate_limited_until or transient >= 3:
                            job["errors"].append("stopped early: YouTube could not be reached or is rate limiting; run it again later")
                            break
                    else:
                        job["found"] += v == "still"
                    job["done"] += 1
                    await asyncio.sleep(0.5)
            finally:
                self.still_state["running"] = False
                job["finished"] = True

        self.jobs.spawn(self._guard(run(), job))
        return job

    def stills(self) -> dict[str, Any]:
        rows = [dict(r) for r in self.db.q(
            "SELECT i.id, i.artist, i.title, i.year, i.duration, i.thumbnail, i.source, i.video_id, i.enabled, "
            "s.motion, s.changed, s.scanned_at FROM stills s JOIN items i ON i.id=s.item_id "
            "WHERE s.verdict='still' AND s.kept=0 ORDER BY i.artist COLLATE NOCASE, i.title COLLATE NOCASE")]
        counts = {r["verdict"]: r["c"] for r in self.db.q("SELECT verdict, COUNT(*) c FROM stills GROUP BY verdict")}
        return {"items": rows, "scanned": counts, "unscanned": len(self.still_candidates()), "running": self.still_state["running"]}

    def keep_stills(self, ids: list[int]) -> None:
        for i in ids:
            self.db.x("UPDATE stills SET kept=1 WHERE item_id=?", (int(i),))

    def start_check(self, ids: list[int] | None, limit: int = 6) -> dict[str, Any]:
        job = self.jobs.new("check", len(ids) if ids is not None else limit)

        async def run() -> None:
            r = await self.check_batch(ids, limit)
            job.update(done=job["total"], result=r)
            job["finished"] = True

        self.jobs.spawn(self._guard(run(), job))
        return job
