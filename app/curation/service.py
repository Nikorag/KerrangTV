"""The curation job runner and the review/import operations.

A job asks a provider for track *names* in batches, finds each one on YouTube, scores the match and stores it as a
candidate. Nothing reaches the library until an administrator approves candidates and imports them, and a video id only
ever comes from a YouTube result. Progress is written after every candidate and batch, so a job can be cancelled,
survives a restart (it is marked interrupted) and can be resumed where it stopped.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any
from urllib.parse import urlparse

from ..catalogue import norm_text, resolve_library, track_key
from ..config import Config
from ..db import Database
from ..youtube import YouTube, YouTubeError, thumb_url, watch_url
from .openai_provider import OpenAIProvider
from .provider import CurationProvider, ProviderError, Suggestion, Usage, parse_suggestions
from .verify import GOOD, rank, score

log = logging.getLogger("kerrang.curation")

MAX_TARGET = 500
MAX_PROMPT = 2000
VALID = ("proposed", "approved", "imported")       # candidates that count towards a job's target
OPEN = ("queued", "running")
SETTABLE = ("proposed", "approved", "rejected")


class CurationError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class _NamedProvider(CurationProvider):
    """The 'provider' of a job whose track names were supplied by an agent (over MCP): no model is involved. It hands out
    the supplied names that have no candidate yet, so a resumed job carries on where it stopped."""
    name = "agent"

    def __init__(self, names: Callable[[], list[dict[str, Any]]], done: Callable[[], set[str]]) -> None:
        self.names, self.done = names, done

    async def plan(self, prompt: str, controls: dict[str, Any]) -> tuple[dict[str, Any], Usage]:
        return {"summary": "track names supplied by an agent"}, Usage()

    async def suggest(self, plan: dict[str, Any], exclude: list[str], count: int,
                      controls: dict[str, Any]) -> tuple[list[Suggestion], Usage]:
        done = self.done()
        todo = [Suggestion(n["artist"], n["title"], n.get("year"), n.get("genre", "")) for n in self.names()
                if track_key(n["artist"], n["title"]) not in done]
        return todo[:count], Usage()


class _YouTubeBusy(Exception):
    """YouTube kept refusing: stop and let the administrator resume later."""


def _loads(v: Any, default: Any) -> Any:
    try:
        out = json.loads(v) if isinstance(v, str) else v
        return out if isinstance(out, type(default)) else default
    except ValueError:
        return default


class Curation:
    def __init__(self, db: Database, lib, yt: YouTube, cfg: Config, provider: CurationProvider | None = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, pace: float = 0.5, batch_size: int = 20) -> None:
        self.db, self.lib, self.yt, self.cfg = db, lib, yt, cfg
        self.provider_override = provider
        self.sleep, self.pace, self.batch_size = sleep, pace, batch_size
        self.tasks: dict[int, asyncio.Task] = {}
        self._gate = asyncio.Semaphore(1)            # one job at a time: be gentle with YouTube and the provider
        self._cancel: set[int] = set()

    # -- availability -------------------------------------------------------
    def model(self) -> str:
        return (self.db.meta_get("ai_model") or self.cfg.openai_model or "").strip()

    def set_model(self, model: str) -> str:
        model = (model or "").strip()
        if len(model) > 100 or any(c.isspace() for c in model):
            raise CurationError("a model name is a single word of up to 100 characters")
        self.db.meta_set("ai_model", model)
        return self.model()

    def status(self) -> dict[str, Any]:
        has_key, model = bool(self.cfg.openai_api_key), self.model()
        reason = ""
        if self.provider_override is None:
            if not has_key:
                reason = "no API key: set OPENAI_API_KEY"
            elif not model:
                reason = "no model: set OPENAI_MODEL or choose one here"
        return {"available": not reason, "reason": reason, "provider": "openai", "model": model, "has_key": has_key,
                "base_url": urlparse(self.cfg.openai_base_url).netloc or self.cfg.openai_base_url,
                "default_model": self.cfg.openai_model, "max_target": MAX_TARGET}

    def _provider(self) -> CurationProvider:
        if self.provider_override is not None:
            return self.provider_override
        return OpenAIProvider(lambda: self.cfg.openai_api_key, self.model, self.cfg.openai_base_url, self.cfg.openai_timeout,
                              sleep=self.sleep)

    def _require(self) -> None:
        st = self.status()
        if not st["available"]:
            raise CurationError(f"AI curation is not set up ({st['reason']})", 503)

    # -- jobs ---------------------------------------------------------------
    @staticmethod
    def _controls(raw: Any) -> dict[str, Any]:
        if raw in (None, ""):
            return {}
        if not isinstance(raw, dict):
            raise CurationError("controls must be an object")
        known = {"eras", "genres", "exclude_artists", "max_per_artist", "year_from", "year_to"}
        bad = sorted(set(raw) - known)
        if bad:
            raise CurationError(f"unknown control: {', '.join(bad)}")
        out: dict[str, Any] = {}
        for k, cap in (("eras", 10), ("genres", 10), ("exclude_artists", 50)):
            if k in raw:
                v = raw[k]
                if not isinstance(v, list) or len(v) > cap or any(not isinstance(x, str) for x in v):
                    raise CurationError(f"{k} must be a list of up to {cap} names")
                out[k] = [x.strip()[:60] for x in v if x.strip()]
        for k, lo, hi in (("max_per_artist", 1, 20), ("year_from", 1900, 2100), ("year_to", 1900, 2100)):
            if raw.get(k) not in (None, ""):
                try:
                    n = int(raw[k])
                except (TypeError, ValueError) as e:
                    raise CurationError(f"{k} must be a whole number") from e
                if not lo <= n <= hi:
                    raise CurationError(f"{k} must be between {lo} and {hi}")
                out[k] = n
        if out.get("year_from") and out.get("year_to") and out["year_from"] > out["year_to"]:
            raise CurationError("year_from must not be after year_to")
        return out

    def _row(self, jid: Any) -> dict[str, Any]:
        try:
            r = self.db.one("SELECT * FROM ai_jobs WHERE id=?", (int(jid),))
        except (TypeError, ValueError):
            r = None
        if r is None:
            raise CurationError(f"no such job: {jid}", 404)
        return dict(r)

    def job(self, jid: Any) -> dict[str, Any]:
        d = self._row(jid)
        d["params"], d["plan"], d["usage"] = _loads(d["params"], {}), _loads(d["plan"], {}), _loads(d["usage"], {})
        d["counts"] = {r["status"]: r["c"] for r in self.db.q(
            "SELECT status, COUNT(*) c FROM ai_candidates WHERE job_id=? GROUP BY status", (d["id"],))}
        d["running"] = d["id"] in self.tasks and not self.tasks[d["id"]].done()
        return d

    def jobs(self) -> list[dict[str, Any]]:
        return [self.job(r["id"]) for r in self.db.q("SELECT id FROM ai_jobs ORDER BY id DESC LIMIT 100")]

    def create(self, prompt: str, target: Any = 50, library: Any = None, controls: Any = None) -> dict[str, Any]:
        self._require()
        prompt = (prompt or "").strip()
        if not prompt:
            raise CurationError("say what you want the library to contain")
        if len(prompt) > MAX_PROMPT:
            raise CurationError(f"keep the request under {MAX_PROMPT} characters")
        try:
            target = int(target)
        except (TypeError, ValueError) as e:
            raise CurationError("the number of tracks must be a whole number") from e
        if not 1 <= target <= MAX_TARGET:
            raise CurationError(f"ask for between 1 and {MAX_TARGET} tracks")
        lid = None
        if library not in (None, ""):
            lid = resolve_library(self.db, library)
            if lid is None:
                raise CurationError(f"no such library: {library}", 404)
        now = time.time()
        cur = self.db.x("INSERT INTO ai_jobs(prompt, params, status, target, library_id, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?)", (prompt, json.dumps(self._controls(controls)), "queued", target, lid, now, now))
        jid = int(cur.lastrowid)
        self._start(jid)
        return self.job(jid)

    # -- tracks named by an agent (no language model) -------------------------
    def _named(self, jid: int) -> CurationProvider:
        return _NamedProvider(lambda: _loads(self._row(jid)["params"], {}).get("names", []), lambda: self._job_keys(jid))

    @staticmethod
    def _names(tracks: Any) -> list[dict[str, Any]]:
        """Artist/title/year/genre from an agent's list, cleaned the way a model's answer is. Anything else is dropped."""
        if not isinstance(tracks, list) or not tracks:
            raise CurationError("tracks must be a non-empty list of {artist, title, year?, genre?}")
        out, seen = [], set()
        for s in parse_suggestions(tracks):
            k = track_key(s.artist, s.title)
            if k and k not in seen:
                seen.add(k)
                out.append({"artist": s.artist, "title": s.title, "year": s.year, "genre": s.genre})
        if not out:
            raise CurationError("none of the tracks had both an artist and a title")
        return out

    def create_from_names(self, tracks: Any, library: Any = None, controls: Any = None, description: str = "") -> dict[str, Any]:
        """A job for tracks the caller names. They are found on YouTube, scored and reviewed exactly like a model's
        suggestions, but no provider key or model is needed."""
        names = self._names(tracks)
        if len(names) > MAX_TARGET:
            raise CurationError(f"give at most {MAX_TARGET} tracks per job")
        lid = None
        if library not in (None, ""):
            lid = resolve_library(self.db, library)
            if lid is None:
                raise CurationError(f"no such library: {library}", 404)
        params = self._controls(controls)
        params["names"] = names
        desc = " ".join((description or "").split())[:MAX_PROMPT] or "Tracks named by an agent"
        now = time.time()
        cur = self.db.x("INSERT INTO ai_jobs(kind, prompt, params, status, target, library_id, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?,?,?)", ("agent", desc, json.dumps(params), "queued", len(names), lid, now, now))
        jid = int(cur.lastrowid)
        self._start(jid)
        return self.job(jid)

    def add_names(self, jid: Any, tracks: Any) -> dict[str, Any]:
        """More tracks for an agent's job that is not running. Names it already has are ignored."""
        j = self._row(jid)
        if j["kind"] != "agent":
            raise CurationError("only a job made from named tracks can be given more names", 409)
        if j["id"] in self.tasks:
            raise CurationError("the job is still running: wait for it to finish, then add more", 409)
        params = _loads(j["params"], {})
        have = {track_key(n["artist"], n["title"]) for n in params.get("names", [])}
        fresh = [n for n in self._names(tracks) if track_key(n["artist"], n["title"]) not in have]
        if not fresh:
            raise CurationError("the job already has all of those tracks", 409)
        if len(params.get("names", [])) + len(fresh) > MAX_TARGET:
            raise CurationError(f"a job holds at most {MAX_TARGET} tracks: start another", 409)
        params["names"] = [*params.get("names", []), *fresh]
        self._set(j["id"], params=json.dumps(params), target=j["target"] + len(fresh))
        return self.resume(j["id"])

    def _start(self, jid: int) -> None:
        t = asyncio.create_task(self._run(jid), name=f"curation-{jid}")
        self.tasks[jid] = t

        def done(_t: asyncio.Task, j: int = jid) -> None:
            self.tasks.pop(j, None)
        t.add_done_callback(done)

    def _set(self, jid: int, **f: Any) -> None:
        f["updated_at"] = time.time()
        self.db.x(f"UPDATE ai_jobs SET {','.join(f'{k}=?' for k in f)} WHERE id=?", (*f.values(), jid))

    def cancel(self, jid: Any) -> dict[str, Any]:
        j = self._row(jid)
        if j["status"] not in (*OPEN, "interrupted"):
            raise CurationError(f"the job is already {j['status']}", 409)
        self._cancel.add(j["id"])
        self._set(j["id"], cancel_requested=1)
        if j["id"] not in self.tasks:                    # nothing is running it: it stops here
            self._set(j["id"], status="cancelled", note="cancelled")
            self._cancel.discard(j["id"])
        return self.job(j["id"])

    def resume(self, jid: Any, target: Any = None) -> dict[str, Any]:
        j = self._row(jid)
        if j["kind"] != "agent":
            self._require()
        if j["status"] in OPEN and j["id"] in self.tasks:
            raise CurationError("the job is already running", 409)
        new_target = j["target"]
        if target not in (None, ""):
            try:
                new_target = int(target)
            except (TypeError, ValueError) as e:
                raise CurationError("the number of tracks must be a whole number") from e
            if not 1 <= new_target <= MAX_TARGET:
                raise CurationError(f"ask for between 1 and {MAX_TARGET} tracks")
        if j["status"] == "completed" and self._found(j["id"]) >= new_target:
            raise CurationError("the job already has all the tracks it was asked for; raise the target to ask for more", 409)
        self._cancel.discard(j["id"])
        self._set(j["id"], status="queued", cancel_requested=0, error="", note="", target=new_target)
        self._start(j["id"])
        return self.job(j["id"])

    def delete(self, jid: Any) -> None:
        j = self._row(jid)
        if j["status"] in OPEN and j["id"] in self.tasks:
            raise CurationError("cancel the job first", 409)
        self.db.x("DELETE FROM ai_candidates WHERE job_id=?", (j["id"],))
        self.db.x("DELETE FROM ai_jobs WHERE id=?", (j["id"],))

    def recover(self) -> int:
        """At start-up: a job the last run left queued or running was interrupted, and can be resumed."""
        rows = self.db.q("SELECT id FROM ai_jobs WHERE status IN ('queued','running')")
        for r in rows:
            self._set(r["id"], status="interrupted", note="the server restarted while this was running")
        return len(rows)

    async def shutdown(self) -> None:
        for t in list(self.tasks.values()):
            t.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)

    # -- the runner -----------------------------------------------------------
    def _cancelled(self, jid: int) -> bool:
        return jid in self._cancel

    def _found(self, jid: int) -> int:
        marks = ",".join("?" * len(VALID))
        r = self.db.one(f"SELECT COUNT(*) c FROM ai_candidates WHERE job_id=? AND status IN ({marks})", (jid, *VALID))
        return int(r["c"]) if r else 0

    async def _run(self, jid: int) -> None:
        try:
            async with self._gate:
                if self._cancelled(jid):
                    self._set(jid, status="cancelled", note="cancelled")
                    return
                self._set(jid, status="running", error="", note="")
                await self._execute(jid)
        except asyncio.CancelledError:
            self._set(jid, status="interrupted", note="stopped because the server is shutting down")
            raise
        except ProviderError as e:
            log.warning("curation job stopped by the provider", extra={"job": jid, "retryable": e.retryable})
            self._set(jid, status="failed", error=str(e)[:300], note="")
        except _YouTubeBusy:
            self._set(jid, status="failed", error="YouTube is refusing requests (rate limit); resume the job later", note="")
        except Exception:                                   # noqa: BLE001
            log.exception("curation job crashed", extra={"job": jid})
            self._set(jid, status="failed", error="internal error: see the server log", note="")
        finally:
            self._cancel.discard(jid)

    def _exclude(self, jid: int, library_id: int | None) -> list[str]:
        out = [f"{r['artist']} - {r['title']}" for r in self.db.q(
            "SELECT artist, title FROM ai_candidates WHERE job_id=? ORDER BY id DESC LIMIT 400", (jid,))]
        if library_id is not None:
            out += [f"{r['artist']} - {r['title']}" for r in self.db.q(
                "SELECT i.artist, i.title FROM library_items li JOIN items i ON i.id=li.item_id WHERE li.library_id=? "
                "ORDER BY i.id DESC LIMIT 200", (library_id,))]
        return out

    def _catalogue_keys(self) -> dict[str, int]:
        keys: dict[str, int] = {}
        for r in self.db.q("SELECT id, artist, title FROM items WHERE category='music_video' AND source<>'system'"):
            k = track_key(r["artist"], r["title"])
            if k:
                keys.setdefault(k, r["id"])
        return keys

    async def _execute(self, jid: int) -> None:
        job = self._row(jid)
        controls = _loads(job["params"], {})
        provider = self._named(jid) if job["kind"] == "agent" else self._provider()
        usage = Usage(**{k: int(v) for k, v in _loads(job["usage"], {}).items() if k in Usage.__dataclass_fields__})
        plan = _loads(job["plan"], {})
        if not plan:
            plan, u = await provider.plan(job["prompt"], controls)
            usage.add(u)
            self._set(jid, plan=json.dumps(plan), usage=json.dumps(usage.as_dict()))
        target, stale, ran = job["target"], 0, 0
        max_batches = max(3, -(-target // self.batch_size) * 3)
        busy = 0
        while True:
            found = self._found(jid)
            if found >= target:
                return self._finish(jid, "completed", f"found {found} tracks")
            if self._cancelled(jid):
                return self._finish(jid, "cancelled", "cancelled")
            if ran >= max_batches:
                return self._finish(jid, "completed", f"stopped after {ran} batches with {found} of {target} tracks")
            want = min(self.batch_size, max(5, (target - found) * 2))     # ask for more than are needed: some will not match
            suggestions, u = await provider.suggest(plan, self._exclude(jid, job["library_id"]), want, controls)
            usage.add(u)
            if job["kind"] == "agent" and not suggestions:        # every named track has been tried
                return self._finish(jid, "completed", f"{self._found(jid)} of {len(_loads(self._row(jid)['params'], {}).get('names', []))} named tracks matched")
            ran += 1
            batch = self._row(jid)["batches"] + 1
            known, mine = self._catalogue_keys(), self._job_keys(jid)
            per_artist = self._artist_counts(jid)
            cap = int(controls.get("max_per_artist") or 3)
            new_valid, touched = 0, False
            for s in suggestions:
                if self._cancelled(jid) or self._found(jid) >= target:
                    break
                key = track_key(s.artist, s.title)
                if not key or key in mine:
                    continue                                  # the same song twice, or one we already have a candidate for
                mine.add(key)
                touched = True
                a = norm_text(s.artist)
                if key in known:
                    self._candidate(jid, batch, s, status="duplicate", item_id=known[key],
                                    warnings=["already in your catalogue"])
                    continue
                if a in {norm_text(x) for x in controls.get("exclude_artists", [])}:
                    continue
                if per_artist[a] >= cap:
                    self._candidate(jid, batch, s, status="rejected", warnings=[f"already {cap} tracks by this artist"])
                    continue
                try:
                    fields = await self._match(jid, s, controls)
                    busy = 0
                except _YouTubeBusy:
                    busy += 1
                    if busy >= 3:
                        raise
                    fields = {"status": "rejected", "warnings": ["YouTube was busy: try this one again later"]}
                cid = self._candidate(jid, batch, s, **fields)
                if fields["status"] in VALID:
                    new_valid += 1
                    per_artist[a] += 1
                self._set(jid, found=self._found(jid), batches=batch - 1, usage=json.dumps(usage.as_dict()))
                if cid:
                    await self.sleep(self.pace)
            # a batch the job was cancelled out of before it used anything is not counted: resuming asks again
            self._set(jid, found=self._found(jid), batches=batch if touched else batch - 1, usage=json.dumps(usage.as_dict()))
            stale = 0 if new_valid else stale + 1
            if job["kind"] != "agent" and stale >= 2 and self._found(jid) < target and not self._cancelled(jid):
                return self._finish(jid, "completed",
                                    f"the provider ran out of new tracks: {self._found(jid)} of {target} found")

    def _finish(self, jid: int, status: str, note: str) -> None:
        self._set(jid, status=status, note=note, found=self._found(jid))

    def _job_keys(self, jid: int) -> set[str]:
        return {k for k in (track_key(r["artist"], r["title"]) for r in self.db.q(
            "SELECT artist, title FROM ai_candidates WHERE job_id=?", (jid,))) if k}

    def _artist_counts(self, jid: int) -> Counter:
        marks = ",".join("?" * len(VALID))
        return Counter(norm_text(r["artist"]) for r in self.db.q(
            f"SELECT artist FROM ai_candidates WHERE job_id=? AND status IN ({marks})", (jid, *VALID)))

    async def _yt(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """A YouTube call, retried a few times when YouTube is only busy. Anything else is raised as it is."""
        for attempt in range(3):
            try:
                return await call()
            except YouTubeError as e:
                if not e.transient:
                    raise
                if attempt == 2:
                    raise _YouTubeBusy() from e
                await self.sleep(2.0 * (attempt + 1))

    async def _match(self, jid: int, s, controls: dict[str, Any]) -> dict[str, Any]:
        """Find the song's video. The result is the fields of a candidate: the video comes from YouTube only."""
        try:
            results = await self._yt(lambda: self.yt.search(f"{s.artist} {s.title} official video", 10))
        except YouTubeError as e:
            return {"status": "rejected", "warnings": [f"YouTube search failed: {e.detail or e.status}"[:200]]}
        ranked = rank(s.artist, s.title, results)
        if not ranked:
            return {"status": "rejected", "warnings": ["no matching video found on YouTube"]}
        used = {r["video_id"] for r in self.db.q("SELECT video_id FROM ai_candidates WHERE job_id=? AND video_id IS NOT NULL", (jid,))}
        alternatives = [self._compact(c, w, r) for c, w, r in ranked[1:6]]
        for conf, warns, r in ranked[:3]:
            vid = r["video_id"]
            if vid in used:
                continue
            existing = self.db.item_by_video(vid)
            if existing:
                return self._fields(r, conf, ["this video is already in your catalogue"], alternatives,
                                    status="duplicate", item_id=existing["id"])
            try:
                meta = await self._yt(partial(self.yt.metadata, vid))
            except YouTubeError:
                continue                                      # not playable: try the next best match
            except _YouTubeBusy:
                return self._fields(r, conf * 0.85, [*warns, "could not check that the video plays (YouTube is busy)"], alternatives)
            if meta.get("status") != "ok" or not float(meta.get("duration") or 0):
                continue
            warns = list(warns)
            if conf < GOOD:
                warns.append("weak match: check it before approving")
            year = meta.get("year") or meta.get("upload_year")
            if s.year and meta.get("year") and abs(int(meta["year"]) - s.year) > 1:
                warns.append(f"YouTube lists the year as {meta['year']}, not {s.year}")
            lo, hi = controls.get("year_from"), controls.get("year_to")
            if (s.year or year) and ((lo and (s.year or year) < lo) or (hi and (s.year or year) > hi)):
                warns.append("outside the years you asked for")
            return self._fields(r, conf, warns, alternatives, duration=float(meta["duration"]), year=s.year or year)
        return {"status": "rejected", "warnings": ["the best matches are not playable"], "alternatives": alternatives}

    @staticmethod
    def _compact(conf: float, warns: list[str], r: dict[str, Any]) -> dict[str, Any]:
        return {"video_id": r["video_id"], "raw_title": str(r.get("raw_title") or "")[:200], "channel": str(r.get("channel") or "")[:100],
                "duration": float(r.get("duration") or 0), "thumbnail": thumb_url(r["video_id"]), "confidence": conf,
                "warnings": warns}

    @staticmethod
    def _fields(r: dict[str, Any], conf: float, warns: list[str], alternatives: list, status: str = "proposed",
                item_id: int | None = None, duration: float | None = None, year: int | None = None) -> dict[str, Any]:
        vid = r["video_id"]
        return {"status": status, "video_id": vid, "url": watch_url(vid), "duration": duration or float(r.get("duration") or 0),
                "thumbnail": thumb_url(vid), "found_title": str(r.get("raw_title") or "")[:200],
                "channel": str(r.get("channel") or "")[:100], "confidence": round(conf, 3), "warnings": warns,
                "alternatives": alternatives, "item_id": item_id, "year": year}

    def _candidate(self, jid: int, batch: int, s, status: str = "proposed", warnings: list[str] | None = None,
                   item_id: int | None = None, **f: Any) -> int:
        year = f.get("year") if f.get("year") else s.year
        cur = self.db.x(
            "INSERT INTO ai_candidates(job_id, batch, artist, title, year, genre, video_id, url, duration, thumbnail, "
            "found_title, channel, confidence, warnings, alternatives, status, item_id, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, batch, s.artist, s.title, year, s.genre, f.get("video_id"), f.get("url", ""), f.get("duration", 0),
             f.get("thumbnail", ""), f.get("found_title", ""), f.get("channel", ""), f.get("confidence", 0),
             json.dumps(f.get("warnings", warnings or [])), json.dumps(f.get("alternatives", [])), status,
             item_id if item_id is not None else f.get("item_id"), time.time()))
        return int(cur.lastrowid)

    # -- review ---------------------------------------------------------------
    def _cand(self, r) -> dict[str, Any]:
        d = dict(r)
        d["warnings"], d["alternatives"] = _loads(d["warnings"], []), _loads(d["alternatives"], [])
        return d

    def candidate(self, cid: Any) -> dict[str, Any]:
        try:
            r = self.db.one("SELECT * FROM ai_candidates WHERE id=?", (int(cid),))
        except (TypeError, ValueError):
            r = None
        if r is None:
            raise CurationError(f"no such candidate: {cid}", 404)
        return self._cand(r)

    def candidates(self, jid: Any, status: str = "", batch: int | None = None, limit: int = 200, offset: int = 0) -> dict[str, Any]:
        jid = self._row(jid)["id"]
        where, args = ["job_id=?"], [jid]
        if status:
            where.append("status=?"); args.append(status)
        if batch is not None:
            where.append("batch=?"); args.append(batch)
        w = " AND ".join(where)
        count = self.db.one(f"SELECT COUNT(*) c FROM ai_candidates WHERE {w}", args)
        total = int(count["c"]) if count else 0
        rows = self.db.q(f"SELECT * FROM ai_candidates WHERE {w} ORDER BY confidence DESC, id LIMIT ? OFFSET ?",
                         (*args, int(limit), int(offset)))
        return {"total": total, "candidates": [self._cand(r) for r in rows]}

    def update_candidate(self, cid: Any, fields: dict[str, Any]) -> dict[str, Any]:
        c = self.candidate(cid)
        if c["status"] in ("imported", "duplicate"):
            raise CurationError(f"this track is already {c['status']}", 409)
        sets: dict[str, Any] = {}
        for k, limit in (("artist", 150), ("title", 150)):
            if k in fields:
                v = " ".join(str(fields[k] or "").split())[:limit]
                if not v:
                    raise CurationError(f"{k} cannot be empty")
                sets[k] = v
        if "genre" in fields:
            sets["genre"] = " ".join(str(fields["genre"] or "").split())[:40].lower()
        if "year" in fields:
            try:
                y = int(fields["year"]) if fields["year"] not in (None, "") else None
            except (TypeError, ValueError) as e:
                raise CurationError("year must be a whole number") from e
            if y is not None and not 1900 < y < 2100:
                raise CurationError("year out of range")
            sets["year"] = y
        if "status" in fields:
            if fields["status"] not in SETTABLE:
                raise CurationError(f"status must be one of {', '.join(SETTABLE)}")
            if fields["status"] == "approved" and not c["video_id"]:
                raise CurationError("there is no video for this track yet: find one first", 409)
            sets["status"] = fields["status"]
        if sets:
            self.db.x(f"UPDATE ai_candidates SET {','.join(f'{k}=?' for k in sets)} WHERE id=?", (*sets.values(), c["id"]))
            self._set(c["job_id"], found=self._found(c["job_id"]))
        return self.candidate(c["id"])

    def set_status(self, jid: Any, ids: Any, status: str) -> int:
        if status not in SETTABLE:
            raise CurationError(f"status must be one of {', '.join(SETTABLE)}")
        jid = self._row(jid)["id"]
        try:
            ids = sorted({int(i) for i in ids or []})
        except (TypeError, ValueError) as e:
            raise CurationError("ids must be whole numbers") from e
        n = 0
        for i in ids:
            r = self.db.one("SELECT status, video_id FROM ai_candidates WHERE id=? AND job_id=?", (i, jid))
            if not r or r["status"] in ("imported", "duplicate") or (status == "approved" and not r["video_id"]):
                continue
            self.db.x("UPDATE ai_candidates SET status=? WHERE id=?", (status, i))
            n += 1
        self._set(jid, found=self._found(jid))
        return n

    def approve_verified(self, jid: Any) -> int:
        """Approve every proposed track that matched cleanly: a good score and no warnings."""
        jid = self._row(jid)["id"]
        cur = self.db.x("UPDATE ai_candidates SET status='approved' WHERE job_id=? AND status='proposed' AND video_id IS NOT NULL "
                        "AND confidence>=? AND warnings='[]'", (jid, GOOD))
        return int(cur.rowcount or 0)

    async def alternatives(self, cid: Any) -> list[dict[str, Any]]:
        """Search YouTube again for this track and keep the results, so the administrator can switch to another video."""
        c = self.candidate(cid)
        if c["status"] in ("imported", "duplicate"):
            raise CurationError(f"this track is already {c['status']}", 409)
        try:
            results = await self._yt(lambda: self.yt.search(f"{c['artist']} {c['title']}", 12))
        except (YouTubeError, _YouTubeBusy) as e:
            raise CurationError(f"YouTube search failed: {getattr(e, 'detail', 'busy')}", 502) from e
        out = []
        for r in results:
            conf, warns = score(c["artist"], c["title"], r)
            row = self._compact(conf, warns, r)
            row["in_library"] = bool(self.db.item_by_video(r["video_id"]))
            out.append(row)
        out.sort(key=lambda x: x["confidence"], reverse=True)
        out = out[:8]
        self.db.x("UPDATE ai_candidates SET alternatives=? WHERE id=?", (json.dumps(out), c["id"]))
        return out

    async def replace_video(self, cid: Any, video_id: str) -> dict[str, Any]:
        """Switch a candidate to another of the videos YouTube returned for it (from `alternatives`)."""
        c = self.candidate(cid)
        if c["status"] in ("imported", "duplicate"):
            raise CurationError(f"this track is already {c['status']}", 409)
        pick = next((a for a in c["alternatives"] if a.get("video_id") == video_id), None)
        if pick is None:
            raise CurationError("choose one of the videos listed for this track (find another first)", 400)
        try:
            meta = await self._yt(lambda: self.yt.metadata(video_id))
        except (YouTubeError, _YouTubeBusy) as e:
            raise CurationError(f"that video cannot be played: {getattr(e, 'detail', 'YouTube is busy')}", 409) from e
        if meta.get("status") != "ok":
            raise CurationError("that video cannot be played", 409)
        existing = self.db.item_by_video(video_id)
        warns = [w for w in pick.get("warnings", [])] + ["chosen by you"]
        self.db.x("UPDATE ai_candidates SET video_id=?, url=?, duration=?, thumbnail=?, found_title=?, channel=?, confidence=?, "
                  "warnings=?, status=?, item_id=? WHERE id=?",
                  (video_id, watch_url(video_id), float(meta.get("duration") or pick["duration"]), thumb_url(video_id),
                   pick["raw_title"], pick["channel"], pick["confidence"], json.dumps(warns),
                   "duplicate" if existing else "proposed", existing["id"] if existing else None, c["id"]))
        self._set(c["job_id"], found=self._found(c["job_id"]))
        return self.candidate(c["id"])

    # -- import ---------------------------------------------------------------
    def import_approved(self, jid: Any, library: Any = None, ids: Any = None) -> dict[str, Any]:
        """Add the approved tracks to a library through the normal ingest, then check they play. Nothing else is imported."""
        job = self._row(jid)
        lid = resolve_library(self.db, library) if library not in (None, "") else job["library_id"]
        if library not in (None, "") and lid is None:
            raise CurationError(f"no such library: {library}", 404)
        if lid is None:
            lid = self.db.default_library_id()
        if lid is None:
            raise CurationError("there is no library to import into: create one first", 409)
        rows = self.db.q("SELECT * FROM ai_candidates WHERE job_id=? AND status='approved' AND video_id IS NOT NULL ORDER BY id",
                         (job["id"],))
        wanted = None
        if ids is not None:
            try:
                wanted = {int(i) for i in ids}
            except (TypeError, ValueError) as e:
                raise CurationError("ids must be whole numbers") from e
        added: list[int] = []
        linked, errors = 0, []
        for r in rows:
            if wanted is not None and r["id"] not in wanted:
                continue
            try:
                item_id, res = self.lib.add_record(
                    {"source": "youtube", "video_id": r["video_id"], "title": r["title"], "artist": r["artist"], "year": r["year"],
                     "genre": r["genre"], "duration": r["duration"], "thumbnail": r["thumbnail"], "category": "music_video"},
                    via=f"ai:{job['id']}", library=lid)
            except ValueError as e:
                errors.append(f"{r['artist']} - {r['title']}: {e}"[:300])
                continue
            if res == "added":
                added.append(int(item_id))
                self.db.x("UPDATE ai_candidates SET status='imported', item_id=? WHERE id=?", (item_id, r["id"]))
            else:
                linked += 1
                self.db.x("UPDATE ai_candidates SET status='duplicate', item_id=? WHERE id=?", (item_id, r["id"]))
        check = self.lib.start_check(added) if added else None
        self._set(job["id"], found=self._found(job["id"]))
        return {"imported": len(added), "linked": linked, "errors": errors, "library_id": lid,
                "check_job": check["id"] if check else None}
