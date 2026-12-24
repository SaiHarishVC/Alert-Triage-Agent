"""Ticket tracker interface shared by Jira and ServiceNow."""

from __future__ import annotations

import os


class TicketTracker:
    """A ticketing system the agent files alerts into."""

    name = "base"

    def __init__(self, cfg: dict, desc_opts: dict | None = None):
        self.cfg = cfg
        # Org-controllable description options (triage section, see renderers)
        self.desc_opts = desc_opts or {}

    # -- helpers --------------------------------------------------------
    def _secret(self, value_key: str, env_key: str) -> str:
        from ..config import secret

        return secret(self.cfg.get(value_key), self.cfg.get(env_key))

    @staticmethod
    def is_closed(status_name: str, closed_states: list[str]) -> bool:
        """True for Resolved/Closed/... — recurrence then opens a NEW ticket."""
        return status_name.strip().lower() in {s.strip().lower() for s in closed_states}

    # -- contract -------------------------------------------------------
    def create(self, alert, fp: str, previous_ticket: str | None = None,
               recurrence: bool = False,
               history_tickets: list[str] | None = None) -> dict:
        """Create a ticket. Returns {'ticket_ref': ..., 'ticket_number': ...}."""
        raise NotImplementedError

    def get_status(self, ref: str) -> str:
        """Authoritative status check: returns 'open' | 'closed'."""
        raise NotImplementedError

    def add_comment(self, ref: str, text: str) -> None:
        raise NotImplementedError

    def transition_to_closed(self, ref: str) -> None:
        raise NotImplementedError
