"""Export Kitchen Rush v4 JSONL episodes to the v4-native replay format (`kr-replay-v4`).

Note: This exports a v4-native replay schema (7x7 20-station grid, 1-second integer ticks,
multi-appliance slots). It is intentionally distinct from legacy v1/v2 `ui/app.js` / `ui/v2/` viewers.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .env import KitchenEnv
from .index import _parse_jsonl_defensive
from .schema import GRID_SIZE, STATION_COORDS, KitchenInstance, ToolCall


def build_v4_replay_from_jsonl(episode_jsonl_path: Path) -> dict[str, Any]:
    """Deterministically replay a v4 JSONL episode and verify turn_result/final consistency (H4 & M2 fixes)."""
    records = _parse_jsonl_defensive(episode_jsonl_path)
    meta = next((r for r in records if r.get("type") == "meta"), None)
    kref = next((r for r in records if r.get("type") == "kitchen_ref"), None)
    if meta is None or kref is None:
        raise ValueError(f"Episode JSONL {episode_jsonl_path} missing required meta/kitchen_ref records")
    final = next((r for r in reversed(records) if r.get("type") == "final"), None)

    instance = KitchenInstance.from_dict(kref["kitchen"])
    harness = meta.get("harness_limits") or {}
    env = KitchenEnv(
        instance,
        early_stop=bool(harness.get("early_stop", True)),
        max_actions=int(harness.get("max_actions", 160)),
        max_turns=int(harness.get("max_turns", 160)),
        stall_turns=int(harness.get("stall_turns", 12)),
    )

    frames: list[dict[str, Any]] = [
        {
            "tick": env.tick,
            "chef": {"cell": list(env.chef_cell), "station": env.chef_station},
            "state": env.dynamic_state(),
            "events": list(env.t0_events),
        }
    ]

    pending_decision: dict[str, Any] | None = None
    for rec in records:
        rtype = rec.get("type")
        if rtype == "model_response":
            # H4 fix: NEVER execute failed retry responses as phantom empty turns!
            if not rec.get("winning_attempt", False):
                continue
            pending_decision = rec
            continue
        if rtype == "policy_decision":
            pending_decision = rec
            continue
        if rtype != "turn_result":
            continue

        if pending_decision is None or rec.get("request_id") != pending_decision.get("request_id"):
            raise ValueError(
                f"Inconsistent turn_result request_id={rec.get('request_id')!r} "
                f"(pending={pending_decision.get('request_id') if pending_decision else None!r})"
            )
        batch_raw = pending_decision.get("batch") or []
        pending_decision = None
        calls = [
            ToolCall(
                name=c["name"],
                arguments=dict(c.get("arguments") or {}) if isinstance(c.get("arguments"), dict) else {"__raw__": c.get("arguments")},
                provider_call_id=c.get("provider_call_id"),
            )
            for c in batch_raw
        ]
        if env.terminated:
            raise ValueError(f"turn_result {rec.get('request_id')!r} appeared after episode terminated")
        out = env.step_batch(calls)
        if rec.get("tick_after") != env.tick or rec.get("state_at_tick_sha256") != env.state_hash():
            raise ValueError(
                f"turn_result {rec.get('request_id')!r} tick/state hash mismatch: "
                f"recorded=({rec.get('tick_after')}, {rec.get('state_at_tick_sha256')}) vs replayed=({env.tick}, {env.state_hash()})"
            )
        rec_actions = rec.get("actions") or []
        if len(rec_actions) != len(out.actions):
            raise ValueError(f"turn_result {rec.get('request_id')!r} action count mismatch")
        for ra, oa in zip(rec_actions, out.actions):
            if (
                ra.get("name") != oa.name
                or ra.get("arguments") != oa.arguments
                or ra.get("status") != oa.status
                or ra.get("reason_code") != oa.reason_code
            ):
                raise ValueError(f"turn_result {rec.get('request_id')!r} action mismatch: recorded={ra!r} vs replayed={oa!r}")
        frames.append({
            "tick": env.tick,
            "turn": out.turn,
            "chef": {"cell": list(env.chef_cell), "station": env.chef_station},
            "state": env.dynamic_state(),
            "actions": [
                {
                    "name": a.name,
                    "arguments": a.arguments,
                    "status": a.status,
                    "reason_code": a.reason_code,
                    "note": a.note,
                }
                for a in out.actions
            ],
            "events": out.events,
        })

    if final is not None:
        if (
            final.get("tick") != env.tick
            or final.get("state_at_tick_sha256") != env.state_hash()
            or final.get("served") != env.served_count
            or final.get("requested") != len(instance.orders)
            or final.get("turns") != env.turn_count
            or final.get("tool_calls") != env.action_count
            or final.get("invalids") != env.invalid_count
            or final.get("burns") != env.burn_count
            or (final.get("reason_counts") or {}) != env.reason_counts
            or final.get("full_clear") != env.full_clear
        ):
            raise ValueError("Replay final record counters/hash contradict replayed engine state")
        if env.terminated and final.get("terminal") != env.terminal_reason:
            raise ValueError(f"Replay final terminal={final.get('terminal')!r} != replayed {env.terminal_reason!r}")
        if not env.terminated and final.get("terminal") not in ("runner_error", "context_overflow"):
            raise ValueError(f"Replay final terminal={final.get('terminal')!r} invalid for non-terminated episode")

    return {
        "schema": "kr-replay-v4",
        "meta": {
            "protocol": instance.protocol,
            "log_schema": meta.get("log_schema"),
            "episode_id": meta.get("episode_id"),
            "model": meta.get("model_setup_id"),
            "instance_id": instance.instance_id,
            "K": instance.K,
            "P": instance.P,
            "R": instance.R,
            "served": env.served_count,
            "requested": len(instance.orders),
            "clear": env.full_clear,
            "terminal": final["terminal"] if final else env.terminal_reason,
            "turns": env.turn_count,
            "actions": env.action_count,
        },
        "kitchen": {
            "grid_size": GRID_SIZE,
            "stations": {k: list(v) for k, v in sorted(STATION_COORDS.items())},
            "capacities": dict(instance.capacities),
            "ingredient_rules": {k: v.to_dict() for k, v in sorted(instance.ingredient_rules.items())},
            "menu": {k: v.to_dict() for k, v in sorted(instance.menu.items())},
        },
        "frames": frames,
    }


def export_v4_replay(episode_jsonl_path: Path, out_path: Path) -> Path:
    doc = build_v4_replay_from_jsonl(episode_jsonl_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, separators=(",", ":")) + "\n", encoding="utf-8")
    return out_path
