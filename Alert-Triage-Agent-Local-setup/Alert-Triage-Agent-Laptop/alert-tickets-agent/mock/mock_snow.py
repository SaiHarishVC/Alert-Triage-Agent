#!/usr/bin/env python3
"""In-memory mock of the ServiceNow Table API (incident) used by the agent.

Run:  python mock/mock_snow.py [--port 5002]
Admin (no auth):  GET /_admin/tickets   POST /_admin/reset
                  POST /_admin/set_state  {"sys_id": "...", "state": "7"}
API (basic auth admin:admin):
  POST  /api/now/v1/table/incident            create  -> {result: {sys_id, number, state:"1"}}
  GET   /api/now/v1/table/incident/{sys_id}   read
  PATCH /api/now/v1/table/incident/{sys_id}   update (comments / work_notes / state)

States: 1 New, 2 In Progress, 3 On Hold, 6 Resolved, 7 Closed, 8 Canceled
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USER, PASSWORD = "admin", "admin"

LOCK = threading.Lock()
STATE = {"seq": 0, "tickets": {}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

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

    def _view(self, t: dict) -> dict:
        return {
            "sys_id": t["sys_id"],
            "number": t["number"],
            "state": t["state"],
            "short_description": t["short_description"],
            "description": t["description"],
            "comments": "\n".join(t["comments_log"]),
            "work_notes": "\n".join(t["work_notes_log"]),
            "work_notes_log": list(t["work_notes_log"]),
            "comments_log": list(t["comments_log"]),
            "opened_at": t["opened_at"],
        }

    def do_GET(self):
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/tickets":
                return self._json(200, {"tickets": STATE["tickets"]})
            m = re.fullmatch(r"/api/now/v1/table/([^/]+)/([^/]+)", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"error": "unauthorized"})
                t = STATE["tickets"].get(m.group(2))
                if not t:
                    return self._json(404, {"error": "not found"})
                return self._json(200, {"result": self._view(t)})
        self._json(404, {"error": f"no route {path}"})

    def do_POST(self):
        global STATE
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/reset":
                STATE = {"seq": 0, "tickets": {}}
                return self._json(200, {"ok": True})
            if path == "/_admin/set_state":
                b = self._body()
                t = STATE["tickets"].get(b.get("sys_id", ""))
                if not t:
                    return self._json(404, {"error": "not found"})
                t["state"] = str(b.get("state", t["state"]))
                return self._json(200, {"ok": True, "state": t["state"]})
            m = re.fullmatch(r"/api/now/v1/table/([^/]+)", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"error": "unauthorized"})
                b = self._body()
                STATE["seq"] += 1
                sys_id = uuid.uuid4().hex
                t = {
                    "sys_id": sys_id,
                    "number": f"INC{1000000 + STATE['seq']}",
                    "state": "1",
                    "short_description": b.get("short_description", ""),
                    "description": b.get("description", ""),
                    "comments_log": ([b["comments"]] if b.get("comments") else []),
                    "work_notes_log": ([b["work_notes"]] if b.get("work_notes") else []),
                    "opened_at": "2026-12-08 10:00:00",
                }
                STATE["tickets"][sys_id] = t
                return self._json(201, {"result": self._view(t)})
        self._json(404, {"error": f"no route {path}"})

    def do_PATCH(self):
        path = self.path.split("?")[0]
        m = re.fullmatch(r"/api/now/v1/table/([^/]+)/([^/]+)", path)
        if not m:
            return self._json(404, {"error": f"no route {path}"})
        with LOCK:
            if not self._auth_ok():
                return self._json(401, {"error": "unauthorized"})
            t = STATE["tickets"].get(m.group(2))
            if not t:
                return self._json(404, {"error": "not found"})
            b = self._body()
            if "short_description" in b:
                t["short_description"] = b["short_description"]
            if "description" in b:
                t["description"] = b["description"]
            if "state" in b:
                t["state"] = str(b["state"])
            if b.get("comments"):
                t["comments_log"].append(b["comments"])
            if b.get("work_notes"):
                t["work_notes_log"].append(b["work_notes"])
            return self._json(200, {"result": self._view(t)})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5002)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock servicenow on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
