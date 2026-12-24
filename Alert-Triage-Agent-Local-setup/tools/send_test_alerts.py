#!/usr/bin/env python3
"""Send fake "Azure Monitor" alert emails — so you can test the agent 100% free.

The agent only reads emails that LOOK like Azure Monitor notifications. On your
laptop you do not need a paid Azure subscription: this tool sends emails in the
exact same format, either through a free mailbox (Gmail app password) or as
.eml files into a spool folder (no mailbox needed at all).

Ways to run:
  # 1. No mailbox at all: write real .eml files the agent reads from spool/
  python tools/send_test_alerts.py --spool spool --scenario demo

  # 2. Full loop via a free Gmail account (needs an app password, see guide):
  python tools/send_test_alerts.py --scenario demo
  python -m agent.main --config config.free.yaml --once

  # 3. Diagnose the mailbox before anything else:
  python tools/send_test_alerts.py --check-mail

Environment variables (for --smtp / --check-mail):
  SENDER_EMAIL          e.g. your-test@gmail.com
  SENDER_APP_PASSWORD   16-character Gmail app password
  TO_EMAIL              optional; defaults to SENDER_EMAIL (send-to-self)

Scenarios:
  demo    (default) 2 distinct alerts: 3x CPU fire -> comments, disk fire, disk resolve
  one     a single fired alert (use with --rule / --resource / --severity)
  storm   N fires of the same alert (--count N, default 8) + 1 resolve
  resolve single [Resolved] for rule/resource given with --rule / --resource
"""

from __future__ import annotations

import argparse
import imaplib
import os
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage


def make_email(
    *,
    rule: str,
    resource: str,
    resource_id: str,
    condition: str,
    severity: str,
    state: str,  # fired | resolved
    fired_time: str,
    message_id: str,
    mailbox: str,
) -> EmailMessage:
    tag = "Fired" if state == "fired" else "Resolved"
    msg = EmailMessage()
    msg["From"] = "azure-noreply@microsoft.com"
    msg["To"] = mailbox
    msg["Subject"] = f'[{tag}] Severity: {severity} - "{rule}" - {resource}'
    msg["Date"] = fired_time
    msg["Message-ID"] = message_id
    msg.set_content(
        f"Alert {tag.lower()}. View this alert in the Azure portal.\n"
        f"\n"
        f"Alert rule: {rule}\n"
        f"Severity: {severity}\n"
        f"Condition: {condition}\n"
        f"Monitor condition: {tag}\n"
        f"Target: {resource} ({resource_id})\n"
        f"Fired: {fired_time}\n"
        f"Description: {condition} observed on {resource}.\n"
        f"\n"
        f"Subscription: TEST-SUB-001\n"
    )
    return msg


RES_CPU = (
    "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test"
    "/providers/Microsoft.Compute/virtualMachines/VM-WEB-01"
)
RES_DISK = (
    "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test"
    "/providers/Microsoft.Compute/virtualMachines/VM-DB-01"
)


def build_scenario(name: str, count: int, rule: str, resource: str, severity: str, run_id: str):
    """Return a list of (step_name, EmailMessage, delta_minutes) tuples."""
    base = datetime.now(timezone.utc).replace(microsecond=0)
    mailbox = "alerts-test@example.com"  # placeholder; replaced by the real To
    steps: list[tuple[str, EmailMessage, int]] = []

    def add(state, rule_, res, rid, cond, delta, sev):
        t = (base + timedelta(minutes=delta)).isoformat(timespec="seconds")
        msg = make_email(
            rule=rule_, resource=res, resource_id=rid, condition=cond,
            severity=sev, state=state, fired_time=t,
            message_id=f"<azure-{run_id}-{len(steps) + 1}@monitor.azure.com>",
            mailbox=mailbox,
        )
        steps.append((f"{rule_.split()[0].lower()}-{state}", msg, delta))

    if name == "demo":
        for i, delta in enumerate((0, 5, 10)):
            add("fired", "High CPU utilization", "VM-WEB-01", RES_CPU,
                "Percentage CPU GreaterThan 90", delta, "Sev 3")
        add("fired", "Low disk space", "VM-DB-01", RES_DISK,
            "OS Disk Free Space Percentage LessThan 10", 12, "Sev 3")
        add("resolved", "Low disk space", "VM-DB-01", RES_DISK,
            "OS Disk Free Space Percentage LessThan 10", 40, "Sev 3")
    elif name == "one":
        rid = RES_CPU if resource == "VM-WEB-01" else (
            "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test"
            f"/providers/Microsoft.Compute/virtualMachines/{resource}")
        add("fired", rule, resource, rid, "Percentage CPU GreaterThan 90", 0, severity)
    elif name == "storm":
        rid = RES_CPU if resource == "VM-WEB-01" else (
            "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test"
            f"/providers/Microsoft.Compute/virtualMachines/{resource}")
        for i in range(count):
            add("fired", rule, resource, rid, "Percentage CPU GreaterThan 90", i * 5, severity)
        add("resolved", rule, resource, rid, "Percentage CPU GreaterThan 90", count * 5, severity)
    elif name == "resolve":
        rid = RES_CPU if resource == "VM-WEB-01" else (
            "subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-test"
            f"/providers/Microsoft.Compute/virtualMachines/{resource}")
        add("resolved", rule, resource, rid, "Percentage CPU GreaterThan 90", 0, severity)
    else:
        raise SystemExit(f"unknown scenario: {name}")
    return steps


def load_env_file(path: str = ".env") -> None:
    """Load KEY=VALUE pairs from a .env file in the current folder. Real
    environment variables always win - the file never overrides them."""
    if not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)


def sender_and_target(args):
    sender = os.environ.get("SENDER_EMAIL", "")
    app_pw = os.environ.get("SENDER_APP_PASSWORD", "")
    target = args.to or os.environ.get("TO_EMAIL") or sender
    if not sender or not app_pw:
        sys.exit(
            "ERROR: SENDER_EMAIL and/or SENDER_APP_PASSWORD not set for this process.\n"
            "  Easiest fix (no terminal mechanics): create a file named .env in this folder,\n"
            "  containing two lines:\n"
            "      SENDER_EMAIL=you@gmail.com\n"
            "      SENDER_APP_PASSWORD=your-16-character-app-password\n"
            "  Or: setx SENDER_EMAIL \"...\"  /  setx SENDER_APP_PASSWORD \"...\"  then open a NEW\n"
            "  terminal (setx does not affect the current one; $env: works only in the SAME terminal).\n"
            f"To skip email entirely, write .eml files instead:\n"
            f"  python {os.path.basename(sys.argv[0])} --spool spool --scenario {args.scenario}"
        )
    if not target:
        sys.exit("ERROR: no recipient. Set TO_EMAIL or --to")
    return sender, app_pw, target


def send_smtp(args, steps, target):
    sender, app_pw, resolved = sender_and_target(args)
    target = target or resolved  # fall back to the resolved send-to-self recipient
    host, port = args.smtp_host, args.smtp_port
    context = ssl.create_default_context()
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, context=context)
        else:
            smtp = smtplib.SMTP(host, port)
            smtp.starttls(context=context)
    except OSError as exc:
        raise SystemExit(
            f"cannot reach SMTP server {host}:{port} ({exc}) - check --smtp-host/--smtp-port and your network."
        )
    sent = 0
    try:
        smtp.login(sender, app_pw)
        for name, msg, _delta in steps:
            msg.replace_header("To", target)
            smtp.send_message(msg)
            sent += 1
            print(f"sent  {msg['Subject'][:70]}")
    finally:
        smtp.quit()
    print(f"\n{sent} email(s) delivered to {target}. Now run the agent:")
    print("  python -m agent.main --config config.free.yaml --once")


def write_spool(args, steps, spool_dir):
    os.makedirs(spool_dir, exist_ok=True)
    written = []
    for name, msg, _delta in steps:
        path = os.path.join(spool_dir, f"{name}-{msg['Message-ID'][7:17]}.eml")
        with open(path, "wb") as fh:
            fh.write(msg.as_bytes())
        written.append(path)
        print(f"wrote {path}")
    print(f"\n{len(written)} email(s) in {spool_dir}/. Now run the agent:")
    print("  python -m agent.main --config config.free.yaml --once   (source: spool)")
    print("or with the mock demo config:")
    print("  python -m agent.main --config config.mock.yaml --once")


def _sender_clause(allowed):
    """Server-side OR-chained FROM criteria, same builder as the agent's."""
    parts = [f'FROM "{str(a).strip()}"' for a in allowed]
    out = parts[-1]
    for part in reversed(parts[:-1]):
        out = f"OR {part} {out}"
    return out


def _print_subjects(conn, nums):
    for num in nums[-5:]:
        _, msg_data = conn.fetch(num, "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
        if msg_data and msg_data[0]:
            hdr = msg_data[0][1] if isinstance(msg_data[0], tuple) else b""
            line = hdr.decode("utf-8", "ignore").replace("\r", "").replace("\n", " ").strip()
            print(f"  unread: {line[9:80]}")


def check_mail(args):
    """Credential doctor: log in to IMAP and show what the agent would see.
    Without --config: uses SENDER_EMAIL + SENDER_APP_PASSWORD (env or .env in this folder).
    With --config YAML: uses email.imap host/user/password EXACTLY as the agent does, and
    decomposes the unread count so the filter that excludes mail (sender list, since_days,
    mail marked read) is named."""
    imap_user = os.environ.get("SENDER_EMAIL", "")
    app_pw = os.environ.get("SENDER_APP_PASSWORD", "")
    host, port = args.imap_host, args.imap_port
    mailbox_name = "INBOX"
    since = allowed = None
    note = ""
    if args.config:
        import yaml

        with open(args.config, "r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        email_cfg = cfg.get("email") or {}
        imap = email_cfg.get("imap") or {}
        # a .env file sitting next to the config counts too (same rule as the agent)
        load_env_file(os.path.join(os.path.dirname(os.path.abspath(args.config)), ".env"))
        host = imap.get("host") or host
        port = int(imap.get("port") or port)
        mailbox_name = str(imap.get("mailbox") or "INBOX")
        imap_user = str(imap.get("user") or imap_user)
        pw_env = str(imap.get("password_env") or "IMAP_PASSWORD")
        app_pw = str(imap.get("password") or "") or os.environ.get(pw_env, "") or app_pw
        allowed = [str(a).strip() for a in email_cfg.get("allowed_senders", []) if str(a).strip()]
        since = (datetime.now() - timedelta(days=int(imap.get("since_days", 2)))).strftime("%d-%b-%Y")
        note = f" - using host/user/password exactly as the agent does from {args.config}"
    if imap_user and any(p in imap_user.lower() for p in
                         ("your-test-account", "your.name", "you@example", "alerts-agent@contoso")):
        print(f"WARNING: the login user looks like an unchanged template placeholder: {imap_user}")
        print("         email: imap: user: must be the REAL mailbox address - Gmail rejects everything else")
    if not imap_user or "@" not in imap_user:
        sys.exit(
            "ERROR: no login user. Pass --config config.free.yaml (uses email.imap.user)\n"
            "  or set SENDER_EMAIL (environment or .env file in this folder)."
        )
    if not app_pw:
        sys.exit(
            "ERROR: no app password. With --config it comes from IMAP_PASSWORD (environment\n"
            "  or .env next to the config); without --config from SENDER_APP_PASSWORD."
        )
    try:
        conn = imaplib.IMAP4_SSL(host, port)
    except OSError as exc:
        raise SystemExit(
            f"cannot reach IMAP server {host}:{port} ({exc}) - check host/port and your network."
        )
    try:
        try:
            conn.login(imap_user, app_pw)
        except imaplib.IMAP4.error as exc:
            raise SystemExit(
                f"mailbox login failed as {imap_user}: {exc}\n"
                "  - the password must be a 16-character APP password, not the normal mailbox password\n"
                "  - Gmail: 2-Step Verification must be ON, then create one at myaccount.google.com/apppasswords\n"
                "  - the user must be the real mailbox address (with --config: email.imap.user in the YAML)\n"
                "  - spaces inside an app password are fine - Google ignores them"
            )
        conn.select(mailbox_name)
        if since is None:  # no --config: plain unread count, like before
            status, data = conn.search(None, "UNSEEN")
            nums = data[0].split() if status == "OK" and data and data[0] else []
            print(f"OK: logged in to {host} as {imap_user}. {len(nums)} unread message(s).{note}")
            _print_subjects(conn, nums)
            print("Mailbox is reachable - the agent can use it.")
            return
        # --config: decompose the count so the filter that eats the mail is named
        def _count(criteria):
            status, data = conn.search(None, criteria)
            return data[0].split() if status == "OK" and data and data[0] else []

        all_unseen = _count("UNSEEN")
        in_window = _count(f"SINCE {since} UNSEEN")
        agent_nums = _count(f"SINCE {since} UNSEEN" + (" " + _sender_clause(allowed) if allowed else ""))
        print(f"OK: logged in to {host} as {imap_user}.{note}")
        print(f"  unread in the mailbox (any sender, any age):       {len(all_unseen)}")
        print(f"  unread newer than since_days ({since} or later):   {len(in_window)}")
        print(f"  matching the agent's search (what --once fetches): {len(agent_nums)}")
        if agent_nums:
            print("  The agent would process these emails:")
            _print_subjects(conn, agent_nums)
        elif in_window and allowed:
            print("  -> recent unread mail exists, but email.allowed_senders excludes all of it:")
            print(f"     allowed_senders = {allowed}")
            print("     Test emails come from YOUR address (SENDER_EMAIL): add it to the list,")
            print("     or set allowed_senders: [] in the config to accept all senders")
        elif in_window:
            print("  -> recent unread mail exists but the agent's search still excludes it;")
            print(f"     check email: imap: mailbox: (currently {mailbox_name}) in the config")
        elif all_unseen:
            print("  -> unread mail exists but is older than email.imap.since_days -")
            print("     raise since_days in the config if the agent was off for longer")
        else:
            print("  -> no unread mail at all: the test emails were marked READ (opened in Gmail?) -")
            print("     the agent only processes UNSEEN mail. Send fresh alerts and leave them unread.")
        print("Mailbox is reachable - the agent can use it.")
    finally:
        try:
            conn.logout()
        except Exception:
            pass


def main() -> None:
    load_env_file()  # optional .env in the current folder: SENDER_EMAIL, SENDER_APP_PASSWORD, ...
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", default="demo", choices=["demo", "one", "storm", "resolve"])
    ap.add_argument("--count", type=int, default=8, help="fires for --scenario storm")
    ap.add_argument("--rule", default="High CPU utilization")
    ap.add_argument("--resource", default="VM-WEB-01")
    ap.add_argument("--severity", default="Sev 3")
    ap.add_argument("--spool", metavar="DIR", help="write .eml files to DIR instead of sending email")
    ap.add_argument("--to", help="recipient mailbox (default: SENDER_EMAIL itself)")
    ap.add_argument("--smtp-host", default="smtp.gmail.com")
    ap.add_argument("--smtp-port", type=int, default=587)
    ap.add_argument("--imap-host", default="imap.gmail.com")
    ap.add_argument("--imap-port", type=int, default=993)
    ap.add_argument("--check-mail", action="store_true",
                    help="log in to IMAP, print unread count (add --config to test the agent's exact credentials)")
    ap.add_argument("--config", metavar="YAML",
                    help="with --check-mail: read email.imap host/user/password from this YAML")
    args = ap.parse_args()

    if args.check_mail:
        check_mail(args)
        return

    run_id = datetime.now(timezone.utc).strftime("%H%M%S")
    steps = build_scenario(args.scenario, args.count, args.rule, args.resource, args.severity, run_id)
    if args.spool:
        write_spool(args, steps, args.spool)
    else:
        send_smtp(args, steps, None)


if __name__ == "__main__":
    main()
