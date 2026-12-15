"""Settings (from .env / environment) and gateway policy config (from YAML)."""
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    vercel: bool = False
    monitoring_url: str = ""
    monitoring_token: str = Field(default="", repr=False)
    redis_url: str = Field("redis://localhost:6379/0", validation_alias=AliasChoices("redis_url", "kv_url"))
    redis_max_connections: int = 512      # per gateway process (Redis handles 10k clients)
    redis_pool_timeout_s: float = 10.0    # wait this long for a free connection before failing
    shed_loop_lag_ms: float = 150         # reject new requests (503) above this event-loop lag; 0 = off
    gateway_config_path: str = "config/gateway.yaml"
    pricing_config_path: str = "config/pricing.yaml"
    admin_api_key: str = "change-me"
    log_content: bool = False  # include response text in logs (off by default for privacy)
    otel_exporter_otlp_endpoint: str = ""  # e.g. http://localhost:4317 (Jaeger); empty = don't export

    # A hosted function cannot reach the developer's local Ollama instance.
    ollama_base_url: str = Field(default_factory=lambda data: "" if data["vercel"] else "http://localhost:11434")
    openai_api_key: str = ""
    anthropic_api_key: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()


REQUIRED_SECTIONS = ("teams", "fallback_chains")


def load_yaml(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open(encoding="utf-8-sig") as f:  # tolerate a BOM from Windows editors
        return yaml.safe_load(f) or {}


def load_gateway_config(path: str | Path) -> dict[str, Any]:
    """Load and minimally validate the gateway YAML config."""
    data = load_yaml(path)

    missing = [s for s in REQUIRED_SECTIONS if s not in data]
    if missing:
        raise ValueError(f"Gateway config {path} is missing sections: {missing}")
    return data
