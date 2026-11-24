"""Verified/scorable-only metrics, Wilson 95% CIs, paired-seed bootstrap CIs, and Markdown reports."""

from __future__ import annotations

import math
import random
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from .schema import RC_BURNED_IN_TRANSIT


def wilson_ci95(k: int, n: int, z: float = 1.959963984540054) -> list[float] | None:
    if n <= 0:
        return None
    p = k / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)
    return [round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)]


def _percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    pos = (len(s) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def compute_cell_metrics(episodes: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute v4 metrics strictly over verified & scorable episodes (no zero-imputation: H5/M6 fix)."""
    scorable = [e for e in episodes if e.get("verified") and e.get("scorable")]
    n = len(scorable)
    if n == 0:
        return {"scorable": 0, "clears": 0, "clear_rate": None, "adapter_type": None}

    adapter_types = {e.get("adapter_type", "llm") for e in scorable}
    adapter_type = next(iter(adapter_types)) if len(adapter_types) == 1 else "mixed"

    clears = sum(1 for e in scorable if e.get("terminal") == "full_clear")
    served = sum(int(e["served_orders"]) for e in scorable)
    requested = sum(int(e["n_orders"]) for e in scorable)

    # Reliability without double-counting BURNED_IN_TRANSIT
    total_actions = sum(int(e["tool_calls"]) for e in scorable)
    total_burns = sum(int(e["burns"]) for e in scorable)
    reason_totals: dict[str, int] = defaultdict(int)
    for e in scorable:
        for rc, cnt in (e.get("reason_counts") or {}).items():
            reason_totals[rc] += int(cnt)
    burned_in_transit = reason_totals.get(RC_BURNED_IN_TRANSIT, 0)
    total_invalids = sum(int(e["invalids"]) for e in scorable)
    non_burn_invalids = max(0, total_invalids - burned_in_transit)

    # Token efficiency (aligned with index.py: require usage_complete AND non-null output_tokens)
    usage_ok = [e for e in scorable if e.get("usage_complete") and e.get("output_tokens") is not None]
    missing_usage = n - len(usage_ok)
    usage_cleared_orders = sum(int(e["n_orders"]) for e in usage_ok if e.get("terminal") == "full_clear")
    out_tok_sum = sum(int(e["output_tokens"]) for e in usage_ok)
    out_tok_per_cleared = (out_tok_sum / usage_cleared_orders) if usage_cleared_orders > 0 else None

    # Cost efficiency (aligned with index.py: require cost_complete AND non-null reported_usd)
    cost_ok = [e for e in scorable if e.get("cost_complete") and e.get("reported_usd") is not None]
    missing_cost = n - len(cost_ok)
    cost_cleared_orders = sum(int(e["n_orders"]) for e in cost_ok if e.get("terminal") == "full_clear")
    cost_served_orders = sum(int(e["served_orders"]) for e in cost_ok)
    usd_sum = sum(float(e["reported_usd"]) for e in cost_ok)
    usd_per_cleared = (usd_sum / cost_cleared_orders) if cost_cleared_orders > 0 else None
    usd_per_served = (usd_sum / cost_served_orders) if cost_served_orders > 0 else None

    return {
        "adapter_type": adapter_type,
        "scorable": n,
        "clears": clears,
        "clear_rate": clears / n,
        "clear_rate_ci95": wilson_ci95(clears, n),
        "served": served,
        "requested": requested,
        "order_completion": served / requested if requested else None,
        "out_tok_per_cleared_order": out_tok_per_cleared,
        "usage_complete_episodes": len(usage_ok),
        "missing_usage_episodes": missing_usage,
        "partial_usage": bool(missing_usage > 0 and usage_ok),
        "usd_per_cleared_order": usd_per_cleared,
        "usd_per_served_order": usd_per_served,
        "total_reported_usd": round(usd_sum, 6) if cost_ok else None,
        "cost_complete_episodes": len(cost_ok),
        "missing_cost_episodes": missing_cost,
        "partial_cost": bool(missing_cost > 0 and cost_ok),
        "invalids_per_100": (100.0 * total_invalids / total_actions) if total_actions else None,
        "burns_per_100": (100.0 * total_burns / total_actions) if total_actions else None,
        "combined_reliability_per_100": (100.0 * (non_burn_invalids + total_burns) / total_actions) if total_actions else None,
        "empty_turns": (empty_turns_tot := sum(int(e.get("empty_turns") or 0) for e in scorable)),
        "truncated_turns": (trunc_turns_tot := sum(int(e.get("truncated_turns") or 0) for e in scorable)),
        "empty_turns_per_100": (100.0 * empty_turns_tot / total_actions) if total_actions else None,
        "truncated_turns_per_100": (100.0 * trunc_turns_tot / total_actions) if total_actions else None,
        "reason_counts": dict(sorted(reason_totals.items())),
    }


def _dedup_by_instance(episodes: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map scorable episodes by instance_id; reject ambiguous duplicates (L3 fix)."""
    out: dict[str, dict[str, Any]] = {}
    for e in episodes:
        if not (e.get("verified") and e.get("scorable")):
            continue
        iid = e["instance_id"]
        if iid in out:
            raise ValueError(f"Duplicate scorable episode for instance_id={iid!r} in paired_bootstrap_delta")
        out[iid] = e
    return out


def paired_bootstrap_delta(
    episodes_a: list[dict[str, Any]],
    episodes_b: list[dict[str, Any]],
    *,
    reps: int = 4000,
    seed: int = 20261123,
) -> dict[str, Any]:
    """Paired-seed bootstrap CI on shared instance_ids (verified & scorable only)."""
    map_a = _dedup_by_instance(episodes_a)
    map_b = _dedup_by_instance(episodes_b)
    shared = sorted(set(map_a) & set(map_b))
    if not shared:
        return {"paired_instances": 0}
    pairs = [(map_a[iid], map_b[iid]) for iid in shared]

    ma = compute_cell_metrics([p[0] for p in pairs])
    mb = compute_cell_metrics([p[1] for p in pairs])
    point_clear = (ma["clear_rate"] - mb["clear_rate"]) if (ma["clear_rate"] is not None and mb["clear_rate"] is not None) else None
    point_comp = (ma["order_completion"] - mb["order_completion"]) if (ma["order_completion"] is not None and mb["order_completion"] is not None) else None

    rng = random.Random(seed)
    clear_deltas: list[float] = []
    comp_deltas: list[float] = []
    for _ in range(reps):
        sample = rng.choices(pairs, k=len(pairs))
        sa = compute_cell_metrics([p[0] for p in sample])
        sb = compute_cell_metrics([p[1] for p in sample])
        if sa["clear_rate"] is not None and sb["clear_rate"] is not None:
            clear_deltas.append(sa["clear_rate"] - sb["clear_rate"])
        if sa["order_completion"] is not None and sb["order_completion"] is not None:
            comp_deltas.append(sa["order_completion"] - sb["order_completion"])

    return {
        "paired_instances": len(pairs),
        "a_cleared_more": sum(1 for a, b in pairs if (a["terminal"] == "full_clear") and (b["terminal"] != "full_clear")),
        "b_cleared_more": sum(1 for a, b in pairs if (b["terminal"] == "full_clear") and (a["terminal"] != "full_clear")),
        "point_delta": {"clear_rate": point_clear, "order_completion": point_comp},
        "ci95": {
            "clear_rate": [_percentile(clear_deltas, 0.025), _percentile(clear_deltas, 0.975)] if clear_deltas else None,
            "order_completion": [_percentile(comp_deltas, 0.025), _percentile(comp_deltas, 0.975)] if comp_deltas else None,
        },
    }


def summarize_from_db(db_path: Path, planned_total: int | None = None) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        ep_rows = [dict(r) for r in conn.execute("SELECT * FROM episodes").fetchall()]
        rc_rows = conn.execute(
            "SELECT episode_id, reason_code, COUNT(*) AS cnt FROM actions WHERE reason_code IS NOT NULL GROUP BY episode_id, reason_code"
        ).fetchall()
    finally:
        conn.close()

    rc_by_ep: dict[str, dict[str, int]] = defaultdict(dict)
    for r in rc_rows:
        rc_by_ep[r["episode_id"]][r["reason_code"]] = int(r["cnt"])
    for e in ep_rows:
        e["reason_counts"] = rc_by_ep.get(e["episode_id"], {})

    digests_by_setup: dict[str, set[str]] = defaultdict(set)
    by_cell: dict[tuple[str, str, int, float, float, int], list[dict[str, Any]]] = defaultdict(list)
    for e in ep_rows:
        spec_flag = int(e.get("allow_speculative_preparation", 0))
        digest = str(e.get("model_meta_sha256") or "")
        digests_by_setup[e["model_setup"]].add(digest)
        by_cell[(e["model_setup"], digest, int(e["K"]), float(e["P"]), float(e["R"]), spec_flag)].append(e)

    cells = []
    for (model, digest, K, P, R, spec_flag), eps in sorted(
        by_cell.items(), key=lambda kv: (kv[0][5], kv[0][2], kv[0][3], kv[0][4], kv[0][0], kv[0][1])
    ):
        m = compute_cell_metrics(eps)
        label = f"{model} [{digest[:8]}]" if (len(digests_by_setup[model]) > 1 and digest) else model
        cells.append({
            "model_setup": label,
            "model_setup_raw": model,
            "model_meta_sha256": digest,
            "K": K,
            "P": P,
            "R": R,
            "allow_speculative_preparation": bool(spec_flag),
            **m,
        })

    primary_attempted = sum(1 for e in ep_rows if e.get("precommitted_primary", 1))
    eff_planned = planned_total if planned_total is not None else primary_attempted
    counts = {
        "planned": eff_planned,
        "attempted": len(ep_rows),
        "complete": sum(1 for e in ep_rows if e["complete"]),
        "verified": sum(1 for e in ep_rows if e["verified"]),
        "scorable": sum(1 for e in ep_rows if e["scorable"]),
        "excluded": sum(1 for e in ep_rows if not e["scorable"]),
        "missing": max(0, eff_planned - primary_attempted),
    }
    return {"counts": counts, "cells": cells}


def format_markdown_report(summary: dict[str, Any]) -> str:
    c = summary["counts"]
    lines = [
        f"**Coverage:** planned={c['planned']} | attempted={c['attempted']} | complete={c['complete']} | "
        f"verified={c['verified']} | scorable={c['scorable']} | excluded={c['excluded']} | missing={c['missing']}",
        "",
        "| (K, P, R) | Model / Policy | Clears (95% Wilson) | Ord Comp | Out Tok / Clr | USD / Clr | Rel / 100 | Miss Cost |",
        "| :---: | :--- | :---: | ---: | ---: | ---: | ---: | :-: |",
    ]
    for cell in summary["cells"]:
        kpr = f"({cell['K']}, {cell['P']:.2f}, {cell['R']:.2f})" + (" [spec]" if cell.get("allow_speculative_preparation") else "")
        n = cell["scorable"]
        if n == 0:
            lines.append(f"| {kpr} | `{cell['model_setup']}` | 0/0 | — | — | — | — | — |")
            continue
        ci = cell.get("clear_rate_ci95")
        ci_s = f"[{100*ci[0]:.0f}%, {100*ci[1]:.0f}%]" if ci else "—"
        clr_s = f"{cell['clears']}/{n} ({100*cell['clear_rate']:.0f}% {ci_s})"
        comp_s = f"{100*cell['order_completion']:.1f}%" if cell["order_completion"] is not None else "—"
        is_policy = cell.get("adapter_type") == "policy"

        # M6 & L4 fixes: zero-API policies always show "n/a" (even on 0 clears); LLMs distinguish "no clear" vs "missing cost"
        if is_policy:
            tok_s = "n/a"
            usd_s = "n/a"
        elif cell["clears"] == 0:
            tok_s = "no clear"
            usd_s = "no clear"
        else:
            tok_star = "*" if cell.get("partial_usage") else ""
            usd_star = "*" if cell.get("partial_cost") else ""
            tok_s = f"{cell['out_tok_per_cleared_order']:,.0f}{tok_star}" if cell["out_tok_per_cleared_order"] is not None else "missing usage"
            usd_s = f"${cell['usd_per_cleared_order']:.4f}{usd_star}" if cell["usd_per_cleared_order"] is not None else "missing cost"

        rel_val = cell.get("combined_reliability_per_100")
        rel_s = f"{rel_val:.1f}" if rel_val is not None else "—"
        miss_s = "—" if is_policy else str(cell["missing_cost_episodes"])
        lines.append(f"| {kpr} | `{cell['model_setup']}` | {clr_s} | {comp_s} | {tok_s} | {usd_s} | {rel_s} | {miss_s} |")
    return "\n".join(lines)
