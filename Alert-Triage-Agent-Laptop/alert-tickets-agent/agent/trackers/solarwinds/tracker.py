"""SolarWinds Service Desk tracker (SWSD, formerly Samanage) - REST API v2.1.

API facts verified against the official reference (apidoc.samanage.com):
  - regional base URLs: https://api.samanage.com (US), https://apieu.samanage.com
    (EU), https://apiau.samanage.com (APJ) - pick the region of your account
  - auth: X-Samanage-Authorization: Bearer <token>  (NOT Authorization:)
  - create: POST /incidents.json {"incident": {"name": ..., "description": ...}}
    - the title field is `name` (SWSD has no `title`); the response is a FLAT
      object with id / number / state
  - comment: POST /incidents/{id}/comments.json {"comment": {"body": ...}}
  - status:  GET /incidents/{id}.json -> `state` is the state NAME string
  - state/priority numeric ids are account-specific; the state NAME is the
    safe thing to match on (defaults: New, Assigned, In Progress, Awaiting
    User, Resolved, Closed - admins can customize them)

Config (all under trackers: solarwinds:):
    enabled: true
    url: https://api.samanage.com
    token_env: SOLARWINDS_TOKEN    # admin-generated JWT (Setup > Users > Generate JSON Web Token)
    priority: High                 # optional; name or numeric id (account-specific)
    requester_email: itsm@contoso.com   # optional; shown as the requester
    closed_states: [Resolved, Closed]
    resolve_state: Resolved        # only used with triage.auto_resolve_on_resolved: true
"""

from __future__ import annotations

import requests

from ..renderers import render_description, render_summary
from ..base import TicketTracker


class SolarwindsTracker(TicketTracker):
    name = "solarwinds"

    @property
    def base(self) -> str:
        return self.cfg["url"].rstrip("/")

    def _session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update({
            "X-Samanage-Authorization": f"Bearer {self._secret('token', 'token_env')}",
            "Accept": "application/vnd.samanage.v2.1+json",
            "Content-Type": "application/json",
        })
        return s

    @staticmethod
    def _check(r: requests.Response, ctx: str) -> None:
        if not r.ok:
            body = (r.text or "").strip()[:300]
            raise requests.HTTPError(f"{r.status_code} {r.reason} on {ctx}: {body}", response=r)

    def create(self, alert, fp, previous_ticket=None, recurrence=False,
               history_tickets=None) -> dict:
        incident = {
            # SWSD truncates `name` at 255 chars - trim here, not with ellipsis
            "name": render_summary(alert)[:255],
            "description": render_description(alert, fp, previous_ticket,
                                              recurrence, history_tickets,
                                              opts=self.desc_opts),
        }
        if self.cfg.get("priority"):
            incident["priority"] = str(self.cfg["priority"])  # name or numeric id - account-specific
        if self.cfg.get("requester_email"):
            incident["requester"] = {"email": self.cfg["requester_email"]}
        r = self._session().post(
            f"{self.base}/incidents.json", json={"incident": incident}, timeout=30
        )
        self._check(r, "create incident in SolarWinds Service Desk")
        data = r.json()  # flat object (not wrapped)
        ref = str(data["id"])
        return {"ticket_ref": ref, "ticket_number": str(data.get("number") or ref)}

    def get_status(self, ref: str) -> str:
        r = self._session().get(f"{self.base}/incidents/{ref}.json", timeout=30)
        self._check(r, f"get SolarWinds incident {ref}")
        state_name = str(r.json().get("state", "New"))
        return "closed" if self.is_closed(
            state_name, self.cfg.get("closed_states", ["Resolved", "Closed"])
        ) else "open"

    def add_comment(self, ref: str, text: str) -> None:
        r = self._session().post(
            f"{self.base}/incidents/{ref}/comments.json",
            json={"comment": {"body": text}},
            timeout=30,
        )
        self._check(r, f"comment on SolarWinds incident {ref}")

    def transition_to_closed(self, ref: str) -> None:
        # SWSD state ids are account-specific, so we send the state NAME.
        # Auto-close is OFF by default (triage.auto_resolve_on_resolved: false)
        # and most orgs let their team close tickets - treat this as best-effort.
        r = self._session().put(
            f"{self.base}/incidents/{ref}.json",
            json={"incident": {"state": self.cfg.get("resolve_state", "Resolved")}},
            timeout=30,
        )
        self._check(r, f"resolve SolarWinds incident {ref}")
