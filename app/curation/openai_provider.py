"""OpenAI (or any OpenAI-compatible server) as a curation provider, over plain HTTPS with aiohttp.

The model is asked for JSON and its answer goes through `parse_suggestions`, which keeps only names. Requests are
retried with backoff on 429, 5xx, timeouts and network errors; the key is sent only in the Authorization header and is
never logged or included in an error message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from .provider import CurationProvider, ProviderError, Suggestion, Usage, parse_plan, parse_suggestions

log = logging.getLogger("kerrang.curation.openai")

PLAN_SYSTEM = (
    "You plan the contents of a music video channel. Reply with JSON only: "
    '{"summary": string, "eras": [string], "genres": [string], "themes": [string], "avoid": [string]}. '
    "Keep every list short. Do not name individual songs.")
SUGGEST_SYSTEM = (
    "You are a careful music curator. Suggest real, commercially released songs that have an official music video. "
    "Never invent a song, artist or year; if you are not sure a song exists, leave it out. Reply with JSON only: "
    '{"tracks": [{"artist": string, "title": string, "year": integer, "genre": string}]}. '
    "Give names only: no links, no video ids, no commentary. Do not repeat anything in the exclude list.")


def _fence(text: str) -> str:
    m = re.match(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", text, re.S)
    return m.group(1) if m else text


class OpenAIProvider(CurationProvider):
    name = "openai"

    def __init__(self, api_key: Callable[[], str] | str, model: Callable[[], str] | str, base_url: str = "https://api.openai.com/v1",
                 timeout: float = 60.0, retries: int = 4, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
        self._key = api_key if callable(api_key) else (lambda: api_key)           # type: ignore[assignment]
        self._model = model if callable(model) else (lambda: model)               # type: ignore[assignment]
        self.base_url = base_url.rstrip("/")
        self.timeout, self.retries, self.sleep = timeout, max(1, retries), sleep

    # -- transport ----------------------------------------------------------
    async def _chat(self, system: str, user: str) -> tuple[Any, Usage]:
        key, model = self._key(), self._model()
        if not key or not model:
            raise ProviderError("AI curation is not configured: set OPENAI_API_KEY and a model")
        payload = {"model": model, "response_format": {"type": "json_object"},
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        last: ProviderError | None = None
        for attempt in range(self.retries):
            wait = 0.0
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as s:
                    async with s.post(f"{self.base_url}/chat/completions", json=payload, headers=headers) as r:
                        raw = await r.text()
                        if r.status == 429 or r.status >= 500:
                            try:
                                wait = float(r.headers.get("Retry-After", ""))
                            except ValueError:
                                wait = 0.0
                            last = ProviderError(f"the provider answered {r.status}", retryable=True, status=r.status)
                        elif r.status >= 400:
                            raise ProviderError(self._why(r.status, raw), retryable=False, status=r.status)
                        else:
                            return self._decode(raw)
            except (TimeoutError, aiohttp.ClientError) as e:
                last = ProviderError(f"could not reach the provider ({type(e).__name__})", retryable=True)
            if attempt + 1 < self.retries:
                await self.sleep(min(60.0, max(wait, (2 ** attempt) + random.random())))
        assert last is not None
        raise last

    @staticmethod
    def _why(status: int, raw: str) -> str:
        """A short reason from an error body, without anything that looks like a key."""
        msg = ""
        try:
            e = json.loads(raw).get("error")
            msg = e.get("message", "") if isinstance(e, dict) else str(e or "")
        except (ValueError, AttributeError):
            pass
        msg = re.sub(r"sk-[A-Za-z0-9_\-]{6,}", "sk-...", msg)[:200]
        return f"the provider refused the request ({status}){': ' + msg if msg else ''}"

    @staticmethod
    def _decode(raw: str) -> tuple[Any, Usage]:
        try:
            body = json.loads(raw)
            content = body["choices"][0]["message"]["content"]
            data = json.loads(_fence(content))
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ProviderError("the provider's answer was not valid JSON", retryable=True) from e
        u = body.get("usage") if isinstance(body, dict) else None
        u = u if isinstance(u, dict) else {}
        return data, Usage(1, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0))

    async def _ask(self, system: str, user: str) -> tuple[Any, Usage]:
        """_chat, trying once more when the answer arrives but is not usable JSON (a model slip, not an outage)."""
        total = Usage()
        for attempt in range(2):
            try:
                data, usage = await self._chat(system, user)
                total.add(usage)
                return data, total
            except ProviderError as e:
                if attempt == 0 and e.retryable and e.status == 0 and "valid JSON" in str(e):
                    continue
                raise
        raise ProviderError("the provider did not return usable JSON", retryable=True)     # pragma: no cover

    # -- the interface --------------------------------------------------------
    async def plan(self, prompt: str, controls: dict[str, Any]) -> tuple[dict[str, Any], Usage]:
        data, usage = await self._ask(PLAN_SYSTEM, json.dumps({"request": prompt, "controls": controls}))
        return parse_plan(data), usage

    async def suggest(self, plan: dict[str, Any], exclude: list[str], count: int,
                      controls: dict[str, Any]) -> tuple[list[Suggestion], Usage]:
        user = json.dumps({"plan": plan, "controls": controls, "count": count, "exclude": exclude[:400]})
        data, usage = await self._ask(SUGGEST_SYSTEM, user)
        return parse_suggestions(data), usage
