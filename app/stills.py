"""Spot videos that are really a still image (an album cover with the song playing over it).

A handful of tiny frames are grabbed from across the video and compared. Moving video differs a lot from
frame to frame; a still image differs only by compression noise. Lyric videos change a few pixels' worth of
text, which is enough to tell them apart from a true still, so they are not flagged.
"""
from __future__ import annotations

import asyncio
from typing import Any

W, H = 64, 36
FRACTIONS = (0.12, 0.25, 0.38, 0.5, 0.62, 0.75, 0.88)    # the first and last tenth hold fades and title cards
MIN_FRAMES = 4
# a still: nearly no pixel changes by more than PIXEL_DELTA anywhere, and the average change is tiny
STILL_MOTION = 1.5
STILL_CHANGED = 0.004
PIXEL_DELTA = 16


def compare(frames: list[bytes]) -> tuple[float, float]:
    """(motion, changed): the largest mean absolute difference between any two frames (0-255), and the largest
    fraction of pixels that differ by more than PIXEL_DELTA."""
    motion = changed = 0.0
    n = W * H
    frames = [f for f in frames if len(f) == n]
    for i in range(len(frames)):
        for j in range(i + 1, len(frames)):
            a, b = frames[i], frames[j]
            diffs = [abs(x - y) for x, y in zip(a, b)]
            motion = max(motion, sum(diffs) / n)
            changed = max(changed, sum(1 for d in diffs if d > PIXEL_DELTA) / n)
    return motion, changed


def is_still(motion: float, changed: float) -> bool:
    return motion <= STILL_MOTION and changed <= STILL_CHANGED


async def grab(ffmpeg: str, url: str, at: float, headers: dict[str, str] | None = None) -> bytes:
    """One small greyscale frame at `at` seconds, or b'' if it could not be read."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error"]
    if url.startswith(("http://", "https://")):
        h = dict(headers or {})
        ua = h.pop("User-Agent", None) or h.pop("user-agent", None)
        if ua:
            cmd += ["-user_agent", ua]
        other = "".join(f"{k}: {v}\r\n" for k, v in h.items())
        if other:
            cmd += ["-headers", other]
        cmd += ["-rw_timeout", "15000000"]
    cmd += ["-ss", f"{at:.2f}", "-i", url, "-frames:v", "1", "-an", "-sn",
            "-vf", f"scale={W}:{H}:flags=area,format=gray", "-f", "rawvideo", "-"]
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 40)
        return out if len(out) == W * H else b""
    except (TimeoutError, OSError):
        try:
            p.kill()  # type: ignore[possibly-undefined]
        except Exception:  # noqa: BLE001
            pass
        return b""


async def analyse(ffmpeg: str, url: str, duration: float, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Sample the video and decide. verdict is 'still', 'moving' or 'unknown' (too few frames could be read)."""
    if duration < 20:
        return {"verdict": "unknown", "motion": None, "changed": None, "samples": 0}
    frames = [f for f in await asyncio.gather(*(grab(ffmpeg, url, duration * x, headers) for x in FRACTIONS)) if f]
    if len(frames) < MIN_FRAMES:
        return {"verdict": "unknown", "motion": None, "changed": None, "samples": len(frames)}
    motion, changed = compare(frames)
    return {"verdict": "still" if is_still(motion, changed) else "moving", "motion": round(motion, 3),
            "changed": round(changed, 5), "samples": len(frames)}
