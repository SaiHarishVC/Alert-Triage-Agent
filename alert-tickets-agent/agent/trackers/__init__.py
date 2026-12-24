"""Tracker factory. `enabled: false` cleanly skips a system."""

from __future__ import annotations

from ..config import ConfigError
from .base import TicketTracker
from .jira import JiraTracker
from .snow import ServiceNowTracker

_REGISTRY: dict[str, type[TicketTracker]] = {
    "jira": JiraTracker,
    "servicenow": ServiceNowTracker,
}


def build_trackers(cfg: dict) -> dict[str, TicketTracker]:
    trackers: dict[str, TicketTracker] = {}
    for name, tracker_cfg in cfg["trackers"].items():
        if tracker_cfg.get("enabled"):
            trackers[name] = _REGISTRY[name](tracker_cfg)
    if not trackers:
        raise ConfigError("no tracker enabled")
    return trackers
