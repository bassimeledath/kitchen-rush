"""Experimental matched levels. Only the parent uses the NKPR level equations."""

from dataclasses import replace
from typing import Any

from .exact_solver import replay_verify_witness
from .generator import (
    UnsupportedConfiguration,
    _run_causal_online_witness,
    generate_level_kitchen,
)
from .schema import (
    NKPR_COOK_MAX_TICKS,
    NKPR_COOK_MIN_TICKS,
    KitchenInstance,
    ToolCall,
    frozen_physics_dict,
    max_actions_for_n,
    wave_cadence_for_p,
)

CERT = "MATCHED_L8_V1"
# (number of retained orders, pickup tolerance in seconds)
SETTINGS = {"L1": (8, 18), "L2": (16, 18), "L3": (16, 12), "L4": (16, 9), "L5": (16, 3)}


def requested(parent: KitchenInstance, level: str) -> dict[str, Any]:
    n, pickup = SETTINGS[level]
    return {
        "N": n,
        "K": parent.K,
        "P": parent.P,
        "R": parent.R,
        "seed": parent.seed,
        "burn_window": pickup,
        "deadline_pad": 2 * pickup,
    }


def derive(parent: KitchenInstance, level: str) -> KitchenInstance:
    """Keep parent P/R for provenance. Deadline = reference serve tick + 2 * pickup."""
    n, pickup = SETTINGS[level]
    if level == "L5":
        return parent
    orders = tuple(
        replace(o, deadline_tick=o.deadline_tick - 6 + 2 * pickup) for o in parent.orders[:n]
    )
    return replace(
        parent,
        orders=orders,
        horizon_tick=max(o.deadline_tick for o in orders),
        ingredient_rules={
            name: replace(rule, burn_window=pickup) if rule.appliance else rule
            for name, rule in parent.ingredient_rules.items()
        },
        physics=frozen_physics_dict(
            allow_speculative_preparation=False,
            cook_min_ticks=NKPR_COOK_MIN_TICKS,
            cook_max_ticks=NKPR_COOK_MAX_TICKS,
            burn_window_ticks=pickup,
        ),
    )


def _short_plan(parent: KitchenInstance, short: KitchenInstance) -> list[dict[str, Any]]:
    # Later orders can arrive before earlier ones finish. Truncating the plan is unsafe.
    prefix = replace(parent, orders=parent.orders[:8])
    for kitchen, visible in ((prefix, False), (short, True)):
        solution = _run_causal_online_witness(
            kitchen,
            (4, 4),
            wave_cadence_for_p(parent.P),
            max_actions_for_n(8),
            P_f=parent.P,
            use_visible_deadlines=visible,
        )
        if solution["ok"]:
            calls = solution["witness_actions"]
            if replay_verify_witness(short, calls)["ok"]:
                return [{"name": c.name, "arguments": c.arguments} for c in calls]
    raise UnsupportedConfiguration(f"No verified short schedule for seed {parent.seed}", [])


def generate_matched_family(seed: int) -> dict[str, tuple[KitchenInstance, dict[str, Any]]]:
    """Build the entire family from one accepted candidate or fail the seed as a unit."""
    parent, certificate = generate_level_kitchen(8, seed)
    family = {}
    for level in SETTINGS:
        if level == "L5":
            # Identical hash means the immutable store must retain its original sidecar.
            family[level] = (parent, certificate)
            continue
        instance = derive(parent, level)
        actions = _short_plan(parent, instance) if level == "L1" else certificate["witness_actions"]
        replay = replay_verify_witness(instance, [ToolCall(**a) for a in actions])
        if not replay["ok"]:
            raise UnsupportedConfiguration(f"Failed {level} replay for seed {seed}", [])
        family[level] = (
            instance,
            {
                "certification": CERT,
                "instance_full_sha256": instance.full_sha256,
                "instance_id": instance.instance_id,
                "level": level,
                "parent": parent.to_dict(),
                "parent_validation": certificate,
                "requested": requested(parent, level),
                "witness_actions": actions,
                "witness_batches": [[a] for a in actions],
                "witness_replay": replay,
            },
        )
    return family
