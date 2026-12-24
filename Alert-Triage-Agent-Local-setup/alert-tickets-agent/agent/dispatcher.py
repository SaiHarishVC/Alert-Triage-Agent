"""The triage brain.

For every parsed alert and every enabled tracker decide:
  - no ticket yet                    -> CREATE a new ticket
  - ticket open (checked live)       -> append a COMMENT (rate-limited, no spam)
  - ticket closed/resolved (live)    -> CREATE a NEW ticket (never touch the closed one)
  - `[Resolved]` email on open alert -> post a RESOLVED comment; the ticket stays OPEN
                                       unless triage.auto_resolve_on_resolved: true
Every email is processed at most once (Message-ID dedup), so it does not matter
whether a colleague already read it in the mailbox (email.imap.require_unseen).

Both trackers are processed independently, so you can enable Jira, ServiceNow
or both; newly created tickets are cross-linked with a comment.
"""

from __future__ import annotations

import datetime as dt
import logging

from .alert import Alert, fingerprint
from .state import StateStore, now_iso


class Dispatcher:
    def __init__(
        self,
        cfg: dict,
        store: StateStore,
        trackers: dict,  # name -> TicketTracker
        notifier=None,   # callable(alert, fp, created) for Teams cards, optional
        log: logging.Logger | None = None,
    ):
        self.cfg = cfg
        self.store = store
        self.trackers = trackers
        self.notifier = notifier
        self.log = log or logging.getLogger("agent")

    # ------------------------------------------------------------------
    def process(self, alert: Alert) -> dict:
        fp_mode = self.cfg.get("fingerprint", {}).get("mode", "smart")
        fp = fingerprint(alert, fp_mode)
        if alert.message_id and self.store.have_message_id(alert.message_id):
            # With email.imap.require_unseen: false the mailbox search also returns
            # mail a colleague already read - Message-ID dedup keeps every email
            # to exactly one processing pass.
            self.log.info("skipped: email already processed (Message-ID %.40s)", alert.message_id)
            return {"fingerprint": fp, "results": {}}
        results: dict[str, dict] = {}
        created: dict[str, dict] = {}

        for name, tracker in self.trackers.items():
            try:
                outcome = self._handle(tracker, name, alert, fp)
            except Exception as exc:  # keep other tracker working
                self.log.exception("%s: failed handling alert %s", name, fp)
                outcome = {"action": "error", "error": str(exc)}
            results[name] = outcome
            if outcome.get("action") in ("created", "recreated"):
                created[name] = outcome

        self._crosslink(created)
        if created and self.notifier:
            try:
                self.notifier(alert, fp, created)
            except Exception:
                self.log.exception("teams notification failed")

        if alert.message_id:
            self.store.remember_message_id(alert.message_id)

        return {"fingerprint": fp, "results": results}

    # ------------------------------------------------------------------
    def _handle(self, tracker, name: str, alert: Alert, fp: str) -> dict:
        row = self.store.get(fp, name)

        # 1) first time this alert identity is seen
        if row is None:
            prev = self.store.last_history(fp, name)
            ref = tracker.create(alert, fp, previous_ticket=(prev or {}).get("ticket_number"))
            self.store.put(fp, name, ref["ticket_ref"], ref["ticket_number"])
            self.log.info("%s: created %s for %s", name, ref["ticket_number"], fp)
            return {"action": "created", "ticket": ref["ticket_number"],
                    "ticket_ref": ref["ticket_ref"]}

        # 2) ask the ticketing system for the authoritative status
        status = tracker.get_status(row["ticket_ref"])

        # 3) closed/resolved ticket -> recurrence: new ticket for NEW fires,
        #    never comment on the closed one. A [Resolved] email that arrives
        #    after the ticket is already closed needs no new ticket at all -
        #    just archive the row so the next fire starts fresh.
        if status == "closed":
            if alert.state == "resolved":
                self.store.archive(fp, name, reason="alert resolved; ticket already closed")
                self.log.info(
                    "%s: alert was resolved but ticket %s was already closed - nothing to do",
                    name, row["ticket_number"],
                )
                return {"action": "already_closed", "ticket": row["ticket_number"]}
            ref = tracker.create(
                alert, fp, previous_ticket=row["ticket_number"], recurrence=True
            )
            self.store.archive(fp, name, reason="previous ticket closed; recurrence opened new ticket")
            self.store.put(fp, name, ref["ticket_ref"], ref["ticket_number"],
                           reopened_from=row["ticket_number"])
            self.log.info("%s: ticket %s was closed -> created %s",
                          name, row["ticket_number"], ref["ticket_number"])
            return {"action": "recreated", "ticket": ref["ticket_number"],
                    "ticket_ref": ref["ticket_ref"], "previous": row["ticket_number"]}

        # 4) open ticket + duplicate fire or [Resolved] email -> comment (rate limited)
        occurrences = row["occurrences"] + 1
        if not self._comment_allowed(row):
            self.store.bump(fp, name, occurrences=occurrences)
            self.log.info("%s: suppressed (rate limit) on %s (occurrence #%d)",
                          name, row["ticket_number"], occurrences)
            return {"action": "suppressed", "ticket": row["ticket_number"],
                    "occurrence": occurrences}

        if alert.state == "resolved":
            tracker.add_comment(row["ticket_ref"], _resolved_comment(alert, self._auto_resolve_enabled()))
            if self._auto_resolve_enabled():
                tracker.transition_to_closed(row["ticket_ref"])
                self.store.archive(fp, name, reason="azure reported alert resolved")
                self.log.info("%s: auto-resolved %s", name, row["ticket_number"])
                return {"action": "auto_resolved", "ticket": row["ticket_number"]}
            self.store.bump(fp, name, occurrences=occurrences,
                            last_comment_at=now_iso(), comment=True)
            self.log.info("%s: posted RESOLVED comment on %s (occurrence #%d) - ticket left open",
                          name, row["ticket_number"], occurrences)
            return {"action": "commented", "ticket": row["ticket_number"],
                    "occurrence": occurrences}

        tracker.add_comment(row["ticket_ref"], _duplicate_comment(alert, fp, occurrences))
        self.store.bump(fp, name, occurrences=occurrences, last_comment_at=now_iso(), comment=True)
        self.log.info("%s: commented on %s (occurrence #%d)",
                      name, row["ticket_number"], occurrences)
        return {"action": "commented", "ticket": row["ticket_number"],
                "occurrence": occurrences}

    # ------------------------------------------------------------------
    def _auto_resolve_enabled(self) -> bool:
        """[Resolved] email closes the ticket automatically? Off by default: the
        agent only annotates, a human keeps the closure decision."""
        return bool(self.cfg.get("triage", {}).get("auto_resolve_on_resolved", False))

    # ------------------------------------------------------------------
    def _comment_allowed(self, row: dict) -> bool:
        minutes = int(self.cfg.get("triage", {}).get("min_comment_interval_minutes", 10))
        if minutes <= 0 or not row.get("last_comment_at"):
            return True
        last = dt.datetime.fromisoformat(row["last_comment_at"])
        return dt.datetime.now(dt.timezone.utc) - last >= dt.timedelta(minutes=minutes)

    def _crosslink(self, created: dict) -> None:
        """When both trackers created a ticket for the same alert, link them."""
        if len(created) < 2:
            return
        display = {"jira": "Jira", "servicenow": "ServiceNow"}
        for name, tracker in self.trackers.items():
            if name not in created:
                continue
            others = ", ".join(
                f"{display.get(n, n)} ticket {o['ticket']}"
                for n, o in created.items() if n != name
            )
            try:
                tracker.add_comment(
                    created[name]["ticket_ref"], f"Cross-linked {others} for the same alert."
                )
            except Exception:
                self.log.exception("%s: cross-link comment failed", name)


# ----------------------------------------------------------------------
def _duplicate_comment(alert: Alert, fp: str, occurrence: int) -> str:
    lines = [
        f"Azure alert re-fired — occurrence #{occurrence} "
        f"({(alert.fired_time or now_iso())}).",
        f"Rule: {alert.rule_name or '-'} | Resource: {alert.resource or '-'} | "
        f"Severity: {alert.severity or '-'}",
    ]
    if alert.condition:
        lines.append(f"Condition: {alert.condition}")
    if alert.description:
        lines.append(f"Details: {alert.description}")
    lines.append(f"Fingerprint: {fp} (deduplicated by Alert Triage Agent)")
    return "\n".join(lines)


def _resolved_comment(alert: Alert, closing: bool) -> str:
    tail = (
        "The ticket is closed automatically."
        if closing
        else "The ticket stays open for a human to verify and close (the agent does not close tickets)."
    )
    return (
        "Azure Monitor reported the alert RESOLVED"
        + (f" at {alert.fired_time}" if alert.fired_time else "")
        + ". " + tail
    )
