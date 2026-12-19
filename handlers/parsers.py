"""Message classifier and strict regex parsers for @tdsiitmbot tasks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# Blocklist patterns are ALWAYS evaluated before any auto/semi-auto parser.
BLOCKLIST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("attendance", re.compile(r"\battendance\b", re.IGNORECASE)),
    ("participation_guess", re.compile(r"\bparticipation\s+guess\b", re.IGNORECASE)),
    ("split_the_marks", re.compile(r"\bsplit\s+the\s+marks\b", re.IGNORECASE)),
    ("join_command", re.compile(r"(?:^|\s)/join(?:@\w+)?\b", re.IGNORECASE)),
)

# Awake task patterns.
_AWAKE_HEADER_RE = re.compile(r"\bAgent,\s+are\s+you\s+awake\?", re.IGNORECASE)
_AWAKE_LINE_RE = re.compile(
    r"containing\s+exactly\s+the\s+following\s+line(?:\s*\([^)]*\))?:\s*\n+([^\n]+)",
    re.IGNORECASE,
)
_AWAKE_ANSWER_ID_RE = re.compile(
    r"/answer(?:@\w+)?\s+(awake-[A-Za-z0-9_-]+)\s+HASH\b",
    re.IGNORECASE,
)
_AWAKE_SUBMIT_ID_RE = re.compile(
    r"submit\s+to\s+(awake-[A-Za-z0-9_-]+)\b",
    re.IGNORECASE,
)

# /test_agent patterns.
_TEST_AGENT_HEADER_RE = re.compile(r"\bAgent\s+test\b", re.IGNORECASE)
_TEST_AGENT_CMD_RE = re.compile(r"/test_agent\s+HASH\b", re.IGNORECASE)
_TEST_AGENT_LINE_RE = re.compile(
    r"Write\s+this\s+exact\s+line\s+to\s+a\s+file(?:\s+without\s+a\s+newline)?:\s*\n+([^\n]+)",
    re.IGNORECASE,
)

# Agent Relay DM prompt patterns.
_RELAY_OWN_FRAGMENT_RE = re.compile(
    r"\bYour\s+fragment\s+([123])\s*:\s*([A-Za-z0-9]{6,32})\b",
    re.IGNORECASE,
)
_RELAY_ANSWER_ID_RE = re.compile(
    r"/answer(?:@\w+)?\s+(relay-[A-Za-z0-9_-]+)\s+FRAGMENTS\b",
    re.IGNORECASE,
)
_RELAY_OPEN_ID_RE = re.compile(
    r"/open(?:@\w+)?\s+(relay-[A-Za-z0-9_-]+)\b",
    re.IGNORECASE,
)
_RELAY_ANY_ID_RE = re.compile(r"\b(relay-[A-Za-z0-9_-]+)\b", re.IGNORECASE)

# Group member fragment sharing patterns.
_GROUP_FRAGMENT_EXPLICIT_RE = re.compile(
    r"\bfragment\s*#?\s*([123])\s*[:=\-]\s*([A-Za-z0-9]{6,32})\b",
    re.IGNORECASE,
)
_GROUP_FRAGMENT_STRICT_LINE_RE = re.compile(
    r"^\s*([123])\s*[:=\-]\s*([A-Fa-f0-9]{8,32})\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def normalize_text(text: str) -> str:
    """Normalize CRLF/CR line endings to LF without altering line contents."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True, slots=True)
class AwakeTask:
    task_id: str
    target_line: str
    kind: Literal["awake"] = "awake"


@dataclass(frozen=True, slots=True)
class TestAgentTask:
    __test__ = False

    target_line: str
    kind: Literal["test_agent"] = "test_agent"


@dataclass(frozen=True, slots=True)
class RelayTask:
    relay_id: str
    fragment_index: int
    fragment_value: str
    kind: Literal["relay"] = "relay"


@dataclass(frozen=True, slots=True)
class BlockedMessage:
    reason: str
    kind: Literal["blocked"] = "blocked"


@dataclass(frozen=True, slots=True)
class UnknownMessage:
    reason: str
    kind: Literal["unknown"] = "unknown"


@dataclass(frozen=True, slots=True)
class GroupFragment:
    fragment_index: int
    fragment_value: str
    relay_id_hint: str | None = None


ParsedBotMessage = AwakeTask | TestAgentTask | RelayTask | BlockedMessage | UnknownMessage


def check_blocklist(text: str) -> str | None:
    """Return the matched blocklist rule name, or None if clean."""
    normalized = normalize_text(text)
    for rule_name, pattern in BLOCKLIST_PATTERNS:
        if pattern.search(normalized):
            return rule_name
    return None


def parse_awake_task(text: str) -> AwakeTask | None:
    """Parse an 'Agent, are you awake?' task message.

    Returns None if the message does not strictly match the expected format.
    """
    normalized = normalize_text(text)
    if not _AWAKE_HEADER_RE.search(normalized):
        return None

    answer_id_match = _AWAKE_ANSWER_ID_RE.search(normalized)
    submit_id_match = _AWAKE_SUBMIT_ID_RE.search(normalized)
    if not answer_id_match and not submit_id_match:
        return None

    if answer_id_match and submit_id_match:
        if answer_id_match.group(1) != submit_id_match.group(1):
            return None
        task_id = answer_id_match.group(1)
    else:
        task_id = (answer_id_match or submit_id_match).group(1)  # type: ignore[union-attr]

    line_match = _AWAKE_LINE_RE.search(normalized)
    if not line_match:
        return None

    target_line = line_match.group(1).strip()
    if not target_line:
        return None

    return AwakeTask(task_id=task_id, target_line=target_line)


def parse_test_agent_task(text: str) -> TestAgentTask | None:
    """Parse a '/test_agent' practice prompt from @tdsiitmbot."""
    normalized = normalize_text(text)
    if not _TEST_AGENT_HEADER_RE.search(normalized):
        return None
    if not _TEST_AGENT_CMD_RE.search(normalized):
        return None

    line_match = _TEST_AGENT_LINE_RE.search(normalized)
    if not line_match:
        return None

    target_line = line_match.group(1).strip()
    if not target_line:
        return None

    return TestAgentTask(target_line=target_line)


def parse_relay_task(text: str) -> RelayTask | None:
    """Parse an Agent Relay DM prompt containing the user's numbered fragment."""
    normalized = normalize_text(text)
    frag_match = _RELAY_OWN_FRAGMENT_RE.search(normalized)
    if not frag_match:
        return None

    answer_id_match = _RELAY_ANSWER_ID_RE.search(normalized)
    open_id_match = _RELAY_OPEN_ID_RE.search(normalized)
    any_id_match = _RELAY_ANY_ID_RE.search(normalized)

    if answer_id_match and open_id_match:
        if answer_id_match.group(1) != open_id_match.group(1):
            return None
        relay_id = answer_id_match.group(1)
    elif answer_id_match:
        relay_id = answer_id_match.group(1)
    elif open_id_match:
        relay_id = open_id_match.group(1)
    elif any_id_match:
        relay_id = any_id_match.group(1)
    else:
        return None

    fragment_index = int(frag_match.group(1))
    fragment_value = frag_match.group(2).strip().upper()
    if fragment_index not in {1, 2, 3} or not fragment_value:
        return None

    return RelayTask(
        relay_id=relay_id,
        fragment_index=fragment_index,
        fragment_value=fragment_value,
    )


def parse_group_fragments(text: str) -> list[GroupFragment]:
    """Extract one or more numbered relay fragments from a group chat message.

    Supports explicit wording like:
      - `[relay-e23e2bc6b4] Fragment 1: A1B2C3D4E5F6`
      - `My fragment 3: 9F8E7D6C5B4A`
      - Pasted bot DM (`Your fragment 1: A1B2C3D4E5F6 ... relay-e23e2bc6b4`)
    And strict standalone lines like:
      - `1: A1B2C3D4E5F6`
      - `3 - 9F8E7D6C5B4A`
    """
    normalized = normalize_text(text)
    relay_match = _RELAY_ANY_ID_RE.search(normalized)
    relay_hint = relay_match.group(1) if relay_match else None

    found: dict[int, GroupFragment] = {}

    for match in _GROUP_FRAGMENT_EXPLICIT_RE.finditer(normalized):
        idx = int(match.group(1))
        val = match.group(2).strip().upper()
        # Guard against matching a relay task id suffix or ordinary words.
        if idx in {1, 2, 3} and val:
            found[idx] = GroupFragment(
                fragment_index=idx,
                fragment_value=val,
                relay_id_hint=relay_hint,
            )

    if not found:
        for match in _GROUP_FRAGMENT_STRICT_LINE_RE.finditer(normalized):
            idx = int(match.group(1))
            val = match.group(2).strip().upper()
            if idx in {1, 2, 3} and val:
                found[idx] = GroupFragment(
                    fragment_index=idx,
                    fragment_value=val,
                    relay_id_hint=relay_hint,
                )

    return [found[idx] for idx in sorted(found.keys())]


def classify_bot_message(text: str) -> ParsedBotMessage:
    """Classify an incoming message from @tdsiitmbot with fail-closed safety.

    Order of checks:
    1. Strict blocklist (attendance, participation guess, split the marks, /join)
    2. Agent, are you awake?
    3. /test_agent
    4. Agent Relay
    5. Fallback: unknown (never auto-submit)
    """
    if not text or not text.strip():
        return UnknownMessage(reason="empty_message")

    block_reason = check_blocklist(text)
    if block_reason is not None:
        return BlockedMessage(reason=block_reason)

    awake = parse_awake_task(text)
    if awake is not None:
        return awake

    test_agent = parse_test_agent_task(text)
    if test_agent is not None:
        return test_agent

    relay = parse_relay_task(text)
    if relay is not None:
        return relay

    return UnknownMessage(reason="unrecognized_format")


def format_awake_reply(task: AwakeTask, blob_hash: str) -> str:
    """Format the exact reply string for an awake task."""
    return f"/answer {task.task_id} {blob_hash}"


def format_test_agent_reply(blob_hash: str) -> str:
    """Format the exact reply string for a /test_agent task."""
    return f"/test_agent {blob_hash}"


def format_relay_group_share(relay_id: str, fragment_index: int, fragment_value: str) -> str:
    """Format the message posted to AS TDS 26T3 to share Amit's fragment."""
    return f"[{relay_id}] Fragment {fragment_index}: {fragment_value}"


def format_relay_reply(relay_id: str, fragments: dict[int, str]) -> str:
    """Validate and format `/answer <relay_id> <1st-2nd-3rd>`."""
    missing = [i for i in (1, 2, 3) if not fragments.get(i)]
    if missing:
        raise ValueError(f"Cannot assemble relay answer; missing fragment(s): {missing}")

    ordered = [fragments[1].strip().upper(), fragments[2].strip().upper(), fragments[3].strip().upper()]
    if len(set(ordered)) != 3:
        raise ValueError(f"Relay fragments must be distinct values, got: {ordered}")

    return f"/answer {relay_id} {'-'.join(ordered)}"
