"""Read-only independent verifier for Kitchen Rush v4 episodes and campaigns (zero model calls)."""

from __future__ import annotations

import itertools
import json
import math
import os
import statistics
import tempfile
from pathlib import Path
from typing import Any

from . import matched
from .adapters import (
    MAX_PRE_SEND_RETRIES,
    _classify_error,
    _is_context_overflow_error,
    _parse_assistant_message,
    _reject_nan_constant,
    _reject_nonfinite_float,
    _safe_nonneg_finite_float,
    _safe_nonneg_int,
    build_followup_delta,
    build_initial_delta,
)
from .calibrate import compute_abundant_peaks, compute_two_wave_peaks
from .env import KitchenEnv, apply_changes_to_flat_state
from .exact_solver import replay_verify_witness
from .generator import load_instance
from .heuristics import BoundedWIPOraclePolicy, OfflineWitnessPolicy, ReferencePolicy, make_online_policy
from .recipes import UnsupportedK, recipe_diagnostics, recipe_targets
from .record import build_logical_request_payload, build_wire_http_body
from .schema import (
    A_MAX,
    A_MIN,
    ALL_INGREDIENTS,
    APPLIANCES,
    ARRIVAL_MAX_TICKS,
    ARRIVAL_MIN_TICKS,
    BINDING_MIN_TICKS,
    BURN_WINDOW_TICKS,
    CHEF_BUSY_MAX,
    CHOPPABLE_ONLY,
    CONFIG_VERSION,
    COOK_MAX_TICKS,
    COOK_MIN_TICKS,
    COOKABLE_APPLIANCE,
    DELTA_ONLINE_TICKS,
    LEVEL_PRESETS,
    LOG_SCHEMA,
    MAX_ACTIONS,
    MAX_BATCH_CALLS,
    MAX_TURNS,
    N_INITIAL_VISIBLE,
    N_MENU_RECIPES,
    N_ORDERS_DEFAULT,
    NKPR_CAP_MAX,
    NKPR_COOK_MAX_TICKS,
    NKPR_COOK_MIN_TICKS,
    PAD_GAP_MED_L_FRAC,
    PAD_GAP_MIN_TICKS,
    PROTOCOL,
    R_TOLERANCE,
    REASON_CODE_VERSION,
    STALL_TURNS,
    tools_for,
    WAKE_PROTOCOL,
    WAKE_VERSION,
    KitchenInstance,
    ToolCall,
    arrival_lead_for_p,
    burn_window_for_p,
    deadline_pad_for_p,
    exogenous_wave_arrivals,
    file_sha256,
    frozen_physics_dict,
    max_actions_for_n,
    nkpr_for_level,
    nkpr_wave_sizes,
    rules_text_for,
    semantic_sha256,
    state_at_tick_sha256,
    window_cap_for_pr,
)

EVALUABLE_TERMINALS = frozenset({
    "full_clear",
    "partial",
    "timeout",
    "early_stop_impossible",
    "harness_limit",
    "stalled",
    "context_overflow",
})


def _check_no_pending_leak(obs: dict[str, Any], pending_order_ids: set[str]) -> list[str]:
    seen = {o["order_id"] for o in obs.get("orders", [])}
    leaked = seen & pending_order_ids
    return [f"Observation leaked PENDING orders: {sorted(leaked)}"] if leaked else []


def _float_close(a: float | None, b: float | None, tol: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) <= tol


def _validate_matched(instance: KitchenInstance, sidecar: dict[str, Any]) -> list[str]:
    """Rebuild each derivative from its certified parent before allowing different physics."""
    try:
        level = sidecar["level"]
        parent = KitchenInstance.from_dict(sidecar["parent"])
        cert = sidecar["parent_validation"]
        if cert["certification"] != "NKPR_CERTIFIED" or cert["level"] != "L8":
            return ["Matched kitchens require an original NKPR L8 parent"]
        if parent.allow_speculative_preparation or level not in matched.SETTINGS or level == "L4":
            return ["Invalid matched setting or speculative preparation"]
        if parent.protocol != WAKE_PROTOCOL or parent.config_version != WAKE_VERSION:
            return ["Invalid matched parent protocol or version"]
        if parent.physics != frozen_physics_dict(
            config_version=parent.config_version,
            allow_speculative_preparation=False,
            cook_min_ticks=NKPR_COOK_MIN_TICKS,
            cook_max_ticks=NKPR_COOK_MAX_TICKS,
            burn_window_ticks=3,
        ):
            return ["Invalid matched parent physics"]
        errors = validate_certified_instance(parent, cert)
        if errors:
            return [f"Matched parent: {err}" for err in errors]
        extension = 0
        if level == "L0":
            expected, plan, extension = matched.serial_control(matched.derive(parent, "L1"))
            if sidecar["witness_actions"] != plan:
                return ["Incorrect serial schedule"]
        else:
            expected = matched.derive(parent, level)
        if sidecar["requested"] != matched.requested(parent, level, extension):
            return ["Invalid matched setting metadata"]
        if instance.full_sha256 != expected.full_sha256:
            return ["Matched kitchen differs from the expected transformation"]
        # The deadline reference must equal the actual parent delivery times.
        cap = max_actions_for_n(16)
        env = KitchenEnv(parent, max_actions=cap, max_turns=cap)
        for action in cert["witness_actions"]:
            env.step_batch([ToolCall(**action)])
        if not env.full_clear or env.invalid_count or env.burn_count or any(
            x.served_tick != x.order.deadline_tick - 6 for x in env.orders.values()
        ):
            return ["Invalid matched reference deliveries"]
        actions = sidecar["witness_actions"]
        if sidecar["witness_batches"] != [[a] for a in actions]:
            return ["Matched witness batches disagree with the schedule"]
        if level == "L1" and actions != matched.online_plan(instance):
            return ["Short schedule differs from the online controller"]
        if level not in ("L0", "L1") and actions != cert["witness_actions"]:
            return ["Full shifts must use the original L8 schedule"]
        replay = replay_verify_witness(instance, [ToolCall(**a) for a in actions])
        if not replay["ok"] or replay != sidecar["witness_replay"]:
            return ["Invalid matched schedule replay"]
        if (sidecar["instance_id"] != instance.instance_id
                or sidecar["instance_full_sha256"] != instance.full_sha256):
            return ["Matched instance identity mismatch"]
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, RuntimeError) as exc:
        return [f"Invalid matched certificate: {exc}"]
    return []


def validate_certified_instance(instance: KitchenInstance, sidecar: dict[str, Any]) -> list[str]:
    """Check an exact KPR, generated NKPR or matched L8 certificate."""
    errs: list[str] = []
    cert = sidecar.get("certification")
    if cert == matched.CERT:
        return _validate_matched(instance, sidecar)
    if cert not in ("KPR_CERTIFIED", "NKPR_CERTIFIED"):
        errs.append(f"Instance certification is {cert!r}, expected 'KPR_CERTIFIED' or 'NKPR_CERTIFIED'")
    if sidecar.get("instance_full_sha256") != instance.full_sha256 or sidecar.get("instance_id") != instance.instance_id:
        errs.append("Validation sidecar instance identity mismatch")

    is_nkpr = cert == "NKPR_CERTIFIED"
    if is_nkpr:
        lvl = sidecar.get("level")
        if lvl is not None:
            try:
                ps = nkpr_for_level(lvl)
            except ValueError:
                errs.append(f"NKPR_CERTIFIED sidecar has invalid level={lvl!r}")
                return errs
            if (
                len(instance.orders) != int(ps["N"])
                or instance.K != int(ps["K"])
                or abs(instance.P - float(ps["P"])) > 1e-6
                or abs(instance.R - float(ps["R"])) > 1e-6
            ):
                errs.append(
                    f"Instance (N={len(instance.orders)}, K={instance.K}, P={instance.P}, R={instance.R}) "
                    f"does not match {lvl} preset ({ps['N']}, {ps['K']}, {ps['P']}, {ps['R']})"
                )
        exp_n_orders = len(instance.orders)
        if exp_n_orders < 2:
            errs.append(f"NKPR_CERTIFIED order count N={exp_n_orders} < 2")
        exp_n_init = None
        cook_min, cook_max = NKPR_COOK_MIN_TICKS, NKPR_COOK_MAX_TICKS
        exp_burn_window = burn_window_for_p(instance.P)
        arr_min, arr_max = 0, instance.horizon_tick
    else:
        cook_min, cook_max = COOK_MIN_TICKS, COOK_MAX_TICKS
        exp_burn_window = BURN_WINDOW_TICKS
        exp_n_orders = N_ORDERS_DEFAULT
        exp_n_init = N_INITIAL_VISIBLE
        arr_min, arr_max = ARRIVAL_MIN_TICKS, ARRIVAL_MAX_TICKS

    # 1. Ingredient rules & appliance capacities
    if set(instance.ingredient_rules.keys()) != set(ALL_INGREDIENTS):
        errs.append("Certified instance ingredient_rules catalog mismatch")
    else:
        for ing, rule in instance.ingredient_rules.items():
            exp_app = COOKABLE_APPLIANCE.get(ing)
            if rule.appliance != exp_app:
                errs.append(f"Certified rule for {ing!r} has appliance={rule.appliance!r} != {exp_app!r}")
            if exp_app is not None:
                if rule.cookable_from not in ("RAW", "CHOPPED"):
                    errs.append(f"Certified cookable {ing!r} has invalid cookable_from={rule.cookable_from!r}")
                if not (cook_min <= rule.cook_time <= cook_max):
                    errs.append(f"Certified cookable {ing!r} cook_time={rule.cook_time} outside [{cook_min}, {cook_max}]")
                if rule.burn_window != exp_burn_window:
                    errs.append(f"Certified cookable {ing!r} burn_window={rule.burn_window} != {exp_burn_window}")
            else:
                if rule.cook_time != 0 or rule.burn_window != 0 or rule.cookable_from is not None:
                    errs.append(f"Certified non-cookable {ing!r} has non-zero cook/burn fields")
                if rule.choppable != (ing in CHOPPABLE_ONLY):
                    errs.append(f"Certified non-cookable {ing!r} choppable mismatch")

    if set(instance.capacities.keys()) != set(APPLIANCES):
        errs.append("Certified instance appliance capacities mismatch")
    else:
        for app, cap in instance.capacities.items():
            if type(cap) is not int or cap < 1:
                errs.append(f"Certified appliance {app!r} capacity={cap!r} must be >= 1")

    # 2. Menu recipes shape & uniqueness
    try:
        n_prep_t, q_types_t = recipe_targets(instance.K)
    except UnsupportedK as exc:
        errs.append(f"Invalid certified K={instance.K}: {exc}")
    else:
        if len(instance.menu) != N_MENU_RECIPES:
            errs.append(f"Certified instance has {len(instance.menu)} menu recipes != expected {N_MENU_RECIPES}")
        seen_sigs: set[tuple[tuple[str, bool, str | None], ...]] = set()
        for rid, rec in instance.menu.items():
            ings = [it.ingredient for it in rec.ingredients]
            if len(ings) != len(set(ings)):
                errs.append(f"Certified recipe {rid} contains duplicate ingredients")
            sig = tuple(sorted((it.ingredient, it.chop, it.cook) for it in rec.ingredients))
            if sig in seen_sigs:
                errs.append(f"Certified menu contains duplicate recipe signature at {rid}")
            seen_sigs.add(sig)
            d = recipe_diagnostics(rec)
            if d["n_prep"] != n_prep_t or d["q_types"] != q_types_t or d["n_cook"] < 1:
                errs.append(f"Certified recipe {rid} violates K={instance.K} shape: {d}")
            if instance.K == 1 and d["n_cook"] != 1:
                errs.append(f"Certified K=1 recipe {rid} must have n_cook=1, got {d['n_cook']}")

    # 3. Orders & horizon
    if len(instance.orders) != exp_n_orders:
        errs.append(f"Certified instance has {len(instance.orders)} orders != required {exp_n_orders}")
    else:
        exp_oids = [f"O{i + 1}" for i in range(exp_n_orders)]
        if [o.order_id for o in instance.orders] != exp_oids:
            errs.append(f"Certified order IDs {[o.order_id for o in instance.orders]} != {exp_oids}")
        if exp_n_init is not None:
            n_t0 = sum(1 for o in instance.orders if o.arrival_tick == 0)
            if n_t0 != exp_n_init:
                errs.append(f"Certified instance has {n_t0} t=0 orders != required {exp_n_init}")
        for o in instance.orders:
            if o.recipe_id not in instance.menu:
                errs.append(f"Certified order {o.order_id} references unknown recipe {o.recipe_id!r}")
            if o.arrival_tick != 0 and not (arr_min <= o.arrival_tick <= arr_max):
                errs.append(f"Certified order {o.order_id} arrival_tick={o.arrival_tick} outside [{arr_min}, {arr_max}]")
            if o.deadline_tick < o.arrival_tick:
                errs.append(f"Certified order {o.order_id} deadline_tick < arrival_tick")
        if instance.horizon_tick != max(o.deadline_tick for o in instance.orders):
            errs.append(f"Certified horizon_tick={instance.horizon_tick} != max deadline {max(o.deadline_tick for o in instance.orders)}")

    if is_nkpr:
        from dataclasses import replace as _dc_replace

        t0_orders = tuple(_dc_replace(o, arrival_tick=0) for o in instance.orders)
        peaks = compute_two_wave_peaks(t0_orders, instance.menu, instance.ingredient_rules)
        C = sum(max(0, peaks.get(a, 0) - 1) for a in APPLIANCES)
        min_c = 1 if instance.K == 1 else 3
        r_tol = R_TOLERANCE + 0.06
        if C < min_c:
            errs.append(f"NKPR instance C={C} < min_c={min_c}")
        else:
            r_actual = 1.0 - sum(max(0, instance.capacities[a] - 1) for a in APPLIANCES if peaks.get(a, 0) > 0) / C
            if abs(r_actual - instance.R) > r_tol + 1e-6:
                errs.append(f"NKPR R_actual={r_actual:.4f} violates R={instance.R} tolerance {r_tol:.2f}")

        diag = sidecar.get("diagnostics") if isinstance(sidecar.get("diagnostics"), dict) else {}
        serve_ticks = diag.get("serve_ticks_online")
        first_touch = diag.get("first_touch_online")
        serial_ticks = diag.get("serial_serve_ticks")
        if not isinstance(serve_ticks, dict):
            errs.append("NKPR sidecar missing diagnostics.serve_ticks_online")
        elif instance.P > 1e-9 and not isinstance(first_touch, dict):
            errs.append("NKPR sidecar missing diagnostics.first_touch_online")
        elif instance.P <= 1e-9 and not isinstance(serial_ticks, dict):
            errs.append("NKPR P=0 sidecar missing diagnostics.serial_serve_ticks")
        else:
            pad_s = deadline_pad_for_p(instance.P)
            exp_wave_sizes = nkpr_wave_sizes(len(instance.orders))
            exp_wave_arrivals = exogenous_wave_arrivals(exp_wave_sizes, instance.P)
            exp_per_order_arrs = [
                arr for wsz, arr in zip(exp_wave_sizes, exp_wave_arrivals) for _ in range(wsz)
            ]
            actual_arrs = [o.arrival_tick for o in instance.orders]
            if actual_arrs != exp_per_order_arrs:
                errs.append(
                    f"NKPR exogenous wave arrivals mismatch: got {actual_arrs}, expected {exp_per_order_arrs}"
                )
            win_cap = window_cap_for_pr(instance.P, instance.R)
            for o in instance.orders:
                ts = serve_ticks.get(o.order_id)
                if type(ts) is not int or ts < o.arrival_tick:
                    errs.append(f"NKPR invalid serve_ticks_online[{o.order_id!r}]={ts!r}")
                    continue
                if instance.P <= 1e-9:
                    if o.arrival_tick != 0:
                        errs.append(f"NKPR P=0 order {o.order_id} arrival_tick={o.arrival_tick} != 0")
                    sts = serial_ticks.get(o.order_id)
                    if type(sts) is not int or sts < 0:
                        errs.append(f"NKPR invalid serial_serve_ticks[{o.order_id!r}]={sts!r}")
                        continue
                    exp_dl = max(sts + 15, ts + pad_s)
                else:
                    exp_dl = ts + pad_s
                    if o.deadline_tick - o.arrival_tick > win_cap:
                        errs.append(
                            f"NKPR order {o.order_id} window={o.deadline_tick - o.arrival_tick} > window_cap={win_cap}"
                        )
                if o.deadline_tick != exp_dl:
                    errs.append(f"NKPR order {o.order_id} deadline_tick={o.deadline_tick} != calibrated {exp_dl}")
        return errs

    # 4. Solver runs & calibration math re-check (Codex C2 & Opus L4) for KPR_CERTIFIED
    solver_runs = sidecar.get("solver_runs")
    if not isinstance(solver_runs, list) or not solver_runs:
        errs.append("Validation sidecar missing required OPTIMAL solver_runs records")
    else:
        # Preserve the FIRST occurrence of each purpose (actual capacities solo_L runs precede R=0 binding solo_L runs)
        by_purpose: dict[str, dict[str, Any]] = {}
        for r in solver_runs:
            if isinstance(r, dict) and isinstance(r.get("purpose"), str):
                by_purpose.setdefault(r["purpose"], r)
        req_purposes = {"T_parallel", "h_parallel"} | {f"solo_L:{o.order_id}" for o in instance.orders}
        if instance.R > 0.0:
            req_purposes |= {"T_parallel_R0_binding", "h_parallel_R0_binding"}
        missing_opt = False
        for purp in sorted(req_purposes):
            sr = by_purpose.get(purp)
            obj_val = sr.get("objective") if isinstance(sr, dict) else None
            if sr is None or sr.get("status") != "OPTIMAL" or type(obj_val) is not int or obj_val < 0:
                errs.append(f"Validation sidecar missing valid OPTIMAL solver_run with integer objective for {purp!r}")
                missing_opt = True

        if not missing_opt and not errs:
            L_map = {o.order_id: int(by_purpose[f"solo_L:{o.order_id}"]["objective"]) for o in instance.orders}
            b_ticks = {o.order_id: o.arrival_tick + L_map[o.order_id] for o in instance.orders}
            T_parallel = int(by_purpose["T_parallel"]["objective"])
            h_parallel = int(by_purpose["h_parallel"]["objective"])

            # Recompute exact strict-serial T_serial and h_serial over 4! permutations
            T_serial = 10**9
            h_serial = 10**9
            for perm in itertools.permutations(instance.orders):
                t = 0
                max_pad = 0
                for o in perm:
                    st = max(t, o.arrival_tick)
                    fin = st + L_map[o.order_id]
                    max_pad = max(max_pad, fin - b_ticks[o.order_id])
                    t = fin
                if t < T_serial:
                    T_serial = t
                if max_pad < h_serial:
                    h_serial = max_pad

            # Recompute R_actual & C
            peaks = compute_abundant_peaks(instance.orders, instance.menu, instance.ingredient_rules)
            C = sum(max(0, peaks.get(a, 0) - 1) for a in APPLIANCES)
            min_c = 1 if instance.K == 1 else 4
            if C < min_c:
                errs.append(f"Certified instance C={C} < min_c={min_c}")
            else:
                r_actual = 1.0 - sum(max(0, instance.capacities[a] - 1) for a in APPLIANCES if peaks.get(a, 0) > 0) / C
                if abs(r_actual - instance.R) > R_TOLERANCE + 1e-6:
                    errs.append(f"Certified R_actual={r_actual:.4f} violates R={instance.R} tolerance {R_TOLERANCE}")

            A = (T_serial - T_parallel) / T_serial if T_serial > 0 else 0.0
            if not (A_MIN - 1e-6 <= A <= A_MAX + 1e-6):
                errs.append(f"Certified overlap advantage A={A:.4f} outside [{A_MIN}, {A_MAX}]")

            h_floor = h_parallel + DELTA_ONLINE_TICKS
            pad_gap = h_serial - h_floor
            med_L = statistics.median(L_map.values())
            if pad_gap < max(PAD_GAP_MIN_TICKS, PAD_GAP_MED_L_FRAC * med_L) - 1e-6:
                errs.append(f"Certified pad_gap={pad_gap} below minimum threshold")

            h_P = int(math.ceil(round((1.0 - instance.P) * h_serial + instance.P * h_floor, 9)))
            if instance.P > 0.0 and h_P >= h_serial:
                errs.append(f"Certified h_P={h_P} >= h_serial={h_serial} for P={instance.P}")
            for o in instance.orders:
                exp_dl = b_ticks[o.order_id] + h_P
                if o.deadline_tick != exp_dl:
                    errs.append(f"Certified order {o.order_id} deadline_tick={o.deadline_tick} != b_i+h_P={exp_dl}")

            sr_h = by_purpose["h_parallel"]
            if sr_h.get("makespan") and sr_h.get("busy_ticks") is not None:
                busy_share = float(sr_h["busy_ticks"]) / float(sr_h["makespan"])
                if busy_share > CHEF_BUSY_MAX + 1e-6:
                    errs.append(f"Certified chef_busy_share={busy_share:.4f} > {CHEF_BUSY_MAX}")

            if instance.R > 0.0:
                T_r0 = int(by_purpose["T_parallel_R0_binding"]["objective"])
                h_r0 = int(by_purpose["h_parallel_R0_binding"]["objective"])
                if max(T_parallel - T_r0, h_parallel - h_r0) < BINDING_MIN_TICKS:
                    errs.append(f"Certified R={instance.R} fails binding scarcity gate ({BINDING_MIN_TICKS} ticks)")
    return errs


def _is_planned_primary(episode_path: Path, manifest: dict[str, Any] | None, episode_id: str | None = None) -> bool:
    if manifest is None:
        return False
    cand_id = episode_id or episode_path.stem
    for e in manifest.get("planned_episodes", []):
        if isinstance(e, dict) and e.get("episode_id") == cand_id:
            return e.get("primary") is True
    return False


def _atomic_write_json_report(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def verify_episode(
    episode_path: Path,
    *,
    instances_root: Path | None = None,
    manifest: dict[str, Any] | None = None,
    verify_witness: bool = True,
    witness_cache: dict[tuple[str, str], tuple[bool, str | None]] | None = None,
    expected_episode_id: str | None = None,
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
            obj = json.loads(line, parse_constant=_reject_nan_constant, parse_float=_reject_nonfinite_float)
            if not isinstance(obj, dict):
                errors.append(f"Line {i + 1} is not a JSON object")
            else:
                records.append(obj)
        except (json.JSONDecodeError, ValueError) as exc:
            errors.append(f"Truncated/invalid JSON on line {i + 1}: {exc}")

    if errors or len(records) < 3:
        first_ep_id = records[0].get("episode_id") if (records and isinstance(records[0], dict)) else None
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "precommitted_primary": _is_planned_primary(episode_path, manifest, first_ep_id),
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
            expected_episode_id=expected_episode_id,
            checks=checks,
        )
    except (KeyError, TypeError, ValueError, RuntimeError, AttributeError, IndexError) as exc:
        first_ep_id = records[0].get("episode_id") if (records and isinstance(records[0], dict)) else None
        return {
            "episode_path": str(episode_path),
            "episode_file_sha256": ep_file_hash,
            "complete": False,
            "verified": False,
            "scorable": False,
            "precommitted_primary": _is_planned_primary(episode_path, manifest, first_ep_id),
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
    witness_cache: dict[tuple[str, str], tuple[bool, str | None]] | None,
    expected_episode_id: str | None,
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
            "precommitted_primary": _is_planned_primary(episode_path, manifest, meta.get("episode_id")),
            "errors": errors,
            "checks": checks,
        }

    if meta.get("log_schema") != LOG_SCHEMA:
        errors.append(f"Unexpected log_schema {meta.get('log_schema')!r} != {LOG_SCHEMA!r}")
    instance = KitchenInstance.from_dict(kref["kitchen"])
    if (instance.protocol, instance.config_version) not in (
        (PROTOCOL, CONFIG_VERSION), (WAKE_PROTOCOL, WAKE_VERSION)
    ) or (instance.protocol == WAKE_PROTOCOL and instance.allow_speculative_preparation):
        errors.append("Unknown v4 protocol/configuration")
    if meta.get("protocol") != instance.protocol or meta.get("config_version") != instance.config_version:
        errors.append("Episode and instance protocols disagree")
    tools_sha = semantic_sha256(tools_for(instance.protocol))
    if meta.get("reason_code_version") != REASON_CODE_VERSION:
        errors.append(f"Unexpected reason_code_version {meta.get('reason_code_version')!r} != {REASON_CODE_VERSION!r}")
    adapter_type = meta.get("adapter_type")
    if adapter_type not in ("llm", "policy"):
        errors.append(f"Invalid adapter_type {adapter_type!r}")
    # C1 fix: never substitute canonical TOOL_SCHEMAS when meta.tool_schemas is missing/empty
    recorded_tool_schemas = meta.get("tool_schemas")
    if (
        not isinstance(recorded_tool_schemas, list)
        or not recorded_tool_schemas
        or meta.get("tool_schemas_sha256") != tools_sha
        or semantic_sha256(recorded_tool_schemas) != tools_sha
    ):
        errors.append("meta tool_schemas or tool_schemas_sha256 mismatch with canonical v4 TOOL_SCHEMAS")

    # 1. Instance identity & stored kitchen/validation check (C2, H4 & M4 fixes)
    _, expected_rules_sha = rules_text_for(instance.allow_speculative_preparation, instance.protocol)
    if meta.get("rules_text_sha256") != expected_rules_sha:
        errors.append("meta rules_text_sha256 mismatch with canonical v4 rules text")
    if instance.full_sha256 != kref.get("instance_full_sha256") or instance.instance_id != kref.get("instance_id"):
        errors.append("Embedded kitchen_ref hash mismatch")
    if meta.get("instance_full_sha256") != instance.full_sha256 or meta.get("instance_id") != instance.instance_id:
        errors.append("meta instance identity mismatch with kitchen_ref")

    validation_sidecar: dict[str, Any] | None = None
    cert_errors: list[str] = []
    if instances_root is not None:
        inst_dir = instances_root / instance.instance_id
        if not inst_dir.exists():
            errors.append(f"Missing stored instance directory {inst_dir}")
        else:
            try:
                stored_inst, validation_sidecar = load_instance(inst_dir)
            except (OSError, json.JSONDecodeError, ValueError, KeyError, TypeError) as exc:
                errors.append(f"Failed to load stored instance {inst_dir}: {exc}")
            else:
                if stored_inst.full_sha256 != instance.full_sha256:
                    errors.append("Embedded kitchen differs from stored kitchen.json")
                if validation_sidecar is None:
                    errors.append(f"Missing private validation.json sidecar in {inst_dir}")
                else:
                    cert_errors = validate_certified_instance(instance, validation_sidecar)
                    errors.extend(cert_errors)

    # Matched derivatives need a verified private certificate. Without one, fail closed
    # under the original rules instead of trusting the burn window embedded in a trace.
    pickup = burn_window_for_p(instance.P)
    if validation_sidecar and not cert_errors and validation_sidecar.get("certification") == matched.CERT:
        pickup = matched.SETTINGS[validation_sidecar["level"]][1]
    frozen_phys_v4 = frozen_physics_dict(allow_speculative_preparation=instance.allow_speculative_preparation)
    frozen_phys_nkpr = frozen_physics_dict(
        config_version=instance.config_version,
        allow_speculative_preparation=instance.allow_speculative_preparation,
        cook_min_ticks=NKPR_COOK_MIN_TICKS,
        cook_max_ticks=NKPR_COOK_MAX_TICKS,
        burn_window_ticks=pickup,
    )
    cookable_rules = [r for r in instance.ingredient_rules.values() if r.appliance is not None]
    rules_match_nkpr = bool(cookable_rules) and all(
        NKPR_COOK_MIN_TICKS <= r.cook_time <= NKPR_COOK_MAX_TICKS and r.burn_window == pickup
        for r in cookable_rules
    )
    rules_match_v4 = bool(cookable_rules) and all(
        COOK_MIN_TICKS <= r.cook_time <= COOK_MAX_TICKS and r.burn_window == BURN_WINDOW_TICKS
        for r in cookable_rules
    )
    expected_phys = frozen_phys_nkpr if (rules_match_nkpr and not rules_match_v4) else frozen_phys_v4
    if instance.physics != expected_phys:
        errors.append("instance physics mismatch with frozen v4 physics")
    if meta.get("physics") != expected_phys:
        errors.append("meta physics mismatch with frozen v4 physics")

    checks["instance_identity"] = len(errors) == 0

    # 2. Witness replay check (memoized via witness_cache keyed by (full_sha256, instances_root): H3 & L1 fixes)
    if verify_witness and validation_sidecar is not None:
        cache_key = (instance.full_sha256, str(instances_root))
        cached = witness_cache.get(cache_key) if witness_cache is not None else None
        if cached is not None:
            w_ok, w_reason = cached
        else:
            w_acts = [ToolCall(a["name"], dict(a["arguments"])) for a in validation_sidecar.get("witness_actions", [])]
            w_rep = replay_verify_witness(instance, w_acts)
            w_ok = bool(w_rep["ok"])
            w_reason = w_rep.get("reason")
            if witness_cache is not None:
                witness_cache[cache_key] = (w_ok, w_reason)
        checks["witness_replay"] = w_ok
        if not w_ok:
            errors.append(f"Archived witness failed replay: {w_reason}")

    # 3. Validate harness_limits (C1 fix, supporting dynamic max_actions_for_n(N) for unbounded levels)
    harness = meta.get("harness_limits")
    inst_max_act = max_actions_for_n(len(instance.orders))
    exp_max_act = inst_max_act
    if manifest is not None and manifest.get("limit_policy") != "per_instance" and isinstance(manifest.get("planned_episodes"), list):
        planned_ns = [
            int(e["N"])
            for e in manifest["planned_episodes"]
            if isinstance(e, dict) and isinstance(e.get("N"), int)
        ]
        if planned_ns:
            exp_max_act = max(inst_max_act, max(max_actions_for_n(n) for n in planned_ns))
    expected_limits = {
        "max_actions": exp_max_act,
        "max_turns": exp_max_act,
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
        or harness.get("early_stop") is not True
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
    turn_attempts: dict[int, int] = {}
    turn_retry_allowed: dict[int, bool] = {}
    turn_won: set[int] = set()
    seen_policy_req_ids: set[str] = set()

    ref_policy: ReferencePolicy | None = None
    if adapter_type == "policy":
        p_name = model_meta.get("policy_name")
        if p_name == "policy:offline_witness_clairvoyant":
            if validation_sidecar is not None and isinstance(validation_sidecar.get("witness_batches"), list):
                w_batches = [
                    [ToolCall(c["name"], dict(c["arguments"])) for c in b]
                    for b in validation_sidecar["witness_batches"]
                ]
                ref_policy = OfflineWitnessPolicy(w_batches)
                ref_policy.reset()
            elif instances_root is not None:
                errors.append("Cannot verify offline_witness_clairvoyant without validation_sidecar.witness_batches")
        elif isinstance(p_name, str) and p_name.startswith("policy:oracle_wip_") and p_name[len("policy:oracle_wip_") :].isdigit():
            max_wip = int(p_name[len("policy:oracle_wip_") :])
            if max_wip < 1:
                errors.append(f"Invalid policy_name in meta.model_meta: max_wip must be >= 1 in {p_name!r}")
            else:
                ref_policy = BoundedWIPOraclePolicy(instance, max_wip=max_wip)
                ref_policy.reset()
        elif isinstance(p_name, str) and p_name:
            try:
                ref_policy = make_online_policy(p_name)
                ref_policy.reset()
            except ValueError as exc:
                errors.append(f"Invalid policy_name in meta.model_meta: {exc}")
        else:
            errors.append("Missing policy_name in meta.model_meta for policy episode")

    final_rec: dict[str, Any] | None = None
    total_reported_usd = 0.0
    total_list_usd = 0.0
    expected_unresolved_usd = 0.0
    any_missing_cost = False
    any_estimated_cost = False
    any_uncertain_billing = False
    any_failed_response = False
    any_context_overflow = False
    total_input_tok = 0
    total_output_tok = 0
    total_reasoning_tok = 0
    total_cache_read_tok = 0
    any_missing_usage = False
    empty_turns = 0
    truncated_turns = 0

    pending_intent_id: str | None = None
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
            if env.terminated:
                errors.append(f"request_intent {rec.get('request_id')} appeared after episode already terminated")
            if pending_intent_id is not None:
                errors.append(f"Interleaved request_intent {rec.get('request_id')} while {pending_intent_id} awaits model_response")
            if pending_turn_decision is not None:
                errors.append(f"New request_intent {rec.get('request_id')} while prior winning response had no turn_result")
            req_id = rec["request_id"]
            if req_id in intents_by_id:
                errors.append(f"Duplicate request_intent request_id {req_id!r}")
                continue
            turn_n = int(rec["turn"])
            exp_attempt_idx = turn_attempts.get(turn_n, 0)
            exp_req_id = f"{meta.get('episode_id')}:t{turn_n}:a{exp_attempt_idx}"
            if req_id != exp_req_id:
                errors.append(f"request_intent request_id {req_id!r} != expected {exp_req_id!r}")
            if turn_n in turn_won:
                errors.append(f"request_intent {req_id} issued on turn {turn_n} after winning attempt already recorded")
            elif turn_n in turn_attempts:
                if turn_attempts[turn_n] >= MAX_PRE_SEND_RETRIES + 1:
                    errors.append(
                        f"request_intent {req_id} exceeds max {MAX_PRE_SEND_RETRIES + 1} attempts (1 + {MAX_PRE_SEND_RETRIES} retries) on turn {turn_n}"
                    )
                elif not turn_retry_allowed.get(turn_n, False):
                    errors.append(f"request_intent {req_id} retried turn {turn_n} after non-retryable failure")
            intents_by_id[req_id] = rec
            pending_intent_id = req_id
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
            if req_obj.get("tool_schemas_sha256") != tools_sha:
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
            # M1 fix: require exact params reconstruction from model_meta (reject extra/injected keys & check route_order)
            missing_meta_keys = [k for k in ("model_id", "max_tokens", "tool_choice", "cache_policy") if model_meta.get(k) is None]
            if missing_meta_keys:
                errors.append(f"meta.model_meta missing required keys: {missing_meta_keys}")
            else:
                expected_params: dict[str, Any] = {
                    "model": model_meta["model_id"],
                    "max_tokens": model_meta["max_tokens"],
                    "tool_choice": model_meta["tool_choice"],
                    "cache_policy": model_meta["cache_policy"],
                }
                if model_meta.get("temperature") is not None:
                    expected_params["temperature"] = model_meta["temperature"]
                if model_meta.get("reasoning") is not None:
                    expected_params["reasoning"] = dict(model_meta["reasoning"])
                if model_meta.get("route_order"):
                    expected_params["provider"] = {
                        "order": list(model_meta["route_order"]),
                        "allow_fallbacks": False,
                        "require_parameters": True,
                    }
                    if model_meta.get("max_price") is not None:
                        expected_params["provider"]["max_price"] = model_meta["max_price"]
                if params != expected_params:
                    errors.append(f"request_intent {req_id} params mismatch with meta.model_meta")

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
                http_body = build_wire_http_body(logical_payload, cache_policy)
                calc_wire = semantic_sha256(http_body)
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
            if pending_intent_id != req_id:
                errors.append(f"Out-of-order model_response {req_id} (expected in-flight intent {pending_intent_id!r})")
            pending_intent_id = None
            resp_turn = int(rec["turn"])
            if resp_turn in turn_won:
                errors.append(f"model_response {req_id} arrived on turn {resp_turn} after a winning attempt already succeeded")
            turn_attempts[resp_turn] = turn_attempts.get(resp_turn, 0) + 1
            if turn_attempts[resp_turn] > MAX_PRE_SEND_RETRIES + 1:
                errors.append(f"model_response {req_id} exceeds max {MAX_PRE_SEND_RETRIES + 1} attempts on turn {resp_turn}")
            intent = intents_by_id.get(req_id)
            if intent is None:
                errors.append(f"model_response {req_id} has no prior request_intent")
            elif resp_turn != int(intent["turn"]) or resp_turn != env.turn_count + 1:
                errors.append(f"model_response {req_id} turn mismatch with intent/env")
            if rec.get("uncertain_billing"):
                any_uncertain_billing = True
            usage = rec.get("usage") or {}
            cost = rec.get("cost") or {}
            if rec.get("winning_attempt"):
                turn_won.add(resp_turn)
                turn_retry_allowed[resp_turn] = False
                if rec.get("error") is not None:
                    errors.append(f"Winning model_response {req_id} must have error=None")
                if rec.get("uncertain_billing"):
                    errors.append(f"Winning model_response {req_id} cannot have uncertain_billing=True")
                hs = rec.get("http_status")
                if not isinstance(hs, int) or not (200 <= hs < 300):
                    errors.append(f"Winning model_response {req_id} has non-2xx http_status={hs!r}")
                if rec.get("finish_reason") == "length":
                    truncated_turns += 1
                if pending_turn_decision is not None:
                    errors.append(f"Winning model_response {req_id} arrived before prior turn_result")

                # C1, C2, M2, H3 & M1 fixes: authenticate batch, assistant_message_for_history, finish_reason, usage, cost against raw response!
                raw_resp = rec.get("response")
                raw_choices = raw_resp.get("choices") if isinstance(raw_resp, dict) else None
                raw_reported_usd: float | None = None
                raw_list_usd: float | None = None
                has_raw_list_usd = False
                if (
                    not isinstance(raw_resp, dict)
                    or raw_resp.get("error")
                    or not isinstance(raw_choices, list)
                    or not raw_choices
                    or not isinstance(raw_choices[0], dict)
                    or raw_choices[0].get("error")
                    or raw_choices[0].get("finish_reason") == "error"
                    or not isinstance(raw_choices[0].get("message"), dict)
                ):
                    errors.append(f"Winning model_response {req_id} missing valid error-free raw response.choices[0].message")
                else:
                    choice0 = raw_choices[0]
                    raw_msg0 = choice0["message"]
                    exp_calls, exp_asst_msg, _ = _parse_assistant_message(raw_msg0, finish_reason=choice0.get("finish_reason"))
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
                    raw_reported_usd = exp_cost_val
                    exp_csrc = "provider" if exp_cost_val is not None else "missing"
                    rec_rep_usd = cost.get("reported_usd")
                    exact_cost_ok = (
                        (rec_rep_usd is None and exp_cost_val is None)
                        or (
                            rec_rep_usd is not None
                            and not isinstance(rec_rep_usd, bool)
                            and exp_cost_val is not None
                            and float(rec_rep_usd) == float(exp_cost_val)
                        )
                    )
                    if cost.get("cost_source") != exp_csrc or not exact_cost_ok:
                        errors.append(f"Winning model_response {req_id} cost does not match raw response.usage.cost")
                    in_ppm = model_meta.get("input_price_per_m")
                    out_ppm = model_meta.get("output_price_per_m")
                    if in_ppm is not None and out_ppm is not None:
                        exp_list_usd = (
                            round((exp_in * float(in_ppm) + exp_out * float(out_ppm)) / 1e6, 8)
                            if (exp_in is not None and exp_out is not None)
                            else None
                        )
                        raw_list_usd = exp_list_usd
                        has_raw_list_usd = True
                        rec_list_usd = cost.get("list_usd")
                        exact_list_ok = (
                            (rec_list_usd is None and exp_list_usd is None)
                            or (
                                rec_list_usd is not None
                                and not isinstance(rec_list_usd, bool)
                                and exp_list_usd is not None
                                and float(rec_list_usd) == float(exp_list_usd)
                            )
                        )
                        if not exact_list_ok:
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
                        tc["id"]
                        for tc in (asst_msg.get("tool_calls") or [])
                        if isinstance(tc, dict) and isinstance(tc.get("id"), str) and tc["id"]
                    ]
                else:
                    prev_expected_tool_call_ids = []
                pending_turn_decision = rec
                pending_turn_changes = []
            else:
                any_failed_response = True
                # C2, H1, M2 & L1 fixes: strictly validate non-winning attempt using shared _classify_error
                if rec.get("batch"):
                    errors.append(f"Non-winning model_response {req_id} must have empty batch")
                if rec.get("assistant_message_for_history") is not None:
                    errors.append(f"Non-winning model_response {req_id} must have assistant_message_for_history=None")
                if not rec.get("error"):
                    errors.append(f"Non-winning model_response {req_id} must record a truthy error")
                ti = rec.get("turn_issue")
                hs = rec.get("http_status")
                rec_unc = bool(rec.get("uncertain_billing"))
                rec_csrc = cost.get("cost_source")
                if cost.get("list_usd") is not None:
                    errors.append(f"Non-winning model_response {req_id} must have list_usd=None")
                if ti == "http_error":
                    if not isinstance(hs, int):
                        errors.append(f"Non-winning http_error {req_id} missing integer http_status")
                        turn_retry_allowed[resp_turn] = False
                    else:
                        if "error_body" in rec:
                            err_payload = rec.get("error_body")
                        else:
                            err_txt = str(rec.get("error") or "")
                            err_payload = err_txt.split(": ", 1)[1] if ": " in err_txt else err_txt
                        safe_r, known_nb = _classify_error(hs, err_payload)
                        if rec_unc != (not known_nb):
                            errors.append(f"Non-winning http_error {req_id} uncertain_billing={rec_unc} inconsistent with HTTP {hs}")
                        exp_csrc = "non_billed" if known_nb else "uncertain"
                        if rec_csrc != exp_csrc:
                            errors.append(f"Non-winning http_error {req_id} cost_source={rec_csrc!r} != {exp_csrc!r}")
                        turn_retry_allowed[resp_turn] = safe_r
                elif ti == "transport_error":
                    if hs is not None:
                        errors.append(f"Non-winning transport_error {req_id} must have http_status=None")
                    # M1 fix: allow non_billed / retry ONLY on confirmed pre-send DNS or ConnectionRefusedError
                    pre_send_kinds = {"URLError:gaierror", "URLError:ConnectionRefusedError"}
                    err_kind = rec.get("error_kind")
                    is_pre_send = err_kind in pre_send_kinds
                    if rec_unc != (not is_pre_send):
                        errors.append(
                            f"Non-winning transport_error {req_id} uncertain_billing={rec_unc} inconsistent with error_kind={err_kind!r}"
                        )
                    exp_csrc = "non_billed" if is_pre_send else "uncertain"
                    if rec_csrc != exp_csrc:
                        errors.append(f"Non-winning transport_error {req_id} cost_source={rec_csrc!r} != {exp_csrc!r}")
                    turn_retry_allowed[resp_turn] = is_pre_send
                elif ti == "provider_json_error":
                    raw_r = rec.get("response")
                    raw_cs = raw_r.get("choices") if isinstance(raw_r, dict) else None
                    choice0_err = (
                        isinstance(raw_cs, list)
                        and bool(raw_cs)
                        and isinstance(raw_cs[0], dict)
                        and (bool(raw_cs[0].get("error")) or raw_cs[0].get("finish_reason") == "error")
                    )
                    if not isinstance(raw_r, dict) or (not raw_r.get("error") and not choice0_err):
                        errors.append(f"Non-winning provider_json_error {req_id} missing raw error response")
                    if choice0_err:
                        safe_r, known_nb = False, False
                    else:
                        safe_r, known_nb = _classify_error(hs if isinstance(hs, int) else None, raw_r)
                    if rec_unc != (not known_nb):
                        errors.append(f"Non-winning provider_json_error {req_id} uncertain_billing inconsistent with error payload")
                    exp_csrc = "non_billed" if known_nb else "uncertain"
                    if rec_csrc != exp_csrc:
                        errors.append(f"Non-winning provider_json_error {req_id} cost_source={rec_csrc!r} != {exp_csrc!r}")
                    turn_retry_allowed[resp_turn] = safe_r
                elif ti == "context_overflow":
                    err_payload = rec.get("error_body") if isinstance(rec.get("error_body"), str) else (rec.get("response") or rec.get("error"))
                    if not _is_context_overflow_error(hs if isinstance(hs, int) else None, err_payload):
                        errors.append(f"Non-winning context_overflow {req_id} payload does not match context overflow")
                    if rec_unc or rec_csrc != "non_billed":
                        errors.append(f"Non-winning context_overflow {req_id} must be uncertain_billing=False, cost_source='non_billed'")
                    any_context_overflow = True
                    turn_retry_allowed[resp_turn] = False
                elif ti in ("empty_choices", "malformed_message"):
                    if not rec_unc or rec_csrc != "uncertain":
                        errors.append(f"Non-winning {ti} {req_id} must be uncertain_billing=True, cost_source='uncertain'")
                    turn_retry_allowed[resp_turn] = False
                else:
                    errors.append(f"Non-winning model_response {req_id} has invalid turn_issue={ti!r}")
                    turn_retry_allowed[resp_turn] = False

                if rec_csrc == "non_billed" and cost.get("reported_usd") != 0.0:
                    errors.append(f"Non-winning non_billed {req_id} must have reported_usd=0.0")
                elif rec_csrc == "uncertain" and cost.get("reported_usd") is not None:
                    errors.append(f"Non-winning uncertain {req_id} must have reported_usd=None")

            # Accounting checks (M1 fix: sum raw-derived charges on winning attempts)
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
                if rec.get("winning_attempt"):
                    if has_raw_list_usd:
                        if raw_list_usd is not None:
                            total_list_usd += float(raw_list_usd)
                    elif cost.get("list_usd") is not None:
                        total_list_usd += float(cost["list_usd"])
                    csrc = cost.get("cost_source")
                    if csrc == "provider" and raw_reported_usd is not None:
                        total_reported_usd += float(raw_reported_usd)
                    else:
                        any_missing_cost = True
                        if csrc == "estimated":
                            any_estimated_cost = True
                        res_amt = intents_by_id[req_id].get("spend_reservation_usd") if req_id in intents_by_id else 0.0
                        expected_unresolved_usd += float(res_amt or 0.0)
                else:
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
                        if rec.get("uncertain_billing"):
                            res_amt = intents_by_id[req_id].get("spend_reservation_usd") if req_id in intents_by_id else 0.0
                            expected_unresolved_usd += float(res_amt or 0.0)
            continue

        if rtype == "policy_decision":
            if adapter_type != "policy":
                errors.append("policy_decision record forbidden in llm episode")
                continue
            if env.terminated:
                errors.append(f"policy_decision {rec.get('request_id')} appeared after episode already terminated")
            if pending_turn_decision is not None:
                errors.append(f"policy_decision {rec.get('request_id')} arrived before prior turn_result")
            p_req_id = rec.get("request_id")
            p_turn_n = int(rec["turn"])
            exp_p_req_id = f"{meta.get('episode_id')}:t{p_turn_n}:a0"
            if not isinstance(p_req_id, str) or not p_req_id or p_req_id in seen_policy_req_ids:
                errors.append(f"policy_decision has missing or duplicate request_id {p_req_id!r}")
            else:
                seen_policy_req_ids.add(p_req_id)
                if p_req_id != exp_p_req_id:
                    errors.append(f"policy_decision request_id {p_req_id!r} != expected {exp_p_req_id!r}")
            if p_turn_n != env.turn_count + 1:
                errors.append(f"policy_decision {p_req_id} turn={rec.get('turn')} != expected {env.turn_count + 1}")
            p_batch = rec.get("batch")
            if not isinstance(p_batch, list) or len(p_batch) > MAX_BATCH_CALLS:
                errors.append(f"policy_decision {p_req_id} invalid batch length")
            if rec.get("tick") != env.tick or rec.get("state_at_tick_sha256") != env.state_hash():
                errors.append(f"policy_decision {p_req_id} tick/state hash mismatch")
            obs = env.dynamic_state()
            pending_ids = {oid for oid, os_ in env.orders.items() if os_.status == "PENDING"}
            errors.extend(_check_no_pending_leak(obs, pending_ids))
            if rec.get("observation_sha256") != semantic_sha256(obs):
                errors.append(f"policy_decision {p_req_id} observation_sha256 mismatch")
            if ref_policy is not None and isinstance(p_batch, list):
                exp_calls = ref_policy.choose(static_ctx, obs)
                exp_batch = [
                    {"name": c.name, "arguments": dict(c.arguments), "provider_call_id": c.provider_call_id}
                    for c in exp_calls
                ]
                if p_batch != exp_batch:
                    errors.append(
                        f"policy_decision {p_req_id} batch mismatch with deterministic policy {model_meta.get('policy_name')!r}"
                    )
            pending_turn_decision = rec
            pending_turn_changes = []
            continue

        if rtype == "turn_result":
            if pending_intent_id is not None:
                errors.append(f"turn_result arrived while request_intent {pending_intent_id} had no model_response")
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
            if rec.get("cancel_cause") != out.cancel_cause:
                errors.append(f"Turn {out.turn} cancel_cause mismatch")
            if rec.get("terminated") != out.terminated or rec.get("terminal_reason") != out.terminal_reason:
                errors.append(f"Turn {out.turn} termination status mismatch")
            rec_actions = rec.get("actions") or []
            if len(rec_actions) != len(out.actions):
                errors.append(f"Turn {out.turn} action count mismatch")
            else:
                for ra, oa in zip(rec_actions, out.actions):
                    if (
                        ra.get("call_index"),
                        ra.get("call_id"),
                        ra.get("provider_call_id"),
                        ra.get("name"),
                        ra.get("arguments"),
                        ra.get("status"),
                        ra.get("reason_code"),
                        ra.get("note"),
                        ra.get("arrival_tick"),
                        ra.get("start_tick"),
                        ra.get("end_tick"),
                    ) != (
                        oa.call_index,
                        oa.call_id,
                        oa.provider_call_id,
                        oa.name,
                        oa.arguments,
                        oa.status,
                        oa.reason_code,
                        oa.note,
                        oa.start_tick,
                        oa.start_tick,
                        oa.end_tick,
                    ):
                        errors.append(f"Turn {out.turn} call {oa.call_index} outcome mismatch")
            pending_turn_decision = None
            pending_turn_changes = []
            continue

        if rtype == "final":
            if pending_intent_id is not None:
                errors.append(f"Dangling in-flight request_intent {pending_intent_id} before final")
            if pending_turn_decision is not None:
                errors.append("Dangling unexecuted decision record before final")
            final_rec = rec
            continue

        errors.append(f"Unknown record type {rtype!r}")

    if pending_intent_id is not None:
        errors.append(f"Dangling in-flight request_intent {pending_intent_id} at EOF")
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
            # Non-terminated engine may ONLY end with terminal="runner_error" or "context_overflow" on an LLM run
            if adapter_type != "llm" or rec_term not in ("runner_error", "context_overflow"):
                errors.append(f"Episode ended before engine termination with invalid terminal={rec_term!r}")
            elif rec_term == "context_overflow" and not any_context_overflow:
                errors.append("Episode ended with terminal='context_overflow' without a verified context_overflow response")
            elif rec_term == "runner_error" and not any_failed_response and not any_uncertain_billing and len(unresolved_intents) == 0:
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
                if (
                    ut.get("output_tokens") is not None
                    or ut.get("input_tokens") is not None
                    or ut.get("reasoning_tokens") is not None
                    or ut.get("cache_read_tokens") is not None
                ):
                    errors.append("final usage_total must be null when usage_complete is False")

            ct = final_rec.get("cost_total") or {}
            if expected_cost_complete:
                exp_rep_round = round(total_reported_usd, 8)
                rec_rep_tot = ct.get("reported_usd")
                if rec_rep_tot is None or isinstance(rec_rep_tot, bool) or float(rec_rep_tot) != exp_rep_round:
                    errors.append(f"final reported_usd={rec_rep_tot} != expected {exp_rep_round}")
            else:
                if ct.get("reported_usd") is not None:
                    errors.append("final reported_usd must be null when cost_complete is False")
            if expected_usage_complete:
                exp_list_round = round(total_list_usd, 8)
                rec_list_tot = ct.get("list_usd")
                if rec_list_tot is None or isinstance(rec_list_tot, bool) or float(rec_list_tot) != exp_list_round:
                    errors.append(f"final list_usd={rec_list_tot} != expected {exp_list_round}")
            else:
                if ct.get("list_usd") is not None:
                    errors.append("final list_usd must be null when usage_complete is False")
            if not _float_close(final_rec.get("unresolved_reservations_usd"), expected_unresolved_usd, tol=1e-4):
                errors.append(
                    f"final unresolved_reservations_usd={final_rec.get('unresolved_reservations_usd')} != expected {round(expected_unresolved_usd, 6)}"
                )
        else:
            # Policy episodes must never claim API usage or cost completeness (C1 fix)
            if final_rec.get("usage_complete") is not False or final_rec.get("cost_complete") is not False:
                errors.append("policy episode final record must have usage_complete=False and cost_complete=False")
            ct = final_rec.get("cost_total") or {}
            if ct.get("reported_usd") is not None or ct.get("list_usd") is not None:
                errors.append("policy episode final cost_total must be null")
            if not _float_close(final_rec.get("unresolved_reservations_usd"), 0.0, tol=1e-6):
                errors.append("policy episode final unresolved_reservations_usd must be 0.0")

    # 7. Manifest eligibility, primary gating, filename binding & setup anti-spoofing check (C1, C3, H1 & H3 fixes)
    ep_id = meta.get("episode_id")
    if expected_episode_id is not None and ep_id != expected_episode_id:
        errors.append(f"meta.episode_id={ep_id!r} != expected_episode_id={expected_episode_id!r}")
    precommitted_primary = False
    if manifest is not None:
        if ep_id != episode_path.stem:
            errors.append(f"meta.episode_id={ep_id!r} != episode filename stem {episode_path.stem!r}")
        planned = {e["episode_id"]: e for e in manifest.get("planned_episodes", [])}
        if ep_id in planned:
            p = planned[ep_id]
            precommitted_primary = p.get("primary") is True
            if manifest.get("limit_policy") == "per_instance":
                label = (validation_sidecar or {}).get("level")
                expected_label = "L4" if label == "L8" else label
                if p.get("matched_level") != expected_label or p.get("N") != len(instance.orders):
                    errors.append("Incorrect matched level or order count in manifest")
                cert = validation_sidecar or {}
                if (
                    expected_label not in matched.SETTINGS
                    or p.get("design") != matched.CERT
                    or p.get("burn_window") != matched.SETTINGS[expected_label][1]
                    or p.get("deadline_pad") != cert.get("requested", {}).get("deadline_pad")
                    or p.get("parent_sha256") != cert.get("parent_validation", cert).get("instance_full_sha256")
                    or p.get("seed") != instance.seed
                    or manifest.get("protocol") != instance.protocol
                    or manifest.get("config_version") != instance.config_version
                ):
                    errors.append("Incorrect matched family metadata")
            ep_setup = meta.get("model_setup_id")
            if (
                p.get("instance_full_sha256") != instance.full_sha256
                or p.get("model_setup_id") != ep_setup
                or meta.get("campaign_id") != manifest.get("campaign_id")
                or meta.get("attempt") != p.get("attempt")
            ):
                errors.append("Episode does not match immutable manifest entry")
            if p.get("validation_sha256") is not None and validation_sidecar is not None:
                if semantic_sha256(validation_sidecar) != p["validation_sha256"]:
                    errors.append("Validation sidecar digest mismatch with manifest validation_sha256")
            manifest_setups = manifest.get("model_setups") or {}
            if ep_setup not in manifest_setups:
                errors.append(f"model_setup_id {ep_setup!r} missing from manifest.model_setups")
            else:
                exp_meta = manifest_setups[ep_setup]
                if meta.get("model_meta") != exp_meta:
                    errors.append(f"meta.model_meta mismatch with manifest.model_setups[{ep_setup!r}]")
                if meta.get("adapter_type") != exp_meta.get("adapter_type"):
                    errors.append(f"meta.adapter_type={meta.get('adapter_type')!r} != manifest {exp_meta.get('adapter_type')!r}")
            # Codex H3 fix: check source_hash and pricing_ref provenance against manifest
            if manifest.get("source_hash") is not None and meta.get("source_hash") != manifest.get("source_hash"):
                errors.append(f"meta.source_hash={meta.get('source_hash')!r} != manifest {manifest.get('source_hash')!r}")
            if manifest.get("pricing_sha256") is not None and meta.get("pricing_ref") != manifest.get("pricing_sha256"):
                errors.append(f"meta.pricing_ref={meta.get('pricing_ref')!r} != manifest {manifest.get('pricing_sha256')!r}")

    checks["instance_certified"] = bool(
        instances_root is not None
        and validation_sidecar is not None
        and not cert_errors
    )
    verified = complete and (len(errors) == 0)
    terminal = final_rec.get("terminal") if final_rec else None
    scorable = bool(
        verified
        and precommitted_primary
        and checks["instance_certified"]
        and checks.get("witness_replay") is True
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
    # Codex H3 fix: verify pricing.json against manifest.pricing_sha256
    pricing_error: str | None = None
    expected_pricing_sha = manifest.get("pricing_sha256")
    if expected_pricing_sha is not None:
        pricing_path = campaign_dir / "pricing.json"
        if not pricing_path.exists():
            pricing_error = f"Missing pricing.json expected by manifest pricing_sha256={expected_pricing_sha!r}"
        else:
            try:
                p_obj = json.loads(pricing_path.read_text(encoding="utf-8"))
                if semantic_sha256(p_obj) != expected_pricing_sha:
                    pricing_error = "pricing.json digest mismatch with manifest pricing_sha256"
            except (OSError, json.JSONDecodeError) as exc:
                pricing_error = f"Unreadable pricing.json: {exc}"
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
    witness_cache: dict[tuple[str, str], tuple[bool, str | None]] = {}

    for entry in manifest.get("planned_episodes", []):
        ep_id = entry["episode_id"]
        ep_path = ep_dir / f"{ep_id}.jsonl"
        if not ep_path.exists():
            counts["missing"] += 1
            continue
        counts["attempted"] += 1
        rep = verify_episode(
            ep_path,
            instances_root=instances_root,
            manifest=manifest,
            witness_cache=witness_cache,
            expected_episode_id=ep_id,
        )
        if pricing_error is not None:
            rep["errors"].append(pricing_error)
            rep["verified"] = False
            rep["scorable"] = False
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
            _atomic_write_json_report(ver_dir / f"{ep_id}.json", rep)

    return {
        "campaign_id": manifest.get("campaign_id"),
        "pricing_verified": pricing_error is None,
        "pricing_error": pricing_error,
        "counts": counts,
        "reports": reports,
    }
