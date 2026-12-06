"""On-air graphics for the audience features: layout maths and ffmpeg filter fragments.

Pure functions (no I/O except the helpers that write small text files), so the geometry and the
filter syntax can be tested without a running stream. Text always travels in files read with
expansion off: nothing a viewer types is ever parsed as filter syntax.

Layout (all in output pixels):
  * the logo sits top-right (see streamer); the interaction QR badge sits in the opposite corner
  * the ticker strip sits along the bottom edge and stops short of the QR badge, so the code is
    never covered; the artist/title caption is lifted above the badge when they share a corner
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

ASSETS = Path(__file__).parent / "assets"
BUNDLED_FONT = ASSETS / "fonts" / "PressStart2P-Regular.ttf"
FALLBACK_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                  "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
                  "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf",
                  "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                  "/System/Library/Fonts/Supplemental/Arial Bold.ttf")
SLIDE = 0.6          # seconds the strip takes to slide in / out


def find_font(custom: str = "") -> tuple[str | None, bool]:
    """(path, is_pixel_font). The bundled Press Start 2P first, then a system font."""
    for f in ((custom,) if custom else ()) + (str(BUNDLED_FONT),):
        if f and Path(f).is_file():
            return f, True
    for f in FALLBACK_FONTS:
        if Path(f).is_file():
            return f, False
    return None, False


def esc(path: Any) -> str:
    """A path inside a single-quoted filter option."""
    return str(path).replace("\\", "\\\\").replace("'", "").replace(":", "\\:")


def colour(hex6: str, default: str = "FFFFFF") -> str:
    h = hex6.lstrip("#") if re.fullmatch(r"#[0-9A-Fa-f]{6}", str(hex6)) else default
    return "0x" + h.upper()


def glyph_width(pixel: bool, size: int) -> float:
    """Advance per character: exact for the monospaced pixel font, a safe average otherwise."""
    return float(size) if pixel else size * 0.75


def pixel_size(h: int, fraction: float, minimum: int = 8) -> int:
    """Font size for a fraction of the frame height, snapped to multiples of 8 (crisp pixels)."""
    return max(minimum, 8 * round(h * fraction / 8))


def wrap_words(text: str, max_chars: int) -> list[str]:
    lines: list[str] = []
    cur = ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > max_chars:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return lines[:3] or [""]


def corner_for(setting: str, logo_corner: str = "tr") -> str:
    """'auto' = the corner opposite the logo."""
    if setting in ("tl", "tr", "bl", "br"):
        return setting
    return {"tr": "bl", "tl": "br", "br": "tl", "bl": "tr"}[logo_corner]


# ------------------------------------------------------------------ QR badge
def badge_layout(w: int, h: int, corner: str, qr_px: int, label: str, mx: int, my: int,
                 pixel: bool) -> dict[str, Any]:
    """Where the QR image and its label go. The label sits on the side of the code that faces the
    middle of the screen, so the code itself is always the part nearest the edge. The label is
    wrapped to the width of the code (so 'TEXT THE STUDIO' becomes two short lines)."""
    fs = 8 if h < 540 else 8 * round(h / 540)
    pad = max(2, fs // 3)
    gw = glyph_width(pixel, fs)
    label_lines = wrap_words(label, max(4, int((qr_px - 2 * pad) / gw))) if label.strip() else []
    line_h = fs + 2 * pad
    label_w = int(max((len(t) for t in label_lines), default=0) * gw + 2 * pad)
    label_h = line_h * len(label_lines) if label_lines else 0
    block_w = max(qr_px, label_w)
    left = corner in ("tl", "bl")
    bottom = corner in ("bl", "br")
    x0 = mx if left else w - mx - block_w
    qx = x0 + (block_w - qr_px) // 2
    if bottom:
        qy = h - my - qr_px
        ly = qy - label_h
        y0 = ly
    else:
        qy = my
        ly = qy + qr_px
        y0 = qy
    return {"qx": qx, "qy": qy, "qw": qr_px, "label_y": ly, "label_h": label_h, "label_fs": fs, "pad": pad,
            "line_h": line_h, "cx": qx + qr_px // 2, "lines": label_lines,
            "box": (x0, y0, x0 + block_w, y0 + label_h + qr_px), "corner": corner}


def enable_expr(windows: list[tuple[float, float]]) -> str:
    """An ffmpeg `enable` expression that is true inside any of the (from, to) windows, in seconds."""
    return "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in windows)


def badge_filters(layout: dict[str, Any], font: str | None, label_files: list[Path],
                  window: list[tuple[float, float]] | None = None) -> str:
    """drawtext fragments for the label lines (the QR itself is an overlay)."""
    if not font or not label_files:
        return ""
    out = ""
    for i, f in enumerate(label_files):
        y = layout["label_y"] + i * layout["line_h"] + layout["pad"]
        out += (f",drawtext=fontfile='{esc(font)}':textfile='{esc(f)}':expansion=none:fontsize={layout['label_fs']}:"
                f"fontcolor=white:box=1:boxcolor=black@0.85:boxborderw={layout['pad']}:x={layout['cx']}-text_w/2:y={y}"
                + (f":enable='{enable_expr(window)}'" if window else ""))
    return out


# ------------------------------------------------------------------- ticker
def ticker_layout(w: int, h: int, badge_box: tuple[int, int, int, int] | None, corner: str | None, pixel: bool,
                  bottom_margin: int, safe: int | None = None) -> dict[str, Any]:
    safe = int(h * 0.05) if safe is None else safe
    fs = max(10, 8 * round(h * 0.033 / 8))
    pad = max(4, round(fs * 0.55))
    sh = fs + 2 * pad + 3                                 # 3 px accent rule on top
    sy = h - max(bottom_margin, safe) - sh
    x0, x1 = safe, w - safe
    gap = max(6, h // 60)
    if badge_box and corner in ("bl", "br"):
        if corner == "bl":
            x0 = max(x0, badge_box[2] + gap)
        else:
            x1 = min(x1, badge_box[0] - gap)
    return {"x": x0, "y": sy, "w": max(120, x1 - x0), "h": sh, "fs": fs, "pad": pad, "glyph": glyph_width(pixel, fs)}


def ticker_seconds(layout: dict[str, Any], chars: int, label_w: int, speed: float, cap: float) -> float:
    """One full pass of the text across the strip, plus a beat, but never beyond `cap`."""
    run = (layout["w"] - label_w) + chars * layout["glyph"] + 2 * layout["pad"]
    return min(float(cap), run / max(20.0, speed) + 2 * SLIDE + 0.5)


def ticker_source(layout: dict[str, Any], background: str, fps: int) -> str:
    """lavfi source for the strip's canvas."""
    return f"color=c={colour(background, '101010')}:s={layout['w']}x{layout['h']}:r={fps}"


def ticker_chain(layout: dict[str, Any], font: str, text_file: Path, label_file: Path, label_chars: int, speed: float,
                 a: float, b: float, accent: str, text_colour: str) -> str:
    """Filter for the strip canvas: accent rule, text scrolling right to left once, then the label block
    drawn over its left end so the text emerges from underneath it."""
    fs, pad = layout["fs"], layout["pad"]
    label_w = int(label_chars * layout["glyph"] + 2 * pad) if label_chars else 0
    acc = colour(accent, "FFE600")
    text_y = f"3+({layout['h'] - 3}-text_h)/2"
    run = f"w-mod((t-{a:.2f})*{speed:.1f}\\,w+text_w+{label_w}+40)"
    chain = (f"format=yuv420p,drawtext=fontfile='{esc(font)}':textfile='{esc(text_file)}':expansion=none:fontsize={fs}:"
             f"fontcolor={colour(text_colour)}:x='{run}':y='{text_y}':enable='between(t,{a:.2f},{b:.2f})'")
    chain += f",drawbox=x=0:y=3:w={label_w}:h={layout['h'] - 3}:color={acc}:t=fill"
    if label_chars:
        chain += (f",drawtext=fontfile='{esc(font)}':textfile='{esc(label_file)}':expansion=none:fontsize={fs}:"
                  f"fontcolor=black:x={pad}:y='{text_y}'")
    chain += f",drawbox=x=0:y=0:w=iw:h=3:color={acc}:t=fill"
    return chain


def ticker_overlay(layout: dict[str, Any], a: float, b: float, frame_h: int) -> str:
    """overlay=... options: slide up into place at `a`, back down before `b`."""
    d = layout["h"] + frame_h - layout["y"] - layout["h"] + 2        # distance to fully off screen
    y = (f"{layout['y']}+{d}*(1-clip((t-{a:.2f})/{SLIDE}\\,0\\,1))+{d}*clip((t-({b:.2f}-{SLIDE}))/{SLIDE}\\,0\\,1)")
    return f"overlay=x={layout['x']}:y='{y}':eval=frame:enable='between(t,{a:.2f},{b:.2f})':format=yuv420"


def ticker_text(messages: list[dict]) -> str:
    """The scrolling line: 'NICK: message', messages separated by a pixel-font friendly divider."""
    parts = [f"{m['nick'].upper()}: {m['body']}" for m in messages]
    return "   ***   ".join(parts)


def countdown_filter(font: str, total: float, x: int, y: int, size: int, offset: float = 0.0) -> str:
    """'m:ss' remaining of `total` seconds, ticking down with the stream clock."""
    left = f"max(0\\,{total:.1f}-t-{offset:.1f})"
    return (f",drawtext=fontfile='{esc(font)}':text='%{{eif\\:floor({left}/60)\\:d}}\\:%{{eif\\:mod({left}\\,60)\\:d\\:2}}':"
            f"fontsize={size}:fontcolor=white:x={x}:y={y}")


# -------------------------------------------------------------- vote card
CD_LABEL = "VOTING CLOSES IN"


def countdown_box(w: int, h: int, pixel: bool) -> tuple[int, int, int]:
    """(x, y, size) of the ticking digits; the static label sits just before them on the card."""
    mid, big, small = pixel_size(h, 0.034), pixel_size(h, 0.075), max(8, pixel_size(h, 0.024))
    mx = int(w * 0.055)
    y = int(h * 0.20) + 2 * big + 34 + small + 26
    return mx + int((len(CD_LABEL) + 1) * glyph_width(pixel, mid)), y, mid


def card_filter(w: int, h: int, font: str, pixel: bool, accent: str, files: dict[str, Path], qr_px: int,
                n_choices: int) -> str:
    """Filter graph (inputs: 0 = background colour, 1 = channel logo, 2 = poll QR) producing the single-frame
    vote card. Text comes from files in `files`: head1, head2, sub, c1..cN, scan."""
    acc = colour(accent, "FFE600")
    big = pixel_size(h, 0.075)
    mid = pixel_size(h, 0.034)
    small = max(8, pixel_size(h, 0.024))
    mx = int(w * 0.055)
    f = esc(font)

    def txt(name: str, size: int, x: str, y: str, col: str = "white") -> str:
        return (f"drawtext=fontfile='{f}':textfile='{esc(files[name])}':expansion=none:fontsize={size}:"
                f"fontcolor={col}:x={x}:y={y}")
    y = int(h * 0.20)
    parts = [f"[0:v]format=yuv420p,drawbox=x=0:y=0:w=iw:h={max(6, h // 40)}:color={acc}:t=fill,"
             f"drawbox=x=0:y=ih-{max(6, h // 40)}:w=iw:h={max(6, h // 40)}:color={acc}:t=fill",
             txt("head1", big, str(mx), str(y), acc), txt("head2", big, str(mx), str(y + big + 10), acc),
             txt("sub", small, str(mx), str(y + 2 * big + 34), "0xBBBBBB"),
             txt("cdlabel", mid, str(mx), str(countdown_box(w, h, pixel)[1]), acc)]
    cy = int(h * 0.58)
    for i in range(1, n_choices + 1):
        parts.append(txt(f"c{i}", mid, str(mx), str(cy + (i - 1) * (mid + 14))))
    base = ",".join(parts) + "[bg]"
    qx, qy = w - mx - qr_px, int(h * 0.50)
    logo_w = int(w * 0.20)
    return (f"{base};[1:v]scale={logo_w}:-2:flags=lanczos,format=yuva420p[lg];[bg][lg]overlay={w}-w-{mx}:{int(h * 0.05)}[b1];"
            f"[2:v]format=yuv420p[q];[b1][q]overlay={qx}:{qy}:format=yuv420,"
            f"{txt('scan', small, f'{qx}+({qr_px}-text_w)/2', str(qy - small - 10), 'white')}")
