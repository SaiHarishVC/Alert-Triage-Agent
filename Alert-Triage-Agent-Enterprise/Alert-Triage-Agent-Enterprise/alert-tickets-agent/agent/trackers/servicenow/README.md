# ServiceNow tracker

Files incidents into ServiceNow via the Table API (Basic auth).

## Config

```yaml
trackers:
  servicenow:
    enabled: true
    url: https://YOURINSTANCE.service-now.com
    user: alerts-agent@contoso.com
    password_env: SNOW_PASSWORD    # or password: <value> (not recommended)
    table: incident
    comment_field: work_notes      # internal; use comments for customer-visible
    resolve_state: "6"             # only used with triage.auto_resolve_on_resolved: true
    close_code: Resolved by caller
    close_notes: Auto-resolved by Alert Triage Agent.
```

## Notes

- The agent never closes incidents by default: a `[Resolved]` Azure email
  only posts a RESOLVED comment and your team closes the ticket
  (`triage.auto_resolve_on_resolved: false` is the shipped default).
- `close_code` / `close_notes` matter only when auto-resolve is enabled:
  most instances' data policies reject web-service updates that change
  `state` without them (403 Data Policy Exception).
- `comment_field: work_notes` keeps duplicate-alert noise internal;
  switch to `comments` if your process wants it customer-visible.
