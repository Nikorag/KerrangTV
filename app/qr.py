"""QR codes, generated locally (pure Python via segno): no external service is
ever involved, and a code is a few hundred bytes of PNG cached on disk."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

import segno

QUIET_MODULES = 4        # the spec's quiet zone; scanners need it, TVs crop edges, so keep it


def make(url: str):
    # error level M: tolerates the odd compression artefact of a re-encoded SD stream without a bigger grid
    return segno.make(url, error="m", micro=False, boost_error=False)


def modules(url: str) -> int:
    """Modules per side, excluding the quiet zone."""
    return make(url).symbol_size(border=0)[0]


def png_size(url: str, module_px: int) -> int:
    """Pixel size of the finished (square) PNG including the quiet zone."""
    return make(url).symbol_size(scale=module_px, border=QUIET_MODULES)[0]


def png(url: str, module_px: int = 3, dark: str = "#000000", light: str = "#FFFFFF") -> bytes:
    buf = io.BytesIO()
    make(url).save(buf, kind="png", scale=int(module_px), border=QUIET_MODULES, dark=dark, light=light)
    return buf.getvalue()


def svg(url: str, dark: str = "#000000", light: str = "#FFFFFF") -> str:
    buf = io.BytesIO()
    make(url).save(buf, kind="svg", scale=4, border=QUIET_MODULES, dark=dark, light=light, xmldecl=False,
                   svgns=True, nl=False)
    return buf.getvalue().decode()


class QRCache:
    """PNG files on disk keyed by (url, size); stale ones are swept on request."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)

    def path(self, url: str, module_px: int) -> Path:
        key = hashlib.sha256(f"{module_px}|{url}".encode()).hexdigest()[:20]
        p = self.dir / f"qr-{key}.png"
        if not p.exists():
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(png(url, module_px))
            tmp.replace(p)
        return p

    def sweep(self, keep: set[Path]) -> None:
        for f in self.dir.glob("qr-*.png"):
            if f not in keep:
                f.unlink(missing_ok=True)
