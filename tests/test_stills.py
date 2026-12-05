"""Finding (and deleting) videos that are only a still image."""
import shutil
import subprocess

import pytest

from app import stills

from .conftest import ADMIN_PASSWORD, ADMIN_USER  # noqa: F401
from .test_library import wait

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
N = stills.W * stills.H


def frame(value=100, patch=0, patch_value=255):
    b = bytearray([value] * N)
    for i in range(patch):
        b[i] = patch_value
    return bytes(b)


def test_identical_frames_and_compression_noise_are_a_still():
    noisy = bytearray(frame(100))
    for i in range(0, N, 7):
        noisy[i] = 103
    m, c = stills.compare([frame(100), bytes(noisy), frame(101)])
    assert stills.is_still(m, c)


def test_moving_video_is_not_a_still():
    m, c = stills.compare([frame(30), frame(120), frame(200), frame(60)])
    assert not stills.is_still(m, c)


def test_a_small_changing_patch_such_as_lyrics_is_not_a_still():
    m, c = stills.compare([frame(20, patch=0), frame(20, patch=20, patch_value=120), frame(20, patch=12, patch_value=120), frame(20)])
    assert m < stills.STILL_MOTION          # barely any average change...
    assert not stills.is_still(m, c)        # ...but enough pixels moved to be real content


@pytest.fixture
def clips(tmp_path):
    out = {}
    for name, src in (("still", "color=c=0x884422:s=160x90:r=5"), ("moving", "testsrc2=s=160x90:r=5")):
        f = tmp_path / f"{name}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-f", "lavfi", "-i", "sine=f=440", "-t", "30",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-shortest", str(f)], check=True)
        out[name] = f
    return out


def add(lib, path, title, category="music_video"):
    item, _ = lib.add_record({"source": "local", "location": str(path), "title": title, "artist": "Band", "duration": 30,
                              "category": category, "status": "ok"}), None
    return item[0]


@needs_ffmpeg
async def test_scan_flags_the_still_and_leaves_moving_video_alone(lib, clips, db):
    a, b = add(lib, clips["still"], "Album Cover"), add(lib, clips["moving"], "Real Video")
    shutil.copy(clips["still"], clips["still"].with_name("ident.mp4"))
    idt = add(lib, clips["still"].with_name("ident.mp4"), "Still Ident", category="ident")
    job = await wait(lib.start_still_scan(), 60)
    assert job["found"] == 1 and job["done"] == 2 and not job["errors"]
    flagged = lib.stills()
    assert [i["id"] for i in flagged["items"]] == [a]
    assert flagged["unscanned"] == 0 and flagged["scanned"] == {"still": 1, "moving": 1}
    assert db.one("SELECT 1 FROM stills WHERE item_id=?", (idt,)) is None      # idents may be stills on purpose
    await wait(lib.start_still_scan(), 60)                                      # nothing new to scan
    # keeping hides it from the list, and a rescan does not bring it back
    lib.keep_stills([a])
    assert lib.stills()["items"] == []
    await wait(lib.start_still_scan(scope="all"), 60)
    assert lib.stills()["items"] == []
    del b


@needs_ffmpeg
async def test_deleting_an_item_forgets_its_scan(lib, clips, db):
    a = add(lib, clips["still"], "Album Cover")
    await wait(lib.start_still_scan(), 60)
    db.delete_item(a)
    assert db.one("SELECT 1 FROM stills WHERE item_id=?", (a,)) is None and lib.stills()["items"] == []


async def test_short_or_unreadable_videos_are_unknown_not_flagged(lib, tmp_path, db):
    item = add(lib, tmp_path / "missing.mp4", "Gone")
    await wait(lib.start_still_scan(), 20)
    assert lib.stills()["items"] == []
    assert lib.stills()["scanned"].get("still") is None
    assert (await stills.analyse("ffmpeg", "x", 5.0))["verdict"] == "unknown"
    del item
