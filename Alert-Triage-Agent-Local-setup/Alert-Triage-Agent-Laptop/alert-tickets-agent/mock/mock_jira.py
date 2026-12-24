#!/usr/bin/env python3
"""In-memory mock of the Jira REST API v2 endpoints used by the agent.

Run:  python mock/mock_jira.py [--port 5001]
Admin (no auth):  GET /_admin/tickets   POST /_admin/reset
                  POST /_admin/transition  {"key": "ALERT-1", "status": "Closed"}
API (basic auth admin:admin):
  POST   /rest/api/2/issue                              create
  GET    /rest/api/2/issue/{key}?fields=status          read (+ comments)
  POST   /rest/api/2/issue/{key}/comment                comment
  GET    /rest/api/2/issue/{key}/transitions            list
  POST   /rest/api/2/issue/{key}/transitions            transition
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER, PASSWORD = "admin", "admin"
TRANSITIONS = [
    {"id": "11", "name": "Start", "to": {"name": "In Progress"}},
    {"id": "31", "name": "Resolve", "to": {"name": "Resolved"}},
    {"id": "41", "name": "Close", "to": {"name": "Closed"}},
]

LOCK = threading.Lock()
STATE = {"seq": 0, "issues": {}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    # -- helpers --------------------------------------------------------
    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length) or b"{}")

    def _auth_ok(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        except Exception:
            return False
        return user == USER and password == PASSWORD

    def _issue_view(self, key: str) -> dict:
        issue = STATE["issues"][key]
        return {
            "id": str(issue["id"]),
            "key": key,
            "fields": {
                "summary": issue["summary"],
                "description": issue["description"],
                "labels": issue["labels"],
                "status": {"name": issue["status"]},
                "comment": {"comments": [{"body": c} for c in issue["comments"]]},
            },
        }

    # -- routes ---------------------------------------------------------
    def do_GET(self):
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/tickets":
                return self._json(200, {"tickets": STATE["issues"]})
            m = re.fullmatch(r"/rest/api/2/issue/([^/]+)", path)
            if m:
                key = m.group(1)
                if key not in STATE["issues"]:
                    return self._json(404, {"errors": {"issue": "not found"}})
                return self._json(200, self._issue_view(key))
            m = re.fullmatch(r"/rest/api/2/issue/([^/]+)/transitions", path)
            if m:
                key = m.group(1)
                if key not in STATE["issues"]:
                    return self._json(404, {"errorMessages": ["not found"]})
                return self._json(200, {"transitions": TRANSITIONS})
        self._json(404, {"errorMessages": [f"no route {path}"]})

    def do_POST(self):
        global STATE
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/reset":
                STATE = {"seq": 0, "issues": {}}
                return self._json(200, {"ok": True})
            if path == "/_admin/transition":
                b = self._body()
                issue = STATE["issues"].get(b.get("key", ""))
                if not issue:
                    return self._json(404, {"errorMessages": ["not found"]})
                issue["status"] = b.get("status", issue["status"])
                return self._json(200, {"ok": True, "status": issue["status"]})
            if path == "/rest/api/2/issue":
                if not self._auth_ok():
                    return self._json(401, {"errorMessages": ["unauthorized"]})
                fields = self._body().get("fields", {})
                STATE["seq"] += 1
                project = (fields.get("project") or {}).get("key", "ALERT")
                key = f"{project}-{STATE['seq']}"
                STATE["issues"][key] = {
                    "id": 10000 + STATE["seq"],
                    "summary": fields.get("summary", ""),
                    "description": fields.get("description", ""),
                    "labels": fields.get("labels", []),
                    "status": "Open",
                    "comments": [],
                }
                return self._json(201, {"id": str(10000 + STATE["seq"]), "key": key})
            m = re.fullmatch(r"/rest/api/2/issue/([^/]+)/comment", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"errorMessages": ["unauthorized"]})
                key = m.group(1)
                issue = STATE["issues"].get(key)
                if not issue:
                    return self._json(404, {"errorMessages": ["not found"]})
                body = self._body().get("body", "")
                issue["comments"].append(body)
                return self._json(201, {"id": str(len(issue["comments"])), "body": body})
            m = re.fullmatch(r"/rest/api/2/issue/([^/]+)/transitions", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"errorMessages": ["unauthorized"]})
                key = m.group(1)
                issue = STATE["issues"].get(key)
                if not issue:
                    return self._json(404, {"errorMessages": ["not found"]})
                tid = str((self._body().get("transition") or {}).get("id"))
                tr = next((t for t in TRANSITIONS if t["id"] == tid), None)
                if not tr:
                    return self._json(400, {"errorMessages": ["bad transition"]})
                issue["status"] = tr["to"]["name"]
                return self._json(204, {})
        self._json(404, {"errorMessages": [f"no route {path}"]})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5001)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock jira on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
