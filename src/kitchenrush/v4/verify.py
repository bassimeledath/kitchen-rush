"""Read-only independent verifier for Kitchen Rush v4 episodes and campaigns (zero model calls)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .adapters import (
    _parse_assistant_message,
    _safe_nonneg_finite_float,
    _safe_nonneg_int,
    build_followup_delta,
    build_initial_delta,
)
from .env import KitchenEnv, apply_changes_to_flat_state
from .exact_solver import replay_verify_witness
from .generator import load_instance
from .record import apply_cache_policy, build_logical_request_payload
from .schema import (
    LOG_SCHEMA,
    MAX_ACTIONS,
    MAX_TURNS,
    RULES_TEXT_SHA256,
    STALL_TURNS,
    TOOL_SCHEMAS_SHA256,
    KitchenInstance,
    ToolCall,
    file_sha256,
    frozen_physics_dict,
    semantic_sha256,
    state_at_tick_sha256,
)

EVALUABLE_TERMINALS = frozenset({"full_clear", "partial", "timeout", "early_stop_impossible", "harness_limit", "stalled"})


def _check_no_pending_leak(obs: dict[str, Any], pending_order_ids: set[str]) -> list[str]:
    seen = {o["order_id"] for o in obs.get("orders", [])}
    leaked = seen & pending_order_ids
    return [f"Observation leaked PENDING orders: {sorted(leaked)}"] if leaked else []


def _float_close(a: float | None, b: float | None, tol: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= tol


def verify_episode(
    episode_path: Path,
    *,
    instances_root: Path | None = None,
    manifest: dict[str, Any] | None = None,
    verify_witness: bool = True,
    witness_cache: dict[str, tuple[bool, str | None]] | None = None,
) -> dict[str, Any]:
    """Independently verify an append-only kr-log-v4.2 episode JSONL file (hardened against C2 loopholes)."""
    errors: list[str] = []
    checks: dict[str, bool] = {}

    if not episode_path.exists():
        return {
            "episode_path": str(episode_path),
            "complete": False,
            "verified": False,
            "scorable": False,
            "errors": ["episode file does not exist"],
            "checks": {},
        }

    raw_bytes = episode_path.read_bytes()
    ep_file_hash = file_sha256(episode_path)
    try:
        decoded = raw_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "errors": [f"Invalid UTF-8: {exc}"],
            "checks": {"jsonl_parse": False},
        }

    lines = decoded.splitlines()
    if not raw_bytes.endswith(b"\n"):
        errors.append("JSONL file does not end with LF (possible truncated write)")

    records: list[dict[str, Any]] = []
    for i, line in enumerate(lines):
        if not line.strip():
            errors.append(f"Empty line at {i + 1}")
            continue
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                errors.append(f"Line {i + 1} is not a JSON object")
            else:
                records.append(obj)
        except json.JSONDecodeError as exc:
            errors.append(f"Truncated/invalid JSON on line {i + 1}: {exc}")

    if errors or len(records) < 3:
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "errors": errors or ["too few records"],
            "checks": {"jsonl_parse": False},
        }
    checks["jsonl_parse"] = True

    try:
        return _verify_parsed_records(
            records=records,
            episode_path=episode_path,
            ep_file_hash=ep_file_hash,
            instances_root=instances_root,
            manifest=manifest,
            verify_witness=verify_witness,
            witness_cache=witness_cache,
            checks=checks,
        )
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "errors": [f"Malformed record structure: {type(exc).__name__}: {exc}"],
            "checks": checks,
        }


def _verify_parsed_records(
    *,
    records: list[dict[str, Any]],
    episode_path: Path,
    ep_file_hash: str,
    instances_root: Path | None,
    manifest: dict[str, Any] | None,
    verify_witness: bool,
    witness_cache: dict[str, tuple[bool, str | None]] | None,
    checks: dict[str, bool],
) -> dict[str, Any]:
    errors: list[str] = []
    meta, kref, init = records[0], records[1], records[2]
    if meta.get("type") != "meta" or kref.get("type") != "kitchen_ref" or init.get("type") != "initial_state":
        errors.append("First 3 records must be meta, kitchen_ref, initial_state")
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "errors": errors,
            "checks": checks,
        }

    if meta.get("log_schema") != LOG_SCHEMA:
        errors.append(f"Unexpected log_schema {meta.get('log_schema')!r} != {LOG_SCHEMA!r}")
    adapter_type = meta.get("adapter_type")
    if adapter_type not in ("llm", "policy"):
        errors.append(f"Invalid adapter_type {adapter_type!r}")
    # C1 fix: never substitute canonical TOOL_SCHEMAS when meta.tool_schemas is missing/empty
    recorded_tool_schemas = meta.get("tool_schemas")
    if (
        not isinstance(recorded_tool_schemas, list)
        or not recorded_tool_schemas
        or meta.get("tool_schemas_sha256") != TOOL_SCHEMAS_SHA256
        or semantic_sha256(recorded_tool_schemas) != TOOL_SCHEMAS_SHA256
    ):
        errors.append("meta tool_schemas or tool_schemas_sha256 mismatch with canonical v4 TOOL_SCHEMAS")
    if meta.get("rules_text_sha256") != RULES_TEXT_SHA256:
        errors.append("meta rules_text_sha256 mismatch with canonical v4 RULES_TEXT")

    frozen_phys = frozen_physics_dict()
    if meta.get("physics") != frozen_phys:
        errors.append("meta physics mismatch with frozen v4 physics")

    # 1. Instance identity & stored kitchen/validation check (C2: require validation.json when instances_root passed)
    instance = KitchenInstance.from_dict(kref["kitchen"])
    if instance.physics != frozen_phys:
        errors.append("instance physics mismatch with frozen v4 physics")
    if instance.full_sha256 != kref.get("instance_full_sha256") or instance.instance_id != kref.get("instance_id"):
        errors.append("Embedded kitchen_ref hash mismatch")
    if meta.get("instance_full_sha256") != instance.full_sha256 or meta.get("instance_id") != instance.instance_id:
        errors.append("meta instance identity mismatch with kitchen_ref")

    validation_sidecar: dict[str, Any] | None = None
    if instances_root is not None:
        inst_dir = instances_root / instance.instance_id
        if not inst_dir.exists():
            errors.append(f"Missing stored instance directory {inst_dir}")
        else:
            stored_inst, validation_sidecar = load_instance(inst_dir)
            if stored_inst.full_sha256 != instance.full_sha256:
                errors.append("Embedded kitchen differs from stored kitchen.json")
            if validation_sidecar is None:
                errors.append(f"Missing private validation.json sidecar in {inst_dir}")
            elif validation_sidecar.get("certification") != "KPR_CERTIFIED":
                errors.append(f"Instance certification is {validation_sidecar.get('certification')!r}, not KPR_CERTIFIED")

    checks["instance_identity"] = len(errors) == 0

    # 2. Witness replay check (memoized via witness_cache when provided: H3 fix)
    if verify_witness and validation_sidecar is not None:
        cached = witness_cache.get(instance.instance_id) if witness_cache is not None else None
        if cached is not None:
            w_ok, w_reason = cached
        else:
            w_acts = [ToolCall(a["name"], dict(a["arguments"])) for a in validation_sidecar.get("witness_actions", [])]
            w_rep = replay_verify_witness(instance, w_acts)
            w_ok = bool(w_rep["ok"])
            w_reason = w_rep.get("reason")
            if witness_cache is not None:
                witness_cache[instance.instance_id] = (w_ok, w_reason)
        checks["witness_replay"] = w_ok
        if not w_ok:
            errors.append(f"Archived witness failed replay: {w_reason}")

    # 3. Validate harness_limits (C1 fix) & instantiate KitchenEnv
    harness = meta.get("harness_limits")
    expected_limits = {
        "max_actions": MAX_ACTIONS,
        "max_turns": MAX_TURNS,
        "stall_turns": STALL_TURNS,
        "early_stop": True,
    }
    if manifest is not None and isinstance(manifest.get("harness_limits"), dict):
        if harness != manifest["harness_limits"]:
            errors.append(f"meta harness_limits {harness!r} != manifest harness_limits {manifest['harness_limits']!r}")
    if not isinstance(harness, dict) or (
        harness.get("max_actions") != expected_limits["max_actions"]
        or harness.get("max_turns") != expected_limits["max_turns"]
        or harness.get("stall_turns") != expected_limits["stall_turns"]
        or not isinstance(harness.get("early_stop"), bool)
    ):
        errors.append(f"meta harness_limits {harness!r} violates frozen v4 limits {expected_limits!r}")
    harness_safe = harness if isinstance(harness, dict) else expected_limits
    env = KitchenEnv(
        instance,
        early_stop=bool(harness_safe.get("early_stop", True)),
        max_actions=int(harness_safe.get("max_actions", MAX_ACTIONS)),
        max_turns=int(harness_safe.get("max_turns", MAX_TURNS)),
        stall_turns=int(harness_safe.get("stall_turns", STALL_TURNS)),
    )
    static_ctx = env.static_context()
    model_meta = meta.get("model_meta") if isinstance(meta.get("model_meta"), dict) else {}

    if init.get("tick") != 0 or init.get("state_at_tick_sha256") != env.initial_state_hash:
        errors.append("initial_state hash mismatch")
    if init.get("state") != env.initial_flat_state:
        errors.append("initial_state payload mismatch")

    recorded_changes_all: list[list[Any]] = []
    replayed_changes_all: list[list[Any]] = list(env.t0_changes)

    idx = 3
    t0_recorded: list[list[Any]] = []
    while idx < len(records) and records[idx].get("type") == "change":
        t0_recorded.append(records[idx]["row"])
        recorded_changes_all.append(records[idx]["row"])
        idx += 1
    if t0_recorded != env.t0_changes:
        errors.append(f"t0 change rows mismatch: recorded={len(t0_recorded)} vs replayed={len(env.t0_changes)}")

    logical_messages: list[dict[str, Any]] = []
    prev_asst_msg: dict[str, Any] | None = None
    prev_actions: list[dict[str, Any]] = []
    prev_expected_tool_call_ids: list[str] = []
    intents_by_id: dict[str, dict[str, Any]] = {}
    responses_by_id: dict[str, dict[str, Any]] = {}
    turn_first_hash: dict[int, str] = {}

    final_rec: dict[str, Any] | None = None
    total_reported_usd = 0.0
    total_list_usd = 0.0
    any_missing_cost = False
    any_estimated_cost = False
    any_uncertain_billing = False
    any_failed_response = False
    total_input_tok = 0
    total_output_tok = 0
    total_reasoning_tok = 0
    total_cache_read_tok = 0
    any_missing_usage = False
    empty_turns = 0
    truncated_turns = 0

    pending_turn_decision: dict[str, Any] | None = None
    pending_turn_changes: list[list[Any]] = []

    while idx < len(records):
        rec = records[idx]
        rtype = rec.get("type")
        idx += 1

        if final_rec is not None:
            errors.append(f"Trailing record of type {rtype!r} after final record")
            continue

        if rtype == "change":
            pending_turn_changes.append(rec["row"])
            recorded_changes_all.append(rec["row"])
            continue

        if rtype == "request_intent":
            if adapter_type != "llm":
                errors.append("request_intent record forbidden in policy episode")
                continue
            if pending_turn_decision is not None:
                errors.append(f"New request_intent {rec.get('request_id')} while prior winning response had no turn_result")
            req_id = rec["request_id"]
            if req_id in intents_by_id:
                errors.append(f"Duplicate request_intent request_id {req_id!r}")
                continue
            turn_n = int(rec["turn"])
            intents_by_id[req_id] = rec
            if turn_n != env.turn_count + 1:
                errors.append(f"request_intent {req_id} turn={turn_n} != expected {env.turn_count + 1}")
            if rec.get("tick") != env.tick or rec.get("state_at_tick_sha256") != env.state_hash():
                errors.append(f"request_intent {req_id} tick/state hash mismatch")
            obs = env.dynamic_state()
            pending_ids = {oid for oid, os_ in env.orders.items() if os_.status == "PENDING"}
            errors.extend(_check_no_pending_leak(obs, pending_ids))
            if rec.get("observation_sha256") != semantic_sha256(obs):
                errors.append(f"request_intent {req_id} observation_sha256 mismatch")

            req_obj = rec["request"]
            if req_obj.get("tool_schemas_sha256") != TOOL_SCHEMAS_SHA256:
                errors.append(f"request_intent {req_id} tool_schemas_sha256 mismatch")

            delta = list(req_obj.get("delta") or [])
            # C1 fix: authenticate exact prompt/observation/tool-reply delta (blocks prompt/hidden-order injection)
            expected_delta = (
                build_initial_delta(static_ctx, obs)
                if turn_n == 1
                else build_followup_delta(prev_asst_msg, prev_actions, obs)
            )
            if delta != expected_delta:
                errors.append(f"request_intent {req_id} delta mismatch with expected observation/tool-reply messages")

            # M1 tool_call_id pairing check: every retained tool_call_id from prev turn must have a role="tool" reply
            if prev_expected_tool_call_ids:
                replied_ids = [m.get("tool_call_id") for m in delta if m.get("role") == "tool"]
                missing_replies = [tid for tid in prev_expected_tool_call_ids if tid not in replied_ids]
                if missing_replies:
                    errors.append(f"request_intent {req_id} missing tool replies for tool_call_ids: {missing_replies}")

            cand_messages = logical_messages + delta
            params = dict(req_obj.get("params") or {})
            if model_meta.get("model_id") is not None and params.get("model") != model_meta.get("model_id"):
                errors.append(f"request_intent {req_id} params.model mismatch with meta.model_meta.model_id")
            if model_meta.get("cache_policy") is not None and params.get("cache_policy") != model_meta.get("cache_policy"):
                errors.append(f"request_intent {req_id} params.cache_policy mismatch with meta.model_meta.cache_policy")

            logical_payload = build_logical_request_payload(cand_messages, params, recorded_tool_schemas)
            calc_full = semantic_sha256(logical_payload)
            if calc_full != req_obj.get("full_sha256"):
                errors.append(f"request_intent {req_id} full_sha256 mismatch")
            if turn_n in turn_first_hash and turn_first_hash[turn_n] != calc_full:
                errors.append(f"Retry attempt {req_id} changed full_sha256 on turn {turn_n}")
            turn_first_hash[turn_n] = calc_full

            cache_policy = str(params.get("cache_policy", "none"))
            wire_expected = req_obj.get("wire_sha256")
            if cache_policy != "none" and wire_expected is None:
                errors.append(f"request_intent {req_id} missing wire_sha256 under cache_policy={cache_policy!r}")
            elif wire_expected is not None:
                wire_payload = apply_cache_policy(logical_payload, cache_policy)
                calc_wire = semantic_sha256(wire_payload)
                if calc_wire != wire_expected:
                    errors.append(f"request_intent {req_id} wire_sha256 mismatch under cache_policy={cache_policy!r}")
            continue

        if rtype == "model_response":
            if adapter_type != "llm":
                errors.append("model_response record forbidden in policy episode")
                continue
            req_id = rec["request_id"]
            if req_id in responses_by_id:
                errors.append(f"Duplicate model_response request_id {req_id!r}")
                continue
            responses_by_id[req_id] = rec
            intent = intents_by_id.get(req_id)
            if intent is None:
                errors.append(f"model_response {req_id} has no prior request_intent")
            elif int(rec["turn"]) != int(intent["turn"]) or int(rec["turn"]) != env.turn_count + 1:
                errors.append(f"model_response {req_id} turn mismatch with intent/env")
            if rec.get("uncertain_billing"):
                any_uncertain_billing = True
            usage = rec.get("usage") or {}
            cost = rec.get("cost") or {}
            if rec.get("winning_attempt"):
                if rec.get("finish_reason") == "length":
                    truncated_turns += 1
                if pending_turn_decision is not None:
                    errors.append(f"Winning model_response {req_id} arrived before prior turn_result")

                # C1 fix: authenticate batch, assistant_message_for_history, finish_reason, usage, cost against raw response!
                raw_resp = rec.get("response")
                raw_choices = raw_resp.get("choices") if isinstance(raw_resp, dict) else None
                if not isinstance(raw_resp, dict) or not isinstance(raw_choices, list) or not raw_choices or not isinstance(raw_choices[0], dict):
                    errors.append(f"Winning model_response {req_id} missing valid raw response.choices[0]")
                else:
                    choice0 = raw_choices[0]
                    raw_msg0 = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
                    exp_calls, exp_asst_msg, _ = _parse_assistant_message(raw_msg0)
                    exp_batch = [
                        {
                            "name": c.name,
                            "arguments": dict(c.arguments) if isinstance(c.arguments, dict) else {"__raw__": c.arguments},
                            "provider_call_id": c.provider_call_id,
                        }
                        for c in exp_calls
                    ]
                    if rec.get("batch") != exp_batch:
                        errors.append(f"Winning model_response {req_id} batch does not match raw response tool_calls")
                    if rec.get("assistant_message_for_history") != exp_asst_msg:
                        errors.append(f"Winning model_response {req_id} assistant_message_for_history does not match raw response")
                    if rec.get("finish_reason") != choice0.get("finish_reason"):
                        errors.append(f"Winning model_response {req_id} finish_reason does not match raw response")

                    usage_raw = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), dict) else {}
                    p_det = usage_raw.get("prompt_tokens_details") if isinstance(usage_raw.get("prompt_tokens_details"), dict) else {}
                    c_det = usage_raw.get("completion_tokens_details") if isinstance(usage_raw.get("completion_tokens_details"), dict) else {}
                    exp_in = _safe_nonneg_int(usage_raw.get("prompt_tokens"))
                    exp_out = _safe_nonneg_int(usage_raw.get("completion_tokens"))
                    exp_usage = {
                        "input_tokens": exp_in,
                        "output_tokens": exp_out,
                        "reasoning_tokens": _safe_nonneg_int(c_det.get("reasoning_tokens")),
                        "cache_read_tokens": _safe_nonneg_int(p_det.get("cached_tokens")),
                        "cache_write_tokens": _safe_nonneg_int(p_det.get("cache_write_tokens")),
                    }
                    if usage != exp_usage:
                        errors.append(f"Winning model_response {req_id} usage does not match raw response.usage")

                    exp_cost_val = _safe_nonneg_finite_float(usage_raw.get("cost"))
                    exp_csrc = "provider" if exp_cost_val is not None else "missing"
                    if cost.get("cost_source") != exp_csrc or not _float_close(cost.get("reported_usd"), exp_cost_val):
                        errors.append(f"Winning model_response {req_id} cost does not match raw response.usage.cost")
                    in_ppm = model_meta.get("input_price_per_m")
                    out_ppm = model_meta.get("output_price_per_m")
                    if in_ppm is not None and out_ppm is not None:
                        exp_list_usd = (
                            round((exp_in * float(in_ppm) + exp_out * float(out_ppm)) / 1e6, 8)
                            if (exp_in is not None and exp_out is not None)
                            else None
                        )
                        if not _float_close(cost.get("list_usd"), exp_list_usd):
                            errors.append(f"Winning model_response {req_id} list_usd does not match raw response tokens")

                if not rec.get("batch"):
                    empty_turns += 1
                if intent is not None:
                    logical_messages.extend(list(intent["request"].get("delta") or []))
                asst_msg = rec.get("assistant_message_for_history")
                prev_asst_msg = asst_msg
                if asst_msg is not None:
                    logical_messages.append(asst_msg)
                    prev_expected_tool_call_ids = [
                        tc["id"] for tc in (asst_msg.get("tool_calls") or []) if isinstance(tc, dict) and tc.get("id")
                    ]
                else:
                    prev_expected_tool_call_ids = []
                pending_turn_decision = rec
                pending_turn_changes = []
            else:
                any_failed_response = True

            # Accounting checks
            if rec.get("winning_attempt") or (cost.get("cost_source") != "non_billed"):
                in_t = usage.get("input_tokens")
                out_t = usage.get("output_tokens")
                if in_t is None or out_t is None:
                    any_missing_usage = True
                else:
                    total_input_tok += int(in_t)
                    total_output_tok += int(out_t)
                    total_reasoning_tok += int(usage.get("reasoning_tokens") or 0)
                    total_cache_read_tok += int(usage.get("cache_read_tokens") or 0)
                if cost.get("list_usd") is not None:
                    total_list_usd += float(cost["list_usd"])
                rep_usd = cost.get("reported_usd")
                csrc = cost.get("cost_source")
                if csrc == "provider" and rep_usd is not None:
                    total_reported_usd += float(rep_usd)
                elif csrc == "non_billed" and rep_usd == 0.0:
                    pass
                else:
                    any_missing_cost = True
                    if csrc == "estimated":
                        any_estimated_cost = True
            continue

        if rtype == "policy_decision":
            if adapter_type != "policy":
                errors.append("policy_decision record forbidden in llm episode")
                continue
            if pending_turn_decision is not None:
                errors.append(f"policy_decision {rec.get('request_id')} arrived before prior turn_result")
            if rec.get("tick") != env.tick or rec.get("state_at_tick_sha256") != env.state_hash():
                errors.append(f"policy_decision {rec.get('request_id')} tick/state hash mismatch")
            obs = env.dynamic_state()
            pending_ids = {oid for oid, os_ in env.orders.items() if os_.status == "PENDING"}
            errors.extend(_check_no_pending_leak(obs, pending_ids))
            if rec.get("observation_sha256") != semantic_sha256(obs):
                errors.append(f"policy_decision {rec.get('request_id')} observation_sha256 mismatch")
            pending_turn_decision = rec
            pending_turn_changes = []
            continue

        if rtype == "turn_result":
            if pending_turn_decision is None:
                errors.append(f"turn_result {rec.get('request_id')} without prior decision record")
                continue
            if rec.get("request_id") != pending_turn_decision.get("request_id"):
                errors.append(f"turn_result request_id {rec.get('request_id')} != decision {pending_turn_decision.get('request_id')}")
            if env.terminated:
                errors.append(f"turn_result {rec.get('request_id')} appeared after episode already terminated")
                pending_turn_decision = None
                pending_turn_changes = []
                continue
            batch_calls = [
                ToolCall(
                    name=c["name"],
                    arguments=dict(c.get("arguments") or {}) if isinstance(c.get("arguments"), dict) else {"__raw__": c.get("arguments")},
                    provider_call_id=c.get("provider_call_id"),
                )
                for c in (pending_turn_decision.get("batch") or [])
            ]
            out = env.step_batch(batch_calls)
            prev_actions = [
                {
                    "provider_call_id": a.provider_call_id,
                    "status": a.status,
                    "reason_code": a.reason_code,
                    "note": a.note,
                }
                for a in out.actions
            ]
            replayed_changes_all.extend(out.changes)
            if pending_turn_changes != out.changes:
                errors.append(
                    f"Turn {out.turn} change rows mismatch: recorded={len(pending_turn_changes)} vs replayed={len(out.changes)}"
                )
            if rec.get("turn") != out.turn:
                errors.append(f"Turn {out.turn} turn number mismatch: {rec.get('turn')}")
            if rec.get("tick_after") != out.end_tick or rec.get("state_at_tick_sha256") != out.state_hash_after:
                errors.append(f"Turn {out.turn} end tick/state hash mismatch")
            if rec.get("events") != out.events:
                errors.append(f"Turn {out.turn} events mismatch")
            if rec.get("cancelled_call_ids") != out.cancelled_call_ids:
                errors.append(f"Turn {out.turn} cancelled_call_ids mismatch")
            if rec.get("terminated") != out.terminated or rec.get("terminal_reason") != out.terminal_reason:
                errors.append(f"Turn {out.turn} termination status mismatch")
            rec_actions = rec.get("actions") or []
            if len(rec_actions) != len(out.actions):
                errors.append(f"Turn {out.turn} action count mismatch")
            else:
                for ra, oa in zip(rec_actions, out.actions):
                    if (
                        ra.get("name"),
                        ra.get("arguments"),
                        ra.get("status"),
                        ra.get("reason_code"),
                        ra.get("start_tick"),
                        ra.get("end_tick"),
                    ) != (oa.name, oa.arguments, oa.status, oa.reason_code, oa.start_tick, oa.end_tick):
                        errors.append(f"Turn {out.turn} call {oa.call_index} outcome mismatch")
            pending_turn_decision = None
            pending_turn_changes = []
            continue

        if rtype == "final":
            if pending_turn_decision is not None:
                errors.append("Dangling unexecuted decision record before final")
            final_rec = rec
            continue

        errors.append(f"Unknown record type {rtype!r}")

    if pending_turn_decision is not None:
        errors.append("Dangling unexecuted decision record at EOF")

    # 4. Reconcile request_intents vs model_responses
    unresolved_intents = sorted(set(intents_by_id.keys()) - set(responses_by_id.keys()))
    if unresolved_intents:
        errors.append(f"Unresolved request_intent(s) without model_response: {unresolved_intents}")
    checks["request_reconciliation"] = len(unresolved_intents) == 0

    # 5. Reconstruct flat state directly from recorded change rows & compare hash
    reconstructed_flat = apply_changes_to_flat_state(init["state"], recorded_changes_all)
    reconstructed_hash = state_at_tick_sha256(env.tick, reconstructed_flat)
    checks["change_row_replay"] = (reconstructed_hash == env.state_hash()) and (recorded_changes_all == replayed_changes_all)
    if not checks["change_row_replay"]:
        errors.append("Change-row reconstruction failed to match replayed engine state")

    # 6. Strict final record verification (C2 fix: terminal, counters, usage_total, cost_total)
    complete = final_rec is not None
    checks["final_record"] = complete
    if final_rec is not None:
        rec_term = final_rec.get("terminal")
        if env.terminated:
            if rec_term != env.terminal_reason:
                errors.append(f"final terminal={rec_term!r} != replayed env.terminal_reason={env.terminal_reason!r}")
        else:
            # Non-terminated engine may ONLY end with terminal="runner_error" on an LLM run (e.g. cap or provider error)
            if rec_term != "runner_error" or adapter_type != "llm":
                errors.append(f"Episode ended before engine termination with invalid terminal={rec_term!r}")
            elif not any_failed_response and not any_uncertain_billing and len(unresolved_intents) == 0:
                # Could be a clean pre-send CapExceededError before writing request_intent; allow runner_error only
                pass

        if final_rec.get("tick") != env.tick or final_rec.get("state_at_tick_sha256") != env.state_hash():
            errors.append("final tick/state_at_tick_sha256 mismatch")
        if final_rec.get("turns") != env.turn_count or final_rec.get("tool_calls") != env.action_count:
            errors.append("final turns/tool_calls mismatch")
        if final_rec.get("served") != env.served_count or final_rec.get("requested") != len(instance.orders):
            errors.append("final served/requested mismatch")
        if final_rec.get("full_clear") != env.full_clear:
            errors.append("final full_clear mismatch")
        if final_rec.get("invalids") != env.invalid_count or final_rec.get("burns") != env.burn_count:
            errors.append("final invalids/burns mismatch")
        if (final_rec.get("reason_counts") or {}) != env.reason_counts:
            errors.append("final reason_counts mismatch")

        if adapter_type == "llm":
            if final_rec.get("empty_turns") != empty_turns or final_rec.get("truncated_turns") != truncated_turns:
                errors.append("final empty_turns/truncated_turns mismatch")
            expected_cost_complete = (
                (not any_missing_cost)
                and (not any_estimated_cost)
                and (not any_uncertain_billing)
                and (len(unresolved_intents) == 0)
            )
            if bool(final_rec.get("cost_complete")) != expected_cost_complete:
                errors.append(f"final cost_complete={final_rec.get('cost_complete')} != expected {expected_cost_complete}")
            expected_usage_complete = (not any_missing_usage) and (not any_uncertain_billing) and (len(unresolved_intents) == 0)
            if bool(final_rec.get("usage_complete")) != expected_usage_complete:
                errors.append(f"final usage_complete={final_rec.get('usage_complete')} != expected {expected_usage_complete}")

            ut = final_rec.get("usage_total") or {}
            if expected_usage_complete:
                if (
                    ut.get("input_tokens") != total_input_tok
                    or ut.get("output_tokens") != total_output_tok
                    or ut.get("reasoning_tokens") != total_reasoning_tok
                    or ut.get("cache_read_tokens") != total_cache_read_tok
                ):
                    errors.append("final usage_total mismatch with summed model_response usage")
            else:
                if ut.get("output_tokens") is not None or ut.get("input_tokens") is not None:
                    errors.append("final usage_total must be null when usage_complete is False")

            ct = final_rec.get("cost_total") or {}
            if expected_cost_complete:
                if not _float_close(ct.get("reported_usd"), total_reported_usd):
                    errors.append(f"final reported_usd={ct.get('reported_usd')} != summed {total_reported_usd}")
            else:
                if ct.get("reported_usd") is not None:
                    errors.append("final reported_usd must be null when cost_complete is False")
            if expected_usage_complete:
                if not _float_close(ct.get("list_usd"), total_list_usd):
                    errors.append(f"final list_usd={ct.get('list_usd')} != summed {total_list_usd}")
            else:
                if ct.get("list_usd") is not None:
                    errors.append("final list_usd must be null when usage_complete is False")
        else:
            # Policy episodes must never claim API usage or cost completeness (C1 fix)
            if final_rec.get("usage_complete") is not False or final_rec.get("cost_complete") is not False:
                errors.append("policy episode final record must have usage_complete=False and cost_complete=False")
            ct = final_rec.get("cost_total") or {}
            if ct.get("reported_usd") is not None or ct.get("list_usd") is not None:
                errors.append("policy episode final cost_total must be null")

    # 7. Optional manifest eligibility check
    precommitted_primary = True
    if manifest is not None:
        ep_id = meta.get("episode_id")
        planned = {e["episode_id"]: e for e in manifest.get("planned_episodes", [])}
        if ep_id not in planned:
            precommitted_primary = False
        else:
            p = planned[ep_id]
            if p.get("instance_full_sha256") != instance.full_sha256 or p.get("model_setup_id") != meta.get("model_setup_id"):
                errors.append("Episode does not match immutable manifest entry")

    verified = complete and (len(errors) == 0)
    terminal = final_rec.get("terminal") if final_rec else None
    scorable = bool(
        verified
        and precommitted_primary
        and terminal in EVALUABLE_TERMINALS
        and not any_uncertain_billing
    )

    return {
        "episode_id": meta.get("episode_id"),
        "episode_path": str(episode_path),
        "episode_file_sha256": ep_file_hash,
        "instance_id": instance.instance_id,
        "model_setup_id": meta.get("model_setup_id"),
        "adapter_type": adapter_type,
        "terminal": terminal,
        "complete": complete,
        "verified": verified,
        "scorable": scorable,
        "precommitted_primary": precommitted_primary,
        "usage_complete": bool(final_rec.get("usage_complete")) if final_rec else False,
        "cost_complete": bool(final_rec.get("cost_complete")) if final_rec else False,
        "unresolved_intents": unresolved_intents,
        "checks": checks,
        "errors": errors,
    }


def verify_campaign(
    campaign_dir: Path,
    *,
    instances_root: Path | None = None,
    write_reports: bool = True,
) -> dict[str, Any]:
    """Read-only verification of all episodes declared in a campaign's immutable manifest.json."""
    manifest_path = campaign_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ep_dir = campaign_dir / "episodes"
    ver_dir = campaign_dir / "verification"
    if write_reports:
        ver_dir.mkdir(parents=True, exist_ok=True)

    counts = {
        "planned": len(manifest.get("planned_episodes", [])),
        "attempted": 0,
        "complete": 0,
        "verified": 0,
        "scorable": 0,
        "excluded": 0,
        "missing": 0,
    }
    reports: list[dict[str, Any]] = []

    for entry in manifest.get("planned_episodes", []):
        ep_id = entry["episode_id"]
        ep_path = ep_dir / f"{ep_id}.jsonl"
        if not ep_path.exists():
            counts["missing"] += 1
            continue
        counts["attempted"] += 1
        rep = verify_episode(ep_path, instances_root=instances_root, manifest=manifest)
        reports.append(rep)
        if rep["complete"]:
            counts["complete"] += 1
        if rep["verified"]:
            counts["verified"] += 1
        if rep["scorable"]:
            counts["scorable"] += 1
        else:
            counts["excluded"] += 1
        if write_reports:
            (ver_dir / f"{ep_id}.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return {
        "campaign_id": manifest.get("campaign_id"),
        "counts": counts,
        "reports": reports,
    }
