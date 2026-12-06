import re
import time
from datetime import datetime, timedelta, UTC
from pathlib import Path

import pytest

from app import iptv
from app.settings import DEFAULTS

CH = DEFAULTS["channel"]
BASE = "http://tv.local:8080"
NOW = 1_751_634_000.0     # 2025-07-04 13:00:00 UTC


def parse_m3u(text):
    """Strict-ish extended M3U parser: returns [(attrs, name, url)]."""
    lines = text.strip().split("\n")
    assert lines[0].startswith("#EXTM3U")
    out, i = [], 1
    while i < len(lines):
        m = re.match(r'^#EXTINF:(-?\d+)((?: [\w-]+="[^"]*")*),(.*)$', lines[i])
        assert m, f"bad EXTINF line: {lines[i]}"
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group(2)))
        assert re.match(r"^https?://\S+$", lines[i + 1])
        out.append((attrs, m.group(3), lines[i + 1], m.group(1)))
        i += 2
    return out


def test_m3u_single_channel_with_metadata():
    text = iptv.m3u(CH, BASE)
    header = text.split("\n")[0]
    assert f'url-tvg="{BASE}/epg.xml"' in header and f'x-tvg-url="{BASE}/epg.xml"' in header
    chans = parse_m3u(text)
    assert len(chans) == 1
    attrs, name, url, length = chans[0]
    assert name == "Kerrang! TV 00s" and url == f"{BASE}/stream.ts" and length == "-1"
    assert attrs == {"tvg-id": "kerrang00s.tv", "tvg-name": "Kerrang! TV 00s", "tvg-chno": "400",
                     "tvg-logo": f"{BASE}/logo.png", "group-title": "Music"}
    assert text.endswith("\n")


def test_m3u_configurable_and_escaped():
    ch = {**CH, "name": 'My "Rock", TV', "logo_url": "https://cdn.example/logo.png", "group": "Rock", "number": 7, "id": "x.y"}
    attrs, name, _, _ = parse_m3u(iptv.m3u(ch, BASE))[0]
    assert attrs["tvg-logo"] == "https://cdn.example/logo.png" and attrs["group-title"] == "Rock" and attrs["tvg-chno"] == "7"
    assert attrs["tvg-name"] == "My 'Rock', TV" and "," not in name and '"' not in name


def xml_root(text):
    from lxml import etree
    doc = etree.fromstring(text.encode())
    dtd = etree.DTD(str(Path(__file__).parent / "xmltv_subset.dtd"))
    assert dtd.validate(doc), dtd.error_log.filter_from_errors()
    return doc


def ts(s):
    assert re.match(r"^\d{14} [+-]\d{4}$", s), s
    return datetime.strptime(s, "%Y%m%d%H%M%S %z")


def test_xmltv_validates_and_matches_m3u():
    text = iptv.xmltv(CH, BASE, NOW)
    assert text.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    root = xml_root(text)
    chans = root.findall("channel")
    assert len(chans) == 1 and chans[0].get("id") == parse_m3u(iptv.m3u(CH, BASE))[0][0]["tvg-id"]
    assert chans[0].find("display-name").text == "Kerrang! TV 00s"
    assert chans[0].find("icon").get("src") == f"{BASE}/logo.png"
    progs = root.findall("programme")
    assert all(p.get("channel") == "kerrang00s.tv" for p in progs)
    assert {p.find("title").text for p in progs} == {"Non Stop Kerrang TV"}


def test_xmltv_programmes_are_contiguous_and_cover_48h():
    progs = xml_root(iptv.xmltv(CH, BASE, NOW)).findall("programme")
    spans = [(ts(p.get("start")), ts(p.get("stop"))) for p in progs]
    now = datetime.fromtimestamp(NOW, UTC)
    assert spans[0][0] <= now - timedelta(minutes=59)          # something is "on now" (and the block before)
    assert spans[-1][1] >= now + timedelta(hours=48)
    assert all(a[1] == b[0] for a, b in zip(spans, spans[1:]))
    assert all(e - s == timedelta(hours=1) for s, e in spans)
    assert all(s.minute == 0 and s.second == 0 and s.utcoffset() == timedelta(0) for s, _ in spans)
    assert any(s <= now < e for s, e in spans)


def test_xmltv_advances_with_time_and_stays_aligned():
    a = xml_root(iptv.xmltv(CH, BASE, NOW)).findall("programme")
    b = xml_root(iptv.xmltv(CH, BASE, NOW + 3 * 3600 + 1234)).findall("programme")
    assert ts(b[0].get("start")) - ts(a[0].get("start")) == timedelta(hours=3)
    assert {p.get("start") for p in a} & {p.get("start") for p in b}      # overlapping entries are identical
    assert abs(len(a) - len(b)) <= 1


def test_xmltv_utc_is_immune_to_dst_and_server_timezone(monkeypatch):
    # Across the UK clocks-forward night (30 March 2025) every block is still exactly one hour.
    night = datetime(2025, 3, 29, 22, 30, tzinfo=UTC).timestamp()
    expected = iptv.xmltv(CH, BASE, night)
    for tz in ("Europe/London", "America/Los_Angeles", "Asia/Kolkata"):
        monkeypatch.setenv("TZ", tz)
        time.tzset()
        assert iptv.xmltv(CH, BASE, night) == expected
    monkeypatch.delenv("TZ")
    time.tzset()
    spans = [(ts(p.get("start")), ts(p.get("stop"))) for p in xml_root(expected).findall("programme")]
    assert all(e - s == timedelta(hours=1) for s, e in spans)


@pytest.mark.parametrize("block,hours", [(30, 24), (120, 72), (45, 48)])
def test_xmltv_configurable_blocks(block, hours):
    ch = {**CH, "epg_block_minutes": block, "epg_hours": hours, "epg_title": "Rock & <Roll>", "name": 'A&B "TV"'}
    root = xml_root(iptv.xmltv(ch, BASE, NOW))
    progs = root.findall("programme")
    assert progs[0].find("title").text == "Rock & <Roll>" and root.find("channel/display-name").text == 'A&B "TV"'
    assert ts(progs[-1].get("stop")) >= datetime.fromtimestamp(NOW, UTC) + timedelta(hours=hours)
    assert all(ts(p.get("stop")) - ts(p.get("start")) == timedelta(minutes=block) for p in progs)


def test_radio_playlist_points_each_channel_at_its_audio_feed():
    scuzz = {**CH, "slug": "scuzz", "legacy": False, "name": "Scuzz", "id": "scuzz.tv", "number": 401}
    text = iptv.radio_m3u([CH, scuzz], BASE, "k&1")
    urls = [x for x in text.split("\n") if x.startswith("http")]
    assert urls == [f"{BASE}/radio.aac?apikey=k%261", f"{BASE}/radio/scuzz.aac?apikey=k%261"]
    assert text.startswith("#EXTM3U\n") and text.count('group-title="Radio"') == 2 and "stream" not in text
    assert iptv.radio_path(CH) == "/radio.aac" and iptv.radio_path(scuzz) == "/radio/scuzz.aac"
