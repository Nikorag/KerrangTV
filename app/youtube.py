"""YouTube integration via yt-dlp (used as a library).

Responsibilities:
  * URL / ID parsing and validation
  * metadata extraction (title, artist, duration, year, thumbnail)
  * resolving a video to short-lived stream URLs for ffmpeg, with a cache
    that honours the URL expiry and can be bypassed after a playback failure
  * playlist listing and search
  * classifying failures (private / deleted / age-restricted / rate limited ...)

Nothing is downloaded to disk: the resolved URLs are handed to ffmpeg, which
reads them at playback speed, exactly as a player would.
"""
from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any
from collections.abc import Callable
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("youtube")

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
             "www.youtu.be", "youtube-nocookie.com", "www.youtube-nocookie.com"}


class YouTubeError(Exception):
    """A classified failure. `status` is one of the item statuses, or
    'rate_limited' / 'network' for transient conditions that say nothing
    about the video itself."""

    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail

    @property
    def transient(self) -> bool:
        return self.status in ("rate_limited", "network")


def parse_video_id(text: str) -> str | None:
    """Extract a YouTube video id from a URL or bare id. None if invalid."""
    text = (text or "").strip()
    if VIDEO_ID_RE.match(text):
        return text
    if not re.match(r"^https?://", text, re.I):
        if re.match(r"^(www\.|m\.|music\.)?(youtube\.com|youtu\.be)/", text, re.I):
            text = "https://" + text
        else:
            return None
    try:
        u = urlparse(text)
    except ValueError:
        return None
    host = (u.hostname or "").lower()
    if host not in _YT_HOSTS:
        return None
    vid = None
    if host.endswith("youtu.be"):
        vid = u.path.lstrip("/").split("/")[0]
    elif u.path == "/watch":
        vid = (parse_qs(u.query).get("v") or [None])[0]
    else:
        m = re.match(r"^/(embed|shorts|live|v)/([^/?#]+)", u.path)
        if m:
            vid = m.group(2)
    return vid if vid and VIDEO_ID_RE.match(vid) else None


def parse_playlist_id(text: str) -> str | None:
    text = (text or "").strip()
    if re.match(r"^(PL|UU|OLAK5uy_|RD|FL|LL)[A-Za-z0-9_-]{10,}$", text):
        return text
    try:
        u = urlparse(text if re.match(r"^https?://", text, re.I) else "https://" + text)
    except ValueError:
        return None
    if (u.hostname or "").lower() not in _YT_HOSTS:
        return None
    pl = (parse_qs(u.query).get("list") or [None])[0]
    return pl if pl and re.match(r"^[A-Za-z0-9_-]{10,}$", pl) else None


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def thumb_url(video_id: str) -> str:
    return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"


_NOISE = re.compile(
    r"\s*[\(\[\{][^)\]\}]*\b(official|video|audio|hd|hq|4k|remaster(ed)?|explicit|clean|uncensored|lyrics?|"
    r"version|upgrade|mv|music|promo|visuali[sz]er)\b[^)\]\}]*[\)\]\}]", re.I)
_TRAIL = re.compile(r"\s*[-|]?\s*\b(official\s+)?(music\s+)?video\b\s*(hd|hq)?\s*$", re.I)


def clean_title(t: str) -> str:
    prev = None
    while prev != t:
        prev = t
        t = _NOISE.sub("", t)
        t = _TRAIL.sub("", t)
    return re.sub(r"\s{2,}", " ", t).strip(" -|–—\"'“”")


def split_artist_title(raw_title: str, channel: str = "") -> tuple[str, str]:
    """Best-effort 'Artist - Title (Official Video)' parsing."""
    t = (raw_title or "").strip()
    m = re.match(r"^(.{1,80}?)\s+[-–—|:]\s+(.+)$", t)
    if m:
        artist, title = m.group(1).strip(), clean_title(m.group(2))
        if title:
            return artist.strip("\"'“”"), title
    ch = re.sub(r"(?i)\s*(vevo|official|- topic|tv|music)\s*$", "", channel or "").strip()
    ch = re.sub(r"(?i)vevo$", "", ch).strip()
    return ch, clean_title(t) or t


def classify_error(msg: str) -> tuple[str, str]:
    """Map a yt-dlp error message onto (status, short detail)."""
    m = (msg or "").lower()
    detail = re.sub(r"^error:\s*(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?", "", msg or "", flags=re.I).strip()[:300]
    if "confirm you" in m and "bot" in m or "http error 429" in m or "too many requests" in m or "rate-limit" in m \
            or "rate limit" in m or "try again later" in m and "content" not in m:
        return "rate_limited", detail
    if "private video" in m or "this video is private" in m:
        return "private", detail
    if "confirm your age" in m or "age-restricted" in m or "age restricted" in m or "inappropriate for some users" in m:
        return "age_restricted", detail
    if "has been removed" in m or "no longer available" in m or "account associated with this video has been terminated" in m \
            or "video does not exist" in m or "removed by the uploader" in m or "been terminated" in m:
        return "deleted", detail
    if "not available in your country" in m or "not made this video available in your country" in m \
            or "blocked it in your country" in m or "geo" in m and "restrict" in m:
        return "geo_blocked", detail
    if "video unavailable" in m or "is not available" in m or "video is unavailable" in m or "copyright" in m or "members-only" in m \
            or "members only" in m or "requires payment" in m or "premieres in" in m or "live event" in m:
        return "unavailable", detail
    if any(k in m for k in ("timed out", "timeout", "temporary failure", "name resolution", "connection reset",
                            "connection refused", "network is unreachable", "unable to download webpage",
                            "getaddrinfo", "ssl", "remote end closed", "http error 5", "transporterror",
                            "failed to resolve", "connection aborted")):
        return "network", detail
    return "error", detail


@dataclass
class StreamInput:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    has_video: bool = True
    has_audio: bool = True
    protocol: str = ""


@dataclass
class Resolved:
    video_id: str
    inputs: list[StreamInput]
    meta: dict[str, Any]
    expires: float
    fetched: float = field(default_factory=time.time)


def format_selector(max_height: int = 480) -> str:
    """HLS first: YouTube's HLS formats can be read by ffmpeg directly and seek
    cleanly; the plain https (DASH) URLs are increasingly locked to YouTube's own
    player. H.264/AAC preferred so 'copy' mode can remux without re-encoding."""
    h = int(max_height)
    return (
        f"bv*[height<={h}][vcodec^=avc1][protocol^=m3u8]+ba[protocol^=m3u8]/"
        f"b[height<={h}][vcodec^=avc1][protocol^=m3u8]/"
        f"bv*[height<={h}][protocol^=m3u8]+ba[protocol^=m3u8]/"
        f"b[height<={h}][protocol^=m3u8]/"
        f"bv*[height<={h}][vcodec^=avc1]+ba[acodec^=mp4a]/"
        f"b[height<={h}]/bv*[height<={h}]+ba/b"
    )


def _expiry(url: str, default_ttl: float = 4 * 3600) -> float:
    m = re.search(r"[?&/]expire[=/](\d{9,11})", url)
    if m:
        return float(m.group(1))
    return time.time() + default_ttl


class YouTube:
    """Async facade over yt-dlp. `extractor` can be replaced in tests with any
    callable(url, opts) -> info-dict that raises on failure."""

    def __init__(self, cookies_file: str = "", extra_opts: dict | None = None,
                 extractor: Callable[[str, dict], dict] | None = None) -> None:
        self.cookies_file = cookies_file
        self.extra_opts = extra_opts or {}
        self._extract_impl = extractor or self._ytdlp_extract
        self._cache: dict[str, Resolved] = {}
        self._sem = asyncio.Semaphore(2)
        self.rate_limited_until = 0.0
        self.last_error = ""
        self.calls = 0

    # -- yt-dlp plumbing ----------------------------------------------------
    def _base_opts(self) -> dict:
        opts: dict[str, Any] = {
            "quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True,
            "socket_timeout": 15, "retries": 2, "extractor_retries": 1, "cachedir": False,
            "logger": _QuietLogger(),
        }
        runtimes = {name: {} for name in ("deno", "node", "bun") if shutil.which(name)}
        if runtimes:
            opts["js_runtimes"] = runtimes
        if self.cookies_file:
            opts["cookiefile"] = self.cookies_file
        opts.update(self.extra_opts)
        return opts

    @staticmethod
    def _ytdlp_extract(url: str, opts: dict) -> dict:
        import yt_dlp
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info and info.get("entries") is not None:
                info["entries"] = list(info["entries"])     # searches/playlists return a lazy iterator
            return ydl.sanitize_info(info)

    async def _extract(self, url: str, **over: Any) -> dict:
        opts = self._base_opts()
        opts.update(over)
        self.calls += 1
        async with self._sem:
            loop = asyncio.get_running_loop()
            try:
                info = await asyncio.wait_for(loop.run_in_executor(None, self._extract_impl, url, opts), timeout=75)
            except TimeoutError as e:
                raise YouTubeError("network", "timed out talking to YouTube") from e
            except YouTubeError:
                raise
            except Exception as e:  # noqa: BLE001 - yt-dlp raises many types
                status, detail = classify_error(str(e))
                self.last_error = detail
                if status == "rate_limited":
                    self.rate_limited_until = time.time() + 30 * 60
                raise YouTubeError(status, detail) from e
        if not info:
            raise YouTubeError("error", "no data returned")
        return info

    # -- public API ---------------------------------------------------------
    @staticmethod
    def meta_from_info(info: dict) -> dict[str, Any]:
        vid = info.get("id") or ""
        raw = info.get("title") or ""
        channel = info.get("channel") or info.get("uploader") or ""
        artist = (info.get("artist") or (info.get("artists") or [None])[0] or "").split(",")[0].strip()
        track = (info.get("track") or "").strip()
        if artist and track:
            title = track
        else:
            artist, title = split_artist_title(raw, channel)
        year = info.get("release_year")
        if not year and info.get("release_date"):
            year = int(str(info["release_date"])[:4])
        status = "ok"
        if (info.get("age_limit") or 0) >= 18:
            status = "age_restricted"
        elif info.get("availability") in ("private", "premium_only", "subscriber_only", "needs_auth"):
            status = "private" if info["availability"] == "private" else "unavailable"
        elif info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
            status = "unavailable"
        return {
            "video_id": vid, "title": title or raw, "artist": artist, "raw_title": raw, "channel": channel,
            "duration": float(info.get("duration") or 0), "thumbnail": thumb_url(vid) if vid else "",
            "year": int(year) if year else None, "upload_year": int(str(info["upload_date"])[:4]) if info.get("upload_date") else None,
            "status": status,
            "status_detail": "live stream" if status == "unavailable" and info.get("live_status") else "",
        }

    async def resolve(self, video_id: str, max_height: int = 480, force: bool = False) -> Resolved:
        """Return playable stream inputs for a video, using the cache unless
        `force` (set after a playback failure, e.g. an expired URL)."""
        now = time.time()
        c = self._cache.get(video_id)
        if c and not force and c.expires - now > 900:
            return c
        info = await self._extract(watch_url(video_id), format=format_selector(max_height))
        meta = self.meta_from_info(info)
        fmts = info.get("requested_formats") or ([info] if info.get("url") else [])
        inputs = []
        for f in fmts:
            if not f.get("url"):
                continue
            inputs.append(StreamInput(
                url=f["url"], headers=dict(f.get("http_headers") or {}),
                has_video=(f.get("vcodec") or "none") != "none",
                has_audio=(f.get("acodec") or "none") != "none" or len(fmts) == 1,
                protocol=f.get("protocol") or "",
            ))
        if len(fmts) == 2:  # yt-dlp reports acodec None for some HLS audio renditions
            inputs[0].has_audio = False
            inputs[1].has_video, inputs[1].has_audio = False, True
        if not inputs:
            if meta["status"] == "ok":
                raise YouTubeError("unavailable", "no playable formats")
            raise YouTubeError(meta["status"], meta["status_detail"] or meta["status"])
        r = Resolved(video_id, inputs, meta, expires=min(_expiry(i.url) for i in inputs))
        self._cache[video_id] = r
        if len(self._cache) > 64:
            for k in sorted(self._cache, key=lambda k: self._cache[k].fetched)[:16]:
                self._cache.pop(k, None)
        return r

    def invalidate(self, video_id: str) -> None:
        self._cache.pop(video_id, None)

    async def metadata(self, video_id: str) -> dict[str, Any]:
        """Full metadata + availability for one video (also primes the stream cache)."""
        return (await self.resolve(video_id, force=True)).meta

    async def playlist(self, url: str, limit: int = 2000) -> dict[str, Any]:
        pl = parse_playlist_id(url)
        if not pl:
            raise YouTubeError("error", "not a YouTube playlist URL")
        info = await self._extract(f"https://www.youtube.com/playlist?list={pl}", extract_flat="in_playlist",
                                   noplaylist=False, playlistend=limit)
        return {"title": info.get("title") or "", "entries": self._flat_entries(info)}

    async def search(self, query: str, limit: int = 12) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 30))
        info = await self._extract(f"ytsearch{limit}:{query}", extract_flat=True, noplaylist=False)
        return self._flat_entries(info)

    @staticmethod
    def _flat_entries(info: dict) -> list[dict[str, Any]]:
        out = []
        for e in info.get("entries") or []:
            if not e or not VIDEO_ID_RE.match(e.get("id") or ""):
                continue
            channel = e.get("channel") or e.get("uploader") or ""
            artist, title = split_artist_title(e.get("title") or "", channel)
            out.append({
                "video_id": e["id"], "raw_title": e.get("title") or "", "title": title, "artist": artist,
                "channel": channel, "duration": float(e.get("duration") or 0), "thumbnail": thumb_url(e["id"]),
                "views": e.get("view_count"),
            })
        return out


class _QuietLogger:
    def debug(self, msg): pass
    def info(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass
