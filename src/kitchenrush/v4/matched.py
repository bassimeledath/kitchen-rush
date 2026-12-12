"""Experimental matched levels. Only the parent uses the NKPR level equations."""

from dataclasses import replace
from typing import Any

from .env import KitchenEnv
from .exact_solver import replay_verify_witness
from .generator import (
    UnsupportedConfiguration,
    _run_causal_online_witness,
    generate_level_kitchen,
)
from .heuristics import SequentialPolicy
from .schema import (
    MAX_WAIT_SECONDS,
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
SETTINGS = {
    "L0": (8, 18),
    "L1": (8, 18),
    "L2": (16, 18),
    "L3": (16, 12),
    "L4": (16, 9),
    "L5": (16, 3),
}


SCORED = tuple(level for level in SETTINGS if level != "L0")


def serial_control(short: KitchenInstance) -> tuple[KitchenInstance, list[dict[str, Any]], int]:
    """Give the serial policy at least 36 s of margin using one common extension."""
    cap = max_actions_for_n(len(short.orders))

    def extend(seconds: int) -> KitchenInstance:
        return replace(
            short,
            horizon_tick=short.horizon_tick + seconds,
            orders=tuple(replace(o, deadline_tick=o.deadline_tick + seconds) for o in short.orders),
        )

    def schedule(k: KitchenInstance):
        env = KitchenEnv(k, early_stop=True, max_actions=cap, max_turns=cap)
        ctx = env.static_context()
        policy = SequentialPolicy()
        actions = []
        while not env.terminated:
            batch = policy.choose(ctx, env.dynamic_state())
            before = env.served_count
            env.step_batch(batch)
            actions.extend({"name": a.name, "arguments": a.arguments} for a in batch)
            if env.served_count != before:
                state = env.dynamic_state()
                if state["hands"] or any(slot["status"] != "FREE" for slot in state["slots"]):
                    raise ValueError("Serial schedule carried work between orders")
        if not env.full_clear or env.burn_count or env.invalid_count:
            raise ValueError("No clean serial schedule for this family")
        return {key: x.served_tick for key, x in env.orders.items()}, actions

    # Even a wait on every action cannot make these provisional deadlines bind.
    ticks, plan = schedule(extend(cap * MAX_WAIT_SECONDS))
    extension = 36 + max(0, max(ticks[o.order_id] - o.deadline_tick for o in short.orders))
    control = extend(extension)
    if schedule(control) != (ticks, plan):
        raise ValueError("Serial policy changed after setting deadlines")
    return control, plan, extension


def requested(parent: KitchenInstance, level: str, extension: int = 0) -> dict[str, Any]:
    n, pickup = SETTINGS[level]
    return {
        "N": n,
        "K": parent.K,
        "P": parent.P,
        "R": parent.R,
        "seed": parent.seed,
        "burn_window": pickup,
        "deadline_pad": 2 * pickup + extension,
    }


def derive(parent: KitchenInstance, level: str) -> KitchenInstance:
    """Keep parent P/R for provenance. Deadline = reference serve tick + 2 * pickup."""
    n, pickup = SETTINGS[level]
    if level == "L0":
        return serial_control(derive(parent, "L1"))[0]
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
    return from_parent(parent, certificate)


def from_parent(
    parent: KitchenInstance, certificate: dict[str, Any]
) -> dict[str, tuple[KitchenInstance, dict[str, Any]]]:
    """Derive variants without rerunning the parent solver or changing candidates."""
    if (
        certificate.get("level") != "L8"
        or certificate.get("instance_full_sha256") != parent.full_sha256
    ):
        raise ValueError("Expected an L8 parent with its original certificate")
    family = {}
    for level in SETTINGS:
        if level == "L5":
            # Identical hash means the immutable store must retain its original sidecar.
            family[level] = (parent, certificate)
            continue
        extension = 0
        if level == "L0":
            instance, actions, extension = serial_control(derive(parent, "L1"))
        else:
            instance = derive(parent, level)
            actions = (
                _short_plan(parent, instance) if level == "L1" else certificate["witness_actions"]
            )
        replay = replay_verify_witness(instance, [ToolCall(**a) for a in actions])
        if not replay["ok"]:
            raise UnsupportedConfiguration(f"Failed {level} replay for seed {parent.seed}", [])
        family[level] = (
            instance,
            {
                "certification": CERT,
                "instance_full_sha256": instance.full_sha256,
                "instance_id": instance.instance_id,
                "level": level,
                "parent": parent.to_dict(),
                "parent_validation": certificate,
                "requested": requested(parent, level, extension),
                "witness_actions": actions,
                "witness_batches": [[a] for a in actions],
                "witness_replay": replay,
            },
        )
    return family
