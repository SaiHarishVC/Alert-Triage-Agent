"""CLI entrypoint.

  python -m agent.main --config config.yaml          # one poll pass
  python -m agent.main --config config.yaml --loop --interval 60
  python -m agent.main --config config.yaml --status # show handled tickets (offline)
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

from . import config
from .dispatcher import Dispatcher
from .email_in import load_spool, move_processed, poll_imap, sender_allowed
from .notify import make_notifier
from .state import StateStore
from .trackers import build_trackers


def setup_logging(cfg: dict) -> logging.Logger:
    level = getattr(logging, str(cfg.get("log_level", "INFO")).upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    log_file = cfg.get("log_file")
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    return logging.getLogger("agent")


def run_once(cfg: dict, dispatcher: Dispatcher, log: logging.Logger) -> int:
    """Process one batch of alerts. Returns number of alerts handled."""
    email_cfg = cfg["email"]
    allowed = [str(a).strip() for a in email_cfg.get("allowed_senders", []) if str(a).strip()]
    if email_cfg["source"] == "imap":
        alerts = poll_imap(email_cfg)
        log.info("imap: fetched %d alert email(s)", len(alerts))
        items = [(None, a) for a in alerts]
    else:
        items = load_spool(email_cfg["spool_dir"])
        log.info("spool: found %d alert email(s)", len(items))

    handled = 0
    for path, alert in items:
        if not sender_allowed(alert.sender, allowed):
            log.info(
                "skipping (sender not in email.allowed_senders): %s from %s",
                alert.subject,
                alert.sender or "(no From header)",
            )
            if path and email_cfg.get("processed_dir"):
                move_processed(path, email_cfg["processed_dir"])
            continue
        log.info("processing: %s", alert.subject)
        outcome = dispatcher.process(alert)
        for tracker, res in outcome["results"].items():
            log.info(
                "  -> %-10s %-13s %s",
                tracker,
                res.get("action"),
                res.get("ticket") or res.get("error", ""),
            )
        handled += 1
        if path and email_cfg.get("processed_dir"):
            move_processed(path, email_cfg["processed_dir"])
    if handled:
        log.info("state: %s", dispatcher.store.report())
    return handled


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
        while True:
            try:
                run_once(cfg, dispatcher, log)
            except Exception:
                log.exception("poll pass failed")
            time.sleep(args.interval)
    else:
        run_once(cfg, dispatcher, log)
    return 0


if __name__ == "__main__":
    sys.exit(main())
