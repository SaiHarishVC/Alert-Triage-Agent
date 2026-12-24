"""HTTP wrapper around the triage agent - makes it consumable as a custom
agent action inside Microsoft Foundry (or any other orchestrator), without a
mailbox. The agent core (parse -> fingerprint -> dispatcher -> trackers ->
SQLite state) runs in-process on whatever you POST.

Endpoints (JSON):
  GET  /health        -> {"status": "ok", "trackers": [...]}
  POST /triage        -> body: an alert as JSON (schema in docs/api_openapi.json);
                         returns {"fingerprint": ..., "results": {tracker: {...}}}
  POST /triage/email  -> body: {"eml": "<full raw .eml>"} (or the raw EML text
                         itself) - parsed like a mailbox email, then triaged

Auth: if the environment variable AGENT_API_KEY is set, every request must
carry header `X-API-Key: <same value>`; otherwise requests are rejected 401.
Foundry supports exactly this pattern when importing the OpenAPI spec
(security scheme: apiKey in header).

Run:
    python -m agent.api --config config.yaml --port 8080
    setx AGENT_API_KEY <random-long-value>     # optional, recommended

Notes:
  - No mailbox polling happens here (email: source: is irrelevant for the API
    path) - callers push alerts in, e.g. an Azure Logic App/Foundry agent.
  - The server is deliberately single-threaded: SQLite state stays consistent
    and alert volumes never need more.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import config
from .alert import Alert
from .dispatcher import Dispatcher
from .email_in import parse_eml_bytes
from .notify import make_notifier
from .state import StateStore
from .trackers import build_trackers

log = logging.getLogger("agent.api")
_CTX: dict = {}  # {"dispatcher": Dispatcher}


def _build_dispatcher(cfg: dict) -> Dispatcher:
    store = StateStore(cfg["state"]["db_path"])
    trackers = build_trackers(cfg)
    notifier = make_notifier(cfg)
    return Dispatcher(cfg, store, trackers, notifier=notifier, log=log)


def _alert_from_json(b: dict) -> Alert:
    return Alert(
        source="api",
        subject=b.get("subject", ""),
        body=b.get("body", ""),
        state="resolved" if str(b.get("state", "fired")).lower() == "resolved" else "fired",
        rule_name=b.get("rule", ""),
        severity=b.get("severity", ""),
        resource=b.get("resource", ""),
        resource_id=b.get("resource_id", ""),
        condition=b.get("condition", ""),
        fired_time=b.get("fired_time", ""),
        description=b.get("description", ""),
        message_id=b.get("message_id", ""),
        sender=b.get("sender", ""),
    )


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # silence default stderr spam; we log ourselves
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        expected = os.environ.get("AGENT_API_KEY", "")
        if not expected:
            return True  # no key configured -> open (dev / internal network)
        return self.headers.get("X-API-Key", "") == expected

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            if not self._authorized():
                return self._json(401, {"error": "missing or wrong X-API-Key"})
            return self._json(200, {
                "status": "ok",
                "trackers": list(_CTX["dispatcher"].trackers),
            })
        self._json(404, {"error": f"no route {path}"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if not self._authorized():
            return self._json(401, {"error": "missing or wrong X-API-Key"})
        raw = self._body()
        try:
            if path == "/triage":
                alert = _alert_from_json(json.loads(raw or b"{}"))
            elif path == "/triage/email":
                try:
                    b = json.loads(raw or b"{}")
                    raw = str(b.get("eml", "")).encode()
                except json.JSONDecodeError:
                    pass  # raw EML body posted directly is fine too
                alert = parse_eml_bytes(raw)
            else:
                return self._json(404, {"error": f"no route {path}"})
            result = _CTX["dispatcher"].process(alert)
            return self._json(200, result)
        except Exception as exc:  # keep the server alive on bad payloads
            log.exception("request failed")
            return self._json(400, {"error": str(exc)})


def main() -> None:
    ap = argparse.ArgumentParser(description="Alert Triage Agent - HTTP API for Foundry")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()

    logging.basicConfig(
        level=getattr(logging, str(config.load(args.config).get("log_level", "INFO")).upper(),
                      logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    cfg = config.load(args.config)
    _CTX["dispatcher"] = _build_dispatcher(cfg)
    server = HTTPServer((args.host, args.port), Handler)
    log.info("alert triage API listening on http://%s:%s (trackers: %s)",
             args.host, args.port, ", ".join(_CTX["dispatcher"].trackers))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
