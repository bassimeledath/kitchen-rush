"""Prepare, verify or explicitly resume one matched campaign with one spend ledger."""

import argparse
import hashlib
import json
import math
import os
import random
from collections import defaultdict
from itertools import combinations, pairwise
from pathlib import Path
from statistics import mean

from run_v4 import MODELS, ROOT

from kitchenrush.v4.adapters import OpenRouterToolAdapter, PolicyAdapter
from kitchenrush.v4.env import KitchenEnv
from kitchenrush.v4.generator import load_instance
from kitchenrush.v4.heuristics import SequentialPolicy
from kitchenrush.v4.matched import SCORED, SETTINGS, online_plan
from kitchenrush.v4.runner import SpendLedger, create_campaign, resume_campaign
from kitchenrush.v4.schema import (
    RC_BURNED_IN_TRANSIT,
    WAKE_PROTOCOL,
    ToolCall,
    max_actions_for_n,
    semantic_sha256,
)
from kitchenrush.v4.verify import validate_certified_instance, verify_campaign

ROSTER = ROOT / "docs/v4/matched-roster.json"


def read(path):
    return json.loads(path.read_text())


def source_digest():
    files = [
        Path(__file__),
        ROOT / "scripts/run_v4.py",
        *sorted((ROOT / "src/kitchenrush/v4").glob("*.py")),
    ]
    return semantic_sha256({f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in files})


def panel(bank: Path, count: int):
    """Check every hash, common parent, online game limits and clean plan before spending."""
    if count <= 0:
        raise ValueError("Need at least one kitchen")
    by_level = {level: read(bank / f"{level}.json")["instances"][:count] for level in SETTINGS}
    if any(len(rows) != count for rows in by_level.values()):
        raise ValueError("Bank too small")
    kitchens, labels, seeds = [], {}, set()
    for j in range(count):
        anchor = by_level["L4"][j]
        seed = anchor["seed"]
        if seed in seeds:
            raise ValueError("Duplicate family")
        seeds.add(seed)
        for level, rows in by_level.items():
            row = rows[j]
            k, v = load_instance(bank / "instances" / row["instance_id"])
            sha = anchor["instance_full_sha256"]
            if (
                not v
                or k.protocol != WAKE_PROTOCOL
                or row["level"] != level
                or k.seed != seed
                or row["seed"] != seed
                or row["parent_sha256"] != sha
                or row["instance_full_sha256"] != k.full_sha256
                or v["level"] != ("L8" if level == "L4" else level)
                or (level != "L4" and v["parent_validation"]["instance_full_sha256"] != sha)
                or validate_certified_instance(k, v)
            ):
                raise ValueError(f"Invalid matched family at position {j}, {level}")
            cap = max_actions_for_n(len(k.orders))
            env = KitchenEnv(k, early_stop=True, max_actions=cap, max_turns=cap)
            for batch in v["witness_batches"]:
                env.step_batch([ToolCall(**action) for action in batch])
            if not env.full_clear or env.burn_count or env.invalid_count:
                raise ValueError(f"No clean replay at position {j}, {level}")
            if level != "L0":
                online_plan(k)
            kitchens.append(k)
            labels[k.instance_id] = level
    return kitchens, labels


class BoundedAdapter(OpenRouterToolAdapter):
    """Reserve a whole context at the pinned route's highest recorded tier per request."""

    def __init__(self, key, tariff, **kwargs):
        from dataclasses import replace

        base = MODELS[key]
        if base.model_id != tariff["model_id"] or base.reasoning != {"effort": tariff["effort"]}:
            raise ValueError("Model configuration differs from the price snapshot")
        inp, out, read_rate, write = tariff["highest"]
        spec = replace(
            base,
            max_tokens=16384,
            route_order=(tariff["route"],),
            input_price_per_m=tariff["rates"][0],
            output_price_per_m=tariff["rates"][1],
        )
        self.reserve = (
            math.ceil(
                (tariff["context"] * (max(inp, read_rate) + write) + spec.max_tokens * out) / 1e4
            )
            / 100
        )
        self.price_limit = {"prompt": inp, "completion": out, "request": 0}
        super().__init__(
            spec,
            extra_metadata={"reserve_usd": self.reserve, "max_price": self.price_limit},
            **kwargs,
        )

    def build_params(self):
        params = super().build_params()
        params["provider"]["max_price"] = self.price_limit
        return params

    def estimate_payload_reserve_usd(self, wire_body_bytes):
        return self.reserve

    def min_turn_reserve_usd(self):
        return self.reserve


def adapters(prices):
    if prices["offline"]:
        return [PolicyAdapter(SequentialPolicy())]
    return [BoundedAdapter(key, t) for key, t in prices["models"].items()]


def prepare(args):
    if args.out.exists():
        raise FileExistsError(args.out)
    if not math.isfinite(args.budget) or args.budget < 0 or (args.offline and args.budget):
        raise ValueError("Use a nonnegative budget, zero for rehearsal")
    prices = read(args.roster)
    prices["offline"] = args.offline
    if not prices["models"]:
        raise ValueError("Empty roster")
    kitchens, labels = panel(args.bank, args.count)
    manifest = create_campaign(
        args.out,
        campaign_id=args.out.name,
        instances=kitchens,
        matched_levels=labels,
        adapters=adapters(prices),
        pricing_snapshot=prices,
        campaign_cap_usd=args.budget,
        source_hash=source_digest(),
        split="rehearsal" if args.offline else "evaluation",
        instances_root=args.bank / "instances",
    )
    print(
        "Prepared",
        len(manifest["planned_episodes"]),
        "episodes. Manifest SHA256",
        semantic_sha256(manifest),
    )


def resume(args):
    m = read(args.out / "manifest.json")
    prices = read(args.out / "pricing.json")
    if semantic_sha256(prices) != m["pricing_sha256"] or source_digest() != m["source_hash"]:
        raise ValueError("Pricing or code has changed")
    if not prices["offline"]:
        if args.approve_sha256 != semantic_sha256(m) or m["campaign_cap_usd"] <= 0:
            raise ValueError(
                "Live execution requires an explicitly selected manifest and positive cap"
            )
        # Refuse stale tariffs before any model requests.
        check_prices(prices)
    result = resume_campaign(
        args.out,
        instances_root=args.bank / "instances",
        adapters=adapters(prices),
        verbose=False,
        workers=args.workers,
    )
    print(result)


def check_prices(prices):
    import urllib.request

    for key, tariff in prices["models"].items():
        url = "https://openrouter.ai/api/v1/models/" + tariff["model_id"] + "/endpoints"
        with urllib.request.urlopen(url, timeout=20) as reply:
            items = json.load(reply)["data"]["endpoints"]
        route = next((x for x in items if x["tag"] == tariff["route"]), None)
        if (
            not route
            or route["context_length"] != tariff["context"]
            or not {"tools", "reasoning", "tool_choice"}.issubset(route["supported_parameters"])
        ):
            raise ValueError(f"Route changed for {key}")
        p = route["pricing"]
        if float(p.get("request", 0)) or (route.get("max_completion_tokens") or 16384) < 16384:
            raise ValueError(f"Unsupported request fee or output limit for {key}")
        for tier in [p, *p.get("overrides", [])]:
            for field, limit in zip(
                ("prompt", "completion", "input_cache_read", "input_cache_write"),
                tariff["highest"],
                strict=True,
            ):
                if float(tier.get(field, 0)) * 1e6 > limit + 1e-8:
                    raise ValueError(f"Price increase for {key} {field}")


def paired_difference(a, b):
    """Resample shared kitchen families, never individual orders or turns."""
    shared = sorted(a.keys() & b.keys())
    diffs = [a[key] - b[key] for key in shared]
    result = dict(n=len(shared), delta=mean(diffs) if diffs else None, ci95=None)
    if len(shared) >= 2:
        rng = random.Random(20261212)
        draws = sorted(sum(rng.choices(diffs, k=len(diffs))) / len(diffs) for _ in range(10000))
        result["ci95"] = [draws[249], draws[9749]]
    return result


def report(args):
    out = args.out
    m = read(out / "manifest.json")
    verification = verify_campaign(out, instances_root=args.bank / "instances", write_reports=False)
    valid = {r["episode_id"] for r in verification["reports"] if r["scorable"]}
    result = {
        "coverage": verification["counts"],
        "models": {},
        "offline": read(out / "pricing.json").get("offline", False),
    }
    data = defaultdict(dict)
    logs = defaultdict(list)
    per_family = {}
    for row in m["planned_episodes"]:
        name = row["episode_id"]
        if name not in valid:
            continue
        with (out / "episodes" / (name + ".jsonl")).open() as f:
            final = next(row for row in map(json.loads, f) if row["type"] == "final")
        key = row["model_setup_id"], row["matched_level"]
        data[key][row["parent_sha256"]] = final["served"] / row["N"]
        logs[key].append(final)
    for model in m["model_setups"]:
        cells = {}
        for level in SETTINGS:
            values = list(data[model, level].values())
            cells[level] = dict(
                n=len(values), mean=mean(values) if values else None, clears=values.count(1.0)
            )
            records = logs[model, level]
            cost = [r["cost_total"].get("reported_usd") for r in records]
            served = sum(r["served"] for r in records)
            calls = sum(r["tool_calls"] for r in records)
            # A failed pickup in transit is already counted as a burn in the event log.
            burns = sum(r["burns"] for r in records)
            invalids = sum(r["invalids"] for r in records)
            overlap = sum(r["reason_counts"].get(RC_BURNED_IN_TRANSIT, 0) for r in records)
            errors = burns + max(0, invalids - overlap)
            cells[level].update(
                usd_per_served=sum(cost) / served if served and None not in cost else None,
                burns=burns,
                invalids=invalids,
                burns_and_invalids_per_100=100 * errors / calls if calls else None,
                truncated_turns=sum(r["truncated_turns"] for r in records),
            )
        expected = {
            r["parent_sha256"] for r in m["planned_episodes"] if r["model_setup_id"] == model
        }
        shared = set.intersection(*(set(data[model, level]) for level in SCORED))
        per_family[model] = {k: mean(data[model, level][k] for level in SCORED) for k in shared}
        cells["score"] = mean(per_family[model].values()) if shared and shared == expected else None
        cells["adjacent_drops"] = {
            f"{a} minus {b}": paired_difference(data[model, a], data[model, b])
            for a, b in pairwise(SCORED)
        }
        result["models"][model] = cells
    result["paired_models"] = {
        f"{a} minus {b}": paired_difference(per_family[a], per_family[b])
        for a, b in combinations(sorted(per_family), 2)
    }
    ledger = SpendLedger(out / "spend.jsonl", m["campaign_cap_usd"])
    result.update(
        paid=ledger.settled_usd,
        uncertain=ledger.uncertain_usd,
        reserved=sum(ledger.reservations.values()),
    )
    print(json.dumps(result, indent=2))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "resume", "report"))
    parser.add_argument("--bank", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--roster", type=Path, default=ROSTER)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--budget", type=float, default=0)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--approve-sha256")
    args = parser.parse_args()
    if args.offline and args.command != "prepare":
        parser.error("The manifest determines offline mode after preparation")
    {"prepare": prepare, "resume": resume, "report": report}[args.command](args)


if __name__ == "__main__":
    main()
