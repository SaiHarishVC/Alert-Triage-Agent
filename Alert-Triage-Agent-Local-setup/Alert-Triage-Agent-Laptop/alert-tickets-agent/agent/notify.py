"""Optional Microsoft Teams notification (one message card per newly created ticket)."""

from __future__ import annotations

import logging
import os

import requests

from .alert import Alert


def make_notifier(cfg: dict, log: logging.Logger | None = None):
    """Returns a notifier callable, or None when no webhook is configured."""
    log = log or logging.getLogger("agent")
    notify_cfg = cfg.get("notify", {})
    url = notify_cfg.get("teams_webhook_url") or os.environ.get(
        notify_cfg.get("teams_webhook_url_env", "TEAMS_WEBHOOK_URL"), ""
    )
    if not url:
        return None

    def notifier(alert: Alert, fp: str, created: dict) -> None:
        tickets = "\n".join(
            f"**{name.replace('servicenow', 'ServiceNow').replace('jira', 'Jira')}:** "
            f"{outcome['ticket']}"
            for name, outcome in created.items()
        )
        facts = [
            {"name": "Tickets", "value": tickets},
            {"name": "Alert rule", "value": alert.rule_name or alert.subject or "-"},
            {"name": "Resource", "value": alert.resource or "-"},
            {"name": "Severity", "value": alert.severity or "-"},
            {"name": "Fingerprint", "value": fp},
        ]
        payload = {
            "@type": "MessageCard",
            "@context": "http://schema.org/extensions",
            "summary": f"New ticket: {alert.rule_name or alert.subject}",
            "themeColor": "0076D7",
            "title": f"🎫 New ticket created — {alert.rule_name or alert.subject}",
            "sections": [
                {
                    "activityTitle": "Alert Triage Agent",
                    "facts": facts,
                    "text": "First alert of this kind created a master ticket; further duplicates will be added as comments.",
                }
            ],
        }
        r = requests.post(url, json=payload, timeout=10)
        r.raise_for_status()

    return notifier
