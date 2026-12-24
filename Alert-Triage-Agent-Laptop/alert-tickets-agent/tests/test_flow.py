#!/usr/bin/env python3
"""End-to-end test of the Alert Triage Agent against the local mock servers.

Starts mock Jira + ServiceNow + Teams, then walks the whole lifecycle:

  1. first alert fires            -> new ticket in EVERY enabled tracker
  2. same alert fires again x2    -> comments added, no new tickets
  3. human closes the tickets     -> (admin action)
  4. same alert fires again       -> NEW ticket created; closed ticket untouched
  5. different alert fires        -> separate ticket
  6. [Resolved] email arrives     -> RESOLVED comment; auto-closes only with
                                    triage.auto_resolve_on_resolved: true
  7. that alert fires again       -> new ticket (resolved counts as closed)
  8. Teams cards                  -> one per creation
  9. tracker disabled in config   -> skipped cleanly
 10. comment rate limiting        -> duplicates suppressed; [Resolved] bypasses it
 11. fingerprinting               -> same rule+resource => same key
 12. description options          -> fingerprint / footer lines per triage
                                     config (org control, see renderers.py)

Run from the project root:  python tests/test_flow.py
"""

from __future__ import annotations

import datetime as dt
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import config as agent_config  # noqa: E402
from agent.config import ConfigError  # noqa: E402
from agent.dispatcher import Dispatcher  # noqa: E402
from agent.email_in import parse_eml_bytes  # noqa: E402
from agent.notify import make_notifier  # noqa: E402
from agent.state import StateStore  # noqa: E402
from agent.trackers import build_trackers  # noqa: E402
from mock.gen_alert_emails import SUB_CPU, SUB_DISK, make_email  # noqa: E402

BASE = dt.datetime(2026, 12, 8, 10, 0, tzinfo=dt.timezone.utc)
PORT_JIRA, PORT_SNOW, PORT_TEAMS, PORT_SW = 5011, 5012, 5013, 5014
URL_JIRA = f"http://127.0.0.1:{PORT_JIRA}"
URL_SNOW = f"http://127.0.0.1:{PORT_SNOW}"
URL_TEAMS_BASE = f"http://127.0.0.1:{PORT_TEAMS}"
URL_TEAMS = f"{URL_TEAMS_BASE}/webhook"
URL_SW = f"http://127.0.0.1:{PORT_SW}"


# ----------------------------------------------------------------------
def alert(rule, res, rid, cond, state="fired", mins=0):
    t = (BASE + dt.timedelta(minutes=mins)).isoformat(timespec="seconds")
    raw = make_email(
        rule=rule, resource=res, resource_id=rid, condition=cond,
        severity="Sev 3", state=state, fired_time=t,
        # Message-IDs must be space-free (RFC): slugify the rule name or the
        # parser stops at the first space and every email would share one ID
        message_id=f"<test-{rule.replace(' ', '-')}-{res}-{state}-{mins}@monitor.azure.com>",
    )
    return parse_eml_bytes(raw)


def admin_get(url):
    return requests.get(url, timeout=5).json()


class Mocks:
    def __init__(self):
        self.procs = []

    def start(self):
        for script, port in (("mock/mock_jira.py", PORT_JIRA),
                             ("mock/mock_snow.py", PORT_SNOW),
                             ("mock/mock_solarwinds.py", PORT_SW),
                             ("mock/mock_teams.py", PORT_TEAMS)):
            self.procs.append(subprocess.Popen(
                [sys.executable, str(ROOT / script), "--port", str(port)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        deadline = time.time() + 15
        for url in (f"{URL_JIRA}/_admin/tickets", f"{URL_SNOW}/_admin/tickets",
                    f"{URL_SW}/_admin/tickets", f"{URL_TEAMS_BASE}/_admin/cards"):
            while True:
                try:
                    requests.get(url, timeout=2)
                    break
                except requests.ConnectionError:
                    if time.time() > deadline:
                        raise RuntimeError(f"mock did not start: {url}")
                    time.sleep(0.2)

    def stop(self):
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            p.wait(timeout=5)

    def reset_all(self):
        for url in (f"{URL_JIRA}/_admin/reset", f"{URL_SNOW}/_admin/reset",
                    f"{URL_SW}/_admin/reset", f"{URL_TEAMS_BASE}/_admin/reset"):
            requests.post(url, timeout=5)

    def jira_tickets(self):
        return admin_get(f"{URL_JIRA}/_admin/tickets")["tickets"]

    def snow_tickets(self):
        return admin_get(f"{URL_SNOW}/_admin/tickets")["tickets"]

    def sw_tickets(self):
        return admin_get(f"{URL_SW}/_admin/tickets")["tickets"]

    def teams_count(self):
        return admin_get(f"{URL_TEAMS_BASE}/_admin/cards")["count"]

    def close_jira(self, key, status="Closed"):
        requests.post(f"{URL_JIRA}/_admin/transition",
                      json={"key": key, "status": status}, timeout=5)

    def set_snow_state(self, sys_id, state):
        requests.post(f"{URL_SNOW}/_admin/set_state",
                      json={"sys_id": sys_id, "state": state}, timeout=5)


def make_dispatcher(tmp: Path, *, jira=True, snow=True, solarwinds=True,
                    min_comment_interval=0, auto_resolve=False, triage_extra=None):
    cfg_raw = {
        "email": {"source": "spool", "spool_dir": str(tmp / "spool"),
                  "processed_dir": str(tmp / "spool" / "processed")},
        "fingerprint": {"mode": "smart"},
        "triage": {"min_comment_interval_minutes": min_comment_interval,
                   "auto_resolve_on_resolved": auto_resolve,
                   **(triage_extra or {})},
        "trackers": {
            "jira": {"enabled": jira, "url": URL_JIRA, "user": "admin", "token": "admin",
                     "project_key": "ALERT", "issue_type": "Incident"},
            "servicenow": {"enabled": snow, "url": URL_SNOW, "user": "admin",
                           "password": "admin", "table": "incident",
                           "comment_field": "work_notes", "resolve_state": "6"},
            "solarwinds": {"enabled": solarwinds, "url": URL_SW, "token": "admin",
                           "priority": "High"},
        },
        "state": {"db_path": str(tmp / f"state-{abs(hash(tmp)) % 100000}.db")},
        "notify": {"teams_webhook_url": URL_TEAMS},
        "log_level": "WARNING",
    }
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_raw), encoding="utf-8")
    cfg = agent_config.load(str(cfg_path))
    store = StateStore(cfg["state"]["db_path"])
    trackers = build_trackers(cfg)
    return Dispatcher(cfg, store, trackers, notifier=make_notifier(cfg))


CPU = dict(rule="High CPU utilization", res="VM-WEB-01", rid=SUB_CPU,
           cond="Percentage CPU GreaterThan 90")
DISK = dict(rule="Low disk space", res="VM-DB-01", rid=SUB_DISK,
            cond="OS Disk Free Space Percentage LessThan 10")


def run_main_flow(check, mocks: Mocks):
    mocks.reset_all()
    tmp = Path(tempfile.mkdtemp(prefix="agent-main-"))
    disp = make_dispatcher(tmp, min_comment_interval=0, auto_resolve=True)

    # 1) first alert -> tickets created everywhere
    r1 = disp.process(alert(mins=0, **CPU))
    jt, st = mocks.jira_tickets(), mocks.snow_tickets()
    sw = mocks.sw_tickets()
    j1 = next(iter(jt))
    s1 = next(iter(st))
    check("create on 1st alert (Jira)",
          len(jt) == 1 and r1["results"]["jira"]["action"] == "created",
          f"tickets={list(jt)} results={r1['results']}")
    check("create on 1st alert (ServiceNow)",
          len(st) == 1 and r1["results"]["servicenow"]["action"] == "created"
          and len(sw) == 1 and r1["results"]["solarwinds"]["action"] == "created",
          f"tickets={list(st)} sw={list(sw)}")
    fp_cpu = r1["fingerprint"]
    check("jira ticket contains fingerprint in description",
          fp_cpu in jt[j1]["description"] and fp_cpu in sw[next(iter(sw))]["description"],
          f"fp={fp_cpu}")
    cross_j = [c for c in jt[j1]["comments"] if "ServiceNow" in c]
    cross_s = [c for c in st[s1]["work_notes_log"] if "Jira" in c]
    check("tickets cross-linked", len(cross_j) == 1 and len(cross_s) == 1,
          f"jira_cross={cross_j} snow_cross={cross_s}")
    check("teams card on creation", mocks.teams_count() == 1,
          f"cards={mocks.teams_count()}")

    # 2) duplicates -> comments, no new tickets
    r2 = disp.process(alert(mins=5, **CPU))
    r3 = disp.process(alert(mins=10, **CPU))
    jt = mocks.jira_tickets()
    st = mocks.snow_tickets()
    check("duplicates: no new tickets",
          len(jt) == 1 and len(st) == 1
          and r2["results"]["jira"]["action"] == "commented"
          and r3["results"]["servicenow"]["action"] == "commented",
          f"jira={len(jt)} snow={len(st)} r2={r2['results']} r3={r3['results']}")
    check("duplicate comments appended (Jira)",
          len(jt[j1]["comments"]) == 3,
          f"comments={[c[:60] for c in jt[j1]['comments']]}")
    check("duplicate comments appended (ServiceNow)",
          len(st[s1]["work_notes_log"]) == 3,
          f"notes={[c[:60] for c in st[s1]['work_notes_log']]}")
    check("occurrence counter increments",
          r3["results"]["jira"]["occurrence"] == 3, f"r3={r3['results']['jira']}")

    # 3) human closes both tickets
    mocks.close_jira(j1, "Closed")
    mocks.set_snow_state(s1, "7")
    jt, st = mocks.jira_tickets(), mocks.snow_tickets()
    check("tickets closed in mocks",
          jt[j1]["status"] == "Closed" and st[s1]["state"] == "7",
          f"jira={jt[j1]['status']} snow={st[s1]['state']}")

    # 4) recurrence -> new ticket, closed ticket untouched
    r4 = disp.process(alert(mins=30, **CPU))
    jt = mocks.jira_tickets()
    st = mocks.snow_tickets()
    j2 = next(k for k in jt if k != j1)
    s2 = next(k for k in st if k != s1)
    check("recurrence creates NEW ticket (Jira)",
          len(jt) == 2 and r4["results"]["jira"]["action"] == "recreated"
          and r4["results"]["jira"]["previous"] == j1,
          f"tickets={list(jt)} r4={r4['results']['jira']}")
    check("recurrence creates NEW ticket (ServiceNow)",
          len(st) == 2 and r4["results"]["servicenow"]["action"] == "recreated",
          f"tickets={list(st)}")
    check("NO comment added to closed ticket (Jira)",
          len(jt[j1]["comments"]) == 3,
          f"closed ticket comments={len(jt[j1]['comments'])}")
    check("NO comment added to closed ticket (ServiceNow)",
          len(st[s1]["work_notes_log"]) == 3,
          f"closed ticket notes={len(st[s1]['work_notes_log'])}")
    check("new ticket references the closed one",
          j1 in jt[j2]["description"] and st[s1]["number"] in st[s2]["description"],
          f"jira_desc_has_old={j1 in jt[j2]['description']} "
          f"snow_desc_has_old={st[s1]['number'] in st[s2]['description']}")

    # 5) different alert -> own ticket
    r5 = disp.process(alert(mins=45, **DISK))
    jt = mocks.jira_tickets()
    st = mocks.snow_tickets()
    sw = mocks.sw_tickets()
    j3 = next(k for k in jt if k not in (j1, j2))
    s3 = next(k for k in st if k not in (s1, s2))
    check("different alert -> separate ticket",
          len(jt) == 3 and len(st) == 3 and len(sw) == 2
          and r5["results"]["jira"]["action"] == "created",
          f"jira={list(jt)} snow={list(st)} sw={list(sw)}")

    # 6) [Resolved] email -> auto-resolve open ticket
    r6 = disp.process(alert(state="resolved", mins=60, **DISK))
    jt = mocks.jira_tickets()
    st = mocks.snow_tickets()
    check("resolved email auto-resolves (Jira -> Resolved)",
          r6["results"]["jira"]["action"] == "auto_resolved"
          and jt[j3]["status"] == "Resolved", f"status={jt[j3]['status']}")
    check("resolved email auto-resolves (ServiceNow -> state 6)",
          r6["results"]["servicenow"]["action"] == "auto_resolved"
          and st[s3]["state"] == "6"
          and r6["results"]["solarwinds"]["action"] == "auto_resolved",
          f"state={st[s3]['state']} sw={r6['results']['solarwinds']}")

    # 7) same alert fires again -> new ticket again (state row was archived on
    #    auto-resolve, so the agent reports 'created' but still references the
    #    previous ticket from history)
    r7 = disp.process(alert(mins=75, **DISK))
    jt = mocks.jira_tickets()
    j4 = next(k for k in jt if k not in (j1, j2, j3))
    check("alert after auto-resolve -> new ticket",
          len(jt) == 4 and r7["results"]["jira"]["action"] in ("created", "recreated")
          and j3 in jt[j4]["description"] and jt[j3]["status"] == "Resolved"
          and "Related tickets for this same alert" in jt[j4]["description"],
          f"tickets={list(jt)} r7={r7['results']['jira']}")

    # 8) one Teams card per creation (steps 1, 4, 5, 7)
    check("teams cards == number of creations", mocks.teams_count() == 4,
          f"cards={mocks.teams_count()}")
    return tmp


def run_disabled_tracker(check, mocks: Mocks):
    tmp = Path(tempfile.mkdtemp(prefix="agent-disabled-"))
    before_j, before_s = len(mocks.jira_tickets()), len(mocks.snow_tickets())
    disp = make_dispatcher(tmp, snow=False, solarwinds=False)   # defaults: auto_resolve OFF, Message-ID dedup ON
    keys_before = set(mocks.jira_tickets())
    a = alert(mins=90, **CPU)
    disp.process(a)
    after_j, after_s = len(mocks.jira_tickets()), len(mocks.snow_tickets())
    # [Resolved] email on the still-open ticket -> comment only (default), ticket NOT closed
    r_res = disp.process(alert(state="resolved", mins=95, **CPU))
    jkey = next(k for k in mocks.jira_tickets() if k not in keys_before)
    jt = mocks.jira_tickets()
    r_dup = disp.process(a)   # same email -> same Message-ID -> one processing pass only
    check("disabled tracker skipped; resolved email comments without closing (default); Message-ID dedup",
          after_j == before_j + 1 and after_s == before_s
          and r_res["results"]["jira"]["action"] == "commented"
          and "RESOLVED" in jt[jkey]["comments"][-1] and jt[jkey]["status"] != "Resolved"
          and r_dup["results"] == {},
          f"r_res={r_res['results']} r_dup={r_dup['results']} "
          f"status={jt[jkey]['status']} last={jt[jkey]['comments'][-1][:60]}")


def run_rate_limit(check, mocks: Mocks):
    tmp = Path(tempfile.mkdtemp(prefix="agent-rate-"))
    disp = make_dispatcher(tmp, snow=False, solarwinds=False, min_comment_interval=60)
    keys_before = set(mocks.jira_tickets())
    disp.process(alert(mins=0, **CPU))
    key = next(k for k in mocks.jira_tickets() if k not in keys_before)
    disp.process(alert(mins=5, **CPU))   # first duplicate -> commented
    disp.process(alert(mins=7, **CPU))   # within 60 min -> suppressed
    r_res = disp.process(alert(state="resolved", mins=8, **CPU))  # bypasses the limiter
    ticket = mocks.jira_tickets()[key]
    check("rate limiter suppresses burst duplicates; [Resolved] bypasses it",
          len(mocks.jira_tickets()) == len(keys_before) + 1
          and len(ticket["comments"]) == 2
          and "RESOLVED" in ticket["comments"][-1]
          and r_res["results"]["jira"]["action"] == "commented",
          f"comments={len(ticket['comments'])} r_res={r_res['results']}")


def run_fingerprint_checks(check):
    from agent.alert import fingerprint
    a1 = alert(mins=0, **CPU)
    a2 = alert(mins=200, **CPU)
    a3 = alert(mins=0, **DISK)
    check("same rule+resource -> same fingerprint",
          fingerprint(a1) == fingerprint(a2), f"{fingerprint(a1)} vs {fingerprint(a2)}")
    check("different resource -> different fingerprint",
          fingerprint(a1) != fingerprint(a3), f"{fingerprint(a1)} vs {fingerprint(a3)}")
    check("fired and resolved share a fingerprint (same incident)",
          fingerprint(a1) == fingerprint(alert(state="resolved", **CPU)),
          "resolved email must match the open incident")
    try:
        from_dict_bad = {"trackers": {"jira": {"enabled": False},
                                      "servicenow": {"enabled": False}}}
        agent_config.from_dict(from_dict_bad)
        check("config validation rejects no-tracker config", False, "no error raised")
    except ConfigError:
        check("config validation rejects no-tracker config", True, "ConfigError raised")


def run_description_opts(check, mocks: Mocks):
    """Org control via triage options: hide the technical description lines
    and/or replace the 'managed by' footer with the org's own text.
    Dedup must NOT depend on any of it (state DB + live status checks)."""
    org_footer = "Escalation policy: respond within 15 minutes. Owned by the NOC."

    # positive control: defaults show the fingerprint line and the agent footer
    tmp_def = Path(tempfile.mkdtemp(prefix="agent-desc-def-"))
    d1 = make_dispatcher(tmp_def)
    keys = set(mocks.jira_tickets())
    ra = d1.process(alert(mins=0, **CPU))
    j_def = next(k for k in mocks.jira_tickets() if k not in keys)
    desc = mocks.jira_tickets()[j_def]["description"]
    fp = ra["fingerprint"]
    check("description defaults: fingerprint line + agent footer present",
          fp in desc and "managed by the Alert Triage Agent" in desc,
          f"fp_in={fp in desc} footer_in={'managed by the Alert Triage Agent' in desc}")

    # org variant: everything technical hidden, custom footer instead
    tmp_org = Path(tempfile.mkdtemp(prefix="agent-desc-org-"))
    d2 = make_dispatcher(tmp_org, triage_extra={
        "show_fingerprint": False,
        "show_previous_ticket": False,
        "show_related_tickets": False,
        "description_footer": org_footer,
    })
    keys2 = set(mocks.jira_tickets())
    d2.process(alert(mins=0, **CPU))          # create (fp same as ra's)
    j_org = next(k for k in mocks.jira_tickets() if k not in keys2)
    d2.process(alert(mins=5, **CPU))          # duplicate -> comment (dedup intact)
    mocks.close_jira(j_org, "Closed")
    keys3 = set(mocks.jira_tickets())
    r_rec = d2.process(alert(mins=30, **CPU))  # recurrence -> recreated ticket
    j_new = next(k for k in mocks.jira_tickets() if k not in keys3)
    d_org = mocks.jira_tickets()[j_org]["description"]
    d_new = mocks.jira_tickets()[j_new]["description"]
    check("org opts: fingerprint/previous/related lines + agent footer hidden",
          fp not in d_org and fp not in d_new
          and "Previous ticket" not in d_new
          and "Related tickets for this same alert" not in d_new
          and "managed by the Alert Triage Agent" not in d_org
          and "managed by the Alert Triage Agent" not in d_new,
          f"rec_action={r_rec['results']['jira']['action']} prev={j_org} "
          f"d_new[:200]={d_new[:200]}")
    check("org opts: custom org footer rendered instead",
          org_footer in d_org and org_footer in d_new
          and r_rec["results"]["jira"]["action"] == "recreated",
          f"d_org_tail={d_org[-120:]!r}")


def main() -> int:
    checks: list[tuple[str, bool, str]] = []

    def check(name, cond, detail=""):
        checks.append((name, bool(cond), str(detail)))
        print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if not cond else ""))

    mocks = Mocks()
    try:
        print("starting mock servers ...")
        mocks.start()
        run_main_flow(check, mocks)
        run_disabled_tracker(check, mocks)
        run_rate_limit(check, mocks)
        run_description_opts(check, mocks)
        mocks.reset_all()
        run_fingerprint_checks(check)
    finally:
        mocks.stop()

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\n{'=' * 60}\nRESULT: {passed}/{len(checks)} checks passed")
    if passed != len(checks):
        print("\nFailed checks:")
        for name, ok, detail in checks:
            if not ok:
                print(f"  - {name}: {detail}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
