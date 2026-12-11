"""Anthropic adapter, built on the official `anthropic` SDK.

Notes:
- System messages go in the top-level `system` field, not in `messages`.
- `temperature` is not forwarded: current Claude models reject sampling parameters.
- SDK retries are disabled (max_retries=0): the gateway owns retries and fallback (Phase 3).
- For models that support it, server-side refusal fallbacks are enabled, so a
  safety-classifier decline is re-run on a fallback model inside the same call.
"""
from collections.abc import AsyncIterator

import anthropic

from gateway.providers.base import Provider, ProviderError, error_from_status
from gateway.schemas import ChatRequest, Completion, StreamChunk, Usage

FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}


class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self, api_key: str | None = None, timeout_s: float = 120, client=None):
        self.client = client or anthropic.AsyncAnthropic(api_key=api_key, max_retries=0, timeout=timeout_s)

    @staticmethod
    def _params(req: ChatRequest, model: str) -> dict:
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        params = {
            "model": model,
            "max_tokens": req.max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in req.messages if m.role != "system"],
        }
        if system:
            params["system"] = system
        if model in FALLBACK_MODELS:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    def _error(self, e: anthropic.APIError) -> ProviderError:
        if isinstance(e, anthropic.APITimeoutError):
            return ProviderError(self.name, "request timed out", 504, retryable=True)
        if isinstance(e, anthropic.APIConnectionError):
            return ProviderError(self.name, "connection failed", 503, retryable=True)
        if isinstance(e, anthropic.APIStatusError):
            return error_from_status(self.name, e.status_code, e.message)
        return ProviderError(self.name, str(e), 502)

    @staticmethod
    def _usage(msg) -> Usage:
        return Usage(input_tokens=msg.usage.input_tokens, output_tokens=msg.usage.output_tokens)

    async def complete(self, req: ChatRequest, model: str) -> Completion:
        try:
            msg = await self.client.beta.messages.create(**self._params(req, model))
        except anthropic.APIError as e:
            raise self._error(e) from e
        # Responses can include thinking/fallback blocks: keep only the text.
        text = "".join(block.text for block in msg.content if block.type == "text")
        return Completion(content=text, finish_reason=msg.stop_reason, usage=self._usage(msg))

    async def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        try:
            async with self.client.beta.messages.stream(**self._params(req, model)) as s:
                async for text in s.text_stream:
                    yield StreamChunk(delta=text)
                final = await s.get_final_message()
        except anthropic.APIError as e:
            raise self._error(e) from e
        yield StreamChunk(finish_reason=final.stop_reason, usage=self._usage(final))

    async def aclose(self) -> None:
        await self.client.close()
