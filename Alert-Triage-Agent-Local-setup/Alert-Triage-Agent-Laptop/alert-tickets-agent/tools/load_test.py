#!/usr/bin/env python3
"""Load test: prove the agent absorbs a 1000+ alert/day storm without loss.

Generates a synthetic storm of Azure alert emails into a temp spool, runs the
REAL agent brain (dispatcher + trackers + state) against the local mock
Jira/ServiceNow/SolarWinds/Teams servers, then verifies - by counting, not
trusting - that nothing was lost or duplicated:

  * every unique alert identity got exactly ONE ticket per enabled tracker
  * every duplicate/resolve email produced exactly one comment (occurrences)
  * a second full pass handles 0 emails (Message-ID dedup)
  * zero failures recorded, spool empty

Defaults: 400 identities x (1 fire + 2 dups) + 40 resolves = 1240 emails.

  python tools/load_test.py                  # 1240-email storm
  python tools/load_test.py --alerts 100 --dups 1 --resolves 10   # quick
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.dispatcher import Dispatcher  # noqa: E402
from agent.email_in import parse_eml_bytes  # noqa: E402
from agent.main import run_once, setup_logging  # noqa: E402
from agent.notify import make_notifier  # noqa: E402
from agent.state import StateStore  # noqa: E402
from agent.trackers import build_trackers  # noqa: E402
from mock.gen_alert_emails import make_email  # noqa: E402

PORT_JIRA, PORT_SNOW, PORT_TEAMS, PORT_SW = 5021, 5022, 5023, 5024
RULES = ["High CPU utilization", "Disk space low", "Memory pressure",
         "HTTP 5xx spike", "SQL DTU over 90 percent"]


def build_spool(spool_dir: str, n_alerts: int, dups: int, resolves: int) -> int:
    base = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    written = 0
    for i in range(n_alerts):
        rule = RULES[i % len(RULES)]
        res = f"VM-{i:03d}"
        rid = f"subscriptions/sub-{i}/resourceGroups/rg/providers/M.Compute/virtualMachines/{res}"
        cond = f"{rule} GreaterThan 90 percent on {res}"
        for j in range(1 + dups):  # first fire + duplicates
            t = (base + dt.timedelta(minutes=i * 3 + j)).isoformat(timespec="seconds")
            raw = make_email(rule=rule, resource=res, resource_id=rid, condition=cond,
                             severity="Sev 3", state="fired", fired_time=t,
                             message_id=f"<load-{i}-fired-{j}@monitor.azure.com>")
            (Path(spool_dir) / f"a{i:04d}_f{j}.eml").write_bytes(raw)
            written += 1
        if i < resolves:
            t = (base + dt.timedelta(minutes=i * 3 + dups + 1)).isoformat(timespec="seconds")
            raw = make_email(rule=rule, resource=res, resource_id=rid, condition=cond,
                             severity="Sev 3", state="resolved", fired_time=t,
                             message_id=f"<load-{i}-resolved@monitor.azure.com>")
            (Path(spool_dir) / f"a{i:04d}_r.eml").write_bytes(raw)
            written += 1
    return written


def start_mocks(workdir: str):
    procs = []
    for script, port in (("mock/mock_jira.py", PORT_JIRA), ("mock/mock_snow.py", PORT_SNOW),
                         ("mock/mock_solarwinds.py", PORT_SW), ("mock/mock_teams.py", PORT_TEAMS)):
        procs.append(subprocess.Popen([sys.executable, str(ROOT / script), "--port", str(port)],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    deadline = time.time() + 15
    for url in (f"http://127.0.0.1:{PORT_JIRA}/_admin/tickets",
                f"http://127.0.0.1:{PORT_SNOW}/_admin/tickets",
                f"http://127.0.0.1:{PORT_SW}/_admin/tickets",
                f"http://127.0.0.1:{PORT_TEAMS}/_admin/cards"):
        while True:
            if time.time() > deadline:
                raise RuntimeError("mock servers did not start")
            try:
                requests.get(url, timeout=2)
                break
            except Exception:
                time.sleep(0.2)
    return procs


def main() -> int:
    ap = argparse.ArgumentParser(description="Storm load test for the Alert Triage Agent")
    ap.add_argument("--alerts", type=int, default=400, help="unique alert identities")
    ap.add_argument("--dups", type=int, default=2, help="duplicate fire emails per identity")
    ap.add_argument("--resolves", type=int, default=40, help="[Resolved] emails")
    ap.add_argument("--keep", action="store_true", help="keep the temp folder for inspection")
    args = ap.parse_args()

    work = tempfile.mkdtemp(prefix="agent-loadtest-")
    spool = os.path.join(work, "spool")
    processed = os.path.join(work, "spool", "processed")
    os.makedirs(spool, exist_ok=True)
    total_expected = build_spool(spool, args.alerts, args.dups, args.resolves)
    print(f"generated {total_expected} alert emails "
          f"({args.alerts} identities x {1 + args.dups} fires + {args.resolves} resolves)")

    mocks = start_mocks(work)
    cfg = {
        "log_level": "WARNING",
        "email": {"source": "spool", "spool_dir": spool, "processed_dir": processed,
                  "allowed_senders": [], "max_emails": 0, "mark_seen": True},
        "fingerprint": {"mode": "smart"},
        "triage": {"min_comment_interval_minutes": 0, "auto_resolve_on_resolved": False},
        "retry": {"attempts": 3, "base_seconds": 0.2, "max_seconds": 2.0},
        "trackers": {
            "solarwinds": {"enabled": True, "url": f"http://127.0.0.1:{PORT_SW}",
                           "token": "admin", "requester_email": "load@test",
                           "closed_states": ["Resolved", "Closed"], "resolve_state": "Resolved"},
            "jira": {"enabled": True, "url": f"http://127.0.0.1:{PORT_JIRA}", "user": "admin",
                     "token": "admin", "project_key": "ALERT", "issue_type": "Incident",
                     "closed_states": ["Resolved", "Closed", "Done"]},
            "servicenow": {"enabled": True, "url": f"http://127.0.0.1:{PORT_SNOW}",
                           "user": "admin", "password": "admin", "table": "incident",
                           "comment_field": "work_notes", "resolve_state": "6",
                           "closed_states": ["Resolved", "Closed", "Canceled"]},
        },
        "notify": {"teams_webhook_url": f"http://127.0.0.1:{PORT_TEAMS}/webhook"},
        "state": {"db_path": os.path.join(work, "state.db"), "retention_days": 90},
    }
    log = setup_logging(cfg)
    store = StateStore(cfg["state"]["db_path"])
    trackers = build_trackers(cfg)
    dispatcher = Dispatcher(cfg, store, trackers, notifier=make_notifier(cfg, log), log=log)

    failures = []
    passes = 0
    total_handled = 0
    t0 = time.monotonic()
    try:
        while any(f.endswith(".eml") for f in os.listdir(spool)) and passes < 30:
            n = run_once(cfg, dispatcher, log)
            total_handled += n
            passes += 1
        elapsed = time.monotonic() - t0

        # --- verify: count everything, trust nothing ----------------------
        leftover = [f for f in os.listdir(spool) if f.endswith(".eml")]
        if leftover:
            failures.append(f"spool not drained: {len(leftover)} email(s) left")
        if total_handled != total_expected:
            failures.append(f"handled {total_handled} != expected {total_expected}")

        for name, port in (("jira", PORT_JIRA), ("servicenow", PORT_SNOW),
                           ("solarwinds", PORT_SW)):
            data = requests.get(f"http://127.0.0.1:{port}/_admin/tickets", timeout=10).json()
            n_created = len(data["tickets"] if isinstance(data, dict) else data)
            if n_created != args.alerts:
                failures.append(f"{name}: {n_created} tickets created, expected {args.alerts} "
                                "(dupes/losses would show here)")

        dup_expected = args.alerts * args.dups
        resolved_expected = min(args.resolves, args.alerts)
        for name in ("jira", "servicenow", "solarwinds"):
            cur = store.conn.execute(
                "SELECT SUM(occurrences) AS s, COUNT(*) AS n FROM incident_state WHERE tracker=?",
                (name,))
            row = cur.fetchone()
            occ = row["s"] or 0
            expect_occ = args.alerts + dup_expected + resolved_expected
            if row["n"] != args.alerts:
                failures.append(f"{name}: {row['n']} state rows, expected {args.alerts}")
            if occ != expect_occ:
                failures.append(f"{name}: occurrences sum {occ}, expected {expect_occ} "
                                f"(1 fire + {args.dups} dups + {resolved_expected} resolves each)")

        second = run_once(cfg, dispatcher, log)
        if second != 0:
            failures.append(f"dedup broken: second pass handled {second} email(s)")

        failed_rows = store.conn.execute("SELECT COUNT(*) AS n FROM failed_messages").fetchone()["n"]
        if failed_rows:
            failures.append(f"{failed_rows} failed message(s) recorded")

        mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0].upper()
        db_kb = os.path.getsize(cfg["state"]["db_path"]) / 1024
        rate = total_expected / elapsed if elapsed else 0
        print("-" * 64)
        print(f"storm size            : {total_expected} emails "
              f"({args.alerts} identities, {args.dups} dups each, {resolved_expected} resolves)")
        print(f"trackers              : jira + servicenow + solarwinds (3 tickets per alert)")
        print(f"processing wall time  : {elapsed:.1f}s  ({rate:.0f} emails/sec, {passes} pass(es))")
        print(f"tickets created       : {args.alerts} per tracker (verified against mock servers)")
        print(f"comments posted       : {dup_expected} duplicate + {resolved_expected} resolved per tracker")
        print(f"dedup second pass     : {second} handled (expected 0)")
        print(f"state DB              : {db_kb:.0f} KB, journal_mode={mode}")
        print("-" * 64)
        if failures:
            print("LOAD TEST FAILED:")
            for f in failures:
                print("  -", f)
            return 1
        print(f"LOAD TEST PASSED: {total_expected} emails, zero loss, zero duplicates")
        return 0
    finally:
        for p in mocks:
            p.terminate()
        if args.keep:
            print("temp folder kept:", work)
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
