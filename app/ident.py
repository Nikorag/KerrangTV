"""Built-in station ident, rendered once with ffmpeg at first start.

Guarantees the rotation has at least one interstitial that can never be taken
down, and doubles as a local-file smoke test of the playback path."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger("ident")

REL_PATH = "idents/station-ident.mp4"
SECONDS = 5


def rel_path(channel: str = "kerrang", legacy: bool | None = None) -> str:
    legacy = channel == "kerrang" if legacy is None else legacy
    return REL_PATH if legacy else f"idents/station-ident-{channel}.mp4"


async def ensure_builtin_ident(ffmpeg: str, logo: Path, media_dir: Path, channel: str = "kerrang",
                               legacy: bool | None = None) -> Path | None:
    out = media_dir / rel_path(channel, legacy)
    if out.is_file() and out.stat().st_size > 1000:
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp.mp4")
    chord = ("0.45*exp(-0.8*t)*(sin(2*PI*82.41*t)+sin(2*PI*123.47*t)+sin(2*PI*164.81*t)+0.4*sin(2*PI*246.94*t))"
             "*(1+0.3*sin(2*PI*6*t))")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s=854x480:r=25:d={SECONDS}",
        "-loop", "1", "-framerate", "25", "-t", str(SECONDS), "-i", str(logo),
        "-f", "lavfi", "-i", f"aevalsrc='{chord}':d={SECONDS}:s=48000",
        "-filter_complex",
        "[1:v]scale=440:-2:flags=lanczos,format=rgba,fade=t=in:st=0.15:d=0.35:alpha=1,"
        f"fade=t=out:st={SECONDS - 0.8}:d=0.6:alpha=1[l];[0:v][l]overlay=(W-w)/2:(H-h)/2:shortest=1,format=yuv420p[v];"
        "[2:a]volume=3,asoftclip=type=hard,volume=0.5,aformat=channel_layouts=stereo[a]",
        "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-g", "25",
        "-c:a", "aac", "-b:a", "128k", "-t", str(SECONDS), "-movflags", "+faststart", str(tmp),
    ]
    try:
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(p.communicate(), 60)
    except (TimeoutError, OSError) as e:
        log.warning("could not render built-in ident: %s", e)
        return None
    if p.returncode != 0 or not tmp.is_file():
        log.warning("could not render built-in ident: %s", err.decode("utf-8", "replace")[-300:])
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(out)
    return out
