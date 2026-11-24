#!/usr/bin/env python3
"""Kitchen Rush v4 CLI: build certified K/P/R banks, run offline baselines, verify, index, and report."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchenrush.v4.adapters import PolicyAdapter  # noqa: E402
from kitchenrush.v4.env import KitchenEnv  # noqa: E402
from kitchenrush.v4.generator import (  # noqa: E402
    generate_kitchen,
    load_instance,
    save_instance,
)
from kitchenrush.v4.heuristics import OfflineWitnessPolicy, ReferencePolicy, make_online_policy  # noqa: E402
from kitchenrush.v4.index import build_index  # noqa: E402
from kitchenrush.v4.metrics import format_markdown_report, summarize_from_db  # noqa: E402
from kitchenrush.v4.replay import export_v4_replay  # noqa: E402
from kitchenrush.v4.runner import create_campaign, resume_campaign  # noqa: E402
from kitchenrush.v4.schema import LEVEL_PRESETS, ToolCall  # noqa: E402
from kitchenrush.v4.verify import verify_campaign  # noqa: E402


def _witness_router_key(
    menu_json: dict[str, Any],
    capacities: dict[str, int],
    ingredient_rules: dict[str, Any],
    t0_orders: list[tuple[str, str, int]],
) -> str:
    return json.dumps(
        {
            "menu": menu_json,
            "capacities": capacities,
            "ingredient_rules": ingredient_rules,
            "t0_orders": sorted(t0_orders),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


class _InstanceWitnessRouter(ReferencePolicy):
    """Per-instance clairvoyant witness wrapper for multi-instance offline baseline campaigns (M9 & H5 fixes)."""

    name = "policy:offline_witness_clairvoyant"
    clairvoyant = True

    def __init__(self, witness_by_sig: dict[str, list[list[ToolCall]]]) -> None:
        self._by_sig = witness_by_sig
        self._inner: OfflineWitnessPolicy | None = None

    def reset(self) -> None:
        self._inner = None

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        if self._inner is None:
            t0_orders = [(o["order_id"], o["recipe_id"], int(o["deadline_tick"])) for o in dyn.get("orders", [])]
            key = _witness_router_key(
                static_ctx["menu"],
                static_ctx["appliance_slots"],
                static_ctx["ingredient_rules"],
                t0_orders,
            )
            self._inner = OfflineWitnessPolicy(self._by_sig[key])
        return self._inner.choose(static_ctx, dyn)


def cmd_build_bank(args: argparse.Namespace) -> None:
    inst_root = Path(args.instances_dir)
    levels = [x.strip() for x in args.levels.split(",") if x.strip()]
    if len(levels) != len(set(levels)):
        raise SystemExit(f"Duplicate levels in --levels: {levels}")
    level_order = list(LEVEL_PRESETS.keys())
    bank_entries = []
    for lname in levels:
        if lname not in LEVEL_PRESETS:
            raise SystemExit(f"Unknown level {lname!r}; available: {sorted(LEVEL_PRESETS)}")
        spec = LEVEL_PRESETS[lname]
        K, P, R = int(spec["K"]), float(spec["P"]), float(spec["R"])
        # Non-overlapping stride of 10,000 per level prevents L5/L6 seed collisions (M9 fix)
        level_stride = (level_order.index(lname) + 1) * 10000
        print(f"Generating {args.seeds_per_level} certified instances for {lname} (K={K}, P={P}, R={R})...")
        for i in range(args.seeds_per_level):
            seed = args.start_seed + level_stride + i
            inst, val = generate_kitchen(K, P, R, seed)
            save_instance(inst_root, inst, val)
            bank_entries.append({
                "level": lname,
                "instance_id": inst.instance_id,
                "instance_full_sha256": inst.full_sha256,
                "K": K,
                "P": P,
                "R": R,
                "seed": seed,
            })
    out = Path(args.bank)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"levels": levels, "instances": bank_entries}, indent=2) + "\n", encoding="utf-8")
    print(f"Saved {len(bank_entries)} certified instances to {out} (store: {inst_root})")


def cmd_run_baselines(args: argparse.Namespace) -> None:
    bank = json.loads(Path(args.bank).read_text(encoding="utf-8"))
    inst_root = Path(args.instances_dir)
    cdir = Path(args.campaign_dir)
    loaded = [load_instance(inst_root / e["instance_id"]) for e in bank["instances"]]
    instances = [inst for inst, _ in loaded]

    policy_names = [x.strip() for x in args.policies.split(",") if x.strip()]
    adapters: list[PolicyAdapter] = []
    for name in policy_names:
        if name in ("offline_witness", "policy:offline_witness_clairvoyant"):
            by_sig: dict[str, list[list[ToolCall]]] = {}
            for inst, val in loaded:
                assert val is not None
                # C3 fix: derive static_ctx directly from KitchenEnv(inst).static_context() so writer & reader keys match 100%
                ctx = KitchenEnv(inst).static_context()
                t0_orders = [(o.order_id, o.recipe_id, o.deadline_tick) for o in inst.orders if o.arrival_tick == 0]
                key = _witness_router_key(ctx["menu"], ctx["appliance_slots"], ctx["ingredient_rules"], t0_orders)
                batches = [
                    [ToolCall(c["name"], dict(c["arguments"])) for c in b]
                    for b in val["witness_batches"]
                ]
                if key in by_sig and by_sig[key] != batches:
                    raise ValueError(f"Witness router key collision for instance {inst.instance_id}")
                by_sig[key] = batches
            adapters.append(PolicyAdapter(_InstanceWitnessRouter(by_sig)))
        else:
            adapters.append(PolicyAdapter(make_online_policy(name)))

    manifest_path = cdir / "manifest.json"
    if not manifest_path.exists():
        manifest = create_campaign(
            cdir,
            campaign_id=args.campaign_id,
            instances=instances,
            adapters=adapters,
            campaign_cap_usd=0.0,
            instances_root=inst_root,
        )
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    resume_campaign(cdir, instances_root=inst_root, adapters=adapters, verbose=True)

    # Write per-campaign SQLite index so sibling campaigns are never overwritten (M9 fix)
    db_path = cdir / "index.sqlite"
    build_index([cdir], inst_root, db_path)
    summary = summarize_from_db(db_path, planned_total=len(manifest.get("planned_episodes", [])))
    md = format_markdown_report(summary)
    (cdir / "REPORT.md").write_text(md + "\n", encoding="utf-8")
    print("\n" + md)


def cmd_verify(args: argparse.Namespace) -> None:
    res = verify_campaign(Path(args.campaign_dir), instances_root=Path(args.instances_dir))
    print(json.dumps(res["counts"], indent=2))
    failed = [r for r in res["reports"] if not r["verified"]]
    if failed:
        for r in failed:
            print(f"FAILED {r['episode_id']}: {r['errors']}")
    if failed or res["counts"]["missing"] > 0:
        raise SystemExit(1)


def cmd_index(args: argparse.Namespace) -> None:
    cdirs = [Path(p) for p in args.campaign_dirs.split(",") if p.strip()]
    db = build_index(cdirs, Path(args.instances_dir), Path(args.db))
    print(f"Rebuilt disposable SQLite index at {db}")


def cmd_report(args: argparse.Namespace) -> None:
    db_path = Path(args.db)
    planned_total: int | None = None
    manifest_path = Path(args.manifest) if getattr(args, "manifest", None) else (db_path.parent / "manifest.json")
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        planned_total = len(manifest.get("planned_episodes", []))
    summary = summarize_from_db(db_path, planned_total=planned_total)
    print(format_markdown_report(summary))


def cmd_export_replay(args: argparse.Namespace) -> None:
    out = export_v4_replay(Path(args.episode), Path(args.out))
    print(f"Exported replay to {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Kitchen Rush v4 K/P/R benchmark CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("build-bank")
    pb.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pb.add_argument("--bank", default=str(ROOT / "runs/v4/bank_l1_l6.json"))
    pb.add_argument("--levels", default="L1,L2,L3,L4,L5,L6")
    pb.add_argument("--seeds-per-level", type=int, default=5)
    pb.add_argument("--start-seed", type=int, default=40000)
    pb.set_defaults(func=cmd_build_bank)

    pr = sub.add_parser("run-baselines")
    pr.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pr.add_argument("--bank", default=str(ROOT / "runs/v4/bank_l1_l6.json"))
    pr.add_argument("--campaign-dir", default=str(ROOT / "runs/v4/baselines_l1_l6"))
    pr.add_argument("--campaign-id", default="baselines_l1_l6")
    pr.add_argument("--policies", default="sequential,greedy_overlap,edd,min_slack,smart_online,offline_witness")
    pr.set_defaults(func=cmd_run_baselines)

    pv = sub.add_parser("verify")
    pv.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pv.add_argument("--campaign-dir", required=True)
    pv.set_defaults(func=cmd_verify)

    pi = sub.add_parser("index")
    pi.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pi.add_argument("--campaign-dirs", required=True)
    pi.add_argument("--db", default=str(ROOT / "runs/v4/index.sqlite"))
    pi.set_defaults(func=cmd_index)

    prep = sub.add_parser("report")
    prep.add_argument("--db", default=str(ROOT / "runs/v4/index.sqlite"))
    prep.add_argument("--manifest", default=None, help="Optional manifest.json for planned/missing episode coverage")
    prep.set_defaults(func=cmd_report)

    pe = sub.add_parser("export-replay")
    pe.add_argument("--episode", required=True)
    pe.add_argument("--out", required=True)
    pe.set_defaults(func=cmd_export_replay)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
