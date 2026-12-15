"""Unified request/response format. Callers only ever see these shapes,
whichever provider actually serves the request."""
from typing import Literal

from pydantic import BaseModel, Field


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{
        "model": "tier-mock",
        "messages": [{"role": "user", "content": "Hello gateway"}],
        "max_tokens": 64,
        "stream": False,
    }]}}

    model: str = Field(description="A model tier the team is allowed to use, e.g. 'tier-fast'")
    messages: list[Message] = Field(min_length=1)
    max_tokens: int = Field(1024, ge=1, le=128_000)
    temperature: float | None = Field(None, ge=0, le=2)
    stream: bool = False


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0


class ChatResponse(BaseModel):
    id: str
    model_requested: str
    model_served: str
    provider: str
    content: str
    finish_reason: str | None = None
    usage: Usage


class Completion(BaseModel):
    """What a provider adapter returns for a non-streaming call."""
    content: str
    finish_reason: str | None = None
    usage: Usage = Usage()


class StreamChunk(BaseModel):
    """One piece of a streamed response. The last chunk carries usage + finish_reason."""
    delta: str = ""
    finish_reason: str | None = None
    usage: Usage | None = None
