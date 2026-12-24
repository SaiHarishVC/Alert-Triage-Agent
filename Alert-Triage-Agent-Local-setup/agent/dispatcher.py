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
from .retry import with_retries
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
        retry_cfg = cfg.get("retry") or {}
        self._retry = dict(
            attempts=int(retry_cfg.get("attempts", 3)),
            base_seconds=float(retry_cfg.get("base_seconds", 1.0)),
            max_seconds=float(retry_cfg.get("max_seconds", 20.0)),
        )

    # ------------------------------------------------------------------
    def process(self, alert: Alert) -> dict:
        fp_mode = self.cfg.get("fingerprint", {}).get("mode", "smart")
        fp = fingerprint(alert, fp_mode)
        if alert.message_id and self.store.have_message_id(alert.message_id):
            # With email.imap.require_unseen: false the mailbox search also returns
            # mail a colleague already read - Message-ID dedup keeps every email
            # to exactly one processing pass.
            self.log.info("skipped: email already processed (Message-ID %.40s)", alert.message_id)
            return {"fingerprint": fp, "results": {}, "had_error": False}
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

        # An alert is only "done" when every enabled tracker handled it. If any
        # tracker errored (even after retries), the email is NOT remembered, so
        # the whole alert is retried on the next cycle - at-least-once with
        # Message-ID/fingerprint dedup keeps that duplicate-free. A tracker that
        # already succeeded just comments again (rate-limited) instead of
        # creating a second ticket.
        had_error = any(o.get("action") == "error" for o in results.values())
        if not had_error and alert.message_id:
            self.store.remember_message_id(alert.message_id)

        return {"fingerprint": fp, "results": results, "had_error": had_error}

    # ------------------------------------------------------------------
    def _handle(self, tracker, name: str, alert: Alert, fp: str) -> dict:
        row = self.store.get(fp, name)

        # 1) first time this alert identity is seen
        if row is None:
            prev = self.store.last_history(fp, name)
            ref = with_retries(
                lambda: tracker.create(
                    alert, fp, previous_ticket=(prev or {}).get("ticket_number"),
                    history_tickets=self._history_refs(fp, name),
                ),
                what=f"{name}: create ticket", log=self.log, **self._retry,
            )
            self.store.put(fp, name, ref["ticket_ref"], ref["ticket_number"])
            self.log.info("%s: created %s for %s", name, ref["ticket_number"], fp)
            return {"action": "created", "ticket": ref["ticket_number"],
                    "ticket_ref": ref["ticket_ref"]}

        # 2) ask the ticketing system for the authoritative status
        status = with_retries(
            lambda: tracker.get_status(row["ticket_ref"]),
            what=f"{name}: status check", log=self.log, **self._retry,
        )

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
            ref = with_retries(
                lambda: tracker.create(
                    alert, fp, previous_ticket=row["ticket_number"], recurrence=True,
                    history_tickets=self._history_refs(fp, name),
                ),
                what=f"{name}: create recurrence ticket", log=self.log, **self._retry,
            )
            self.store.archive(fp, name, reason="previous ticket closed; recurrence opened new ticket")
            self.store.put(fp, name, ref["ticket_ref"], ref["ticket_number"],
                           reopened_from=row["ticket_number"])
            self.log.info("%s: ticket %s was closed -> created %s",
                          name, row["ticket_number"], ref["ticket_number"])
            return {"action": "recreated", "ticket": ref["ticket_number"],
                    "ticket_ref": ref["ticket_ref"], "previous": row["ticket_number"]}

        # 4) open ticket + [Resolved] email -> RESOLVED comment. NEVER rate
        #    limited: the resolution is the last word on the incident and a
        #    burst of duplicates must not swallow it.
        occurrences = row["occurrences"] + 1
        if alert.state == "resolved":
            with_retries(
                lambda: tracker.add_comment(
                    row["ticket_ref"], _resolved_comment(alert, self._auto_resolve_enabled())
                ),
                what=f"{name}: resolved comment", log=self.log, **self._retry,
            )
            if self._auto_resolve_enabled():
                with_retries(
                    lambda: tracker.transition_to_closed(row["ticket_ref"]),
                    what=f"{name}: auto-resolve transition", log=self.log, **self._retry,
                )
                self.store.archive(fp, name, reason="azure reported alert resolved")
                self.log.info("%s: auto-resolved %s", name, row["ticket_number"])
                return {"action": "auto_resolved", "ticket": row["ticket_number"]}
            self.store.bump(fp, name, occurrences=occurrences,
                            last_comment_at=now_iso(), comment=True)
            self.log.info("%s: posted RESOLVED comment on %s (occurrence #%d) - ticket left open",
                          name, row["ticket_number"], occurrences)
            return {"action": "commented", "ticket": row["ticket_number"],
                    "occurrence": occurrences}

        # 5) open ticket + duplicate fire -> comment (rate limited)
        if not self._comment_allowed(row):
            self.store.bump(fp, name, occurrences=occurrences)
            self.log.info("%s: suppressed (rate limit) on %s (occurrence #%d)",
                          name, row["ticket_number"], occurrences)
            return {"action": "suppressed", "ticket": row["ticket_number"],
                    "occurrence": occurrences}

        with_retries(
            lambda: tracker.add_comment(
                row["ticket_ref"], _duplicate_comment(alert, fp, occurrences)
            ),
            what=f"{name}: duplicate comment", log=self.log, **self._retry,
        )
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

    def _history_refs(self, fp: str, name: str, limit: int = 5) -> list[str]:
        """Ticket numbers of prior archived tickets for this same alert —
        rendered into new tickets so related work is one glance away."""
        return [r["ticket_number"] for r in self.store.history_for(fp, name, limit=limit)]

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
                with_retries(
                    lambda t=tracker, r=created[name]["ticket_ref"], o=others: t.add_comment(
                        r, f"Cross-linked {o} for the same alert."
                    ),
                    what=f"{name}: cross-link comment", log=self.log, **self._retry,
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
