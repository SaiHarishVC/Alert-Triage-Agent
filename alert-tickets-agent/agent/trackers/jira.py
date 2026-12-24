"""Jira tracker (Jira Cloud / Server REST API v2, Basic auth with an API token)."""

from __future__ import annotations

import requests

from ..alert import Alert
from .base import TicketTracker


def render_summary(alert: Alert) -> str:
    head = alert.rule_name or alert.subject
    if alert.resource:
        head = f"{head} — {alert.resource}"
    return f"[Azure] {head}"[:190]


def render_description(alert: Alert, fp: str, previous_ticket: str | None,
                       recurrence: bool) -> str:
    lines = [
        "Automated incident from an Azure Monitor alert.",
        "",
        f"*Alert rule:* {alert.rule_name or '-'}",
        f"*Severity:* {alert.severity or '-'}",
        f"*Resource:* {alert.resource or '-'}",
    ]
    if alert.resource_id:
        lines.append(f"*Resource ID:* {alert.resource_id}")
    if alert.condition:
        lines.append(f"*Condition:* {alert.condition}")
    if alert.fired_time:
        lines.append(f"*Fired:* {alert.fired_time}")
    if alert.description:
        lines.append(f"*Details:* {alert.description}")
    lines += ["", f"*Fingerprint:* {fp} (used for deduplication)"]
    if previous_ticket:
        why = "recurrence after the previous ticket was closed" if recurrence else "previous ticket"
        lines += [f"*Previous ticket:* {previous_ticket} ({why})"]
    lines += [
        "",
        "This ticket is managed by the Alert Triage Agent:",
        "duplicate alerts are appended as comments; if the ticket is closed and the",
        "alert fires again, a new ticket is created instead of commenting here.",
    ]
    return "\n".join(lines)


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

    def create(self, alert, fp, previous_ticket=None, recurrence=False) -> dict:
        payload = {
            "fields": {
                "project": {"key": self.cfg["project_key"]},
                "issuetype": {"name": self.cfg.get("issue_type", "Incident")},
                "summary": render_summary(alert),
                "description": render_description(alert, fp, previous_ticket, recurrence),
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
