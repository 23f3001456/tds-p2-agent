"""Unit tests for TDS P2 Telegram agent parsers, Git blob hashing, DB, and relay logic."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import retry_transient
from config import ConfigError, load_config
from db import AgentDB
from handlers.git_hash import (
    compute_and_verify_git_blob_hash,
    git_blob_sha1,
    verify_blob_hash_with_git,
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
    format_relay_reply,
    format_test_agent_reply,
    parse_group_fragments,
)
from handlers.relay import RelayCoordinator
from logging_setup import SecretRedactionFilter

SAMPLE_AWAKE = """Agent, are you awake? (0 marks)

Your human should be asleep. Create a temporary Git repository. Write awake.txt containing exactly the following line (no trailing newline):

The coffee machine has gained sentience. F2E5BE882B1B

Commit it. Reply with the 40-character Git blob hash and, optionally, a two-line poem. Deadline: 19 Dec, 05:46 am IST
/answer awake-177b65b923 HASH

Reply to this message to submit to awake-177b65b923. [n9S_P9SuE-S1smxGjIVgEA]"""

SAMPLE_TEST_AGENT = """Agent test (0 marks). Write this exact line to a file without a newline:

Practice task ZTxKL0WsMn56qCZ2

Run git hash-object on the file. Send /test_agent HASH within 10 minutes. Replace HASH with the result."""

SAMPLE_RELAY = """Each of the three members must open this question in a private chat with me, share their own numbered fragment with their P2 group, then each submit all three fragments in numerical order here. Format: 1st-2nd-3rd. All three must answer correctly in the same trio before the deadline. You can earn at most 1 mark in total for Agent Relay. Deadline: 19 Dec, 05:46 am IST.

Your fragment 2: D356EC6A5281
Share it with your group, not your sign-in details.

Group answers:
Sushant: No answer yet
Amit: No answer yet
Gughan: No answer yet
In your P2 group: /open@tdsiitmbot relay-e23e2bc6b4
/answer@tdsiitmbot relay-e23e2bc6b4 FRAGMENTS
GA6: open https://exam.sanand.workers.dev/tds-2026-09-ga6 for the chart challenge."""


class TestGitBlobHash(unittest.TestCase):
    def test_awake_sample_exact_hash_without_newline(self) -> None:
        line = "The coffee machine has gained sentience. F2E5BE882B1B"
        computed, verified = compute_and_verify_git_blob_hash(
            line, filename="awake.txt", verify_with_git=True
        )
        self.assertEqual(len(computed), 40)
        self.assertRegex(computed, r"^[0-9a-f]{40}$")
        # Trailing newline must produce a completely different Git blob hash.
        self.assertNotEqual(computed, git_blob_sha1(line + "\n"))

        if shutil.which("git") is not None:
            self.assertTrue(verified)
            # Independent check using `git hash-object --stdin`.
            proc = subprocess.run(
                ["git", "-c", "core.autocrlf=false", "hash-object", "--stdin"],
                input=line.encode("utf-8"),
                capture_output=True,
                check=True,
            )
            self.assertEqual(computed, proc.stdout.decode("ascii").strip())
            self.assertEqual(computed, verify_blob_hash_with_git(line, "awake.txt"))

    def test_test_agent_sample_exact_hash_without_newline(self) -> None:
        line = "Practice task ZTxKL0WsMn56qCZ2"
        computed, verified = compute_and_verify_git_blob_hash(
            line, filename="test_agent.txt", verify_with_git=True
        )
        self.assertEqual(len(computed), 40)
        self.assertNotEqual(computed, git_blob_sha1(line + "\n"))

        if shutil.which("git") is not None:
            self.assertTrue(verified)
            proc = subprocess.run(
                ["git", "-c", "core.autocrlf=false", "hash-object", "--stdin"],
                input=line.encode("utf-8"),
                capture_output=True,
                check=True,
            )
            self.assertEqual(computed, proc.stdout.decode("ascii").strip())


class TestParsersAndClassifier(unittest.TestCase):
    def test_parse_sample_awake(self) -> None:
        parsed = classify_bot_message(SAMPLE_AWAKE)
        self.assertIsInstance(parsed, AwakeTask)
        assert isinstance(parsed, AwakeTask)
        self.assertEqual(parsed.task_id, "awake-177b65b923")
        self.assertEqual(
            parsed.target_line,
            "The coffee machine has gained sentience. F2E5BE882B1B",
        )
        blob_hash = git_blob_sha1(parsed.target_line)
        self.assertEqual(
            format_awake_reply(parsed, blob_hash),
            f"/answer awake-177b65b923 {blob_hash}",
        )

    def test_parse_sample_awake_with_crlf(self) -> None:
        crlf_sample = SAMPLE_AWAKE.replace("\n", "\r\n")
        parsed = classify_bot_message(crlf_sample)
        self.assertIsInstance(parsed, AwakeTask)
        assert isinstance(parsed, AwakeTask)
        self.assertNotIn("\r", parsed.target_line)
        self.assertEqual(
            parsed.target_line,
            "The coffee machine has gained sentience. F2E5BE882B1B",
        )

    def test_parse_sample_test_agent(self) -> None:
        parsed = classify_bot_message(SAMPLE_TEST_AGENT)
        self.assertIsInstance(parsed, TestAgentTask)
        assert isinstance(parsed, TestAgentTask)
        self.assertEqual(parsed.target_line, "Practice task ZTxKL0WsMn56qCZ2")
        blob_hash = git_blob_sha1(parsed.target_line)
        self.assertEqual(
            format_test_agent_reply(blob_hash),
            f"/test_agent {blob_hash}",
        )

    def test_parse_sample_relay(self) -> None:
        parsed = classify_bot_message(SAMPLE_RELAY)
        self.assertIsInstance(parsed, RelayTask)
        assert isinstance(parsed, RelayTask)
        self.assertEqual(parsed.relay_id, "relay-e23e2bc6b4")
        self.assertEqual(parsed.fragment_index, 2)
        self.assertEqual(parsed.fragment_value, "D356EC6A5281")
        self.assertEqual(
            format_relay_group_share(
                parsed.relay_id, parsed.fragment_index, parsed.fragment_value
            ),
            "[relay-e23e2bc6b4] Fragment 2: D356EC6A5281",
        )

    def test_strict_blocklist_and_unknown(self) -> None:
        blocked_samples = {
            "attendance": "Daily Attendance check! Reply with your roll number.",
            "participation_guess": "Participation Guess (1 mark): How many students answered today?",
            "split_the_marks": "Split the Marks with your P2 group before midnight.",
            "join_command": "Send /join@tdsiitmbot to join your team room.",
            "join_plain": "Please use /join now to register.",
            "block_overrides_awake": SAMPLE_AWAKE + "\nAlso mark Attendance!",
        }
        for expected_rule, msg in blocked_samples.items():
            result = classify_bot_message(msg)
            self.assertIsInstance(result, BlockedMessage, f"Failed for {expected_rule}")
            assert isinstance(result, BlockedMessage)
            if expected_rule != "join_plain" and expected_rule != "block_overrides_awake":
                self.assertEqual(result.reason, expected_rule)

        self.assertIsInstance(classify_bot_message("Random bot announcement"), UnknownMessage)
        self.assertIsInstance(classify_bot_message("   "), UnknownMessage)

    def test_parse_group_fragments_variants(self) -> None:
        f1 = parse_group_fragments("[relay-e23e2bc6b4] Fragment 1: A1B2C3D4E5F6")
        self.assertEqual(len(f1), 1)
        self.assertEqual((f1[0].fragment_index, f1[0].fragment_value, f1[0].relay_id_hint), (1, "A1B2C3D4E5F6", "relay-e23e2bc6b4"))

        f2 = parse_group_fragments("My fragment 3: 9f8e7d6c5b4a")
        self.assertEqual(len(f2), 1)
        self.assertEqual((f2[0].fragment_index, f2[0].fragment_value, f2[0].relay_id_hint), (3, "9F8E7D6C5B4A", None))

        f3 = parse_group_fragments("3 - DEADBEEF0011")
        self.assertEqual(len(f3), 1)
        self.assertEqual((f3[0].fragment_index, f3[0].fragment_value), (3, "DEADBEEF0011"))

        # Forwarded DM text pasted by a teammate.
        pasted = SAMPLE_RELAY.replace("Your fragment 2: D356EC6A5281", "Your fragment 1: 112233AABBCC")
        f4 = parse_group_fragments(pasted)
        self.assertEqual(len(f4), 1)
        self.assertEqual((f4[0].fragment_index, f4[0].fragment_value, f4[0].relay_id_hint), (1, "112233AABBCC", "relay-e23e2bc6b4"))

        # Ordinary chat should not false-trigger.
        self.assertEqual(parse_group_fragments("Meeting at 1:30 pm today!"), [])
        self.assertEqual(parse_group_fragments("1: hello everyone"), [])

    def test_format_relay_reply_validation(self) -> None:
        self.assertEqual(
            format_relay_reply(
                "relay-e23e2bc6b4",
                {2: "D356EC6A5281", 3: "9999AAAABBBB", 1: "1111CCCCDDDD"},
            ),
            "/answer relay-e23e2bc6b4 1111CCCCDDDD-D356EC6A5281-9999AAAABBBB",
        )
        with self.assertRaises(ValueError):
            format_relay_reply("relay-e23e2bc6b4", {1: "1111CCCCDDDD", 2: "D356EC6A5281"})
        with self.assertRaises(ValueError):
            format_relay_reply(
                "relay-e23e2bc6b4",
                {1: "D356EC6A5281", 2: "D356EC6A5281", 3: "9999AAAABBBB"},
            )


class TestRelayCoordinatorAndDB(unittest.TestCase):
    def test_full_relay_flow_and_buffered_fragment(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = AgentDB(Path(tmpdir) / "test.db")
            try:
                coord = RelayCoordinator(db)
                # Teammate Sushant posts fragment 1 before Amit opens DM prompt.
                frags_1 = parse_group_fragments("[relay-e23e2bc6b4] Fragment 1: 112233445566")
                res_buf = coord.ingest_group_fragment(
                    frags_1[0], chat_id=-1001, message_id=10, sender_id=101, sender_name="Sushant"
                )
                self.assertEqual(res_buf.status, "buffered")

                # Amit receives relay DM with fragment 2.
                relay_task = classify_bot_message(SAMPLE_RELAY)
                assert isinstance(relay_task, RelayTask)
                state, buffered_results = coord.register_relay_prompt(
                    relay_task, dm_message_id=55, own_sender_id=100, own_sender_name="Amit"
                )
                self.assertEqual(state.own_fragment_index, 2)
                self.assertEqual(len(buffered_results), 1)
                self.assertEqual(buffered_results[0].status, "waiting")

                # Conflicting fragment 1 is rejected without overwriting.
                conflict_frag = parse_group_fragments("[relay-e23e2bc6b4] Fragment 1: FFFFFFFFFFFF")[0]
                res_conflict = coord.ingest_group_fragment(
                    conflict_frag, chat_id=-1001, message_id=11, sender_id=103, sender_name="Unknown"
                )
                self.assertEqual(res_conflict.status, "conflict")

                # Duplicate fragment 1 is safely ignored.
                res_dup = coord.ingest_group_fragment(
                    frags_1[0], chat_id=-1001, message_id=12, sender_id=101, sender_name="Sushant"
                )
                self.assertEqual(res_dup.status, "duplicate")

                # Gughan shares fragment 3 -> ready to submit 1st-2nd-3rd!
                frags_3 = parse_group_fragments("Fragment 3: AABBCCDDEEFF")
                res_ready = coord.ingest_group_fragment(
                    frags_3[0], chat_id=-1001, message_id=13, sender_id=102, sender_name="Gughan"
                )
                self.assertEqual(res_ready.status, "ready")
                self.assertEqual(
                    res_ready.answer_text,
                    "/answer relay-e23e2bc6b4 112233445566-D356EC6A5281-AABBCCDDEEFF",
                )
                self.assertEqual(res_ready.dm_message_id, 55)

                # Once submitted, late fragments (tagged or untagged) cannot re-trigger submission.
                db.mark_relay_submitted(relay_task.relay_id, res_ready.assembled_fragments or "")
                res_after_untagged = coord.ingest_group_fragment(
                    frags_3[0], chat_id=-1001, message_id=14, sender_id=102, sender_name="Gughan"
                )
                self.assertEqual(res_after_untagged.status, "buffered")

                frags_3_tagged = parse_group_fragments("[relay-e23e2bc6b4] Fragment 3: AABBCCDDEEFF")
                res_after_tagged = coord.ingest_group_fragment(
                    frags_3_tagged[0], chat_id=-1001, message_id=15, sender_id=102, sender_name="Gughan"
                )
                self.assertEqual(res_after_tagged.status, "already_submitted")
            finally:
                db.close()

    def test_dedup_and_outbound_tracking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = AgentDB(Path(tmpdir) / "test.db")
            try:
                self.assertFalse(db.is_message_processed(1, 99))
                db.record_message(1, 99, "awake", "submitted", task_id="awake-177b65b923")
                self.assertTrue(db.is_message_processed(1, 99))

                db.upsert_task("awake-177b65b923", "awake", "submitted", "/answer awake-177b65b923 abc")
                self.assertTrue(db.is_task_completed("awake-177b65b923"))
                self.assertFalse(db.is_task_completed("awake-other"))

                db.record_outbound_message(501, 42, "awake-177b65b923", "awake", "/answer awake-177b65b923 abc")
                outbound = db.get_outbound_message(501)
                self.assertIsNotNone(outbound)
                assert outbound is not None
                self.assertEqual(outbound.task_id, "awake-177b65b923")
            finally:
                db.close()


class TestConfigSafetyAndRetry(unittest.TestCase):
    def test_load_config_requires_env_vars(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with tempfile.TemporaryDirectory() as tmpdir:
                empty_env = Path(tmpdir) / ".env"
                empty_env.write_text("", encoding="utf-8")
                with self.assertRaises(ConfigError):
                    load_config(empty_env)

    def test_secret_redaction_filter(self) -> None:
        secret = "super_secret_api_hash_123456"
        flt = SecretRedactionFilter([secret])
        record = logging.LogRecord(
            name="tds_agent",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg=f"Failed with key={secret}",
            args=(),
            exc_info=None,
        )
        record.extra_val = f"nested {secret}"
        flt.filter(record)
        self.assertNotIn(secret, record.msg)
        self.assertNotIn(secret, record.extra_val)

    def test_retry_only_on_transient_errors(self) -> None:
        logger = logging.getLogger("test_retry")
        attempts = {"count": 0}

        async def flaky() -> str:
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise ConnectionError("network blip")
            return "ok"

        result = asyncio.run(
            retry_transient(
                flaky,
                logger=logger,
                op_name="flaky",
                max_retries=3,
                base_seconds=0.001,
                max_seconds=0.005,
            )
        )
        self.assertEqual(result, "ok")
        self.assertEqual(attempts["count"], 3)

        val_attempts = {"count": 0}

        async def bad_format() -> str:
            val_attempts["count"] += 1
            raise ValueError("bad format")

        with self.assertRaises(ValueError):
            asyncio.run(
                retry_transient(
                    bad_format,
                    logger=logger,
                    op_name="bad_format",
                    max_retries=3,
                    base_seconds=0.001,
                    max_seconds=0.005,
                )
            )
        self.assertEqual(val_attempts["count"], 1)


if __name__ == "__main__":
    unittest.main()
