#!/usr/bin/env python3
"""In-memory mock of the SolarWinds Service Desk (SWSD) REST API used by tests.

Run:  python mock/mock_solarwinds.py [--port 5014]
Admin (no auth):  GET /_admin/tickets   POST /_admin/reset
API (Bearer token, any value accepted):
  POST /incidents.json                  create -> FLAT incident object (id, number, state:"New")
  GET  /incidents/{id}.json             read
  PUT  /incidents/{id}.json             update ({"incident": {"state": "Resolved"}})
  POST /incidents/{id}/comments.json    comment ({"comment": {"body": ...}})
"""

from __future__ import annotations

import argparse
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
STATE = {"seq": 0, "tickets": {}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence
        pass

    def _json(self, code: int, payload) -> None:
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
        header = self.headers.get("X-Samanage-Authorization", "")
        return header.startswith("Bearer ")

    def _view(self, t: dict) -> dict:
        return {
            "id": t["id"],
            "number": t["number"],
            "name": t["name"],
            "description": t["description"],
            "state": t["state"],
            "priority": t.get("priority", ""),
            "comments": "\n".join(t["comments_log"]),
            "comments_log": list(t["comments_log"]),
            "created_at": t["created_at"],
        }

    def do_GET(self):
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/tickets":
                return self._json(200, {"tickets": STATE["tickets"]})
            m = re.fullmatch(r"/incidents/([^/]+)\.json", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"error": "unauthorized"})
                t = STATE["tickets"].get(m.group(1))
                if not t:
                    return self._json(404, {"error": "not found"})
                return self._json(200, self._view(t))
        self._json(404, {"error": f"no route {path}"})

    def do_POST(self):
        global STATE
        path = self.path.split("?")[0]
        with LOCK:
            if path == "/_admin/reset":
                STATE = {"seq": 0, "tickets": {}}
                return self._json(200, {"ok": True})
            if path == "/incidents.json":
                if not self._auth_ok():
                    return self._json(401, {"error": "unauthorized"})
                b = self._body().get("incident", {})
                STATE["seq"] += 1
                tid = str(10000 + STATE["seq"])
                t = {
                    "id": tid,
                    "number": 1000 + STATE["seq"],
                    "name": b.get("name", ""),
                    "description": b.get("description", ""),
                    "priority": str(b.get("priority", "")),
                    "state": "New",
                    "comments_log": [],
                    "created_at": "2026-12-08T10:00:00Z",
                }
                STATE["tickets"][tid] = t
                return self._json(200, self._view(t))  # SWSD returns 200 on create
            m = re.fullmatch(r"/incidents/([^/]+)/comments\.json", path)
            if m:
                if not self._auth_ok():
                    return self._json(401, {"error": "unauthorized"})
                t = STATE["tickets"].get(m.group(1))
                if not t:
                    return self._json(404, {"error": "not found"})
                body = self._body().get("comment", {}).get("body", "")
                t["comments_log"].append(body)
                return self._json(200, {"comment": {"body": body, "is_private": False}})
        self._json(404, {"error": f"no route {path}"})

    def do_PUT(self):
        path = self.path.split("?")[0]
        m = re.fullmatch(r"/incidents/([^/]+)\.json", path)
        if not m:
            return self._json(404, {"error": f"no route {path}"})
        with LOCK:
            if not self._auth_ok():
                return self._json(401, {"error": "unauthorized"})
            t = STATE["tickets"].get(m.group(1))
            if not t:
                return self._json(404, {"error": "not found"})
            b = self._body().get("incident", {})
            if "state" in b:
                t["state"] = str(b["state"])
            if "description" in b:
                t["description"] = b["description"]
            return self._json(200, self._view(t))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5014)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock solarwinds on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
