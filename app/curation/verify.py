"""Matching a suggested track to the YouTube videos found for it.

The model supplies names; this decides which search result, if any, is that song's official video and says why not
when it is unsure. Nothing here talks to YouTube: it scores the results the caller already has.
"""
from __future__ import annotations

import re
from typing import Any

from ..catalogue import norm_text

MIN_SECONDS, MAX_SECONDS = 60, 900
GOOD, WEAK = 0.75, 0.45                 # at least GOOD with no warnings is "verified"; below WEAK is no match

# kinds of upload that are the wrong thing even when the names match
ALTERNATES = {
    "live": r"\blive\b|\bconcert\b|\bin concert\b|\bglastonbury\b|\bunplugged\b",
    "cover": r"\bcover(ed)?\b|\btribute\b",
    "remix": r"\bremix\b|\bmashup\b|\bbootleg\b|\bnightcore\b|\bsped up\b|\bslowed\b|\breverb\b|\b8d\b",
    "lyric video": r"\blyrics?\b|\blyric video\b|\bkaraoke\b|\binstrumental\b",
    "acoustic": r"\bacoustic\b|\bpiano version\b|\bsession\b",
    "reaction or tutorial": r"\breaction\b|\btutorial\b|\blesson\b|\bhow to play\b|\bparody\b|\bfan made\b",
}
_ALT = {k: re.compile(v, re.I) for k, v in ALTERNATES.items()}


def _tokens(s: str) -> set[str]:
    return {t for t in norm_text(s).split() if len(t) > 1 or t.isdigit()}


def _overlap(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a) if a else 0.0


def score(artist: str, title: str, result: dict[str, Any]) -> tuple[float, list[str]]:
    """(confidence 0..1, warnings) for one search result against a suggested artist and title."""
    raw = str(result.get("raw_title") or "")
    found_title, found_artist = str(result.get("title") or raw), str(result.get("artist") or "")
    channel = str(result.get("channel") or "")
    n_artist, n_title = norm_text(artist), norm_text(title)
    hay = norm_text(f"{raw} {found_artist} {channel}")
    warnings: list[str] = []
    conf = 0.0

    # the title is what must match
    if n_title and norm_text(found_title) == n_title:
        conf += 0.45
    elif n_title and n_title in norm_text(raw):
        conf += 0.35
    else:
        ov = _overlap(_tokens(title), _tokens(raw))
        conf += 0.2 if ov >= 0.8 else (0.1 if ov >= 0.6 else 0.0)
    if conf == 0.0:
        return 0.0, ["the title does not match"]

    # then the artist
    if n_artist and n_artist in hay:
        conf += 0.3
    elif _overlap(_tokens(artist), _tokens(f"{raw} {found_artist} {channel}")) >= 0.5:
        conf += 0.15
        warnings.append("the artist only partly matches")
    else:
        warnings.append("the artist does not match")

    # signs it is the real video
    low_chan = norm_text(channel)
    if "topic" in low_chan.split():
        conf -= 0.2
        warnings.append("audio-only upload (a 'Topic' channel), not a music video")
    elif "official" in norm_text(raw) or low_chan.endswith("vevo") or (n_artist and n_artist.replace(" ", "") in low_chan.replace(" ", "")):
        conf += 0.15

    # versions that are not the song itself (unless that is what was asked for)
    asked = f"{artist} {title}"
    for kind, rx in _ALT.items():
        if rx.search(raw) and not rx.search(asked):
            conf -= 0.35
            warnings.append(f"looks like a {kind} version")
            break

    d = float(result.get("duration") or 0)
    if d and not MIN_SECONDS <= d <= MAX_SECONDS:
        conf -= 0.3
        warnings.append(f"unusual length ({int(d // 60)}:{int(d % 60):02d})")
    elif not d:
        warnings.append("length unknown")
    return max(0.0, min(1.0, round(conf, 3))), warnings


def rank(artist: str, title: str, results: list[dict[str, Any]]) -> list[tuple[float, list[str], dict[str, Any]]]:
    """Results that could be this song, best first; ones that clearly are not are left out."""
    scored = [(*score(artist, title, r), r) for r in results]
    scored = [x for x in scored if x[0] >= WEAK]
    scored.sort(key=lambda x: (x[0], int(x[2].get("views") or 0)), reverse=True)
    return scored
