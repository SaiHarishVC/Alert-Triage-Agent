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
  config.py        YAML config + env-var secrets + validation
  alert.py         Alert model + fingerprint
  email_in.py      IMAP / spool ingestion + Azure Monitor email parser
  state.py         SQLite state store (current tickets + history)
  dispatcher.py    THE BRAIN: create / comment / recreate / auto-resolve
  trackers/jira.py Jira REST v2 (create, status, comment, transition)
  trackers/snow.py ServiceNow Table API (create, status, comment, resolve)
  notify.py        Optional Teams message card
mock/              In-memory mock Jira / ServiceNow / Teams + demo email generator
tests/test_flow.py End-to-end test (26 checks) against the mocks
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

Starts the mock Jira/ServiceNow/Teams servers, runs 26 lifecycle checks
(create → duplicate comments → close → recurrence new-ticket → resolved email →
disabled tracker → rate limit) and prints `RESULT: 26/26 checks passed`.

### 3. Manual demo (see the agent work)

```bash
# terminal 1-3: start the mock systems
python mock/mock_jira.py            # :5001
python mock/mock_snow.py            # :5002
python mock/mock_teams.py           # :5003

# generate 5 sample Azure Monitor alert emails into spool/
python mock/gen_alert_emails.py --dir spool

# run one pass of the agent
python -m agent.main --config config.mock.yaml --once

# inspect results (mock admin endpoints)
curl http://127.0.0.1:5001/_admin/tickets | python -m json.tool   # Jira
curl http://127.0.0.1:5002/_admin/tickets | python -m json.tool   # ServiceNow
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

## Configuration reference (key options)

| Key | Meaning |
|---|---|
| `email.source` | `imap` (poll mailbox) or `spool` (process `.eml` folder — testing) |
| `email.imap.*` | Host, port, mailbox, user; password via `password_env` |
| `fingerprint.mode` | `smart` = rule+resource (recommended), `subject` = normalized subject |
| `triage.min_comment_interval_minutes` | Rate limit for duplicate comments (0 = every duplicate) |
| `trackers.jira.enabled` / `trackers.servicenow.enabled` | Toggle each system |
| `trackers.jira.closed_states` | Jira statuses that count as closed (recurrence → new ticket) |
| `trackers.servicenow.closed_states` / `resolve_state` | Same for SNOW (OOB states 6/7/8) |
| `trackers.servicenow.comment_field` | `work_notes` (internal) or `comments` (visible) |
| `notify.teams_webhook_url` / env `TEAMS_WEBHOOK_URL` | Optional Teams card per creation |
| `state.db_path` | SQLite dedup state |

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
  subject line, but re-verify after Azure updates. An HTTP-webhook ingestion (Action
  Group → Logic App/Function → POST to the agent) is a possible future extension if
  you ever want to stop depending on email format.
- Secrets only via env vars; nothing sensitive is written to the state DB.
