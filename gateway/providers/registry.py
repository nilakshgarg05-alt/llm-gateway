"""Build the set of providers this gateway instance can use."""
from gateway.config import Settings
from gateway.providers.anthropic import AnthropicProvider
from gateway.providers.base import Provider
from gateway.providers.mock import MockProvider
from gateway.providers.ollama import OllamaProvider
from gateway.providers.openai import OpenAIProvider


def build_providers(settings: Settings, provider_cfg: dict | None = None) -> dict[str, Provider]:
    """Always register mock. Other providers require a URL or API key."""
    cfg = provider_cfg or {}
    providers: dict[str, Provider] = {
        "mock": MockProvider(**cfg.get("mock", {})),
    }
    if settings.ollama_base_url:
        providers["ollama"] = OllamaProvider(settings.ollama_base_url, **cfg.get("ollama", {}))
    if settings.openai_api_key:
        providers["openai"] = OpenAIProvider(settings.openai_api_key, **cfg.get("openai", {}))
    if settings.anthropic_api_key:
        providers["anthropic"] = AnthropicProvider(settings.anthropic_api_key, **cfg.get("anthropic", {}))
    return providers
