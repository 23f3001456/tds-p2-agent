# TDS 2026-09 Project 2 Telegram Automation Agent

Reliable, 24/7 Telethon automation agent for `@tdsiitmbot` and the **AS TDS 26T3** P2 group.

## Project Structure

- `agent.py` — Telethon runtime, event handlers, retry backoff, CLI (`--login`, `--self-check`, `--dry-run`).
- `config.py` — Strict environment variable loader (`.env` supported).
- `db.py` — SQLite WAL store for deduplication, outbound reply tracking, and Agent Relay state.
- `logging_setup.py` — Rotating JSON-lines logging to `agent.log` with secret redaction.
- `handlers/git_hash.py` — Exact UTF-8 Git blob SHA-1 computation (no trailing newline) + temp-repo `git hash-object` verification.
- `handlers/parsers.py` — Fail-closed message classifier, strict blocklist, and sample-verified regex parsers.
- `handlers/relay.py` — Persistent Agent Relay fragment collector & validator (`1st-2nd-3rd`).
- `test_handlers.py` — Unit tests covering all sample messages, Git blob hashes, blocklist, relay, DB, retries, and redaction.
- `tds-agent.service` — Hardened systemd unit file for Ubuntu Linux VPS.

## Ubuntu VPS Deployment Steps

```bash
# 1. System prerequisites
sudo apt update && sudo apt install -y python3.11 python3.11-venv git jq

# 2. Create dedicated non-root user and directories
sudo useradd --system --create-home --shell /usr/sbin/nologin tdsagent || true
sudo mkdir -p /opt/tds-p2-agent/{data,logs}
# Copy project files into /opt/tds-p2-agent, then set ownership:
sudo chown -R tdsagent:tdsagent /opt/tds-p2-agent

# 3. Create virtualenv and install dependencies
cd /opt/tds-p2-agent
sudo -u tdsagent python3.11 -m venv .venv
sudo -u tdsagent .venv/bin/pip install --upgrade pip
sudo -u tdsagent .venv/bin/pip install -r requirements.txt

# 4. Configure secrets strictly via .env
sudo -u tdsagent cp .env.example .env
sudo chmod 600 .env
sudo nano .env   # Fill in TG_API_ID, TG_API_HASH, TG_SESSION_PATH

# 5. Run unit tests and offline self-check
sudo -u tdsagent .venv/bin/pytest -v test_handlers.py
sudo -u tdsagent .venv/bin/python agent.py --self-check

# 6. One-time interactive Telegram login (creates the session file)
sudo -u tdsagent .venv/bin/python agent.py --login
sudo chmod 600 /opt/tds-p2-agent/data/*.session

# 7. Install and start the systemd service
sudo cp tds-agent.service /etc/systemd/system/tds-agent.service
sudo systemctl daemon-reload
sudo systemctl enable --now tds-agent
sudo systemctl status tds-agent
```

## Verify with `/test_agent`

1. Keep the agent running (`sudo systemctl status tds-agent` shows `active (running)`).
2. From your own Telegram app, open a DM with `@tdsiitmbot` and send `/test_agent`.
3. Watch the agent automatically extract the practice line, verify its Git blob hash in a temporary git repo, and reply `/test_agent <HASH>`.
4. Confirm in `agent.log` that both `test_agent_processed` and `bot_reply` (if `@tdsiitmbot` replies to your answer) appear cleanly.

## Monitor Logs

```bash
# Live systemd journal
sudo journalctl -u tds-agent -f

# Live structured JSON logs
tail -f /opt/tds-p2-agent/logs/agent.log

# Pretty-printed view with jq
tail -f /opt/tds-p2-agent/logs/agent.log | jq .
```
