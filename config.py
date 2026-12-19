"""Configuration loader for the TDS P2 Telegram automation agent.

Reads credentials strictly from environment variables (optionally populated
from a local .env file). Never logs or embeds secrets.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


class ConfigError(ValueError):
    """Raised when required environment configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Config:
    api_id: int
    api_hash: str
    session_path: str
    bot_username: str = "tdsiitmbot"
    group_name: str = "AS TDS 26T3"
    group_id: int | None = None
    db_path: str = "tds_agent.db"
    log_file: str = "agent.log"
    log_level: str = "INFO"
    max_retries: int = 4
    retry_base_seconds: float = 1.5
    retry_max_seconds: float = 30.0
    verify_with_git: bool = True
    require_git_verification: bool = False
    dry_run: bool = False


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {value!r}")


def _parse_int(name: str, value: str | None, default: int | None = None) -> int | None:
    if value is None or value.strip() == "":
        return default
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer.") from exc


def _parse_float(name: str, value: str | None, default: float) -> float:
    if value is None or value.strip() == "":
        return default
    try:
        parsed = float(value.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be a number.") from exc
    if parsed <= 0:
        raise ConfigError(f"Environment variable {name} must be positive.")
    return parsed


def load_config(env_file: str | Path | None = None) -> Config:
    """Load and validate configuration from environment variables."""
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    raw_api_id = os.getenv("TG_API_ID", "").strip()
    raw_api_hash = os.getenv("TG_API_HASH", "").strip()
    raw_session_path = os.getenv("TG_SESSION_PATH", "").strip()

    missing = [
        name
        for name, val in (
            ("TG_API_ID", raw_api_id),
            ("TG_API_HASH", raw_api_hash),
            ("TG_SESSION_PATH", raw_session_path),
        )
        if not val
    ]
    if missing:
        raise ConfigError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Copy .env.example to .env and fill in your Telegram credentials."
        )

    api_id = _parse_int("TG_API_ID", raw_api_id)
    if api_id is None or api_id <= 0:
        raise ConfigError("TG_API_ID must be a positive integer.")

    if len(raw_api_hash) < 16:
        raise ConfigError("TG_API_HASH appears malformed (too short).")

    bot_username = os.getenv("TG_BOT_USERNAME", "tdsiitmbot").strip().lstrip("@").lower()
    if not bot_username:
        raise ConfigError("TG_BOT_USERNAME cannot be empty.")

    group_name = os.getenv("TG_GROUP_NAME", "AS TDS 26T3").strip()
    group_id = _parse_int("TG_GROUP_ID", os.getenv("TG_GROUP_ID"))

    max_retries = _parse_int("MAX_RETRIES", os.getenv("MAX_RETRIES"), default=4)
    assert max_retries is not None
    if max_retries < 0:
        raise ConfigError("MAX_RETRIES cannot be negative.")

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper() or "INFO"

    return Config(
        api_id=api_id,
        api_hash=raw_api_hash,
        session_path=raw_session_path,
        bot_username=bot_username,
        group_name=group_name,
        group_id=group_id,
        db_path=os.getenv("SQLITE_DB_PATH", "tds_agent.db").strip() or "tds_agent.db",
        log_file=os.getenv("LOG_FILE", "agent.log").strip() or "agent.log",
        log_level=log_level,
        max_retries=max_retries,
        retry_base_seconds=_parse_float(
            "RETRY_BASE_SECONDS", os.getenv("RETRY_BASE_SECONDS"), 1.5
        ),
        retry_max_seconds=_parse_float(
            "RETRY_MAX_SECONDS", os.getenv("RETRY_MAX_SECONDS"), 30.0
        ),
        verify_with_git=_parse_bool(os.getenv("VERIFY_WITH_GIT"), True),
        require_git_verification=_parse_bool(
            os.getenv("REQUIRE_GIT_VERIFICATION"), False
        ),
        dry_run=_parse_bool(os.getenv("DRY_RUN"), False),
    )
