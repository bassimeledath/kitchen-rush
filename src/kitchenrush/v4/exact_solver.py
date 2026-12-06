"""Exact OR-Tools CP-SAT parallel/solo solver and 4! strict-serial enumerator for Kitchen Rush v4."""

from __future__ import annotations

import itertools
import time
from dataclasses import dataclass
from typing import Any

from .env import KitchenEnv
from .schema import (
    APPLIANCES,
    DUR_LONG,
    DUR_SHORT,
    MAX_ACTIONS,
    MAX_BATCH_CALLS,
    MAX_HANDS,
    MAX_WAIT_SECONDS,
    IngredientRule,
    KitchenInstance,
    Order,
    Recipe,
    ToolCall,
    max_actions_for_n,
)

try:
    import ortools
    from ortools.sat.python import cp_model

    ORTOOLS_VERSION: str | None = getattr(ortools, "__version__", "unknown")
except ImportError:  # pragma: no cover
    cp_model = None  # type: ignore[assignment]
    ORTOOLS_VERSION = None


@dataclass(frozen=True)
class SolverRunRecord:
    purpose: str
    status: str  # "OPTIMAL" | "FEASIBLE" | "INFEASIBLE" | "UNKNOWN"
    objective: int | None
    best_bound: float | None
    solve_s: float
    seed: int
    workers: int
    time_limit_s: float
    n_actions: int
    makespan: int | None = None
    busy_ticks: int = 0
    actions: tuple[ToolCall, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "purpose": self.purpose,
            "status": self.status,
            "objective": self.objective,
            "best_bound": self.best_bound,
            "solve_s": round(self.solve_s, 4),
            "seed": self.seed,
            "workers": self.workers,
            "time_limit_s": self.time_limit_s,
            "n_actions": self.n_actions,
            "makespan": self.makespan,
            "busy_ticks": self.busy_ticks,
            "ortools_version": ORTOOLS_VERSION,
        }


@dataclass(frozen=True)
class _Node:
    idx: int
    oi: int
    kind: str  # collect | chop | cook | pickup | plate | serve
    dur: int
    ing: str | None = None
    app: str | None = None
    rid: str | None = None
    oid: str | None = None


def _require_ortools() -> None:
    if cp_model is None:
        raise RuntimeError(
            "ortools is required for Kitchen Rush v4 exact calibration. "
            "Install it via `pip install -e '.[v4]'` (or `pip install ortools>=9.10`)."
        )


def solve_parallel_cpsat(
    orders: list[Order],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
    capacities: dict[str, int],
    *,
    purpose: str = "T_parallel",
    objective: str = "makespan",  # "makespan" | "minimax_pad"
    b_ticks: dict[str, int] | None = None,
    time_limit_s: float = 15.0,
    horizon: int = 900,
    num_workers: int = 1,
    solver_seed: int = 42,
    fungible: bool = True,
    allow_speculative: bool = False,
    max_hands: int | None = MAX_HANDS,
) -> SolverRunRecord:
    """Exact CP-SAT formulation mirroring KitchenEnv (1 tick = 1 s) to the tick."""
    _require_ortools()
    t0 = time.perf_counter()

    nodes: list[_Node] = []
    item_n: dict[tuple[int, int], dict[str, int]] = {}
    ord_n: dict[int, dict[str, int]] = {}
    for oi, o in enumerate(orders):
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d: dict[str, int] = {}
            d["collect"] = len(nodes)
            nodes.append(_Node(len(nodes), oi, "collect", DUR_SHORT, ing=it.ingredient))
            if it.chop:
                d["chop"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "chop", DUR_LONG, ing=it.ingredient))
            if it.cook is not None:
                d["cook"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "cook", DUR_SHORT, ing=it.ingredient, app=it.cook))
                d["pickup"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "pickup", DUR_SHORT, ing=it.ingredient, app=it.cook))
            item_n[(oi, ji)] = d
        pl = len(nodes)
        nodes.append(_Node(pl, oi, "plate", DUR_LONG, rid=o.recipe_id))
        sv = len(nodes)
        nodes.append(_Node(sv, oi, "serve", DUR_SHORT, oid=o.order_id))
        ord_n[oi] = {"plate": pl, "serve": sv}

    N = len(nodes)
    model = cp_model.CpModel()
    start = [model.NewIntVar(0, horizon, f"s_{i}") for i in range(N)]
    end = [model.NewIntVar(0, horizon, f"e_{i}") for i in range(N)]
    chef_ivs = []
    tot_busy = 0
    for i, nd in enumerate(nodes):
        tot_busy += nd.dur
        model.Add(end[i] == start[i] + nd.dur)
        chef_ivs.append(model.NewFixedSizeIntervalVar(start[i], nd.dur, f"c_{i}"))
    model.AddNoOverlap(chef_ivs)

    # Exact fungible arrival bounds grouped by (ingredient, op) (M2 & M3 fixes)
    if allow_speculative:
        for oi, o in enumerate(orders):
            model.Add(start[ord_n[oi]["serve"]] >= o.arrival_tick)
    elif not fungible or len(orders) == 1:
        for oi, o in enumerate(orders):
            for ji, _ in enumerate(menu[o.recipe_id].ingredients):
                model.Add(start[item_n[(oi, ji)]["collect"]] >= o.arrival_tick)
            model.Add(start[ord_n[oi]["plate"]] >= o.arrival_tick)
            model.Add(start[ord_n[oi]["serve"]] >= o.arrival_tick)
    else:
        by_op: dict[tuple[str, str], list[tuple[int, int]]] = {}
        for oi, o in enumerate(orders):
            for ji, it in enumerate(menu[o.recipe_id].ingredients):
                d = item_n[(oi, ji)]
                by_op.setdefault((it.ingredient, "collect"), []).append((oi, d["collect"]))
                if "chop" in d:
                    by_op.setdefault((it.ingredient, "chop"), []).append((oi, d["chop"]))
                if "cook" in d:
                    by_op.setdefault((it.ingredient, "cook"), []).append((oi, d["cook"]))

        for (ing_name, op_kind), occs in by_op.items():
            arrs = sorted(orders[oi].arrival_tick for oi, _ in occs)
            if len(occs) == 1 or len(set(arrs)) == 1:
                for (_, node_idx), av in zip(occs, arrs):
                    model.Add(start[node_idx] >= av)
            else:
                k = len(occs)
                z = [[model.NewBoolVar(f"f_{ing_name}_{op_kind}_{a}_{b}") for b in range(k)] for a in range(k)]
                for a in range(k):
                    model.AddExactlyOne(z[a])
                for b in range(k):
                    model.AddExactlyOne(z[a][b] for a in range(k))
                for a, (_, node_idx) in enumerate(occs):
                    for b in range(k):
                        model.Add(start[node_idx] >= arrs[b]).OnlyEnforceIf(z[a][b])
        # Codex C1 fix: group plate nodes by recipe_id and apply arrival-time bijection in fungible mode
        by_plate_rid: dict[str, list[tuple[int, int]]] = {}
        for oi, o in enumerate(orders):
            by_plate_rid.setdefault(o.recipe_id, []).append((oi, ord_n[oi]["plate"]))
            model.Add(start[ord_n[oi]["serve"]] >= o.arrival_tick)
        for rid_name, occs in by_plate_rid.items():
            arrs = sorted(orders[oi].arrival_tick for oi, _ in occs)
            if len(occs) == 1 or len(set(arrs)) == 1:
                for (_, node_idx), av in zip(occs, arrs):
                    model.Add(start[node_idx] >= av)
            else:
                k = len(occs)
                zp = [[model.NewBoolVar(f"fp_{rid_name}_{a}_{b}") for b in range(k)] for a in range(k)]
                for a in range(k):
                    model.AddExactlyOne(zp[a])
                for b in range(k):
                    model.AddExactlyOne(zp[a][b] for a in range(k))
                for a, (_, node_idx) in enumerate(occs):
                    for b in range(k):
                        model.Add(start[node_idx] >= arrs[b]).OnlyEnforceIf(zp[a][b])

    cook_ivs: dict[str, list[Any]] = {app: [] for app in APPLIANCES}
    hand_ivs: list[tuple[int, Any, bool]] = []
    for oi, o in enumerate(orders):
        pl, sv = ord_n[oi]["plate"], ord_n[oi]["serve"]
        model.Add(start[sv] >= end[pl])
        model.Add(end[sv] <= o.deadline_tick)
        dd = model.NewIntVar(DUR_SHORT, horizon, f"dd_{oi}")
        model.Add(dd == end[sv] - end[pl])
        hand_ivs.append((oi, model.NewIntervalVar(end[pl], dd, end[sv], f"div_{oi}"), False))
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d = item_n[(oi, ji)]
            c_idx = d["collect"]
            last = c_idx
            if "chop" in d:
                model.Add(start[d["chop"]] >= end[c_idx])
                last = d["chop"]
            if "cook" in d:
                ck, pk = d["cook"], d["pickup"]
                model.Add(start[ck] >= end[last])
                ct = rules[it.ingredient].cook_time
                bw = rules[it.ingredient].burn_window
                # Pickup valid for ready_tick <= start[pk] < burn_tick
                model.Add(start[pk] >= end[ck] + ct)
                model.Add(start[pk] <= end[ck] + ct + bw - 1)
                model.Add(start[pl] >= end[pk])

                # Exact slot occupancy [start[cook], start[pickup]) (cook checks NO_FREE_SLOT at start[ck])
                sd = model.NewIntVar(ct + DUR_SHORT, ct + DUR_SHORT + bw - 1, f"sd_{oi}_{ji}")
                model.Add(sd == start[pk] - start[ck])
                cook_ivs[it.cook].append(model.NewIntervalVar(start[ck], sd, start[pk], f"siv_{oi}_{ji}"))

                # Hand occupancy segment 1: [start[collect], end[cook])
                h1d = model.NewIntVar(DUR_SHORT, horizon, f"h1d_{oi}_{ji}")
                model.Add(h1d == end[ck] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], h1d, end[ck], f"h1_{oi}_{ji}"), True))

                # Hand occupancy segment 2: [start[pickup], end[plate])
                h2d = model.NewIntVar(DUR_SHORT, horizon, f"h2d_{oi}_{ji}")
                model.Add(h2d == end[pl] - start[pk])
                hand_ivs.append((oi, model.NewIntervalVar(start[pk], h2d, end[pl], f"h2_{oi}_{ji}"), True))
            else:
                model.Add(start[pl] >= end[last])
                hd = model.NewIntVar(DUR_SHORT, horizon, f"hd_{oi}_{ji}")
                model.Add(hd == end[pl] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], hd, end[pl], f"h_{oi}_{ji}"), True))

    for app, ivs in cook_ivs.items():
        if ivs:
            cap = capacities[app]
            if cap == 1:
                model.AddNoOverlap(ivs)
            else:
                model.AddCumulative(ivs, [1] * len(ivs), cap)

    if max_hands is not None:
        model.AddCumulative([iv for _, iv, _ in hand_ivs], [1] * len(hand_ivs), max_hands)

    # PLATE_EXTRA: no unplated item of order oi' != oi may be held during plate(oi)
    if len(orders) > 1:
        for oi in range(len(orders)):
            pl = ord_n[oi]["plate"]
            for o_other, iv_other, is_unplated in hand_ivs:
                if not is_unplated or o_other == oi:
                    continue
                b = model.NewBoolVar(f"pe_{oi}_{iv_other.Name()}")
                model.Add(iv_other.EndExpr() <= start[pl]).OnlyEnforceIf(b)
                model.Add(iv_other.StartExpr() >= end[pl]).OnlyEnforceIf(b.Not())

    ms = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(ms, [end[ord_n[oi]["serve"]] for oi in range(len(orders))])
    if objective == "makespan":
        model.Minimize(ms)
        obj_var = ms
    elif objective == "minimax_pad":
        assert b_ticks is not None
        hv = model.NewIntVar(0, horizon, "h_pad")
        for oi, o in enumerate(orders):
            model.Add(hv >= end[ord_n[oi]["serve"]] - b_ticks[o.order_id])
        # Lexicographic objective: minimize h_pad first, then minimize makespan (M2 fix)
        model.Minimize(hv * (horizon + 1) + ms)
        obj_var = hv
    else:
        raise ValueError(f"Unknown objective {objective!r}")

    eff_workers = 1 if len(orders) == 1 else max(1, int(num_workers))
    solver = cp_model.CpSolver()
    # Opus L7 fix: keep deterministic time budget primary and generous wall-clock safety cap for slower CPUs
    solver.parameters.max_deterministic_time = time_limit_s
    solver.parameters.max_time_in_seconds = max(60.0, 5.0 * time_limit_s)
    solver.parameters.num_search_workers = eff_workers
    if eff_workers > 1:
        solver.parameters.interleave_search = True
    solver.parameters.random_seed = solver_seed
    st_code = solver.Solve(model)
    elapsed = time.perf_counter() - t0
    status = solver.StatusName(st_code)

    if st_code not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return SolverRunRecord(
            purpose=purpose,
            status=status,
            objective=None,
            best_bound=None,
            solve_s=elapsed,
            seed=solver_seed,
            workers=eff_workers,
            time_limit_s=time_limit_s,
            n_actions=N,
        )

    seq = sorted(range(N), key=lambda i: (solver.Value(start[i]), solver.Value(end[i])))
    actions: list[ToolCall] = []
    cur_t = 0
    for idx in seq:
        s_t = solver.Value(start[idx])
        e_t = solver.Value(end[idx])
        gap = s_t - cur_t
        while gap > 0:
            chunk = min(MAX_WAIT_SECONDS, gap)
            actions.append(ToolCall("wait", {"seconds": chunk}))
            gap -= chunk
        nd = nodes[idx]
        if nd.kind == "collect":
            actions.append(ToolCall("collect", {"ingredient": nd.ing}))
        elif nd.kind == "chop":
            actions.append(ToolCall("chop", {"ingredient": nd.ing}))
        elif nd.kind == "cook":
            actions.append(ToolCall("cook", {"ingredient": nd.ing}))
        elif nd.kind == "pickup":
            actions.append(ToolCall("collect_cooked", {"ingredient": nd.ing}))
        elif nd.kind == "plate":
            actions.append(ToolCall("plate", {"recipe_id": nd.rid}))
        elif nd.kind == "serve":
            actions.append(ToolCall("serve", {"order_id": nd.oid}))
        cur_t = e_t

    raw_bound = float(solver.BestObjectiveBound())
    rep_bound = float(int(raw_bound) // (horizon + 1)) if objective == "minimax_pad" else raw_bound
    return SolverRunRecord(
        purpose=purpose,
        status=status,
        objective=int(solver.Value(obj_var)),
        best_bound=rep_bound,
        solve_s=elapsed,
        seed=solver_seed,
        workers=eff_workers,
        time_limit_s=time_limit_s,
        n_actions=N,
        makespan=int(solver.Value(ms)),
        busy_ticks=tot_busy,
        actions=tuple(actions),
    )


def solve_strict_serial(
    orders: tuple[Order, ...],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
    capacities: dict[str, int],
    *,
    time_limit_s: float = 5.0,
) -> tuple[dict[str, int], dict[str, int], int, int, list[SolverRunRecord]]:
    """Solve 4 solo L_i models + exact 4! permutation enumeration for T_serial and h_serial."""
    solo_runs: list[SolverRunRecord] = []
    L_map: dict[str, int] = {}
    for o in orders:
        o0 = Order(o.order_id, o.recipe_id, 0, 100_000)
        run = solve_parallel_cpsat(
            [o0],
            menu,
            rules,
            capacities,
            purpose=f"solo_L:{o.order_id}",
            objective="makespan",
            time_limit_s=time_limit_s,
            horizon=600,
            num_workers=1,
            fungible=False,
        )
        solo_runs.append(run)
        if run.status != "OPTIMAL" or run.objective is None:
            return {}, {}, -1, -1, solo_runs
        L_map[o.order_id] = run.objective

    b_ticks = {o.order_id: o.arrival_tick + L_map[o.order_id] for o in orders}
    best_T = 10**9
    best_h = 10**9
    for perm in itertools.permutations(orders):
        cur = 0
        max_pad = 0
        for o in perm:
            st = max(cur, o.arrival_tick)
            cur = st + L_map[o.order_id]
            pad = max(0, cur - b_ticks[o.order_id])
            if pad > max_pad:
                max_pad = pad
        if cur < best_T:
            best_T = cur
        if max_pad < best_h:
            best_h = max_pad

    return L_map, b_ticks, best_T, best_h, solo_runs


def chunk_witness_batches(actions: tuple[ToolCall, ...] | list[ToolCall]) -> list[list[ToolCall]]:
    """Return singleton witness batches matching exact certification replay (Codex M1 fix: zero mid-batch arrival drops)."""
    return [[call] for call in actions]


def replay_verify_witness(
    instance: KitchenInstance,
    actions: tuple[ToolCall, ...] | list[ToolCall],
) -> dict[str, Any]:
    """Replay witness actions one-by-one through KitchenEnv to prove zero-invalid, zero-burn full clear."""
    act_cap = max_actions_for_n(len(instance.orders))
    env = KitchenEnv(instance, early_stop=False, max_actions=act_cap, max_turns=act_cap)
    for call in actions:
        if env.terminated:
            break
        out = env.step_batch([call])
        if any(a.status != "done" for a in out.actions):
            bad = next(a for a in out.actions if a.status != "done")
            return {
                "ok": False,
                "reason": f"witness action {call.name}({call.arguments}) failed: {bad.reason_code} ({bad.note})",
                "full_clear": env.full_clear,
                "served": env.served_count,
                "requested": len(instance.orders),
                "invalids": env.invalid_count,
                "burns": env.burn_count,
                "actions": env.action_count,
                "final_tick": env.tick,
                "terminal_state_hash": env.state_hash(),
            }
    ok = (
        env.full_clear
        and env.invalid_count == 0
        and env.burn_count == 0
        and env.action_count <= act_cap
    )
    return {
        "ok": ok,
        "reason": None if ok else "witness did not full-clear cleanly within harness cap",
        "full_clear": env.full_clear,
        "served": env.served_count,
        "requested": len(instance.orders),
        "invalids": env.invalid_count,
        "burns": env.burn_count,
        "actions": env.action_count,
        "busy_ticks": env.busy_ticks,
        "final_tick": env.tick,
        "terminal_state_hash": env.state_hash(),
    }


def peak_interval_concurrency(intervals: list[tuple[int, int]]) -> int:
    """Compute exact peak overlap of half-open [start, end) intervals (-1 before +1 at ties)."""
    pts: list[tuple[int, int]] = []
    for a, b in intervals:
        if b > a:
            pts.append((int(a), 1))
            pts.append((int(b), -1))
    pts.sort(key=lambda x: (x[0], x[1]))
    cur = mx = 0
    for _, delta in pts:
        cur += delta
        if cur > mx:
            mx = cur
    return mx


def schedule_to_actions(
    schedule: tuple[tuple[int, int, ToolCall], ...] | list[tuple[int, int, ToolCall]],
    *,
    interrupt_ticks: tuple[int, ...] | list[int] = (),
) -> tuple[ToolCall, ...]:
    """Convert timestamped (start_tick, end_tick, ToolCall) tuples into exact wait-split actions.

    Splits any `wait` that would span across a known `interrupt_tick` (e.g. `order_arrived`)
    so sequential replay stays synchronized to the exact tick.
    """
    ints = sorted({int(t) for t in interrupt_ticks if int(t) > 0})
    actions: list[ToolCall] = []
    cur_t = 0
    for s_t, e_t, call in schedule:
        while cur_t < s_t:
            next_int = next((t for t in ints if cur_t < t < s_t), None)
            target_t = min(s_t, next_int) if next_int is not None else s_t
            gap = target_t - cur_t
            while gap > 0:
                chunk = min(MAX_WAIT_SECONDS, gap)
                actions.append(ToolCall("wait", {"seconds": chunk}))
                cur_t += chunk
                gap -= chunk
        actions.append(call)
        cur_t = e_t
    return tuple(actions)


def _extract_timestamped_schedule(
    nodes: list[_Node],
    start_vals: list[int],
    end_vals: list[int],
    included_orders: set[int] | None = None,
) -> tuple[tuple[int, int, ToolCall], ...]:
    idxs = [i for i, nd in enumerate(nodes) if included_orders is None or nd.oi in included_orders]
    idxs.sort(key=lambda i: (start_vals[i], end_vals[i]))
    out: list[tuple[int, int, ToolCall]] = []
    for idx in idxs:
        nd = nodes[idx]
        if nd.kind == "collect":
            call = ToolCall("collect", {"ingredient": nd.ing})
        elif nd.kind == "chop":
            call = ToolCall("chop", {"ingredient": nd.ing})
        elif nd.kind == "cook":
            call = ToolCall("cook", {"ingredient": nd.ing})
        elif nd.kind == "pickup":
            call = ToolCall("collect_cooked", {"ingredient": nd.ing})
        elif nd.kind == "plate":
            call = ToolCall("plate", {"recipe_id": nd.rid})
        elif nd.kind == "serve":
            call = ToolCall("serve", {"order_id": nd.oid})
        else:  # pragma: no cover
            raise ValueError(f"Unknown node kind {nd.kind!r}")
        out.append((start_vals[idx], end_vals[idx], call))
    return tuple(out)


def solve_compact_wave_cpsat(
    orders: list[Order],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
    capacities: dict[str, int],
    *,
    time_limit_s: float = 2.0,
    horizon: int = 400,
    solver_seed: int = 42,
    max_wip: int | None = None,
    max_hands: int | None = MAX_HANDS,
) -> dict[str, Any]:
    """Deterministic single-worker CP-SAT minimizing (makespan, sum of per-order spans).

    Minimizing makespan packs maximum within-wave concurrency; the secondary sum-of-spans
    term keeps each order's active window [first_touch, serve] as compact as physically
    possible so no order accumulates artificial triage slack.
    """
    _require_ortools()
    t0 = time.perf_counter()

    nodes: list[_Node] = []
    item_n: dict[tuple[int, int], dict[str, int]] = {}
    ord_n: dict[int, dict[str, int]] = {}
    for oi, o in enumerate(orders):
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d: dict[str, int] = {}
            d["collect"] = len(nodes)
            nodes.append(_Node(len(nodes), oi, "collect", DUR_SHORT, ing=it.ingredient))
            if it.chop:
                d["chop"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "chop", DUR_LONG, ing=it.ingredient))
            if it.cook is not None:
                d["cook"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "cook", DUR_SHORT, ing=it.ingredient, app=it.cook))
                d["pickup"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "pickup", DUR_SHORT, ing=it.ingredient, app=it.cook))
            item_n[(oi, ji)] = d
        pl = len(nodes)
        nodes.append(_Node(pl, oi, "plate", DUR_LONG, rid=o.recipe_id))
        sv = len(nodes)
        nodes.append(_Node(sv, oi, "serve", DUR_SHORT, oid=o.order_id))
        ord_n[oi] = {"plate": pl, "serve": sv}

    n_nodes = len(nodes)
    model = cp_model.CpModel()
    start = [model.NewIntVar(0, horizon, f"s_{i}") for i in range(n_nodes)]
    end = [model.NewIntVar(0, horizon, f"e_{i}") for i in range(n_nodes)]
    chef_ivs = []
    for i, nd in enumerate(nodes):
        model.Add(end[i] == start[i] + nd.dur)
        chef_ivs.append(model.NewFixedSizeIntervalVar(start[i], nd.dur, f"c_{i}"))
    model.AddNoOverlap(chef_ivs)

    cook_ivs: dict[str, list[Any]] = {app: [] for app in APPLIANCES}
    hand_ivs: list[tuple[int, Any, bool]] = []
    ft_vars = []
    sv_vars = []
    wip_ivs = []

    for oi, o in enumerate(orders):
        pl, sv = ord_n[oi]["plate"], ord_n[oi]["serve"]
        collect_starts = []
        for ji, _ in enumerate(menu[o.recipe_id].ingredients):
            c_idx = item_n[(oi, ji)]["collect"]
            collect_starts.append(start[c_idx])
            if o.arrival_tick > 0:
                model.Add(start[c_idx] >= o.arrival_tick)
        if o.arrival_tick > 0:
            model.Add(start[pl] >= o.arrival_tick)
            model.Add(start[sv] >= o.arrival_tick)

        ft = model.NewIntVar(0, horizon, f"ft_{oi}")
        model.AddMinEquality(ft, collect_starts)
        ft_vars.append(ft)
        sv_vars.append(end[sv])

        if max_wip is not None:
            wd = model.NewIntVar(1, horizon, f"wd_{oi}")
            model.Add(wd == end[sv] - ft)
            wip_ivs.append(model.NewIntervalVar(ft, wd, end[sv], f"wip_{oi}"))

        model.Add(start[sv] >= end[pl])
        dd = model.NewIntVar(DUR_SHORT, horizon, f"dd_{oi}")
        model.Add(dd == end[sv] - end[pl])
        hand_ivs.append((oi, model.NewIntervalVar(end[pl], dd, end[sv], f"div_{oi}"), False))

        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d = item_n[(oi, ji)]
            c_idx = d["collect"]
            last = c_idx
            if "chop" in d:
                model.Add(start[d["chop"]] >= end[c_idx])
                last = d["chop"]
            if "cook" in d:
                ck, pk = d["cook"], d["pickup"]
                model.Add(start[ck] >= end[last])
                ct = rules[it.ingredient].cook_time
                bw = rules[it.ingredient].burn_window
                model.Add(start[pk] >= end[ck] + ct)
                model.Add(start[pk] <= end[ck] + ct + bw - 1)
                model.Add(start[pl] >= end[pk])

                sd = model.NewIntVar(ct + DUR_SHORT, ct + DUR_SHORT + bw - 1, f"sd_{oi}_{ji}")
                model.Add(sd == start[pk] - start[ck])
                cook_ivs[it.cook].append(model.NewIntervalVar(start[ck], sd, start[pk], f"siv_{oi}_{ji}"))

                h1d = model.NewIntVar(DUR_SHORT, horizon, f"h1d_{oi}_{ji}")
                model.Add(h1d == end[ck] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], h1d, end[ck], f"h1_{oi}_{ji}"), True))

                h2d = model.NewIntVar(DUR_SHORT, horizon, f"h2d_{oi}_{ji}")
                model.Add(h2d == end[pl] - start[pk])
                hand_ivs.append((oi, model.NewIntervalVar(start[pk], h2d, end[pl], f"h2_{oi}_{ji}"), True))
            else:
                model.Add(start[pl] >= end[last])
                hd = model.NewIntVar(DUR_SHORT, horizon, f"hd_{oi}_{ji}")
                model.Add(hd == end[pl] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], hd, end[pl], f"h_{oi}_{ji}"), True))

    for app, ivs in cook_ivs.items():
        if ivs:
            cap = capacities[app]
            if cap == 1:
                model.AddNoOverlap(ivs)
            else:
                model.AddCumulative(ivs, [1] * len(ivs), cap)

    if max_hands is not None:
        model.AddCumulative([iv for _, iv, _ in hand_ivs], [1] * len(hand_ivs), max_hands)
    if max_wip is not None and wip_ivs:
        model.AddCumulative(wip_ivs, [1] * len(wip_ivs), int(max_wip))

    if len(orders) > 1:
        for oi in range(len(orders)):
            pl = ord_n[oi]["plate"]
            for o_other, iv_other, is_unplated in hand_ivs:
                if not is_unplated or o_other == oi:
                    continue
                b = model.NewBoolVar(f"pe_{oi}_{iv_other.Name()}")
                model.Add(iv_other.EndExpr() <= start[pl]).OnlyEnforceIf(b)
                model.Add(iv_other.StartExpr() >= end[pl]).OnlyEnforceIf(b.Not())

    ms = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(ms, sv_vars)
    spans = []
    for oi in range(len(orders)):
        sp = model.NewIntVar(0, horizon, f"sp_{oi}")
        model.Add(sp == sv_vars[oi] - orders[oi].arrival_tick)
        spans.append(sp)
    # Minimize sum of per-order flow times (serve - arrival) directly so early orders never bloat,
    # with makespan as secondary tie-breaker.
    model.Minimize(sum(spans) * (horizon + 1) + ms)

    solver = cp_model.CpSolver()
    solver.parameters.max_deterministic_time = time_limit_s
    solver.parameters.max_time_in_seconds = max(30.0, 5.0 * time_limit_s)
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = solver_seed
    st = solver.Solve(model)
    elapsed = time.perf_counter() - t0
    status = solver.StatusName(st)

    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"ok": False, "status": status, "solve_s": round(elapsed, 4)}

    s_vals = [int(solver.Value(v)) for v in start]
    e_vals = [int(solver.Value(v)) for v in end]
    sched = _extract_timestamped_schedule(nodes, s_vals, e_vals)
    first_touch = {orders[oi].order_id: int(solver.Value(ft_vars[oi])) for oi in range(len(orders))}
    serve_ticks = {orders[oi].order_id: int(solver.Value(sv_vars[oi])) for oi in range(len(orders))}
    return {
        "ok": True,
        "status": status,
        "makespan": int(solver.Value(ms)),
        "first_touch": first_touch,
        "serve_ticks": serve_ticks,
        "schedule": sched,
        "solve_s": round(elapsed, 4),
    }


def solve_sliding_wave_cpsat(
    orders: list[Order],
    menu: dict[str, Recipe],
    rules: dict[str, IngredientRule],
    capacities: dict[str, int],
    obstacles: dict[str, Any] | None = None,
    *,
    time_limit_s: float = 1.5,
    horizon: int | None = None,
    solver_seed: int = 42,
    max_sojourn: int | None = None,
    max_hands: int | None = MAX_HANDS,
) -> dict[str, Any]:
    """Obstacle-aware CP-SAT solver for unbounded sliding-window overlapping wave pacing."""
    _require_ortools()
    t0 = time.perf_counter()
    if not orders:
        return {"ok": True, "status": "OPTIMAL", "solve_s": 0.0, "makespan": 0, "per_order": []}
    obs = obstacles or {"chef": [], "cook": {a: [] for a in APPLIANCES}, "hand": [], "plate": []}
    min_arr = min(o.arrival_tick for o in orders)
    max_arr = max(o.arrival_tick for o in orders)
    max_obs_end = max_arr
    for s_o, e_o in obs.get("chef", ()):
        if e_o > max_obs_end:
            max_obs_end = int(e_o)
    for app_obs in obs.get("cook", {}).values():
        for s_o, e_o in app_obs:
            if e_o > max_obs_end:
                max_obs_end = int(e_o)
    app_cook_sums: dict[str, int] = {a: 0 for a in APPLIANCES}
    for o in orders:
        for it in menu[o.recipe_id].ingredients:
            if it.cook is not None:
                app_cook_sums[it.cook] += int(rules[it.ingredient].cook_time) + DUR_SHORT
    max_app_seq = max(
        (app_cook_sums[a] // max(1, int(capacities[a])) for a in APPLIANCES),
        default=0,
    )
    hor = int(horizon) if horizon is not None else (max(max_arr, max_obs_end) + max(340, max_app_seq + 120))

    nodes: list[_Node] = []
    item_n: dict[tuple[int, int], dict[str, int]] = {}
    ord_n: dict[int, dict[str, int]] = {}
    for oi, o in enumerate(orders):
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d: dict[str, int] = {"collect": len(nodes)}
            nodes.append(_Node(len(nodes), oi, "collect", DUR_SHORT, ing=it.ingredient))
            if it.chop:
                d["chop"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "chop", DUR_LONG, ing=it.ingredient))
            if it.cook is not None:
                d["cook"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "cook", DUR_SHORT, ing=it.ingredient, app=it.cook))
                d["pickup"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "pickup", DUR_SHORT, ing=it.ingredient, app=it.cook))
            item_n[(oi, ji)] = d
        pl, sv = len(nodes), len(nodes) + 1
        nodes.append(_Node(pl, oi, "plate", DUR_LONG, rid=o.recipe_id))
        nodes.append(_Node(sv, oi, "serve", DUR_SHORT, oid=o.order_id))
        ord_n[oi] = {"plate": pl, "serve": sv}

    model = cp_model.CpModel()
    start = [model.NewIntVar(orders[nd.oi].arrival_tick, hor, f"s_{i}") for i, nd in enumerate(nodes)]
    end = [model.NewIntVar(orders[nd.oi].arrival_tick, hor, f"e_{i}") for i, nd in enumerate(nodes)]

    chef_ivs = []
    for i, nd in enumerate(nodes):
        model.Add(end[i] == start[i] + nd.dur)
        chef_ivs.append(model.NewFixedSizeIntervalVar(start[i], nd.dur, f"c_{i}"))
    for idx, (fs, fe) in enumerate(obs["chef"]):
        if fe > min_arr:
            chef_ivs.append(model.NewFixedSizeIntervalVar(fs, fe - fs, f"fc_{idx}"))
    model.AddNoOverlap(chef_ivs)

    cook_ivs: dict[str, list[Any]] = {app: [] for app in APPLIANCES}
    for app in APPLIANCES:
        for idx, (fs, fe) in enumerate(obs["cook"][app]):
            if fe > min_arr:
                cook_ivs[app].append(model.NewFixedSizeIntervalVar(fs, fe - fs, f"fk_{app}_{idx}"))

    hand_ivs: list[tuple[int, Any, bool, Any, Any]] = []
    fixed_hand_ivs: list[tuple[Any, bool, int, int]] = []
    for idx, (fs, fe, is_unp) in enumerate(obs["hand"]):
        if fe > min_arr:
            fixed_hand_ivs.append((model.NewFixedSizeIntervalVar(fs, fe - fs, f"fh_{idx}"), is_unp, fs, fe))
    fixed_plates = [(fs, fe) for (fs, fe) in obs["plate"] if fe > min_arr]

    sv_vars, spans, active_spans, ft_vars = [], [], [], []
    for oi, o in enumerate(orders):
        pl, sv = ord_n[oi]["plate"], ord_n[oi]["serve"]
        c_starts = [start[item_n[(oi, ji)]["collect"]] for ji in range(len(menu[o.recipe_id].ingredients))]
        ft = model.NewIntVar(o.arrival_tick, hor, f"ft_{oi}")
        model.AddMinEquality(ft, c_starts)
        ft_vars.append(ft)
        sv_vars.append(end[sv])
        sp = model.NewIntVar(0, hor, f"sp_{oi}")
        model.Add(sp == end[sv] - o.arrival_tick)
        if max_sojourn is not None:
            model.Add(sp <= int(max_sojourn))
        spans.append(sp)
        asp = model.NewIntVar(0, hor, f"asp_{oi}")
        model.Add(asp == end[sv] - ft)
        active_spans.append(asp)

        model.Add(start[sv] >= end[pl])
        dd = model.NewIntVar(DUR_SHORT, hor, f"dd_{oi}")
        model.Add(dd == end[sv] - end[pl])
        hand_ivs.append((oi, model.NewIntervalVar(end[pl], dd, end[sv], f"div_{oi}"), False, end[pl], end[sv]))

        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d = item_n[(oi, ji)]
            c_idx = d["collect"]
            last = c_idx
            if "chop" in d:
                model.Add(start[d["chop"]] >= end[c_idx])
                last = d["chop"]
            if "cook" in d:
                ck, pk = d["cook"], d["pickup"]
                model.Add(start[ck] >= end[last])
                ct, bw = rules[it.ingredient].cook_time, rules[it.ingredient].burn_window
                model.Add(start[pk] >= end[ck] + ct)
                model.Add(start[pk] <= end[ck] + ct + bw - 1)
                model.Add(start[pl] >= end[pk])
                sd = model.NewIntVar(ct + DUR_SHORT, ct + DUR_SHORT + bw - 1, f"sd_{oi}_{ji}")
                model.Add(sd == start[pk] - start[ck])
                cook_ivs[it.cook].append(model.NewIntervalVar(start[ck], sd, start[pk], f"siv_{oi}_{ji}"))
                h1d = model.NewIntVar(DUR_SHORT, hor, f"h1d_{oi}_{ji}")
                model.Add(h1d == end[ck] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], h1d, end[ck], f"h1_{oi}_{ji}"), True, start[c_idx], end[ck]))
                h2d = model.NewIntVar(DUR_SHORT, hor, f"h2d_{oi}_{ji}")
                model.Add(h2d == end[pl] - start[pk])
                hand_ivs.append((oi, model.NewIntervalVar(start[pk], h2d, end[pl], f"h2_{oi}_{ji}"), True, start[pk], end[pl]))
            else:
                model.Add(start[pl] >= end[last])
                hd = model.NewIntVar(DUR_SHORT, hor, f"hd_{oi}_{ji}")
                model.Add(hd == end[pl] - start[c_idx])
                hand_ivs.append((oi, model.NewIntervalVar(start[c_idx], hd, end[pl], f"h_{oi}_{ji}"), True, start[c_idx], end[pl]))

    for app, ivs in cook_ivs.items():
        if ivs:
            cap = capacities[app]
            if cap == 1:
                model.AddNoOverlap(ivs)
            else:
                model.AddCumulative(ivs, [1] * len(ivs), cap)

    if max_hands is not None:
        all_hand_ivs = [iv for _, iv, _, _, _ in hand_ivs] + [iv for iv, _, _, _ in fixed_hand_ivs]
        model.AddCumulative(all_hand_ivs, [1] * len(all_hand_ivs), max_hands)

    for oi in range(len(orders)):
        pl = ord_n[oi]["plate"]
        for o_other, iv_other, is_unp, s_o, e_o in hand_ivs:
            if not is_unp or o_other == oi:
                continue
            b = model.NewBoolVar(f"pe_{oi}_{iv_other.Name()}")
            model.Add(e_o <= start[pl]).OnlyEnforceIf(b)
            model.Add(s_o >= end[pl]).OnlyEnforceIf(b.Not())
        for idx, (_, is_unp, fs, fe) in enumerate(fixed_hand_ivs):
            if not is_unp:
                continue
            b = model.NewBoolVar(f"fpe_{oi}_{idx}")
            model.Add(fe <= start[pl]).OnlyEnforceIf(b)
            model.Add(fs >= end[pl]).OnlyEnforceIf(b.Not())

    for pidx, (pfs, pfe) in enumerate(fixed_plates):
        for _, iv_new, is_unp, s_n, e_n in hand_ivs:
            if not is_unp:
                continue
            b = model.NewBoolVar(f"fpn_{pidx}_{iv_new.Name()}")
            model.Add(e_n <= pfs).OnlyEnforceIf(b)
            model.Add(s_n >= pfe).OnlyEnforceIf(b.Not())

    ms = model.NewIntVar(0, hor, "makespan")
    model.AddMaxEquality(ms, sv_vars)
    max_sp = model.NewIntVar(0, hor, "max_sp")
    model.AddMaxEquality(max_sp, spans)
    model.Minimize(40 * max_sp + 10 * sum(spans) + 8 * sum(active_spans) + ms)

    solver = cp_model.CpSolver()
    solver.parameters.max_deterministic_time = time_limit_s
    solver.parameters.max_time_in_seconds = max(30.0, 5.0 * time_limit_s)
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = solver_seed
    st = solver.Solve(model)
    elapsed = time.perf_counter() - t0
    status = solver.StatusName(st)
    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"ok": False, "status": status, "solve_s": round(elapsed, 4)}

    s_vals = [int(solver.Value(v)) for v in start]
    e_vals = [int(solver.Value(v)) for v in end]

    per_order: list[dict[str, Any]] = []
    for oi, o in enumerate(orders):
        pl, sv = ord_n[oi]["plate"], ord_n[oi]["serve"]
        o_chef = [(s_vals[idx], e_vals[idx]) for idx, nd in enumerate(nodes) if nd.oi == oi]
        o_cook: dict[str, list[tuple[int, int]]] = {app: [] for app in APPLIANCES}
        o_hand: list[tuple[int, int, bool]] = [(e_vals[pl], e_vals[sv], False)]
        o_plate: list[tuple[int, int]] = [(s_vals[pl], e_vals[pl])]
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d = item_n[(oi, ji)]
            c_idx = d["collect"]
            if "cook" in d:
                ck, pk = d["cook"], d["pickup"]
                o_cook[it.cook].append((s_vals[ck], s_vals[pk]))
                o_hand.append((s_vals[c_idx], e_vals[ck], True))
                o_hand.append((s_vals[pk], e_vals[pl], True))
            else:
                o_hand.append((s_vals[c_idx], e_vals[pl], True))
        o_sched = list(_extract_timestamped_schedule(nodes, s_vals, e_vals, included_orders={oi}))
        per_order.append({
            "order": o,
            "ft": int(solver.Value(ft_vars[oi])),
            "sv": int(solver.Value(sv_vars[oi])),
            "chef": o_chef,
            "cook": o_cook,
            "hand": o_hand,
            "plate": o_plate,
            "sched": o_sched,
        })

    return {
        "ok": True,
        "status": status,
        "makespan": int(solver.Value(ms)),
        "per_order": per_order,
        "solve_s": round(elapsed, 4),
    }


def solve_bounded_wip_oracle(
    instance: KitchenInstance,
    max_wip: int,
    *,
    time_limit_s: float = 3.0,
    solver_seed: int = 42,
) -> dict[str, Any]:
    """Exact CP-SAT concurrency-bounded oracle maximizing on-time orders with <= max_wip in flight.

    Because this oracle has zero burn mistakes, zero hand-deadlock noise, and full visibility,
    its order completion rate isolates pure required concurrency: as level concurrency grows
    above `max_wip`, `oracle_wip_<max_wip>` order completion must strictly decrease.
    """
    _require_ortools()
    if int(max_wip) < 1:
        raise ValueError(f"max_wip must be >= 1, got {max_wip!r}")
    t0 = time.perf_counter()

    orders = list(instance.orders)
    menu = instance.menu
    rules = instance.ingredient_rules
    capacities = instance.capacities
    horizon = max(int(instance.horizon_tick) + 2, 10)

    nodes: list[_Node] = []
    item_n: dict[tuple[int, int], dict[str, int]] = {}
    ord_n: dict[int, dict[str, int]] = {}
    for oi, o in enumerate(orders):
        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d: dict[str, int] = {}
            d["collect"] = len(nodes)
            nodes.append(_Node(len(nodes), oi, "collect", DUR_SHORT, ing=it.ingredient))
            if it.chop:
                d["chop"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "chop", DUR_LONG, ing=it.ingredient))
            if it.cook is not None:
                d["cook"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "cook", DUR_SHORT, ing=it.ingredient, app=it.cook))
                d["pickup"] = len(nodes)
                nodes.append(_Node(len(nodes), oi, "pickup", DUR_SHORT, ing=it.ingredient, app=it.cook))
            item_n[(oi, ji)] = d
        pl = len(nodes)
        nodes.append(_Node(pl, oi, "plate", DUR_LONG, rid=o.recipe_id))
        sv = len(nodes)
        nodes.append(_Node(sv, oi, "serve", DUR_SHORT, oid=o.order_id))
        ord_n[oi] = {"plate": pl, "serve": sv}

    n_nodes = len(nodes)
    model = cp_model.CpModel()
    start = [model.NewIntVar(0, horizon, f"s_{i}") for i in range(n_nodes)]
    end = [model.NewIntVar(0, horizon, f"e_{i}") for i in range(n_nodes)]
    served_b = [model.NewBoolVar(f"srv_{oi}") for oi in range(len(orders))]

    chef_ivs = []
    for i, nd in enumerate(nodes):
        model.Add(end[i] == start[i] + nd.dur)
        chef_ivs.append(model.NewOptionalFixedSizeIntervalVar(start[i], nd.dur, served_b[nd.oi], f"c_{i}"))
    model.AddNoOverlap(chef_ivs)

    cook_ivs: dict[str, list[Any]] = {app: [] for app in APPLIANCES}
    hand_ivs: list[tuple[int, Any, bool]] = []
    wip_ivs = []

    for oi, o in enumerate(orders):
        pl, sv = ord_n[oi]["plate"], ord_n[oi]["serve"]
        pres = served_b[oi]
        collect_starts = []
        for ji, _ in enumerate(menu[o.recipe_id].ingredients):
            c_idx = item_n[(oi, ji)]["collect"]
            collect_starts.append(start[c_idx])
            if not instance.allow_speculative_preparation and o.arrival_tick > 0:
                model.Add(start[c_idx] >= o.arrival_tick).OnlyEnforceIf(pres)
        if not instance.allow_speculative_preparation and o.arrival_tick > 0:
            model.Add(start[pl] >= o.arrival_tick).OnlyEnforceIf(pres)
        if o.arrival_tick > 0:
            model.Add(start[sv] >= o.arrival_tick).OnlyEnforceIf(pres)

        ft = model.NewIntVar(0, horizon, f"ft_{oi}")
        model.AddMinEquality(ft, collect_starts)
        wd = model.NewIntVar(1, horizon, f"wd_{oi}")
        model.Add(wd == end[sv] - ft)
        wip_ivs.append(model.NewOptionalIntervalVar(ft, wd, end[sv], pres, f"wip_{oi}"))

        model.Add(start[sv] >= end[pl])
        model.Add(end[sv] <= o.deadline_tick).OnlyEnforceIf(pres)
        dd = model.NewIntVar(DUR_SHORT, horizon, f"dd_{oi}")
        model.Add(dd == end[sv] - end[pl])
        hand_ivs.append((oi, model.NewOptionalIntervalVar(end[pl], dd, end[sv], pres, f"div_{oi}"), False))

        for ji, it in enumerate(menu[o.recipe_id].ingredients):
            d = item_n[(oi, ji)]
            c_idx = d["collect"]
            last = c_idx
            if "chop" in d:
                model.Add(start[d["chop"]] >= end[c_idx])
                last = d["chop"]
            if "cook" in d:
                ck, pk = d["cook"], d["pickup"]
                model.Add(start[ck] >= end[last])
                ct = rules[it.ingredient].cook_time
                bw = rules[it.ingredient].burn_window
                model.Add(start[pk] >= end[ck] + ct)
                model.Add(start[pk] <= end[ck] + ct + bw - 1)
                model.Add(start[pl] >= end[pk])

                sd = model.NewIntVar(ct + DUR_SHORT, ct + DUR_SHORT + bw - 1, f"sd_{oi}_{ji}")
                model.Add(sd == start[pk] - start[ck])
                cook_ivs[it.cook].append(model.NewOptionalIntervalVar(start[ck], sd, start[pk], pres, f"siv_{oi}_{ji}"))

                h1d = model.NewIntVar(DUR_SHORT, horizon, f"h1d_{oi}_{ji}")
                model.Add(h1d == end[ck] - start[c_idx])
                hand_ivs.append((oi, model.NewOptionalIntervalVar(start[c_idx], h1d, end[ck], pres, f"h1_{oi}_{ji}"), True))

                h2d = model.NewIntVar(DUR_SHORT, horizon, f"h2d_{oi}_{ji}")
                model.Add(h2d == end[pl] - start[pk])
                hand_ivs.append((oi, model.NewOptionalIntervalVar(start[pk], h2d, end[pl], pres, f"h2_{oi}_{ji}"), True))
            else:
                model.Add(start[pl] >= end[last])
                hd = model.NewIntVar(DUR_SHORT, horizon, f"hd_{oi}_{ji}")
                model.Add(hd == end[pl] - start[c_idx])
                hand_ivs.append((oi, model.NewOptionalIntervalVar(start[c_idx], hd, end[pl], pres, f"h_{oi}_{ji}"), True))

    for app, ivs in cook_ivs.items():
        if ivs:
            cap = capacities[app]
            if cap == 1:
                model.AddNoOverlap(ivs)
            else:
                model.AddCumulative(ivs, [1] * len(ivs), cap)

    phys = instance.physics if isinstance(instance.physics, dict) else {}
    max_hands = phys.get("max_hands", MAX_HANDS)
    if max_hands is not None:
        model.AddCumulative([iv for _, iv, _ in hand_ivs], [1] * len(hand_ivs), max_hands)
    model.AddCumulative(wip_ivs, [1] * len(wip_ivs), int(max_wip))

    if len(orders) > 1:
        for oi in range(len(orders)):
            pl = ord_n[oi]["plate"]
            for o_other, iv_other, is_unplated in hand_ivs:
                if not is_unplated or o_other == oi:
                    continue
                b = model.NewBoolVar(f"pe_{oi}_{iv_other.Name()}")
                both = [served_b[oi], served_b[o_other]]
                model.Add(iv_other.EndExpr() <= start[pl]).OnlyEnforceIf(both + [b])
                model.Add(iv_other.StartExpr() >= end[pl]).OnlyEnforceIf(both + [b.Not()])

    model.Maximize(sum(served_b))

    solver = cp_model.CpSolver()
    solver.parameters.max_deterministic_time = time_limit_s
    solver.parameters.max_time_in_seconds = max(30.0, 5.0 * time_limit_s)
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = solver_seed
    st = solver.Solve(model)
    elapsed = time.perf_counter() - t0
    status = solver.StatusName(st)

    if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {
            "ok": False,
            "status": status,
            "max_wip": int(max_wip),
            "served": 0,
            "total": len(orders),
            "order_completion": 0.0,
            "served_order_ids": (),
            "schedule": (),
            "solve_s": round(elapsed, 4),
        }

    included = {oi for oi in range(len(orders)) if solver.Value(served_b[oi]) == 1}
    s_vals = [int(solver.Value(v)) for v in start]
    e_vals = [int(solver.Value(v)) for v in end]
    sched = _extract_timestamped_schedule(nodes, s_vals, e_vals, included_orders=included)
    served_ids = tuple(orders[oi].order_id for oi in sorted(included))
    return {
        "ok": True,
        "status": status,
        "max_wip": int(max_wip),
        "served": len(included),
        "total": len(orders),
        "order_completion": len(included) / len(orders) if orders else 0.0,
        "served_order_ids": served_ids,
        "schedule": sched,
        "solve_s": round(elapsed, 4),
    }
