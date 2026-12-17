"""Runtime settings, persisted in SQLite and editable from the UI."""
from __future__ import annotations

import copy
import json
from typing import Any

DEFAULTS: dict[str, Any] = {
    "channel": {
        "name": "Kerrang! TV 00s",
        "id": "kerrang00s.tv",
        "number": 400,
        "group": "Music",
        "logo_url": "",                 # empty = the channel's own logo served by this app
        "logo_scale": 1.3,              # this channel's logo size relative to stream.logo_width_pct
        "epg_title": "Non Stop Kerrang TV",
        "epg_description": "Back-to-back rock, metal, punk and emo videos from the 2000s.",
        "epg_block_minutes": 60,
        "epg_hours": 48,
        "language": "en",
        # This channel's own look: any of BRANDING_KEYS, overriding the shared stream setting of the same name
        # (logo placement and opacity, caption timing, margins, font, colours). Empty = the shared look.
        "branding": {},
    },
    "stream": {
        "mode": "overlay",              # overlay = SD encode + logo ; copy = remux only, no logo
        "width": 854,
        "height": 480,
        "fps": 25,
        "video_bitrate_k": 1400,
        "audio_bitrate_k": 128,
        "preset": "superfast",          # x264 preset: the main CPU/quality dial
        "encoder": "libx264",           # libx264 | h264_vaapi | h264_qsv | h264_nvenc (optional GPU assist)
        "vaapi_device": "/dev/dri/renderD128",
        "source_max_height": 480,
        "logo_enabled": True,
        "logo_width_pct": 13.0,         # logo width as % of frame width
        "logo_margin_x": 28,            # px from right edge
        "logo_margin_y": 22,            # px from top edge
        "logo_opacity": 0.85,
        "caption_enabled": True,        # artist / title strap at the start of each music video
        "caption_start": 5,             # seconds into the video
        "caption_seconds": 8,           # how long it stays up
        "caption_end_enabled": False,   # the same strap again near the end of each music video (independent of the start one)
        "caption_end_before": 20,       # it appears this many seconds before the end of the video
        "caption_end_seconds": 8,       # how long it stays up
        "caption_margin_x": 36,         # px from left edge
        "caption_margin_y": 44,         # px from bottom edge
        "caption_font": "",             # path to a .ttf/.otf; empty = bundled DejaVu Sans Bold
        "caption_color": "#FFFFFF",     # artist line text, and the title line's background
        "caption_box_color": "#000000", # artist line background, and the title line's text
        "idle_timeout": 20,             # seconds to keep encoding after the last viewer leaves
        "max_clients": 20,
        "stall_timeout": 25,            # seconds without output before ffmpeg is restarted
    },
    "schedule": {
        "timezone": "Europe/London",
        "repeat_minutes": 240,          # a video is not repeated within this window
        "artist_gap": 6,                # same artist not within the previous N items
        "interstitial_every": 3,        # one interstitial after every N music videos (0 = off)
        "interstitial_max_consecutive": 1,
        "interstitial_repeat_minutes": 20,
        "genre_weights": {},            # genre -> multiplier (missing = 1.0)
        "artist_weights": {},           # artist -> multiplier (missing = 1.0), case-insensitive
        "year_weights": [
            {"from": 0, "to": 1999, "weight": 0.5},
            {"from": 2000, "to": 2009, "weight": 1.0},
            {"from": 2010, "to": 9999, "weight": 0.3},
        ],
        "lookahead_items": 20,
        "lookahead_hours": 0,           # > 0: plan this many hours ahead instead of N items (Jellyfin channels: the guide)
        # --- added with programming styles; all empty = no effect, so existing schedules behave as before
        "decade_weights": {},           # "1990s" -> multiplier (missing = 1.0)
        "track_weights": {},            # YouTube video id -> multiplier (missing = 1.0)
        "dayparts": [],                 # soft, time-of-day weighting (weekends, late night ...): see the scheduler
        "exclude_genres": [],           # never air these genres / artists / videos on a channel with this style
        "exclude_artists": [],
        "exclude_tracks": [],           # YouTube video ids
        "blocks": [
            {"name": "Nu-Metal Hour", "enabled": False, "days": [4], "start": "21:00", "end": "22:00",
             "genres": ["nu-metal"], "artists": [], "year_from": 0, "year_to": 0},
            {"name": "Pop-Punk Breakfast", "enabled": False, "days": [5, 6], "start": "08:00", "end": "10:00",
             "genres": ["pop-punk", "emo"], "artists": [], "year_from": 0, "year_to": 0},
            {"name": "Headbangers After Dark", "enabled": False, "days": [0, 1, 2, 3, 4, 5, 6], "start": "23:00",
             "end": "01:00", "genres": ["metal", "metalcore", "industrial"], "artists": [], "year_from": 0, "year_to": 0},
        ],
    },
    # Per channel: everything the audience can do on this channel.
    "interaction": {
        "enabled": True,                # master switch: off = no QR, ticker, polls, messages or requests on this channel
        # --- interaction QR code, permanently on screen opposite the logo
        "qr_enabled": True,
        "qr_mode": "caption",           # caption = only while the artist/title caption is on screen | always
        "qr_corner": "auto",            # auto = the corner opposite the logo | tl | tr | bl | br
        "qr_module_px": 3,              # on-screen pixels per QR module (scans from a sofa at 480p)
        "qr_margin_x": 24,
        "qr_margin_y": 22,
        "qr_label": "TEXT THE STUDIO",
        # --- text-in messages
        "messages_enabled": True,
        "message_max_chars": 160,
        "nick_max_chars": 16,
        "auto_approve": False,          # False = every message waits in the moderation queue
        "profanity_filter": True,
        "profanity_action": "hold",     # hold = needs a human even with auto-approve | mask | reject
        "message_cooldown_seconds": 60,
        "messages_per_hour": 6,         # per viewer (device + network address)
        "duplicate_window_minutes": 60,
        # --- the SMS ticker
        "ticker_enabled": True,
        "ticker_start": 20,             # seconds into a video before the ticker slides in
        "ticker_seconds": 90,           # how long it stays up, at most
        "ticker_speed": 90,             # scroll speed, pixels per second
        "ticker_max_messages": 4,       # messages per appearance
        "ticker_max_displays": 2,       # a message is shown at most this many times
        "ticker_min_age": 10,           # seconds an approved message waits before it can air
        "ticker_ttl_minutes": 120,      # approved messages older than this are no longer shown
        "ticker_every_videos": 1,       # appear on every Nth music video
        "ticker_label": "TXT",
        "ticker_color": "#FFE600",      # accent
        "ticker_background": "#101010",
        "ticker_text_color": "#FFFFFF",
        # --- song and artist requests
        "requests_enabled": True,
        "request_auto_approve": False,
        "request_every_videos": 6,      # approved requests are slotted in at most once per N videos
        "request_min_ahead": 2,         # never nearer than this many videos from now
        "request_max_pending": 100,
        "request_cooldown_seconds": 120,
        "requests_per_hour": 5,
        "request_repeat_minutes": 120,  # a request is refused if it aired or was queued this recently
        # --- audience voting
        "vote_enabled": True,
        "vote_duration_seconds": 150,
        "vote_min_votes": 1,
        "vote_min_gap_minutes": 25,
        "vote_max_gap_minutes": 55,
        "vote_show_results": True,
        "vote_ident_seconds": 20,
        "vote_choices": 3,
        "vote_cooldown_polls": 6,       # tracks offered in the last N polls are not offered again
        "votes_per_network": 5,         # max votes per poll from one network address (shared Wi-Fi is fine)
    },
    "audience": {
        "public_url": "",               # overrides PUBLIC_URL for QR codes and links (https://tv.example.com)
        "extra_blocked_words": [],
        "retention_days": 14,           # moderated messages, votes and requests older than this are deleted
        "ip_retention_hours": 24,       # network-address hashes are wiped after this long
        "public_requests_per_minute": 40,   # per viewer, across the public API
    },
    "checks": {
        "enabled": True,
        "interval_minutes": 10,         # how often a batch runs
        "batch_size": 6,                # items per batch (kept small to be gentle on YouTube)
        "recheck_hours": 72,            # each item is rechecked about this often
        "fail_threshold": 3,            # consecutive playback failures before an item is benched
        "backoff_minutes": 45,          # pause checks after YouTube rate limiting
    },
}

CATEGORIES = ["music_video", "ident", "bumper", "interstitial", "promo", "other"]
INTERSTITIAL_CATEGORIES = ["ident", "bumper", "interstitial", "promo"]
STATUSES = ["ok", "unchecked", "unavailable", "private", "deleted", "age_restricted", "geo_blocked", "error"]
PLAYABLE_STATUSES = ("ok", "unchecked")
GENRES = ["alt-rock", "nu-metal", "pop-punk", "emo", "punk", "ska-punk", "metal", "metalcore", "post-hardcore",
          "hard-rock", "rock", "indie-rock", "industrial"]

# The channels this instance serves. They share one library, the stream and
# check settings; each has its own identity, logo, schedule rules and timeline.
# The first is the primary: its settings live under the plain section names and
# it keeps the original /stream.ts and /logo.png URLs.
CHANNELS: list[dict[str, Any]] = [
    {"slug": "kerrang", "channel": {}, "schedule": {}, "interaction": {}},
    {"slug": "scuzz",
     "interaction": {"ticker_color": "#FF2A2A", "ticker_label": "SCUZZ TXT", "qr_label": "TXT SCUZZ"},
     "channel": {"name": "Scuzz 00s", "id": "scuzz00s.tv", "number": 401, "logo_scale": 1.15,
                 "epg_title": "Non Stop Scuzz",
                 "epg_description": "Back-to-back metal, metalcore, nu-metal and heavy rock videos from the 2000s."},
     "schedule": {
         "interstitial_every": 5,
         "genre_weights": {"metal": 3.0, "metalcore": 3.0, "nu-metal": 2.2, "industrial": 2.0, "post-hardcore": 1.4,
                           "hard-rock": 1.0, "alt-rock": 0.4, "emo": 0.3, "punk": 0.2, "rock": 0.3,
                           "pop-punk": 0.1, "ska-punk": 0.0, "indie-rock": 0.0},
         "artist_weights": {"Slipknot": 1.6, "Bring Me the Horizon": 1.6, "Bullet for My Valentine": 1.6},
         "year_weights": [{"from": 0, "to": 1994, "weight": 0.4}, {"from": 1995, "to": 2010, "weight": 1.0},
                          {"from": 2011, "to": 9999, "weight": 0.3}],
         "blocks": []}},
    {"slug": "prock",
     "interaction": {"ticker_color": "#FF4D2E", "ticker_background": "#0B0B0B", "ticker_label": "P-ROCK TXT",
                     "qr_label": "TXT P-ROCK"},
     "channel": {"name": "P-Rock 00s", "id": "prock00s.tv", "number": 402, "logo_scale": 0.9,
                 "epg_title": "Non Stop P-Rock",
                 "epg_description": "Back-to-back punk, skate punk, ska punk and pop-punk videos."},
     "schedule": {
         "interstitial_every": 5,
         "genre_weights": {"punk": 4.0, "ska-punk": 3.0, "pop-punk": 1.6, "emo": 0.6, "post-hardcore": 0.6,
                           "alt-rock": 0.15, "indie-rock": 0.1, "rock": 0.05, "hard-rock": 0.0, "nu-metal": 0.0,
                           "metal": 0.0, "metalcore": 0.0, "industrial": 0.0},
         "artist_weights": {"NOFX": 1.6, "The Bouncing Souls": 1.6, "Hot Water Music": 1.6},
         "year_weights": [{"from": 0, "to": 1989, "weight": 0.4}, {"from": 1990, "to": 2010, "weight": 1.0},
                          {"from": 2011, "to": 9999, "weight": 0.3}],
         "blocks": []}},
]
PRIMARY = CHANNELS[0]["slug"]
CHANNEL_SECTIONS = ("channel", "schedule", "interaction")     # per channel; "stream", "checks" and "audience" are shared

# A Jellyfin channel plays programmes (films, episodes) picked by tag. Its schedule is not a music rotation: no
# idents, bumpers or promos between programmes, a long repeat window and a guide planned a couple of days ahead.
KINDS = ("music", "jellyfin")
JELLYFIN_GUIDE_HOURS = 48
JELLYFIN_SCHEDULE: dict[str, Any] = {
    "interstitial_every": 0, "artist_gap": 1, "repeat_minutes": 1440, "lookahead_hours": JELLYFIN_GUIDE_HOURS,
    "year_weights": [], "genre_weights": {}, "artist_weights": {}, "blocks": [], "dayparts": [],
}


WHOLE_KEYS = ("genre_weights", "artist_weights", "decade_weights", "track_weights", "branding")    # name -> weight maps are replaced, not merged, so entries can be removed


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = _merge(base[k], v) if k in base and k not in WHOLE_KEYS else v
        return out
    return over


def diff_config(new: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    """What `new` changes compared with `base` (top-level keys; a changed map or list is kept whole)."""
    return {k: copy.deepcopy(v) for k, v in new.items() if k not in base or base[k] != v}


SCHEDULE_KEYS = frozenset(DEFAULTS["schedule"])
BRANDING_KEYS = frozenset({
    "logo_enabled", "logo_width_pct", "logo_margin_x", "logo_margin_y", "logo_opacity",
    "caption_enabled", "caption_start", "caption_seconds", "caption_end_enabled", "caption_end_before", "caption_end_seconds",
    "caption_margin_x", "caption_margin_y", "caption_font",
    "caption_color", "caption_box_color"})


class Settings:
    def __init__(self, db) -> None:
        self.db = db
        self._cache: dict[str, Any] | None = None
        self.gen = 0                    # bumped on every change; lets channel views cache

    def stored(self, key: str) -> Any:
        row = self.db.one("SELECT value FROM settings WHERE key=?", (key,))
        try:
            return json.loads(row["value"]) if row else None
        except ValueError:
            return None

    def all(self) -> dict[str, Any]:
        if self._cache is None:
            stored = {}
            for row in self.db.q("SELECT key, value FROM settings"):
                try:
                    stored[row["key"]] = json.loads(row["value"])
                except ValueError:
                    continue
            self._cache = _merge(copy.deepcopy(DEFAULTS), {k: v for k, v in stored.items() if k in DEFAULTS})
        return self._cache

    def __getitem__(self, section: str) -> dict[str, Any]:
        return self.all()[section]

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        validate(patch)
        cur = self.all()
        for section, val in patch.items():
            if section not in DEFAULTS:
                continue
            merged = _merge(cur[section], val)
            self.db.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (section, json.dumps(merged)))
        self._cache = None
        self.gen += 1
        return self.all()


class ChannelSettings:
    """One channel's view of the settings: shared "stream"/"checks" plus its own
    "channel"/"schedule" (defaults <- channel preset <- what the user saved).
    Quacks like Settings, so the scheduler and broadcaster don't care.

    The schedule has three layers: the defaults, then the channel's programming style (a named, reusable set of
    schedule settings; a channel without one uses its preset), then the channel's own overrides, which hold only what
    this channel does differently from its style."""

    def __init__(self, base: Settings, preset: dict[str, Any], primary: bool | None = None) -> None:
        self.base, self.preset, self.slug = base, preset, preset["slug"]
        self.kind = preset.get("kind") if preset.get("kind") in KINDS else "music"
        # the original channel keeps its settings under the plain section names (so existing installs upgrade untouched)
        self.primary = self.slug == PRIMARY if primary is None else bool(primary)
        self._cache: dict[str, Any] | None = None
        self._gen = -1

    # -- the schedule's layers ------------------------------------------------
    def _key(self, sec: str) -> str:
        return sec if self.primary else f"{self.slug}:{sec}"

    def style_row(self) -> dict[str, Any] | None:
        """{id, name, config} of the programming style this channel follows, if any."""
        r = self.base.db.one("SELECT s.id, s.name, s.config FROM channels c JOIN styles s ON s.id=c.style_id "
                             "WHERE c.slug=?", (self.slug,))
        if not r:
            return None
        try:
            cfg = json.loads(r["config"] or "{}")
        except ValueError:
            cfg = {}
        return {"id": r["id"], "name": r["name"], "config": cfg if isinstance(cfg, dict) else {}}

    def schedule_base(self) -> dict[str, Any]:
        """The schedule before this channel's own overrides: defaults, then its style (or its preset)."""
        st = self.style_row()
        layer = st["config"] if st else (self.preset.get("schedule") or {})
        return _merge(copy.deepcopy(DEFAULTS["schedule"]), copy.deepcopy(layer))

    def overrides(self) -> dict[str, Any]:
        """What this channel changes compared with its style."""
        saved = self.base.stored(self._key("schedule"))
        return saved if isinstance(saved, dict) else {}

    def all(self) -> dict[str, Any]:
        if self._cache is None or self._gen != self.base.gen:
            shared = self.base.all()
            out = {k: v for k, v in shared.items() if k not in CHANNEL_SECTIONS}
            for sec in CHANNEL_SECTIONS:
                if sec == "schedule":
                    out[sec] = _merge(self.schedule_base(), self.overrides())
                elif self.primary:
                    out[sec] = shared[sec]
                else:
                    merged = _merge(copy.deepcopy(DEFAULTS[sec]), copy.deepcopy(self.preset.get(sec) or {}))
                    saved = self.base.stored(f"{self.slug}:{sec}")
                    out[sec] = _merge(merged, saved) if isinstance(saved, dict) else merged
            if self.kind == "jellyfin":
                self._jellyfin_rules(out)
            self._cache, self._gen = out, self.base.gen
        return self._cache

    @staticmethod
    def _jellyfin_rules(out: dict[str, Any]) -> None:
        """What holds for a Jellyfin channel whatever its style or saved settings say: no idents, bumpers or promos, no
        audience participation, and a guide planned at least as far ahead as the guide it publishes."""
        sch = out["schedule"]
        sch["interstitial_every"] = 0
        sch["lookahead_hours"] = max(float(sch.get("lookahead_hours") or 0), float(out["channel"].get("epg_hours") or 0),
                                     JELLYFIN_GUIDE_HOURS)
        out["interaction"] = {**out["interaction"], "enabled": False}

    def __getitem__(self, section: str) -> dict[str, Any]:
        if section == "stream":
            # what the streamer and encoder see: the shared stream settings with this channel's own look on top
            look = self.all()["channel"].get("branding") or {}
            st = self.all()["stream"]
            if look:
                st = {**st, **{k: v for k, v in look.items() if k in BRANDING_KEYS}}
            if self.kind == "jellyfin" and st.get("mode") != "overlay":
                st = {**st, "mode": "overlay"}      # the channel's logo is part of the feed, so it is always encoded
            return st
        return self.all()[section]

    def _put(self, key: str, value: Any) -> None:
        self.base.db.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, json.dumps(value)))

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        validate(patch)
        cur = self.all()
        if "schedule" in patch:
            # keep only what differs from the style, so the style's own changes still reach this channel
            full = _merge(cur["schedule"], patch["schedule"])
            self._put(self._key("schedule"), diff_config(full, self.schedule_base()))
        rest = {k: v for k, v in patch.items() if k != "schedule"}
        if self.primary:
            if rest:
                self.base.update(rest)
        else:
            for sec in ("channel", "interaction"):
                if sec in rest:
                    self._put(f"{self.slug}:{sec}", _merge(cur[sec], rest[sec]))
            shared = {k: v for k, v in rest.items() if k not in CHANNEL_SECTIONS}
            if shared:
                self.base.update(shared)
        self.base.gen += 1
        return self.all()


def validate(patch: dict[str, Any]) -> None:
    """Reject values that would break the stream or schedule."""
    def num(sec: str, key: str, lo: float, hi: float) -> None:
        if sec in patch and key in patch[sec]:
            v = patch[sec][key]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f"{sec}.{key} must be a number between {lo} and {hi}")

    if not isinstance(patch, dict) or any(not isinstance(v, dict) for v in patch.values()):
        raise ValueError("settings must be an object of sections")
    num("stream", "width", 160, 1920); num("stream", "height", 120, 1080); num("stream", "fps", 10, 60)
    num("stream", "video_bitrate_k", 150, 12000); num("stream", "audio_bitrate_k", 32, 320)
    num("stream", "logo_width_pct", 1, 60); num("stream", "logo_opacity", 0, 1)
    num("stream", "logo_margin_x", 0, 1000); num("stream", "logo_margin_y", 0, 1000)
    num("stream", "caption_start", 0, 600); num("stream", "caption_seconds", 2, 120)
    num("stream", "caption_end_before", 3, 600); num("stream", "caption_end_seconds", 2, 120)
    num("stream", "caption_margin_x", 0, 1000); num("stream", "caption_margin_y", 0, 1000)
    _validate_look(patch.get("stream") or {}, "stream")
    look = (patch.get("channel") or {}).get("branding")
    if look is not None:
        if not isinstance(look, dict):
            raise ValueError("channel.branding must be an object")
        bad = sorted(set(look) - BRANDING_KEYS)
        if bad:
            raise ValueError(f"unknown branding setting: {', '.join(bad)}")
        validate({"stream": look})
        _validate_look(look, "channel.branding")
    num("stream", "idle_timeout", 0, 3600); num("stream", "max_clients", 1, 500)
    num("stream", "stall_timeout", 5, 300); num("stream", "source_max_height", 144, 2160)
    num("schedule", "repeat_minutes", 0, 100000); num("schedule", "artist_gap", 0, 500)
    num("schedule", "interstitial_every", 0, 1000); num("schedule", "interstitial_max_consecutive", 1, 10)
    num("schedule", "interstitial_repeat_minutes", 0, 100000); num("schedule", "lookahead_items", 5, 200)
    num("schedule", "lookahead_hours", 0, 336)
    num("channel", "epg_block_minutes", 5, 1440); num("channel", "epg_hours", 24, 336)
    num("channel", "number", 0, 99999); num("channel", "logo_scale", 0.1, 5)
    for key in ("genre_weights", "artist_weights", "decade_weights", "track_weights"):
        w = patch.get("schedule", {}).get(key)
        if w is not None and (not isinstance(w, dict) or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0 for v in w.values())):
            raise ValueError(f"schedule.{key} must map names to numbers of 0 or more")
    num("checks", "interval_minutes", 1, 10000); num("checks", "batch_size", 1, 100)
    num("checks", "recheck_hours", 1, 100000); num("checks", "fail_threshold", 1, 100)
    s = patch.get("stream", {})
    if "mode" in s and s["mode"] not in ("overlay", "copy"):
        raise ValueError("stream.mode must be 'overlay' or 'copy'")
    if "preset" in s and s["preset"] not in ("ultrafast", "superfast", "veryfast", "faster", "fast", "medium"):
        raise ValueError("stream.preset is not a supported x264 preset")
    if "encoder" in s and s["encoder"] not in ("libx264", "h264_vaapi", "h264_qsv", "h264_nvenc"):
        raise ValueError("stream.encoder must be libx264, h264_vaapi, h264_qsv or h264_nvenc")
    for k in ("width", "height"):
        if k in s and int(s[k]) % 2:
            raise ValueError(f"stream.{k} must be even")
    sc = patch.get("schedule", {})
    if "timezone" in sc:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(sc["timezone"])
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"unknown timezone {sc['timezone']!r}") from e
    _validate_style_fields(sc)
    _validate_interaction(patch, num)
    ch = patch.get("channel", {})
    for k in ("name", "id", "epg_title"):
        if k in ch and not str(ch[k]).strip():
            raise ValueError(f"channel.{k} must not be empty")



def _validate_look(d: dict[str, Any], where: str) -> None:
    import re
    for k in ("caption_color", "caption_box_color"):
        if k in d and not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(d[k])):
            raise ValueError(f"{where}.{k} must be a colour like #FFFFFF")
    for k in ("logo_enabled", "caption_enabled", "caption_end_enabled"):
        if k in d and not isinstance(d[k], bool):
            raise ValueError(f"{where}.{k} must be true or false")


def _validate_style_fields(sc: dict[str, Any]) -> None:
    import re
    for key in ("exclude_genres", "exclude_artists", "exclude_tracks"):
        if key in sc and (not isinstance(sc[key], list) or any(not isinstance(v, str) for v in sc[key])):
            raise ValueError(f"schedule.{key} must be a list of text values")
    for k in (sc.get("decade_weights") or {}):
        if not re.fullmatch(r"\d{4}s?", str(k)):
            raise ValueError("schedule.decade_weights keys look like 1990s")
    if "dayparts" in sc:
        dps = sc["dayparts"]
        if not isinstance(dps, list) or len(dps) > 50 or any(not isinstance(d, dict) for d in dps):
            raise ValueError("schedule.dayparts must be a list of up to 50 dayparts")
        for d in dps:
            for k in ("start", "end"):
                if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(d.get(k, "00:00"))):
                    raise ValueError(f"daypart {k} must look like 21:30")
            days = d.get("days", list(range(7)))
            if not isinstance(days, list) or any(isinstance(x, bool) or not isinstance(x, int) or not 0 <= x <= 6 for x in days):
                raise ValueError("daypart days are numbers from 0 (Monday) to 6 (Sunday)")
            for k in ("genre_weights", "artist_weights", "decade_weights"):
                w = d.get(k) or {}
                if not isinstance(w, dict) or any(isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0
                                                  for v in w.values()):
                    raise ValueError(f"daypart {k} must map names to numbers of 0 or more")


def validate_style_config(cfg: Any) -> dict[str, Any]:
    """A programming style is a set of schedule settings. It can name nothing else: in particular not libraries, which
    belong to channels, so a style can never pull in music a channel was not given."""
    if not isinstance(cfg, dict):
        raise ValueError("a style's settings must be an object")
    bad = sorted(set(cfg) - SCHEDULE_KEYS)
    if bad:
        hint = " (libraries belong to channels, not styles)" if "libraries" in bad or "library" in bad else ""
        raise ValueError(f"unknown style setting: {', '.join(bad)}{hint}")
    validate({"schedule": cfg})
    return cfg


def _validate_interaction(patch: dict[str, Any], num) -> None:
    import re
    for key, lo, hi in (
            ("qr_module_px", 2, 8), ("qr_margin_x", 0, 600), ("qr_margin_y", 0, 600),
            ("message_max_chars", 20, 300), ("nick_max_chars", 3, 30),
            ("message_cooldown_seconds", 0, 3600), ("messages_per_hour", 1, 1000),
            ("duplicate_window_minutes", 0, 10080),
            ("ticker_start", 0, 600), ("ticker_seconds", 10, 600), ("ticker_speed", 20, 400),
            ("ticker_max_messages", 1, 20), ("ticker_max_displays", 1, 20), ("ticker_min_age", 0, 3600),
            ("ticker_ttl_minutes", 1, 10080), ("ticker_every_videos", 1, 100),
            ("request_every_videos", 1, 100), ("request_min_ahead", 1, 20), ("request_max_pending", 1, 10000),
            ("request_cooldown_seconds", 0, 3600), ("requests_per_hour", 1, 1000),
            ("request_repeat_minutes", 0, 10080),
            ("vote_duration_seconds", 30, 3600), ("vote_min_votes", 1, 10000),
            ("vote_min_gap_minutes", 1, 1440), ("vote_max_gap_minutes", 1, 1440),
            ("vote_ident_seconds", 8, 60), ("vote_choices", 2, 5), ("vote_cooldown_polls", 0, 100),
            ("votes_per_network", 1, 1000)):
        num("interaction", key, lo, hi)
    num("audience", "retention_days", 1, 3650); num("audience", "ip_retention_hours", 1, 8760)
    num("audience", "public_requests_per_minute", 5, 1000)
    it = patch.get("interaction", {})
    if "qr_corner" in it and it["qr_corner"] not in ("auto", "tl", "tr", "bl", "br"):
        raise ValueError("interaction.qr_corner must be auto, tl, tr, bl or br")
    if "qr_mode" in it and it["qr_mode"] not in ("caption", "always"):
        raise ValueError("interaction.qr_mode must be caption or always")
    if "profanity_action" in it and it["profanity_action"] not in ("hold", "mask", "reject"):
        raise ValueError("interaction.profanity_action must be hold, mask or reject")
    for key in ("ticker_color", "ticker_background", "ticker_text_color"):
        if key in it and not re.fullmatch(r"#[0-9A-Fa-f]{6}", str(it[key])):
            raise ValueError(f"interaction.{key} must be a colour like #FFE600")
    for key in ("qr_label", "ticker_label"):
        if key in it and (not isinstance(it[key], str) or len(it[key]) > 24):
            raise ValueError(f"interaction.{key} must be text of at most 24 characters")
    for key, val in it.items():
        if key in ("qr_enabled", "messages_enabled", "auto_approve", "profanity_filter", "ticker_enabled",
                   "requests_enabled", "request_auto_approve", "vote_enabled", "vote_show_results") \
                and not isinstance(val, bool):
            raise ValueError(f"interaction.{key} must be true or false")
    lo_gap = it.get("vote_min_gap_minutes")
    hi_gap = it.get("vote_max_gap_minutes")
    if lo_gap is not None and hi_gap is not None and lo_gap > hi_gap:
        raise ValueError("interaction.vote_min_gap_minutes must not exceed vote_max_gap_minutes")
    au = patch.get("audience", {})
    if "public_url" in au:
        url = str(au["public_url"]).strip()
        if url and not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", url):
            raise ValueError("audience.public_url must look like https://tv.example.com")
    if "extra_blocked_words" in au and (not isinstance(au["extra_blocked_words"], list)
                                        or any(not isinstance(w, str) for w in au["extra_blocked_words"])):
        raise ValueError("audience.extra_blocked_words must be a list of words")
