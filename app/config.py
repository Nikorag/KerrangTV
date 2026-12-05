"""Process-level configuration from environment variables.

Everything that can change at runtime lives in the database (see settings.py);
this module only holds deployment plumbing.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8080
    data_dir: Path = Path("./data")
    media_dir: Path | None = None
    public_url: str = ""          # e.g. http://192.168.1.10:8080 ; empty = derive from request
    admin_user: str = ""
    admin_password: str = ""
    log_level: str = "INFO"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    seed: bool = True
    builtin_ident: bool = True     # render and register the built-in station ident on first start
    cookies_file: str = ""
    ytdlp_opts: dict = field(default_factory=dict)
    background_tasks: bool = True  # scheduler tick + availability checker (tests turn off)

    @classmethod
    def from_env(cls) -> "Config":
        data = Path(os.environ.get("DATA_DIR", "./data"))
        opts = {}
        if os.environ.get("YTDLP_OPTS"):
            opts = json.loads(os.environ["YTDLP_OPTS"])
        return cls(
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            data_dir=data,
            media_dir=Path(os.environ["MEDIA_DIR"]) if os.environ.get("MEDIA_DIR") else None,
            public_url=os.environ.get("PUBLIC_URL", "").rstrip("/"),
            admin_user=os.environ.get("ADMIN_USER", ""),
            admin_password=os.environ.get("ADMIN_PASSWORD", ""),
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
            ffmpeg=os.environ.get("FFMPEG_PATH", "ffmpeg"),
            ffprobe=os.environ.get("FFPROBE_PATH", "ffprobe"),
            seed=_bool("SEED_LIBRARY", True),
            builtin_ident=_bool("BUILTIN_IDENT", True),
            cookies_file=os.environ.get("YTDLP_COOKIES", ""),
            ytdlp_opts=opts,
        )

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        if self.media_dir is None:
            self.media_dir = self.data_dir / "media"
        self.media_dir = Path(self.media_dir)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kerrang.db"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)

    def have_ffmpeg(self) -> bool:
        return shutil.which(self.ffmpeg) is not None
