"""Structured logging setup with JSON-lines file output and secret redaction."""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

STANDARD_LOG_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class SecretRedactionFilter(logging.Filter):
    """Redacts known secret strings from log messages and extra fields."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s and len(s) >= 6]

    def _redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            redacted = value
            for secret in self._secrets:
                if secret in redacted:
                    redacted = redacted.replace(secret, "[REDACTED]")
            return redacted
        if isinstance(value, dict):
            return {k: self._redact_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact_value(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self._redact_value(v) for v in value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        if isinstance(record.msg, str):
            record.msg = self._redact_value(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = self._redact_value(record.args)
            elif isinstance(record.args, tuple):
                record.args = tuple(self._redact_value(a) for a in record.args)
        for key in list(record.__dict__.keys()):
            if key not in STANDARD_LOG_RECORD_ATTRS:
                record.__dict__[key] = self._redact_value(record.__dict__[key])
        return True


class JsonLineFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in STANDARD_LOG_RECORD_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class ConsoleFormatter(logging.Formatter):
    """Human-readable formatter suitable for systemd/journald output."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        base = f"{ts} [{record.levelname}] {record.name}: {record.getMessage()}"
        extras = {
            k: v
            for k, v in record.__dict__.items()
            if k not in STANDARD_LOG_RECORD_ATTRS and not k.startswith("_")
        }
        if extras:
            kv = " ".join(f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in extras.items())
            base = f"{base} | {kv}"
        if record.exc_info:
            base = f"{base}\n{self.formatException(record.exc_info)}"
        return base


def setup_logging(
    log_file: str = "agent.log",
    level: str = "INFO",
    secrets_to_redact: list[str] | None = None,
) -> logging.Logger:
    """Configure root logging with JSON rotating file output and stdout stream."""
    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    root_logger.handlers.clear()

    redactor = SecretRedactionFilter(secrets=secrets_to_redact)

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(JsonLineFormatter())
    file_handler.addFilter(redactor)

    console_handler = logging.StreamHandler(stream=sys.stdout)
    console_handler.setFormatter(ConsoleFormatter())
    console_handler.addFilter(redactor)

    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)

    # Keep noisy third-party loggers at WARNING unless DEBUG is explicitly requested.
    if root_logger.level > logging.DEBUG:
        logging.getLogger("telethon").setLevel(logging.WARNING)

    return logging.getLogger("tds_agent")
