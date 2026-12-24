"""CLI entrypoint.

  python -m agent.main --config config.yaml          # one poll pass
  python -m agent.main --config config.yaml --loop --interval 60
  python -m agent.main --config config.yaml --status # show handled tickets (offline)
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler

from . import config
from .dispatcher import Dispatcher
from .email_in import iter_alerts, sender_allowed
from .notify import make_notifier
from .state import StateStore
from .trackers import build_trackers


def setup_logging(cfg: dict) -> logging.Logger:
    level = getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    log_file = cfg.get("log_file")
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        # Rotated, size-capped file log: a years-long run cannot fill the disk
        # with logs (5 MB x 3 backups, oldest rolled away automatically).
        handlers.append(
            RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
        )
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    return logging.getLogger("agent")


def run_once(cfg: dict, dispatcher: Dispatcher, log: logging.Logger) -> int:
    """Process one batch of alerts. Returns number of alerts handled.

    Per-email crash isolation: an alert that raises (bad payload, API outage
    after retries) is counted and retried on the NEXT cycle — the rest of the
    batch still runs. ack() (mark read / move file) happens only after a
    successful pass, so no alert is ever silently lost."""
    email_cfg = cfg["email"]
    allowed = [str(a).strip() for a in email_cfg.get("allowed_senders", []) if str(a).strip()]
    t0 = time.monotonic()
    handled = failed = dead = 0
    for alert, ack in iter_alerts(email_cfg):
        if not sender_allowed(alert.sender, allowed):
            log.info(
                "skipping (sender not in email.allowed_senders): %s from %s",
                alert.subject,
                alert.sender or "(no From header)",
            )
            ack()
            continue
        log.info("processing: %s", alert.subject)
        try:
            outcome = dispatcher.process(alert)
        except Exception:
            log.exception("processing crashed for: %s", alert.subject)
            failed += 1
            dead += _strike_out(dispatcher.store, alert, log, ack)
            continue
        if outcome.get("had_error"):
            failed += 1
            dead += _strike_out(dispatcher.store, alert, log, ack)
            continue
        dispatcher.store.clear_failure(alert.message_id)
        ack()
        handled += 1
        for tracker, res in outcome["results"].items():
            log.info(
                "  -> %-10s %-13s %s",
                tracker,
                res.get("action"),
                res.get("ticket") or res.get("error", ""),
            )
    if handled or failed:
        log.info(
            "cycle done in %.1fs: %d handled, %d failed (auto-retried next cycle), state: %s",
            time.monotonic() - t0, handled, failed, dispatcher.store.report(),
        )
    return handled


def _strike_out(store: StateStore, alert, log: logging.Logger, ack) -> int:
    """Count a failed attempt; dead-letter after 3 strikes so one permanently
    broken email cannot retry forever. Returns 1 if now dead-lettered."""
    attempts = store.remember_failure(alert.message_id)
    if attempts >= 3 and alert.message_id:
        log.critical(
            "DEAD-LETTER: %s failed %d times - giving up on this email (marked read "
            "so it stops retrying); fix the root cause, then re-send or mark unread",
            alert.subject, attempts,
        )
        ack()
        return 1
    return 0


def _maybe_prune(store: StateStore, cfg: dict, log: logging.Logger, last_day: str | None) -> str:
    """Prune bookkeeping rows older than state.retention_days, once per day."""
    today = dt.date.today().isoformat()
    if last_day == today:
        return last_day
    days = int(cfg.get("state", {}).get("retention_days", 90))
    pruned = store.prune(days)
    if any(pruned.values()):
        log.info("state pruned (> %d days): %s row(s) removed", days, pruned)
    return today


def _print_status(store: StateStore) -> None:
    """Cross-verify: dump everything the agent has recorded. Reads the local
    state DB only - no email, no network, no API credentials needed."""
    open_rows = store.rows()
    hist = store.history()
    print(f"agent status — {len(open_rows)} open ticket row(s), {len(hist)} archived")
    if open_rows:
        print("\nOpen tickets (one row per fingerprint per tracker):")
        for r in open_rows:
            extra = f"  reopened_from={r['reopened_from']}" if r["reopened_from"] else ""
            print(
                f"  [{r['tracker']}] {r['ticket_number']}  status={r['status']}  "
                f"occurrences={r['occurrences']}  last_seen={r['last_seen']}{extra}"
            )
    else:
        print("\nNo open tickets. A successful first run creates them; closed ones move to history.")
    if hist:
        print("\nArchived tickets (closed / resolved / replaced by a recurrence):")
        for r in hist:
            print(
                f"  [{r['tracker']}] {r['ticket_number']}  occurrences={r['occurrences']}  "
                f"archived={r['archived_at']}  reason={r['reason']}"
            )
    print("\nThis reads the local state DB only - no API calls were made.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Alert Triage Agent")
    parser.add_argument("--config", required=True, help="path to config.yaml")
    parser.add_argument("--once", action="store_true", help="one poll pass (default)")
    parser.add_argument("--loop", action="store_true", help="poll forever")
    parser.add_argument("--interval", type=int, default=60, help="poll seconds (with --loop)")
    parser.add_argument("--status", action="store_true",
                        help="show recorded tickets (open + history) from the state DB and exit")
    args = parser.parse_args(argv)

    cfg = config.load(args.config)
    if args.status:
        _print_status(StateStore(cfg["state"]["db_path"]))
        return 0
    log = setup_logging(cfg)
    store = StateStore(cfg["state"]["db_path"])
    trackers = build_trackers(cfg)
    dispatcher = Dispatcher(cfg, store, trackers, notifier=make_notifier(cfg, log), log=log)
    log.info("agent started — trackers: %s", ", ".join(trackers))

    if args.loop:
        log.info("polling every %ds — Ctrl+C to stop", args.interval)
        streak = 0
        last_prune = None
        while True:
            try:
                n = run_once(cfg, dispatcher, log)
                streak = 0
                last_prune = _maybe_prune(store, cfg, log, last_prune)
                if n == 0:
                    time.sleep(args.interval)
                # Keep draining a storm at full speed: only pause when the
                # batch was small enough to leave work for the interval.
                elif n >= int(cfg.get("email", {}).get("max_emails", 50) or 50):
                    continue  # more mail waiting - poll again immediately
                else:
                    time.sleep(args.interval)
            except KeyboardInterrupt:
                log.info("stopped by user")
                return 0
            except Exception:
                # Exponential backoff on repeated broken cycles (API outage,
                # network down): 1x -> 2x -> 4x ... capped at 10x the interval.
                # The service never exits; systemd's Restart=always is the
                # outermost safety net for anything that somehow kills the VM.
                streak += 1
                delay = min(args.interval * (2 ** min(streak, 4)), args.interval * 10)
                log.exception("poll pass failed — sleeping %ds before retry", delay)
                time.sleep(delay)
    else:
        run_once(cfg, dispatcher, log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
