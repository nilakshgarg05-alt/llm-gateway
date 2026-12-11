"""Structured (JSON) request logs. Phase 4 adds OpenTelemetry traces and Prometheus metrics."""
import json
import logging

logger = logging.getLogger("gateway")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def log_event(event: str, **fields) -> None:
    logger.info(json.dumps({"event": event, **fields}, default=str))


def log_request(**fields) -> None:
    log_event("llm_request", **fields)
