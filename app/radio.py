"""Audio-only feed of a channel ("radio"), taken from the video stream that is already being produced.

The broadcaster fans one MPEG-TS stream out to every viewer. Radio listeners are served from that same stream: the
AAC audio is lifted out of the transport stream and sent as plain ADTS, which most players treat as an internet radio
station. Nothing is decoded or re-encoded and no second ffmpeg runs, so a radio listener costs almost nothing."""
from __future__ import annotations

TS = 188
AAC_ADTS = 0x0F          # PMT stream_type for AAC in ADTS framing (what ffmpeg's mpegts muxer writes)
ICY_INTERVAL = 16000     # bytes of audio between ICY metadata blocks


class AdtsExtractor:
    """Feeds on TS packets (whole, 188-byte aligned) and yields complete ADTS audio, one PES packet at a time.

    Starts on a PES boundary, so every chunk it returns begins on an ADTS frame and a listener who joins part-way
    through can start decoding at the next chunk. It re-reads the PAT/PMT as they repeat, so it follows the audio
    stream across the ffmpeg restarts between videos."""

    def __init__(self) -> None:
        self.pmt_pid: int | None = None
        self.audio_pid: int | None = None
        self._buf = bytearray()
        self._open = False          # have we seen the start of a PES packet on the audio PID?

    def feed(self, data: bytes) -> bytes:
        out = bytearray()
        for i in range(0, len(data) - TS + 1, TS):
            p = data[i:i + TS]
            if p[0] != 0x47 or p[1] & 0x80:                 # lost sync / transport error
                continue
            pid = ((p[1] & 0x1F) << 8) | p[2]
            pusi = bool(p[1] & 0x40)
            afc = (p[3] >> 4) & 3
            if not afc & 1:                                  # no payload
                continue
            pos = 4 + (1 + p[4] if afc & 2 else 0)
            if pos >= TS:
                continue
            body = p[pos:]
            if pid == 0 and pusi:
                self._pat(body)
            elif pid == self.pmt_pid and pusi:
                self._pmt(body)
            elif pid == self.audio_pid:
                if pusi:
                    out += self._finish()
                    self._open = True
                if self._open:
                    self._buf += body
        return bytes(out)

    # -- tables ---------------------------------------------------------------
    def _section(self, body: bytes) -> bytes | None:
        start = 1 + body[0] if body else 0                   # pointer_field
        sec = body[start:]
        if len(sec) < 8:
            return None
        n = ((sec[1] & 0x0F) << 8 | sec[2]) + 3
        return sec[:n] if len(sec) >= n else sec

    def _pat(self, body: bytes) -> None:
        sec = self._section(body)
        if not sec or sec[0] != 0:
            return
        for j in range(8, len(sec) - 4 - 3, 4):
            program = sec[j] << 8 | sec[j + 1]
            if program:
                self.pmt_pid = (sec[j + 2] & 0x1F) << 8 | sec[j + 3]
                return

    def _pmt(self, body: bytes) -> None:
        sec = self._section(body)
        if not sec or sec[0] != 2 or len(sec) < 16:
            return
        j = 12 + ((sec[10] & 0x0F) << 8 | sec[11])           # past the program descriptors
        end = len(sec) - 4
        found = None
        while j + 5 <= end:
            kind, pid = sec[j], (sec[j + 1] & 0x1F) << 8 | sec[j + 2]
            if kind == AAC_ADTS and found is None:
                found = pid
            j += 5 + ((sec[j + 3] & 0x0F) << 8 | sec[j + 4])
        if found != self.audio_pid:
            self.audio_pid, self._buf, self._open = found, bytearray(), False

    # -- PES -------------------------------------------------------------------
    def _finish(self) -> bytes:
        b, self._buf = bytes(self._buf), bytearray()
        if not self._open or len(b) < 9 or b[:3] != b"\x00\x00\x01":
            return b""
        audio = b[9 + b[8]:]
        return audio if len(audio) > 7 and audio[0] == 0xFF and audio[1] & 0xF0 == 0xF0 else b""


def icy_block(text: str) -> bytes:
    """One SHOUTcast/ICY metadata block carrying the now-playing text (length byte counts 16-byte units)."""
    meta = ("StreamTitle='" + text.replace("'", "’").replace(";", ",")[:230] + "';").encode("utf-8", "replace")[:4080]
    units = -(-len(meta) // 16)
    return bytes([units]) + meta.ljust(units * 16, b"\x00")


class IcyMuxer:
    """Interleaves ICY metadata into an audio byte stream every ICY_INTERVAL bytes, for players that ask for it."""

    def __init__(self) -> None:
        self._n = 0
        self._last: str | None = None

    def feed(self, chunk: bytes, title: str) -> bytes:
        out = bytearray()
        while chunk:
            take = min(len(chunk), ICY_INTERVAL - self._n)
            out += chunk[:take]
            chunk, self._n = chunk[take:], self._n + take
            if self._n == ICY_INTERVAL:
                out += icy_block(title) if title != self._last else b"\x00"
                self._last, self._n = title, 0
        return bytes(out)
