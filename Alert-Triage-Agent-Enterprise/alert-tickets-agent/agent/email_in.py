"""Alert ingestion: a spool folder of .eml files, or an IMAP mailbox.

Parses Azure Monitor alert notification emails (both the `[Fired]` and
`[Resolved]` subjects sent by Action Group email actions) into Alert objects.
The parser is deliberately tolerant: it looks for the well-known Azure labels
in the body and falls back to the subject line for anything it cannot find.
"""

from __future__ import annotations

import email.utils
import html
import imaplib
import os
import re
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser

from .alert import Alert


def parse_eml_bytes(data: bytes) -> Alert:
    msg = BytesParser(policy=policy.default).parsebytes(data)
    subject = str(msg.get("Subject", "") or "")
    body = _extract_body(msg)
    message_id = str(msg.get("Message-ID", "") or "")
    date_hdr = str(msg.get("Date", "") or "")
    sender = str(msg.get("From", "") or "")
    return parse_azure_alert(
        subject, body, message_id=message_id, date_header=date_hdr, sender=sender
    )


def _extract_body(msg) -> str:
    body_plain, body_html = None, None
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "text/plain" and body_plain is None:
            body_plain = part.get_content()
        elif ctype == "text/html" and body_html is None:
            body_html = part.get_content()
    if body_plain:
        return body_plain
    if body_html:
        text = re.sub(r"<[^>]+>", " ", body_html)
        return html.unescape(text)
    return ""


def parse_azure_alert(
    subject: str,
    body: str,
    message_id: str = "",
    date_header: str = "",
    sender: str = "",
) -> Alert:
    alert = Alert(subject=subject, body=body, message_id=message_id, sender=sender)

    # fired vs resolved
    if re.search(r"\[\s*resolved\s*\]", subject, re.I):
        alert.state = "resolved"
    elif re.search(r"monitor condition\s*[:\-]\s*resolved", body, re.I):
        alert.state = "resolved"
    else:
        alert.state = "fired"

    def find(pattern: str, flags=re.I) -> str:
        # labelled line in the body, e.g. "Alert rule: High CPU utilization"
        m = re.search(rf"^\s*{pattern}\s*[:\-]\s*(.+?)\s*$", body, flags | re.M)
        if m:
            return m.group(1).strip()
        # labelled fragment anywhere (HTML-stripped bodies wrap lines)
        m = re.search(rf"{pattern}\s*[:\-]\s*([^\n\r]+)", body, flags)
        if m:
            return m.group(1).strip(" \t\r")
        return ""

    alert.rule_name = find("alert rule(?: name)?")
    if not alert.rule_name:
        m = re.search(r"['\"]([^'\"]{3,80})['\"]", subject)
        if m:
            alert.rule_name = m.group(1)

    alert.severity = find("severity") or _from_subject(r"sev(?:erity)?\s*[:\-]?\s*(\d)", subject)
    alert.condition = find("condition")
    alert.resource = find(r"target(?:\s+resource)?") or find(r"resource(?:\s+name)?")
    alert.description = find("description")

    m = re.search(r"/subscriptions/[A-Za-z0-9\-]+(?:/[^\s,)\]]+)+", body or subject)
    if m:
        alert.resource_id = m.group(0).rstrip(".,;")

    alert.fired_time = find(r"fired(?:\s+(?:at|time))?")
    if not alert.fired_time and date_header:
        alert.fired_time = email.utils.parsedate_to_datetime(date_header).isoformat(
            timespec="seconds"
        )

    if not alert.rule_name:
        # fall back to the subject minus the [Fired]/[Resolved] tag
        alert.rule_name = re.sub(r"\[\s*(fired|resolved)\s*\]", "", subject, flags=re.I).strip()
    return alert


def _from_subject(pattern: str, subject: str) -> str:
    m = re.search(pattern, subject, re.I)
    return f"Sev {m.group(1)}" if m else ""


# --------------------------------------------------------------------------
# sender allow-list (config: email.allowed_senders) — fetch matching mail only
# --------------------------------------------------------------------------
def sender_allowed(from_header: str, allowed: list[str]) -> bool:
    """True if the From address passes the allow-list. Empty list = accept all.
    Entries match an exact address ("azure-noreply@microsoft.com") or a whole
    domain ("@microsoft.com")."""
    if not allowed:
        return True
    addr = (email.utils.parseaddr(from_header or "")[1] or "").lower()
    if not addr:
        return False
    return any(
        addr == a.lower() or (a.startswith("@") and addr.endswith(a.lower()))
        for a in allowed
    )


def _imap_sender_clause(allowed: list[str]) -> str:
    """Server-side OR-chained FROM criteria, e.g. OR FROM "a@x" FROM "b@y".
    Lets the mail server return only matching messages, so non-matching mail
    is never even fetched."""
    parts = [f'FROM "{str(a).strip()}"' for a in allowed]
    out = parts[-1]
    for part in reversed(parts[:-1]):
        out = f"OR {part} {out}"
    return out


# --------------------------------------------------------------------------
# spool mode (folder of .eml files) — used for laptop testing and demos
# --------------------------------------------------------------------------
def load_spool(spool_dir: str) -> list[tuple[str, Alert]]:
    if not os.path.isdir(spool_dir):
        return []
    items = []
    for name in sorted(os.listdir(spool_dir)):
        if name.lower().endswith((".eml", ".msg")):
            path = os.path.join(spool_dir, name)
            with open(path, "rb") as fh:
                items.append((path, parse_eml_bytes(fh.read())))
    return items


def move_processed(path: str, processed_dir: str) -> str:
    os.makedirs(processed_dir, exist_ok=True)
    dest = os.path.join(processed_dir, os.path.basename(path))
    counter = 1
    while os.path.exists(dest):  # never overwrite
        stem, ext = os.path.splitext(os.path.basename(path))
        dest = os.path.join(processed_dir, f"{stem}_{counter}{ext}")
        counter += 1
    os.rename(path, dest)
    return dest


# --------------------------------------------------------------------------
# unified ingestion: yield (alert, ack) — ack() runs only AFTER the alert was
# handled successfully, so nothing is ever lost to a crash or an API outage
# --------------------------------------------------------------------------
def iter_alerts(email_cfg: dict):
    """Yield (alert, ack) for every alert email available.

    spool mode: ack() moves the .eml into processed_dir (or is a no-op).
    imap mode:  ack() marks the email \\Seen on the SAME connection it was
    fetched from. If processing crashes or a tracker API is down, ack() is
    never called — the email stays unread and the next cycle retries it.
    Message-ID dedup (dispatcher) makes those retries duplicate-free.
    """
    source = email_cfg["source"]
    if source == "spool":
        processed_dir = email_cfg.get("processed_dir")
        for path, alert in load_spool(email_cfg["spool_dir"]):
            if processed_dir:
                yield alert, (lambda p=path: move_processed(p, processed_dir))
            else:
                yield alert, lambda: None
        return
    yield from _imap_alerts(email_cfg)


def _imap_alerts(email_cfg: dict):
    """Yield (alert, ack) straight from the mailbox, one email at a time.

    Same guardrails as before (socket timeout, since_days window, server-side
    sender filter, max_emails cap, fail-fast helper messages) — but marking
    read is deferred into ack() so an unfinished email is simply retried."""
    imap_cfg = email_cfg["imap"]
    from .config import secret

    env_name = str(imap_cfg.get("password_env") or "IMAP_PASSWORD")
    password = secret(imap_cfg.get("password"), env_name)
    host = imap_cfg["host"]
    user = imap_cfg.get("user")
    if not user or "@" not in str(user):
        raise SystemExit(
            f"email: imap: user: is missing or not a mailbox address (got {user!r}).\n"
            "  Set it in the config to the address that receives the alert emails\n"
            "  (in the free setup: your own Gmail address)."
        )
    if str(user).strip() == "your-test-account@gmail.com":
        raise SystemExit(
            "email: imap: user: is still the template placeholder 'your-test-account@gmail.com'.\n"
            "  The agent logs in as THIS address, so Gmail rejects every password - change\n"
            "  user: in config.free.yaml to your real mailbox address (the same one you set\n"
            "  SENDER_EMAIL to), then run again."
        )
    if not password:
        # Fail fast with instructions instead of a confusing AUTHENTICATIONFAILED traceback.
        related = sorted(
            n for n in os.environ
            if any(t in n.upper() for t in ("PASSWORD", "TOKEN", "SENDER", "SNOW", "JIRA", "TEAMS", "IMAP", "EMAIL"))
        )
        seen = (
            "Names visible to this process (values are never printed): " + ", ".join(related)
            if related
            else "No password-related variable names are visible to this process (values are never printed)."
        )
        raise SystemExit(
            f"mailbox password is empty - the '{env_name}' environment variable is not set for this process.\n"
            "  Easiest fix (no terminal mechanics): create a file named .env in the SAME folder as\n"
            "  this config, containing one line:\n"
            "      IMAP_PASSWORD=your-16-character-app-password\n"
            "    The agent reads it automatically at startup; the file stays on your machine.\n"
            "  Or set it permanently:  setx IMAP_PASSWORD \"...\"  then open a NEW terminal\n"
            "    (setx does not affect the current terminal; $env: works only in the SAME terminal\n"
            "    you run python in - a new tab, a restart or a different pane loses it).\n"
            "It must be an APP password, not the normal mailbox password (Gmail: turn on\n"
            "2-Step Verification, create one at myaccount.google.com/apppasswords).\n"
            f"{seen}\n"
            "No mailbox yet? Run the file-only test instead: set email: source: spool in the config."
        )
    # Socket timeout so an unresponsive server or proxy can never hang the run.
    try:
        conn = imaplib.IMAP4_SSL(
            host, int(imap_cfg.get("port", 993)), timeout=int(imap_cfg.get("timeout", 30))
        )
    except OSError as exc:
        raise SystemExit(
            f"cannot reach mail server {host}:{imap_cfg.get('port', 993)} ({exc}).\n"
            "  - check email: imap: host/port and your network / VPN\n"
            "  - the 30 s socket timeout stops an unreachable server from hanging the run"
        )
    # IMAP date (dd-Mon-yyyy). SINCE narrows the search so a large historical
    # unread backlog is skipped; only mail that arrived in the last since_days
    # is fetched. Raise since_days if the agent is expected to be off longer.
    since = (datetime.now() - timedelta(days=int(imap_cfg.get("since_days", 2)))).strftime(
        "%d-%b-%Y"
    )
    # Speed knobs: allowed_senders filters server-side (OR-chained FROM) so
    # non-matching mail is never fetched; max_emails bounds each poll cycle.
    allowed = [str(a).strip() for a in email_cfg.get("allowed_senders", []) if str(a).strip()]
    max_emails = int(email_cfg.get("max_emails", 0))
    # require_unseen: false also fetches mail a colleague already READ - safe
    # because the dispatcher dedupes every email by its Message-ID.
    require_unseen = bool(imap_cfg.get("require_unseen", True))
    mark_seen = bool(email_cfg.get("mark_seen", True))
    skipped = 0
    try:
        try:
            conn.login(user, password)
        except imaplib.IMAP4.error as exc:
            raise SystemExit(
                f"mailbox login failed: {exc}\n"
                "  - IMAP_PASSWORD must be a 16-character APP password, not the normal mailbox password\n"
                "  - Gmail: 2-Step Verification ON, app password from myaccount.google.com/apppasswords\n"
                "  - email: imap: user: must be the mailbox address\n"
                "  - setx only applies to NEW terminals; $env: only to the SAME terminal - or put\n"
                "    IMAP_PASSWORD=your-app-password into a .env file next to the config (easiest)\n"
                "No mailbox yet? Run the file-only test instead: set email: source: spool in the config."
            )
        conn.select(imap_cfg.get("mailbox", "INBOX"))
        criteria = f"SINCE {since}"
        if require_unseen:
            criteria += " UNSEEN"
        if allowed:
            criteria += " " + _imap_sender_clause(allowed)
        status, data = conn.search(None, criteria)
        if status != "OK":
            return
        nums = data[0].split() if data and data[0] else []
        if not nums and allowed:
            # A server-side FROM filter is invisible in the plain "fetched 0" log line;
            # call it out so self-sent test mail is never a mystery.
            print(
                "imap: 0 emails matched the search. Note: allowed_senders filters server-side "
                f"({', '.join(allowed)}) - test emails sent from YOUR address need that address "
                "in the list too, or set allowed_senders: [] to accept all senders"
            )
        elif not nums and require_unseen:
            # The common "why nothing?" case: the previous run already fetched,
            # handled and marked those emails read - by design, so nothing is
            # ever handled twice. Say so, and how to replay or verify.
            print(
                "imap: 0 unread matched the search. Emails handled in an earlier run were marked "
                "read (mark_seen: true) - the agent never re-processes read mail, so a repeat run "
                "with no new mail finds nothing (by design)."
            )
            print(
                "imap: run the alerts again: re-send them (python tools/send_test_alerts.py "
                "--scenario storm) or select them in Gmail and 'Mark as unread', then run --once. "
                "See what the agent did so far: python -m agent.main --config <config> --status"
            )
        elif not nums:
            print(
                f"imap: 0 emails matched the search (mail since {since}"
                + (f" from {', '.join(allowed)}" if allowed else " from any sender")
                + "). With require_unseen: false the agent processes mail even if someone "
                "already read it - double handling is impossible (Message-ID dedup). "
                "Expected test emails? Run --check-mail for the mailbox contents."
            )
        if max_emails > 0:
            nums = nums[:max_emails]  # oldest first; the rest wait for the next cycle
        for num in nums:
            status, msg_data = conn.fetch(num, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            raw = msg_data[0][1]
            alert = parse_eml_bytes(raw)
            if not sender_allowed(alert.sender, allowed):
                skipped += 1
                continue  # leave unread; the server-side FROM filter normally keeps these out
            if mark_seen:
                ack = lambda n=num: conn.store(n, "+FLAGS", "\\Seen")
            else:
                ack = lambda: None
            yield alert, ack
        if skipped:
            print(f"imap: skipped {skipped} email(s) outside email.allowed_senders")
    finally:
        try:
            conn.logout()
        except Exception:
            pass
