#!/usr/bin/env python3
"""Smoke test for agent.api (the Foundry-facing HTTP wrapper).

Starts a mock Jira + the API server, then checks /health, POST /triage,
API-key enforcement and POST /triage/email. Run from the repo root:
    python verify_api.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

PORT_API, PORT_JIRA = 5090, 5021
KEY = "smoke-test-key"

ok = True


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    print(("PASS  " if cond else "FAIL  ") + name + (f"  {detail}" if detail else ""))
    ok = ok and cond


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="agent-api-"))
    mock = subprocess.Popen(
        [sys.executable, str(ROOT / "mock/mock_jira.py"), "--port", str(PORT_JIRA)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cfg = {
        "email": {"source": "spool", "spool_dir": str(tmp / "spool"),
                  "processed_dir": str(tmp / "spool" / "processed")},
        "fingerprint": {"mode": "smart"},
        "triage": {"min_comment_interval_minutes": 0, "auto_resolve_on_resolved": False},
        "trackers": {"jira": {"enabled": True, "url": f"http://127.0.0.1:{PORT_JIRA}",
                              "user": "admin", "token": "admin", "project_key": "ALERT",
                              "issue_type": "Incident"}},
        "state": {"db_path": str(tmp / "state.db")},
        "log_level": "WARNING",
    }
    cfg_path = tmp / "config.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

    env = dict(os.environ, AGENT_API_KEY=KEY)
    api = subprocess.Popen(
        [sys.executable, "-m", "agent.api", "--config", str(cfg_path),
         "--port", str(PORT_API)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{PORT_API}"
    try:
        deadline = time.time() + 15
        while True:
            try:
                requests.get(f"{base}/health", timeout=2,
                             headers={"X-API-Key": KEY})
                break
            except requests.ConnectionError:
                if time.time() > deadline:
                    raise RuntimeError("api server did not start")
                time.sleep(0.2)

        r = requests.get(f"{base}/health", headers={"X-API-Key": KEY}, timeout=5)
        check("GET /health with key", r.status_code == 200
              and r.json() == {"status": "ok", "trackers": ["jira"]}, r.text)

        r = requests.get(f"{base}/health", timeout=5)
        check("GET /health without key -> 401", r.status_code == 401, str(r.status_code))

        payload = {"rule": "High CPU utilization", "resource": "VM-WEB-01",
                   "resource_id": "/subscriptions/0/res", "severity": "Sev 3",
                   "state": "fired", "condition": "Percentage CPU GreaterThan 90",
                   "message_id": "<api-smoke-1@foundry>"}
        r = requests.post(f"{base}/triage", json=payload,
                          headers={"X-API-Key": KEY}, timeout=10)
        res = r.json().get("results", {}).get("jira", {})
        check("POST /triage -> created", r.status_code == 200
              and res.get("action") == "created", r.text[:200])

        payload["message_id"] = "<api-smoke-1@foundry>"  # same id -> deduped
        r = requests.post(f"{base}/triage", json=payload,
                          headers={"X-API-Key": KEY}, timeout=10)
        check("POST /triage same message_id -> deduped", r.json().get("results") == {},
              r.text[:120])

        raw = (ROOT / "tests/test_flow.py").read_text(encoding="utf-8")  # not an eml; build one
        from mock.gen_alert_emails import SUB_CPU, make_email
        eml = make_email(rule="Low disk space", resource="VM-DB-01",
                         resource_id=SUB_CPU, condition="Free < 10",
                         severity="Sev 3", state="fired",
                         fired_time="2026-12-21T10:00:00+00:00",
                         message_id="<api-smoke-2@foundry>")
        r = requests.post(f"{base}/triage/email", json={"eml": eml.decode()},
                          headers={"X-API-Key": KEY}, timeout=10)
        res = r.json().get("results", {}).get("jira", {})
        check("POST /triage/email -> created", r.status_code == 200
              and res.get("action") == "created", r.text[:200])
    finally:
        api.terminate()
        mock.terminate()
        api.wait(timeout=5)
        mock.wait(timeout=5)

    print("RESULT:", "all API checks passed" if ok else "FAILURES PRESENT")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
