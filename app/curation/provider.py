"""The curation provider interface, and the only place a model's answer is turned into data.

A provider returns **names only**: artist, title, year, genre. Whatever else the model says (links, video ids, notes)
is dropped here, so a video id can only ever come from a YouTube result further down the line.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

_CTRL = re.compile(r"[\x00-\x1f\x7f]+")


class ProviderError(Exception):
    """A provider failure. `retryable` means it may work later (rate limit, outage, timeout)."""

    def __init__(self, message: str, retryable: bool = False, status: int = 0) -> None:
        super().__init__(message)
        self.retryable, self.status = retryable, status


@dataclass
class Usage:
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def add(self, other: Usage) -> None:
        self.requests += other.requests
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens

    def as_dict(self) -> dict[str, int]:
        return {"requests": self.requests, "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens}


@dataclass
class Suggestion:
    artist: str
    title: str
    year: int | None = None
    genre: str = ""
    reason: str = field(default="", compare=False)


def clean_text(v: Any, limit: int = 150) -> str:
    return " ".join(_CTRL.sub(" ", str(v or "")).split())[:limit]


def parse_suggestions(data: Any) -> list[Suggestion]:
    """Names from a model's JSON ({"tracks": [...]} or a bare list). Anything that is not artist, title, year or genre
    is ignored; entries without both an artist and a title are dropped."""
    rows = data.get("tracks") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ProviderError("the provider's answer had no list of tracks", retryable=True)
    out: list[Suggestion] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        artist, title = clean_text(r.get("artist")), clean_text(r.get("title"))
        if not artist or not title:
            continue
        try:
            year = int(r.get("year"))        # type: ignore[arg-type]
        except (TypeError, ValueError):
            year = None
        out.append(Suggestion(artist, title, year if year and 1900 < year < 2100 else None,
                              clean_text(r.get("genre"), 40).lower(), clean_text(r.get("reason"), 200)))
    return out


def parse_plan(data: Any) -> dict[str, Any]:
    """The model's plan, reduced to the few fields the job uses."""
    if not isinstance(data, dict):
        raise ProviderError("the provider's plan was not an object", retryable=True)

    def names(key: str, limit: int = 20) -> list[str]:
        v = data.get(key)
        return [clean_text(x, 60) for x in v[:limit] if clean_text(x, 60)] if isinstance(v, list) else []
    return {"summary": clean_text(data.get("summary"), 400), "eras": names("eras"), "genres": names("genres"),
            "themes": names("themes"), "avoid": names("avoid")}


class CurationProvider(ABC):
    """Anything that can suggest tracks. Implementations: OpenAI (and compatible servers); tests use a scripted one."""

    name = "provider"

    @abstractmethod
    async def plan(self, prompt: str, controls: dict[str, Any]) -> tuple[dict[str, Any], Usage]:
        """Turn the administrator's request into a short plan: what to cover (eras, genres, themes)."""

    @abstractmethod
    async def suggest(self, plan: dict[str, Any], exclude: list[str], count: int,
                      controls: dict[str, Any]) -> tuple[list[Suggestion], Usage]:
        """Up to `count` real tracks that fit the plan and are not in `exclude` ("Artist - Title" strings)."""
