@echo off
rem ============================================================
rem Alert Triage Agent - ONE pass against the real systems.
rem Schedule this file in Task Scheduler every 1 minute, or run
rem it by hand. Secrets must already be set with setx (guide, Part E5).
rem
rem One-time scheduling command (run in an admin Command Prompt):
rem   schtasks /create /tn "AlertAgent" /sc minute /mo 1 /tr "\"C:\absolute\path\to\deploy\run_agent.bat\""
rem ============================================================
cd /d "%~dp0.."
call .venv\Scripts\activate
python -m agent.main --config config.yaml --once
