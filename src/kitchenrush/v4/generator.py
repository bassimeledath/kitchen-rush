"""K/P/R instance generator, matched-P/matched-R builders, immutable instance store, and validation sidecars."""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from .calibrate import CalibrationResult, calibrate_candidate
from .exact_solver import ORTOOLS_VERSION, chunk_witness_batches, replay_verify_witness
from .recipes import UnsupportedK, generate_ingredient_rules, generate_recipe_menu, recipe_diagnostics, recipe_targets
from .schema import (
    ARRIVAL_MAX_TICKS,
    ARRIVAL_MIN_TICKS,
    CONFIG_VERSION,
    LOG_SCHEMA,
    N_INITIAL_VISIBLE,
    N_ORDERS_DEFAULT,
    PROTOCOL,
    KitchenInstance,
    Order,
    ToolCall,
    canonical_json,
)


class UnsupportedConfiguration(RuntimeError):
    """Raised when no candidate satisfies all K/P/R certification gates within max_candidates."""

    def __init__(self, message: str, rejections: list[dict[str, Any]]):
        super().__init__(message)
        self.rejections = rejections


def _validate_kpr(K: int, P: float, R: float, n_orders: int, config_version: str = CONFIG_VERSION) -> None:
    if config_version != CONFIG_VERSION:
        raise ValueError(f"Unsupported config_version {config_version!r}; expected {CONFIG_VERSION!r}")
    recipe_targets(K)  # raises UnsupportedK if invalid
    if not (0.0 <= P <= 1.0):
        raise ValueError(f"P must be in [0, 1], got {P}")
    if not (0.0 <= R <= 1.0):
        raise ValueError(f"R must be in [0, 1], got {R}")
    if K == 1 and not (abs(R - 0.0) <= 1e-9 or abs(R - 1.0) <= 1e-9):
        raise ValueError(f"For K=1, R must be 0.0 or 1.0 (spec §4.1), got {R}")
    if type(n_orders) is not int or n_orders != N_ORDERS_DEFAULT:
        raise ValueError(f"Certified v4 instances require n_orders={N_ORDERS_DEFAULT}, got {n_orders!r}")


def _deterministic_rng(seed: int, candidate_id: int, config_version: str, salt: str = "") -> random.Random:
    h = hashlib.sha256(f"{config_version}:{seed}:{candidate_id}:{salt}".encode("utf-8")).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def _sample_orders(
    menu_ids: list[str],
    n_orders: int,
    arrival_profile: str,
    rng: random.Random,
) -> tuple[Order, ...]:
    if arrival_profile != "v4_fixed_online":
        raise ValueError(f"Unsupported arrival_profile {arrival_profile!r}")
    n_init = min(N_INITIAL_VISIBLE, n_orders - 1)
    hidden_arrs = sorted(rng.randint(ARRIVAL_MIN_TICKS, ARRIVAL_MAX_TICKS) for _ in range(n_orders - n_init))
    arrivals = [0] * n_init + hidden_arrs
    return tuple(
        Order(order_id=f"O{i + 1}", recipe_id=rng.choice(menu_ids), arrival_tick=arrivals[i], deadline_tick=100_000)
        for i in range(n_orders)
    )


def _build_validation_sidecar(
    *,
    instance: KitchenInstance,
    cal: CalibrationResult,
    arrival_profile: str,
    n_orders: int,
    candidate_id: int,
    rejections: list[dict[str, Any]],
) -> dict[str, Any]:
    rejection_counts: dict[str, int] = {}
    for rej in rejections:
        stage = rej["stage"]
        rejection_counts[stage] = rejection_counts.get(stage, 0) + 1

    batches = chunk_witness_batches(cal.witness_actions)
    return {
        "log_version": LOG_SCHEMA,
        "protocol": PROTOCOL,
        "config_version": CONFIG_VERSION,
        "instance_id": instance.instance_id,
        "instance_full_sha256": instance.full_sha256,
        "certification": "KPR_CERTIFIED",
        "requested": {
            "K": instance.K,
            "P": instance.P,
            "R": instance.R,
            "seed": instance.seed,
            "n_orders": n_orders,
            "arrival_profile": arrival_profile,
            "allow_speculative_preparation": instance.allow_speculative_preparation,
        },
        "accepted_candidate_id": candidate_id,
        "total_candidates_attempted": len(rejections) + 1,
        "rejection_counts": rejection_counts,
        "rejections_sample": rejections[:25],
        "solver_environment": {"ortools_version": ORTOOLS_VERSION},
        "recipe_diagnostics": {rid: recipe_diagnostics(rec) for rid, rec in sorted(instance.menu.items())},
        "arrival_ticks": [o.arrival_tick for o in instance.orders],
        "diagnostics": cal.diagnostics,
        "solver_runs": [r.to_dict() for r in cal.solver_runs],
        "witness_batches": [[{"name": c.name, "arguments": dict(c.arguments)} for c in b] for b in batches],
        "witness_actions": [{"name": c.name, "arguments": dict(c.arguments)} for c in cal.witness_actions],
        "witness_replay": cal.diagnostics["witness_replay"],
    }


def generate_kitchen(
    K: int,
    P: float,
    R: float,
    seed: int,
    *,
    n_orders: int = N_ORDERS_DEFAULT,
    arrival_profile: str = "v4_fixed_online",
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 80,
    time_limit_s: float = 15.0,
    allow_speculative_preparation: bool = False,
) -> tuple[KitchenInstance, dict[str, Any]]:
    """Generate one certified K/P/R KitchenInstance plus its private validation sidecar."""
    _validate_kpr(K, P, R, n_orders, config_version)
    rejections: list[dict[str, Any]] = []

    for cand_id in range(max_candidates):
        rng = _deterministic_rng(seed, cand_id, config_version)
        rules = generate_ingredient_rules(rng)
        try:
            menu = generate_recipe_menu(K, rules, rng)
        except (ValueError, UnsupportedK) as exc:
            rejections.append({"candidate_id": cand_id, "stage": "MENU_GEN", "reason": str(exc)})
            continue

        draft_orders = _sample_orders(sorted(menu.keys()), n_orders, arrival_profile, rng)
        if not any(o.arrival_tick > 0 for o in draft_orders):
            rejections.append({"candidate_id": cand_id, "stage": "NO_HIDDEN_ORDER", "reason": "all orders arrived at t=0"})
            continue

        rng_alloc = _deterministic_rng(seed, cand_id, config_version, salt=f"alloc:{R:.4f}")
        cal = calibrate_candidate(
            K=K,
            P=P,
            R=R,
            seed=seed,
            rules=rules,
            menu=menu,
            draft_orders=draft_orders,
            rng_alloc=rng_alloc,
            time_limit_s=time_limit_s,
            allow_speculative_preparation=allow_speculative_preparation,
        )
        if not cal.accepted or cal.instance is None:
            rejections.append({
                "candidate_id": cand_id,
                "stage": cal.rejection_stage or "UNKNOWN",
                "reason": cal.rejection_reason or "rejected",
            })
            continue

        validation = _build_validation_sidecar(
            instance=cal.instance,
            cal=cal,
            arrival_profile=arrival_profile,
            n_orders=n_orders,
            candidate_id=cand_id,
            rejections=rejections,
        )
        return cal.instance, validation

    counts: dict[str, int] = {}
    for r in rejections:
        counts[r["stage"]] = counts.get(r["stage"], 0) + 1
    raise UnsupportedConfiguration(
        f"Failed to certify (K={K}, P={P}, R={R}, seed={seed}) after {max_candidates} candidates: {counts}",
        rejections,
    )


def derive_matched_p_variants(
    base_instance: KitchenInstance,
    base_validation: dict[str, Any],
    P_values: tuple[float, ...],
) -> list[tuple[KitchenInstance, dict[str, Any]]]:
    """Produce matched-P instances holding recipes, arrivals, and slots identical while varying only h(P)."""
    diag = base_validation["diagnostics"]
    b_ticks = diag["b_i"]
    h_serial = int(diag["h_serial"])
    h_floor = int(diag["h_floor"])
    witness_actions = tuple(ToolCall(a["name"], dict(a["arguments"])) for a in base_validation["witness_actions"])

    results: list[tuple[KitchenInstance, dict[str, Any]]] = []
    for P in P_values:
        if not (0.0 <= P <= 1.0):
            raise ValueError(f"P must be in [0, 1], got {P}")
        h_P = int(math.ceil(round((1.0 - P) * h_serial + P * h_floor, 9)))
        if P > 0.0 and h_P >= h_serial:
            raise UnsupportedConfiguration(
                f"Matched P={P} fails serial discrimination (h_P={h_P} >= h_serial={h_serial})", []
            )
        new_orders = tuple(
            Order(o.order_id, o.recipe_id, o.arrival_tick, int(b_ticks[o.order_id]) + h_P)
            for o in base_instance.orders
        )
        inst = replace(base_instance, P=P, orders=new_orders, horizon_tick=max(o.deadline_tick for o in new_orders))
        rep = replay_verify_witness(inst, witness_actions)
        if not rep["ok"]:
            raise UnsupportedConfiguration(f"Matched P={P} witness replay failed: {rep['reason']}", [])
        val = json.loads(json.dumps(base_validation))
        val["instance_id"] = inst.instance_id
        val["instance_full_sha256"] = inst.full_sha256
        val["requested"]["P"] = P
        val["diagnostics"]["h_P"] = h_P
        val["diagnostics"]["deadlines"] = {o.order_id: o.deadline_tick for o in new_orders}
        val["diagnostics"]["horizon_tick"] = inst.horizon_tick
        val["diagnostics"]["witness_replay"] = rep
        val["witness_replay"] = rep
        results.append((inst, val))
    return results


def generate_matched_r_family(
    K: int,
    P: float,
    R_values: tuple[float, ...],
    seed: int,
    *,
    n_orders: int = N_ORDERS_DEFAULT,
    arrival_profile: str = "v4_fixed_online",
    config_version: str = CONFIG_VERSION,
    max_candidates: int = 80,
    time_limit_s: float = 15.0,
    allow_speculative_preparation: bool = False,
) -> list[tuple[KitchenInstance, dict[str, Any]]]:
    """Generate matched-R instances holding recipes & arrivals fixed while independently certifying every R."""
    if not R_values:
        raise ValueError("R_values must be non-empty")
    for R in R_values:
        _validate_kpr(K, P, R, n_orders, config_version)
    rejections: list[dict[str, Any]] = []

    for cand_id in range(max_candidates):
        rng = _deterministic_rng(seed, cand_id, config_version)
        rules = generate_ingredient_rules(rng)
        try:
            menu = generate_recipe_menu(K, rules, rng)
        except (ValueError, UnsupportedK) as exc:
            rejections.append({"candidate_id": cand_id, "stage": "MENU_GEN", "reason": str(exc)})
            continue
        draft_orders = _sample_orders(sorted(menu.keys()), n_orders, arrival_profile, rng)

        family: list[tuple[KitchenInstance, dict[str, Any]]] = []
        failed = False
        for R in R_values:
            rng_alloc = _deterministic_rng(seed, cand_id, config_version, salt=f"alloc:{R:.4f}")
            cal = calibrate_candidate(
                K=K, P=P, R=R, seed=seed, rules=rules, menu=menu,
                draft_orders=draft_orders, rng_alloc=rng_alloc, time_limit_s=time_limit_s,
                allow_speculative_preparation=allow_speculative_preparation,
            )
            if not cal.accepted or cal.instance is None:
                rejections.append({
                    "candidate_id": cand_id,
                    "stage": f"R={R}:{cal.rejection_stage}",
                    "reason": cal.rejection_reason or "rejected",
                })
                failed = True
                break
            val = _build_validation_sidecar(
                instance=cal.instance, cal=cal, arrival_profile=arrival_profile,
                n_orders=n_orders, candidate_id=cand_id, rejections=rejections,
            )
            family.append((cal.instance, val))
        if not failed:
            return family

    raise UnsupportedConfiguration(
        f"Failed to certify matched-R family (K={K}, P={P}, R={R_values}, seed={seed}) after {max_candidates} candidates",
        rejections,
    )


def _atomic_write_text(path: Path, text: str) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def save_instance(
    instances_root: Path,
    instance: KitchenInstance,
    validation: dict[str, Any],
) -> Path:
    """Atomically persist immutable instances/<instance_id>/{kitchen.json, validation.json} (M8 fix)."""
    inst_dir = instances_root / instance.instance_id
    k_path = inst_dir / "kitchen.json"
    v_path = inst_dir / "validation.json"
    k_text = canonical_json(instance.to_dict()) + "\n"
    v_text = json.dumps(validation, indent=2, sort_keys=True) + "\n"

    inst_dir.mkdir(parents=True, exist_ok=True)
    if k_path.exists():
        existing = json.loads(k_path.read_text(encoding="utf-8"))
        existing_inst = KitchenInstance.from_dict(existing)
        if existing_inst.full_sha256 != instance.full_sha256:
            raise FileExistsError(
                f"Instance ID prefix collision at {inst_dir}: "
                f"existing={existing_inst.full_sha256} != new={instance.full_sha256}"
            )
        if not v_path.exists():
            _atomic_write_text(v_path, v_text)
        return inst_dir

    _atomic_write_text(k_path, k_text)
    _atomic_write_text(v_path, v_text)
    return inst_dir


def load_instance(inst_dir: Path) -> tuple[KitchenInstance, dict[str, Any] | None]:
    k_path = inst_dir / "kitchen.json"
    v_path = inst_dir / "validation.json"
    inst = KitchenInstance.from_dict(json.loads(k_path.read_text(encoding="utf-8")))
    if inst.instance_id != inst_dir.name:
        raise ValueError(f"Instance directory {inst_dir.name} != computed instance_id {inst.instance_id}")
    val = json.loads(v_path.read_text(encoding="utf-8")) if v_path.exists() else None
    if val is not None and val.get("instance_full_sha256") != inst.full_sha256:
        raise ValueError(f"Validation hash mismatch for {inst_dir.name}")
    return inst, val
