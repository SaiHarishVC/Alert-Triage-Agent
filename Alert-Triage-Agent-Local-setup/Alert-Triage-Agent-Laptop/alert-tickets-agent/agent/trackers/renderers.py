"""Shared rendering for ticket summaries and descriptions.

Every tracker imports from here so each system shows the same, consistent
information: alert identity, fingerprint, the recurrence chain and the tickets
that were filed for this same alert before ("Related tickets").

The technical lines and the agent footer are org-controllable via the
``triage`` config section (passed in as ``opts`` by build_trackers()):

    triage:
      show_fingerprint: true        # '*Fingerprint: ...' line
      show_previous_ticket: true    # '*Previous ticket: ...' recurrence line
      show_related_tickets: true    # '*Related tickets: ...' line
      description_footer: default   # 'default' | 'none' | any custom text

Functional behaviour never depends on these lines: dedup lives in the state
DB, closed-status is checked live via the tracker APIs, and Jira labels carry
the fingerprint regardless.
"""

from __future__ import annotations

from ..alert import Alert

FOOTER_DEFAULT = [
    "This ticket is managed by the Alert Triage Agent:",
    "duplicate alerts are appended as comments; if the ticket is closed and the",
    "alert fires again, a new ticket is created instead of commenting here.",
]

_OFF = {"none", "off", "false", ""}


def render_summary(alert: Alert) -> str:
    head = alert.rule_name or alert.subject
    if alert.resource:
        head = f"{head} — {alert.resource}"
    return f"[Azure] {head}"[:190]


def render_description(alert: Alert, fp: str, previous_ticket: str | None,
                       recurrence: bool, history_tickets=None,
                       opts: dict | None = None) -> str:
    o = opts or {}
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
    if o.get("show_fingerprint", True):
        lines += ["", f"*Fingerprint:* {fp} (used for deduplication)"]
    if previous_ticket and o.get("show_previous_ticket", True):
        why = "recurrence after the previous ticket was closed" if recurrence else "previous ticket"
        lines += [f"*Previous ticket:* {previous_ticket} ({why})"]
    if history_tickets and o.get("show_related_tickets", True):
        # Everything filed for this same alert before, oldest first - gives the
        # assignee instant context ("3rd time this VM did this this week").
        shown = ", ".join(str(t) for t in history_tickets[:5])
        lines += [f"*Related tickets for this same alert (oldest first):* {shown}"]

    footer = o.get("description_footer", "default")
    if footer is None or footer is False:
        footer = "none"
    if not isinstance(footer, str) or footer.strip().lower() in _OFF:
        pass  # org asked for no footer block
    elif footer.strip().lower() == "default":
        lines += ["", *FOOTER_DEFAULT]
    else:
        lines += ["", footer.strip()]
    return "\n".join(lines)
