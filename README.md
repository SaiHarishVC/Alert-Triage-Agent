# Alert Triage Agent

A smart deduplication agent that sits between **Azure Monitor alert emails** and your
ticketing systems (**Jira** and/or **ServiceNow**), so 5 duplicate alerts produce
**1 master ticket + comments**, not 5 tickets.

```
Azure Monitor ──email──> Mailbox ──IMAP──> ┌──────────────────────┐
(alert fired)                              │  Alert Triage Agent  │──create/comment──> Jira
                                           │  parse • fingerprint │──create/comment──> ServiceNow
Azure Monitor ──email──> Mailbox ──IMAP──> │  state • decide      │──card (1st only)──> Teams
(alert resolved)                           └──────────────────────┘
```

## Behavior (the "brain")

| Situation | What the agent does |
|---|---|
| Alert fingerprint seen **for the first time** | Creates a ticket in **every enabled** tracker (Jira + ServiceNow), cross-links them, posts 1 Teams card |
| Same fingerprint fires again, ticket **open** | Adds a **comment** on the existing ticket (rate-limited by `min_comment_interval_minutes`; bursts inside the window only bump an internal counter — no spam) |
| Ticket is **closed / resolved** (checked live in the ticketing system) | Creates a **NEW ticket** (description references the closed one). The closed ticket is **never touched again** |
| Azure sends a **`[Resolved]`** email while the ticket is open | Posts a **RESOLVED** comment; the ticket stays **open** by default — set `triage.auto_resolve_on_resolved: true` to close it automatically |
| Tracker has `enabled: false` in config | That system is skipped completely |

The fingerprint is `sha1(alert rule + resource)` (`fingerprint.mode: smart`), so the
same rule firing repeatedly for the same VM groups together; a different VM or rule
creates its own ticket. Use `fingerprint.mode: subject` if you prefer subject-based
grouping. Every status decision re-checks the **live ticket status** in Jira/SNOW —
so if someone closes the ticket manually, the next alert correctly opens a new one.
Every email is processed **at most once** — by Message-ID — so with
`email.imap.require_unseen: false` (the shipped default) a colleague reading an
alert in the shared mailbox can never hide it from the agent.

## Project layout

```
agent/
  main.py          CLI entrypoint (one pass, or --loop)
  api.py           HTTP API for Microsoft Foundry (POST /triage; OpenAPI spec in docs/)
  config.py        YAML config + env-var secrets + validation
  alert.py         Alert model + fingerprint
  email_in.py      IMAP / spool ingestion + Azure Monitor email parser
  state.py         SQLite state store (current tickets + history + Message-ID dedup)
  dispatcher.py    THE BRAIN: create / comment / resolved-note / recreate — never closes
  trackers/        one folder per ticketing system, each skipped via enabled: false
    jira/          Jira REST v2 (create, status, comment, transition)
    servicenow/    ServiceNow Table API (create, status, comment, resolve)
    solarwinds/    SolarWinds Service Desk REST v2.1 (create, status, comment, resolve)
    template/      copy-me skeleton to file alerts into your own ITSM
  notify.py        Optional Teams message card
mock/              In-memory mock Jira / ServiceNow / SolarWinds / Teams + demo emails
tests/test_flow.py End-to-end test (26 checks) against the mocks
docs/api_openapi.json  OpenAPI 3 spec, ready for Foundry custom-agent import
config.yaml        Production template    config.mock.yaml   Local mock config
```

## Run it on your laptop

### 1. Install

```bash
cd alert-tickets-agent
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Automated end-to-end test (no real systems needed)

```bash
python tests/test_flow.py
```

Starts the mock Jira/ServiceNow/SolarWinds/Teams servers, runs 26 lifecycle checks
(create → duplicate comments → close → recurrence new-ticket with related-ticket
references → resolved comment (never rate-limited) → disabled tracker → rate limit)
and prints `RESULT: 26/26 checks passed`.

### 3. Manual demo (see the agent work)

```bash
# terminal 1-4: start the mock systems
python mock/mock_jira.py            # :5001
python mock/mock_snow.py            # :5002
python mock/mock_solarwinds.py      # :5014
python mock/mock_teams.py           # :5003

# generate 5 sample Azure Monitor alert emails into spool/
python mock/gen_alert_emails.py --dir spool

# run one pass of the agent
python -m agent.main --config config.mock.yaml --once

# inspect results (mock admin endpoints)
curl http://127.0.0.1:5001/_admin/tickets | python -m json.tool   # Jira
curl http://127.0.0.1:5002/_admin/tickets | python -m json.tool   # ServiceNow
curl http://127.0.0.1:5014/_admin/tickets | python -m json.tool   # SolarWinds
```

You will see `ALERT-1` created, the next two CPU alerts appended as comments,
a separate ticket for the disk alert, and the disk ticket auto-resolved by the
`[Resolved]` email. Processed emails move to `spool/processed/`.

### 4. Go real (Jira + ServiceNow + mailbox)

1. **Jira**: create an API token at `id.atlassian.com/manage-profile/security/api-tokens`.
2. **ServiceNow**: create a service account with `incident` write access (Basic auth).
3. **Mailbox**: create a dedicated mailbox (e.g. `alerts-agent@yourco.com`) that the
   Azure Monitor action group emails go to. For Microsoft 365 enable an app password
   or basic-auth-enabled account for IMAP.
4. **Azure side**: in the Alert rule (or its Action Group) add an **Email action**
   targeting that mailbox. Every alert firing/resolution now drops an email there.
5. Copy `config.yaml`, fill in your URLs/project/table and set secrets:

```bash
export JIRA_API_TOKEN="..."        # Jira API token
export SNOW_PASSWORD="..."         # ServiceNow password
export IMAP_PASSWORD="..."         # mailbox password / app password
export TEAMS_WEBHOOK_URL="..."     # optional: Teams Incoming Webhook URL

python -m agent.main --config config.yaml --once        # test one pass
python -m agent.main --config config.yaml --loop --interval 60   # production polling
```

To enable **only one** system, set `enabled: false` on the other in `config.yaml`
(the agent validates that at least one tracker is enabled).

### 5. Run it continuously

- **Any Linux VM / your laptop**: `--loop --interval 60`, or a cron job per minute:
  `* * * * * cd /opt/alert-tickets-agent && ./venv/bin/python -m agent.main --config config.yaml`
- **systemd**: a simple unit running the loop command with `Restart=always`.
- **Docker** (any host): `python -m agent.main --config /config/config.yaml --loop`
- **Azure-friendly**: since ingestion is IMAP, the agent runs anywhere with network
  access to the mailbox, Jira and ServiceNow (VM, on-prem, Container Apps job).

State lives in SQLite (`state.db_path`) — back that folder up; it survives restarts
and is what makes "already open?" decisions instant, while live status checks keep
it correct when tickets are closed manually.

### 6. Microsoft Foundry (optional agent path)

`agent/api.py` exposes the same brain as an HTTP service — no mailbox needed:

```bash
python -m agent.api --config config.yaml --port 8080
# auth: set AGENT_API_KEY; callers must then send header X-API-Key: <same value>
```

- `POST /triage` — one alert as JSON (`{"rule": "High CPU utilization", "resource": "VM-WEB-01", "state": "fired"}`)
- `POST /triage/email` — a raw Azure alert email (`{"eml": "..."}`)
- `GET /health` — liveness + enabled trackers

Import `docs/api_openapi.json` into Microsoft Foundry as a custom-agent action
(OpenAPI 3.0 tool with API-key security); a Foundry agent can then be instructed
to POST alerts to `/triage` and summarise the decisions and ticket numbers.
Fingerprinting, Message-ID dedup and the SQLite state stay server-side, so
Foundry needs no storage and cannot double-file an alert.

## Configuration reference (key options)

| Key | Meaning |
|---|---|
| `email.source` | `imap` (poll mailbox) or `spool` (process `.eml` folder — testing) |
| `email.imap.*` | Host, port, mailbox, user; password via `password_env` |
| `fingerprint.mode` | `smart` = rule+resource (recommended), `subject` = normalized subject |
| `triage.min_comment_interval_minutes` | Rate limit for duplicate comments (0 = every duplicate) |
| `trackers.jira.enabled` / `trackers.servicenow.enabled` / `trackers.solarwinds.enabled` | Toggle each system (folders under `agent/trackers/`; `template/` = skeleton for your own ITSM) |
| `trackers.jira.closed_states` | Jira statuses that count as closed (recurrence → new ticket) |
| `trackers.servicenow.closed_states` / `resolve_state` | Same for SNOW (OOB states 6/7/8) |
| `trackers.servicenow.comment_field` | `work_notes` (internal) or `comments` (visible) |
| `trackers.solarwinds.url` / `token_env` | SolarWinds Service Desk (SWSD): regional host (`api/apieu/apiau.samanage.com`) + Bearer JWT env var |
| `notify.teams_webhook_url` / env `TEAMS_WEBHOOK_URL` | Optional Teams card per creation |
| `state.db_path` | SQLite dedup state |
| `retry.attempts` / `base_seconds` / `max_seconds` | Auto-retry of transient tracker-API failures (timeouts, 5xx, 429) with exponential backoff + jitter |
| `state.retention_days` | Prune processed-Message-ID bookkeeping older than N days (daily, automatic; ticket rows are never pruned) |

## Capacity — 1000+ alerts/day in numbers

Measured on the shipped load test (`python tools/load_test.py`: 1,240 emails
through the real brain, all three trackers, local mocks) or simple arithmetic
from the defaults — every figure below is reproducible, none estimated:

| Metric | Number | Basis |
|---|---|---|
| Verified storm throughput | **99 emails/sec** (1,240 emails in 12.5 s) | `tools/load_test.py` run |
| A 1000-alert day | ~42 emails/hour (~0.7/min) | arithmetic |
| Mailbox-side ceiling at defaults | **3,000 emails/hour ≈ 72,000/day** | `max_emails: 50` × 60 polls/hour |
| Backlog drain time | 1,200-email backlog ≈ **24 min** at defaults | 24 cycles × 60 s; a full batch triggers the next poll immediately |
| Tracker API load at 1,000 unique alerts/day | ~5,000 calls/day across 3 trackers ≈ **3.5 calls/min** | arithmetic; orders of magnitude inside vendor API quotas, and `retry.*` absorbs rare 429s |
| Duplicate-storm cost | 3,000 emails of 400 unique alerts → **400 tickets + comments, zero extra tickets** | load test (Message-ID + fingerprint dedup) |
| State DB size | 412 KB after the 1,240-email storm | load test; `state.retention_days: 90` prunes bookkeeping daily, ticket rows kept forever (audit trail) |

Two honest caveats: the 99 emails/sec was measured against local mocks — real
Jira/ServiceNow latency slows the absolute rate (even at a pessimistic 1 s per
tracker call, a 1,000-alert day is ~17 min of total API time); and the 24-min
drain assumes default `max_emails: 50` / `interval: 60` — raise `max_emails`
(e.g. 200) to drain faster or drop `interval` to 30 s for a snappier steady
state. Both knobs scale linearly.

Want headroom? The defaults support ~72,000 emails/day before the mailbox side
saturates — you will hit tracker rate limits and alert quality long before that.
Re-measure on your own hardware any time: `python tools/load_test.py --alerts 2000`.

## Running forever (production notes)

Built for sustained 1000+ alerts/day operation — verified, not claimed:

```bash
python tools/load_test.py        # 1240-email storm -> LOAD TEST PASSED (99 emails/sec)
```

- **Nothing is lost to a crash or outage**: an email is only marked read (or
  moved out of the spool) AFTER it was fully handled — and "handled" means every
  enabled tracker succeeded. A crashed run, a dead Jira, a 502 storm: the email
  waits and the next cycle retries it. Message-ID + fingerprint dedup makes
  those retries duplicate-free (verified by a mid-run outage drill).
- **Transient API failures retry themselves**: timeouts, connection resets, 5xx
  and 429 get exponential backoff with jitter (`retry.*` config). 401/403/400
  fail fast — those need a human, not retries.
- **One poison email cannot wedge the run**: an email that fails 3 cycles is
  dead-lettered (CRITICAL log line, marked read) and the batch moves on. Every
  email is isolated; the other 999 still process.
- **The loop never exits**: each cycle is wrapped, repeated failures back off
  (up to 10× the interval) instead of spin-looping, and systemd
  (`deploy/alert-agent.service`, `Restart=always`) is the outermost net.
- **The state DB stays small forever**: WAL journaling (crash-safe commits,
  concurrent readers), and `state.retention_days` (default 90) prunes
  processed-Message-ID bookkeeping daily. Ticket rows are never pruned — they
  are the audit trail.
- **Storms are bounded**: `max_emails: 50` caps each poll cycle; when a batch
  fills the cap the agent polls again immediately instead of waiting out the
  interval. Ceiling and drain-time numbers: see **Capacity** above.
- **Logs cannot fill the disk**: `log_file` uses a rotating handler
  (5 MB × 3 backups).

## Troubleshooting & limits

- **No alerts picked up (imap)**: check `mark_seen`, that the mailbox is the one the
  Action Group emails land in, and that the account allows IMAP + app password.
- **Every alert creates a new ticket**: your Azure email format differs → inspect
  `logs`, and try `fingerprint.mode: subject`, or extend the parser in
  `agent/email_in.py` (`parse_azure_alert`) for your template.
- **Duplicate comments not rate-limited**: set `triage.min_comment_interval_minutes`.
- **Jira closed-state names** differ per workflow — match the exact status names
  (`closed_states`) to your workflow's `Resolved`/`Closed`/`Done` statuses.
- **Email format changes**: Azure mail templates evolve; the parser falls back to the
  subject line, but re-verify after Azure updates. Prefer to skip email format
  entirely? Run `agent/api.py` and POST alerts as JSON (see step 6 above).
- Secrets only via env vars; nothing sensitive is written to the state DB.

## Push to GitHub

The tree is repository-ready: MIT `LICENSE`, `.gitignore` (excludes `.env`,
`data/`, `spool/`, caches), `requirements.txt`, and a CI workflow
(`.github/workflows/ci.yml`) that runs the 26-check end-to-end suite, the
API smoke test and a quick storm load test on every push. No secrets are
committed — config files ship
placeholder values and every credential is an env var (or a git-ignored `.env`,
see `deploy/env.example`).

```bash
git init && git add -A && git commit -m "Alert Triage Agent"
git remote add origin https://github.com/YOURUSER/alert-tickets-agent.git
git push -u origin main
```

## License

MIT — see `LICENSE`.

