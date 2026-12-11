"""Mock provider: no network, configurable latency and failure rate.
Used for tests, load tests and simulating outages (Phase 3)."""
import asyncio
import random
from collections.abc import AsyncIterator

from gateway.providers.base import Provider, ProviderError
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage


class MockProvider(Provider):
    name = "mock"

    def __init__(self, latency_ms: float = 50, fail_rate: float = 0.0, seed: int | None = None):
        self.latency_ms = latency_ms
        self.fail_rate = fail_rate
        self._rng = random.Random(seed)

    async def _simulate_call(self) -> None:
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if self.fail_rate and self._rng.random() < self.fail_rate:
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
        await self._simulate_call()
        reply = self._reply(req, model)
        return Completion(content=reply, finish_reason="stop", usage=self._usage(req, reply))

    async def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        await self._simulate_call()
        reply = self._reply(req, model)
        words = reply.split(" ")
        for i, word in enumerate(words):
            yield StreamChunk(delta=word if i == 0 else " " + word)
        yield StreamChunk(finish_reason="stop", usage=self._usage(req, reply))
