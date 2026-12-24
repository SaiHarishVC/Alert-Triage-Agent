"""Tracker factory.

Every ticketing system lives in its OWN folder under agent/trackers/ and is
enabled or skipped independently via its `enabled:` flag in the config yaml:

    trackers:
      jira:       {enabled: true,  ...}   -> agent/trackers/jira/
      servicenow: {enabled: false, ...}   -> agent/trackers/servicenow/
      solarwinds: {enabled: false, ...}   -> agent/trackers/solarwinds/

An org with its own ITSM copies agent/trackers/template/, implements the
four-method contract (agent/trackers/base.py) and registers the folder here.
"""

from __future__ import annotations

import importlib

from ..config import ConfigError
from .base import TicketTracker

# config key -> package folder under agent/trackers/
_REGISTRY: dict[str, str] = {
    "jira": "jira",
    "servicenow": "servicenow",
    "solarwinds": "solarwinds",
}


def build_trackers(cfg: dict) -> dict[str, TicketTracker]:
    # Org-controllable ticket-description options (triage section, see
    # renderers.py): hide the fingerprint/previous/related lines or replace
    # the agent footer with the org's own text. Functional dedup never
    # depends on the description text.
    triage = cfg.get("triage", {})
    desc_opts = {
        "show_fingerprint": triage.get("show_fingerprint", True),
        "show_previous_ticket": triage.get("show_previous_ticket", True),
        "show_related_tickets": triage.get("show_related_tickets", True),
        "description_footer": triage.get("description_footer", "default"),
    }
    trackers: dict[str, TicketTracker] = {}
    for name, tracker_cfg in cfg.get("trackers", {}).items():
        if not tracker_cfg.get("enabled"):
            continue  # disabled -> cleanly skipped
        if name not in _REGISTRY:
            raise ConfigError(
                f"unknown tracker '{name}' - available: {', '.join(_REGISTRY)}. "
                "To add your own ticketing system, copy agent/trackers/template/, "
                "implement the contract and register the folder in "
                "agent/trackers/__init__.py"
            )
        module = importlib.import_module(f".{name}", __name__)
        trackers[name] = module.Tracker(tracker_cfg, desc_opts)
    if not trackers:
        raise ConfigError("no tracker enabled")
    return trackers
