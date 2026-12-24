"""Skeleton for wiring YOUR org's own ticketing system into the agent.

The agent needs exactly FOUR operations from a ticketing system (see
agent/trackers/base.py):

  create(alert, fp, previous_ticket, recurrence, history_tickets)
      -> {"ticket_ref": <stable id for API calls>, "ticket_number": <display number>}
  get_status(ref)              -> "open" | "closed"
  add_comment(ref, text)       -> None
  transition_to_closed(ref)    -> None

To add your system:

  1. copy this folder to agent/trackers/<yours>/ and implement the four
     methods below against your org's REST API (or DB, or queue);
  2. keep `from .tracker import CustomTracker as Tracker` in the __init__.py
     (rename the class as you like);
  3. register it in agent/trackers/__init__.py:  _REGISTRY["<yours>"] = "<yours>";
  4. enable it in the config yaml:

       trackers:
         <yours>:
           enabled: true
           base_url: https://itsm.yourco.com/api
           token_env: YOURS_TOKEN

Nothing else changes: the dispatcher, fingerprinting, rate limiting, Message-ID
dedup and the Teams notifier work identically for every tracker.
"""

from __future__ import annotations

from ..base import TicketTracker


class CustomTracker(TicketTracker):
    name = "custom"

    def _unimplemented(self, what: str) -> NotImplementedError:
        return NotImplementedError(
            f"template tracker: implement {what}() in agent/trackers/template/tracker.py "
            "(or your copy of this folder) before enabling it"
        )

    def create(self, alert, fp, previous_ticket=None, recurrence=False,
               history_tickets=None) -> dict:
        raise self._unimplemented("create")

    def get_status(self, ref: str) -> str:
        raise self._unimplemented("get_status")

    def add_comment(self, ref: str, text: str) -> None:
        raise self._unimplemented("add_comment")

    def transition_to_closed(self, ref: str) -> None:
        raise self._unimplemented("transition_to_closed")
