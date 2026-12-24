"""Jira tracker (Jira Cloud / Server REST API v2, Basic auth with an API token).

Config (all under trackers: jira:):
    enabled: true
    url: https://YOURSITE.atlassian.net
    user: you@example.com          # the email of the API token owner
    token: ... | token_env: JIRA_TOKEN
    project_key: ALERT             # the KEY (from the ticket URL), not the project name
    issue_type: Task               # a type the project actually offers (400 otherwise)
    closed_states: [Resolved, Closed, Done]   # live statuses counted as closed
"""

from __future__ import annotations

import requests

from ..renderers import render_description, render_summary
from ..base import TicketTracker


class JiraTracker(TicketTracker):
    name = "jira"

    @property
    def base(self) -> str:
        return self.cfg["url"].rstrip("/")

    def _session(self) -> requests.Session:
        s = requests.Session()
        s.auth = (self.cfg.get("user", ""), self._secret("token", "token_env"))
        s.headers.update({"Content-Type": "application/json", "Accept": "application/json"})
        return s

    @staticmethod
    def _check(r: requests.Response, ctx: str) -> None:
        # Surface Jira's own error text before raising - a 400 body names the
        # exact rejected field (project, issuetype, ...), the status line does not.
        if not r.ok:
            body = (r.text or "").strip()[:300]
            raise requests.HTTPError(f"{r.status_code} {r.reason} on {ctx}: {body}", response=r)

    def create(self, alert, fp, previous_ticket=None, recurrence=False,
               history_tickets=None) -> dict:
        payload = {
            "fields": {
                "project": {"key": self.cfg["project_key"]},
                "issuetype": {"name": self.cfg.get("issue_type", "Incident")},
                "summary": render_summary(alert),
                "description": render_description(alert, fp, previous_ticket,
                                                  recurrence, history_tickets,
                                                  opts=self.desc_opts),
                "labels": ["azure-alert", f"fp-{fp}"],
            }
        }
        r = self._session().post(f"{self.base}/rest/api/2/issue", json=payload, timeout=30)
        self._check(
            r,
            f"create issue (project={self.cfg['project_key']}, "
            f"issuetype={self.cfg.get('issue_type', 'Incident')})",
        )
        data = r.json()
        return {"ticket_ref": data["key"], "ticket_number": data["key"]}

    def get_status(self, ref: str) -> str:
        r = self._session().get(
            f"{self.base}/rest/api/2/issue/{ref}",
            params={"fields": "status"},
            timeout=30,
        )
        self._check(r, f"get status of {ref}")
        status_name = r.json()["fields"]["status"]["name"]
        return "closed" if self.is_closed(status_name, self.cfg.get("closed_states", [])) else "open"

    def add_comment(self, ref: str, text: str) -> None:
        r = self._session().post(
            f"{self.base}/rest/api/2/issue/{ref}/comment",
            json={"body": text},
            timeout=30,
        )
        self._check(r, f"comment on {ref}")

    def transition_to_closed(self, ref: str) -> None:
        s = self._session()
        r = s.get(f"{self.base}/rest/api/2/issue/{ref}/transitions", timeout=30)
        self._check(r, f"list transitions for {ref}")
        closed = {c.strip().lower() for c in self.cfg.get("closed_states", [])}
        chosen = None
        for tr in r.json().get("transitions", []):
            to_name = (tr.get("to", {}) or {}).get("name", tr.get("name", "")).lower()
            if to_name in closed or "resolv" in tr["name"].lower() or "clos" in tr["name"].lower():
                chosen = tr["id"]
                break
        if not chosen:
            raise RuntimeError(f"no open->closed transition available for Jira issue {ref}")
        r = s.post(
            f"{self.base}/rest/api/2/issue/{ref}/transitions",
            json={"transition": {"id": chosen}},
            timeout=30,
        )
        self._check(r, f"apply transition to {ref}")
