"""Exponential backoff with full jitter.

delay = random(0, min(max_delay, base * 2^(attempt-1)))

Jitter spreads retries out so many clients that failed at the same moment
do not all hit the provider again at the same moment.
"""
import random


def backoff_delay_s(attempt: int, base_ms: float, max_ms: float, rng: random.Random | None = None) -> float:
    """Delay before retry number `attempt` (1 = first retry), in seconds."""
    cap = min(max_ms, base_ms * (2 ** (attempt - 1)))
    return (rng or random).uniform(0, cap) / 1000
