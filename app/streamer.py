"""The broadcaster: turns the timeline into one continuous MPEG-TS stream.

Design (see docs/ARCHITECTURE.md for the full rationale):

  * Nothing runs while nobody is watching. The timeline keeps advancing on the
    wall clock; when the first client connects we join the current item at the
    right offset, like tuning in to a real channel.
  * One ffmpeg process per item. ffmpeg reads the source directly (YouTube HLS,
    a local file or a URL) at real-time speed and writes MPEG-TS to a pipe.
    Each process is given `-output_ts_offset` equal to the media time already
    sent, so PTS/DTS increase monotonically across items and players see one
    unbroken programme.
  * The Python side only shuffles bytes: read from the pipe, re-align to 188
    byte TS packets, fan out to every connected client.
  * Failures never stop the channel: a failing item is retried once with a
    freshly resolved URL (covers expired URLs), then skipped; repeated failures
    put a branded holding slate on air with exponential backoff.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any

from . import graphics, qr
from .radio import AdtsExtractor
from .config import Config
from .db import Database
from .library import Library
from .scheduler import Scheduler
from .settings import PRIMARY, Settings
from .youtube import StreamInput, YouTube, YouTubeError

log = logging.getLogger("streamer")

TS = 188
NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * 184
READ_SIZE = TS * 348            # ~64 KiB
CLIENT_QUEUE = 240              # chunks (~15 MB worst case) before a stalled client is dropped
JOIN_MIN_REMAINING = 12.0       # don't join an item that has less than this left
JOIN_FROM_START = 6.0           # if we're this close to the start, play from the top


PTS_WRAP = (1 << 33) / 90000.0   # MPEG-TS timestamps are 33 bits at 90 kHz: they wrap every ~26.5 hours


class TsClock:
    """Reads PES timestamps out of the outgoing transport stream so we know
    *exactly* where one item's audio and video end. The next item's
    `-output_ts_offset` is derived from this, which is what makes the joins
    clean. (ffmpeg's own progress counter is only approximate: it ignores
    B-frame reordering and audio that overhangs the last video frame.)

    Cost is one byte test per TS packet (~1000 packets/s at SD bitrates)."""

    def __init__(self, offset: float, fps: float = 25.0) -> None:
        self.base = offset % PTS_WRAP
        self.video_frame = 1.0 / max(1.0, fps)
        self.end = 0.0              # seconds of media sent, relative to `offset`
        self.seen = False

    def feed(self, buf: bytes) -> None:
        for i in range(0, len(buf) - TS + 1, TS):
            if not buf[i + 1] & 0x40:               # payload_unit_start_indicator
                continue
            afc = (buf[i + 3] >> 4) & 3
            if not afc & 1:
                continue
            p = i + 4
            if afc & 2:
                p += 1 + buf[i + 4]
            if p + 14 > i + TS or buf[p] != 0 or buf[p + 1] != 0 or buf[p + 2] != 1:
                continue                             # not a PES start (PSI table etc.)
            sid = buf[p + 3]
            is_video = 0xE0 <= sid <= 0xEF
            if not (is_video or 0xC0 <= sid <= 0xDF or sid == 0xBD) or not buf[p + 7] & 0x80:
                continue
            pts = (((buf[p + 9] >> 1) & 7) << 30) | (buf[p + 10] << 22) | ((buf[p + 11] >> 1) << 15) \
                | (buf[p + 12] << 7) | (buf[p + 13] >> 1)
            rel = (pts / 90000.0 - self.base) % PTS_WRAP
            if rel > PTS_WRAP / 2:
                rel -= PTS_WRAP                      # slightly before the offset (encoder priming)
            if not -5.0 < rel < 6 * 3600:
                continue                             # corrupt packet: ignore
            end = rel + (self.video_frame if is_video else 0.0235)
            if end > self.end:
                self.end = end
            self.seen = True


class PlayFailed(Exception):
    def __init__(self, reason: str, status: str = "error", transient: bool = False) -> None:
        super().__init__(reason)
        self.reason, self.status, self.transient = reason, status, transient


class Client:
    def __init__(self, peer: str, agent: str, audio: bool = False) -> None:
        self.audio = audio             # a radio listener: gets the AAC audio only, not the video
        self.q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=CLIENT_QUEUE)
        self.peer, self.agent = peer, agent
        self.connected = time.time()
        self.bytes = 0
        self.dropped = False


class FFmpegCaps:
    """Feature detection so one code path works across ffmpeg 5/6/7."""

    def __init__(self) -> None:
        self.extension_picky = False
        self.readrate_burst = False
        self.version = ""
        self.probed = False

    async def probe(self, ffmpeg: str) -> None:
        async def run(*args: str) -> str:
            try:
                p = await asyncio.create_subprocess_exec(ffmpeg, "-hide_banner", *args, stdout=asyncio.subprocess.PIPE,
                                                         stderr=asyncio.subprocess.STDOUT)
                out, _ = await asyncio.wait_for(p.communicate(), 15)
                return out.decode("utf-8", "replace")
            except (TimeoutError, OSError):
                return ""
        v = await run("-version")
        m = re.search(r"ffmpeg version (\S+)", v)
        self.version = m.group(1) if m else ""
        self.extension_picky = "extension_picky" in await run("-h", "demuxer=hls")
        self.readrate_burst = "readrate_initial_burst" in await run("-h", "long")
        self.probed = True


class _ChannelLog(logging.LoggerAdapter):
    """Tags every log line with the channel it belongs to."""

    def process(self, msg, kwargs):
        kwargs["extra"] = {**self.extra, **(kwargs.get("extra") or {})}
        return msg, kwargs


class Broadcaster:
    def __init__(self, cfg: Config, db: Database, settings: Settings, sched: Scheduler, lib: Library, yt: YouTube,
                 slug: str = PRIMARY, caps: FFmpegCaps | None = None, legacy: bool | None = None) -> None:
        self.cfg, self.db, self.settings, self.sched, self.lib, self.yt = cfg, db, settings, sched, lib, yt
        self.slug = slug
        self.legacy = slug == PRIMARY if legacy is None else bool(legacy)    # the original channel keeps un-suffixed file names
        self.log = _ChannelLog(log, {"channel": slug})
        self.caps = caps or FFmpegCaps()
        self.clients: set[Client] = set()
        self._adts = AdtsExtractor()    # lifts the audio out of the shared stream for radio listeners
        self.task: asyncio.Task | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self._skip = asyncio.Event()
        self._stopping = False
        self._remainder = b""
        self._last_client_left = 0.0
        self.ts_offset = 0.0            # media seconds emitted in this session
        self.logo_override: Path | None = None
        # health / status
        self.state = "idle"             # idle | starting | playing | slate
        self.current: dict[str, Any] | None = None
        self.session_started: float | None = None
        self.bytes_out = 0
        self.items_played = 0
        self.failures = 0
        self.consecutive_failures = 0
        self.ffmpeg_restarts = 0
        self.last_error = ""
        self.last_error_at: float | None = None
        self.last_data_at: float | None = None
        self.events: deque[dict[str, Any]] = deque(maxlen=60)
        self._rate_window: deque[tuple[float, int]] = deque(maxlen=20)
        # audience graphics (QR badge, ticker, vote card). Optional by construction: if the audience service
        # is absent or anything about the graphics fails, the channel plays on without them.
        self.audience: Any = None
        self.jellyfin: Any = None       # the Jellyfin client, for a Jellyfin channel's programmes
        self._gfx_strikes = 0
        self._gfx_off_until = 0.0

    # -- logo ---------------------------------------------------------------
    @property
    def logo_path(self) -> Path:
        custom = self.custom_logo_path
        if custom.is_file():
            return custom
        bundled = Path(__file__).parent / "assets" / f"logo_{self.slug}.png"
        return bundled if bundled.is_file() else Path(__file__).parent / "assets" / "logo.png"

    @property
    def custom_logo_path(self) -> Path:
        """Where an uploaded logo for this channel lives."""
        return self.cfg.data_dir / ("logo.png" if self.legacy else f"logo_{self.slug}.png")

    # -- clients ------------------------------------------------------------
    def add_client(self, peer: str, agent: str, audio: bool = False) -> Client | None:
        if len(self.clients) >= int(self.settings["stream"]["max_clients"]):
            return None
        c = Client(peer, agent, audio)
        self.clients.add(c)
        self.log.info("client connected", extra={"peer": peer, "agent": agent[:80], "clients": len(self.clients), "radio": audio})
        if self.task is None or self.task.done():
            self._stopping = False
            self.task = asyncio.create_task(self._run(), name="broadcaster")
        return c

    def remove_client(self, c: Client) -> None:
        if c in self.clients:
            self.clients.discard(c)
            self._last_client_left = time.time()
            self.log.info("client disconnected", extra={"peer": c.peer, "clients": len(self.clients),
                                                   "seconds": round(time.time() - c.connected), "bytes": c.bytes})

    def _fanout(self, data: bytes) -> None:
        self.bytes_out += len(data)
        audio = self._adts.feed(data) if any(c.audio for c in self.clients) else b""
        for c in list(self.clients):
            if c.audio and not audio:
                continue
            try:
                c.q.put_nowait(audio if c.audio else data)
            except asyncio.QueueFull:
                # A client that cannot keep up must not stall everyone else.
                c.dropped = True
                self.clients.discard(c)
                self._last_client_left = time.time()
                while not c.q.empty():
                    c.q.get_nowait()
                c.q.put_nowait(None)
                self.log.warning("dropped slow client", extra={"peer": c.peer})

    def _emit(self, data: bytes, tsclock: TsClock | None = None) -> None:
        """Re-align to TS packet boundaries so late joiners always start on a sync byte."""
        buf = self._remainder + data
        usable = len(buf) - (len(buf) % TS)
        self._remainder = buf[usable:]
        if usable:
            out = buf[:usable]
            if tsclock is not None:
                tsclock.feed(out)
            self._fanout(out)

    def _should_run(self) -> bool:
        if self._stopping:
            return False
        if self.clients:
            return True
        return time.time() - self._last_client_left < float(self.settings["stream"]["idle_timeout"])

    # -- control ------------------------------------------------------------
    def skip(self) -> None:
        """Skip the item on air (management UI)."""
        if self.task and not self.task.done() and self.current is not None and self.state != "slate":
            # Also while the item is still being prepared (URL lookup, no ffmpeg
            # yet): the session must drop it, or the picture and the schedule part ways.
            self._skip.set()
            self._kill_proc()
        else:
            self.sched.skip_current()

    async def stop(self) -> None:
        self._stopping = True
        self._kill_proc()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        for c in list(self.clients):
            try:
                c.q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self.clients.clear()

    def _kill_proc(self) -> None:
        # SIGKILL, not SIGTERM: ffmpeg reading YouTube's HLS can carry on for the
        # rest of the item after a polite SIGTERM (seen with 7.1), which made Skip
        # do nothing. Its output is a pipe of MPEG-TS packets - there is nothing
        # to finalise, and the next process starts on a fresh packet boundary.
        p = self.proc
        if p and p.returncode is None:
            try:
                p.kill()
            except ProcessLookupError:
                pass

    def _event(self, kind: str, msg: str, **extra: Any) -> None:
        self.events.appendleft({"ts": time.time(), "kind": kind, "msg": msg[:300], **extra})

    def _error(self, msg: str) -> None:
        self.last_error, self.last_error_at = msg[:400], time.time()
        self.failures += 1
        self._event("error", msg)

    # -- main loop ----------------------------------------------------------
    async def _run(self) -> None:
        if not self.caps.probed:
            await self.caps.probe(self.cfg.ffmpeg)
        self.state = "starting"
        self.session_started = time.time()
        self.ts_offset = 0.0
        self._remainder = b""
        self.consecutive_failures = 0
        self.log.info("broadcast session starting")
        self._event("session", "stream started")
        entry: dict | None = None
        sequential = False
        try:
            while self._should_run():
                now = time.time()
                offset = 0.0
                if sequential and entry is not None:
                    entry = self.sched.next_after(entry)
                    if entry:
                        self.sched.anchor(entry, now)
                else:
                    entry, offset = self.sched.current(now)
                    if entry:
                        remaining = entry["duration"] - offset
                        if remaining < JOIN_MIN_REMAINING:
                            nxt = self.sched.next_after(entry)
                            if nxt:
                                entry, offset = self.sched.anchor(nxt, now), 0.0
                        elif offset < JOIN_FROM_START:
                            self.sched.anchor(entry, now)
                            offset = 0.0
                sequential = True

                if not entry or not entry.get("item"):
                    if entry:           # item row vanished (deleted): drop it and move on
                        self.sched.mark(entry, "failed", "item no longer in library")
                        continue
                    # Empty library / nothing playable: hold with a slate, re-check soon.
                    sequential = False
                    await self._slate(10)
                    continue

                item = entry["item"]
                playable = item["enabled"] and item["status"] in ("ok", "unchecked")
                if not playable:
                    self.sched.mark(entry, "skipped", f"item is {item['status'] if item['enabled'] else 'disabled'}")
                    continue

                if item["source"] == "system" and not await self._system_ready(entry, item):
                    self.sched.mark(entry, "skipped", "nothing to show for this system item")
                    continue
                self.current = {"entry_id": entry["id"], "item_id": item["id"], "title": item["title"],
                                "artist": item["artist"], "category": item["category"], "started": now, "offset": offset}
                try:
                    await self._play_entry(entry, offset)
                except PlayFailed as e:
                    self._skip.clear()     # a skip aimed at this item must not carry over to the next
                    await self._on_failure(entry, e)
                    continue
                if self._skip.is_set():
                    self._skip.clear()
                    self.sched.mark(entry, "skipped", "skipped from the management UI")
                    self._event("skip", f"{item['artist']} - {item['title']}")
                    continue
                self.sched.mark(entry, "aired")
                if item["fail_count"] or item["status"] == "unchecked":
                    self.db.update_item(item["id"], fail_count=0, status="ok", status_detail="", last_checked=time.time())
                self.items_played += 1
                self.consecutive_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            self.log.exception("broadcaster crashed")
            self._error("internal error in broadcaster (see logs)")
        finally:
            self._kill_proc()
            self.state, self.current = "idle", None
            self._event("session", "stream stopped (no viewers)" if not self.clients else "stream stopped")
            self.log.info("broadcast session ended", extra={"bytes": self.bytes_out, "items": self.items_played})
            # If clients are still attached (crash path), restart rather than strand them.
            if self.clients and not self._stopping:
                await asyncio.sleep(1)
                self.task = asyncio.create_task(self._run(), name="broadcaster")

    async def _on_failure(self, entry: dict, e: PlayFailed) -> None:
        item = entry["item"]
        self.consecutive_failures += 1
        self._error(f"{item['artist']} - {item['title']}: {e.reason}")
        self.log.warning("item failed, skipping", extra={"item": item["id"], "video": item.get("video_id"),
                                                    "reason": e.reason, "status": e.status})
        self.sched.mark(entry, "failed", e.reason)
        if not e.transient and item.get("source") != "system":
            fails = (item["fail_count"] or 0) + 1
            upd: dict[str, Any] = {"fail_count": fails}
            if e.status in ("private", "deleted", "age_restricted", "geo_blocked", "unavailable"):
                upd.update(status=e.status, status_detail=e.reason[:300], last_checked=time.time())
            elif fails >= int(self.settings["checks"]["fail_threshold"]):
                upd.update(status="error", status_detail=f"benched after {fails} playback failures: {e.reason}"[:300],
                           last_checked=time.time())
            self.db.update_item(item["id"], **upd)
            if "status" in upd:
                self.sched.drop_item(item["id"])
        if self.consecutive_failures >= 3:
            # Several items in a row failed: probably the network or YouTube, not
            # the videos. Hold on a slate with backoff instead of burning through
            # the library.
            await self._slate(min(8 * 2 ** (self.consecutive_failures - 3), 120))

    # -- playing one timeline entry ----------------------------------------
    async def _inputs(self, item: dict, force: bool) -> tuple[list[StreamInput], float]:
        if item["source"] == "youtube":
            try:
                r = await self.yt.resolve(item["video_id"], int(self.settings["stream"]["source_max_height"]), force=force)
            except YouTubeError as e:
                raise PlayFailed(f"{e.status}: {e.detail}", e.status, e.transient) from e
            if r.meta["status"] != "ok" and not r.inputs:
                raise PlayFailed(r.meta["status"], r.meta["status"])
            return r.inputs, r.meta.get("duration") or 0.0
        if item["source"] == "local":
            p = self.lib.local_path(item)
            if not p.is_file():
                raise PlayFailed("file missing", "unavailable")
            return [StreamInput(url=str(p))], 0.0
        if item["source"] == "jellyfin":
            if self.jellyfin is None or not self.jellyfin.configured:
                raise PlayFailed("Jellyfin is not configured", "error", transient=True)
            return [StreamInput(url=self.jellyfin.stream_url(item["location"]), headers=self.jellyfin.auth_headers())], 0.0
        return [StreamInput(url=item["location"])], 0.0

    async def _play_entry(self, entry: dict, offset: float) -> None:
        item = entry["item"]
        if item["source"] == "system":
            await self._play_system(entry, offset)
            return
        attempts = 0
        force = False
        gfx: dict | None = None
        gfx_done = False
        while True:
            inputs, real_dur = await self._inputs(item, force)
            if self._skip.is_set():        # skipped while the source was being looked up
                return
            if real_dur > 0 and abs(real_dur - entry["duration"]) > 1.5:
                # Library metadata was wrong; fix both the item and the timeline.
                self.db.update_item(item["id"], duration=real_dur)
                self.sched.set_duration(entry, real_dur)
            remaining = entry["duration"] - offset
            if remaining < 1.0:
                return
            self.state = "playing"
            if not gfx_done:                 # decided once per item: it claims ticker messages
                gfx, gfx_done = self._graphics(item, offset, remaining), True
            cmd = self.build_cmd(inputs, offset, remaining, self.ts_offset, first=self.ts_offset == 0.0,
                                 caption=self._captions(item, offset, entry["duration"]), gfx=gfx)
            ok, emitted, err = await self._run_ffmpeg(cmd)
            self._advance(emitted)
            if gfx:
                self._gfx_result(ok or emitted > 2.0)
            if self._skip.is_set() or not self._should_run():
                return
            if ok or remaining - emitted < 4.0:
                return
            # ffmpeg died or stalled early: expired URL, network blip, throttling...
            attempts += 1
            self.ffmpeg_restarts += 1
            if gfx:                          # whatever went wrong, the retry runs without the audience graphics
                self.log.warning("retrying without audience graphics")
                gfx = None
            offset += emitted
            self.log.warning("playback interrupted", extra={"item": item["id"], "at": round(offset, 1), "attempt": attempts,
                                                       "err": err[-300:]})
            if attempts > 2 or (attempts > 1 and emitted < 1.0):
                transient = item["source"] in ("youtube", "jellyfin") and emitted > 0
                if item["source"] == "jellyfin" and not transient:
                    transient = not await self.jellyfin.reachable()     # the server is down: not the programme's fault
                raise PlayFailed(f"playback failed: {err[-200:] or 'no output from source'}", transient=transient)
            if item["source"] == "youtube":
                self.yt.invalidate(item["video_id"])
                force = True
            await self._idle_fill(min(1.0 * attempts, 3.0))

    def _advance(self, emitted: float) -> None:
        """Move the output clock past what was just sent (measured from the
        stream itself, see TsClock). The small guard covers the next encoder's
        audio priming (its first AAC packet is stamped ~21 ms *before* the
        offset); stream-copied sources may also have B-frames whose DTS leads
        the PTS, so they get a larger one. A tiny gap is harmless - timestamps
        stepping backwards are not."""
        if emitted > 0:
            self.ts_offset += emitted + (0.2 if self.settings["stream"]["mode"] == "copy" else 0.022)

    # -- audience graphics: QR badge, ticker, vote card -----------------------
    def _gfx_dir(self) -> Path:
        d = self.cfg.data_dir / "gfx"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _write_text(self, name: str, text: str) -> Path:
        p = self._gfx_dir() / name
        if not p.exists() or p.read_text(encoding="utf-8") != text:
            p.write_text(text, encoding="utf-8")
        return p

    def _gfx_result(self, ok: bool) -> None:
        """Three runs in a row that broke while carrying graphics switch them off for ten minutes."""
        if ok:
            self._gfx_strikes = 0
            return
        self._gfx_strikes += 1
        if self._gfx_strikes >= 3:
            self._gfx_off_until = time.time() + 600
            self._gfx_strikes = 0
            self._error("audience graphics disabled for 10 minutes after repeated encoder failures (see logs)")

    def _graphics(self, item: dict, seek: float, run_seconds: float) -> dict | None:
        """What to draw over this item (or None). Never raises: the stream matters more than the overlay."""
        if self.audience is None or self.settings["stream"]["mode"] == "copy" or item.get("source") == "system" \
                or getattr(self.settings, "kind", "music") != "music":
            return None                 # no audience graphics on a Jellyfin channel
        if time.time() < self._gfx_off_until:
            return None
        try:
            return self._graphics_plan(item, seek, run_seconds)
        except Exception:  # noqa: BLE001
            self.log.exception("audience graphics unavailable for this item")
            return None

    def _graphics_plan(self, item: dict, seek: float, run_seconds: float) -> dict | None:
        s = self.settings["stream"]
        aud = self.audience
        cfg = aud.icfg(self.slug)
        font, pixel = graphics.find_font(self.cfg.pixel_font)
        if not font:
            return None
        w, h = int(s["width"]), int(s["height"])
        plan: dict[str, Any] = {"font": font}
        url = aud.interaction_url(self.slug) if cfg["qr_enabled"] else None
        corner = graphics.corner_for(str(cfg["qr_corner"]))
        badge = None
        if url:
            px = int(cfg["qr_module_px"])
            size = qr.png_size(url, px)
            from .textutil import ticker_text as ascii_text
            label = ascii_text(str(cfg["qr_label"])).upper()
            layout = graphics.badge_layout(w, h, corner, size, label, int(cfg["qr_margin_x"]), int(cfg["qr_margin_y"]), pixel)
            files = [self._write_text(f"label-{self.slug}-{i}.txt", line) for i, line in enumerate(layout["lines"])]
            badge = {"png": self._qr_cache().path(url, px), "layout": layout, "label_files": files,
                     "mode": str(cfg.get("qr_mode") or "caption")}
            plan["badge"] = badge
            if corner == "bl":
                plan["caption_lift"] = (layout["box"][3] - layout["box"][1]) + 8
        if cfg["ticker_enabled"] and cfg["messages_enabled"] and item.get("category") == "music_video":
            self._ticker_plan(plan, badge, cfg, seek, run_seconds, w, h, pixel, corner)
        return plan if (plan.get("badge") or plan.get("ticker")) else None

    def _ticker_plan(self, plan: dict, badge: dict | None, cfg: dict, seek: float, run_seconds: float,
                     w: int, h: int, pixel: bool, corner: str) -> None:
        from .textutil import ticker_text as ascii_text
        aud = self.audience
        a = max(0.0, float(cfg["ticker_start"]) - seek)
        if run_seconds - a < 12 or not aud.ticker_due(self.slug):
            return
        msgs = aud.claim_ticker(self.slug)
        if not msgs:
            return
        for m in msgs:
            m["nick"], m["body"] = ascii_text(m["nick"]), ascii_text(m["body"])
        text = graphics.ticker_text([m for m in msgs if m["body"]])
        if not text:
            return
        layout = graphics.ticker_layout(w, h, badge["layout"]["box"] if badge else None, corner if badge else None, pixel,
                                        int(cfg["qr_margin_y"]))
        label = ascii_text(str(cfg["ticker_label"])).upper()
        label_w = int(len(label) * layout["glyph"] + 2 * layout["pad"]) if label else 0
        speed = float(cfg["ticker_speed"])
        b = min(a + graphics.ticker_seconds(layout, len(text), label_w, speed, float(cfg["ticker_seconds"])), run_seconds - 1.0)
        if b - a < 6:
            return
        plan["ticker"] = {"layout": layout, "a": a, "b": b, "speed": speed, "label_chars": len(label),
                          "text_file": self._write_text(f"ticker-{self.slug}.txt", text),
                          "label_file": self._write_text(f"ticker-label-{self.slug}.txt", label or " "),
                          "background": cfg["ticker_background"], "accent": cfg["ticker_color"],
                          "text_colour": cfg["ticker_text_color"], "messages": [m["id"] for m in msgs]}

    def _qr_cache(self) -> qr.QRCache:
        if getattr(self, "_qrc", None) is None:
            self._qrc = qr.QRCache(self.cfg.data_dir / "qr")
        return self._qrc

    # -- the voting ident (a system item: no source to fetch, drawn from a prepared card) --------
    async def _system_ready(self, entry: dict, item: dict) -> bool:
        if not self.audience or not str(item.get("location") or "").startswith("vote-ident:"):
            return False
        try:
            info = self.audience.ident_info(self.slug, entry["id"])
            return bool(info) and bool(await self._vote_card(info))
        except Exception:  # noqa: BLE001
            self.log.exception("could not prepare the voting ident")
            return False

    async def _vote_card(self, info: dict) -> Path | None:
        """Render (once per poll) the full-frame card: heading, the choices, the poll's own QR code."""
        s = self.settings["stream"]
        w, h = int(s["width"]), int(s["height"])
        path = self._gfx_dir() / f"card-{self.slug}-{info['token']}-{w}x{h}.png"
        if path.is_file():
            return path
        font, pixel = graphics.find_font(self.cfg.pixel_font)
        if not font:
            return None
        from .textutil import ticker_text as ascii_text
        qr_px_mod = max(4, round(h / 100))
        qr_png = self._qr_cache().path(info["url"], qr_px_mod)
        qr_px = qr.png_size(info["url"], qr_px_mod)
        files: dict[str, Path] = {}

        def put(name: str, text: str) -> None:
            files[name] = self._write_text(f"card-{self.slug}-{info['token']}-{name}.txt", text)
        put("head1", "YOU DECIDE"); put("head2", "WHAT PLAYS NEXT!"); put("sub", "SCAN THE CODE AND CHOOSE A SONG")
        put("scan", "SCAN TO VOTE"); put("cdlabel", graphics.CD_LABEL)
        limit = max(14, int((w - 2 * int(w * 0.055) - qr_px - 40) / graphics.glyph_width(pixel, graphics.pixel_size(h, 0.034))))
        for i, c in enumerate(info["choices"], 1):
            line = f"{i}. {ascii_text(c['artist']).upper()} - {ascii_text(c['title']).upper()}"
            put(f"c{i}", line if len(line) <= limit else line[:limit - 2].rstrip() + "..")
        accent = self.settings["interaction"]["ticker_color"]
        flt = graphics.card_filter(w, h, font, pixel, accent, files, qr_px, len(info["choices"]))
        tmp = path.with_suffix(".tmp.png")
        cmd = [self.cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
               "-f", "lavfi", "-i", f"color=c=0x0B0B0D:s={w}x{h}:r=1:d=1", "-i", str(self.logo_path), "-i", str(qr_png),
               "-filter_complex", flt, "-frames:v", "1", str(tmp)]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), 30)
        if proc.returncode != 0 or not tmp.is_file():
            self.log.error("vote card render failed", extra={"err": err.decode(errors="replace")[-300:]})
            return None
        tmp.replace(path)
        return path

    JINGLE = ("aevalsrc='0.22*sin(2*PI*t*(523+262*floor(t*5)))*exp(-7*mod(t,0.2))*lt(t,1.0)|"
              "0.22*sin(2*PI*t*(523+262*floor(t*5)))*exp(-7*mod(t,0.2))*lt(t,1.0)':s=48000")

    async def _play_system(self, entry: dict, offset: float) -> None:
        info = self.audience.ident_info(self.slug, entry["id"]) if self.audience else None
        card = await self._vote_card(info) if info else None
        if not card:
            raise PlayFailed("voting card unavailable", "skipped", transient=True)
        s = self.settings["stream"]
        w, h, fps = int(s["width"]), int(s["height"]), int(s["fps"])
        remaining = entry["duration"] - offset
        if remaining < 1.0:
            return
        font, pixel = graphics.find_font(self.cfg.pixel_font)
        cd_x, cd_y, mid = graphics.countdown_box(w, h, pixel)
        # the card already carries the label; here only the digits tick, counted from the ident's start
        extra = graphics.countdown_filter(font, float(info["duration"]), cd_x, cd_y, mid, offset=float(offset)) if font and info else ""
        cmd = [self.cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-progress", "pipe:2",
               "-re", "-loop", "1", "-framerate", str(fps), "-i", str(card),
               "-re", "-f", "lavfi", "-i", self.JINGLE]
        cmd += self._output_args({**s, "logo_enabled": False}, "0:v:0", "1:a:0", 2, remaining, self.ts_offset,
                                 force_encode=True, extra_chain=extra)
        self.state = "playing"
        ok, emitted, err = await self._run_ffmpeg(self._hoist(cmd))
        self._advance(emitted)
        if not ok and remaining - emitted >= 4.0 and not self._skip.is_set() and self._should_run():
            raise PlayFailed(f"voting ident failed: {err[-200:]}", "error", transient=True)

    # -- "now playing" caption ---------------------------------------------
    FONT_CANDIDATES = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                       "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
                       "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
                       "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                       "/System/Library/Fonts/Supplemental/Arial Bold.ttf")

    def _caption_font(self) -> str | None:
        custom = str(self.settings["stream"].get("caption_font") or "").strip()
        for f in ((custom,) if custom else ()) + self.FONT_CANDIDATES:
            if Path(f).is_file():
                return f
        return None

    def _caption(self, item: dict, seek: float, duration: float) -> tuple[str, str, float, float] | None:
        """(artist, title, show_at, hide_at) in seconds of *this ffmpeg run*, or
        None. Only music videos get one, and only if the viewer joins before it
        would have gone: tuning in mid-song does not replay it."""
        s = self.settings["stream"]
        if not s.get("caption_enabled") or s["mode"] == "copy" or item.get("category") != "music_video":
            return None
        artist, title = str(item.get("artist") or "").strip(), str(item.get("title") or "").strip()
        if not (artist or title):
            return None
        start = float(s["caption_start"])
        end = min(start + float(s["caption_seconds"]), duration - 1.0)
        if end - start < 2.0 or seek > end - 2.0:
            return None
        return artist, title, max(0.0, start - seek), end - seek

    def _caption_end(self, item: dict, seek: float, duration: float) -> tuple[str, str, float, float] | None:
        """The same strap shown again near the end of the video, switched on separately from the one at the start.
        It appears `caption_end_before` seconds before the end and stays `caption_end_seconds` (never past the last
        second). It is dropped if it would sit on top of the start caption, or if the viewer joins after it."""
        s = self.settings["stream"]
        if not s.get("caption_end_enabled") or s["mode"] == "copy" or item.get("category") != "music_video":
            return None
        artist, title = str(item.get("artist") or "").strip(), str(item.get("title") or "").strip()
        if not (artist or title):
            return None
        start = max(0.0, duration - float(s["caption_end_before"]))
        end = min(start + float(s["caption_end_seconds"]), duration - 1.0)
        if end - start < 2.0 or seek > end - 2.0:
            return None
        first = self._caption(item, 0.0, duration)
        if first and start < first[3] + 2.0:
            return None
        return artist, title, max(0.0, start - seek), end - seek

    def _captions(self, item: dict, seek: float, duration: float) -> list[tuple[str, str, float, float]]:
        """Every caption window for this ffmpeg run, in time order: the start one and/or the end one."""
        return [c for c in (self._caption(item, seek, duration), self._caption_end(item, seek, duration)) if c]

    def _caption_filter(self, cap: tuple[str, str, float, float], w: int, h: int, lift: int = 0) -> str:
        font = self._caption_font()
        if not font:
            if not getattr(self, "_font_warned", False):
                self._font_warned = True
                self.log.warning("no caption font found - captions disabled (set stream.caption_font)")
            return ""
        artist, title, a, b = cap
        esc = lambda x: str(x).replace("'", "")   # noqa: E731 - quoted in the filter, so only quotes matter
        big, small = max(12, round(h * 0.058)), max(10, round(h * 0.044))
        pad = max(4, round(h * 0.017))
        x = max(0, int(self.settings["stream"]["caption_margin_x"]))
        bottom = max(0, int(self.settings["stream"]["caption_margin_y"])) + lift     # clear of the QR badge
        fade = 0.4
        alpha = f"if(lt(t,{a + fade:.2f}),(t-{a:.2f})/{fade},if(gt(t,{b - fade:.2f}),({b:.2f}-t)/{fade},1))"
        look = self.settings["stream"]
        ink, plate = str(look.get("caption_color") or "#FFFFFF"), str(look.get("caption_box_color") or "#000000")
        lines = [(artist.upper(), big, ink, f"{plate}@0.78"), (title, small, plate, f"{ink}@0.9")]
        lines = [ln for ln in lines if ln[0]]
        out, y = "", h - bottom
        for i, (text, size, colour, box) in reversed(list(enumerate(lines))):
            # text comes from a file so no title can break the filter syntax
            f = self.cfg.data_dir / (f"caption{i}.txt" if self.legacy else f"caption{i}_{self.slug}.txt")
            f.write_text(" ".join(text.split())[:70], encoding="utf-8")
            y -= size + 2 * pad
            out += (f",drawtext=fontfile='{esc(font)}':textfile='{esc(f)}':expansion=none:fontsize={size}:"
                    f"fontcolor={colour}:box=1:boxcolor={box}:boxborderw={pad}:x={x + pad}:y={y + pad}:"
                    f"enable='between(t,{a:.2f},{b:.2f})':alpha='{alpha}'")
        return out

    def build_cmd(self, inputs: list[StreamInput], seek: float, duration: float, ts_offset: float,
                  first: bool = False, caption: tuple[str, str, float, float] | list[tuple[str, str, float, float]] | None = None,
                  gfx: dict | None = None) -> list[str]:
        s = self.settings["stream"]
        cmd = [self.cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-progress", "pipe:2"]
        for inp in inputs:
            remote = inp.url.startswith(("http://", "https://"))
            if remote:
                ua = inp.headers.get("User-Agent")
                if ua:
                    cmd += ["-user_agent", ua]
                other = "".join(f"{k}: {v}\r\n" for k, v in inp.headers.items() if k.lower() != "user-agent")
                if other:
                    cmd += ["-headers", other]
                cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_on_network_error", "1",
                        "-reconnect_delay_max", "8", "-rw_timeout", "15000000"]
                if self.caps.extension_picky:
                    cmd += ["-extension_picky", "0"]
            if first and self.caps.readrate_burst:
                # a few seconds faster than real time so players fill their buffer and start quickly
                cmd += ["-readrate", "1", "-readrate_initial_burst", "4"]
            else:
                cmd += ["-re"]
            if seek > 0.05:
                cmd += ["-ss", f"{seek:.3f}"]
            cmd += ["-i", inp.url]
        vi = next((i for i, x in enumerate(inputs) if x.has_video), 0)
        ai = next((i for i, x in enumerate(inputs) if x.has_audio and (len(inputs) == 1 or not x.has_video)), vi)
        return self._hoist(cmd + self._output_args(s, f"{vi}:v:0", f"{ai}:a:0?", len(inputs), duration, ts_offset,
                                                   caption=caption, gfx=gfx))

    @staticmethod
    def _hoist(cmd: list[str]) -> list[str]:
        """-vaapi_device is a global option and must come before the inputs."""
        if "-vaapi_device" in cmd:
            i = cmd.index("-vaapi_device")
            dev = cmd[i:i + 2]
            del cmd[i:i + 2]
            cmd[1:1] = dev
        return cmd

    def _output_args(self, s: dict, vmap: str, amap: str, n_inputs: int, duration: float, ts_offset: float,
                     force_encode: bool = False, center_logo: bool = False,
                     caption: tuple[str, str, float, float] | list[tuple[str, str, float, float]] | None = None,
                     gfx: dict | None = None, extra_chain: str = "") -> list[str]:
        caps = [caption] if isinstance(caption, tuple) else list(caption or [])      # one window, or several
        w, h, fps = int(s["width"]), int(s["height"]), int(s["fps"])
        args: list[str] = []
        if s["mode"] == "copy" and not force_encode:
            # Pure remux: negligible CPU, no logo (see ARCHITECTURE.md).
            args += ["-map", vmap, "-map", amap, "-c", "copy"]
        else:
            logo = self.logo_path if s.get("logo_enabled") and self.logo_path.is_file() else None
            chain = (f"[{vmap}]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bilinear,"
                     f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps},format=yuv420p")
            if logo:
                args += ["-i", str(logo)]
                scale = float(self.settings["channel"].get("logo_scale") or 1.0)
                pct = 34.0 if center_logo else min(60.0, float(s["logo_width_pct"]) * scale)
                lw = max(16, int(w * pct / 100) // 2 * 2)
                pos = "(W-w)/2:(H-h)/2" if center_logo else f"W-w-{int(s['logo_margin_x'])}:{int(s['logo_margin_y'])}"
                opacity = 1.0 if center_logo else float(s["logo_opacity"])
                # The logo is scaled/faded once (single still frame); blending in
                # yuv420 avoids a per-frame colourspace round trip (~25% less CPU
                # than overlay's default).
                chain += (f"[base];[{n_inputs}:v]scale={lw}:-2:flags=lanczos,format=yuva420p,"
                          f"colorchannelmixer=aa={opacity:.3f}[logo];[base][logo]overlay={pos}:format=yuv420")
            nxt = n_inputs + (1 if logo else 0)             # index of the next extra -i
            badge, window = (gfx or {}).get("badge"), None
            if badge and badge.get("mode", "caption") == "caption":
                if caps:
                    window = [(c[2], c[3]) for c in caps]    # on screen exactly while a caption is
                else:
                    badge = None                             # no caption this run (ident, joined late): no QR either
            if badge:
                args += ["-i", str(badge["png"])]
                en = f":enable='{graphics.enable_expr(window)}'" if window else ""
                chain += (f"[bq];[{nxt}:v]format=yuv420p[qrimg];[bq][qrimg]overlay={badge['layout']['qx']}:{badge['layout']['qy']}"
                          f":format=yuv420{en}" + graphics.badge_filters(badge["layout"], (gfx or {})["font"], badge["label_files"], window))
                nxt += 1
            if gfx and gfx.get("ticker"):
                t = gfx["ticker"]
                args += ["-f", "lavfi", "-i", graphics.ticker_source(t["layout"], t["background"], fps)]
                chain += (f"[bt];[{nxt}:v]{graphics.ticker_chain(t['layout'], gfx['font'], t['text_file'], t['label_file'], t['label_chars'], t['speed'], t['a'], t['b'], t['accent'], t['text_colour'])}[tick];"
                          f"[bt][tick]{graphics.ticker_overlay(t['layout'], t['a'], t['b'], h)}")
                nxt += 1
            for c in caps:
                chain += self._caption_filter(c, w, h, lift=(gfx or {}).get("caption_lift", 0) if badge else 0)
            chain += extra_chain
            enc = str(s.get("encoder") or "libx264")
            vb = int(s["video_bitrate_k"])
            rate = ["-b:v", f"{vb}k", "-maxrate", f"{int(vb * 1.25)}k", "-bufsize", f"{vb * 2}k", "-g", str(fps * 2)]
            if enc == "h264_vaapi":
                args = ["-vaapi_device", str(s.get("vaapi_device") or "/dev/dri/renderD128")] + args
                chain += ",format=nv12,hwupload[v]"
                venc = ["-c:v", "h264_vaapi"] + rate
            elif enc in ("h264_qsv", "h264_nvenc"):
                chain += ",format=nv12[v]"
                venc = ["-c:v", enc] + rate
            else:
                chain += "[v]"
                venc = ["-c:v", "libx264", "-preset", str(s["preset"]), "-profile:v", "main", "-pix_fmt", "yuv420p"] \
                    + rate + ["-keyint_min", str(fps * 2), "-sc_threshold", "0", "-bf", "0", "-threads", "2"]
            args += ["-filter_complex", chain, "-map", "[v]", "-map", amap] + venc + [
                "-c:a", "aac", "-b:a", f"{int(s['audio_bitrate_k'])}k", "-ar", "48000", "-ac", "2"]
        args += ["-t", f"{duration:.3f}", "-output_ts_offset", f"{ts_offset % PTS_WRAP:.3f}",
                 "-muxdelay", "0", "-muxpreload", "0", "-max_interleave_delta", "0",
                 "-mpegts_flags", "+resend_headers+initial_discontinuity", "-pat_period", "0.2",
                 "-mpegts_service_id", "1", "-metadata", f"service_name={self.settings['channel']['name']}",
                 "-metadata", "service_provider=" + str(self.settings["channel"]["name"]).replace(",", " ")[:60], "-f", "mpegts", "pipe:1"]
        return args

    def slate_cmd(self, seconds: float, ts_offset: float) -> list[str]:
        s = self.settings["stream"]
        w, h, fps = int(s["width"]), int(s["height"]), int(s["fps"])
        cmd = [self.cfg.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats", "-progress", "pipe:2",
               "-re", "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps}",
               "-re", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
        return self._hoist(cmd + self._output_args({**s, "logo_enabled": True}, "0:v:0", "1:a:0", 2, seconds, ts_offset,
                                                   force_encode=True, center_logo=True))

    async def _slate(self, seconds: float) -> None:
        """Branded holding card: keeps players connected while there is nothing to show."""
        self.state = "slate"
        self.current = None
        ok, emitted, err = await self._run_ffmpeg(self.slate_cmd(seconds, self.ts_offset))
        self._advance(emitted)
        if not ok and emitted < 0.5:
            if err:
                self.log.error("slate failed", extra={"err": err[-300:]})
            await self._idle_fill(min(seconds, 5))

    async def _idle_fill(self, seconds: float) -> None:
        """Send null TS packets so HTTP connections stay alive while we wait."""
        end = time.time() + seconds
        while time.time() < end and self._should_run():
            self._fanout(NULL_PACKET * 7)
            await asyncio.sleep(0.5)

    async def _run_ffmpeg(self, cmd: list[str]) -> tuple[bool, float, str]:
        """Run one ffmpeg process to completion, streaming its stdout to clients.
        Returns (clean_exit, media_seconds_emitted, stderr_tail)."""
        stall = float(self.settings["stream"]["stall_timeout"])
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, limit=1 << 20)
        except OSError as e:
            return False, 0.0, f"cannot start ffmpeg: {e}"
        self.proc = proc
        progress = {"t": 0.0}
        errlines: deque[str] = deque(maxlen=12)

        async def read_stderr() -> None:
            assert proc.stderr
            while True:
                line = await proc.stderr.readline()
                if not line:
                    return
                txt = line.decode("utf-8", "replace").strip()
                if txt.startswith("out_time_us="):
                    try:
                        progress["t"] = max(progress["t"], int(txt[12:]) / 1e6)
                    except ValueError:
                        pass
                elif txt and "=" not in txt[:24]:
                    errlines.append(re.sub(r"https?://\S+", "<url>", txt)[:300])

        err_task = asyncio.create_task(read_stderr())
        tsclock = TsClock(self.ts_offset, float(self.settings["stream"]["fps"]))
        self._remainder = b""           # every ffmpeg process starts on a packet boundary
        started = time.time()
        stalled = False
        got_data = False
        try:
            assert proc.stdout
            while True:
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(READ_SIZE), timeout=1.0)
                except TimeoutError:
                    last = self.last_data_at if got_data else started
                    if time.time() - (last or started) > stall:
                        stalled = True
                        break
                    if not got_data:
                        self._fanout(NULL_PACKET * 7)      # keep-alive while the source starts
                    if not self._should_run():
                        break
                    continue
                if not chunk:
                    break
                got_data = True
                self.last_data_at = time.time()
                self._rate_window.append((self.last_data_at, len(chunk)))
                self._emit(chunk, tsclock)
                if not self.clients and not self._should_run():
                    break
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()            # see _kill_proc: SIGTERM is not reliable here
                except ProcessLookupError:
                    pass
                await proc.wait()
            await asyncio.gather(err_task, return_exceptions=True)
            self.proc = None
        err = " | ".join(errlines)
        if stalled:
            err = f"no data for {int(stall)}s (stalled) {err}"
        emitted = tsclock.end if tsclock.seen else progress["t"]
        return (proc.returncode == 0 and not stalled), emitted, err

    # -- status -------------------------------------------------------------
    def bitrate_kbps(self) -> int:
        w = [x for x in self._rate_window if time.time() - x[0] < 10]
        if len(w) < 2:
            return 0
        span = max(w[-1][0] - w[0][0], 0.5)
        return int(sum(n for _, n in w[1:]) * 8 / span / 1000)

    def status(self) -> dict[str, Any]:
        now = time.time()
        healthy = self.state == "idle" or (self.last_data_at is not None and now - self.last_data_at < 30) \
            or (self.session_started is not None and now - self.session_started < 30)
        return {
            "channel": self.slug, "state": self.state, "healthy": bool(healthy), "clients": len(self.clients), "radio_listeners": sum(c.audio for c in self.clients),
            "client_list": [{"peer": c.peer, "agent": c.agent[:60], "seconds": int(now - c.connected), "bytes": c.bytes}
                            for c in self.clients],
            "mode": self.settings["stream"]["mode"],
            "session_started": self.session_started if self.state != "idle" else None,
            "bitrate_kbps": self.bitrate_kbps() if self.state != "idle" else 0,
            "bytes_out": self.bytes_out, "items_played": self.items_played, "failures": self.failures,
            "consecutive_failures": self.consecutive_failures, "ffmpeg_restarts": self.ffmpeg_restarts,
            "ffmpeg_pid": self.proc.pid if self.proc else None, "ffmpeg_version": self.caps.version,
            "last_error": self.last_error, "last_error_at": self.last_error_at,
            "last_data_age": round(now - self.last_data_at, 1) if self.last_data_at and self.state != "idle" else None,
            "events": list(self.events)[:25],
        }
