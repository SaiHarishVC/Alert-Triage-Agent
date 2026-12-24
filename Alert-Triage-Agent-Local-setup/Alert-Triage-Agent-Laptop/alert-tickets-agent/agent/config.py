"""Configuration loading (YAML) with env-var support for secrets."""

from __future__ import annotations

import os
import yaml


class ConfigError(Exception):
    pass


def load(path: str) -> dict:
    load_env_file(path)
    with open(path, "r", encoding="utf-8") as fh:
        return from_dict(yaml.safe_load(fh) or {})


def load_env_file(config_path: str) -> str | None:
    """Load KEY=VALUE pairs from a .env file sitting next to the config file.
    Windows-proof way to keep secrets (no setx / terminal session needed):
    real environment variables always win - the file never overrides them."""
    env_path = os.path.join(os.path.dirname(os.path.abspath(config_path)), ".env")
    if not os.path.isfile(env_path):
        return None
    with open(env_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)
    return env_path


def from_dict(raw: dict) -> dict:
    cfg = raw or {}

    email_cfg = cfg.setdefault("email", {})
    email_cfg.setdefault("source", "spool")
    if email_cfg["source"] not in ("imap", "spool"):
        raise ConfigError(f"email.source must be 'imap' or 'spool', got {email_cfg['source']!r}")
    email_cfg.setdefault("spool_dir", "spool")
    email_cfg.setdefault("processed_dir", "spool/processed")
    email_cfg.setdefault("mark_seen", True)
    email_cfg.setdefault("imap", {})
    if email_cfg["source"] == "imap" and not email_cfg["imap"].get("host"):
        raise ConfigError("email.imap.host is required when email.source=imap")

    cfg.setdefault("fingerprint", {}).setdefault("mode", "smart")
    triage = cfg.setdefault("triage", {})
    triage.setdefault("min_comment_interval_minutes", 10)
    # Ticket-description controls (org branding) - see agent/trackers/renderers.py
    triage.setdefault("show_fingerprint", True)
    triage.setdefault("show_previous_ticket", True)
    triage.setdefault("show_related_tickets", True)
    triage.setdefault("description_footer", "default")
    if not isinstance(triage["description_footer"], (str, bool, type(None))):
        raise ConfigError(
            "triage.description_footer must be 'default', 'none' or your own text"
        )

    trackers = cfg.setdefault("trackers", {})
    trackers.setdefault("jira", {"enabled": False})
    trackers.setdefault("servicenow", {"enabled": False})
    enabled = [n for n, t in trackers.items() if t.get("enabled")]
    if not enabled:
        raise ConfigError(
            "No tracker enabled — enable at least one of trackers.jira / trackers.servicenow "
            "(set enabled: true, or enabled: false to skip that system)."
        )
    jira = trackers["jira"]
    jira.setdefault("closed_states", ["Resolved", "Closed", "Done"])
    jira.setdefault("issue_type", "Incident")
    if jira.get("enabled") and not (jira.get("url") and jira.get("project_key")):
        raise ConfigError("trackers.jira needs url and project_key")
    snow = trackers["servicenow"]
    snow.setdefault("closed_states", ["Resolved", "Closed", "Canceled"])
    snow.setdefault("table", "incident")
    snow.setdefault("comment_field", "work_notes")
    snow.setdefault("resolve_state", "6")
    if snow.get("enabled") and not snow.get("url"):
        raise ConfigError("trackers.servicenow needs url")

    cfg.setdefault("state", {}).setdefault("db_path", "data/agent_state.db")
    cfg.setdefault("notify", {}).setdefault("teams_webhook_url_env", "TEAMS_WEBHOOK_URL")
    cfg.setdefault("log_level", "INFO")
    return cfg


def secret(value: str | None, env_var: str | None) -> str:
    """Resolve a secret: config value first, then the environment variable named by it."""
    if value:
        return value
    if env_var and os.environ.get(env_var):
        return os.environ[env_var]
    return ""
