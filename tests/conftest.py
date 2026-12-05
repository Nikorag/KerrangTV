from __future__ import annotations

import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.db import DB  # noqa: E402
from app.library import Library  # noqa: E402
from app.scheduler import Scheduler  # noqa: E402
from app.settings import Settings  # noqa: E402
from app.youtube import YouTube  # noqa: E402

HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed")


def vid(n: int) -> str:
    """Deterministic, valid-looking 11 character video id."""
    return f"vid{n:08d}"


class FakeYouTube:
    """Stands in for yt-dlp. `videos` maps id -> info dict; `fail` maps id ->
    exception message; `script` is a list of callables consulted first."""

    def __init__(self) -> None:
        self.videos: dict[str, dict] = {}
        self.fail: dict[str, str] = {}
        self.fail_all: str | None = None
        self.calls: list[tuple[str, dict]] = []
        self.playlists: dict[str, list[dict]] = {}
        self.search_results: list[dict] = []

    def add(self, n: int, title: str = "", duration: float = 200, url: str | None = None, **kw) -> str:
        v = vid(n)
        self.videos[v] = {"id": v, "title": title or f"Band {n} - Song {n} (Official Video)", "duration": duration,
                          "channel": f"Band{n}VEVO", "upload_date": "20091026", "age_limit": 0,
                          "availability": "public", "url": url or f"https://example.invalid/{v}.m3u8?expire=4102444800",
                          "vcodec": "avc1", "acodec": "mp4a", "protocol": "m3u8_native", **kw}
        return v

    def __call__(self, url: str, opts: dict) -> dict:
        self.calls.append((url, opts))
        if self.fail_all:
            raise RuntimeError(self.fail_all)
        if url.startswith("ytsearch"):
            return {"entries": self.search_results}
        if "playlist?list=" in url:
            pl = url.split("list=")[1]
            if pl not in self.playlists:
                raise RuntimeError("ERROR: [youtube:tab] The playlist does not exist.")
            return {"title": f"Playlist {pl}", "entries": self.playlists[pl]}
        v = url.split("v=")[1]
        if v in self.fail:
            raise RuntimeError(self.fail[v])
        if v not in self.videos:
            raise RuntimeError(f"ERROR: [youtube] {v}: Video unavailable")
        return dict(self.videos[v])


@pytest.fixture
def fake():
    return FakeYouTube()


@pytest.fixture
def db(tmp_path):
    d = DB(tmp_path / "test.db")
    yield d
    d.close()


@pytest.fixture
def settings(db):
    return Settings(db)


@pytest.fixture
def yt(fake):
    return YouTube(extractor=fake)


@pytest.fixture
def lib(db, settings, yt, tmp_path):
    return Library(db, settings, yt, tmp_path / "media")


class Clock:
    def __init__(self, t: float = 1_750_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def sched(db, settings, clock):
    return Scheduler(db, settings, rng=random.Random(1234), clock=clock)


GENRES = ["nu-metal", "pop-punk", "emo", "alt-rock", "metal", "punk"]


def populate(db: DB, videos: int = 240, interstitials: int = 8, artists: int = 80, duration: float = 210) -> None:
    """A synthetic library: `videos` music videos across `artists` artists."""
    for n in range(videos):
        db.insert_item(source="youtube", video_id=vid(n), title=f"Song {n}", artist=f"Artist {n % artists}",
                       duration=duration + (n % 7) * 10, year=2000 + n % 10, genre=GENRES[n % len(GENRES)],
                       category="music_video", status="ok")
    cats = ["ident", "bumper", "promo", "interstitial"]
    for n in range(interstitials):
        db.insert_item(source="youtube", video_id=vid(900000 + n), title=f"Ident {n}", artist="Kerrang! TV",
                       duration=10 + n, category=cats[n % 4], status="ok")


def fill(sched: Scheduler, clock: Clock, hours: float) -> list[dict]:
    """Advance the clock through `hours` of schedule; return the whole timeline with item data."""
    end = clock.t + hours * 3600
    while clock.t < end:
        sched.ensure()
        clock.t += 600
    return [dict(r) for r in sched.db.q(
        "SELECT t.*, i.artist, i.category, i.genre, i.year FROM timeline t JOIN items i ON i.id=t.item_id ORDER BY t.start")]


@pytest.fixture(scope="session")
def clips(tmp_path_factory) -> dict[str, Path]:
    """Small real media files so the streaming path is exercised end to end."""
    if not HAVE_FFMPEG:
        pytest.skip("ffmpeg not installed")
    d = tmp_path_factory.mktemp("clips")
    out = {}
    specs = {"a": (4, "testsrc2", 440), "b": (4, "smptebars", 550), "c": (4, "testsrc", 660), "ident": (2, "rgbtestsrc", 880),
             "long": (40, "testsrc2", 330)}
    for name, (secs, src, hz) in specs.items():
        p = d / f"{name}.mp4"
        subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", f"{src}=s=320x180:r=25:d={secs}",
                        "-f", "lavfi", "-i", f"sine=f={hz}:d={secs}:r=48000", "-c:v", "libx264", "-preset", "ultrafast", "-g", "25",
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", "-shortest", str(p)], check=True)
        out[name] = p
    return out


def make_config(tmp_path: Path) -> Config:
    return Config(data_dir=tmp_path / "data", seed=False, background_tasks=False, builtin_ident=False)
