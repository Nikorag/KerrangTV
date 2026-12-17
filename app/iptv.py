"""M3U playlist and XMLTV guide generation."""
from __future__ import annotations

import json
import time
from urllib.parse import quote
from datetime import datetime, UTC
from xml.sax.saxutils import escape, quoteattr


def _attr(v: object) -> str:
    """M3U attribute values are double-quoted with no escaping mechanism."""
    return str(v).replace('"', "'").replace("\n", " ").strip()


def _list(channels) -> list[dict]:
    """Accepts one channel dict or a list of them."""
    return [channels] if isinstance(channels, dict) else list(channels)


def stream_path(ch: dict) -> str:
    slug = ch.get("slug") or "kerrang"
    legacy = ch.get("legacy", slug == "kerrang")        # the original channel keeps /stream.ts and /logo.png
    return "/stream.ts" if legacy else f"/stream/{slug}.ts"


def radio_path(ch: dict) -> str:
    slug = ch.get("slug") or "kerrang"
    legacy = ch.get("legacy", slug == "kerrang")
    return "/radio.aac" if legacy else f"/radio/{slug}.aac"


def logo_url(ch: dict, base_url: str) -> str:
    slug = ch.get("slug") or "kerrang"
    legacy = ch.get("legacy", slug == "kerrang")
    return ch.get("logo_url") or base_url + ("/logo.png" if legacy else f"/logo/{slug}.png")


def keyed(url: str, apikey: str) -> str:
    """`url` with ?apikey= appended (when there is a key)."""
    return f"{url}{'&' if '?' in url else '?'}apikey={quote(apikey, safe='')}" if apikey else url


def m3u(channels, base_url: str, apikey: str = "") -> str:
    epg = keyed(f"{base_url}/epg.xml", apikey)
    lines = [f'#EXTM3U url-tvg="{_attr(epg)}" x-tvg-url="{_attr(epg)}"']
    for channel in _list(channels):
        name = _attr(channel["name"])
        lines += [
            f'#EXTINF:-1 tvg-id="{_attr(channel["id"])}" tvg-name="{name}" tvg-chno="{int(channel.get("number") or 0)}" '
            f'tvg-logo="{_attr(logo_url(channel, base_url))}" group-title="{_attr(channel.get("group") or "Music")}",'
            f'{name.replace(",", " ")}',
            keyed(base_url + stream_path(channel), apikey),
        ]
    return "\n".join(lines) + "\n"


def radio_m3u(channels, base_url: str, apikey: str = "") -> str:
    """The same channels as the TV playlist, pointing at their audio-only feeds."""
    lines = ["#EXTM3U"]
    for channel in _list(channels):
        name = _attr(channel["name"])
        lines += [f'#EXTINF:-1 tvg-id="{_attr(channel["id"])}" tvg-logo="{_attr(logo_url(channel, base_url))}" '
                  f'group-title="Radio",{name.replace(",", " ")}',
                  keyed(base_url + radio_path(channel), apikey)]
    return "\n".join(lines) + "\n"


def xmltv_time(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y%m%d%H%M%S +0000")


def programme_entry(row: dict) -> dict:
    """A planned Jellyfin programme (a `Scheduler.guide` row) as guide fields: an episode is the series with the
    episode's name as its sub-title and an S01E02 number; a film is just its title."""
    name = str(row.get("title") or "").strip() or "Programme"
    series = str(row.get("series") or "").strip()
    is_ep = row.get("kind") == "Episode" and bool(series)
    try:
        genres = [str(g) for g in json.loads(row.get("genres") or "[]")]
    except ValueError:
        genres = []
    season, episode = row.get("season"), row.get("episode")
    num = ""
    if is_ep and isinstance(episode, int):
        num = f"S{season:02d}E{episode:02d}" if isinstance(season, int) else f"E{episode:02d}"
    return {"start": row["start"], "stop": row["start"] + row["duration"], "title": series if is_ep else name,
            "sub_title": name if is_ep else "", "desc": str(row.get("overview") or ""), "categories": genres[:3] or
            ["Series" if is_ep else "Movie"], "episode": num, "season": season if isinstance(season, int) else None,
            "episode_no": episode if isinstance(episode, int) else None, "year": row.get("year")}


def xmltv(channels, base_url: str, now: float | None = None, programmes: dict[str, list[dict]] | None = None) -> str:
    """Back-to-back fixed-length programmes aligned to the clock, per channel. A channel in `programmes` (channel id ->
    `programme_entry` dicts) has its real programmes listed instead: what is actually planned, title by title.

    Times are emitted in UTC with an explicit +0000 offset, which is unambiguous
    for any XMLTV consumer and immune to server timezone / DST changes."""
    now = time.time() if now is None else now
    programmes = programmes or {}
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
        if str(channel["id"]) in programmes:
            lang = quoteattr(str(channel.get("language") or "en"))
            cid = quoteattr(str(channel["id"]))
            for p in programmes[str(channel["id"])]:
                out.append(f'  <programme start="{xmltv_time(p["start"])}" stop="{xmltv_time(p["stop"])}" channel={cid}>')
                out.append(f"    <title lang={lang}>{escape(p['title'])}</title>")
                if p["sub_title"]:
                    out.append(f"    <sub-title lang={lang}>{escape(p['sub_title'])}</sub-title>")
                if p["desc"]:
                    out.append(f"    <desc lang={lang}>{escape(p['desc'])}</desc>")
                for cat in p["categories"]:
                    out.append(f"    <category lang={lang}>{escape(cat)}</category>")
                if p.get("year"):
                    out.append(f"    <date>{int(p['year'])}</date>")
                if p["episode"]:
                    out.append(f'    <episode-num system="onscreen">{p["episode"]}</episode-num>')
                    if p["episode_no"]:
                        out.append(f'    <episode-num system="xmltv_ns">{max(0, (p["season"] or 1) - 1)}.{p["episode_no"] - 1}.</episode-num>')
                out.append("  </programme>")
            continue
        block = max(5, int(channel.get("epg_block_minutes") or 60)) * 60
        hours = max(24, int(channel.get("epg_hours") or 48))
        start = int(now // block) * block - block          # include the previous block
        end = now + hours * 3600
        cid = quoteattr(str(channel["id"]))
        lang = quoteattr(str(channel.get("language") or "en"))
        title = escape(str(channel.get("epg_title") or f"Non Stop {channel.get('name') or 'TV'}"))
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
