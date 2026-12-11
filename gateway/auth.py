"""Team API-key authentication. Keys are stored only as SHA-256 hashes in config."""
import hashlib
from dataclasses import dataclass, field

from fastapi import Header, Request

from gateway.errors import GatewayError


def hash_key(key: str) -> str:
    return "sha256:" + hashlib.sha256(key.encode()).hexdigest()


@dataclass
class Team:
    id: str
    allowed_models: list[str]
    config: dict = field(default_factory=dict)


def build_team_index(teams_cfg: dict) -> dict[str, Team]:
    """Map key-hash -> Team for O(1) lookup."""
    index = {}
    for team_id, cfg in teams_cfg.items():
        key_hash = cfg.get("api_key_hash")
        if not key_hash or not key_hash.startswith("sha256:"):
            continue  # team has no usable key yet
        index[key_hash] = Team(id=team_id, allowed_models=cfg.get("allowed_models", []), config=cfg)
    return index


async def get_team(request: Request, authorization: str | None = Header(default=None)) -> Team:
    """FastAPI dependency: resolve `Authorization: Bearer <key>` to a Team."""
    unauthorized = {"WWW-Authenticate": "Bearer"}
    with request.app.state.tracer.start_as_current_span("gateway.authenticate") as span:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise GatewayError(401, "authentication_error", "Missing Bearer API key", headers=unauthorized)

        key = authorization[7:].strip()
        team = request.app.state.team_index.get(hash_key(key))
        if team is None:
            raise GatewayError(401, "authentication_error", "Invalid API key", headers=unauthorized)
        span.set_attribute("gateway.team", team.id)
        return team
