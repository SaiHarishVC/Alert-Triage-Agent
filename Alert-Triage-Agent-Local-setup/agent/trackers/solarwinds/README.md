# SolarWinds Service Desk tracker

Files incidents into SolarWinds Service Desk (SWSD, formerly Samanage) via
its REST API v2.1.

## Config

```yaml
trackers:
  solarwinds:
    enabled: true
    url: https://api.samanage.com    # US | https://apieu.samanage.com (EU) | https://apiau.samanage.com (APJ)
    token_env: SOLARWINDS_TOKEN
    priority: High                   # optional - name or numeric id (account-specific)
    requester_email: itsm@contoso.com
    closed_states: [Resolved, Closed]
    resolve_state: Resolved
```

## Token

An admin generates a JWT per user: **Setup > Users & Groups > Users > open the
user > Actions > Generate JSON Web Token**. The token inherits that user's
role, so the user must be allowed to create incidents. Put the token into the
env var named by `token_env` (or a `.env` file next to the config). Regenerating
a token invalidates the previous one. Auth failures come back as 401.

## Notes

- The create field for the ticket title is **`name`** (there is no `title`).
- State and priority numeric ids are account-specific (admins can customize
  states). The agent matches closed states by NAME (`closed_states`) and sends
  the priority as configured - check one real incident via
  `GET /incidents.json` if your account rejects the name.
- Rate limits: 1000-1500 API calls/min by plan - the agent's few calls per
  alert are nowhere near it.
- Auto-close (`transition_to_closed`) sends the state NAME and is best-effort;
  it only runs when `triage.auto_resolve_on_resolved: true` (off by default -
  teams normally close tickets themselves).

Source: official SolarWinds ITSM API reference at apidoc.samanage.com and
documentation.solarwinds.com (read December 2026).
