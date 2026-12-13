"""Crash-safe append-only kr-log-v4.2 JSONL episode recorder with pre-send / pre-exec fsync."""

from __future__ import annotations

import copy
import os
import time
from pathlib import Path
from typing import Any

from .env import BatchOutcome
from .schema import (
    LOG_SCHEMA,
    REASON_CODE_VERSION,
    TOOL_SCHEMAS,
    tools_for,
    semantic_sha256,
    KitchenInstance,
    canonical_json,
    file_sha256,
    rules_text_for,
)


def apply_cache_policy(logical_payload: dict[str, Any], cache_policy: str) -> dict[str, Any]:
    """Pure deterministic cache-breakpoint decorator shared by adapters.py and verify.py."""
    wire = copy.deepcopy(logical_payload)
    messages = wire.get("messages")
    if not isinstance(messages, list) or not messages:
        return wire

    if cache_policy in ("anthropic_ephemeral_latest", "google_ephemeral_latest"):
        # Mark system prompt (index 0) and the latest user message with ephemeral cache_control
        if messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str):
            messages[0]["content"] = [
                {"type": "text", "text": messages[0]["content"], "cache_control": {"type": "ephemeral"}}
            ]
        last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
        if last_user >= 0 and isinstance(messages[last_user].get("content"), str):
            messages[last_user]["content"] = [
                {"type": "text", "text": messages[last_user]["content"], "cache_control": {"type": "ephemeral"}}
            ]
    return wire


def build_logical_request_payload(
    messages: list[dict[str, Any]],
    params: dict[str, Any],
    tool_schemas: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "messages": messages,
        "params": params,
        "tools": TOOL_SCHEMAS if tool_schemas is None else tool_schemas,
    }


def build_wire_http_body(logical_payload: dict[str, Any], cache_policy: str) -> dict[str, Any]:
    """Build the exact cache-decorated HTTP JSON body sent over the wire (minus auth header)."""
    wire = apply_cache_policy(logical_payload, cache_policy)
    http_body = dict(wire.get("params") or {})
    http_body.pop("cache_policy", None)
    http_body["messages"] = wire["messages"]
    http_body["tools"] = wire["tools"]
    http_body.setdefault("usage", {"include": True})
    return http_body


class EpisodeRecorder:
    """Exclusive-create, append-only, fsync-enforced JSONL recorder for kr-log-v4.2."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.tool_schemas = TOOL_SCHEMAS
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive-create refuses overwriting any existing/incomplete episode file
        self._fp = self.path.open("x", encoding="utf-8", newline="\n")

    def _append(self, record: dict[str, Any], *, do_fsync: bool = True) -> None:
        line = canonical_json(record) + "\n"
        self._fp.write(line)
        self._fp.flush()
        if do_fsync:
            os.fsync(self._fp.fileno())

    def close(self) -> None:
        if not self._fp.closed:
            self._fp.flush()
            os.fsync(self._fp.fileno())
            self._fp.close()

    def __enter__(self) -> EpisodeRecorder:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def write_meta(
        self,
        *,
        episode_id: str,
        campaign_id: str,
        instance: KitchenInstance,
        model_setup_id: str,
        attempt: int,
        adapter_type: str,  # "llm" | "policy"
        model_meta: dict[str, Any],
        harness_limits: dict[str, Any],
        source_hash: str = "dev",
        pricing_ref: str | dict[str, Any] | None = None,
    ) -> None:
        _, rules_sha = rules_text_for(instance.allow_speculative_preparation, instance.protocol)
        self.tool_schemas = tools_for(instance.protocol)
        self._append({
            "type": "meta",
            "log_schema": LOG_SCHEMA,
            "reason_code_version": REASON_CODE_VERSION,
            "protocol": instance.protocol,
            "config_version": instance.config_version,
            "episode_id": episode_id,
            "campaign_id": campaign_id,
            "instance_id": instance.instance_id,
            "instance_full_sha256": instance.full_sha256,
            "model_setup_id": model_setup_id,
            "attempt": attempt,
            "adapter_type": adapter_type,
            "model_meta": model_meta,
            "physics": dict(instance.physics),
            "tool_schemas": self.tool_schemas,
            "tool_schemas_sha256": semantic_sha256(self.tool_schemas),
            "rules_text_sha256": rules_sha,
            "harness_limits": harness_limits,
            "pricing_ref": pricing_ref or {},
            "source_hash": source_hash,
            "started_wall": round(time.time(), 6),
        })

    def write_kitchen_ref(self, instance: KitchenInstance) -> None:
        self._append({
            "type": "kitchen_ref",
            "instance_id": instance.instance_id,
            "instance_full_sha256": instance.full_sha256,
            "kitchen": instance.to_dict(),
        })

    def write_initial_state(self, tick: int, flat_state: dict[str, Any], state_hash: str) -> None:
        self._append({
            "type": "initial_state",
            "tick": tick,
            "state": flat_state,
            "state_at_tick_sha256": state_hash,
        })

    def write_changes(self, rows: list[list[Any]], *, do_fsync: bool = False) -> None:
        for row in rows:
            self._append({"type": "change", "row": row}, do_fsync=False)
        if do_fsync and rows:
            self._fp.flush()
            os.fsync(self._fp.fileno())

    def write_request_intent(
        self,
        *,
        turn: int,
        request_id: str,
        tick: int,
        state_hash: str,
        observation_sha256: str,
        delta: list[dict[str, Any]],
        params: dict[str, Any],
        full_sha256: str,
        wire_sha256: str | None,
        spend_reservation_usd: float,
    ) -> None:
        """MUST be called & fsynced BEFORE any network send."""
        self._append(
            {
                "type": "request_intent",
                "turn": turn,
                "request_id": request_id,
                "tick": tick,
                "state_at_tick_sha256": state_hash,
                "observation_sha256": observation_sha256,
                "request": {
                    "delta": delta,
                    "params": params,
                    "tool_schemas_sha256": semantic_sha256(self.tool_schemas),
                    "full_sha256": full_sha256,
                    "wire_sha256": wire_sha256,
                },
                "spend_reservation_usd": spend_reservation_usd,
                "intent_wall": round(time.time(), 6),
            },
            do_fsync=True,
        )

    def write_model_response(
        self,
        *,
        turn: int,
        request_id: str,
        response: dict[str, Any] | None,
        assistant_message_for_history: dict[str, Any] | None,
        batch: list[dict[str, Any]],
        http_status: int | None,
        error: str | None,
        finish_reason: str | None,
        turn_issue: str | None,
        usage: dict[str, Any],
        cost: dict[str, Any],
        timing: dict[str, Any],
        served_by: dict[str, Any],
        uncertain_billing: bool = False,
        winning_attempt: bool = True,
        error_body: str | None = None,
        error_kind: str | None = None,
    ) -> None:
        """MUST be called & fsynced AFTER response and BEFORE executing tools."""
        rec: dict[str, Any] = {
            "type": "model_response",
            "turn": turn,
            "request_id": request_id,
            "response": response,
            "assistant_message_for_history": assistant_message_for_history,
            "batch": batch,
            "http_status": http_status,
            "error": error,
            "finish_reason": finish_reason,
            "turn_issue": turn_issue,
            "usage": usage,
            "cost": cost,
            "timing": timing,
            "served_by": served_by,
            "uncertain_billing": uncertain_billing,
            "winning_attempt": winning_attempt,
        }
        if error_body is not None:
            rec["error_body"] = error_body
        if error_kind is not None:
            rec["error_kind"] = error_kind
        self._append(rec, do_fsync=True)

    def write_policy_decision(
        self,
        *,
        turn: int,
        request_id: str,
        tick: int,
        state_hash: str,
        observation_sha256: str,
        batch: list[dict[str, Any]],
        policy_name: str,
        clairvoyant: bool = False,
    ) -> None:
        self._append(
            {
                "type": "policy_decision",
                "turn": turn,
                "request_id": request_id,
                "tick": tick,
                "state_at_tick_sha256": state_hash,
                "observation_sha256": observation_sha256,
                "batch": batch,
                "policy_name": policy_name,
                "clairvoyant": clairvoyant,
                "wall": round(time.time(), 6),
            },
            do_fsync=True,
        )

    def write_turn_result(self, request_id: str, outcome: BatchOutcome) -> None:
        """MUST be called & fsynced AFTER tool execution."""
        self.write_changes(outcome.changes, do_fsync=False)
        self._append(
            {
                "type": "turn_result",
                "turn": outcome.turn,
                "request_id": request_id,
                "start_tick": outcome.start_tick,
                "tick_after": outcome.end_tick,
                "state_at_tick_sha256": outcome.state_hash_after,
                "actions": [
                    {
                        "call_index": a.call_index,
                        "call_id": a.call_id,
                        "provider_call_id": a.provider_call_id,
                        "name": a.name,
                        "arguments": a.arguments,
                        "status": a.status,
                        "reason_code": a.reason_code,
                        "note": a.note,
                        "start_tick": a.start_tick,
                        "arrival_tick": a.start_tick,
                        "end_tick": a.end_tick,
                    }
                    for a in outcome.actions
                ],
                "events": outcome.events,
                "cancelled_call_ids": outcome.cancelled_call_ids,
                "cancel_cause": outcome.cancel_cause,
                "terminated": outcome.terminated,
                "terminal_reason": outcome.terminal_reason,
            },
            do_fsync=True,
        )

    def write_final(
        self,
        *,
        terminal: str,
        tick: int,
        state_hash: str,
        turns: int,
        tool_calls: int,
        served: int,
        requested: int,
        full_clear: bool,
        invalids: int,
        burns: int,
        reason_counts: dict[str, int],
        empty_turns: int,
        truncated_turns: int,
        usage_total: dict[str, Any],
        cost_total: dict[str, Any],
        usage_complete: bool,
        cost_complete: bool,
        unresolved_reservations_usd: float = 0.0,
    ) -> None:
        self._append(
            {
                "type": "final",
                "terminal": terminal,
                "tick": tick,
                "state_at_tick_sha256": state_hash,
                "turns": turns,
                "tool_calls": tool_calls,
                "served": served,
                "requested": requested,
                "full_clear": full_clear,
                "invalids": invalids,
                "burns": burns,
                "reason_counts": reason_counts,
                "empty_turns": empty_turns,
                "truncated_turns": truncated_turns,
                "usage_total": usage_total,
                "cost_total": cost_total,
                "usage_complete": usage_complete,
                "cost_complete": cost_complete,
                "unresolved_reservations_usd": round(unresolved_reservations_usd, 6),
                "finished_wall": round(time.time(), 6),
            },
            do_fsync=True,
        )


def compute_episode_file_sha256(path: Path) -> str:
    return file_sha256(path)
