"""Stateful coordinator for Agent Relay fragment collection and assembly."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from db import AgentDB, RelayState
from handlers.parsers import GroupFragment, RelayTask, format_relay_reply

RelayUpdateStatus = Literal[
    "ready",
    "waiting",
    "already_submitted",
    "conflict",
    "duplicate",
    "buffered",
    "ambiguous_relay",
    "invalid_bundle",
]


@dataclass(frozen=True, slots=True)
class RelayUpdateResult:
    status: RelayUpdateStatus
    relay_id: str | None
    detail: str
    answer_text: str | None = None
    assembled_fragments: str | None = None
    dm_message_id: int | None = None


class RelayCoordinator:
    """Manages Agent Relay state persisted in AgentDB."""

    def __init__(self, db: AgentDB) -> None:
        self.db = db

    def register_relay_prompt(
        self,
        task: RelayTask,
        dm_message_id: int,
        own_sender_id: int | None = None,
        own_sender_name: str = "Amit",
    ) -> tuple[RelayState, list[RelayUpdateResult]]:
        """Persist a new relay prompt and apply any buffered fragments tagged with its ID."""
        state = self.db.upsert_relay_task(
            relay_id=task.relay_id,
            dm_message_id=dm_message_id,
            own_fragment_index=task.fragment_index,
            own_fragment_value=task.fragment_value,
            own_sender_id=own_sender_id,
            own_sender_name=own_sender_name,
        )

        # Replay any fragments that arrived in the group before the DM prompt was opened.
        buffered = self.db.pop_unmatched_fragments_for_relay(task.relay_id)
        results: list[RelayUpdateResult] = []
        for item in buffered:
            frag = GroupFragment(
                fragment_index=int(item["fragment_index"]),
                fragment_value=str(item["fragment_value"]),
                relay_id_hint=task.relay_id,
            )
            results.append(
                self.ingest_group_fragment(
                    fragment=frag,
                    chat_id=int(item["chat_id"]),
                    message_id=int(item["message_id"]),
                    sender_id=item["sender_id"],
                    sender_name=str(item["sender_name"] or "Unknown"),
                )
            )
        refreshed = self.db.get_relay_state(task.relay_id)
        return (refreshed or state), results

    def _resolve_target_relay(self, relay_id_hint: str | None) -> tuple[RelayState | None, str | None]:
        """Resolve which relay a group fragment belongs to."""
        if relay_id_hint:
            state = self.db.get_relay_state(relay_id_hint)
            if state is None:
                return None, "not_found"
            return state, None

        open_relays = self.db.get_open_relays()
        if len(open_relays) == 1:
            return open_relays[0], None
        if len(open_relays) > 1:
            return None, "ambiguous"
        return None, "no_open_relay"

    def check_ready(self, relay_id: str) -> RelayUpdateResult:
        """Check whether all 3 distinct fragments exist for a relay task."""
        state = self.db.get_relay_state(relay_id)
        if state is None:
            return RelayUpdateResult(
                status="buffered",
                relay_id=relay_id,
                detail="relay_not_registered",
            )
        if state.submitted:
            return RelayUpdateResult(
                status="already_submitted",
                relay_id=relay_id,
                detail="already_submitted",
                dm_message_id=state.dm_message_id,
            )

        collected = {idx: str(meta["value"]) for idx, meta in state.fragments.items()}
        missing = [i for i in (1, 2, 3) if i not in collected]
        if missing:
            return RelayUpdateResult(
                status="waiting",
                relay_id=relay_id,
                detail=f"missing_fragments={missing}",
                dm_message_id=state.dm_message_id,
            )

        try:
            answer_text = format_relay_reply(relay_id, collected)
        except ValueError as exc:
            return RelayUpdateResult(
                status="invalid_bundle",
                relay_id=relay_id,
                detail=str(exc),
                dm_message_id=state.dm_message_id,
            )

        assembled = "-".join(collected[i].strip().upper() for i in (1, 2, 3))
        return RelayUpdateResult(
            status="ready",
            relay_id=relay_id,
            detail="all_fragments_collected",
            answer_text=answer_text,
            assembled_fragments=assembled,
            dm_message_id=state.dm_message_id,
        )

    def ingest_group_fragment(
        self,
        fragment: GroupFragment,
        chat_id: int,
        message_id: int,
        sender_id: int | None,
        sender_name: str,
    ) -> RelayUpdateResult:
        """Validate and store a fragment received from the P2 group chat."""
        target, err = self._resolve_target_relay(fragment.relay_id_hint)
        if target is None:
            if err == "ambiguous":
                return RelayUpdateResult(
                    status="ambiguous_relay",
                    relay_id=None,
                    detail="Multiple open relays exist and fragment message had no relay ID.",
                )
            # Buffer only if tagged with a relay ID so stale untagged messages never pollute future tasks.
            if fragment.relay_id_hint:
                self.db.store_unmatched_fragment(
                    chat_id=chat_id,
                    message_id=message_id,
                    fragment_index=fragment.fragment_index,
                    fragment_value=fragment.fragment_value,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    relay_id_hint=fragment.relay_id_hint,
                )
            return RelayUpdateResult(
                status="buffered",
                relay_id=fragment.relay_id_hint,
                detail=err or "no_matching_relay",
            )

        if target.submitted:
            return RelayUpdateResult(
                status="already_submitted",
                relay_id=target.relay_id,
                detail=f"Relay {target.relay_id} already submitted.",
                dm_message_id=target.dm_message_id,
            )

        store_status, existing_val = self.db.add_relay_fragment(
            relay_id=target.relay_id,
            fragment_index=fragment.fragment_index,
            fragment_value=fragment.fragment_value,
            sender_id=sender_id,
            sender_name=sender_name,
            message_id=message_id,
        )

        if store_status == "conflict":
            return RelayUpdateResult(
                status="conflict",
                relay_id=target.relay_id,
                detail=(
                    f"Fragment {fragment.fragment_index} conflict for {target.relay_id}: "
                    f"existing={existing_val}, received={fragment.fragment_value} from {sender_name}"
                ),
                dm_message_id=target.dm_message_id,
            )

        if store_status == "duplicate":
            ready_check = self.check_ready(target.relay_id)
            if ready_check.status == "ready":
                return ready_check
            return RelayUpdateResult(
                status="duplicate",
                relay_id=target.relay_id,
                detail=f"Duplicate fragment {fragment.fragment_index} ignored.",
                dm_message_id=target.dm_message_id,
            )

        return self.check_ready(target.relay_id)
