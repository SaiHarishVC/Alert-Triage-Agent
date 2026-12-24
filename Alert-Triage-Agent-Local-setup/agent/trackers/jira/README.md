# Jira tracker

Files alerts into Jira Cloud/Server via REST API v2 with Basic auth
(email + API token).

## Config

```yaml
trackers:
  jira:
    enabled: true
    url: https://YOURSITE.atlassian.net
    user: you@example.com          # email that owns the API token
    token_env: JIRA_TOKEN          # or token: <value> (not recommended)
    project_key: ALERT             # the KEY from the ticket URL, NOT the project name
    issue_type: Task               # a type the project actually offers
    closed_states: [Resolved, Closed, Done]
```

## Notes

- `project_key` must be the exact KEY shown in the issue URL
  (`https://YOURSITE.atlassian.net/browse/ALERT-1` -> `ALERT`). Using the
  project display name fails with a 400 "target project doesn't exist".
- `issue_type` must exist in the project; free team-managed projects offer
  `Task` (an invalid type fails with a 400 naming the field).
- `closed_states` are the live status names your workflow uses; a ticket in
  any of them is treated as closed and the next fire opens a NEW ticket that
  references this one.
- Every status decision re-checks the LIVE status in Jira, so tickets your
  team closes manually are respected immediately.
