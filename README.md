# Alert Triage Agent

Azure Monitor alert emails → smart deduplication → tickets in **Jira** / **ServiceNow** /
**SolarWinds Service Desk** + a **Microsoft Teams** card — with zero human copy-paste.
5 duplicate alerts produce **1 master ticket + comments**, never 5 tickets.

```
Azure Monitor ──email──> Mailbox ──IMAP──> ┌──────────────────────┐
(alert fired)                              │  Alert Triage Agent  │──create/comment──> Jira
                                           │  parse • fingerprint │──create/comment──> ServiceNow / SWSD
Azure Monitor ──email──> Mailbox ──IMAP──> │  state • decide      │──card (1st only)──> Teams
(alert resolved)                           └──────────────────────┘
```

## What it does (the "brain")

| Situation | What the agent does |
|---|---|
| Alert fingerprint seen **for the first time** | Creates a ticket in every enabled tracker, cross-links them, posts 1 Teams card |
| Same fingerprint fires again, ticket **open** | Adds a **comment** (rate-limited; bursts inside the window only bump a counter) |
| Ticket **closed** (checked live in the ticketing system) | Creates a **NEW ticket** that references the closed one — the dead ticket is never touched |
| Azure sends a **`[Resolved]`** email | Posts a RESOLVED comment; stays open for a human (or auto-closes with `auto_resolve_on_resolved: true`) |

- **Fingerprint** = sha1(alert rule + resource) — the same VM with the same rule groups into one
  incident; a different VM or rule gets its own ticket.
- **Exactly-once processing** — by Message-ID, so a colleague reading the alert mailbox can never
  hide an alert from the agent.
- **Org-controlled ticket text** — the technical description lines (`*Fingerprint:*`,
  `*Previous ticket:*`, related-tickets chain) and the "managed by" footer can be hidden or
  replaced with your own text via `triage:` config; dedup never depends on them.
- **Resilience by design** — emails are acknowledged only after every tracker succeeded
  (crash-safe retries), transient API errors get exponential backoff, a poison email is
  dead-lettered after 3 strikes without blocking the batch, the loop backs off but never exits,
  and the SQLite state (WAL) survives restarts.

## Choose your path

| | 🖥️ **Local setup** | 🏢 **Enterprise** |
|---|---|---|
| Goal | See it work end-to-end in ~10 minutes | Run it in production for your team |
| Systems | Free Gmail IMAP + free Jira site + ServiceNow PDI (no spend) | Your real Jira / ServiceNow / SolarWinds + the alerts mailbox |
| Config | `config.free.yaml` (pre-filled for the free tiers) | `config.yaml` (every line to change is marked `<-- CHANGE`) |
| Extras | Demo spool generator, storm tool | systemd unit, cron + Windows examples, Foundry/OpenAPI path, CI workflow |
| Guide | `Local-Setup.pdf` | `ENTERPRISE-Setup-Guide.pdf` |

## This repository

| Path | What it is |
|---|---|
| `Alert-Triage-Agent-Local-setup/` | The complete laptop/free-tier package: source, `config.free.yaml`, mock servers, test suite, demo tools. Full details in the **README.md inside the folder**. |
| `Alert-Triage-Agent-Enterprise/` | The complete production package: source, `config.yaml`, deploy/ (systemd, cron, Windows), Foundry OpenAPI spec, CI workflow. Full details in the **README.md inside the folder**. |
| `Alert-Triage-Agent-How-It-Works.pdf` | Architecture and decision-flow walkthrough (how deduplication, fingerprints and state work). |
| `ENTERPRISE-Setup-Guide.pdf` | Part-by-part production setup: mailbox, Jira, ServiceNow, secrets, scheduler, go-live checklist. |
| `Local-Setup.pdf` | The 10-minute free-tier walkthrough with expected outputs at every step. |

## Quick start — Local setup (10 minutes, nothing to pay)

```bash
cd Alert-Triage-Agent-Local-setup
python3 -m venv .venv && source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -r requirements.txt                        # requests + PyYAML only

python tests/test_flow.py                              # 29/29 end-to-end checks, no accounts needed
python mock/gen_alert_emails.py --dir spool            # 5 sample Azure alert emails
python -m agent.main --config config.mock.yaml --once  # watch the brain work
```

You will see one ticket created, the duplicate fires appended as comments, a separate ticket for
the second alert, and the `[Resolved]` email auto-resolving it. Follow `Local-Setup.pdf` for the
full guided tour, then point `config.free.yaml` at your own free Gmail + Jira + ServiceNow PDI.

## Quick start — Enterprise

1. Read `ENTERPRISE-Setup-Guide.pdf` (each part ends with an expected-output check).
2. In the Azure alert rule's **Action Group**, add an **Email action** targeting a dedicated
   mailbox (e.g. `alerts-agent@yourco.com`).
3. Copy the package folder, fill every `<-- CHANGE` line in `config.yaml` (IMAP host, Jira
   project, ServiceNow instance, closed-state names) and set the secrets as env vars
   (`JIRA_API_TOKEN`, `SNOW_PASSWORD`, `IMAP_PASSWORD`, optional `TEAMS_WEBHOOK_URL` — see
   `deploy/env.example`).
4. Test one pass, then run continuously:

```bash
python -m agent.main --config config.yaml --once            # test one pass
python -m agent.main --config config.yaml --loop --interval 60   # production polling
# or: systemd (deploy/alert-agent.service), cron (deploy/crontab.example), Windows (deploy/run_agent.bat)
```

5. Optional — **Microsoft Foundry / Logic Apps path**: run the same brain as an HTTP API
   (`python -m agent.api --config config.yaml --port 8080`, optional `X-API-Key` auth) and import
   `docs/api_openapi.json` as a custom-agent action. No mailbox needed on that path.

## Configuration essentials

| Key | Meaning |
|---|---|
| `fingerprint.mode` | `smart` = rule+resource (recommended), `subject` = normalized subject |
| `triage.min_comment_interval_minutes` | Duplicate-comment rate limit (0 = every duplicate) |
| `triage.show_fingerprint` / `show_previous_ticket` / `show_related_tickets` | Hide the technical description lines (Jira's `fp-<hash>` label is always kept for search) |
| `triage.description_footer` | `default` / `none` / **any text** = your org's own footer |
| `triage.auto_resolve_on_resolved` | Also close the ticket when Azure resolves (default: comment only) |
| `trackers.*.enabled` | Toggle Jira / ServiceNow / SolarWinds independently |
| `trackers.*.closed_states` | Statuses that count as closed (recurrence → new ticket) |
| `email.imap.max_emails` / `--interval` | Throughput knobs (see capacity below) |
| `retry.*` | Auto-retry of transient API failures (timeouts, 5xx, 429) |

## Capacity — measured, not claimed

Every figure is reproducible with the shipped tools (load test + mocks, see the package README
for the full section):

| Metric | Number |
|---|---|
| Storm throughput | **106 emails/sec** (1,240 emails in 11.7 s, zero loss, zero duplicates) |
| Memory peak | **36 MB RSS** under a 121-email storm |
| CPU | ~9 ms CPU per email; any 1-vCPU VM is oversized |
| State DB growth | ~0.3–0.4 KB per processed email (pruned daily after `retention_days`) |
| Mailbox-side ceiling at defaults | ~3,000 emails/hour ≈ **72,000/day** |
| Real-world limit | Tracker API latency (~1 s/email worst case) → still ~3,000 emails/hour |

Scale-out rule: **one instance per mailbox + state DB**; multiple mailboxes = multiple instances
with separate `state.db_path`s.

## Testing & CI

```bash
python tests/test_flow.py          # 29/29 lifecycle checks (mocks only, no accounts)
python verify_api.py               # HTTP API smoke test incl. auth
python tools/load_test.py          # 1,240-email storm -> LOAD TEST PASSED
```

The Enterprise package ships a GitHub Actions workflow (`.github/workflows/ci.yml`) that runs all
three on every push.

## License

MIT — free to use and modify inside your organization.
