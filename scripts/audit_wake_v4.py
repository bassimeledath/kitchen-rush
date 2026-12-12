"""Verify the matched bank offline and isolate pickup and delivery pressure in scripts."""

import argparse
import json
from collections import defaultdict
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from statistics import mean

from matched_campaign import SCORED, SETTINGS, paired_difference, panel

from kitchenrush.v4.env import KitchenEnv
from kitchenrush.v4.exact_solver import replay_verify_witness
from kitchenrush.v4.generator import load_instance
from kitchenrush.v4.heuristics import make_online_policy
from kitchenrush.v4.schema import ToolCall, max_actions_for_n, semantic_sha256

POLICIES = ("smart_online", "edd", "smart_triage")


def scripted(kitchen):
    cap = max_actions_for_n(len(kitchen.orders))
    scores = []
    for name in POLICIES:
        policy = make_online_policy(name)
        policy.reset()
        env = KitchenEnv(kitchen, early_stop=True, max_actions=cap, max_turns=cap)
        ctx = env.static_context()
        while not env.terminated:
            env.step_batch(policy.choose(ctx, env.dynamic_state()))
        scores.append(env.served_count / len(kitchen.orders))
    return mean(scores)


def audit(bank, count):
    kitchens, labels = panel(bank, count)
    scores = defaultdict(dict)
    serial_floor, horizons = [], []
    for i in range(count):
        group = kitchens[i * len(SETTINGS) : (i + 1) * len(SETTINGS)]
        by_level = {labels[k.instance_id]: k for k in group}
        short, loose, tight = (by_level[lvl] for lvl in ("L1", "L2", "L4"))
        serial_floor.append(
            sum(
                max(
                    short.ingredient_rules[item.ingredient].cook_time
                    for item in short.menu[order.recipe_id].ingredients
                    if item.cook
                )
                for order in short.orders
            )
        )
        horizons.append(short.horizon_tick)
        _, cert = load_instance(bank / "instances" / tight.instance_id)
        plan = [ToolCall(**action) for action in cert["witness_actions"]]
        for a, b, seconds in (("L2", "L3", 19), ("L3", "L4", 7)):
            delayed = [*plan[:-1], ToolCall("wait", {"seconds": seconds}), plan[-1]]
            if not replay_verify_witness(by_level[a], delayed)["ok"] or replay_verify_witness(
                by_level[b], delayed
            )["ok"]:
                raise ValueError(f"Missing strict inclusion witness for {i}, {a} and {b}")

        # Cross the endpoint margins in memory only. Neither hybrid is a scored setting.
        for label, pickup, delivery in (
            ("pickup_only", tight, loose),
            ("delivery_only", loose, tight),
        ):
            hybrid = replace(pickup, orders=delivery.orders, horizon_tick=delivery.horizon_tick)
            if not replay_verify_witness(hybrid, plan)["ok"]:
                raise ValueError(f"Parent plan failed on {i}, {label}")
            by_level[label] = hybrid
        for label, k in by_level.items():
            scores[label][i] = scripted(k)
    contrasts = [
        *pairwise(SCORED),
        ("L2", "pickup_only"),
        ("L2", "delivery_only"),
        ("pickup_only", "L4"),
        ("delivery_only", "L4"),
    ]
    return {
        "panel_sha256": semantic_sha256([k.full_sha256 for k in kitchens]),
        "min_serial_seconds_L1": min(serial_floor),
        "max_horizon_L1": max(horizons),
        "policies": POLICIES,
        "means": {name: mean(values.values()) for name, values in scores.items()},
        "differences": {
            f"{a} minus {b}": paired_difference(scores[a], scores[b]) for a, b in contrasts
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--count", type=int, default=20)
    args = parser.parse_args()
    print(json.dumps(audit(args.bank, args.count), indent=2))
