"""A stand-in for the OpenAI chat completions endpoint, served over real HTTP, with scripted answers and failures."""
import asyncio
import json
from typing import Any

from aiohttp import web
from aiohttp.test_utils import TestServer


def completion(content: Any, prompt_tokens: int = 100, completion_tokens: int = 40) -> dict:
    text = content if isinstance(content, str) else json.dumps(content)
    return {"choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}}


class FakeOpenAI:
    """`script` is consumed one entry per request:
        a dict            -> 200 with that JSON body (use `completion()`)
        ("status", code[, headers[, text]])
        ("sleep", seconds) -> wait that long, then answer with the next entry
    With nothing left it answers 500."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.script: list[Any] = []
        self.server: TestServer | None = None

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append({"headers": dict(request.headers), "json": await request.json(), "path": request.path})
        delay = 0.0
        while self.script and isinstance(self.script[0], tuple) and self.script[0][0] == "sleep":
            delay += self.script.pop(0)[1]              # taken now, so a later request cannot jump the queue
        step = self.script.pop(0) if self.script else None
        if delay:
            await asyncio.sleep(delay)
        if step is None:
            return web.Response(status=500, text="script exhausted")
        if isinstance(step, tuple) and step[0] == "status":
            return web.Response(status=step[1], headers=step[2] if len(step) > 2 else None,
                                text=step[3] if len(step) > 3 else json.dumps({"error": {"message": "scripted failure"}}))
        return web.json_response(step)

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self._handle)
        self.server = TestServer(app)
        await self.server.start_server()
        return f"http://127.0.0.1:{self.server.port}/v1"

    async def stop(self) -> None:
        if self.server:
            await self.server.close()
