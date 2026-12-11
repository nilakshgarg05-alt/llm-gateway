"""Resolve a model tier to a concrete provider + model.

Phase 1: pick the first target in the tier's chain whose provider is registered.
Phase 3 extends this with health, circuit breakers, retries and fallback on failure.
"""
from gateway.errors import GatewayError
from gateway.providers.base import Provider


def parse_target(target: str) -> tuple[str, str]:
    """'ollama/llama3.2:1b' -> ('ollama', 'llama3.2:1b')"""
    provider, sep, model = target.partition("/")
    if not sep or not provider or not model:
        raise ValueError(f"Invalid target '{target}', expected 'provider/model'")
    return provider, model


def resolve(tier: str, chains: dict[str, list[str]], providers: dict[str, Provider]) -> tuple[Provider, str]:
    chain = chains.get(tier)
    if not chain:
        raise GatewayError(400, "invalid_model", f"Unknown model tier '{tier}'")

    for target in chain:
        provider_name, model = parse_target(target)
        if provider_name in providers:
            return providers[provider_name], model

    raise GatewayError(503, "no_provider_available", f"No configured provider can serve '{tier}'")
