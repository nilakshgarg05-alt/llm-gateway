"""Mock provider: no network, configurable latency and failures.
Used for tests, load tests and simulating outages (via the admin API)."""
import asyncio
import random
from collections.abc import AsyncIterator

from gateway.providers.base import Provider, ProviderError
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage


class MockProvider(Provider):
    name = "mock"

    def __init__(self, latency_ms: float = 50, fail_rate: float = 0.0, seed: int | None = None,
                 model_fail_rates: dict[str, float] | None = None, stream_fail_after: int | None = None):
        self.latency_ms = latency_ms
        self.fail_rate = fail_rate                          # applies to every model...
        self.model_fail_rates = dict(model_fail_rates or {})  # ...unless overridden per model
        self.stream_fail_after = stream_fail_after          # break streams after N chunks
        self.calls = 0
        self._rng = random.Random(seed)

    def settings(self) -> dict:
        return {"latency_ms": self.latency_ms, "fail_rate": self.fail_rate,
                "model_fail_rates": self.model_fail_rates, "stream_fail_after": self.stream_fail_after}

    async def _simulate_call(self, model: str) -> None:
        self.calls += 1
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        rate = self.model_fail_rates.get(model, self.fail_rate)
        if rate and self._rng.random() < rate:
            raise ProviderError(self.name, "simulated outage", 503, retryable=True)

    @staticmethod
    def _reply(req: ChatRequest, model: str) -> str:
        last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
        return f"[mock:{model}] You said: {last_user}"

    @staticmethod
    def _usage(req: ChatRequest, reply: str) -> Usage:
        words_in = sum(len(m.content.split()) for m in req.messages)
        return Usage(input_tokens=words_in, output_tokens=len(reply.split()))

    async def complete(self, req: ChatRequest, model: str) -> Completion:
        await self._simulate_call(model)
        reply = self._reply(req, model)
        return Completion(content=reply, finish_reason="stop", usage=self._usage(req, reply))

    async def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        await self._simulate_call(model)
        reply = self._reply(req, model)
        for i, word in enumerate(reply.split(" ")):
            if self.stream_fail_after is not None and i >= self.stream_fail_after:
                raise ProviderError(self.name, "simulated mid-stream disconnect", 502, retryable=True)
            yield StreamChunk(delta=word if i == 0 else " " + word)
        yield StreamChunk(finish_reason="stop", usage=self._usage(req, reply))
