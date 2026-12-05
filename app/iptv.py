"""M3U playlist and XMLTV guide generation."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from xml.sax.saxutils import escape, quoteattr


def _attr(v: object) -> str:
    """M3U attribute values are double-quoted with no escaping mechanism."""
    return str(v).replace('"', "'").replace("\n", " ").strip()


def _list(channels) -> list[dict]:
    """Accepts one channel dict or a list of them."""
    return [channels] if isinstance(channels, dict) else list(channels)


def stream_path(ch: dict) -> str:
    slug = ch.get("slug") or "kerrang"
    return "/stream.ts" if slug == "kerrang" else f"/stream/{slug}.ts"


def logo_url(ch: dict, base_url: str) -> str:
    slug = ch.get("slug") or "kerrang"
    return ch.get("logo_url") or base_url + ("/logo.png" if slug == "kerrang" else f"/logo/{slug}.png")


def m3u(channels, base_url: str) -> str:
    lines = [f'#EXTM3U url-tvg="{base_url}/epg.xml" x-tvg-url="{base_url}/epg.xml"']
    for channel in _list(channels):
        name = _attr(channel["name"])
        lines += [
            f'#EXTINF:-1 tvg-id="{_attr(channel["id"])}" tvg-name="{name}" tvg-chno="{int(channel.get("number") or 0)}" '
            f'tvg-logo="{_attr(logo_url(channel, base_url))}" group-title="{_attr(channel.get("group") or "Music")}",'
            f'{name.replace(",", " ")}',
            base_url + stream_path(channel),
        ]
    return "\n".join(lines) + "\n"


def xmltv_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def xmltv(channels, base_url: str, now: float | None = None) -> str:
    """Back-to-back fixed-length programmes aligned to the clock, per channel.

    Times are emitted in UTC with an explicit +0000 offset, which is unambiguous
    for any XMLTV consumer and immune to server timezone / DST changes."""
    now = time.time() if now is None else now
    channels = _list(channels)
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE tv SYSTEM "xmltv.dtd">',
        f'<tv generator-info-name="kerrang-tv-00s" source-info-name={quoteattr(str(channels[0]["name"]))}>',
    ]
    for channel in channels:               # the DTD wants every <channel> before the first <programme>
        lang = quoteattr(str(channel.get("language") or "en"))
        out += [
            f"  <channel id={quoteattr(str(channel['id']))}>",
            f"    <display-name lang={lang}>{escape(str(channel['name']))}</display-name>",
            f"    <icon src={quoteattr(logo_url(channel, base_url))}/>",
            "  </channel>",
        ]
    for channel in channels:
        block = max(5, int(channel.get("epg_block_minutes") or 60)) * 60
        hours = max(24, int(channel.get("epg_hours") or 48))
        start = int(now // block) * block - block          # include the previous block
        end = now + hours * 3600
        cid = quoteattr(str(channel["id"]))
        lang = quoteattr(str(channel.get("language") or "en"))
        title = escape(str(channel.get("epg_title") or "Non Stop Kerrang TV"))
        desc = escape(str(channel.get("epg_description") or ""))
        t = start
        while t < end:
            out.append(f'  <programme start="{xmltv_time(t)}" stop="{xmltv_time(t + block)}" channel={cid}>')
            out.append(f"    <title lang={lang}>{title}</title>")
            if desc:
                out.append(f"    <desc lang={lang}>{desc}</desc>")
            out.append(f"    <category lang={lang}>Music</category>")
            out.append("  </programme>")
            t += block
    out.append("</tv>")
    return "\n".join(out) + "\n"
