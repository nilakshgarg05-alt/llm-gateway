"""Ollama adapter (local models). API: POST /api/chat, NDJSON when streaming."""
import json
from collections.abc import AsyncIterator

import httpx

from gateway.providers.base import Provider, ProviderError, httpx_errors
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage


class OllamaProvider(Provider):
    name = "ollama"

    def __init__(self, base_url: str, timeout_s: float = 120, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    @staticmethod
    def _body(req: ChatRequest, model: str, stream: bool) -> dict:
        options = {"num_predict": req.max_tokens}
        if req.temperature is not None:
            options["temperature"] = req.temperature
        return {
            "model": model,
            "messages": [m.model_dump() for m in req.messages],
            "stream": stream,
            "options": options,
        }

    @staticmethod
    def _usage(d: dict) -> Usage:
        return Usage(input_tokens=d.get("prompt_eval_count", 0), output_tokens=d.get("eval_count", 0))

    async def complete(self, req: ChatRequest, model: str) -> Completion:
        async with httpx_errors(self.name):
            r = await self.client.post("/api/chat", json=self._body(req, model, stream=False))
            r.raise_for_status()
        d = r.json()
        return Completion(content=d["message"]["content"], finish_reason=d.get("done_reason"), usage=self._usage(d))

    async def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        async with httpx_errors(self.name):
            async with self.client.stream("POST", "/api/chat", json=self._body(req, model, stream=True)) as r:
                if r.status_code >= 400:
                    await r.aread()
                    r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if "error" in d:
                        raise ProviderError(self.name, d["error"], 502)
                    if d.get("done"):
                        yield StreamChunk(finish_reason=d.get("done_reason"), usage=self._usage(d))
                    else:
                        yield StreamChunk(delta=d["message"]["content"])

    async def aclose(self) -> None:
        await self.client.aclose()
