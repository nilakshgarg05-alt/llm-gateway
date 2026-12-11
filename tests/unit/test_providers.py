"""Adapter tests: no real network. httpx calls are mocked with respx;
the Anthropic SDK client is replaced with a small fake."""
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest
import respx

from gateway.providers.anthropic import FALLBACK_BETA, AnthropicProvider
from gateway.providers.base import ProviderError
from gateway.providers.ollama import OllamaProvider
from gateway.providers.openai import OpenAIProvider
from gateway.schemas import ChatRequest

REQ = ChatRequest(
    model="tier-x",
    messages=[{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Hi"}],
    max_tokens=50,
    temperature=0.2,
)


async def collect(gen):
    return [c async for c in gen]


# ------------------------------------------------------------------ Ollama

@respx.mock
async def test_ollama_complete():
    route = respx.post("http://ollama/api/chat").respond(json={
        "message": {"role": "assistant", "content": "Hello!"},
        "done": True, "done_reason": "stop", "prompt_eval_count": 7, "eval_count": 3,
    })
    p = OllamaProvider("http://ollama")
    out = await p.complete(REQ, "llama3.2:1b")
    assert out.content == "Hello!" and out.usage.input_tokens == 7 and out.usage.output_tokens == 3

    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == "llama3.2:1b" and sent["stream"] is False
    assert sent["options"] == {"num_predict": 50, "temperature": 0.2}


@respx.mock
async def test_ollama_stream():
    lines = [
        {"message": {"content": "Hel"}, "done": False},
        {"message": {"content": "lo"}, "done": False},
        {"message": {"content": ""}, "done": True, "done_reason": "stop", "prompt_eval_count": 5, "eval_count": 2},
    ]
    respx.post("http://ollama/api/chat").respond(content="\n".join(json.dumps(x) for x in lines).encode())
    chunks = await collect(OllamaProvider("http://ollama").stream(REQ, "m"))
    assert "".join(c.delta for c in chunks) == "Hello"
    assert chunks[-1].usage.output_tokens == 2 and chunks[-1].finish_reason == "stop"


@respx.mock
async def test_ollama_404_is_not_retryable():
    respx.post("http://ollama/api/chat").respond(404, json={"error": "model not found"})
    with pytest.raises(ProviderError) as e:
        await OllamaProvider("http://ollama").complete(REQ, "missing")
    assert e.value.status_code == 404 and not e.value.retryable


@respx.mock
async def test_connection_error_is_retryable():
    respx.post("http://ollama/api/chat").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(ProviderError) as e:
        await OllamaProvider("http://ollama").complete(REQ, "m")
    assert e.value.retryable and e.value.gateway_status == 503


@respx.mock
async def test_timeout_maps_to_504():
    respx.post("http://ollama/api/chat").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(ProviderError) as e:
        await OllamaProvider("http://ollama").complete(REQ, "m")
    assert e.value.gateway_status == 504


# ------------------------------------------------------------------ OpenAI

@respx.mock
async def test_openai_complete():
    route = respx.post("https://api.openai.com/v1/chat/completions").respond(json={
        "choices": [{"message": {"role": "assistant", "content": "Hi there"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 2},
    })
    out = await OpenAIProvider("sk-test").complete(REQ, "gpt-4o")
    assert out.content == "Hi there" and out.usage.input_tokens == 9
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"
    sent = json.loads(route.calls[0].request.content)
    assert sent["messages"][0]["role"] == "system" and sent["max_completion_tokens"] == 50


@respx.mock
async def test_openai_stream_with_usage():
    events = [
        {"choices": [{"delta": {"content": "Hi"}, "finish_reason": None}]},
        {"choices": [{"delta": {"content": " there"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 4, "completion_tokens": 2}},
    ]
    sse = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    route = respx.post("https://api.openai.com/v1/chat/completions").respond(content=sse.encode())
    chunks = await collect(OpenAIProvider("sk-test").stream(REQ, "gpt-4o"))
    assert "".join(c.delta for c in chunks) == "Hi there"
    assert chunks[-1].finish_reason == "stop" and chunks[-1].usage.input_tokens == 4
    assert json.loads(route.calls[0].request.content)["stream_options"] == {"include_usage": True}


@respx.mock
async def test_openai_429_is_retryable():
    respx.post("https://api.openai.com/v1/chat/completions").respond(429, json={"error": "rate limited"})
    with pytest.raises(ProviderError) as e:
        await OpenAIProvider("sk-test").complete(REQ, "gpt-4o")
    assert e.value.retryable and e.value.gateway_status == 503


# ------------------------------------------------------------------ Anthropic

def fake_message(text="Hello from Claude"):
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=11, output_tokens=4),
    )


class FakeStream:
    def __init__(self, parts):
        self.parts = parts

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def text_stream(self):
        for p in self.parts:
            yield p

    async def get_final_message(self):
        return fake_message("".join(self.parts))


class FakeAnthropicClient:
    def __init__(self, error=None):
        self.calls = []
        self.error = error
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create, stream=self._stream))

    async def _create(self, **params):
        self.calls.append(params)
        if self.error:
            raise self.error
        return fake_message()

    def _stream(self, **params):
        self.calls.append(params)
        return FakeStream(["Hel", "lo"])


async def test_anthropic_complete_translates_request_and_response():
    fake = FakeAnthropicClient()
    out = await AnthropicProvider(client=fake).complete(REQ, "claude-opus-5-5")

    assert out.content == "Hello from Claude"  # thinking block dropped
    assert out.usage.input_tokens == 11 and out.finish_reason == "end_turn"

    sent = fake.calls[0]
    assert sent["system"] == "Be brief."
    assert sent["messages"] == [{"role": "user", "content": "Hi"}]
    assert "temperature" not in sent
    assert sent["betas"] == [FALLBACK_BETA] and sent["fallbacks"] == "default"


async def test_anthropic_older_model_has_no_fallbacks():
    fake = FakeAnthropicClient()
    await AnthropicProvider(client=fake).complete(REQ, "claude-haiku-4-5")
    assert "fallbacks" not in fake.calls[0] and "betas" not in fake.calls[0]


async def test_anthropic_stream():
    chunks = await collect(AnthropicProvider(client=FakeAnthropicClient()).stream(REQ, "claude-opus-5-5"))
    assert "".join(c.delta for c in chunks) == "Hello"
    assert chunks[-1].usage.output_tokens == 4


async def test_anthropic_timeout_is_retryable():
    err = anthropic.APITimeoutError(request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
    with pytest.raises(ProviderError) as e:
        await AnthropicProvider(client=FakeAnthropicClient(error=err)).complete(REQ, "claude-opus-5-5")
    assert e.value.retryable and e.value.gateway_status == 504
