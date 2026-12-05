#!/usr/bin/env python3
"""Resolve tools/seed_tracks.txt (Artist|Title|Year|Genre) to real YouTube video
IDs using yt-dlp search, and write app/seed/library.json.

Development-time tool: the shipped seed manifest is already resolved. Re-run to
refresh it:  python tools/resolve_seed.py [--only-missing]
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yt_dlp

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "tools" / "seed_tracks.txt"
OUT = ROOT / "app" / "seed" / "library.json"

BAD = re.compile(
    r"\b(live|cover|lyric|lyrics|karaoke|reaction|audio|remix|8d|sped up|slowed|"
    r"instrumental|drum|guitar|bass|tutorial|lesson|behind the scenes|making of|"
    r"full album|nightcore|tribute|acoustic|rehearsal|interview|hour|loop)\b",
    re.I,
)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def score(entry: dict, artist: str, title: str) -> float:
    t = norm(entry.get("title") or "")
    ch = norm(entry.get("channel") or entry.get("uploader") or "")
    na, nt = norm(artist), norm(re.sub(r"\(.*?\)", "", title))
    dur = entry.get("duration") or 0
    if not (100 <= dur <= 600):
        return -1
    s = 0.0
    if nt and nt in t:
        s += 4
    else:
        words = [w for w in nt.split() if len(w) > 2]
        if words and sum(w in t for w in words) / len(words) < 0.6:
            return -1
        s += 1.5
    if na in t or na.replace(" ", "") in t.replace(" ", ""):
        s += 2
    if na.replace(" ", "") in ch.replace(" ", ""):
        s += 3
    if "vevo" in ch:
        s += 2
    if entry.get("channel_is_verified"):
        s += 2
    if "official" in t and "video" in t:
        s += 2
    elif "video" in t:
        s += 1
    raw_title = entry.get("title") or ""
    if BAD.search(raw_title) and not BAD.search(title):
        s -= 5
    views = entry.get("view_count") or 0
    if views > 1_000_000:
        s += 1
    if views > 20_000_000:
        s += 1
    return s


def resolve(line: str) -> dict | None:
    artist, title, year, genre = [p.strip() for p in line.split("|")]
    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    q = f"ytsearch6:{artist} {title} official music video"
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            res = ydl.extract_info(q, download=False)
    except Exception as e:  # noqa: BLE001
        print(f"ERR  {artist} - {title}: {e}", file=sys.stderr)
        return None
    best, best_s = None, 3.9
    for e in res.get("entries") or []:
        if not e or not e.get("id"):
            continue
        sc = score(e, artist, title)
        if sc > best_s:
            best, best_s = e, sc
    if not best:
        print(f"MISS {artist} - {title}", file=sys.stderr)
        return None
    print(f"ok   {artist} - {title}  ->  {best['id']}  [{best.get('channel')}] {best.get('title')}  ({best_s})")
    return {
        "artist": artist,
        "title": title,
        "year": int(year),
        "genre": genre,
        "category": "music_video",
        "source": "youtube",
        "video_id": best["id"],
        "duration": int(best.get("duration") or 0),
        "matched_title": best.get("title"),
        "matched_channel": best.get("channel"),
    }


def main() -> None:
    global SRC, OUT
    # --batch NAME: resolve tools/seed_tracks_NAME.txt into app/seed/library_NAME.json,
    # leaving out anything the main seed already has (extra seed files are merged at startup)
    known: set[str] = set()
    known_tracks: set[tuple[str, str]] = set()
    if "--batch" in sys.argv:
        name = sys.argv[sys.argv.index("--batch") + 1]
        for it in json.loads(OUT.read_text())["items"]:
            known.add(it["video_id"])
            known_tracks.add((norm(it["artist"]), norm(it["title"])))
        SRC = ROOT / "tools" / f"seed_tracks_{name}.txt"
        OUT = ROOT / "app" / "seed" / f"library_{name}.json"
    lines = [l.strip() for l in SRC.read_text().splitlines() if l.strip() and not l.startswith("#")]
    existing: dict[tuple[str, str], dict] = {}
    if "--only-missing" in sys.argv and OUT.exists():
        for it in json.loads(OUT.read_text())["items"]:
            existing[(it["artist"], it["title"])] = it
    todo = [l for l in lines if tuple(p.strip() for p in l.split("|")[:2]) not in existing
            and tuple(norm(p) for p in l.split("|")[:2]) not in known_tracks]
    with ThreadPoolExecutor(4) as ex:
        results = list(ex.map(resolve, todo))
    items = list(existing.values()) + [r for r in results if r]
    seen: set[str] = set(known)
    uniq = []
    for it in items:
        if it["video_id"] in seen:
            continue
        seen.add(it["video_id"])
        uniq.append(it)
    if "--batch" in sys.argv:
        # Batch tracks were picked for one channel and stay there, so the primary
        # channel's mix is not diluted. Widen per item in the UI (Library -> Edit).
        for it in uniq:
            it["channels"] = "prock" if it["genre"] in ("punk", "ska-punk", "pop-punk") else "scuzz"
    uniq.sort(key=lambda i: (i["artist"].lower(), i["year"], i["title"].lower()))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"version": 1, "items": uniq}, indent=1, ensure_ascii=False) + "\n")
    print(f"\nresolved {len(uniq)}/{len(lines)} -> {OUT}", file=sys.stderr)


if __name__ == "__main__":
    main()
