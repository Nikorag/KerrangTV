import time

import pytest

from app.youtube import (YouTube, YouTubeError, classify_error, clean_title, format_selector, parse_playlist_id,
                         parse_video_id, split_artist_title)

from .conftest import vid


@pytest.mark.parametrize("url,expected", [
    ("https://www.youtube.com/watch?v=eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("https://youtube.com/watch?v=eVTXPUF4Oz4&list=PLabc&index=2", "eVTXPUF4Oz4"),
    ("http://m.youtube.com/watch?feature=share&v=eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("https://youtu.be/eVTXPUF4Oz4?t=10", "eVTXPUF4Oz4"),
    ("https://www.youtube.com/embed/eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("https://www.youtube.com/shorts/eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("https://music.youtube.com/watch?v=eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("youtube.com/watch?v=eVTXPUF4Oz4", "eVTXPUF4Oz4"),
    ("  eVTXPUF4Oz4  ", "eVTXPUF4Oz4"),
    ("dQw4w9WgXc_", "dQw4w9WgXc_"),
])
def test_parse_video_id_valid(url, expected):
    assert parse_video_id(url) == expected


@pytest.mark.parametrize("url", [
    "", "not a url", "https://vimeo.com/123456", "https://www.youtube.com/watch?v=short",
    "https://www.youtube.com/watch", "https://evil.example/watch?v=eVTXPUF4Oz4", "https://www.youtube.com/playlist?list=PL123",
    "https://youtu.be/", "javascript:alert(1)", "eVTXPUF4Oz4extra", "https://www.youtube.com/watch?v=eVTXPUF4O<4",
])
def test_parse_video_id_invalid(url):
    assert parse_video_id(url) is None


def test_parse_playlist_id():
    assert parse_playlist_id("https://www.youtube.com/playlist?list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG") == "PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG"
    assert parse_playlist_id("https://www.youtube.com/watch?v=eVTXPUF4Oz4&list=PLx0sYbCqOb8TBPRdmBHs5") == "PLx0sYbCqOb8TBPRdmBHs5"
    assert parse_playlist_id("PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG") == "PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG"
    assert parse_playlist_id("https://www.youtube.com/watch?v=eVTXPUF4Oz4") is None
    assert parse_playlist_id("https://example.com/playlist?list=PLx0sYbCqOb8TBPRdmBHs5") is None


@pytest.mark.parametrize("raw,channel,artist,title", [
    ("Linkin Park - In The End [Official HD Music Video]", "Linkin Park", "Linkin Park", "In The End"),
    ("Sum 41 - Fat Lip (Official Music Video)", "Sum41VEVO", "Sum 41", "Fat Lip"),
    ("blink-182 - All The Small Things (Official Music Video)", "blink182VEVO", "blink-182", "All The Small Things"),
    ("Funeral For A Friend – Juneau (Video)", "x", "Funeral For A Friend", "Juneau"),
    ("Papa Roach - Last Resort (Squeaky Clean Version) (Official Music Video)", "x", "Papa Roach", "Last Resort"),
    ("Feeder - Buck Rogers - Official Video", "x", "Feeder", "Buck Rogers"),
    ("Chop Suey! (Official HD Video)", "System Of A Down", "System Of A Down", "Chop Suey!"),
    ("Kerrang ident 2005", "SomeUploaderVEVO", "SomeUploader", "Kerrang ident 2005"),
])
def test_split_artist_title(raw, channel, artist, title):
    assert split_artist_title(raw, channel) == (artist, title)


def test_clean_title_keeps_meaningful_brackets():
    assert clean_title("Rooftops (A Liberation Broadcast)") == "Rooftops (A Liberation Broadcast)"
    assert clean_title("I'm Not Okay (I Promise) [Official Music Video]") == "I'm Not Okay (I Promise)"


@pytest.mark.parametrize("msg,status", [
    ("ERROR: [youtube] abc: Private video. Sign in if you've been granted access to this video", "private"),
    ("ERROR: [youtube] abc: Video unavailable. This video has been removed by the uploader", "deleted"),
    ("ERROR: [youtube] abc: This video is no longer available because the YouTube account associated with this video has been terminated.", "deleted"),
    ("ERROR: [youtube] abc: Sign in to confirm your age. This video may be inappropriate for some users.", "age_restricted"),
    ("ERROR: [youtube] abc: Video unavailable. The uploader has not made this video available in your country", "geo_blocked"),
    ("ERROR: [youtube] abc: Video unavailable", "unavailable"),
    ("ERROR: [youtube] abc: Video unavailable. This video contains content from UMG, who has blocked it on copyright grounds", "unavailable"),
    ("ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies-from-browser", "rate_limited"),
    ("ERROR: unable to download video data: HTTP Error 429: Too Many Requests", "rate_limited"),
    ("ERROR: Unable to download webpage: <urlopen error [Errno -3] Temporary failure in name resolution>", "network"),
    ("ERROR: [youtube] abc: Read timed out.", "network"),
    ("something completely different", "error"),
])
def test_classify_error(msg, status):
    assert classify_error(msg)[0] == status


def test_format_selector_prefers_hls_h264():
    sel = format_selector(480)
    assert sel.startswith("bv*[height<=480][vcodec^=avc1][protocol^=m3u8]+ba[protocol^=m3u8]")
    assert sel.endswith("/b")


def test_metadata_extraction_from_title():
    info = {"id": vid(1), "title": "My Chemical Romance - Helena [Official Music Video]", "channel": "My Chemical Romance",
            "duration": 215, "upload_date": "20090303"}
    m = YouTube.meta_from_info(info)
    assert (m["artist"], m["title"], m["duration"], m["upload_year"], m["status"]) == ("My Chemical Romance", "Helena", 215.0, 2009, "ok")
    assert m["thumbnail"].endswith(f"/vi/{vid(1)}/mqdefault.jpg")


def test_metadata_prefers_music_tags_and_release_year():
    info = {"id": vid(2), "title": "some upload title", "artist": "Muse, Someone", "track": "Hysteria", "release_year": 2003,
            "duration": 228, "upload_date": "20100101"}
    m = YouTube.meta_from_info(info)
    assert (m["artist"], m["title"], m["year"]) == ("Muse", "Hysteria", 2003)


def test_metadata_flags_age_restricted_and_live():
    assert YouTube.meta_from_info({"id": vid(3), "title": "a - b", "age_limit": 18})["status"] == "age_restricted"
    assert YouTube.meta_from_info({"id": vid(3), "title": "a - b", "is_live": True})["status"] == "unavailable"
    assert YouTube.meta_from_info({"id": vid(3), "title": "a - b", "availability": "private"})["status"] == "private"


async def test_resolve_is_cached_and_refreshable(fake, yt):
    v = fake.add(1)
    r1 = await yt.resolve(v)
    r2 = await yt.resolve(v)
    assert r1 is r2 and len(fake.calls) == 1          # cache hit: no second YouTube call
    r3 = await yt.resolve(v, force=True)               # after a playback failure
    assert r3 is not r1 and len(fake.calls) == 2
    assert r3.inputs[0].url.startswith("https://example.invalid/")


async def test_resolve_refreshes_urls_close_to_expiry(fake, yt):
    soon = int(time.time()) + 300                      # expires in 5 minutes: too close to use
    v = fake.add(2, url=f"https://example.invalid/x.m3u8?expire={soon}")
    await yt.resolve(v)
    await yt.resolve(v)
    assert len(fake.calls) == 2
    fresh = fake.add(3, url=f"https://example.invalid/manifest/expire/{int(time.time()) + 20000}/index.m3u8")
    r = await yt.resolve(fresh)
    await yt.resolve(fresh)
    assert len(fake.calls) == 3 and r.expires > time.time() + 19000


async def test_resolve_split_video_audio_inputs(fake, yt):
    v = fake.add(4)
    fake.videos[v]["requested_formats"] = [
        {"url": "https://v.invalid/video.m3u8", "vcodec": "avc1.4D401E", "acodec": "none", "protocol": "m3u8_native",
         "http_headers": {"User-Agent": "UA"}},
        {"url": "https://v.invalid/audio.m3u8", "vcodec": "none", "acodec": None, "protocol": "m3u8_native"}]
    r = await yt.resolve(v)
    assert [(i.has_video, i.has_audio) for i in r.inputs] == [(True, False), (False, True)]
    assert r.inputs[0].headers == {"User-Agent": "UA"}


async def test_errors_are_classified_and_rate_limit_sets_backoff(fake, yt):
    fake.fail[vid(5)] = "ERROR: [youtube] x: Private video. Sign in if you've been granted access"
    with pytest.raises(YouTubeError) as e:
        await yt.resolve(vid(5))
    assert e.value.status == "private" and not e.value.transient
    fake.fail[vid(6)] = "ERROR: [youtube] x: Sign in to confirm you’re not a bot"
    with pytest.raises(YouTubeError) as e:
        await yt.resolve(vid(6))
    assert e.value.status == "rate_limited" and e.value.transient
    assert yt.rate_limited_until > time.time()


async def test_search_and_playlist(fake, yt):
    fake.search_results = [{"id": vid(7), "title": "Korn - Freak On a Leash (Official HD Video)", "channel": "KornVEVO", "duration": 257},
                           {"id": "bad", "title": "broken"}, None]
    res = await yt.search("korn freak on a leash")
    assert len(res) == 1 and res[0]["artist"] == "Korn" and res[0]["title"] == "Freak On a Leash"
    fake.playlists["PLtestplaylist00001"] = [{"id": vid(8), "title": "A - B", "duration": 100}]
    pl = await yt.playlist("https://www.youtube.com/playlist?list=PLtestplaylist00001")
    assert pl["entries"][0]["video_id"] == vid(8)
    with pytest.raises(YouTubeError):
        await yt.playlist("https://www.youtube.com/watch?v=" + vid(8))
