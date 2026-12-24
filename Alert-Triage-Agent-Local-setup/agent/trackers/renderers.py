"""Shared rendering for ticket summaries and descriptions.

Every tracker imports from here so each system shows the same, consistent
information: alert identity, fingerprint, the recurrence chain and the tickets
that were filed for this same alert before ("Related tickets").
"""

from __future__ import annotations

from ..alert import Alert


def render_summary(alert: Alert) -> str:
    head = alert.rule_name or alert.subject
    if alert.resource:
        head = f"{head} — {alert.resource}"
    return f"[Azure] {head}"[:190]


def render_description(alert: Alert, fp: str, previous_ticket: str | None,
                       recurrence: bool, history_tickets=None) -> str:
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
    if history_tickets:
        # Everything filed for this same alert before, oldest first - gives the
        # assignee instant context ("3rd time this VM did this this week").
        shown = ", ".join(str(t) for t in history_tickets[:5])
        lines += [f"*Related tickets for this same alert (oldest first):* {shown}"]
    lines += [
        "",
        "This ticket is managed by the Alert Triage Agent:",
        "duplicate alerts are appended as comments; if the ticket is closed and the",
        "alert fires again, a new ticket is created instead of commenting here.",
    ]
    return "\n".join(lines)
