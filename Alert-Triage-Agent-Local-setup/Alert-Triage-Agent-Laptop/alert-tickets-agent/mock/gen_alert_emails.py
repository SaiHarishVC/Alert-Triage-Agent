#!/usr/bin/env python3
"""Generate sample Azure Monitor alert emails (.eml) in the format the agent parses.

Used for the laptop demo:
  python mock/gen_alert_emails.py --dir spool
  python -m agent.main --config config.mock.yaml --once
"""

from __future__ import annotations

import argparse
import os
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage


def make_email(
    *,
    rule: str,
    resource: str,
    resource_id: str,
    condition: str,
    severity: str = "Sev 3",
    state: str = "fired",  # fired | resolved
    fired_time: str,
    message_id: str,
    description: str = "",
    mailbox: str = "alerts@contoso.com",
) -> bytes:
    tag = "Fired" if state == "fired" else "Resolved"
    msg = EmailMessage()
    msg["From"] = "azure-noreply@microsoft.com"
    msg["To"] = mailbox
    msg["Subject"] = f"[{tag}] Severity: {severity} - \"{rule}\" - {resource}"
    msg["Date"] = fired_time
    msg["Message-ID"] = message_id
    details = description or f"{condition} observed on {resource}."
    msg.set_content(
        f"Alert {tag.lower()}. View this alert in the Azure portal.\n"
        f"\n"
        f"Alert rule: {rule}\n"
        f"Severity: {severity}\n"
        f"Condition: {condition}\n"
        f"Monitor condition: {tag}\n"
        f"Target: {resource} ({resource_id})\n"
        f"Fired: {fired_time}\n"
        f"Description: {details}\n"
        f"\n"
        f"Subscription: PROD-SUB-001\n"
    )
    return msg.as_bytes()


SUB_CPU = (
    "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-prod"
    "/providers/Microsoft.Compute/virtualMachines/VM-WEB-01"
)
SUB_DISK = (
    "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-prod"
    "/providers/Microsoft.Compute/virtualMachines/VM-DB-01"
)


def write_demo_spool(spool_dir: str, base: datetime | None = None) -> list[str]:
    """Write the demo scenario: 3x CPU dup + 1x disk fire + 1x disk resolve."""
    base = base or datetime.now(timezone.utc).replace(microsecond=0)
    steps = [
        ("fired", "High CPU utilization", "VM-WEB-01", SUB_CPU,
         "Percentage CPU GreaterThan 90", timedelta(minutes=0)),
        ("fired", "High CPU utilization", "VM-WEB-01", SUB_CPU,
         "Percentage CPU GreaterThan 90", timedelta(minutes=5)),
        ("fired", "High CPU utilization", "VM-WEB-01", SUB_CPU,
         "Percentage CPU GreaterThan 90", timedelta(minutes=10)),
        ("fired", "Low disk space", "VM-DB-01", SUB_DISK,
         "OS Disk Free Space Percentage LessThan 10", timedelta(minutes=12)),
        ("resolved", "Low disk space", "VM-DB-01", SUB_DISK,
         "OS Disk Free Space Percentage LessThan 10", timedelta(minutes=40)),
    ]
    os.makedirs(spool_dir, exist_ok=True)
    written = []
    for i, (state, rule, res, rid, cond, delta) in enumerate(steps, 1):
        t = (base + delta).isoformat(timespec="seconds")
        raw = make_email(
            rule=rule, resource=res, resource_id=rid, condition=cond,
            severity="Sev 3", state=state, fired_time=t,
            message_id=f"<azure-alert-{i}@monitor.azure.com>",
        )
        path = os.path.join(spool_dir, f"alert-{i:02d}-{rule.split()[0].lower()}-{state}.eml")
        with open(path, "wb") as fh:
            fh.write(raw)
        written.append(path)
    return written


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dir", default="spool", help="spool folder for .eml files")
    args = ap.parse_args()
    for path in write_demo_spool(args.dir):
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
