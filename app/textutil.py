"""Sanitising and screening of anything a viewer types.

Everything public ends up either in a phone page (rendered with textContent) or
in the on-air ticker (written to a text file ffmpeg reads with expansion off),
so the rule is simply: plain text only, no markup, no control characters."""
from __future__ import annotations

import hashlib
import re
import unicodedata

_TAG = re.compile(r"</?[A-Za-z!?][^>]*>?")        # a tag, or the unterminated start of one
_WS = re.compile(r"\s+")
_PUNCT = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-",
          "…": "...", " ": " ", "£": "GBP ", "€": "EUR "}


def clean_text(value: object, max_len: int) -> str:
    """Normalise to safe single-line plain text, at most max_len characters."""
    s = unicodedata.normalize("NFKC", str(value if value is not None else ""))
    # control characters, zero-width and bidi overrides (category C*) go; line breaks become spaces
    s = "".join(" " if ch in "\r\n\t  " else ch for ch in s if ch in "\r\n\t  "
                or not unicodedata.category(ch).startswith("C"))
    for _ in range(5):                               # nested/broken markup collapses over a few passes
        t = _TAG.sub("", s)
        if t == s:
            break
        s = t
    s = _WS.sub(" ", s).strip()
    return s[:max_len].rstrip()


def ticker_text(s: str) -> str:
    """The on-air pixel font is Latin only: transliterate, drop what cannot be drawn."""
    for k, v in _PUNCT.items():
        s = s.replace(k, v)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return _WS.sub(" ", s).strip()


def norm_key(s: str) -> str:
    """Stable fingerprint for duplicate detection: ignores case, spacing, punctuation, repeats."""
    t = re.sub(r"[^a-z0-9]", "", ticker_text(s).lower())
    t = re.sub(r"(.)\1{2,}", r"\1\1", t)
    return hashlib.sha1(t.encode()).hexdigest()


_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i",
                       "+": "t", "8": "b"})

# A starting point, not a promise: extend it with Settings -> Audience -> extra blocked words.
BASE_BLOCKED = (
    "fuck", "fucking", "fucker", "motherfucker", "shit", "bullshit", "cunt", "bitch", "bastard", "asshole",
    "arsehole", "dick", "dickhead", "cock", "pussy", "wank", "wanker", "twat", "bollocks", "slut", "whore",
    "nigger", "nigga", "faggot", "fag", "retard", "spastic", "paki", "kys", "kill yourself", "rape", "rapist",
    "nazi", "hitler", "heil",
)


class Profanity:
    """Whole-word match on a normalised copy (leetspeak, repeated letters, separators removed)."""

    def __init__(self, extra: list[str] | None = None) -> None:
        words = {self._norm(w) for w in (*BASE_BLOCKED, *(extra or [])) if str(w).strip()}
        self.words = {w for w in words if w}
        self._joined = sorted((w for w in self.words if len(w) >= 5), key=len, reverse=True)

    @staticmethod
    def _norm(s: str) -> str:
        s = unicodedata.normalize("NFKD", s.lower()).encode("ascii", "ignore").decode().translate(_LEET)
        s = re.sub(r"[^a-z ]", "", s)
        return re.sub(r"(.)\1+", r"\1", s).strip()

    def _tokens(self, text: str) -> list[str]:
        raw = unicodedata.normalize("NFKD", text.lower()).encode("ascii", "ignore").decode().translate(_LEET)
        toks = [re.sub(r"(.)\1+", r"\1", t) for t in re.findall(r"[a-z]+", raw)]
        merged: list[str] = []
        run = ""
        for t in toks:                               # "f.u.c.k" / "f u c k": runs of single letters join up
            if len(t) == 1:
                run += t
                continue
            if run:
                merged.append(run); run = ""
            merged.append(t)
        if run:
            merged.append(run)
        return merged

    def hits(self, text: str) -> list[str]:
        toks = self._tokens(text)
        found = []
        phrase = " ".join(toks)
        for w in self.words:
            if (w in phrase) if " " in w else (w in toks):
                found.append(w)
        # long words are also caught inside a longer token ("motherfuckers", "xxfuckingxx")
        for w in self._joined:
            if " " not in w and w not in found and any(w in t for t in toks):
                found.append(w)
        return found

    def check(self, text: str) -> bool:
        return bool(self.hits(text))

    def mask(self, text: str) -> str:
        out = text
        alts: dict[str, str] = {}
        for k, v in _LEET.items():
            alts.setdefault(chr(k), "")
            alts[v] = alts.get(v, "") + chr(k)
        for w in sorted(set(self.hits(text)), key=len, reverse=True):
            parts = []
            for c in w.replace(" ", ""):
                cls = re.escape(c) + "".join(re.escape(x) for x in alts.get(c, ""))
                parts.append(f"[{cls}]+")
            out = re.sub(r"[\W_]*".join(parts), lambda m: "*" * len(m.group(0)), out, flags=re.I)
        return out
