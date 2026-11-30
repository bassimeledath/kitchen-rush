"""Abundant peak computation, R slot allocation, P deadline calibration, and certification gates."""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from typing import Any

from .exact_solver import (
    SolverRunRecord,
    replay_verify_witness,
    solve_parallel_cpsat,
    solve_strict_serial,
)
from .schema import (
    A_MAX,
    A_MIN,
    APPLIANCES,
    BINDING_MIN_TICKS,
    CHEF_BUSY_MAX,
    CONFIG_VERSION,
    DELTA_ONLINE_TICKS,
    DUR_LONG,
    DUR_SHORT,
    MAX_ACTIONS,
    NKPR_MAX_WAVE_SIZE,
    NKPR_PEAK_CAP,
    PAD_GAP_MED_L_FRAC,
    PAD_GAP_MIN_TICKS,
    PROTOCOL,
    R_TOLERANCE,
    IngredientRule,
    KitchenInstance,
    Order,
    Recipe,
    ToolCall,
)


@dataclass(frozen=True)
class CalibrationResult:
    accepted: bool
    rejection_stage: str | None
    rejection_reason: str | None
    instance: KitchenInstance | None
    witness_actions: tuple[ToolCall, ...]
    diagnostics: dict[str, Any]
    solver_runs: tuple[SolverRunRecord, ...]


def compute_abundant_peaks(
    orders: tuple[Order, ...],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
) -> dict[str, int]:
    """Pure earliest-feasible interval overlap M_k per used appliance (M3 fix)."""
    events: dict[str, list[tuple[int, int]]] = {app: [] for app in APPLIANCES}
    for o in orders:
        for it in menu[o.recipe_id].ingredients:
            if it.cook is not None:
                min_prep = DUR_SHORT + (DUR_LONG if it.chop else 0) + DUR_SHORT
                st = o.arrival_tick + min_prep
                en = st + rules[it.ingredient].cook_time
                events[it.cook].append((st, 1))
                events[it.cook].append((en, -1))
    peaks: dict[str, int] = {}
    for app, pts in events.items():
        if not pts:
            continue
        # Half-open [st, en): process -1 before +1 at identical ticks
        pts.sort(key=lambda x: (x[0], x[1]))
        cur = mx = 0
        for _, delta in pts:
            cur += delta
            if cur > mx:
                mx = cur
        peaks[app] = mx
    return peaks


def compute_two_wave_peaks(
    orders: tuple[Order, ...],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
) -> dict[str, int]:
    """Fixed-size sliding-window mean per-appliance peak, capped at NKPR_PEAK_CAP.

    Uses fixed-size windows w = min(n, 2 * NKPR_MAX_WAVE_SIZE) stepping by 1 for n > w,
    averaged across windows and capped at NKPR_PEAK_CAP (5) so neither odd-N waves nor
    larger wave counts inflate baseline slots against increasing R(L).
    """
    n = len(orders)
    w = min(n, 2 * NKPR_MAX_WAVE_SIZE)
    if n <= w:
        raw = compute_abundant_peaks(orders, menu, rules)
        return {app: min(NKPR_PEAK_CAP, val) for app, val in raw.items()}
    acc: dict[str, int] = {}
    n_win = n - w + 1
    for i in range(n_win):
        wp = compute_abundant_peaks(orders[i : i + w], menu, rules)
        for app, val in wp.items():
            acc[app] = acc.get(app, 0) + min(NKPR_PEAK_CAP, val)
    return {
        app: min(NKPR_PEAK_CAP, max(1, int(math.floor(tot / n_win + 0.5))))
        for app, tot in acc.items()
    }


def allocate_capacities(
    peaks: dict[str, int],
    R: float,
    rng: random.Random,
) -> tuple[dict[str, int], int, float]:
    """Round-half-up B(R) + Hamilton largest-remainder apportionment; unused appliances get m_k = 1."""
    C = sum(m - 1 for m in peaks.values())
    caps = {app: 1 for app in APPLIANCES}
    if C == 0:
        return caps, 0, 0.0
    B = int(math.floor(round((1.0 - R) * C, 9) + 0.5))
    B = max(0, min(C, B))

    weights = {app: peaks[app] - 1 for app in sorted(peaks) if peaks[app] > 1}
    alloc: dict[str, int] = {}
    rems: list[tuple[int, float, str]] = []
    used = 0
    for app, w in weights.items():
        # Exact integer division & remainder (L1 fix: zero float ULP tie-break distortion)
        fl = (B * w) // C
        rem = (B * w) % C
        alloc[app] = fl
        used += fl
        rems.append((rem, rng.random(), app))
    rems.sort(reverse=True)
    for i in range(B - used):
        alloc[rems[i][2]] += 1
    for app, x in alloc.items():
        caps[app] = 1 + x

    r_actual = 1.0 - (sum(caps[app] - 1 for app in peaks) / C)
    return caps, C, r_actual


def calibrate_candidate(
    *,
    K: int,
    P: float,
    R: float,
    seed: int,
    rules: dict[str, IngredientRule],
    menu: dict[str, Recipe],
    draft_orders: tuple[Order, ...],
    rng_alloc: random.Random,
    time_limit_s: float = 15.0,
    allow_speculative_preparation: bool = False,
) -> CalibrationResult:
    """Run full exact K/P/R calibration and witness verification for one candidate."""
    solver_runs: list[SolverRunRecord] = []
    peaks = compute_abundant_peaks(draft_orders, menu, rules)
    caps, C, r_actual = allocate_capacities(peaks, R, rng_alloc)

    min_c = 1 if K == 1 else 4
    diag: dict[str, Any] = {
        "peaks_M_k": dict(peaks),
        "capacities_m_k": dict(caps),
        "C": C,
        "R_requested": R,
        "R_actual": round(r_actual, 6),
    }

    if C < min_c:
        return CalibrationResult(False, "R_GATE", f"C={C} < min_c={min_c}", None, (), diag, tuple(solver_runs))
    if abs(r_actual - R) > R_TOLERANCE + 1e-9:
        return CalibrationResult(
            False, "R_GATE", f"|R_actual({r_actual:.3f}) - R({R:.3f})| > {R_TOLERANCE}", None, (), diag, tuple(solver_runs)
        )

    L_map, b_ticks, T_serial, h_serial, solo_runs = solve_strict_serial(draft_orders, menu, rules, caps)
    solver_runs.extend(solo_runs)
    if T_serial < 0:
        return CalibrationResult(False, "SOLVER_SOLO", "solo_L not OPTIMAL", None, (), diag, tuple(solver_runs))

    horizon = max(900, T_serial + 150, max(b_ticks.values()) + h_serial + 50)
    run_T = solve_parallel_cpsat(
        list(draft_orders),
        menu,
        rules,
        caps,
        purpose="T_parallel",
        objective="makespan",
        time_limit_s=time_limit_s,
        horizon=horizon,
        allow_speculative=allow_speculative_preparation,
    )
    solver_runs.append(run_T)
    if run_T.status != "OPTIMAL" or run_T.objective is None:
        return CalibrationResult(False, "SOLVER_T", f"T_parallel status={run_T.status}", None, (), diag, tuple(solver_runs))

    run_h = solve_parallel_cpsat(
        list(draft_orders),
        menu,
        rules,
        caps,
        purpose="h_parallel",
        objective="minimax_pad",
        b_ticks=b_ticks,
        time_limit_s=time_limit_s,
        horizon=horizon,
        allow_speculative=allow_speculative_preparation,
    )
    solver_runs.append(run_h)
    if run_h.status != "OPTIMAL" or run_h.objective is None or run_h.makespan is None:
        return CalibrationResult(False, "SOLVER_H", f"h_parallel status={run_h.status}", None, (), diag, tuple(solver_runs))

    T_parallel = run_T.objective
    h_parallel = run_h.objective
    A = (T_serial - T_parallel) / T_serial
    chef_busy_share = run_h.busy_ticks / run_h.makespan if run_h.makespan > 0 else 1.0
    med_L = statistics.median(L_map.values())
    h_floor = h_parallel + DELTA_ONLINE_TICKS
    pad_gap = h_serial - h_floor
    min_pad_gap = max(PAD_GAP_MIN_TICKS, PAD_GAP_MED_L_FRAC * med_L)

    diag.update({
        "L_i": dict(L_map),
        "b_i": dict(b_ticks),
        "T_serial": T_serial,
        "T_parallel": T_parallel,
        "A": round(A, 6),
        "h_serial": h_serial,
        "h_parallel": h_parallel,
        "delta_online": DELTA_ONLINE_TICKS,
        "h_floor": h_floor,
        "pad_gap": pad_gap,
        "chef_busy_ticks": run_h.busy_ticks,
        "h_parallel_makespan": run_h.makespan,
        "chef_busy_share": round(chef_busy_share, 6),
    })

    if not (A_MIN <= A <= A_MAX):
        return CalibrationResult(False, "A_BAND", f"A={A:.4f} outside [{A_MIN}, {A_MAX}]", None, (), diag, tuple(solver_runs))
    if chef_busy_share > CHEF_BUSY_MAX:
        return CalibrationResult(False, "CHEF_GATE", f"chef_busy_share={chef_busy_share:.4f} > {CHEF_BUSY_MAX}", None, (), diag, tuple(solver_runs))
    if pad_gap < min_pad_gap:
        return CalibrationResult(False, "PAD_GAP", f"pad_gap={pad_gap} < {min_pad_gap:.1f}", None, (), diag, tuple(solver_runs))

    # Binding scarcity gate when R > 0 (M1 & M3 fix: compute b_ticks0 under caps0!)
    if R > 0.0:
        caps0, _, _ = allocate_capacities(peaks, 0.0, random.Random(seed * 31))
        _, b_ticks0, T_ser0, _, solo0 = solve_strict_serial(draft_orders, menu, rules, caps0)
        solver_runs.extend(solo0)
        if T_ser0 < 0:
            return CalibrationResult(False, "BINDING_SOLVER", "R=0 solo_L not OPTIMAL", None, (), diag, tuple(solver_runs))
        run_T0 = solve_parallel_cpsat(
            list(draft_orders),
            menu,
            rules,
            caps0,
            purpose="T_parallel_R0_binding",
            objective="makespan",
            time_limit_s=time_limit_s,
            horizon=horizon,
            allow_speculative=allow_speculative_preparation,
        )
        run_h0 = solve_parallel_cpsat(
            list(draft_orders),
            menu,
            rules,
            caps0,
            purpose="h_parallel_R0_binding",
            objective="minimax_pad",
            b_ticks=b_ticks0,
            time_limit_s=time_limit_s,
            horizon=horizon,
            allow_speculative=allow_speculative_preparation,
        )
        solver_runs.extend([run_T0, run_h0])
        if run_T0.status != "OPTIMAL" or run_h0.status != "OPTIMAL" or run_T0.objective is None or run_h0.objective is None:
            return CalibrationResult(False, "BINDING_SOLVER", "R=0 reference solve not OPTIMAL", None, (), diag, tuple(solver_runs))
        binding_delta = max(T_parallel - run_T0.objective, h_parallel - run_h0.objective)
        diag["T_parallel_R0"] = run_T0.objective
        diag["h_parallel_R0"] = run_h0.objective
        diag["binding_delta_ticks"] = binding_delta
        if binding_delta < BINDING_MIN_TICKS:
            return CalibrationResult(
                False, "BINDING_SCARCITY", f"binding_delta={binding_delta} < {BINDING_MIN_TICKS}", None, (), diag, tuple(solver_runs)
            )

    # Round to 9 decimals before ceil to avoid IEEE-754 (1.0 - 0.7)*100 == 30.000000000000004 (L1 fix)
    h_P = int(math.ceil(round((1.0 - P) * h_serial + P * h_floor, 9)))
    if P > 0.0 and h_P >= h_serial:
        return CalibrationResult(False, "P_DISCRIMINATION", f"h(P)={h_P} >= h_serial={h_serial} for P={P}", None, (), diag, tuple(solver_runs))

    final_orders = tuple(
        Order(
            order_id=o.order_id,
            recipe_id=o.recipe_id,
            arrival_tick=o.arrival_tick,
            deadline_tick=b_ticks[o.order_id] + h_P,
        )
        for o in draft_orders
    )
    horizon_tick = max(o.deadline_tick for o in final_orders)
    diag["h_P"] = h_P
    diag["deadlines"] = {o.order_id: o.deadline_tick for o in final_orders}
    diag["horizon_tick"] = horizon_tick

    instance = KitchenInstance(
        protocol=PROTOCOL,
        config_version=CONFIG_VERSION,
        seed=seed,
        K=K,
        P=P,
        R=R,
        allow_speculative_preparation=allow_speculative_preparation,
        ingredient_rules=rules,
        menu=menu,
        orders=final_orders,
        capacities=caps,
        horizon_tick=horizon_tick,
    )

    # Mandatory actual-engine witness replay verification
    replay = replay_verify_witness(instance, run_h.actions)
    diag["witness_replay"] = replay
    if not replay["ok"]:
        return CalibrationResult(False, "WITNESS_FAIL", str(replay["reason"]), None, (), diag, tuple(solver_runs))
    if replay["actions"] > MAX_ACTIONS:
        return CalibrationResult(False, "HARNESS_CAP", f"witness actions {replay['actions']} > {MAX_ACTIONS}", None, (), diag, tuple(solver_runs))

    return CalibrationResult(
        accepted=True,
        rejection_stage=None,
        rejection_reason=None,
        instance=instance,
        witness_actions=run_h.actions,
        diagnostics=diag,
        solver_runs=tuple(solver_runs),
    )
