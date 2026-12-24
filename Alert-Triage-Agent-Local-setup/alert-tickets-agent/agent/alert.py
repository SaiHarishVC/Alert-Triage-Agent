"""Alert model and fingerprinting (the dedup key).

The fingerprint decides what counts as "the same incident firing again".
mode=smart   -> alert rule name + target resource (survives subject wording changes)
mode=subject -> normalized email subject (use if Azure formats are customized heavily)
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass


@dataclass
class Alert:
    """One parsed alert notification (fired or resolved)."""

    subject: str = ""
    body: str = ""
    source: str = "email"
    state: str = "fired"  # fired | resolved
    rule_name: str = ""
    severity: str = ""
    resource: str = ""
    resource_id: str = ""
    condition: str = ""
    fired_time: str = ""
    description: str = ""
    message_id: str = ""
    sender: str = ""  # raw From header of the email (used by allowed_senders)

    def fingerprint(self, mode: str = "smart") -> str:
        return fingerprint(self, mode)


def fingerprint(alert: Alert, mode: str = "smart") -> str:
    """Stable 16-hex-char dedup key for an alert."""
    if mode == "subject":
        base = alert.subject
    else:  # smart
        if alert.rule_name and (alert.resource_id or alert.resource):
            base = f"{alert.rule_name} | {alert.resource_id or alert.resource}"
        elif alert.rule_name:
            base = alert.rule_name
        else:
            base = alert.subject
    return hashlib.sha1(_normalize(base).encode("utf-8")).hexdigest()[:16]


def _normalize(text: str) -> str:
    """Lowercase, drop Fired/Resolved tags and punctuation so only identity remains."""
    t = text.lower()
    t = re.sub(r"\[\s*(fired|resolved)\s*\]", " ", t)
    t = re.sub(r"[^\w\s]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()
