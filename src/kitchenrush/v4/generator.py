"""K/P/R instance generator, matched-P/matched-R builders, immutable instance store, and validation sidecars."""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from .calibrate import (
    CalibrationResult,
    allocate_capacities,
    calibrate_candidate,
    compute_abundant_peaks,
    compute_two_wave_peaks,
)
from .exact_solver import (
    ORTOOLS_VERSION,
    chunk_witness_batches,
    peak_interval_concurrency,
    replay_verify_witness,
    schedule_to_actions,
    solve_compact_wave_cpsat,
    solve_sliding_wave_cpsat,
)
from .heuristics import OnlineMPCPolicy, SequentialPolicy, run_online_pipelined_witness
from .recipes import UnsupportedK, generate_ingredient_rules, generate_recipe_menu, recipe_diagnostics, recipe_targets
from .schema import (
    APPLIANCES,
    ARRIVAL_MAX_TICKS,
    ARRIVAL_MIN_TICKS,
    CONFIG_VERSION,
    LEVEL_PRESETS,
    LOG_SCHEMA,
    MAX_ACTIONS,
    MAX_WAIT_SECONDS,
    N_INITIAL_VISIBLE,
    N_ORDERS_DEFAULT,
    NKPR_COOK_MAX_TICKS,
    NKPR_COOK_MIN_TICKS,
    NKPR_MAX_WAVE_SIZE,
    NKPR_PEAK_CAP,
    PROTOCOL,
    R_TOLERANCE,
    KitchenInstance,
    Order,
    ToolCall,
    arrival_lead_for_p,
    burn_window_for_p,
    canonical_json,
    deadline_pad_for_p,
    frozen_physics_dict,
    max_actions_for_n,
    nkpr_for_level,
    nkpr_wave_sizes,
    parse_level_number,
    wave_cadence_for_p,
    window_cap_for_pr,
)


class UnsupportedConfiguration(RuntimeError):
    """Raised when no candidate satisfies all K/P/R certification gates within max_candidates."""

    def __init__(self, message: str, rejections: list[dict[str, Any]]):
        super().__init__(message)
        self.rejections = rejections


def _validate_kpr(K: int, P: float, R: float, n_orders: int, config_version: str = CONFIG_VERSION) -> None:
    if config_version != CONFIG_VERSION:
        raise ValueError(f"Unsupported config_version {config_version!r}; expected {CONFIG_VERSION!r}")
    recipe_targets(K)  # raises UnsupportedK if invalid
    if not (0.0 <= P <= 1.0):
        raise ValueError(f"P must be in [0, 1], got {P}")
    if not (0.0 <= R <= 1.0):
        raise ValueError(f"R must be in [0, 1], got {R}")
    if K == 1 and not (abs(R - 0.0) <= 1e-9 or abs(R - 1.0) <= 1e-9):
        raise ValueError(f"For K=1, R must be 0.0 or 1.0 (spec §4.1), got {R}")
    if type(n_orders) is not int or n_orders != N_ORDERS_DEFAULT:
        raise ValueError(f"Certified v4 instances require n_orders={N_ORDERS_DEFAULT}, got {n_orders!r}")


def _deterministic_rng(seed: int, candidate_id: int, config_version: str, salt: str = "") -> random.Random:
    h = hashlib.sha256(f"{config_version}:{seed}:{candidate_id}:{salt}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def _sample_orders(
    menu_ids: list[str],
    n_orders: int,
    arrival_profile: str,
    rng: random.Random,
) -> tuple[Order, ...]:
    if arrival_profile != "v4_fixed_online":
        raise ValueError(f"Unsupported arrival_profile {arrival_profile!r}")
    n_init = min(N_INITIAL_VISIBLE, n_orders - 1)
    hidden_arrs = sorted(rng.randint(ARRIVAL_MIN_TICKS, ARRIVAL_MAX_TICKS) for _ in range(n_orders - n_init))
    arrivals = [0] * n_init + hidden_arrs
    return tuple(
        Order(order_id=f"O{i + 1}", recipe_id=rng.choice(menu_ids), arrival_tick=arrivals[i], deadline_tick=100_000)
        for i in range(n_orders)
    )


def _build_validation_sidecar(
    *,
    instance: KitchenInstance,
    cal: CalibrationResult,
    arrival_profile: str,
    n_orders: int,
    candidate_id: int,
    rejections: list[dict[str, Any]],
) -> dict[str, Any]:
    rejection_counts: dict[str, int] = {}
    for rej in rejections:
        stage = rej["stage"]
        rejection_counts[stage] = rejection_counts.get(stage, 0) + 1

    batches = chunk_witness_batches(cal.witness_actions)
    return {
        "log_version": LOG_SCHEMA,
        "protocol": PROTOCOL,
        "config_version": CONFIG_VERSION,
        "instance_id": instance.instance_id,
        "instance_full_sha256": instance.full_sha256,
        "certification": "KPR_CERTIFIED",
        "requested": {
            "K": instance.K,
            "P": instance.P,
            "R": instance.R,
            "seed": instance.seed,
            "n_orders": n_orders,
            "arrival_profile": arrival_profile,
            "allow_speculative_preparation": instance.allow_speculative_preparation,
        },
        "accepted_candidate_id": candidate_id,
        "total_candidates_attempted": len(rejections) + 1,
        "rejection_counts": rejection_counts,
        "rejections_sample": rejections[:25],
        "solver_environment": {"ortools_version": ORTOOLS_VERSION},
        "recipe_diagnostics": {rid: recipe_diagnostics(rec) for rid, rec in sorted(instance.menu.items())},
        "arrival_ticks": [o.arrival_tick for o in instance.orders],
        "diagnostics": cal.diagnostics,
        "solver_runs": [r.to_dict() for r in cal.solver_runs],
        "witness_batches": [[{"name": c.name, "arguments": dict(c.arguments)} for c in b] for b in batches],
        "witness_actions": [{"name": c.name, "arguments": dict(c.arguments)} for c in cal.witness_actions],
        "witness_replay": cal.diagnostics["witness_replay"],
    }


def generate_kitchen(
    K: int,
    P: float,
    R: float,
    seed: int,
    *,
    n_orders: int = N_ORDERS_DEFAULT,
    arrival_profile: str = "v4_fixed_online",
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 80,
    time_limit_s: float = 15.0,
    allow_speculative_preparation: bool = False,
) -> tuple[KitchenInstance, dict[str, Any]]:
    """Generate one certified K/P/R KitchenInstance plus its private validation sidecar."""
    _validate_kpr(K, P, R, n_orders, config_version)
    rejections: list[dict[str, Any]] = []

    for cand_id in range(max_candidates):
        rng = _deterministic_rng(seed, cand_id, config_version)
        rules = generate_ingredient_rules(rng)
        try:
            menu = generate_recipe_menu(K, rules, rng)
        except (ValueError, UnsupportedK) as exc:
            rejections.append({"candidate_id": cand_id, "stage": "MENU_GEN", "reason": str(exc)})
            continue

        draft_orders = _sample_orders(sorted(menu.keys()), n_orders, arrival_profile, rng)
        if not any(o.arrival_tick > 0 for o in draft_orders):
            rejections.append({"candidate_id": cand_id, "stage": "NO_HIDDEN_ORDER", "reason": "all orders arrived at t=0"})
            continue

        rng_alloc = _deterministic_rng(seed, cand_id, config_version, salt=f"alloc:{R:.4f}")
        cal = calibrate_candidate(
            K=K,
            P=P,
            R=R,
            seed=seed,
            rules=rules,
            menu=menu,
            draft_orders=draft_orders,
            rng_alloc=rng_alloc,
            time_limit_s=time_limit_s,
            allow_speculative_preparation=allow_speculative_preparation,
        )
        if not cal.accepted or cal.instance is None:
            rejections.append({
                "candidate_id": cand_id,
                "stage": cal.rejection_stage or "UNKNOWN",
                "reason": cal.rejection_reason or "rejected",
            })
            continue

        validation = _build_validation_sidecar(
            instance=cal.instance,
            cal=cal,
            arrival_profile=arrival_profile,
            n_orders=n_orders,
            candidate_id=cand_id,
            rejections=rejections,
        )
        return cal.instance, validation

    counts: dict[str, int] = {}
    for r in rejections:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    raise UnsupportedConfiguration(
        f"Failed to certify (K={K}, P={P}, R={R}, seed={seed}) after {max_candidates} candidates: {counts}",
        rejections,
    )


def derive_matched_p_variants(
    base_instance: KitchenInstance,
    base_validation: dict[str, Any],
    P_values: tuple[float, ...],
) -> list[tuple[KitchenInstance, dict[str, Any]]]:
    """Produce matched-P instances holding recipes, arrivals, and slots identical while varying only h(P)."""
    diag = base_validation["diagnostics"]
    b_ticks = diag["b_i"]
    h_serial = int(diag["h_serial"])
    h_floor = int(diag["h_floor"])
    witness_actions = tuple(ToolCall(a["name"], dict(a["arguments"])) for a in base_validation["witness_actions"])

    results: list[tuple[KitchenInstance, dict[str, Any]]] = []
    for P in P_values:
        if not (0.0 <= P <= 1.0):
            raise ValueError(f"P must be in [0, 1], got {P}")
        h_P = int(math.ceil(round((1.0 - P) * h_serial + P * h_floor, 9)))
        if P > 0.0 and h_P >= h_serial:
            raise UnsupportedConfiguration(
                f"Matched P={P} fails serial discrimination (h_P={h_P} >= h_serial={h_serial})", []
            )
        new_orders = tuple(
            Order(o.order_id, o.recipe_id, o.arrival_tick, int(b_ticks[o.order_id]) + h_P)
            for o in base_instance.orders
        )
        inst = replace(base_instance, P=P, orders=new_orders, horizon_tick=max(o.deadline_tick for o in new_orders))
        rep = replay_verify_witness(inst, witness_actions)
        if not rep["ok"]:
            raise UnsupportedConfiguration(f"Matched P={P} witness replay failed: {rep['reason']}", [])
        val = json.loads(json.dumps(base_validation))
        val["instance_id"] = inst.instance_id
        val["instance_full_sha256"] = inst.full_sha256
        val["requested"]["P"] = P
        val["diagnostics"]["h_P"] = h_P
        val["diagnostics"]["deadlines"] = {o.order_id: o.deadline_tick for o in new_orders}
        val["diagnostics"]["horizon_tick"] = inst.horizon_tick
        val["diagnostics"]["witness_replay"] = rep
        val["witness_replay"] = rep
        results.append((inst, val))
    return results


def generate_matched_r_family(
    K: int,
    P: float,
    R_values: tuple[float, ...],
    seed: int,
    *,
    n_orders: int = N_ORDERS_DEFAULT,
    arrival_profile: str = "v4_fixed_online",
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 80,
    time_limit_s: float = 15.0,
    allow_speculative_preparation: bool = False,
) -> list[tuple[KitchenInstance, dict[str, Any]]]:
    """Generate matched-R instances holding recipes & arrivals fixed while independently certifying every R."""
    if not R_values:
        raise ValueError("R_values must be non-empty")
    for R in R_values:
        _validate_kpr(K, P, R, n_orders, config_version)
    rejections: list[dict[str, Any]] = []

    for cand_id in range(max_candidates):
        rng = _deterministic_rng(seed, cand_id, config_version)
        rules = generate_ingredient_rules(rng)
        try:
            menu = generate_recipe_menu(K, rules, rng)
        except (ValueError, UnsupportedK) as exc:
            rejections.append({"candidate_id": cand_id, "stage": "MENU_GEN", "reason": str(exc)})
            continue
        draft_orders = _sample_orders(sorted(menu.keys()), n_orders, arrival_profile, rng)

        family: list[tuple[KitchenInstance, dict[str, Any]]] = []
        failed = False
        for R in R_values:
            rng_alloc = _deterministic_rng(seed, cand_id, config_version, salt=f"alloc:{R:.4f}")
            cal = calibrate_candidate(
                K=K, P=P, R=R, seed=seed, rules=rules, menu=menu,
                draft_orders=draft_orders, rng_alloc=rng_alloc, time_limit_s=time_limit_s,
                allow_speculative_preparation=allow_speculative_preparation,
            )
            if not cal.accepted or cal.instance is None:
                rejections.append({
                    "candidate_id": cand_id,
                    "stage": f"R={R}:{cal.rejection_stage}",
                    "reason": cal.rejection_reason or "rejected",
                })
                failed = True
                break
            val = _build_validation_sidecar(
                instance=cal.instance, cal=cal, arrival_profile=arrival_profile,
                n_orders=n_orders, candidate_id=cand_id, rejections=rejections,
            )
            family.append((cal.instance, val))
        if not failed:
            return family

    raise UnsupportedConfiguration(
        f"Failed to certify matched-R family (K={K}, P={P}, R={R_values}, seed={seed}) after {max_candidates} candidates",
        rejections,
    )


def _run_serial_serve_ticks(draft_inst: KitchenInstance, act_cap: int) -> dict[str, int]:
    """Compute exact serial serve ticks (1 order at a time) for P=0 serial-solvability guarantee."""
    from .env import KitchenEnv

    env = KitchenEnv(draft_inst, early_stop=False, max_actions=act_cap, max_turns=act_cap)
    pol = SequentialPolicy()
    pol.reset()
    sctx = env.static_context()
    serve_ticks: dict[str, int] = {}
    while not env.terminated:
        out = env.step_batch(pol.choose(sctx, env.dynamic_state()))
        for a in out.actions:
            if a.name == "serve" and a.status == "done":
                serve_ticks[a.arguments["order_id"]] = a.end_tick
    return serve_ticks


def _run_causal_online_witness(
    draft_inst: KitchenInstance,
    wave_sizes: tuple[int, ...],
    dt_target: float,
    act_cap: int,
    *,
    P_f: float,
    solver_seed: int = 42,
) -> dict[str, Any]:
    """Run non-clairvoyant OnlineMPCPolicy with online wave pacing to produce a 100% causal witness."""
    from .env import KitchenEnv

    waves: list[list[Order]] = []
    cursor = 0
    for wsz in wave_sizes:
        waves.append(list(draft_inst.orders[cursor : cursor + wsz]))
        cursor += wsz

    all_t0 = P_f <= 1e-9 or len(waves) <= 1
    if all_t0:
        wave_arrivals = [0 for _ in waves]
        next_unscheduled = len(waves)
        init_orders = tuple(Order(o.order_id, o.recipe_id, 0, 100_000) for o in draft_inst.orders)
    else:
        t1 = max(20, int(round(dt_target * min(1.35, 1.00 + 0.35 * (len(waves[0]) - 2)))))
        wave_arrivals = [0, t1]
        next_unscheduled = 2
        init_list: list[Order] = []
        for wi, w in enumerate(waves):
            arr = 0 if wi == 0 else (t1 if wi == 1 else 90_000)
            for o in w:
                init_list.append(Order(o.order_id, o.recipe_id, arr, 100_000))
        init_orders = tuple(init_list)

    env = KitchenEnv(
        replace(draft_inst, orders=init_orders, horizon_tick=100_000),
        early_stop=False,
        max_actions=act_cap,
        max_turns=act_cap,
    )
    pol = OnlineMPCPolicy(time_limit_s=1.0, solver_seed=solver_seed)
    pol.reset()
    sctx = env.static_context()

    witness_actions_raw: list[tuple[int, int, ToolCall]] = []
    serve_ticks: dict[str, int] = {}
    dt_step = max(18, int(round(dt_target)))
    release_cap = min(NKPR_PEAK_CAP, 5)

    while not env.terminated:
        if next_unscheduled < len(waves) and env.tick >= wave_arrivals[-1]:
            active_cnt = sum(1 for os_ in env.orders.values() if os_.status == "ACTIVE")
            if active_cnt + len(waves[next_unscheduled]) <= release_cap:
                t_rel = max(env.tick + 1, wave_arrivals[-1] + dt_step)
                wave_arrivals.append(t_rel)
                for wo in waves[next_unscheduled]:
                    env.orders[wo.order_id].order = replace(env.orders[wo.order_id].order, arrival_tick=t_rel)
                next_unscheduled += 1

        batch = pol.choose(sctx, env.dynamic_state())
        out = env.step_batch(batch)
        for a in out.actions:
            if a.status == "done":
                witness_actions_raw.append((int(a.start_tick), int(a.end_tick), ToolCall(a.name, dict(a.arguments))))
                if a.name == "serve":
                    serve_ticks[a.arguments["order_id"]] = a.end_tick
            elif a.status == "invalid":
                return {"ok": False, "reason": f"invalid_action:{a.name}:{a.reason_code}"}

    if next_unscheduled < len(waves):
        return {"ok": False, "reason": f"unscheduled_waves:{next_unscheduled}/{len(waves)}"}
    if len(serve_ticks) != len(draft_inst.orders):
        return {"ok": False, "reason": f"served={len(serve_ticks)}/{len(draft_inst.orders)}"}
    if env.burn_count > 0 or env.invalid_count > 0:
        return {"ok": False, "reason": f"burns={env.burn_count},invalids={env.invalid_count}"}

    # Coalesce consecutive wait() calls in the stored witness trace (splitting at wave arrivals)
    # so one-call-per-turn replay_verify_witness never triggers STALL_TURNS on 1s wait runs.
    arrival_set = {t for t in wave_arrivals if t > 0}
    witness_actions: list[ToolCall] = []
    pending_wait = 0
    for s_t, e_t, call in witness_actions_raw:
        if call.name == "wait":
            secs = int(call.arguments["seconds"])
            if pending_wait > 0 and (s_t in arrival_set or pending_wait + secs > MAX_WAIT_SECONDS):
                witness_actions.append(ToolCall("wait", {"seconds": pending_wait}))
                pending_wait = 0
            pending_wait += secs
            if e_t in arrival_set:
                witness_actions.append(ToolCall("wait", {"seconds": pending_wait}))
                pending_wait = 0
        else:
            if pending_wait > 0:
                witness_actions.append(ToolCall("wait", {"seconds": pending_wait}))
                pending_wait = 0
            witness_actions.append(call)
    if pending_wait > 0:
        witness_actions.append(ToolCall("wait", {"seconds": pending_wait}))

    paced_orders: list[Order] = []
    for wi, w in enumerate(waves):
        arr = wave_arrivals[wi]
        for o in w:
            paced_orders.append(Order(o.order_id, o.recipe_id, arr, 100_000))
    return {
        "ok": True,
        "wave_arrivals": wave_arrivals,
        "paced_orders": paced_orders,
        "serve_ticks": serve_ticks,
        "witness_actions": witness_actions,
    }


def generate_nkpr_kitchen(
    N: int,
    K: int,
    P: float,
    R: float,
    seed: int,
    *,
    level: str | None = None,
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 120,
    allow_speculative_preparation: bool = False,
) -> tuple[KitchenInstance, dict[str, Any]]:
    """Generate one certified kitchen determined purely by (N, K, P, R, seed) with no upper bound on N or L.

    - N: workload (total orders, integer >= 2 — works for L1..L5, L10, L20, ...).
    - K: recipe complexity (1..4).
    - P: time pressure in [0, 1], driving burn_window(P), deadline_pad(P), and arrival_lead(P) in closed form.
    - R: appliance scarcity in [0, 1], removing fraction R of spare appliance slots from 2-wave concurrent peaks.
    - Deterministic balanced-wave CP-SAT scheduling guarantees monotonically increasing concurrency
      (min_wip: L1=1 -> L2=2 -> L3=3 -> L4=4 -> L5=5 -> ...) and tight non-bloated per-order windows.
    """
    if config_version != CONFIG_VERSION:
        raise ValueError(f"Unsupported config_version {config_version!r}; expected {CONFIG_VERSION!r}")
    if type(N) is not int or N < 2:
        raise ValueError(f"N must be an integer >= 2, got {N!r}")
    recipe_targets(K)
    P_f = float(P)
    R_f = float(R)
    if not (0.0 <= P_f <= 1.0):
        raise ValueError(f"P must be in [0, 1], got {P!r}")
    if not (0.0 <= R_f <= 1.0):
        raise ValueError(f"R must be in [0, 1], got {R!r}")

    burn_window = burn_window_for_p(P_f)
    pad_s = deadline_pad_for_p(P_f)
    win_cap = window_cap_for_pr(P_f, R_f)
    lead_s = arrival_lead_for_p(P_f)
    dt_target = wave_cadence_for_p(P_f)
    cook_min, cook_max = NKPR_COOK_MIN_TICKS, NKPR_COOK_MAX_TICKS
    act_cap = max_actions_for_n(N)
    wave_sizes = nkpr_wave_sizes(N)

    rejections: list[dict[str, Any]] = []
    min_c = 1 if K == 1 else 3
    r_tol = R_TOLERANCE + 0.06

    for cand_id in range(max_candidates):
        rng = _deterministic_rng(seed, cand_id, config_version, salt=f"nkpr:{K}")
        rules = generate_ingredient_rules(
            rng,
            cook_min=cook_min,
            cook_max=cook_max,
            burn_window=burn_window,
        )
        try:
            menu = generate_recipe_menu(K, rules, rng)
        except (ValueError, UnsupportedK) as exc:
            rejections.append({"candidate_id": cand_id, "stage": "MENU_GEN", "reason": str(exc)})
            continue

        mids = sorted(menu.keys())
        draft_orders = tuple(
            Order(order_id=f"O{i + 1}", recipe_id=rng.choice(mids), arrival_tick=0, deadline_tick=100_000)
            for i in range(N)
        )

        peaks = compute_two_wave_peaks(draft_orders, menu, rules)
        rng_alloc = _deterministic_rng(seed, cand_id, config_version, salt=f"nkpr:alloc:{K}")
        caps, C, r_actual = allocate_capacities(peaks, R_f, rng_alloc)
        if C < min_c:
            rejections.append({"candidate_id": cand_id, "stage": "R_GATE", "reason": f"C={C} < min_c={min_c}"})
            continue
        if abs(r_actual - R_f) > r_tol + 1e-9:
            rejections.append({
                "candidate_id": cand_id,
                "stage": "R_GATE",
                "reason": f"|R_actual({r_actual:.3f}) - R({R_f:.3f})| > {r_tol:.2f}",
            })
            continue

        draft_inst = KitchenInstance(
            protocol=PROTOCOL,
            config_version=config_version,
            seed=seed,
            K=K,
            P=P_f,
            R=R_f,
            allow_speculative_preparation=allow_speculative_preparation,
            ingredient_rules=rules,
            menu=menu,
            orders=draft_orders,
            capacities=caps,
            horizon_tick=100_000,
            physics=frozen_physics_dict(
                allow_speculative_preparation=allow_speculative_preparation,
                cook_min_ticks=cook_min,
                cook_max_ticks=cook_max,
                burn_window_ticks=burn_window,
            ),
        )

        # Solve a 100% causal (non-clairvoyant) schedule via rolling-horizon OnlineMPCPolicy
        # so every generated kitchen is guaranteed partial-info solvable by construction.
        causal_res = _run_causal_online_witness(
            draft_inst,
            wave_sizes,
            dt_target,
            act_cap,
            P_f=P_f,
            solver_seed=42,
        )
        if not causal_res.get("ok"):
            rejections.append({
                "candidate_id": cand_id,
                "stage": "CAUSAL_ONLINE_MPC",
                "reason": str(causal_res.get("reason")),
            })
            continue

        wave_arrivals = list(causal_res["wave_arrivals"])
        paced_orders_list = list(causal_res["paced_orders"])
        serve_ticks = dict(causal_res["serve_ticks"])
        first_touch = {o.order_id: int(o.arrival_tick) for o in paced_orders_list}
        witness_actions = list(causal_res["witness_actions"])
        wave_statuses = ["CAUSAL_ONLINE_MPC"]

        serial_serve_ticks: dict[str, int] | None = None
        if P_f <= 1e-9:
            serial_serve_ticks = _run_serial_serve_ticks(draft_inst, act_cap)
            if len(serial_serve_ticks) != N:
                rejections.append({
                    "candidate_id": cand_id,
                    "stage": "SERIAL_WARMUP",
                    "reason": f"serial_served={len(serial_serve_ticks)}/{N}",
                })
                continue
            final_orders = tuple(
                Order(
                    order_id=o.order_id,
                    recipe_id=o.recipe_id,
                    arrival_tick=0,
                    deadline_tick=max(serial_serve_ticks[o.order_id] + 15, serve_ticks[o.order_id] + pad_s),
                )
                for o in paced_orders_list
            )
        else:
            final_orders = tuple(
                Order(
                    order_id=o.order_id,
                    recipe_id=o.recipe_id,
                    arrival_tick=o.arrival_tick,
                    deadline_tick=int(serve_ticks[o.order_id]) + pad_s,
                )
                for o in paced_orders_list
            )
            max_ord_win = max(o.deadline_tick - o.arrival_tick for o in final_orders)
            if max_ord_win > win_cap:
                rejections.append({
                    "candidate_id": cand_id,
                    "stage": "WINDOW_CAP",
                    "reason": f"max_window={max_ord_win} > window_cap={win_cap}",
                })
                continue
        horizon_tick = max(o.deadline_tick for o in final_orders)
        inst = replace(draft_inst, orders=final_orders, horizon_tick=horizon_tick)

        rep = replay_verify_witness(inst, witness_actions)
        if not rep["ok"]:
            rejections.append({"candidate_id": cand_id, "stage": "WITNESS_REPLAY", "reason": str(rep.get("reason"))})
            continue

        # Certify that live non-clairvoyant OnlineMPCPolicy clears 100% on the final tight-deadline instance
        # (prevents fragile tie-break / oven-slot traps between loose-deadline generation and tight-deadline play).
        if P_f > 1e-9:
            from .env import KitchenEnv

            env_chk = KitchenEnv(inst, early_stop=False, max_actions=act_cap, max_turns=act_cap)
            pol_chk = OnlineMPCPolicy(time_limit_s=1.0, solver_seed=42)
            pol_chk.reset()
            sctx_chk = env_chk.static_context()
            while not env_chk.terminated:
                env_chk.step_batch(pol_chk.choose(sctx_chk, env_chk.dynamic_state()))
            if not (env_chk.full_clear and env_chk.burn_count == 0 and env_chk.invalid_count == 0):
                rejections.append({
                    "candidate_id": cand_id,
                    "stage": "ONLINE_MPC_GATE",
                    "reason": f"served={env_chk.served_count}/{N},burns={env_chk.burn_count},inv={env_chk.invalid_count}",
                })
                continue

        cooked_cnt = sum(sum(1 for it in menu[o.recipe_id].ingredients if it.cook is not None) for o in final_orders)
        total_slots = sum(caps.values())
        total_cook_time = sum(
            rules[it.ingredient].cook_time for o in final_orders for it in menu[o.recipe_id].ingredients if it.cook is not None
        )
        min_margin = min(o.deadline_tick - int(serve_ticks[o.order_id]) for o in final_orders)
        n_init = sum(1 for o in final_orders if o.arrival_tick == 0)
        peak_active = peak_interval_concurrency([(o.arrival_tick, o.deadline_tick) for o in final_orders])
        peak_inflight = peak_interval_concurrency([(first_touch[o.order_id], serve_ticks[o.order_id]) for o in final_orders])
        order_windows = [o.deadline_tick - o.arrival_tick for o in final_orders]
        avg_window = round(sum(order_windows) / len(order_windows), 2) if order_windows else 0.0
        max_window = max(order_windows) if order_windows else 0
        batches = chunk_witness_batches(witness_actions)

        rejection_counts: dict[str, int] = {}
        for rej in rejections:
            rejection_counts[rej["stage"]] = rejection_counts.get(rej["stage"], 0) + 1

        validation: dict[str, Any] = {
            "log_version": LOG_SCHEMA,
            "protocol": PROTOCOL,
            "config_version": CONFIG_VERSION,
            "instance_id": inst.instance_id,
            "instance_full_sha256": inst.full_sha256,
            "certification": "NKPR_CERTIFIED",
            "level": level,
            "requested": {
                "level": level,
                "N": N,
                "K": K,
                "P": P_f,
                "R": R_f,
                "seed": seed,
                "n_orders": N,
                "n_initial_visible": n_init,
                "burn_window": burn_window,
                "cook_time_range": [cook_min, cook_max],
                "deadline_pad": pad_s,
                "window_cap": win_cap,
                "arrival_lead": lead_s,
                "max_wave_size": NKPR_MAX_WAVE_SIZE,
                "wave_sizes": list(wave_sizes),
                "wave_arrival_ticks": list(wave_arrivals),
                "wave_cadence_s": round(dt_target, 2),
                "max_actions": act_cap,
                "arrival_profile": "v4_nkpr_causal_online_mpc",
                "allow_speculative_preparation": allow_speculative_preparation,
            },
            "accepted_candidate_id": cand_id,
            "total_candidates_attempted": len(rejections) + 1,
            "rejection_counts": rejection_counts,
            "rejections_sample": rejections[:25],
            "solver_environment": {
                "witness": "causal_online_mpc",
                "wave_statuses": wave_statuses,
                "ortools_version": ORTOOLS_VERSION,
            },
            "recipe_diagnostics": {rid: recipe_diagnostics(rec) for rid, rec in sorted(menu.items())},
            "arrival_ticks": [o.arrival_tick for o in final_orders],
            "diagnostics": {
                "level": level,
                "N": N,
                "peaks_M_k": dict(peaks),
                "capacities_m_k": dict(caps),
                "C": C,
                "R_requested": R_f,
                "R_actual": round(r_actual, 6),
                "cooked_items": cooked_cnt,
                "total_slots": total_slots,
                "cooked_per_slot": round(cooked_cnt / total_slots, 4) if total_slots else 0.0,
                "util_lb": round(total_cook_time / (total_slots * horizon_tick), 4) if (total_slots and horizon_tick) else 0.0,
                "wave_sizes": list(wave_sizes),
                "peak_active_orders": int(peak_active),
                "peak_inflight_orders": int(peak_inflight),
                "avg_order_window_s": avg_window,
                "max_order_window_s": int(max_window),
                "window_cap": win_cap,
                "burn_window": burn_window,
                "cook_time_range": [cook_min, cook_max],
                "deadline_pad": pad_s,
                "arrival_lead": lead_s,
                "first_touch_online": {oid: int(t) for oid, t in sorted(first_touch.items())},
                "serve_ticks_online": {oid: int(t) for oid, t in sorted(serve_ticks.items())},
                **({"serial_serve_ticks": {oid: int(t) for oid, t in sorted(serial_serve_ticks.items())}} if serial_serve_ticks is not None else {}),
                "deadlines": {o.order_id: o.deadline_tick for o in final_orders},
                "error_tolerance_s": int(min_margin),
                "horizon_tick": horizon_tick,
                "witness_replay": rep,
            },
            "solver_runs": [],
            "witness_batches": [[{"name": c.name, "arguments": dict(c.arguments)} for c in b] for b in batches],
            "witness_actions": [{"name": c.name, "arguments": dict(c.arguments)} for c in witness_actions],
            "witness_replay": rep,
        }
        return inst, validation

    counts: dict[str, int] = {}
    for r in rejections:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    raise UnsupportedConfiguration(
        f"Failed to certify (N={N}, K={K}, P={P_f}, R={R_f}, seed={seed}) after {max_candidates} candidates: {counts}",
        rejections,
    )


def generate_level_kitchen(
    level: str | int,
    seed: int,
    *,
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 120,
    allow_speculative_preparation: bool = False,
) -> tuple[KitchenInstance, dict[str, Any]]:
    """Generate one certified kitchen for ANY positive level L >= 1 ('L1', 'L4', 'L10', 'L20', or int)."""
    lv_num = parse_level_number(level)
    lv_name = f"L{lv_num}"
    spec = nkpr_for_level(lv_num)
    return generate_nkpr_kitchen(
        int(spec["N"]),
        int(spec["K"]),
        float(spec["P"]),
        float(spec["R"]),
        seed,
        level=lv_name,
        config_version=config_version,
        max_candidates=max_candidates,
        allow_speculative_preparation=allow_speculative_preparation,
    )


def _atomic_write_text(path: Path, text: str) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_instance(
    instances_root: Path,
    instance: KitchenInstance,
    validation: dict[str, Any],
) -> Path:
    """Atomically persist immutable instances/<instance_id>/{kitchen.json, validation.json} (M8 fix)."""
    inst_dir = instances_root / instance.instance_id
    k_path = inst_dir / "kitchen.json"
    v_path = inst_dir / "validation.json"
    k_text = canonical_json(instance.to_dict()) + "\n"
    v_text = json.dumps(validation, indent=2, sort_keys=True) + "\n"

    inst_dir.mkdir(parents=True, exist_ok=True)
    if k_path.exists():
        existing = json.loads(k_path.read_text(encoding="utf-8"))
        existing_inst = KitchenInstance.from_dict(existing)
        if existing_inst.full_sha256 != instance.full_sha256:
            raise FileExistsError(
                f"Instance ID prefix collision at {inst_dir}: "
                f"existing={existing_inst.full_sha256} != new={instance.full_sha256}"
            )
        if not v_path.exists():
            _atomic_write_text(v_path, v_text)
        return inst_dir

    _atomic_write_text(k_path, k_text)
    _atomic_write_text(v_path, v_text)
    return inst_dir


def load_instance(inst_dir: Path) -> tuple[KitchenInstance, dict[str, Any] | None]:
    k_path = inst_dir / "kitchen.json"
    v_path = inst_dir / "validation.json"
    inst = KitchenInstance.from_dict(json.loads(k_path.read_text(encoding="utf-8")))
    if inst.instance_id != inst_dir.name:
        raise ValueError(f"Instance directory {inst_dir.name} != computed instance_id {inst.instance_id}")
    val = json.loads(v_path.read_text(encoding="utf-8")) if v_path.exists() else None
    if val is not None and val.get("instance_full_sha256") != inst.full_sha256:
        raise ValueError(f"Validation hash mismatch for {inst_dir.name}")
    return inst, val
