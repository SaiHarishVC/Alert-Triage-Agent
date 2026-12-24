"""ServiceNow tracker (Table API, Basic auth)."""

from __future__ import annotations

import requests

from ..alert import Alert
from .base import TicketTracker
from .jira import render_description, render_summary

# OOB incident states (numbers as returned by the Table API)
SNOW_STATE_NAMES = {
    "1": "New",
    "2": "In Progress",
    "3": "On Hold",
    "4": "On Hold",
    "6": "Resolved",
    "7": "Closed",
    "8": "Canceled",
}


class ServiceNowTracker(TicketTracker):
    name = "servicenow"

    @property
    def base(self) -> str:
        return self.cfg["url"].rstrip("/")

    @property
    def table(self) -> str:
        return self.cfg.get("table", "incident")

    def _session(self) -> requests.Session:
        s = requests.Session()
        s.auth = (self.cfg.get("user", ""), self._secret("password", "password_env"))
        s.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        return s

    @staticmethod
    def _check(r: requests.Response, ctx: str) -> None:
        # Surface the instance's own error text before raising - ServiceNow data
        # policy / ACL errors only appear in the body, not the status line.
        if not r.ok:
            body = (r.text or "").strip()[:300]
            raise requests.HTTPError(f"{r.status_code} {r.reason} on {ctx}: {body}", response=r)

    def create(self, alert, fp, previous_ticket=None, recurrence=False) -> dict:
        payload = {
            "short_description": render_summary(alert),
            "description": render_description(alert, fp, previous_ticket, recurrence),
            "comments": "Created automatically by the Alert Triage Agent from an Azure Monitor alert email.",
        }
        r = self._session().post(
            f"{self.base}/api/now/v1/table/{self.table}", json=payload, timeout=30
        )
        self._check(r, f"create incident in {self.table}")
        result = r.json()["result"]
        return {"ticket_ref": result["sys_id"], "ticket_number": result["number"]}

    def get_status(self, ref: str) -> str:
        r = self._session().get(
            f"{self.base}/api/now/v1/table/{self.table}/{ref}",
            params={"sysparm_fields": "state,number"},
            timeout=30,
        )
        self._check(r, f"get {self.table}/{ref}")
        result = r.json()["result"]
        state_name = SNOW_STATE_NAMES.get(str(result.get("state")), "New")
        return "closed" if self.is_closed(state_name, self.cfg.get("closed_states", [])) else "open"

    def add_comment(self, ref: str, text: str) -> None:
        field = self.cfg.get("comment_field", "work_notes")
        r = self._session().patch(
            f"{self.base}/api/now/v1/table/{self.table}/{ref}",
            json={field: text},
            timeout=30,
        )
        self._check(r, f"update {self.table}/{ref} (field {field})")

    def transition_to_closed(self, ref: str) -> None:
        # Most instances' data policies make close_code + close_notes mandatory
        # on web-service updates; sending state alone is rejected with 403
        # Data Policy Exception. Values are configurable per instance: check
        # sys_choice (table=incident, element=close_code) if yours differs.
        payload = {
            "state": str(self.cfg.get("resolve_state", "6")),
            "close_code": self.cfg.get("close_code", "Resolved by caller"),
            "close_notes": self.cfg.get("close_notes", "Auto-resolved by Alert Triage Agent."),
        }
        r = self._session().patch(
            f"{self.base}/api/now/v1/table/{self.table}/{ref}",
            json=payload,
            timeout=30,
        )
        self._check(r, f"resolve {self.table}/{ref}")
