"""Transient-failure retry with exponential backoff + jitter.

A 1000+ alerts/day deployment talks to Jira / ServiceNow / SolarWinds over the
network all day: single blips (timeout, connection reset, 5xx, 429 rate limit)
are normal. The agent retries those automatically instead of failing the alert;
permanent errors (401/403/400) are NOT retried — they need a human.
"""

from __future__ import annotations

import logging
import random
import time

import requests


def transient(exc: Exception) -> bool:
    """True for failures worth retrying: timeouts, connection errors, 5xx, 429."""
    if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
        return True
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    return status is not None and (status >= 500 or status == 429)


def with_retries(
    fn,
    *,
    what: str,
    log: logging.Logger,
    attempts: int = 3,
    base_seconds: float = 1.0,
    max_seconds: float = 20.0,
):
    """Run fn(), retrying transient failures with exponential backoff + jitter.

    Config mapping: retry.attempts / retry.base_seconds / retry.max_seconds.
    attempts=1 disables retrying. Non-transient exceptions propagate on the
    first occurrence, so a bad token fails fast instead of burning retries.
    """
    attempts = max(1, int(attempts))
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:
            if i == attempts - 1 or not transient(exc):
                raise
            delay = min(max_seconds, base_seconds * (2 ** i)) * (0.5 + random.random() / 2)
            log.warning(
                "%s: transient failure - retry %d/%d in %.1fs: %s",
                what, i + 1, attempts - 1, delay, exc,
            )
            time.sleep(delay)
    raise RuntimeError("unreachable")
