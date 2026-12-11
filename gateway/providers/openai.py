"""OpenAI adapter. API: POST /v1/chat/completions, SSE when streaming."""
import json
from collections.abc import AsyncIterator

import httpx

from gateway.providers.base import Provider, ProviderError, httpx_errors
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, api_key: str, base_url: str = "https://api.openai.com/v1",
                 timeout_s: float = 120, client: httpx.AsyncClient | None = None):
        self.client = client or httpx.AsyncClient(
            base_url=base_url, timeout=timeout_s, headers={"Authorization": f"Bearer {api_key}"}
        )

    @staticmethod
    def _body(req: ChatRequest, model: str, stream: bool) -> dict:
        body = {
            "model": model,
            "messages": [m.model_dump() for m in req.messages],
            "max_completion_tokens": req.max_tokens,
            "stream": stream,
        }
        if req.temperature is not None:
            body["temperature"] = req.temperature
        if stream:
            body["stream_options"] = {"include_usage": True}
        return body

    @staticmethod
    def _usage(u: dict | None) -> Usage:
        u = u or {}
        return Usage(input_tokens=u.get("prompt_tokens", 0), output_tokens=u.get("completion_tokens", 0))

    async def complete(self, req: ChatRequest, model: str) -> Completion:
        async with httpx_errors(self.name):
            r = await self.client.post("/chat/completions", json=self._body(req, model, stream=False))
            r.raise_for_status()
        d = r.json()
        choice = d["choices"][0]
        return Completion(
            content=choice["message"].get("content") or "",
            finish_reason=choice.get("finish_reason"),
            usage=self._usage(d.get("usage")),
        )

    async def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        finish_reason, usage = None, Usage()
        async with httpx_errors(self.name):
            async with self.client.stream("POST", "/chat/completions", json=self._body(req, model, stream=True)) as r:
                if r.status_code >= 400:
                    await r.aread()
                    r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    d = json.loads(payload)
                    if "error" in d:
                        raise ProviderError(self.name, str(d["error"]), 502)
                    if d.get("usage"):
                        usage = self._usage(d["usage"])
                    for choice in d.get("choices", []):
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
                        text = (choice.get("delta") or {}).get("content")
                        if text:
                            yield StreamChunk(delta=text)
        yield StreamChunk(finish_reason=finish_reason, usage=usage)

    async def aclose(self) -> None:
        await self.client.aclose()
