"""Provider interface and the error type every adapter raises."""
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx

from gateway.schemas import ChatRequest, Completion, StreamChunk


class ProviderError(Exception):
    """A failure talking to an upstream provider.

    `retryable` marks errors worth retrying or falling back on (Phase 3):
    timeouts, connection failures, 408, 429 and 5xx.
    """

    def __init__(self, provider: str, message: str, status_code: int = 502, retryable: bool = False):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.message = message
        self.status_code = status_code  # upstream status (or 503/504 for network errors)
        self.retryable = retryable

    @property
    def gateway_status(self) -> int:
        """HTTP status the gateway returns to its caller."""
        if self.status_code == 504:
            return 504
        return 503 if self.retryable else 502


def is_retryable_status(status: int) -> bool:
    return status in (408, 429) or status >= 500


def error_from_status(provider: str, status: int, detail: str) -> ProviderError:
    return ProviderError(provider, f"HTTP {status}: {detail[:300]}", status, is_retryable_status(status))


@asynccontextmanager
async def httpx_errors(provider: str):
    """Translate httpx exceptions into ProviderError."""
    try:
        yield
    except httpx.TimeoutException as e:
        raise ProviderError(provider, "request timed out", 504, retryable=True) from e
    except httpx.HTTPStatusError as e:
        raise error_from_status(provider, e.response.status_code, e.response.text) from e
    except httpx.TransportError as e:
        raise ProviderError(provider, f"connection failed: {type(e).__name__}", 503, retryable=True) from e


class Provider(ABC):
    name: str

    @abstractmethod
    async def complete(self, req: ChatRequest, model: str) -> Completion:
        """Return the full response. Raise ProviderError on failure."""

    @abstractmethod
    def stream(self, req: ChatRequest, model: str) -> AsyncIterator[StreamChunk]:
        """Yield text deltas, then a final chunk with usage. Raise ProviderError on failure."""

    async def aclose(self) -> None:
        """Release network resources."""
