"""Per-team request policy applied before forwarding to a provider.

Team config example:
    enrichment:
      system_prompt: "You are a helpful assistant for the search team."
      blocked_terms: ["password", "aadhaar"]
"""
from gateway.errors import GatewayError
from gateway.schemas import ChatRequest, Message


def enrich(req: ChatRequest, team_cfg: dict) -> ChatRequest:
    policy = team_cfg.get("enrichment") or {}

    blocked = [t.lower() for t in policy.get("blocked_terms", [])]
    if blocked:
        for m in req.messages:
            text = m.content.lower()
            if any(term in text for term in blocked):
                raise GatewayError(400, "policy_violation", "Request contains content blocked by your team's policy")

    messages = list(req.messages)
    if policy.get("system_prompt"):
        messages.insert(0, Message(role="system", content=policy["system_prompt"]))

    return req.model_copy(update={"messages": messages})
