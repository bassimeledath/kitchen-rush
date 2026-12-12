"""Crash-safe spend ledger, immutable campaign manifests, resumable runner, and episode executor."""

from __future__ import annotations

import fcntl
import json
import math
import os
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .adapters import (
    AgentAdapter,
    CapExceededError,
    OpenRouterToolAdapter,
    PolicyAdapter,
    ProviderError,
    _reject_nan_constant,
)
from .env import KitchenEnv
from .exact_solver import replay_verify_witness
from .generator import load_instance
from .record import EpisodeRecorder, compute_episode_file_sha256
from .schema import (
    CONFIG_VERSION,
    WAKE_PROTOCOL,
    LOG_SCHEMA,
    MAX_ACTIONS,
    MAX_TURNS,
    PROTOCOL,
    STALL_TURNS,
    KitchenInstance,
    ToolCall,
    canonical_json,
    max_actions_for_n,
    semantic_sha256,
)
from .verify import validate_certified_instance, verify_episode


class SpendLedger:
    """Thread-safe crash-safe append-only JSONL spend ledger with persistent per-attempt reservations."""

    def __init__(self, path: Path, cap_usd: float) -> None:
        cap = float(cap_usd)
        if not math.isfinite(cap) or cap < 0.0:
            raise ValueError(f"Invalid non-finite or negative cap_usd: {cap_usd!r}")
        self.path = path
        self.cap_usd = cap
        self._lock = threading.Lock()
        self.settled_usd: float = 0.0
        self.reservations: dict[str, float] = {}
        self.reservation_req_ids: dict[str, str] = {}
        self.uncertain_usd: float = 0.0
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        # H1 fix: scan in binary mode and repair/truncate a torn crash tail so future appends never corrupt spend.jsonl
        raw_bytes = self.path.read_bytes()
        lines = raw_bytes.splitlines(keepends=True)
        last_valid_offset = 0
        offset = 0
        needs_truncate = False
        for idx, b_line in enumerate(lines):
            is_last = idx == len(lines) - 1
            stripped = b_line.strip()
            if not stripped:
                offset += len(b_line)
                last_valid_offset = offset
                continue
            if not b_line.endswith(b"\n"):
                if is_last:
                    needs_truncate = True
                    break
                raise ValueError(f"Unterminated spend ledger line {idx + 1} in {self.path}")
            try:
                row = json.loads(b_line.decode("utf-8"), parse_constant=_reject_nan_constant)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                if is_last:
                    needs_truncate = True
                    break
                raise ValueError(f"Corrupt spend ledger line {idx + 1} in {self.path}: {exc}") from exc
            if not isinstance(row, dict):
                if is_last:
                    needs_truncate = True
                    break
                raise ValueError(f"Non-object spend ledger line {idx + 1} in {self.path}")
            offset += len(b_line)
            last_valid_offset = offset
            ev = row.get("event")
            if ev == "reserve":
                rid = row["reservation_id"]
                self.reservations[rid] = float(row["amount_usd"])
                if isinstance(row.get("request_id"), str):
                    self.reservation_req_ids[rid] = row["request_id"]
            elif ev == "settle":
                rid = row.get("reservation_id")
                amt = self.reservations.pop(rid, 0.0)
                self.reservation_req_ids.pop(rid, None)
                if row.get("actual_usd") is not None:
                    self.settled_usd += float(row["actual_usd"])
                else:
                    # C3 & H1 fixes: preserve unresolved missing-cost liability across resume!
                    retained = row.get("retained_uncertain_usd")
                    self.uncertain_usd += float(retained) if retained is not None else amt
            elif ev == "release":
                rid = row.get("reservation_id")
                amt = self.reservations.pop(rid, 0.0)
                self.reservation_req_ids.pop(rid, None)
                if row.get("uncertain_billing"):
                    retained = row.get("retained_usd")
                    self.uncertain_usd += float(retained) if retained is not None else amt

        if needs_truncate:
            with self.path.open("r+b") as f:
                f.truncate(last_valid_offset)
                f.flush()
                os.fsync(f.fileno())

    def _append(self, row: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as f:
            f.write(canonical_json(row) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _committed_usd_unlocked(self) -> float:
        return self.settled_usd + self.uncertain_usd + sum(self.reservations.values())

    @property
    def committed_usd(self) -> float:
        with self._lock:
            return self._committed_usd_unlocked()

    def can_spend(self, min_reserve_usd: float) -> bool:
        """Return True iff the remaining campaign budget can fund at least min_reserve_usd (PR #4 H3)."""
        with self._lock:
            amt = max(0.0, float(min_reserve_usd))
            return self._committed_usd_unlocked() + amt <= self.cap_usd + 1e-9

    def reconcile_from_episodes(self, episodes_dir: Path) -> int:
        """Reconcile any stranded reservations against durable episode JSONL records (Codex H1 fix)."""
        with self._lock:
            open_items = [(rid, self.reservation_req_ids.get(rid)) for rid in list(self.reservations.keys())]
        if not open_items:
            return 0
        # Index durable intents & responses for episodes referenced by open reservations
        intents: set[str] = set()
        responses: dict[str, dict[str, Any]] = {}
        readable_eps: set[str] = set()
        if episodes_dir.exists():
            needed_eps = {req_id.split(":t", 1)[0] for _, req_id in open_items if isinstance(req_id, str) and ":t" in req_id}
            for ep_id in needed_eps:
                ep_path = episodes_dir / f"{ep_id}.jsonl"
                if not ep_path.exists():
                    continue
                try:
                    raw = ep_path.read_text(encoding="utf-8", errors="strict")
                except (OSError, UnicodeDecodeError):
                    continue
                readable_eps.add(ep_id)
                for line in raw.splitlines():
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    rt = rec.get("type")
                    rq = rec.get("request_id")
                    if rt == "request_intent" and isinstance(rq, str):
                        intents.add(rq)
                    elif rt == "model_response" and isinstance(rq, str):
                        responses[rq] = rec

        reconciled = 0
        for res_id, req_id in open_items:
            if not isinstance(req_id, str):
                self.release(res_id, True, "reconciled reservation without request_id")
                reconciled += 1
                continue
            ep_id = req_id.split(":t", 1)[0] if ":t" in req_id else ""
            if req_id in responses:
                mr = responses[req_id]
                cost = mr.get("cost") if isinstance(mr.get("cost"), dict) else {}
                csrc = cost.get("cost_source")
                rep_usd = cost.get("reported_usd")
                if csrc == "provider" and rep_usd is not None:
                    self.settle(res_id, float(rep_usd), req_id)
                elif csrc == "non_billed":
                    self.release(res_id, False, f"reconciled non_billed {req_id}")
                else:
                    self.release(res_id, True, f"reconciled uncertain/missing {req_id}")
                reconciled += 1
            elif req_id in intents:
                self.release(res_id, True, f"reconciled unresolved intent {req_id}")
                reconciled += 1
            elif ep_id in readable_eps or (episodes_dir.exists() and not (episodes_dir / f"{ep_id}.jsonl").exists()):
                # Crash happened after reserve() but before request_intent was written -> never sent!
                self.release(res_id, False, f"reconciled pre-intent orphan {req_id}")
                reconciled += 1
        return reconciled

    def reserve(self, amount_usd: float, request_id: str) -> tuple[bool, str | None, str]:
        with self._lock:
            raw_amt = float(amount_usd)
            if not math.isfinite(raw_amt) or raw_amt < 0.0:
                raise ValueError(f"Invalid non-finite or negative reservation amount: {amount_usd!r}")
            amt = round(raw_amt, 8)
            committed = self._committed_usd_unlocked()
            if committed + amt > self.cap_usd + 1e-9:
                return (
                    False,
                    None,
                    f"cap exceeded: committed=${committed:.4f} + reserve=${amt:.4f} > cap=${self.cap_usd:.4f}",
                )
            rid = f"res_{uuid.uuid4().hex[:12]}"
            # L1 fix: persist to disk BEFORE mutating in-memory state
            self._append({
                "event": "reserve",
                "reservation_id": rid,
                "request_id": request_id,
                "amount_usd": amt,
                "wall": round(time.time(), 6),
            })
            self.reservations[rid] = amt
            self.reservation_req_ids[rid] = request_id
            return True, rid, "ok"

    def settle(self, reservation_id: str | None, actual_usd: float | None, request_id: str) -> None:
        with self._lock:
            actual_val: float | None = None
            if actual_usd is not None:
                actual_val = float(actual_usd)
                if not math.isfinite(actual_val) or actual_val < 0.0:
                    raise ValueError(f"Invalid non-finite or negative actual_usd: {actual_usd!r}")
            reserved = self.reservations.get(reservation_id, 0.0) if reservation_id else 0.0
            self._append({
                "event": "settle",
                "reservation_id": reservation_id,
                "request_id": request_id,
                "actual_usd": actual_val,
                "retained_uncertain_usd": 0.0 if actual_val is not None else round(reserved, 8),
                "wall": round(time.time(), 6),
            })
            if reservation_id:
                self.reservations.pop(reservation_id, None)
                self.reservation_req_ids.pop(reservation_id, None)
            if actual_val is not None:
                self.settled_usd += actual_val
            else:
                # Unknown billing cost retains conservative reservation as unresolved liability
                self.uncertain_usd += reserved

    def release(self, reservation_id: str | None, uncertain_billing: bool, note: str) -> None:
        with self._lock:
            amt = self.reservations.get(reservation_id, 0.0) if reservation_id else 0.0
            self._append({
                "event": "release",
                "reservation_id": reservation_id,
                "uncertain_billing": uncertain_billing,
                "retained_usd": round(amt, 8) if uncertain_billing else 0.0,
                "note": note[:200],
                "wall": round(time.time(), 6),
            })
            if reservation_id:
                self.reservations.pop(reservation_id, None)
                self.reservation_req_ids.pop(reservation_id, None)
            if uncertain_billing:
                self.uncertain_usd += amt


def _append_run_ledger(runs_jsonl: Path, event: dict[str, Any]) -> None:
    runs_jsonl.parent.mkdir(parents=True, exist_ok=True)
    rec = dict(event)
    rec.setdefault("event_id", f"ev_{uuid.uuid4().hex[:12]}")
    rec.setdefault("wall", round(time.time(), 6))
    with runs_jsonl.open("a", encoding="utf-8", newline="\n") as f:
        f.write(canonical_json(rec) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, sort_keys=True) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as f:
            tmp_path = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


@contextmanager
def _campaign_lock(campaign_dir: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking campaign lock to prevent concurrent resume spend races (H2 fix)."""
    lock_path = campaign_dir / ".campaign.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BlockingIOError(f"Campaign already locked by another resume_campaign process: {lock_path}") from exc
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def make_episode_id(campaign_id: str, instance_id: str, model_setup_id: str, attempt: int = 0) -> str:
    safe_camp = campaign_id.replace("..", "_").replace("\\", "_").replace("/", "_").replace(":", "_")
    safe_model = model_setup_id.replace("..", "_").replace("\\", "_").replace("/", "_").replace(":", "_")
    return f"{safe_camp}__{instance_id}__{safe_model}__r{attempt}"


def create_campaign(
    campaign_dir: Path,
    *,
    campaign_id: str,
    instances: list[KitchenInstance],
    adapters: list[AgentAdapter],
    campaign_cap_usd: float = 12.0,
    pricing_snapshot: dict[str, Any] | None = None,
    source_hash: str = "dev",
    split: str = "dev",
    instances_root: Path | None = None,
    matched_levels: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create a new immutable campaign manifest & pricing snapshot; refuses accidental overwrite."""
    if len({(k.protocol, k.config_version) for k in instances}) > 1:
        raise ValueError("A campaign cannot mix protocols")
    manifest_path = campaign_dir / "manifest.json"
    if manifest_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing campaign manifest {manifest_path}")
    campaign_dir.mkdir(parents=True, exist_ok=True)
    (campaign_dir / "episodes").mkdir(exist_ok=True)
    (campaign_dir / "verification").mkdir(exist_ok=True)

    planned_episodes: list[dict[str, Any]] = []
    seen_pairs: set[tuple[str, str]] = set()
    seen_ep_ids: set[str] = set()
    val_shas: dict[str, str | None] = {}
    matched_meta = {}
    if instances and instances[0].protocol == WAKE_PROTOCOL:
        if instances_root is None:
            raise ValueError("Matched evaluation requires the private certificates")
        from .matched import CERT, SETTINGS

        for inst in instances:
            cert = json.loads((instances_root / inst.instance_id / "validation.json").read_text())
            level = "L4" if cert["level"] == "L8" else cert["level"]
            if matched_levels is not None and matched_levels.get(inst.instance_id) != level:
                raise ValueError("Bank and certificate levels disagree")
            matched_meta[inst.instance_id] = dict(
                matched_level=level, design=CERT, burn_window=SETTINGS[level][1],
                deadline_pad=cert["requested"]["deadline_pad"],
                parent_sha256=cert.get("parent_validation", cert)["instance_full_sha256"],
            )
    elif matched_levels is not None:
        raise ValueError("Matched campaigns require wake-protocol instances")
    if instances_root is not None:
        for inst in instances:
            if inst.instance_id not in val_shas:
                v_path = instances_root / inst.instance_id / "validation.json"
                if v_path.exists():
                    val_shas[inst.instance_id] = semantic_sha256(json.loads(v_path.read_text(encoding="utf-8")))
                else:
                    val_shas[inst.instance_id] = None
    for inst in instances:
        for adapter in adapters:
            pair = (inst.instance_id, adapter.name)
            if pair in seen_pairs:
                raise ValueError(f"Duplicate planned (instance_id, model_setup_id) pair: {pair}")
            seen_pairs.add(pair)
            ep_id = make_episode_id(campaign_id, inst.instance_id, adapter.name, attempt=0)
            if ep_id in seen_ep_ids:
                raise ValueError(f"Sanitized episode_id collision: {ep_id!r} for {pair}")
            seen_ep_ids.add(ep_id)
            entry_obj: dict[str, Any] = {
                "episode_id": ep_id,
                "instance_id": inst.instance_id,
                "instance_full_sha256": inst.full_sha256,
                "N": len(inst.orders),
                "K": inst.K,
                "P": inst.P,
                "R": inst.R,
                "seed": inst.seed,
                "split": split,
                "model_setup_id": adapter.name,
                "attempt": 0,
                "primary": True,
            }
            if matched_meta:
                entry_obj.update(matched_meta[inst.instance_id])
            if val_shas.get(inst.instance_id) is not None:
                entry_obj["validation_sha256"] = val_shas[inst.instance_id]
            planned_episodes.append(entry_obj)

    pricing = pricing_snapshot or {
        "retrieved_wall": round(time.time(), 6),
        "models": {
            a.name: {
                "input_price_per_m": a.metadata.get("input_price_per_m"),
                "output_price_per_m": a.metadata.get("output_price_per_m"),
                "normalization": "openrouter_usage_cost_preferred",
            }
            for a in adapters
        },
    }
    pricing_path = campaign_dir / "pricing.json"
    _atomic_write_json(pricing_path, pricing)

    camp_max_actions = max([MAX_ACTIONS] + [max_actions_for_n(len(inst.orders)) for inst in instances])
    manifest = {
        "campaign_id": campaign_id,
        "protocol": instances[0].protocol if instances else PROTOCOL,
        "log_schema": LOG_SCHEMA,
        "config_version": instances[0].config_version if instances else CONFIG_VERSION,
        "source_hash": source_hash,
        "campaign_cap_usd": campaign_cap_usd,
        "pricing_sha256": semantic_sha256(pricing),
        "harness_limits": {
            "max_actions": camp_max_actions,
            "max_turns": camp_max_actions,
            "stall_turns": STALL_TURNS,
            "early_stop": True,
        },
        "model_setups": {a.name: dict(a.metadata) for a in adapters},
        "planned_episodes": planned_episodes,
    }
    if matched_meta:
        # All levels share the ledger. Older manifests retain their campaign maximum.
        manifest["limit_policy"] = "per_instance"
        manifest.pop("harness_limits")
    with manifest_path.open("x", encoding="utf-8") as f:
        f.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")

    runs_jsonl = campaign_dir / "runs.jsonl"
    for entry in planned_episodes:
        _append_run_ledger(runs_jsonl, {"event": "planned", "episode_id": entry["episode_id"], "attempt": 0})
    return manifest


def run_episode(
    *,
    episode_id: str,
    campaign_id: str,
    instance: KitchenInstance,
    adapter: AgentAdapter,
    episode_path: Path,
    ledger: SpendLedger | None = None,
    attempt: int = 0,
    source_hash: str = "dev",
    early_stop: bool = True,
    max_actions: int = MAX_ACTIONS,
    max_turns: int = MAX_TURNS,
    stall_turns: int = STALL_TURNS,
    pricing_ref: str | None = None,
) -> dict[str, Any]:
    """Execute one episode with full kr-log-v4.2 durability and return final summary dict."""
    adapter.reset()
    env = KitchenEnv(
        instance,
        early_stop=early_stop,
        max_actions=max_actions,
        max_turns=max_turns,
        stall_turns=stall_turns,
    )
    static_ctx = env.static_context()
    harness_limits = {
        "max_actions": max_actions,
        "max_turns": max_turns,
        "stall_turns": stall_turns,
        "early_stop": early_stop,
    }

    total_in = 0
    total_out = 0
    total_reason = 0
    total_cache_read = 0
    total_reported_usd = 0.0
    total_list_usd = 0.0
    usage_complete = True
    cost_complete = True
    unresolved_usd = 0.0
    empty_turns = 0
    truncated_turns = 0
    runner_error: str | None = None
    context_overflow = False

    # M3 fix: validate API key availability before creating episode JSONL file
    if isinstance(adapter, OpenRouterToolAdapter):
        adapter.ensure_ready()

    with EpisodeRecorder(episode_path) as rec:
        rec.write_meta(
            episode_id=episode_id,
            campaign_id=campaign_id,
            instance=instance,
            model_setup_id=adapter.name,
            attempt=attempt,
            adapter_type=adapter.adapter_type,
            model_meta=dict(adapter.metadata),
            harness_limits=harness_limits,
            source_hash=source_hash,
            pricing_ref=pricing_ref,
        )
        rec.write_kitchen_ref(instance)
        rec.write_initial_state(0, env.initial_flat_state, env.initial_state_hash)
        rec.write_changes(env.t0_changes, do_fsync=True)

        if isinstance(adapter, PolicyAdapter):
            # Only explicitly clairvoyant routers can receive a private instance hash.
            if adapter.policy.clairvoyant and hasattr(adapter.policy, "bind_instance"):
                adapter.policy.bind_instance(instance.full_sha256)
            while not env.terminated:
                try:
                    turn_idx = env.turn_count + 1
                    req_id = f"{episode_id}:t{turn_idx}:a0"
                    obs = env.dynamic_state()
                    calls = adapter.choose(static_ctx, obs)
                    batch_dicts = [{"name": c.name, "arguments": dict(c.arguments), "provider_call_id": c.provider_call_id} for c in calls]
                    rec.write_policy_decision(
                        turn=turn_idx,
                        request_id=req_id,
                        tick=env.tick,
                        state_hash=env.state_hash(),
                        observation_sha256=semantic_sha256(obs),
                        batch=batch_dicts,
                        policy_name=adapter.name,
                        clairvoyant=adapter.policy.clairvoyant,
                    )
                    out = env.step_batch(calls)
                    rec.write_turn_result(req_id, out)
                except Exception as exc:
                    runner_error = f"internal_error: {type(exc).__name__}: {exc}"
                    break
            usage_complete = False
            cost_complete = False
        elif isinstance(adapter, OpenRouterToolAdapter):
            logical_messages: list[dict[str, Any]] = []
            prev_asst_msg: dict[str, Any] | None = None
            prev_actions: list[dict[str, Any]] = []

            def _reserve(amt: float, rid: str) -> tuple[bool, str | None, str]:
                if ledger is None:
                    return True, None, "no_ledger"
                return ledger.reserve(amt, rid)

            def _release(res_id: str | None, uncertain: bool, note: str) -> None:
                if ledger is not None:
                    ledger.release(res_id, uncertain, note)

            while not env.terminated:
                turn_idx = env.turn_count + 1
                obs = env.dynamic_state()
                obs_sha = semantic_sha256(obs)
                if turn_idx == 1:
                    delta = adapter.build_initial_delta(static_ctx, obs)
                else:
                    delta = adapter.build_followup_delta(prev_asst_msg, prev_actions, obs)

                try:
                    attempt_out = adapter.execute_turn(
                        episode_id=episode_id,
                        turn=turn_idx,
                        tick=env.tick,
                        state_hash=env.state_hash(),
                        observation_sha256=obs_sha,
                        logical_messages=logical_messages,
                        delta=delta,
                        recorder=rec,
                        reserve_attempt=_reserve,
                        release_attempt=_release,
                    )
                except CapExceededError as exc:
                    runner_error = f"cap_exceeded: {exc}"
                    break
                except ProviderError as exc:
                    if exc.context_overflow:
                        context_overflow = True
                    else:
                        runner_error = f"provider_error: {exc}"
                    if exc.uncertain_billing:
                        cost_complete = False
                        usage_complete = False
                        unresolved_usd += exc.reserved_usd
                    break
                except Exception as exc:
                    runner_error = f"internal_error: {type(exc).__name__}: {exc}"
                    cost_complete = False
                    usage_complete = False
                    break

                try:
                    # Settle spend reservation
                    rep_usd = attempt_out.cost.get("reported_usd")
                    csrc = attempt_out.cost.get("cost_source")
                    if ledger is not None:
                        ledger.settle(attempt_out.reservation_id, rep_usd if csrc == "provider" else None, attempt_out.request_id)

                    if csrc == "provider" and rep_usd is not None:
                        total_reported_usd += float(rep_usd)
                    else:
                        cost_complete = False
                        # H2 fix: account for retained missing-cost reservation in unresolved_reservations_usd
                        unresolved_usd += attempt_out.reserved_usd
                    if attempt_out.cost.get("list_usd") is not None:
                        total_list_usd += float(attempt_out.cost["list_usd"])

                    u = attempt_out.usage
                    if u.get("input_tokens") is None or u.get("output_tokens") is None:
                        usage_complete = False
                    else:
                        total_in += int(u["input_tokens"])
                        total_out += int(u["output_tokens"])
                        total_reason += int(u.get("reasoning_tokens") or 0)
                        total_cache_read += int(u.get("cache_read_tokens") or 0)

                    if attempt_out.finish_reason == "length":
                        truncated_turns += 1
                    if not attempt_out.calls:
                        empty_turns += 1

                    # Advance logical conversation history
                    logical_messages.extend(delta)
                    if attempt_out.assistant_message_for_history is not None:
                        logical_messages.append(attempt_out.assistant_message_for_history)
                    prev_asst_msg = attempt_out.assistant_message_for_history

                    out = env.step_batch(attempt_out.calls)
                    rec.write_turn_result(attempt_out.request_id, out)
                    prev_actions = [
                        {
                            "provider_call_id": a.provider_call_id,
                            "status": a.status,
                            "reason_code": a.reason_code,
                            "note": a.note,
                        }
                        for a in out.actions
                    ]
                except Exception as exc:
                    runner_error = f"internal_error: {type(exc).__name__}: {exc}"
                    cost_complete = False
                    usage_complete = False
                    break
        else:
            raise TypeError(f"Unsupported adapter class {type(adapter)}")

        terminal = (
            "context_overflow"
            if context_overflow
            else ("runner_error" if runner_error is not None else (env.terminal_reason or "partial"))
        )
        usage_total = {
            "input_tokens": total_in if usage_complete else None,
            "output_tokens": total_out if usage_complete else None,
            "reasoning_tokens": total_reason if usage_complete else None,
            "cache_read_tokens": total_cache_read if usage_complete else None,
        }
        cost_total = {
            "reported_usd": round(total_reported_usd, 8) if (adapter.adapter_type == "llm" and cost_complete) else None,
            "list_usd": round(total_list_usd, 8) if (adapter.adapter_type == "llm" and usage_complete) else None,
        }
        rec.write_final(
            terminal=terminal,
            tick=env.tick,
            state_hash=env.state_hash(),
            turns=env.turn_count,
            tool_calls=env.action_count,
            served=env.served_count,
            requested=len(instance.orders),
            full_clear=env.full_clear,
            invalids=env.invalid_count,
            burns=env.burn_count,
            reason_counts=dict(env.reason_counts),
            empty_turns=empty_turns,
            truncated_turns=truncated_turns,
            usage_total=usage_total,
            cost_total=cost_total,
            usage_complete=usage_complete,
            cost_complete=cost_complete,
            unresolved_reservations_usd=unresolved_usd,
        )

    return {
        "episode_id": episode_id,
        "terminal": terminal,
        "served": env.served_count,
        "requested": len(instance.orders),
        "full_clear": env.full_clear,
        "invalids": env.invalid_count,
        "burns": env.burn_count,
        "turns": env.turn_count,
        "actions": env.action_count,
        "empty_turns": empty_turns,
        "truncated_turns": truncated_turns,
        "output_tokens": total_out if usage_complete else None,
        "reported_usd": round(total_reported_usd, 6) if (adapter.adapter_type == "llm" and cost_complete) else None,
        "runner_error": runner_error,
        "file_sha256": compute_episode_file_sha256(episode_path),
    }


def _load_existing_run_events(runs_jsonl: Path) -> tuple[set[tuple[str, str | None]], set[tuple[str, str | None]]]:
    """Return sets of (episode_id, file_sha256) already recorded for finished/crashed and verified/verification_failed."""
    done_ev: set[tuple[str, str | None]] = set()
    ver_ev: set[tuple[str, str | None]] = set()
    if not runs_jsonl.exists():
        return done_ev, ver_ev
    for line in runs_jsonl.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        ev = obj.get("event")
        ep_id = obj.get("episode_id")
        fsha = obj.get("file_sha256")
        if not isinstance(ep_id, str):
            continue
        if ev in ("finished", "crashed"):
            done_ev.add((ep_id, fsha if isinstance(fsha, str) else None))
        elif ev in ("verified", "verification_failed"):
            ver_ev.add((ep_id, fsha if isinstance(fsha, str) else None))
    return done_ev, ver_ev


def resume_campaign(
    campaign_dir: Path,
    *,
    instances_root: Path,
    adapters: list[AgentAdapter],
    verbose: bool = True,
    workers: int = 1,
) -> dict[str, Any]:
    """Resume safely pending work declared in immutable manifest.json without overwriting existing files."""
    manifest_path = campaign_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Campaign manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    # Codex H3 fix: validate pricing.json matches manifest.pricing_sha256 before spending
    expected_pricing_sha = manifest.get("pricing_sha256")
    if expected_pricing_sha is not None:
        pricing_path = campaign_dir / "pricing.json"
        if not pricing_path.exists():
            raise FileNotFoundError(f"Campaign pricing.json missing (expected digest {expected_pricing_sha})")
        if semantic_sha256(json.loads(pricing_path.read_text(encoding="utf-8"))) != expected_pricing_sha:
            raise ValueError("Campaign pricing.json digest mismatch with manifest pricing_sha256")

    by_name = {a.name: a for a in adapters}
    for m_name, m_meta in manifest.get("model_setups", {}).items():
        if m_name not in by_name:
            raise ValueError(f"Missing adapter for manifest model_setup {m_name!r}")
        if dict(by_name[m_name].metadata) != m_meta:
            raise ValueError(f"Adapter metadata mismatch for manifest model_setup {m_name!r}")

    eff_workers = max(1, int(workers))
    with _campaign_lock(campaign_dir):
        ep_dir = campaign_dir / "episodes"
        ver_dir = campaign_dir / "verification"
        ver_dir.mkdir(parents=True, exist_ok=True)
        runs_jsonl = campaign_dir / "runs.jsonl"

        ledger = SpendLedger(campaign_dir / "spend.jsonl", float(manifest.get("campaign_cap_usd", 12.0)))
        # Codex H1 fix: reconcile any stranded reservations from prior crashes before admitting new work
        reservations_reconciled = ledger.reconcile_from_episodes(ep_dir)

        witness_cache: dict[tuple[str, str], tuple[bool, str | None]] = {}
        done_events, verified_events = _load_existing_run_events(runs_jsonl)
        io_lock = threading.Lock()
        counts = {"executed": 0, "skipped": 0, "incomplete": 0, "reconciled": 0, "skipped_cap": 0, "input_errors": 0}
        pending_entries: list[dict[str, Any]] = []

        # Phase 1: Reconcile existing episode files locally (zero API calls, H4 fix)
        for entry in manifest["planned_episodes"]:
            ep_id = entry["episode_id"]
            ep_path = ep_dir / f"{ep_id}.jsonl"
            if ep_path.exists():
                ver = verify_episode(
                    ep_path,
                    instances_root=instances_root,
                    manifest=manifest,
                    witness_cache=witness_cache,
                    expected_episode_id=ep_id,
                )
                ep_sha = ver.get("episode_file_sha256")
                ver_path = ver_dir / f"{ep_id}.json"
                need_ver_write = not ver_path.exists()
                if not need_ver_write:
                    try:
                        prev_v = json.loads(ver_path.read_text(encoding="utf-8"))
                        if prev_v.get("episode_file_sha256") != ep_sha or prev_v.get("verified") != ver.get("verified"):
                            need_ver_write = True
                    except (OSError, json.JSONDecodeError):
                        need_ver_write = True
                if need_ver_write:
                    _atomic_write_json(ver_path, ver)
                    counts["reconciled"] += 1
                if ver.get("complete"):
                    if (ep_id, ep_sha) not in done_events:
                        _append_run_ledger(
                            runs_jsonl,
                            {
                                "event": "finished" if ver.get("terminal") != "runner_error" else "crashed",
                                "episode_id": ep_id,
                                "terminal": ver.get("terminal"),
                                "file_sha256": ep_sha,
                                "reconciled": True,
                            },
                        )
                        done_events.add((ep_id, ep_sha))
                    if (ep_id, ep_sha) not in verified_events and (ep_id, None) not in verified_events:
                        _append_run_ledger(
                            runs_jsonl,
                            {
                                "event": "verified" if ver["verified"] else "verification_failed",
                                "episode_id": ep_id,
                                "file_sha256": ep_sha,
                                "scorable": ver["scorable"],
                                "errors": ver["errors"][:5],
                                "reconciled": True,
                            },
                        )
                        verified_events.add((ep_id, ep_sha))
                    counts["skipped"] += 1
                else:
                    counts["incomplete"] += 1
            else:
                pending_entries.append(entry)

        # Phase 2: Execute pending episodes (with Codex H2 pre-validation, PR#4 H3 cap pre-check, PR#4 H2 workers)
        def _run_one(entry: dict[str, Any]) -> None:
            ep_id = entry["episode_id"]
            ep_path = ep_dir / f"{ep_id}.jsonl"
            adapter = by_name[entry["model_setup_id"]]

            # Codex H2 fix: load & validate kitchen + sidecar + cached witness BEFORE spending!
            try:
                inst, sidecar = load_instance(instances_root / entry["instance_id"])
                if inst.full_sha256 != entry["instance_full_sha256"]:
                    raise ValueError(f"Instance hash mismatch for {entry['instance_id']} vs manifest")
                if entry.get("primary") is True:
                    if sidecar is None:
                        raise ValueError(f"Missing validation.json sidecar for primary instance {entry['instance_id']}")
                    if entry.get("validation_sha256") is not None and semantic_sha256(sidecar) != entry["validation_sha256"]:
                        raise ValueError(f"Validation sidecar digest mismatch for {entry['instance_id']}")
                    c_errs = validate_certified_instance(inst, sidecar)
                    if c_errs:
                        raise ValueError(f"Certified instance validation failed: {c_errs[0]}")
                    w_key = (inst.full_sha256, str(instances_root))
                    with io_lock:
                        cached_w = witness_cache.get(w_key)
                    if cached_w is None:
                        w_acts = [ToolCall(a["name"], dict(a["arguments"])) for a in sidecar.get("witness_actions", [])]
                        w_rep = replay_verify_witness(inst, w_acts)
                        cached_w = (bool(w_rep["ok"]), w_rep.get("reason"))
                        with io_lock:
                            witness_cache[w_key] = cached_w
                    if not cached_w[0]:
                        raise ValueError(f"Archived witness failed replay: {cached_w[1]}")
            except Exception as exc:
                with io_lock:
                    _append_run_ledger(
                        runs_jsonl,
                        {"event": "input_error", "episode_id": ep_id, "error": f"{type(exc).__name__}: {exc}"},
                    )
                    counts["input_errors"] += 1
                    if verbose:
                        print(f"  {ep_id}: INPUT_ERROR ({type(exc).__name__}: {exc})", flush=True)
                return

            # PR #4 H3 fix: check campaign budget BEFORE creating episode file so cap hit never wedges r0!
            if isinstance(adapter, OpenRouterToolAdapter) and ledger.cap_usd > 0.0:
                if not ledger.can_spend(adapter.min_turn_reserve_usd()):
                    with io_lock:
                        counts["skipped_cap"] += 1
                        if verbose:
                            print(
                                f"  [CAP_HIT SKIP] {ep_id}: committed=${ledger.committed_usd:.4f} / cap=${ledger.cap_usd:.4f}",
                                flush=True,
                            )
                    return

            with io_lock:
                _append_run_ledger(runs_jsonl, {"event": "started", "episode_id": ep_id, "attempt": entry["attempt"]})
            limits = manifest.get("harness_limits") or {}
            if manifest.get("limit_policy") == "per_instance":
                limit = max_actions_for_n(len(inst.orders))
                limits = {"max_actions": limit, "max_turns": limit}
            try:
                res = run_episode(
                    episode_id=ep_id,
                    campaign_id=manifest["campaign_id"],
                    instance=inst,
                    adapter=adapter,
                    episode_path=ep_path,
                    ledger=ledger,
                    attempt=int(entry["attempt"]),
                    source_hash=str(manifest.get("source_hash", "dev")),
                    early_stop=bool(limits.get("early_stop", True)),
                    max_actions=int(limits.get("max_actions", MAX_ACTIONS)),
                    max_turns=int(limits.get("max_turns", MAX_TURNS)),
                    stall_turns=int(limits.get("stall_turns", STALL_TURNS)),
                    pricing_ref=manifest.get("pricing_sha256"),
                )
            except Exception as exc:
                with io_lock:
                    _append_run_ledger(
                        runs_jsonl,
                        {
                            "event": "crashed",
                            "episode_id": ep_id,
                            "terminal": "runner_error",
                            "file_sha256": compute_episode_file_sha256(ep_path) if ep_path.exists() else None,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                    counts["executed"] += 1
                    if verbose:
                        print(f"  {ep_id}: CRASHED ({type(exc).__name__}: {exc})", flush=True)
                return

            with io_lock:
                w_snap = dict(witness_cache)
            ver = verify_episode(
                ep_path,
                instances_root=instances_root,
                manifest=manifest,
                witness_cache=w_snap,
                expected_episode_id=ep_id,
            )
            _atomic_write_json(ver_dir / f"{ep_id}.json", ver)
            with io_lock:
                witness_cache.update(w_snap)
                _append_run_ledger(
                    runs_jsonl,
                    {
                        "event": "finished" if res["runner_error"] is None else "crashed",
                        "episode_id": ep_id,
                        "terminal": res["terminal"],
                        "file_sha256": res["file_sha256"],
                        "error": res["runner_error"],
                    },
                )
                _append_run_ledger(
                    runs_jsonl,
                    {
                        "event": "verified" if ver["verified"] else "verification_failed",
                        "episode_id": ep_id,
                        "file_sha256": res["file_sha256"],
                        "scorable": ver["scorable"],
                        "errors": ver["errors"][:5],
                    },
                )
                counts["executed"] += 1
                if verbose:
                    usd_s = f" usd=${res['reported_usd']:.4f}" if res.get("reported_usd") is not None else ""
                    out_s = f" out={res['output_tokens']}" if res.get("output_tokens") is not None else ""
                    print(
                        f"  {ep_id}: term={res['terminal']:14s} served={res['served']}/{res['requested']} "
                        f"inv={res['invalids']} burn={res['burns']} acts={res['actions']:2d} "
                        f"emp={res.get('empty_turns', 0)} trn={res.get('truncated_turns', 0)}{out_s}{usd_s} verified={ver['verified']}",
                        flush=True,
                    )

        # Policy adapters carry mutable state per episode; keep parallel workers for stateless LLM adapters only
        has_policy_pending = any(isinstance(by_name[e["model_setup_id"]], PolicyAdapter) for e in pending_entries)
        if eff_workers > 1 and not has_policy_pending and len(pending_entries) > 1:
            with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                list(pool.map(_run_one, pending_entries))
        else:
            for entry in pending_entries:
                _run_one(entry)

    return {
        "campaign_id": manifest["campaign_id"],
        "executed": counts["executed"],
        "already_present": counts["skipped"],
        "incomplete": counts["incomplete"],
        "reconciled": counts["reconciled"],
        "skipped_cap": counts["skipped_cap"],
        "input_errors": counts["input_errors"],
        "reservations_reconciled": reservations_reconciled,
    }
