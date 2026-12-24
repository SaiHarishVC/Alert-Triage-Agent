#!/usr/bin/env python3
"""Tiny sink for Microsoft Teams webhook cards (records payloads, never posts out).

Run:  python mock/mock_teams.py [--port 5003]
Admin: GET /_admin/cards   POST /_admin/reset
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
CARDS: list[dict] = []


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
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return {"raw": "unparseable"}

    def do_GET(self):
        if self.path.split("?")[0] == "/_admin/cards":
            with LOCK:
                return self._json(200, {"count": len(CARDS), "cards": CARDS})
        self._json(404, {"error": "no route"})

    def do_POST(self):
        if self.path.split("?")[0] == "/_admin/reset":
            with LOCK:
                CARDS.clear()
            return self._json(200, {"ok": True})
        b = self._body()
        with LOCK:
            CARDS.append(b)
        self._json(200, {"ok": True})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5003)
    args = ap.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"mock teams on http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
