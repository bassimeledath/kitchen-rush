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
    """Deterministically replay a v4 JSONL episode and return a `kr-replay-v4` replay document (H4 & M2 fixes)."""
    records = _parse_jsonl_defensive(episode_jsonl_path)
    meta = next((r for r in records if r.get("type") == "meta"), None)
    kref = next((r for r in records if r.get("type") == "kitchen_ref"), None)
    if meta is None or kref is None:
        raise ValueError(f"Episode JSONL {episode_jsonl_path} missing required meta/kitchen_ref records")
    final = next((r for r in reversed(records) if r.get("type") == "final"), None)
    executed_req_ids = {
        r.get("request_id") for r in records if r.get("type") == "turn_result" and r.get("request_id") is not None
    }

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

    for rec in records:
        rtype = rec.get("type")
        if rtype == "model_response":
            # H4 fix: NEVER execute failed retry responses as phantom empty turns!
            if not rec.get("winning_attempt", False):
                continue
        elif rtype != "policy_decision":
            continue

        # M2 fix: skip dangling unexecuted decision records without a recorded turn_result
        if rec.get("request_id") not in executed_req_ids:
            continue

        batch_raw = rec.get("batch") or []
        calls = [
            ToolCall(
                name=c["name"],
                arguments=dict(c.get("arguments") or {}) if isinstance(c.get("arguments"), dict) else {"__raw__": c.get("arguments")},
                provider_call_id=c.get("provider_call_id"),
            )
            for c in batch_raw
        ]
        if not env.terminated:
            out = env.step_batch(calls)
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
