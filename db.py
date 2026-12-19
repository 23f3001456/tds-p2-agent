"""SQLite persistence for deduplication, outbound replies, and Agent Relay state."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class RelayState:
    relay_id: str
    dm_message_id: int
    own_fragment_index: int
    own_fragment_value: str
    group_posted: bool
    submitted: bool
    assembled_answer: str | None
    fragments: dict[int, dict[str, Any]]
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class OutboundAction:
    sent_message_id: int
    chat_id: int
    task_id: str
    task_type: str
    payload: str
    created_at: str


class AgentDB:
    """Thin, synchronous SQLite store with WAL journaling and atomic transactions."""

    def __init__(self, db_path: str | Path = "tds_agent.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS processed_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    task_id TEXT,
                    task_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    computed_output TEXT,
                    notes TEXT,
                    processed_at TEXT NOT NULL,
                    PRIMARY KEY (chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS processed_tasks (
                    task_id TEXT PRIMARY KEY,
                    task_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    computed_output TEXT,
                    source_chat_id INTEGER,
                    source_message_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS outbound_messages (
                    sent_message_id INTEGER PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    task_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS relay_tasks (
                    relay_id TEXT PRIMARY KEY,
                    dm_message_id INTEGER NOT NULL,
                    own_fragment_index INTEGER NOT NULL,
                    own_fragment_value TEXT NOT NULL,
                    group_posted INTEGER NOT NULL DEFAULT 0,
                    submitted INTEGER NOT NULL DEFAULT 0,
                    assembled_answer TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS relay_fragments (
                    relay_id TEXT NOT NULL,
                    fragment_index INTEGER NOT NULL CHECK (fragment_index IN (1, 2, 3)),
                    fragment_value TEXT NOT NULL,
                    sender_id INTEGER,
                    sender_name TEXT,
                    message_id INTEGER,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY (relay_id, fragment_index),
                    FOREIGN KEY (relay_id) REFERENCES relay_tasks(relay_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS unmatched_group_fragments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    relay_id_hint TEXT,
                    fragment_index INTEGER NOT NULL CHECK (fragment_index IN (1, 2, 3)),
                    fragment_value TEXT NOT NULL,
                    sender_id INTEGER,
                    sender_name TEXT,
                    message_id INTEGER NOT NULL,
                    chat_id INTEGER NOT NULL,
                    received_at TEXT NOT NULL,
                    UNIQUE (chat_id, message_id, fragment_index)
                );
                """
            )

    def is_message_processed(self, chat_id: int, message_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM processed_messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        ).fetchone()
        return row is not None

    def is_task_completed(self, task_id: str) -> bool:
        row = self._conn.execute(
            "SELECT status FROM processed_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return row is not None and row["status"] in {"submitted", "completed", "dry_run"}

    def get_task_status(self, task_id: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM processed_tasks WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        return str(row["status"]) if row else None

    def record_message(
        self,
        chat_id: int,
        message_id: int,
        task_type: str,
        status: str,
        task_id: str | None = None,
        computed_output: str | None = None,
        notes: str | None = None,
    ) -> None:
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (chat_id, message_id, task_id, task_type, status, computed_output, notes, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (chat_id, message_id, task_id, task_type, status, computed_output, notes, now),
            )

    def upsert_task(
        self,
        task_id: str,
        task_type: str,
        status: str,
        computed_output: str | None = None,
        source_chat_id: int | None = None,
        source_message_id: int | None = None,
    ) -> None:
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO processed_tasks
                    (task_id, task_type, status, computed_output, source_chat_id, source_message_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status = excluded.status,
                    computed_output = COALESCE(excluded.computed_output, processed_tasks.computed_output),
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    task_type,
                    status,
                    computed_output,
                    source_chat_id,
                    source_message_id,
                    now,
                    now,
                ),
            )

    def record_outbound_message(
        self,
        sent_message_id: int,
        chat_id: int,
        task_id: str,
        task_type: str,
        payload: str,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO outbound_messages
                    (sent_message_id, chat_id, task_id, task_type, payload, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sent_message_id, chat_id, task_id, task_type, payload, _utc_now()),
            )

    def get_outbound_message(self, sent_message_id: int) -> OutboundAction | None:
        row = self._conn.execute(
            "SELECT * FROM outbound_messages WHERE sent_message_id = ?",
            (sent_message_id,),
        ).fetchone()
        if not row:
            return None
        return OutboundAction(
            sent_message_id=int(row["sent_message_id"]),
            chat_id=int(row["chat_id"]),
            task_id=str(row["task_id"]),
            task_type=str(row["task_type"]),
            payload=str(row["payload"]),
            created_at=str(row["created_at"]),
        )

    def upsert_relay_task(
        self,
        relay_id: str,
        dm_message_id: int,
        own_fragment_index: int,
        own_fragment_value: str,
        own_sender_id: int | None = None,
        own_sender_name: str = "Amit",
    ) -> RelayState:
        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO relay_tasks
                    (relay_id, dm_message_id, own_fragment_index, own_fragment_value, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(relay_id) DO NOTHING
                """,
                (relay_id, dm_message_id, own_fragment_index, own_fragment_value, now, now),
            )
            self._conn.execute(
                """
                INSERT OR IGNORE INTO relay_fragments
                    (relay_id, fragment_index, fragment_value, sender_id, sender_name, message_id, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    relay_id,
                    own_fragment_index,
                    own_fragment_value,
                    own_sender_id,
                    own_sender_name,
                    dm_message_id,
                    now,
                ),
            )
        state = self.get_relay_state(relay_id)
        assert state is not None
        return state

    def mark_relay_group_posted(self, relay_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE relay_tasks SET group_posted = 1, updated_at = ? WHERE relay_id = ?",
                (_utc_now(), relay_id),
            )

    def mark_relay_submitted(self, relay_id: str, assembled_answer: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                UPDATE relay_tasks
                SET submitted = 1, assembled_answer = ?, updated_at = ?
                WHERE relay_id = ?
                """,
                (assembled_answer, _utc_now(), relay_id),
            )

    def add_relay_fragment(
        self,
        relay_id: str,
        fragment_index: int,
        fragment_value: str,
        sender_id: int | None,
        sender_name: str,
        message_id: int | None,
    ) -> tuple[str, str]:
        """Store a fragment for a relay task.

        Returns a status tuple:
        - ("added", fragment_value): newly stored
        - ("duplicate", existing_value): same value already stored
        - ("conflict", existing_value): different value already stored for same slot
        """
        existing = self._conn.execute(
            """
            SELECT fragment_value FROM relay_fragments
            WHERE relay_id = ? AND fragment_index = ?
            """,
            (relay_id, fragment_index),
        ).fetchone()
        if existing is not None:
            existing_val = str(existing["fragment_value"])
            if existing_val.upper() == fragment_value.upper():
                return ("duplicate", existing_val)
            return ("conflict", existing_val)

        now = _utc_now()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO relay_fragments
                    (relay_id, fragment_index, fragment_value, sender_id, sender_name, message_id, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    relay_id,
                    fragment_index,
                    fragment_value,
                    sender_id,
                    sender_name,
                    message_id,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE relay_tasks SET updated_at = ? WHERE relay_id = ?",
                (now, relay_id),
            )
        return ("added", fragment_value)

    def store_unmatched_fragment(
        self,
        chat_id: int,
        message_id: int,
        fragment_index: int,
        fragment_value: str,
        sender_id: int | None,
        sender_name: str,
        relay_id_hint: str | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO unmatched_group_fragments
                    (relay_id_hint, fragment_index, fragment_value, sender_id, sender_name, message_id, chat_id, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    relay_id_hint,
                    fragment_index,
                    fragment_value,
                    sender_id,
                    sender_name,
                    message_id,
                    chat_id,
                    _utc_now(),
                ),
            )

    def pop_unmatched_fragments_for_relay(self, relay_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM unmatched_group_fragments
            WHERE relay_id_hint = ?
            ORDER BY id ASC
            """,
            (relay_id,),
        ).fetchall()
        if not rows:
            return []
        ids = [int(r["id"]) for r in rows]
        with self._conn:
            placeholders = ",".join("?" for _ in ids)
            self._conn.execute(
                f"DELETE FROM unmatched_group_fragments WHERE id IN ({placeholders})",
                ids,
            )
        return [dict(r) for r in rows]

    def get_relay_state(self, relay_id: str) -> RelayState | None:
        row = self._conn.execute(
            "SELECT * FROM relay_tasks WHERE relay_id = ?",
            (relay_id,),
        ).fetchone()
        if row is None:
            return None
        frag_rows = self._conn.execute(
            """
            SELECT fragment_index, fragment_value, sender_id, sender_name, message_id, received_at
            FROM relay_fragments
            WHERE relay_id = ?
            ORDER BY fragment_index ASC
            """,
            (relay_id,),
        ).fetchall()
        fragments: dict[int, dict[str, Any]] = {
            int(f["fragment_index"]): {
                "value": str(f["fragment_value"]),
                "sender_id": f["sender_id"],
                "sender_name": f["sender_name"],
                "message_id": f["message_id"],
                "received_at": str(f["received_at"]),
            }
            for f in frag_rows
        }
        return RelayState(
            relay_id=str(row["relay_id"]),
            dm_message_id=int(row["dm_message_id"]),
            own_fragment_index=int(row["own_fragment_index"]),
            own_fragment_value=str(row["own_fragment_value"]),
            group_posted=bool(row["group_posted"]),
            submitted=bool(row["submitted"]),
            assembled_answer=(
                str(row["assembled_answer"]) if row["assembled_answer"] is not None else None
            ),
            fragments=fragments,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def get_open_relays(self) -> list[RelayState]:
        rows = self._conn.execute(
            "SELECT relay_id FROM relay_tasks WHERE submitted = 0 ORDER BY created_at DESC"
        ).fetchall()
        states: list[RelayState] = []
        for row in rows:
            st = self.get_relay_state(str(row["relay_id"]))
            if st is not None:
                states.append(st)
        return states

    def export_summary(self) -> str:
        """Return a JSON summary of counts for quick diagnostics."""
        counts = {
            "processed_messages": self._conn.execute(
                "SELECT COUNT(*) FROM processed_messages"
            ).fetchone()[0],
            "processed_tasks": self._conn.execute(
                "SELECT COUNT(*) FROM processed_tasks"
            ).fetchone()[0],
            "open_relays": self._conn.execute(
                "SELECT COUNT(*) FROM relay_tasks WHERE submitted = 0"
            ).fetchone()[0],
        }
        return json.dumps(counts)
