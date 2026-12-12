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

from kitchenrush.v4.adapters import (  # noqa: E402
    DEFAULT_MAX_TOKENS,
    DEFAULT_REQUEST_TIMEOUT_S,
    ModelSpec,
    OpenRouterToolAdapter,
    PolicyAdapter,
)
from kitchenrush.v4.env import KitchenEnv  # noqa: E402
from kitchenrush.v4.generator import (  # noqa: E402
    _atomic_write_text,
    generate_kitchen,
    generate_level_kitchen,
    load_instance,
    save_instance,
)
from kitchenrush.v4.heuristics import (  # noqa: E402
    BoundedWIPOraclePolicy,
    OfflineWitnessPolicy,
    ReferencePolicy,
    make_online_policy,
)
from kitchenrush.v4.index import build_index  # noqa: E402
from kitchenrush.v4.matched import SETTINGS, generate_matched_family  # noqa: E402
from kitchenrush.v4.metrics import format_markdown_report, summarize_from_db  # noqa: E402
from kitchenrush.v4.replay import export_v4_replay  # noqa: E402
from kitchenrush.v4.runner import create_campaign, resume_campaign  # noqa: E402
from kitchenrush.v4.schema import ToolCall, burn_window_for_p, nkpr_for_level, parse_level_number  # noqa: E402
from kitchenrush.v4.verify import validate_certified_instance, verify_campaign  # noqa: E402


def _spec(key: str, model_id: str, tier: str, inp: float, out: float, effort: str) -> ModelSpec:
    return ModelSpec(
        key=key,
        model_id=model_id,
        tier=tier,
        input_price_per_m=inp,
        output_price_per_m=out,
        max_tokens=DEFAULT_MAX_TOKENS,
        reasoning={"effort": effort},
        temperature=None,
    )


# Verified OpenRouter model roster & list pricing from PR #4 (v3.2 Phase 1 Pilot)
MODELS: dict[str, ModelSpec] = {
    # --- Budget / Small ---
    "gpt-6-luna-low": _spec("gpt-6-luna-low", "openai/gpt-6-luna", "small", 0.10, 0.50, "low"),
    "claude-haiku-5.5-low": _spec("claude-haiku-5.5-low", "anthropic/claude-haiku-5.5", "small", 0.10, 0.50, "low"),
    "claude-haiku-5.5-medium": _spec("claude-haiku-5.5-medium", "anthropic/claude-haiku-5.5", "small", 0.10, 0.50, "medium"),
    "gemini-3.5-flash-lite-low": _spec("gemini-3.5-flash-lite-low", "google/gemini-3.5-flash-lite", "small", 0.30, 2.50, "low"),
    "gemini-3.8-flash-low": _spec("gemini-3.8-flash-low", "google/gemini-3.8-flash", "small", 0.825, 4.125, "low"),
    "gemini-3.8-flash-medium": _spec("gemini-3.8-flash-medium", "google/gemini-3.8-flash", "medium", 0.825, 4.125, "medium"),
    "deepseek-v4.1-flash-low": _spec("deepseek-v4.1-flash-low", "deepseek/deepseek-v4.1-flash", "small", 0.05, 0.20, "low"),
    "nemotron-3.5-super-vl-low": _spec("nemotron-3.5-super-vl-low", "nvidia/nemotron-3.5-super-vl", "small", 0.15, 0.47, "low"),
    # --- Mid / Workhorse ---
    "gpt-6.1-terra-low": _spec("gpt-6.1-terra-low", "openai/gpt-6.1-terra", "medium", 1.00, 5.00, "low"),
    "gpt-6.1-terra-medium": _spec("gpt-6.1-terra-medium", "openai/gpt-6.1-terra", "medium", 1.00, 5.00, "medium"),
    "claude-sonnet-5.5-low": _spec("claude-sonnet-5.5-low", "anthropic/claude-sonnet-5.5", "medium", 2.00, 10.00, "low"),
    "claude-sonnet-5.5-medium": _spec("claude-sonnet-5.5-medium", "anthropic/claude-sonnet-5.5", "medium", 2.00, 10.00, "medium"),
    "claude-sonnet-5.5-high": _spec("claude-sonnet-5.5-high", "anthropic/claude-sonnet-5.5", "medium", 2.00, 10.00, "high"),
    "gemini-4-hydrogen-low": _spec("gemini-4-hydrogen-low", "google/gemini-4-hydrogen", "medium", 1.50, 7.50, "low"),
    "gemini-4-hydrogen-medium": _spec("gemini-4-hydrogen-medium", "google/gemini-4-hydrogen", "medium", 1.50, 7.50, "medium"),
    "deepseek-v4-pro-medium": _spec("deepseek-v4-pro-medium", "deepseek/deepseek-v4-pro-0813", "medium", 1.32, 3.96, "medium"),
    "qwen4-max-medium": _spec("qwen4-max-medium", "qwen/qwen4-max", "medium", 1.425, 4.275, "medium"),
    # --- Frontier ---
    "gpt-6.1-sol-low": _spec("gpt-6.1-sol-low", "openai/gpt-6.1-sol", "frontier", 2.00, 10.00, "low"),
    "gpt-6.1-sol-medium": _spec("gpt-6.1-sol-medium", "openai/gpt-6.1-sol", "frontier", 2.00, 10.00, "medium"),
    "gpt-6.1-sol-high": _spec("gpt-6.1-sol-high", "openai/gpt-6.1-sol", "frontier", 2.00, 10.00, "high"),
    "gpt-6.2-sol-low": _spec("gpt-6.2-sol-low", "openai/gpt-6.2-sol", "frontier", 2.00, 10.00, "low"),
    "gpt-6.2-sol-medium": _spec("gpt-6.2-sol-medium", "openai/gpt-6.2-sol", "frontier", 2.00, 10.00, "medium"),
    "gpt-6.2-sol-high": _spec("gpt-6.2-sol-high", "openai/gpt-6.2-sol", "frontier", 2.00, 10.00, "high"),
    "claude-opus-5.5-low": _spec("claude-opus-5.5-low", "anthropic/claude-opus-5.5", "frontier", 4.00, 20.00, "low"),
    "claude-opus-5.5-medium": _spec("claude-opus-5.5-medium", "anthropic/claude-opus-5.5", "frontier", 4.00, 20.00, "medium"),
    "claude-opus-5.5-high": _spec("claude-opus-5.5-high", "anthropic/claude-opus-5.5", "frontier", 4.00, 20.00, "high"),
    "gemini-4-carbon-low": _spec("gemini-4-carbon-low", "google/gemini-4-carbon", "frontier", 2.00, 10.00, "low"),
    "gemini-4-carbon-medium": _spec("gemini-4-carbon-medium", "google/gemini-4-carbon", "frontier", 2.00, 10.00, "medium"),
    "gemini-4-neon-low": _spec("gemini-4-neon-low", "google/gemini-4-neon", "frontier", 3.00, 15.00, "low"),
    "gemini-4-neon-medium": _spec("gemini-4-neon-medium", "google/gemini-4-neon", "frontier", 3.00, 15.00, "medium"),
    "gemini-4-neon-high": _spec("gemini-4-neon-high", "google/gemini-4-neon", "frontier", 3.00, 15.00, "high"),
    "grok-4.7-low": _spec("grok-4.7-low", "x-ai/grok-4.7", "frontier", 2.00, 6.00, "low"),
    "grok-4.7-medium": _spec("grok-4.7-medium", "x-ai/grok-4.7", "frontier", 2.00, 6.00, "medium"),
}

ROSTER_OFFICIAL_15: tuple[str, ...] = (
    "gpt-6-luna-low",
    "claude-haiku-5.5-low",
    "gemini-3.8-flash-low",
    "deepseek-v4.1-flash-low",
    "nemotron-3.5-super-vl-low",
    "gpt-6.1-terra-medium",
    "claude-sonnet-5.5-medium",
    "gemini-4-hydrogen-medium",
    "deepseek-v4-pro-medium",
    "qwen4-max-medium",
    "gpt-6.2-sol-medium",
    "claude-opus-5.5-medium",
    "gemini-4-carbon-medium",
    "gemini-4-neon-medium",
    "grok-4.7-medium",
)

ROSTER_ALIASES: dict[str, tuple[str, ...]] = {
    "official-15": ROSTER_OFFICIAL_15,
}


def resolve_model_keys(raw: str) -> list[str]:
    out: list[str] = []
    for tok in [x.strip() for x in raw.split(",") if x.strip()]:
        if tok in ROSTER_ALIASES:
            for k in ROSTER_ALIASES[tok]:
                if k not in out:
                    out.append(k)
        elif tok in MODELS:
            if tok not in out:
                out.append(tok)
        else:
            raise SystemExit(f"Unknown model or roster {tok!r}; available rosters: {sorted(ROSTER_ALIASES)}, models: {sorted(MODELS)}")
    return out


def _interleave_by_seed(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order bank entries seed-interleaved (seed_idx -> level) so cap hits leave balanced level coverage (PR #4 H2)."""
    by_level: dict[str, list[dict[str, Any]]] = {}
    level_order: list[str] = []
    for e in entries:
        lv = str(e.get("level") or "")
        if lv not in by_level:
            by_level[lv] = []
            level_order.append(lv)
        by_level[lv].append(e)
    out: list[dict[str, Any]] = []
    max_len = max((len(v) for v in by_level.values()), default=0)
    for idx in range(max_len):
        for lv in level_order:
            if idx < len(by_level[lv]):
                out.append(by_level[lv][idx])
    return out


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


class _InstanceOracleWIPRouter(ReferencePolicy):
    """Per-instance clairvoyant BoundedWIP CP-SAT oracle wrapper for multi-instance baseline campaigns."""

    clairvoyant = True

    def __init__(self, instances_by_sig: dict[str, Any], max_wip: int) -> None:
        self.max_wip = int(max_wip)
        self.name = f"policy:oracle_wip_{self.max_wip}"
        self._by_sig = instances_by_sig
        self._cache: dict[str, BoundedWIPOraclePolicy] = {}
        self._inner: BoundedWIPOraclePolicy | None = None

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
            pol = self._cache.get(key)
            if pol is None:
                pol = BoundedWIPOraclePolicy(self._by_sig[key], max_wip=self.max_wip)
                self._cache[key] = pol
            pol.reset()
            self._inner = pol
        return self._inner.choose(static_ctx, dyn)


def cmd_build_matched(args: argparse.Namespace) -> None:
    """One bank per level keeps budgets local and avoids identical L1/L2 initial observations."""
    if args.seeds_per_level < 1:
        raise SystemExit("--seeds-per-level must be positive")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=False)
    banks: dict[str, list[dict[str, Any]]] = {name: [] for name in SETTINGS}
    for seed in range(args.start_seed, args.start_seed + args.seeds_per_level):
        family = generate_matched_family(seed)
        parent_sha = family["L5"][0].full_sha256
        for name, (inst, val) in family.items():
            errors = validate_certified_instance(inst, val)
            if errors:
                raise ValueError(f"{name} seed {seed}: {errors[0]}")
            save_instance(out / "instances", inst, val)
            n, pickup = SETTINGS[name]
            banks[name].append({
                "level": name, "seed": seed, "N": n, "K": inst.K,
                "parent_sha256": parent_sha, "instance_id": inst.instance_id,
                "instance_full_sha256": inst.full_sha256,
                "burn_window": pickup, "deadline_pad": val["requested"]["deadline_pad"],
            })
    for name, rows in banks.items():
        bank = {"design": "matched-l8-v1", "levels": [name], "instances": rows}
        _atomic_write_text(out / f"{name}.json", json.dumps(bank, indent=2) + "\n")
    print(f"Saved {len(banks)} matched banks to {out}")


def cmd_build_bank(args: argparse.Namespace) -> None:
    out = Path(args.bank)
    if out.exists() and not getattr(args, "force", False):
        raise SystemExit(f"Refusing to overwrite existing bank {out}; pass --force or specify a new --bank path.")
    inst_root = Path(args.instances_dir)
    levels = [x.strip() for x in args.levels.split(",") if x.strip()]
    parsed_levels = [parse_level_number(x) for x in levels]
    canonical_levels = [f"L{lv}" for lv in parsed_levels]
    if len(canonical_levels) != len(set(canonical_levels)):
        raise SystemExit(f"Duplicate levels in --levels: {levels}")
    bank_entries = []
    for lv_num, lname in zip(parsed_levels, canonical_levels):
        spec = nkpr_for_level(lv_num)
        N, K, P, R = int(spec["N"]), int(spec["K"]), float(spec["P"]), float(spec["R"])
        bw = burn_window_for_p(P)
        # Non-overlapping stride of 10,000 per level prevents seed collisions across any L >= 1
        level_stride = lv_num * 10000
        print(
            f"Generating {args.seeds_per_level} certified instances for {lname} "
            f"(N={N}, K={K}, P={P:.3f}, R={R:.2f} -> burn={bw}s)..."
        )
        for i in range(args.seeds_per_level):
            seed = args.start_seed + level_stride + i
            inst, val = generate_level_kitchen(lv_num, seed)
            save_instance(inst_root, inst, val)
            diag = val.get("diagnostics") or {}
            bank_entries.append({
                "level": lname,
                "instance_id": inst.instance_id,
                "instance_full_sha256": inst.full_sha256,
                "N": N,
                "K": K,
                "P": P,
                "R": R,
                "n_orders": len(inst.orders),
                "burn_window": bw,
                "cooked_per_slot": diag.get("cooked_per_slot"),
                "peak_active_orders": diag.get("peak_active_orders"),
                "peak_inflight_orders": diag.get("peak_inflight_orders"),
                "error_tolerance_s": diag.get("error_tolerance_s"),
                "seed": seed,
            })
    out.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(out, json.dumps({"levels": canonical_levels, "instances": bank_entries}, indent=2) + "\n")
    print(f"Saved {len(bank_entries)} certified instances to {out} (store: {inst_root})")


def cmd_run_live(args: argparse.Namespace) -> None:
    """Run a live OpenRouter campaign from a frozen certified bank (seed-interleaved, parallel workers, strict cap)."""
    from dataclasses import replace

    bank = json.loads(Path(args.bank).read_text(encoding="utf-8"))
    inst_root = Path(args.instances_dir)
    cdir = Path(args.campaign_dir)

    raw_entries = list(bank["instances"])
    if args.levels:
        want_levels = {x.strip() for x in args.levels.split(",") if x.strip()}
        raw_entries = [e for e in raw_entries if e.get("level") in want_levels]
    if args.seeds_per_level is not None:
        by_lv: dict[str, int] = {}
        trimmed = []
        for e in raw_entries:
            lv = str(e.get("level") or "")
            by_lv[lv] = by_lv.get(lv, 0) + 1
            if by_lv[lv] <= args.seeds_per_level:
                trimmed.append(e)
        raw_entries = trimmed
    ordered_entries = _interleave_by_seed(raw_entries)
    instances = [load_instance(inst_root / e["instance_id"])[0] for e in ordered_entries]

    model_keys = resolve_model_keys(args.models)
    adapters: list[OpenRouterToolAdapter] = []
    for key in model_keys:
        base_spec = MODELS[key]
        eff_spec = replace(base_spec, max_tokens=args.max_tokens) if args.max_tokens != base_spec.max_tokens else base_spec
        adapters.append(OpenRouterToolAdapter(eff_spec, timeout=args.timeout))

    manifest_path = cdir / "manifest.json"
    if not manifest_path.exists():
        manifest = create_campaign(
            cdir,
            campaign_id=args.campaign_id,
            instances=instances,
            adapters=adapters,
            campaign_cap_usd=float(args.campaign_cap),
            split=args.split,
            instances_root=inst_root,
        )
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    res = resume_campaign(cdir, instances_root=inst_root, adapters=adapters, verbose=True, workers=args.workers)
    print("\nResume summary:", json.dumps(res))
    db_path = cdir / "index.sqlite"
    build_index([cdir], inst_root, db_path)
    summary = summarize_from_db(db_path, planned_total=len(manifest.get("planned_episodes", [])))
    md = format_markdown_report(summary)
    _atomic_write_text(cdir / "REPORT.md", md + "\n")
    print("\n" + md)


def cmd_run_baselines(args: argparse.Namespace) -> None:
    bank = json.loads(Path(args.bank).read_text(encoding="utf-8"))
    inst_root = Path(args.instances_dir)
    cdir = Path(args.campaign_dir)
    loaded = [load_instance(inst_root / e["instance_id"]) for e in bank["instances"]]
    instances = [inst for inst, _ in loaded]

    policy_names = [x.strip() for x in args.policies.split(",") if x.strip()]
    adapters: list[PolicyAdapter] = []
    inst_by_sig: dict[str, Any] | None = None

    def _get_inst_by_sig() -> dict[str, Any]:
        nonlocal inst_by_sig
        if inst_by_sig is None:
            inst_by_sig = {}
            for inst, _ in loaded:
                ctx = KitchenEnv(inst).static_context()
                t0_orders = [(o.order_id, o.recipe_id, o.deadline_tick) for o in inst.orders if o.arrival_tick == 0]
                key = _witness_router_key(ctx["menu"], ctx["appliance_slots"], ctx["ingredient_rules"], t0_orders)
                if key in inst_by_sig and inst_by_sig[key].full_sha256 != inst.full_sha256:
                    raise ValueError(f"Oracle WIP router key collision for instance {inst.instance_id}")
                inst_by_sig[key] = inst
        return inst_by_sig

    for name in policy_names:
        norm = name.replace("policy:", "")
        if norm in ("offline_witness", "offline_witness_clairvoyant"):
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
        elif norm.startswith("oracle_wip_") and norm[len("oracle_wip_") :].isdigit():
            max_wip = int(norm[len("oracle_wip_") :])
            adapters.append(PolicyAdapter(_InstanceOracleWIPRouter(_get_inst_by_sig(), max_wip=max_wip)))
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
    _atomic_write_text(cdir / "REPORT.md", md + "\n")
    print("\n" + md)


def cmd_verify(args: argparse.Namespace) -> None:
    res = verify_campaign(Path(args.campaign_dir), instances_root=Path(args.instances_dir))
    print(json.dumps(res["counts"], indent=2))
    failed = [r for r in res["reports"] if not r["verified"]]
    if failed:
        for r in failed:
            # Codex M5 fix: truncated/malformed JSONL reports omit episode_id
            label = r.get("episode_id") or r.get("episode_path") or "<unknown>"
            print(f"FAILED {label}: {r['errors']}")
    if failed or res["counts"]["missing"] > 0 or not res.get("pricing_verified", True):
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

    pm = sub.add_parser("build-matched", help="Build a serial control and five matched levels from shared L8 seeds")
    pm.add_argument("--out", required=True, help="New private directory for banks and instances")
    pm.add_argument("--start-seed", type=int, required=True)
    pm.add_argument("--seeds-per-level", type=int, default=1)
    pm.set_defaults(func=cmd_build_matched)

    pb = sub.add_parser("build-bank")
    pb.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pb.add_argument("--bank", default=str(ROOT / "runs/v4/bank_l1_l5.json"))
    pb.add_argument("--levels", default="L1,L2,L3,L4,L5", help="Comma-separated levels (any L>=1, e.g. L1,L2,L3,L4,L5 or L10,L20)")
    pb.add_argument("--seeds-per-level", type=int, default=5)
    pb.add_argument("--start-seed", type=int, default=40000)
    pb.add_argument("--force", action="store_true", help="Overwrite existing bank JSON file")
    pb.set_defaults(func=cmd_build_bank)

    pl = sub.add_parser("run", help="Run a live OpenRouter campaign on a frozen certified bank")
    pl.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pl.add_argument("--bank", default=str(ROOT / "runs/v4/bank_l1_l5.json"))
    pl.add_argument("--campaign-dir", required=True)
    pl.add_argument("--campaign-id", required=True)
    pl.add_argument("--models", default="official-15", help="Comma-separated model keys or roster alias (e.g. official-15)")
    pl.add_argument("--levels", default=None, help="Optional subset of levels (e.g. L1,L2,L3)")
    pl.add_argument("--seeds-per-level", type=int, default=None, help="Optional max seeds per level")
    pl.add_argument("--campaign-cap", type=float, default=12.0, help="Hard campaign USD spend cap")
    pl.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    pl.add_argument("--timeout", type=int, default=DEFAULT_REQUEST_TIMEOUT_S)
    pl.add_argument("--workers", type=int, default=1, help="Concurrent episode workers (ThreadPoolExecutor)")
    pl.add_argument("--split", default="dev")
    pl.set_defaults(func=cmd_run_live)

    pr = sub.add_parser("run-baselines")
    pr.add_argument("--instances-dir", default=str(ROOT / "runs/v4/instances"))
    pr.add_argument("--bank", default=str(ROOT / "runs/v4/bank_l1_l5.json"))
    pr.add_argument("--campaign-dir", default=str(ROOT / "runs/v4/baselines_l1_l5"))
    pr.add_argument("--campaign-id", default="baselines_l1_l5")
    pr.add_argument("--policies", default="sequential,greedy_overlap,online_mpc,oracle_wip_1,offline_witness")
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
