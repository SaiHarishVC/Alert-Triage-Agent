# Template: your own ticketing system

Copy this folder (e.g. `agent/trackers/acme/`), implement the four methods in
`tracker.py` against your org's REST API, register it in
`agent/trackers/__init__.py` (`_REGISTRY["acme"] = "acme"`) and enable it in
the config yaml. The full walkthrough is in the docstring at the top of
`tracker.py`.

The agent needs exactly four operations: `create`, `get_status`, `add_comment`,
`transition_to_closed` — everything else (fingerprinting, dedup, rate limiting,
Teams cards, the Foundry HTTP API) is tracker-independent.
