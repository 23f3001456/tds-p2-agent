"""24/7 Telethon automation agent for IIT Madras TDS 2026-09 Project 2.

Listens to @tdsiitmbot (DM & group) and the configured P2 group ("AS TDS 26T3"),
deduplicates via SQLite, auto-handles awake and /test_agent tasks, coordinates
Agent Relay fragment assembly, and strictly blocks all other task types.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import signal
import sys
from collections.abc import Awaitable, Callable
from typing import TypeVar

from config import Config, ConfigError, load_config
from db import AgentDB
from handlers.git_hash import (
    GitHashVerificationError,
    compute_and_verify_git_blob_hash,
)
from handlers.parsers import (
    AwakeTask,
    BlockedMessage,
    RelayTask,
    TestAgentTask,
    UnknownMessage,
    classify_bot_message,
    format_awake_reply,
    format_relay_group_share,
    format_test_agent_reply,
    parse_group_fragments,
)
from handlers.relay import RelayCoordinator, RelayUpdateResult
from logging_setup import setup_logging

T = TypeVar("T")


def _build_transient_error_types() -> tuple[type[BaseException], ...]:
    """Collect transient network/Telegram exception types safely."""
    error_types: list[type[BaseException]] = [
        asyncio.TimeoutError,
        TimeoutError,
        ConnectionError,
        OSError,
    ]
    try:
        from telethon import errors as tg_errors

        for attr in (
            "ServerError",
            "TimedOutError",
            "RpcCallFailError",
            "RpcMcgetFailError",
            "InterdcCallErrorError",
            "InterdcCallErrorException",
            "NetworkMigrateError",
        ):
            exc_cls = getattr(tg_errors, attr, None)
            if isinstance(exc_cls, type) and issubclass(exc_cls, BaseException):
                error_types.append(exc_cls)
    except ImportError:
        pass
    return tuple(dict.fromkeys(error_types))


TRANSIENT_ERRORS = _build_transient_error_types()


async def retry_transient(
    operation: Callable[[], Awaitable[T]],
    *,
    logger: logging.Logger,
    op_name: str,
    max_retries: int = 4,
    base_seconds: float = 1.5,
    max_seconds: float = 30.0,
    task_id: str | None = None,
) -> T:
    """Retry an async Telegram call only for transient network/server errors.

    Never retries validation, parsing, or format errors.
    """
    flood_wait_cls: type[BaseException] | None = None
    try:
        from telethon.errors import FloodWaitError

        flood_wait_cls = FloodWaitError
    except ImportError:
        pass

    attempt = 0
    while True:
        try:
            return await operation()
        except Exception as exc:
            if flood_wait_cls is not None and isinstance(exc, flood_wait_cls):
                wait_seconds = int(getattr(exc, "seconds", 5)) + 1
                if attempt >= max_retries or wait_seconds > 300:
                    logger.error(
                        "FloodWaitError exceeded retry policy",
                        extra={
                            "event": "flood_wait_abort",
                            "op_name": op_name,
                            "task_id": task_id,
                            "wait_seconds": wait_seconds,
                            "attempt": attempt,
                        },
                    )
                    raise
                attempt += 1
                logger.warning(
                    "Telegram FloodWait encountered; backing off",
                    extra={
                        "event": "flood_wait_retry",
                        "op_name": op_name,
                        "task_id": task_id,
                        "wait_seconds": wait_seconds,
                        "attempt": attempt,
                    },
                )
                await asyncio.sleep(wait_seconds)
                continue

            if not isinstance(exc, TRANSIENT_ERRORS) or attempt >= max_retries:
                raise

            attempt += 1
            delay = min(max_seconds, base_seconds * (2 ** (attempt - 1)))
            logger.warning(
                "Transient error during Telegram operation; retrying",
                extra={
                    "event": "transient_retry",
                    "op_name": op_name,
                    "task_id": task_id,
                    "attempt": attempt,
                    "delay_seconds": delay,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            await asyncio.sleep(delay)


def _preview_text(text: str, limit: int = 500) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "... [truncated]"


def _format_sender_name(sender: object | None, fallback_id: int | None) -> str:
    if sender is None:
        return f"user_{fallback_id}" if fallback_id is not None else "unknown"
    first = (getattr(sender, "first_name", None) or "").strip()
    last = (getattr(sender, "last_name", None) or "").strip()
    username = (getattr(sender, "username", None) or "").strip()
    full = " ".join(part for part in (first, last) if part)
    if full and username:
        return f"{full} (@{username})"
    if full:
        return full
    if username:
        return f"@{username}"
    return f"user_{fallback_id}" if fallback_id is not None else "unknown"


class TDSAgent:
    """Core runtime orchestrating Telethon events, SQLite state, and task handlers."""

    def __init__(self, config: Config, db: AgentDB, logger: logging.Logger) -> None:
        from telethon import TelegramClient

        self.config = config
        self.db = db
        self.logger = logger
        self.relay = RelayCoordinator(db)
        self.client = TelegramClient(
            config.session_path,
            config.api_id,
            config.api_hash,
            auto_reconnect=True,
            connection_retries=-1,
            retry_delay=5,
        )
        self.me_id: int | None = None
        self.me_name: str = "Amit"
        self.bot_id: int | None = None
        self.group_id: int | None = config.group_id
        self._stop_event = asyncio.Event()
        # Prevent concurrent duplicate processing of the same task in-flight.
        self._task_lock = asyncio.Lock()

    async def _send_saved_message_alert(
        self,
        title: str,
        details: str,
        *,
        task_id: str | None = None,
    ) -> None:
        alert_text = f"[TDS Agent] {title}\n{details}"
        if self.config.dry_run:
            self.logger.info(
                "DRY_RUN: would send Saved Messages alert",
                extra={
                    "event": "dry_run_alert",
                    "task_id": task_id,
                    "computed_output": _preview_text(alert_text, 400),
                },
            )
            return

        async def _send() -> None:
            await self.client.send_message("me", alert_text, link_preview=False)

        try:
            await retry_transient(
                _send,
                logger=self.logger,
                op_name="send_saved_message_alert",
                max_retries=self.config.max_retries,
                base_seconds=self.config.retry_base_seconds,
                max_seconds=self.config.retry_max_seconds,
                task_id=task_id,
            )
        except Exception:
            self.logger.exception(
                "Failed to send Saved Messages alert",
                extra={"event": "alert_failed", "task_id": task_id},
            )

    async def _send_bot_reply(
        self,
        chat_id: int,
        reply_to_msg_id: int | None,
        text: str,
        *,
        task_id: str,
        task_type: str,
    ) -> int | None:
        if self.config.dry_run:
            self.logger.info(
                "DRY_RUN: would reply to bot",
                extra={
                    "event": "dry_run_reply",
                    "task_id": task_id,
                    "task_type": task_type,
                    "chat_id": chat_id,
                    "reply_to_msg_id": reply_to_msg_id,
                    "computed_output": text,
                },
            )
            return None

        async def _send():
            return await self.client.send_message(
                chat_id,
                text,
                reply_to=reply_to_msg_id,
                link_preview=False,
            )

        sent = await retry_transient(
            _send,
            logger=self.logger,
            op_name="send_bot_reply",
            max_retries=self.config.max_retries,
            base_seconds=self.config.retry_base_seconds,
            max_seconds=self.config.retry_max_seconds,
            task_id=task_id,
        )
        sent_id = int(sent.id)
        self.db.record_outbound_message(
            sent_message_id=sent_id,
            chat_id=chat_id,
            task_id=task_id,
            task_type=task_type,
            payload=text,
        )
        return sent_id

    async def _post_to_group(
        self,
        text: str,
        *,
        task_id: str,
    ) -> int | None:
        if self.group_id is None:
            await self._resolve_group()
        if self.group_id is None:
            self.logger.error(
                "Cannot post relay fragment: P2 group not resolved",
                extra={
                    "event": "group_unresolved",
                    "task_id": task_id,
                    "group_name": self.config.group_name,
                },
            )
            await self._send_saved_message_alert(
                f"Relay {task_id} needs manual post",
                (
                    f"Could not find group '{self.config.group_name}'. "
                    f"Please post manually:\n{text}\n"
                    "(You can set TG_GROUP_ID in .env to pin the group ID.)"
                ),
                task_id=task_id,
            )
            return None

        if self.config.dry_run:
            self.logger.info(
                "DRY_RUN: would post to P2 group",
                extra={
                    "event": "dry_run_group_post",
                    "task_id": task_id,
                    "group_id": self.group_id,
                    "computed_output": text,
                },
            )
            return None

        target_group_id = self.group_id

        async def _send():
            return await self.client.send_message(
                target_group_id,
                text,
                link_preview=False,
            )

        sent = await retry_transient(
            _send,
            logger=self.logger,
            op_name="post_to_group",
            max_retries=self.config.max_retries,
            base_seconds=self.config.retry_base_seconds,
            max_seconds=self.config.retry_max_seconds,
            task_id=task_id,
        )
        return int(sent.id)

    async def _resolve_entities(self) -> None:
        me = await retry_transient(
            lambda: self.client.get_me(),
            logger=self.logger,
            op_name="get_me",
            max_retries=self.config.max_retries,
            base_seconds=self.config.retry_base_seconds,
            max_seconds=self.config.retry_max_seconds,
        )
        self.me_id = int(me.id)
        self.me_name = (getattr(me, "first_name", None) or "Amit").strip() or "Amit"

        bot = await retry_transient(
            lambda: self.client.get_entity(self.config.bot_username),
            logger=self.logger,
            op_name="resolve_bot",
            max_retries=self.config.max_retries,
            base_seconds=self.config.retry_base_seconds,
            max_seconds=self.config.retry_max_seconds,
        )
        self.bot_id = int(bot.id)
        self.logger.info(
            "Resolved target bot entity",
            extra={
                "event": "bot_resolved",
                "bot_username": f"@{self.config.bot_username}",
                "bot_id": self.bot_id,
            },
        )
        await self._resolve_group()

    async def _resolve_group(self) -> None:
        if self.config.group_id is not None:
            self.group_id = self.config.group_id
            self.logger.info(
                "Using configured TG_GROUP_ID",
                extra={
                    "event": "group_resolved",
                    "group_name": self.config.group_name,
                    "group_id": self.group_id,
                },
            )
            return

        target_exact = self.config.group_name.strip()
        target_lower = target_exact.lower()
        exact_matches: list[tuple[int, str]] = []
        ci_matches: list[tuple[int, str]] = []

        async for dialog in self.client.iter_dialogs():
            if not (dialog.is_group or dialog.is_channel):
                continue
            title = (dialog.name or "").strip()
            if title == target_exact:
                exact_matches.append((int(dialog.id), title))
            elif title.lower() == target_lower:
                ci_matches.append((int(dialog.id), title))

        matches = exact_matches or ci_matches
        if len(matches) == 1:
            self.group_id = matches[0][0]
            self.logger.info(
                "Resolved P2 group dialog",
                extra={
                    "event": "group_resolved",
                    "group_name": matches[0][1],
                    "group_id": self.group_id,
                },
            )
        elif len(matches) > 1:
            self.logger.warning(
                "Multiple groups matched configured TG_GROUP_NAME; set TG_GROUP_ID to disambiguate",
                extra={
                    "event": "group_ambiguous",
                    "group_name": target_exact,
                    "candidate_ids": [m[0] for m in matches],
                },
            )
        else:
            self.logger.warning(
                "P2 group not found in dialogs yet; will retry dynamically on incoming messages",
                extra={"event": "group_not_found", "group_name": target_exact},
            )

    def _is_target_bot_sender(self, sender_id: int | None, sender: object | None) -> bool:
        if self.bot_id is not None and sender_id == self.bot_id:
            return True
        username = (getattr(sender, "username", None) or "").strip().lstrip("@").lower()
        return username == self.config.bot_username

    def _is_target_group_chat(self, chat_id: int, chat: object | None) -> bool:
        if self.group_id is not None:
            return chat_id == self.group_id
        title = (getattr(chat, "title", None) or "").strip()
        if title and title.lower() == self.config.group_name.strip().lower():
            self.group_id = chat_id
            self.logger.info(
                "Dynamically resolved P2 group from incoming message",
                extra={
                    "event": "group_resolved",
                    "group_name": title,
                    "group_id": chat_id,
                },
            )
            return True
        return False

    async def _finalize_relay_if_ready(self, result: RelayUpdateResult) -> None:
        if result.status == "ready" and result.relay_id and result.answer_text:
            target_chat_id = self.bot_id
            if target_chat_id is None:
                bot = await self.client.get_entity(self.config.bot_username)
                target_chat_id = int(bot.id)
                self.bot_id = target_chat_id

            if self.db.is_task_completed(result.relay_id):
                self.logger.info(
                    "Relay already completed; skipping duplicate submission",
                    extra={"event": "relay_dedup", "task_id": result.relay_id},
                )
                return

            sent_id = await self._send_bot_reply(
                chat_id=target_chat_id,
                reply_to_msg_id=result.dm_message_id,
                text=result.answer_text,
                task_id=result.relay_id,
                task_type="relay",
            )
            status = "dry_run" if self.config.dry_run else "submitted"
            if not self.config.dry_run:
                self.db.mark_relay_submitted(
                    result.relay_id,
                    result.assembled_fragments or result.answer_text,
                )
            self.db.upsert_task(
                task_id=result.relay_id,
                task_type="relay",
                status=status,
                computed_output=result.answer_text,
            )
            self.logger.info(
                "Submitted assembled Agent Relay answer",
                extra={
                    "event": "relay_submitted",
                    "task_id": result.relay_id,
                    "computed_output": result.answer_text,
                    "sent_message_id": sent_id,
                    "dry_run": self.config.dry_run,
                },
            )
            await self._send_saved_message_alert(
                f"Agent Relay {'DRY RUN' if self.config.dry_run else 'submitted'}: {result.relay_id}",
                f"Sent to @{self.config.bot_username}: {result.answer_text}",
                task_id=result.relay_id,
            )
        elif result.status in {"conflict", "ambiguous_relay", "invalid_bundle"}:
            self.logger.warning(
                "Agent Relay requires manual attention",
                extra={
                    "event": f"relay_{result.status}",
                    "task_id": result.relay_id,
                    "detail": result.detail,
                },
            )
            await self._send_saved_message_alert(
                f"Agent Relay attention needed ({result.status})",
                f"Task: {result.relay_id or 'unknown'}\nDetail: {result.detail}",
                task_id=result.relay_id,
            )
        else:
            self.logger.info(
                "Agent Relay update processed",
                extra={
                    "event": f"relay_{result.status}",
                    "task_id": result.relay_id,
                    "detail": result.detail,
                },
            )

    async def _handle_bot_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        is_private: bool,
        reply_to_msg_id: int | None,
        text: str,
    ) -> None:
        if self.db.is_message_processed(chat_id, message_id):
            return

        source_label = "DM" if is_private else f"group:{self.config.group_name}"
        parsed = classify_bot_message(text)

        # If this is an unrecognized reply to one of our own automated answers,
        # record it as a bot confirmation/error reply without spamming alerts.
        if isinstance(parsed, UnknownMessage) and reply_to_msg_id is not None:
            outbound = self.db.get_outbound_message(reply_to_msg_id)
            if outbound is not None:
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_id=outbound.task_id,
                    task_type="bot_reply",
                    status="logged",
                    notes=_preview_text(text, 400),
                )
                self.logger.info(
                    "Received bot confirmation/error reply",
                    extra={
                        "event": "bot_reply",
                        "task_id": outbound.task_id,
                        "task_type": outbound.task_type,
                        "source": source_label,
                        "message_id": message_id,
                        "reply_to_msg_id": reply_to_msg_id,
                        "bot_reply": _preview_text(text, 500),
                    },
                )
                return

        if isinstance(parsed, BlockedMessage):
            self.db.record_message(
                chat_id=chat_id,
                message_id=message_id,
                task_type="blocked",
                status="alerted",
                notes=f"rule={parsed.reason}",
            )
            self.logger.warning(
                "Blocked task detected; never auto-submitting",
                extra={
                    "event": "task_blocked",
                    "rule": parsed.reason,
                    "source": source_label,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "preview": _preview_text(text, 300),
                },
            )
            await self._send_saved_message_alert(
                f"Blocked task ({parsed.reason})",
                (
                    f"Source: @{self.config.bot_username} ({source_label})\n"
                    f"Message ID: {message_id}\n"
                    f"Action: Logged only (no auto-submit)\n\n"
                    f"{_preview_text(text)}"
                ),
            )
            return

        if isinstance(parsed, UnknownMessage):
            self.db.record_message(
                chat_id=chat_id,
                message_id=message_id,
                task_type="unknown",
                status="alerted",
                notes=parsed.reason,
            )
            self.logger.info(
                "Unrecognized message from bot; alerting Saved Messages only",
                extra={
                    "event": "task_unknown",
                    "reason": parsed.reason,
                    "source": source_label,
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "preview": _preview_text(text, 300),
                },
            )
            await self._send_saved_message_alert(
                f"Unrecognized bot message ({parsed.reason})",
                (
                    f"Source: @{self.config.bot_username} ({source_label})\n"
                    f"Message ID: {message_id}\n"
                    f"Action: Logged only (no auto-submit)\n\n"
                    f"{_preview_text(text)}"
                ),
            )
            return

        if isinstance(parsed, AwakeTask):
            if self.db.is_task_completed(parsed.task_id):
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_id=parsed.task_id,
                    task_type="awake",
                    status="deduplicated",
                )
                self.logger.info(
                    "Duplicate awake task skipped",
                    extra={"event": "task_dedup", "task_id": parsed.task_id, "message_id": message_id},
                )
                return

            try:
                blob_hash, git_verified = compute_and_verify_git_blob_hash(
                    parsed.target_line,
                    filename="awake.txt",
                    verify_with_git=self.config.verify_with_git,
                    require_git=self.config.require_git_verification,
                )
            except GitHashVerificationError as exc:
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_id=parsed.task_id,
                    task_type="awake",
                    status="error",
                    notes=str(exc),
                )
                self.logger.error(
                    "Git blob hash verification failed for awake task",
                    extra={"event": "awake_verify_failed", "task_id": parsed.task_id, "error": str(exc)},
                )
                await self._send_saved_message_alert(
                    f"Awake task error: {parsed.task_id}",
                    f"Verification failed; did NOT submit.\nError: {exc}",
                    task_id=parsed.task_id,
                )
                return

            reply_text = format_awake_reply(parsed, blob_hash)
            sent_id = await self._send_bot_reply(
                chat_id=chat_id,
                reply_to_msg_id=message_id,
                text=reply_text,
                task_id=parsed.task_id,
                task_type="awake",
            )
            status = "dry_run" if self.config.dry_run else "submitted"
            self.db.upsert_task(
                task_id=parsed.task_id,
                task_type="awake",
                status=status,
                computed_output=reply_text,
                source_chat_id=chat_id,
                source_message_id=message_id,
            )
            self.db.record_message(
                chat_id=chat_id,
                message_id=message_id,
                task_id=parsed.task_id,
                task_type="awake",
                status=status,
                computed_output=reply_text,
            )
            self.logger.info(
                "Processed awake task",
                extra={
                    "event": "awake_processed",
                    "task_id": parsed.task_id,
                    "source": source_label,
                    "message_id": message_id,
                    "sent_message_id": sent_id,
                    "target_line": parsed.target_line,
                    "computed_output": reply_text,
                    "git_verified": git_verified,
                    "dry_run": self.config.dry_run,
                },
            )
            return

        if isinstance(parsed, TestAgentTask):
            try:
                blob_hash, git_verified = compute_and_verify_git_blob_hash(
                    parsed.target_line,
                    filename="test_agent.txt",
                    verify_with_git=self.config.verify_with_git,
                    require_git=self.config.require_git_verification,
                )
            except GitHashVerificationError as exc:
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_type="test_agent",
                    status="error",
                    notes=str(exc),
                )
                self.logger.error(
                    "Git blob hash verification failed for /test_agent",
                    extra={"event": "test_agent_verify_failed", "error": str(exc)},
                )
                await self._send_saved_message_alert(
                    "/test_agent error",
                    f"Verification failed; did NOT submit.\nError: {exc}",
                )
                return

            task_id = f"test_agent-{blob_hash[:10]}"
            if self.db.is_task_completed(task_id):
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_id=task_id,
                    task_type="test_agent",
                    status="deduplicated",
                )
                self.logger.info(
                    "Duplicate /test_agent challenge skipped",
                    extra={"event": "task_dedup", "task_id": task_id, "message_id": message_id},
                )
                return

            reply_text = format_test_agent_reply(blob_hash)
            sent_id = await self._send_bot_reply(
                chat_id=chat_id,
                reply_to_msg_id=message_id,
                text=reply_text,
                task_id=task_id,
                task_type="test_agent",
            )
            status = "dry_run" if self.config.dry_run else "submitted"
            self.db.upsert_task(
                task_id=task_id,
                task_type="test_agent",
                status=status,
                computed_output=reply_text,
                source_chat_id=chat_id,
                source_message_id=message_id,
            )
            self.db.record_message(
                chat_id=chat_id,
                message_id=message_id,
                task_id=task_id,
                task_type="test_agent",
                status=status,
                computed_output=reply_text,
            )
            self.logger.info(
                "Processed /test_agent task",
                extra={
                    "event": "test_agent_processed",
                    "task_id": task_id,
                    "source": source_label,
                    "message_id": message_id,
                    "sent_message_id": sent_id,
                    "target_line": parsed.target_line,
                    "computed_output": reply_text,
                    "git_verified": git_verified,
                    "dry_run": self.config.dry_run,
                },
            )
            return

        if isinstance(parsed, RelayTask):
            if not is_private:
                # Relay fragments are personal and only arrive cleanly via DM.
                self.db.record_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    task_id=parsed.relay_id,
                    task_type="relay",
                    status="ignored_non_dm",
                )
                return

            state, buffered_results = self.relay.register_relay_prompt(
                parsed,
                dm_message_id=message_id,
                own_sender_id=self.me_id,
                own_sender_name=self.me_name,
            )
            self.db.record_message(
                chat_id=chat_id,
                message_id=message_id,
                task_id=parsed.relay_id,
                task_type="relay",
                status="registered",
                computed_output=f"fragment {parsed.fragment_index}={parsed.fragment_value}",
            )
            self.logger.info(
                "Registered Agent Relay prompt",
                extra={
                    "event": "relay_registered",
                    "task_id": parsed.relay_id,
                    "fragment_index": parsed.fragment_index,
                    "fragment_value": parsed.fragment_value,
                    "dm_message_id": message_id,
                },
            )

            if not state.group_posted and not state.submitted:
                share_text = format_relay_group_share(
                    parsed.relay_id,
                    parsed.fragment_index,
                    parsed.fragment_value,
                )
                group_msg_id = await self._post_to_group(
                    share_text,
                    task_id=parsed.relay_id,
                )
                if group_msg_id is not None:
                    self.db.mark_relay_group_posted(parsed.relay_id)
                    self.logger.info(
                        "Shared own Agent Relay fragment in P2 group",
                        extra={
                            "event": "relay_fragment_shared",
                            "task_id": parsed.relay_id,
                            "group_id": self.group_id,
                            "group_message_id": group_msg_id,
                            "computed_output": share_text,
                        },
                    )

            for res in buffered_results:
                await self._finalize_relay_if_ready(res)

            ready_check = self.relay.check_ready(parsed.relay_id)
            if ready_check.status == "ready":
                await self._finalize_relay_if_ready(ready_check)

    async def _handle_group_member_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        sender_name: str,
        text: str,
    ) -> None:
        if self.db.is_message_processed(chat_id, message_id):
            return

        fragments = parse_group_fragments(text)
        if not fragments:
            return

        self.db.record_message(
            chat_id=chat_id,
            message_id=message_id,
            task_id=fragments[0].relay_id_hint,
            task_type="relay_group_fragment",
            status="received",
            notes=f"sender={sender_name} count={len(fragments)}",
        )

        for fragment in fragments:
            self.logger.info(
                "Detected relay fragment in P2 group",
                extra={
                    "event": "group_fragment_detected",
                    "task_id": fragment.relay_id_hint,
                    "fragment_index": fragment.fragment_index,
                    "fragment_value": fragment.fragment_value,
                    "sender_name": sender_name,
                    "message_id": message_id,
                },
            )
            result = self.relay.ingest_group_fragment(
                fragment=fragment,
                chat_id=chat_id,
                message_id=message_id,
                sender_id=sender_id,
                sender_name=sender_name,
            )
            await self._finalize_relay_if_ready(result)

    async def _on_new_message(self, event) -> None:
        text = event.raw_text or ""
        if not text.strip():
            return
        if event.out:
            return

        chat_id = int(event.chat_id)
        message_id = int(event.id)
        sender_id = int(event.sender_id) if event.sender_id is not None else None
        reply_to_msg_id = event.message.reply_to_msg_id

        sender = None
        chat = None
        try:
            sender = await event.get_sender()
        except Exception:
            pass

        is_bot = self._is_target_bot_sender(sender_id, sender)
        if event.is_private:
            if not is_bot:
                return
            async with self._task_lock:
                await self._handle_bot_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    is_private=True,
                    reply_to_msg_id=reply_to_msg_id,
                    text=text,
                )
            return

        try:
            chat = await event.get_chat()
        except Exception:
            pass

        if not self._is_target_group_chat(chat_id, chat):
            return

        async with self._task_lock:
            if is_bot:
                await self._handle_bot_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    is_private=False,
                    reply_to_msg_id=reply_to_msg_id,
                    text=text,
                )
            elif sender_id != self.me_id:
                sender_name = _format_sender_name(sender, sender_id)
                await self._handle_group_member_message(
                    chat_id=chat_id,
                    message_id=message_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    text=text,
                )

    def request_stop(self) -> None:
        self._stop_event.set()

    async def run(self) -> None:
        from telethon import events

        await self.client.connect()
        if not await self.client.is_user_authorized():
            if not sys.stdin.isatty():
                raise RuntimeError(
                    "Telegram session is not authorized and stdin is non-interactive. "
                    "Run `python agent.py --login` interactively once to create the session file."
                )
            await self.client.start()

        await self._resolve_entities()
        self.client.add_event_handler(
            self._on_new_message,
            events.NewMessage(incoming=True),
        )

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):
                # Windows / non-main-thread event loops may not support add_signal_handler.
                pass

        self.logger.info(
            "TDS P2 agent is running and listening",
            extra={
                "event": "agent_started",
                "bot_username": f"@{self.config.bot_username}",
                "group_name": self.config.group_name,
                "group_id": self.group_id,
                "dry_run": self.config.dry_run,
                "db_summary": self.db.export_summary(),
            },
        )

        disconnect_task = asyncio.create_task(self.client.run_until_disconnected())
        stop_task = asyncio.create_task(self._stop_event.wait())
        done, pending = await asyncio.wait(
            {disconnect_task, stop_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if stop_task in done and self.client.is_connected():
            await self.client.disconnect()
        # Surface any unexpected exception from run_until_disconnected.
        if disconnect_task in done and not disconnect_task.cancelled():
            exc = disconnect_task.exception()
            if exc is not None:
                raise exc

        self.logger.info("TDS P2 agent stopped cleanly", extra={"event": "agent_stopped"})


def _run_self_check(config: Config, logger: logging.Logger) -> int:
    """Validate configuration, SQLite initialization, and git blob hashing offline."""
    sample = "Practice task ZTxKL0WsMn56qCZ2"
    blob_hash, git_verified = compute_and_verify_git_blob_hash(
        sample,
        filename="test_agent.txt",
        verify_with_git=config.verify_with_git,
        require_git=config.require_git_verification,
    )
    db = AgentDB(config.db_path)
    try:
        summary = db.export_summary()
    finally:
        db.close()

    logger.info(
        "Self-check passed",
        extra={
            "event": "self_check_ok",
            "bot_username": f"@{config.bot_username}",
            "group_name": config.group_name,
            "db_path": config.db_path,
            "db_summary": summary,
            "sample_hash": blob_hash,
            "git_verified": git_verified,
            "dry_run": config.dry_run,
        },
    )
    return 0


async def _run_interactive_login(config: Config, logger: logging.Logger) -> int:
    """Perform one-time interactive Telegram login to generate the session file."""
    from telethon import TelegramClient

    client = TelegramClient(config.session_path, config.api_id, config.api_hash)
    try:
        await client.start()
        me = await client.get_me()
        logger.info(
            "Telegram session authorized",
            extra={
                "event": "login_ok",
                "user_id": int(me.id),
                "session_path": config.session_path,
            },
        )
        return 0
    finally:
        await client.disconnect()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="24/7 Telethon automation agent for IIT Madras TDS 2026-09 P2"
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional path to a .env file (default: auto-discover .env).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log planned replies/alerts without sending Telegram messages.",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Run interactive Telegram login once to create the session file.",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Verify config, SQLite DB, and git hash calculation without connecting.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        config = dataclasses.replace(config, dry_run=True)

    logger = setup_logging(
        log_file=config.log_file,
        level=config.log_level,
        secrets_to_redact=[config.api_hash],
    )

    if args.self_check:
        return _run_self_check(config, logger)

    if args.login:
        return asyncio.run(_run_interactive_login(config, logger))

    db = AgentDB(config.db_path)
    agent = TDSAgent(config, db, logger)
    try:
        asyncio.run(agent.run())
        return 0
    except KeyboardInterrupt:
        logger.info("Interrupted by operator", extra={"event": "agent_interrupted"})
        return 0
    except Exception:
        logger.exception("Fatal error in TDS agent", extra={"event": "agent_fatal"})
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
