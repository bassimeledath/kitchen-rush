"""Recompute paired differences from the development CSV, optionally rerunning the policies."""

import argparse
import csv
import random
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchenrush.v4.env import KitchenEnv  # noqa: E402
from kitchenrush.v4.generator import load_instance  # noqa: E402
from kitchenrush.v4.heuristics import make_online_policy  # noqa: E402
from kitchenrush.v4.schema import max_actions_for_n  # noqa: E402
from kitchenrush.v4.verify import validate_certified_instance  # noqa: E402

# Historical five-level calibration CSV, predating the wake protocol.
SETTINGS = {"L1": (8, 18), "L2": (16, 18), "L3": (16, 12), "L4": (16, 9), "L5": (16, 3)}
SCORED = tuple(SETTINGS)
POLICIES = ("smart_online", "edd", "smart_triage")


def replay(root: Path, row: dict[str, str]) -> None:
    sha = row["instance_sha256"]
    instance, cert = load_instance(root / sha[:16])
    if instance.full_sha256 != sha or not cert or validate_certified_instance(instance, cert):
        raise ValueError(f"Unverified instance {sha}")
    expected = "L8" if row["level"] == "L5" else row["level"]
    if cert["level"] != expected or instance.seed != int(row["seed"]):
        raise ValueError(f"Incorrect label for {sha}")
    cap = max_actions_for_n(len(instance.orders))
    for name in POLICIES:
        policy = make_online_policy(name)
        policy.reset()
        env = KitchenEnv(instance, max_actions=cap, max_turns=cap)
        ctx = env.static_context()
        while not env.terminated:
            env.step_batch(policy.choose(ctx, env.dynamic_state()))
        if env.served_count != int(row[name]):
            raise ValueError(f"Served count mismatch for {name} on {sha}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instances-dir", type=Path, help="Replay all 900 scripted episodes")
    args = parser.parse_args()
    scores = defaultdict(dict)
    with (ROOT / "docs/v4/matched-scripted.csv").open() as f:
        for row in csv.DictReader(f):
            s, level, n = int(row["seed"]), row["level"], int(row["orders"])
            if n != SETTINGS[level][0] or level in scores[s]:
                raise ValueError(f"Bad order count or duplicate {s} {level}")
            if args.instances_dir:
                replay(args.instances_dir, row)
            scores[s][level] = [int(row[p]) / n for p in POLICIES]
    if set(scores) != set(range(112001, 112061)) or any(
        set(v) != set(SCORED) for v in scores.values()
    ):
        raise ValueError("Incomplete calibration panel")
    for level in SCORED:
        values = [v[level] for v in scores.values()]
        print(
            level,
            "mean %",
            round(100 * mean(map(mean, values)), 2),
            "policy %",
            [round(100 * mean(c), 2) for c in zip(*values, strict=True)],
            "clears",
            sum(r.count(1) for r in values),
        )
    levels = list(SCORED)
    for a, b in zip(levels[:-1], levels[1:], strict=True):
        # Average the three policies within each seed, then sample whole paired kitchens.
        drops = [100 * (mean(row[a]) - mean(row[b])) for row in scores.values()]
        rng = random.Random(1363)
        boot = sorted(sum(rng.choices(drops, k=len(drops))) / len(drops) for _ in range(10000))
        print(
            a,
            b,
            "drop pp and paired 95% interval",
            round(mean(drops), 2),
            round(boot[250], 2),
            round(boot[9749], 2),
            "reversals",
            sum(x < 0 for x in drops),
        )


if __name__ == "__main__":
    main()
