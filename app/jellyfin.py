"""Jellyfin as a programme source for a channel.

A *Jellyfin channel* plays films and episodes from a Jellyfin server, picked by tag. Everything else about a channel
(timeline pinned to the clock, one ffmpeg per programme, logo burned into the feed, guide, M3U) is shared with the
music channels; this module only knows how to talk to Jellyfin and how to turn what it returns into rows the
scheduler can use:

  * `Jellyfin`      the HTTP client: connection test, tag list, "which items carry these tags", stream URL
  * `fetch`         tag filter -> normalised `Programme`s (a tagged *series* brings its episodes with it)
  * `JellyfinSync`  writes programmes into `items` (source='jellyfin', category='programme'), the channel's own
                    library and `jellyfin_meta` (what the guide shows), and takes away what no longer matches

Nothing is downloaded or stored. The stream URL points ffmpeg at Jellyfin's original-file endpoint; the API key goes in
a request header, never in a URL, so it cannot end up in a playlist, a guide or a log line.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp

from .db import Database

log = logging.getLogger("jellyfin")

PROGRAMME = "programme"                  # items.category of everything that came from Jellyfin
SOURCE = "jellyfin"                      # items.source
TYPES = ("Movie", "Episode", "Video")    # what a channel may play
PAGE = 500
TAG_MODES = ("any", "all")
MAX_TAGS = 40
FIELDS = "Overview,Genres,Tags"


class JellyfinError(Exception):
    """Jellyfin could not be asked, or refused. `status` is the HTTP status the management API answers with."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Programme:
    jf_id: str
    kind: str                       # Movie | Episode | Video
    name: str
    seconds: float
    series: str = ""
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    overview: str = ""
    genres: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


def clean_source(raw: Any) -> dict[str, Any]:
    """Validate a channel's Jellyfin settings: {tags, tag_mode, types}. Raises ValueError with a message for the UI."""
    if not isinstance(raw, dict):
        raise ValueError("jellyfin settings must be an object with tags, tag_mode and types")
    tags_in = raw.get("tags")
    if isinstance(tags_in, str):
        tags_in = tags_in.split(",")
    if not isinstance(tags_in, list) or any(not isinstance(t, str) for t in tags_in):
        raise ValueError("tags must be a list of tag names")
    tags: list[str] = []
    for t in tags_in:
        t = " ".join(t.split())
        if t and t.lower() not in {x.lower() for x in tags}:
            tags.append(t)
    if not tags:
        raise ValueError("choose at least one tag")
    if len(tags) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags")
    if any("|" in t or len(t) > 100 for t in tags):
        raise ValueError("a tag cannot contain '|' or be longer than 100 characters")
    mode = str(raw.get("tag_mode") or "any").lower()
    if mode not in TAG_MODES:
        raise ValueError("tag_mode must be 'any' (at least one of the tags) or 'all' (every tag)")
    types_in = raw.get("types")
    types = list(TYPES) if types_in in (None, [], "") else types_in
    if not isinstance(types, list) or any(t not in TYPES for t in types):
        raise ValueError(f"types must be a list of: {', '.join(TYPES)}")
    return {"tags": tags, "tag_mode": mode, "types": [t for t in TYPES if t in types]}


class Jellyfin:
    """The Jellyfin HTTP API, for one server. With no URL or key configured, `configured` is False and nothing else is
    called."""

    def __init__(self, url: str, api_key: str, timeout: float = 30.0) -> None:
        self.url = (url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None

    @property
    def configured(self) -> bool:
        return bool(self.url and self.api_key)

    @property
    def host(self) -> str:
        """Where the server is, for display: no credentials, no path."""
        u = urlparse(self.url)
        return f"{u.scheme}://{u.hostname}{':' + str(u.port) if u.port else ''}" if u.hostname else ""

    # -- plumbing -------------------------------------------------------------
    def auth_headers(self) -> dict[str, str]:
        """Both header forms Jellyfin accepts (the modern Authorization scheme and the older X-Emby-Token)."""
        return {"Authorization": f'MediaBrowser Token="{self.api_key}"', "X-Emby-Token": self.api_key}

    def stream_url(self, jf_id: str) -> str:
        """The item's original file, served with range support so ffmpeg can seek. Needs `auth_headers()`."""
        return f"{self.url}/Videos/{quote(str(jf_id), safe='')}/stream?static=true"

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout),
                                                  headers={"Accept": "application/json", **self.auth_headers()})
        return self._session

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if not self.configured:
            raise JellyfinError("Jellyfin is not configured: set JELLYFIN_URL and JELLYFIN_API_KEY", 400)
        try:
            async with self._http().get(self.url + path, params=params) as r:
                if r.status in (401, 403):
                    raise JellyfinError("Jellyfin refused the API key (check JELLYFIN_API_KEY)")
                if r.status >= 400:
                    raise JellyfinError(f"Jellyfin answered {r.status} for {path}")
                return await r.json(content_type=None)
        except JellyfinError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            raise JellyfinError(f"could not reach Jellyfin at {self.host}: {type(e).__name__}") from e

    # -- questions ------------------------------------------------------------
    async def info(self) -> dict[str, Any]:
        d = await self._get("/System/Info")
        return {"name": d.get("ServerName") or "", "version": d.get("Version") or ""}

    async def reachable(self) -> bool:
        try:
            await self._get("/System/Info")
            return True
        except JellyfinError:
            return False

    async def tags(self, types: list[str] | None = None) -> list[str]:
        """Every tag in use on films, series, episodes and videos, alphabetically."""
        inc = ",".join(dict.fromkeys([*(types or TYPES), "Series"]))
        d = await self._get("/Items/Filters", {"IncludeItemTypes": inc, "Recursive": "true"})
        return sorted({str(t).strip() for t in (d.get("Tags") or []) if str(t).strip()}, key=str.lower)

    async def _items(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        start = 0
        while True:
            d = await self._get("/Items", {**params, "Recursive": "true", "Fields": FIELDS, "StartIndex": start,
                                           "Limit": PAGE})
            page = d.get("Items") or []
            out += page
            start += len(page)
            if not page or start >= int(d.get("TotalRecordCount") or 0):
                return out

    async def fetch(self, tags: list[str], tag_mode: str = "any", types: list[str] | None = None) -> list[Programme]:
        """The programmes carrying these tags. A tagged series stands for all its episodes (when Episode is wanted).
        'any' keeps items with at least one of the tags, 'all' only those with every one. Items with no length, or
        that Jellyfin knows of but has no file for, are left out."""
        types = [t for t in (types or TYPES) if t in TYPES] or list(TYPES)
        want = {t.lower() for t in tags}
        need_all = tag_mode == "all"

        def match(item_tags: list[str]) -> bool:
            have = {str(t).lower() for t in item_tags}
            return want <= have if need_all else bool(want & have)

        include = list(types) + (["Series"] if "Episode" in types else [])
        # the server narrows by the first tag ('all') or any of them ('any'); the exact rule is applied here
        server_tags = tags[:1] if need_all else tags
        raw = await self._items({"IncludeItemTypes": ",".join(include), "Tags": "|".join(server_tags)})
        found: dict[str, Programme] = {}
        for it in raw:
            if not match(it.get("Tags") or []):
                continue
            if it.get("Type") == "Series":
                for ep in await self._items({"ParentId": it["Id"], "IncludeItemTypes": "Episode"}):
                    p = _programme(ep, series=it.get("Name") or "")
                    if p:
                        found.setdefault(p.jf_id, p)
            elif it.get("Type") in types:
                p = _programme(it)
                if p:
                    found.setdefault(p.jf_id, p)
        return list(found.values())


def _programme(it: dict[str, Any], series: str = "") -> Programme | None:
    seconds = float(it.get("RunTimeTicks") or 0) / 10_000_000
    if seconds < 1 or not it.get("Id") or it.get("LocationType") == "Virtual":
        return None
    kind = str(it.get("Type") or "Video")
    year = it.get("ProductionYear")
    return Programme(
        jf_id=str(it["Id"]), kind=kind, name=str(it.get("Name") or "").strip() or "Untitled", seconds=seconds,
        series=(str(it.get("SeriesName") or "") or series).strip() if kind == "Episode" else "",
        season=it.get("ParentIndexNumber") if kind == "Episode" else None,
        episode=it.get("IndexNumber") if kind == "Episode" else None,
        year=int(year) if isinstance(year, int) and year > 0 else None,
        overview=" ".join(str(it.get("Overview") or "").split())[:1000],
        genres=[str(g) for g in it.get("Genres") or []][:8], tags=[str(t) for t in it.get("Tags") or []][:30])


def library_slug(channel: str) -> str:
    return f"jellyfin-{channel}"[:40]


class JellyfinSync:
    """Keeps a channel's programmes in step with Jellyfin."""

    def __init__(self, db: Database, jf: Jellyfin, channels: dict) -> None:
        self.db, self.jf, self.channels = db, jf, channels
        self._locks: dict[str, asyncio.Lock] = {}

    # -- storage --------------------------------------------------------------
    def ensure_library(self, channel: str, name: str) -> int:
        """The channel's own library of programmes, assigned to it. Created once."""
        slug = library_slug(channel)
        row = self.db.one("SELECT id FROM libraries WHERE slug=?", (slug,))
        now = time.time()
        if row is None:
            self.db.x("INSERT INTO libraries(slug, name, description, meta, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                      (slug, f"Jellyfin: {name}"[:80], "Programmes for a Jellyfin channel, kept in step with the server. "
                       "Managed automatically.", json.dumps({"jellyfin": channel}), now, now))
            row = self.db.one("SELECT id FROM libraries WHERE slug=?", (slug,))
        assert row is not None
        lid = int(row["id"])
        self.db.x("INSERT INTO channel_libraries(channel, library_id) VALUES(?,?) ON CONFLICT DO NOTHING", (channel, lid))
        return lid

    def apply(self, channel: str, name: str, programmes: list[Programme]) -> dict[str, Any]:
        """Make the channel's library exactly `programmes`. Returns counts and the item ids that left."""
        lid = self.ensure_library(channel, name)
        now = time.time()
        db = self.db
        added = updated = 0
        keep: set[int] = set()
        with db.tx():
            for p in programmes:
                genre = p.genres[0].lower() if p.genres else ""
                row = db.one("SELECT id FROM items WHERE source=? AND location=?", (SOURCE, p.jf_id))
                if row is None:
                    cur = db.x(
                        "INSERT INTO items(source, location, title, artist, duration, year, genre, category, status, "
                        "added_at, added_via) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (SOURCE, p.jf_id, p.name, p.series, p.seconds, p.year, genre, PROGRAMME, "ok", now, "jellyfin"))
                    item_id = int(cur.lastrowid)
                    added += 1
                else:
                    item_id = int(row["id"])
                    # a returning item is playable again: the server still lists it, so a failure streak ends here
                    db.x("UPDATE items SET title=?, artist=?, duration=?, year=?, genre=?, enabled=1, status='ok', "
                         "status_detail='', fail_count=0 WHERE id=?", (p.name, p.series, p.seconds, p.year, genre, item_id))
                    updated += 1
                keep.add(item_id)
                db.x("INSERT INTO library_items(library_id, item_id, added_at) VALUES(?,?,?) ON CONFLICT DO NOTHING",
                     (lid, item_id, now))
                db.x("INSERT INTO jellyfin_meta(item_id, jf_id, kind, series, season, episode, overview, genres, tags) "
                     "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET jf_id=excluded.jf_id, "
                     "kind=excluded.kind, series=excluded.series, season=excluded.season, episode=excluded.episode, "
                     "overview=excluded.overview, genres=excluded.genres, tags=excluded.tags",
                     (item_id, p.jf_id, p.kind, p.series, p.season, p.episode, p.overview, json.dumps(p.genres),
                      json.dumps(p.tags)))
            gone = [int(r["item_id"]) for r in db.q("SELECT item_id FROM library_items WHERE library_id=?", (lid,))
                    if int(r["item_id"]) not in keep]
            for item_id in gone:
                db.x("DELETE FROM library_items WHERE library_id=? AND item_id=?", (lid, item_id))
                if not db.one("SELECT 1 FROM library_items WHERE item_id=?", (item_id,)):
                    db.x("UPDATE items SET enabled=0 WHERE id=?", (item_id,))     # kept for the history that mentions it
        db.library_version += 1
        return {"matched": len(keep), "added": added, "updated": updated, "removed": len(gone), "gone": gone}

    def forget(self, channel: str) -> None:
        """A channel was deleted: its library goes, and so do programmes that no other library holds."""
        db = self.db
        row = db.one("SELECT id FROM libraries WHERE slug=?", (library_slug(channel),))
        if row is None:
            return
        lid = int(row["id"])
        ids = [int(r["item_id"]) for r in db.q("SELECT item_id FROM library_items WHERE library_id=?", (lid,))]
        db.x("DELETE FROM library_items WHERE library_id=?", (lid,))
        db.x("DELETE FROM channel_libraries WHERE library_id=?", (lid,))
        db.x("DELETE FROM libraries WHERE id=?", (lid,))
        for i in ids:
            if not db.one("SELECT 1 FROM library_items WHERE item_id=?", (i,)):
                db.x("DELETE FROM jellyfin_meta WHERE item_id=?", (i,))
                db.x("DELETE FROM items WHERE id=?", (i,))
        db.library_version += 1

    # -- syncing --------------------------------------------------------------
    async def sync(self, channel: str, name: str, source: dict[str, Any], replan: bool = False,
                   keep_if_empty: bool = False, programmes: list[Programme] | None = None) -> dict[str, Any]:
        """Ask Jellyfin what the channel's tags match and bring the channel's library in line.

        `replan` re-plans the channel's whole upcoming schedule (the tags were changed). Otherwise only programmes that
        left are pulled out of it, and new ones join as the schedule extends, so the guide people have already seen
        does not reshuffle every time somebody adds a film. `keep_if_empty` refuses to empty a channel that had
        programmes because of one odd answer from the server (used by the background refresh). `programmes` skips the
        request when the caller has just fetched them."""
        lock = self._locks.setdefault(channel, asyncio.Lock())
        async with lock:
            progs = programmes if programmes is not None else await self.jf.fetch(
                source["tags"], source.get("tag_mode", "any"), source.get("types"))
            if not progs and keep_if_empty:
                have = self.db.one("SELECT COUNT(*) c FROM library_items li JOIN libraries l ON l.id=li.library_id "
                                   "WHERE l.slug=?", (library_slug(channel),))
                if have and have["c"]:
                    log.warning("Jellyfin returned nothing for a channel that had programmes: keeping them",
                                extra={"channel": channel})
                    return {"matched": 0, "added": 0, "updated": 0, "removed": 0, "skipped": True}
            res = self.apply(channel, name, progs)
            gone = res.pop("gone")
            ch = self.channels.get(channel)
            if ch is not None:
                if replan:
                    ch.sched.rebuild()
                else:
                    for i in gone:
                        ch.sched.drop_item(i)
            res["hours"] = round(sum(p.seconds for p in progs) / 3600, 1)
            return res


async def render_text_logo(ffmpeg: str, font: str, text: str, out: Any, work: Any) -> bool:
    """A plain wordmark PNG (white bold text on a translucent dark plate) for a channel that has no logo of its own,
    so a Jellyfin channel never wears another channel's logo. `work` is a scratch directory for the text file."""
    text = " ".join(text.split())[:40].upper() or "TV"
    tf = work / f"logo-text-{abs(hash(str(out))) % 10**8}.txt"
    tf.write_text(text, encoding="utf-8")
    tmp = out.with_suffix(".tmp.png")
    size = 96
    w = max(360, min(1400, int(len(text) * size * 0.78) + 120))
    esc = lambda x: str(x).replace("\\", "/").replace("'", "").replace(":", "\\:")  # noqa: E731
    vf = (f"drawtext=fontfile='{esc(font)}':textfile='{esc(tf)}':expansion=none:fontsize={size}:fontcolor=white:"
          f"x=(w-text_w)/2:y=(h-text_h)/2:box=1:boxcolor=black@0.55:boxborderw=28,format=rgba")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
           f"color=c=black@0.0:s={w}x{size + 120}:d=1,format=rgba", "-vf", vf, "-frames:v", "1", str(tmp)]
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), 30)
    except (TimeoutError, OSError) as e:
        log.warning("could not render a logo: %s", e)
        return False
    finally:
        tf.unlink(missing_ok=True)
    if p.returncode != 0 or not tmp.is_file():
        log.warning("could not render a logo: %s", err.decode("utf-8", "replace")[-300:])
        tmp.unlink(missing_ok=True)
        return False
    tmp.replace(out)
    return True
