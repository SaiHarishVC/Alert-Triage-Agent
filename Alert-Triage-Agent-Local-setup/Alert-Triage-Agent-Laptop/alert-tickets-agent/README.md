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

## Every file in this repository — what it is and what it does

### Root

- **README.md** — this document: behavior, setup, configuration, capacity, troubleshooting.
- **LICENSE** — MIT license; the package is free to use and modify internally.
- **requirements.txt** — the only two runtime dependencies: `requests` (every tracker/IMAP/HTTP call) and `PyYAML` (config loading).
- **.gitignore** — keeps caches (`.venv/`, `__pycache__/`, `*.pyc`), runtime state (`data/`, `spool/`, `logs/`, `*.db`) and `.env` out of git.
- **verify_api.py** — smoke test for the HTTP API: starts `agent.api`, then exercises `GET /health`, `POST /triage`, `POST /triage/email` including auth (401 without the key) and a bad-payload case. Run with `python verify_api.py`; part of CI.
- **config.yaml** — the production template. Every line you must change is marked `<-- CHANGE` (real IMAP host, Jira/SNOW facts); secrets are only ever env-var *names* here. The `triage:` block also carries the org text knobs (`show_fingerprint`, `show_previous_ticket`, `show_related_tickets`, `description_footer`) — the shipped template hides the agent's technical lines and footer; flip them back on if you want them.
- **config.free.yaml** — the laptop/free-tier variant: Gmail IMAP, free Jira site, ServiceNow PDI; pairs with `tools/send_test_alerts.py`. Rate limit 10 min, auto-resolve **off**.
- **config.mock.yaml** — local-only config for the mock servers (ports 5001–5003/5014, no credentials, comment rate limit 0 and auto-resolve **on** so the demo shows the full lifecycle).

### agent/ — the service itself

- **agent/\_\_init\_\_.py** — marks the Python package; nothing else.
- **agent/main.py** — the CLI entrypoint (`--once` / `--loop` / `--status`). Runs one poll cycle: fetch (server-side sender filter, `since_days`, `max_emails` cap) → allow-list → parse → dispatch → **ack only after every tracker succeeded**. Also: per-email isolation (one poison email cannot stop the batch), 3-strike dead-letter, immediate re-poll when a batch fills the cap, escalating cycle backoff (1×–10× interval, loop never exits), daily state pruning, end-of-run state summary line.
- **agent/config.py** — loads the YAML, applies defaults, validates (source must be imap/spool, at least one tracker enabled, required URLs present), reads a `.env` file sitting next to the config (real environment variables always win) and resolves `secret(value, ENV_VAR)`.
- **agent/alert.py** — the `Alert` model (rule, resource, resource_id, severity, condition, fired_time, fired/resolved state, Message-ID, sender) and the **fingerprint**: sha1 of normalized rule + resource (`mode: smart`) or normalized subject (`mode: subject`).
- **agent/email_in.py** — ingestion and parsing. `iter_alerts()` yields `(Alert, ack)` pairs from IMAP (30 s socket timeout, `since_days` window, `max_emails`, server-side OR-FROM filter, optional `require_unseen`) or a spool folder. `parse_azure_alert()` mines the body labels (Alert rule / Severity / Condition / Target / Fired) with subject-line fallback and HTML stripping. `ack()` marks the mail read / moves the `.eml` — called by main.py only after success.
- **agent/dispatcher.py** — THE BRAIN. Per tracker: no ticket → **create** (description carries fingerprint, previous ticket, related tickets); open ticket + duplicate fire → **comment** (rate-limited by `min_comment_interval_minutes`, silent counter bumps inside the window); ticket closed → **recreate** a NEW ticket referencing the old one (a resolved email on an already-closed ticket just archives the row); `[Resolved]` email on an open ticket → **RESOLVED comment, never rate-limited** (plus auto-close only when `auto_resolve_on_resolved: true`). Handles transient errors via retries, cross-links tickets when several trackers created one, fires the Teams card exactly on creation, and remembers the Message-ID only when every tracker succeeded (at-least-once).
- **agent/state.py** — the SQLite memory (WAL journal, 5 s busy timeout): `incident_state` (current open ticket per fingerprint+tracker, occurrence counter, last comment time), `history` (closed/replaced tickets — kept forever, feeds the Related-tickets line), `seen_messages` (Message-ID dedup, pruned after `retention_days`), `failed_messages` (dead-letter strike counters). Also the `--status` report and daily pruning.
- **agent/retry.py** — `with_retries()`: classifies transient failures (timeouts, connection errors, 5xx, 429 → retry with exponential backoff + jitter, capped by `retry.max_seconds`) vs permanent ones (400/401/403 → fail fast, they need a human).
- **agent/notify.py** — optional Microsoft Teams MessageCard, posted **only** when at least one tracker created a ticket (never for comments/duplicates). Webhook URL from config or `TEAMS_WEBHOOK_URL`; unset = feature off.
- **agent/api.py** — HTTP wrapper around the same brain for Microsoft Foundry / Logic Apps: `GET /health`, `POST /triage` (JSON alert), `POST /triage/email` (raw EML). Optional shared-secret auth (`AGENT_API_KEY` env → callers must send `X-API-Key`). Deliberately single-threaded so the SQLite state stays consistent; no mailbox polling on this path.

### agent/trackers/ — ticketing systems

- **agent/trackers/\_\_init\_\_.py** — the factory `build_trackers()`: reads each `trackers.<name>.enabled` flag, imports that folder, refuses unknown tracker names with a hint pointing at `template/`, and errors at startup when nothing is enabled.
- **agent/trackers/base.py** — the `TicketTracker` contract every system implements: `create()`, `get_status()` (open/closed), `add_comment()`, `transition_to_closed()` — plus shared helpers for secret resolution and closed-state name matching.
- **agent/trackers/renderers.py** — shared ticket text so every system shows the same story: `render_summary()` (`[Azure] High CPU utilization — VM-WEB-01`) and `render_description()` (rule/severity/resource ID/condition/fired time, fingerprint, previous ticket, and the **Related tickets** chain, oldest first). The technical lines and the "managed by" footer are **org-controllable** via the `triage.*` options — hide them or swap the footer for the org's own text; dedup never depends on the description.
- **agent/trackers/jira/** — `tracker.py` (Jira REST v2: create with `azure-alert` + `fp-<hash>` labels, status via `fields=status` + `closed_states`, comments, transition scan for a resolve/close target), `__init__.py` (exports `Tracker`), `README.md` (token/project-key/issue-type notes).
- **agent/trackers/servicenow/** — `tracker.py` (Table API: creates return `sys_id` + `number`, out-of-box state-number map, comments into `work_notes` or `comments`, resolve sends `close_code` + `close_notes` because data policies reject state-only updates), plus `__init__.py` and `README.md`.
- **agent/trackers/solarwinds/** — `tracker.py` (SWSD/Samanage REST v2.1: `X-Samanage-Authorization: Bearer` JWT, `name` field trimmed to 255 chars, closed-state matching on the state *name*, regional hosts api/apieu/apiau.samanage.com), plus `__init__.py` and `README.md`.
- **agent/trackers/template/** — `tracker.py` (copy-me skeleton with a step-by-step docstring for wiring your own ITSM into the same four-method contract), plus `__init__.py` and `README.md`.

### tools/, tests/, mock/

- **tools/send_test_alerts.py** — sends emails that look exactly like Azure Monitor alerts. `--spool spool` writes `.eml` files (no mailbox needed); without it, sends through a free Gmail account via SMTP. Scenarios: `demo` (full lifecycle), `one`, `storm --count N`, `resolve`. `--check-mail` logs in first and reports what the mailbox actually contains — the diagnostic to run before blaming the agent.
- **tools/load_test.py** — generates a 1,240-email storm (400 unique alerts × 3 fires + 40 resolutions) through the real brain against the mocks, then **counts tickets on the mock servers** to assert zero loss and zero duplicates. Prints `LOAD TEST PASSED`. Scale it: `--alerts/--dups/--resolves`.
- **tests/test_flow.py** — the 29-check end-to-end suite (lifecycle, cross-linking, dedup, recurrence with related-ticket references, resolved comment never rate-limited, disabled tracker, rate limiting, dead-letter, org-controlled description lines/footer). `python tests/test_flow.py` — no accounts, no network.
- **mock/mock_jira.py, mock_snow.py, mock_solarwinds.py** — in-memory Jira (:5001), ServiceNow (:5002) and SolarWinds (:5014) REST servers with `/_admin` endpoints so tests can count and transition tickets.
- **mock/mock_teams.py** — catches Teams webhook posts (:5003) so card delivery is verifiable.
- **mock/gen_alert_emails.py** — writes the 5-file demo spool (3 CPU fires, disk fire, disk resolve) into `spool/`.

### docs/, deploy/, .github/

- **docs/api_openapi.json** — OpenAPI 3.0 spec of the HTTP API; imports directly into Microsoft Foundry as a custom-agent action (apiKey-in-header security scheme). Edit the `servers:` URL to your host before uploading.
- **docs/architecture_diagram.png, docs/decision_flow.png** — the two architecture figures referenced by the setup guides.
- **deploy/alert-agent.service** — systemd unit for `--loop` (Restart=always, EnvironmentFile, working directory).
- **deploy/crontab.example** — the cron line for 1-minute scheduling as a service-free alternative.
- **deploy/run_agent.bat** — Windows Task Scheduler wrapper for the same loop.
- **deploy/env.example** — template for the root-owned env file (`JIRA_API_TOKEN`, `SNOW_PASSWORD`, `IMAP_PASSWORD`, `TEAMS_WEBHOOK_URL`).
- **.github/workflows/ci.yml** — CI on every push/pull_request: the 29-check suite, the API smoke test (`verify_api.py`) and a quick storm load test (85 emails, zero loss/dupes asserted).

### Created at runtime (git-ignored)

- **data/** — the SQLite state file(s) (`agent_state.db`); the agent's entire memory. Back this folder up.
- **spool/** — incoming `.eml` files in spool mode; **spool/processed/** — where `ack()` moves handled files.
- **logs/** — the rotating log file when `log_file` is set (5 MB × 3 backups).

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

Starts the mock Jira/ServiceNow/SolarWinds/Teams servers, runs 29 lifecycle checks
(create → duplicate comments → close → recurrence new-ticket with related-ticket
references → resolved comment (never rate-limited) → disabled tracker → rate limit →
org-controlled description lines and footer)
and prints `RESULT: 29/29 checks passed`.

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
| `triage.show_fingerprint` | `false` hides the `*Fingerprint:*` line in ticket descriptions (the Jira `fp-<hash>` label is always kept for search) |
| `triage.show_previous_ticket` | `false` hides the recurrence `*Previous ticket:*` line |
| `triage.show_related_tickets` | `false` hides the `*Related tickets:*` context line |
| `triage.description_footer` | `default` = agent's "managed by" note, `none` = no footer, **any text** = your org's own footer (e.g. `"Do not reply — managed by IT Ops, queue azure-alerts"`) |
| `trackers.jira.enabled` / `trackers.servicenow.enabled` / `trackers.solarwinds.enabled` | Toggle each system (folders under `agent/trackers/`; `template/` = skeleton for your own ITSM) |
| `trackers.jira.closed_states` | Jira statuses that count as closed (recurrence → new ticket) |
| `trackers.servicenow.closed_states` / `resolve_state` | Same for SNOW (OOB states 6/7/8) |
| `trackers.servicenow.comment_field` | `work_notes` (internal) or `comments` (visible) |
| `trackers.solarwinds.url` / `token_env` | SolarWinds Service Desk (SWSD): regional host (`api/apieu/apiau.samanage.com`) + Bearer JWT env var |
| `notify.teams_webhook_url` / env `TEAMS_WEBHOOK_URL` | Optional Teams card per creation |
| `state.db_path` | SQLite dedup state |
| `retry.attempts` / `base_seconds` / `max_seconds` | Auto-retry of transient tracker-API failures (timeouts, 5xx, 429) with exponential backoff + jitter |
| `state.retention_days` | Prune processed-Message-ID bookkeeping older than N days (daily, automatic; ticket rows are never pruned) |

## Capacity & resources — how much load it can take (measured, not claimed)

Every number below was measured with this repository's own tools on a shared
Linux VM-class host (Python 3.12, mocks on localhost at ~1 ms/call) and is
reproducible on your machine with one command. Where a figure is arithmetic
rather than a run, it says so.

### Measured on this machine

| Metric | Number | How to reproduce |
|---|---|---|
| Storm throughput (the brain + 3 trackers + state) | **106 emails/sec** — 1,240 emails in 11.7 s, zero loss, zero duplicates | `python tools/load_test.py` |
| One `--once` pass, 121-email storm | **1.5 s wall**, 1.1 s CPU (~9 ms CPU/email) | spool storm + `--config config.mock.yaml --once` |
| Memory (RSS) at idle | ~34 MB peak during an empty pass | same pass, `ru_maxrss` |
| Memory (RSS) under the 121-email storm | **36 MB peak** | same run |
| State DB growth | ~0.3–0.4 KB per processed email — **68 KB** after a 121-email storm, **412 KB** after the 1,240-email load test | `ls -la data/` after either |
| Raw tracker-call overhead against localhost mocks | ~1 ms/call | any `curl http://127.0.0.1:5001/_admin/tickets` loop |

### What that means for real workloads

| Workload | What the defaults do |
|---|---|
| 1,000 alerts/day (~42/hour) | ~2% of one core, a few MB of DB growth per day, minutes of total tracker-API time. Trivial. |
| 10,000 emails/day | Still one small VM: ~7 emails/min steady state, DB grows ~3–4 MB/day (bookkeeping pruned after `retention_days`) |
| 72,000 emails/day | The mailbox-side ceiling at defaults (`max_emails: 50` × 60 polls/hour ≈ 3,000/hour) — raise `max_emails` to go higher |
| A 1,200-email backlog | Drains in ~24 min at defaults (24 full cycles × 60 s; a full batch triggers the next poll immediately, so it is not pace-limited by the interval) |

**Real Jira/ServiceNow latency is the real limit, not the code.** The 106/sec
figure is against local mocks. Real tracker APIs answer in ~100–500 ms, and the
agent makes ~2–4 tracker calls per email sequentially: pessimistically ~1 s per
email → still ~3,000 emails/hour, i.e. a 1,000-alert day costs ~20 minutes of
total API time spread over the day. You will hit alert volume and vendor API
quotas long before the agent struggles, and `retry.*` absorbs the rare 429.

### Minimum host requirements

- **Python 3.10+** (CI runs 3.12). Dependencies: `requests` + `PyYAML` — nothing else.
- **RAM: 256 MB free is generous** (measured peak 36 MB; the Python interpreter is most of it).
- **Disk: ~40 MB** for the venv + dependencies; state DB stays in KB–MB range for months of alerts; logs capped at 20 MB (5 MB × 3 rotations, when `log_file` is set).
- **Network**: outbound IMAP (993) + HTTPS to the tracker APIs. No inbound ports needed in mailbox mode; the optional Foundry API listens on the port you give it (default 8080).
- Any 1-vCPU VM, container, or laptop is already oversized. There is no database server to size — SQLite (WAL) ships inside the state file.

### The four knobs that change capacity

| Knob | Default | Effect |
|---|---|---|
| `email.imap.max_emails` | 50 | Emails fetched per cycle. Hourly ceiling ≈ `max_emails × 3600 / interval_seconds`. Raise to 200–500 for backlogs; each batch runs in ~1–2 s. |
| `--interval` (loop) | 60 s | Poll cadence. Lower to 30 s for snappier steady state; cycles back off ×1→×10 automatically when nothing arrives. |
| `triage.min_comment_interval_minutes` | 10 | Duplicate-comment rate limit. Only affects comment volume on tickets, not throughput. |
| `state.retention_days` | 90 | Prunes processed-Message-ID bookkeeping daily; the state DB therefore does not grow forever. Ticket history rows are kept (audit trail) and are tiny. |

### Scale-out and concurrency rules (read before running two instances)

- **One instance per mailbox AND per `state.db_path`.** Two instances polling the same mailbox are safe against double tickets (Message-ID + fingerprint dedup), but they race on ticket creation and split the occurrence counters — don't. Scale UP with the knobs above first; the single-threaded brain is not the bottleneck.
- **Multiple mailboxes** (per team, per environment): run one instance each, each with its own config and its own `state.db_path` (e.g. `data/agent_state_eu.db`). That is the supported horizontal scale.
- **Foundry/API mode** (`agent.api.py`) is deliberately single-threaded so the SQLite state stays consistent: a caller sees ~20–100 requests/sec against fast trackers; sequence high-volume callers or point them at the mailbox path. Two API instances are fine only with separate `state.db_path`s.
- **Sharing one state DB between the mailbox loop and the API path is supported** (WAL absorbs the concurrent reader/writer, 5 s busy timeout) and makes both lanes share dedup memory — decide deliberately per config (see the Enterprise guide, Table 3d).

Want bigger numbers? Re-measure on your hardware any time:
`python tools/load_test.py --alerts 2000` scales the storm up.

## Running forever (production notes)

Built for sustained 1000+ alerts/day operation — verified, not claimed:

```bash
python tools/load_test.py        # 1240-email storm -> LOAD TEST PASSED (106 emails/sec)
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
(`.github/workflows/ci.yml`) that runs the 29-check end-to-end suite, the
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

