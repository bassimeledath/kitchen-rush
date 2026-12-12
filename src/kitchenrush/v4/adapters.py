"""Unified AgentAdapter interface: zero-API PolicyAdapter and crash-safe OpenRouterToolAdapter."""

from __future__ import annotations

import copy
import http.client
import json
import math
import os
import random
import socket
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .heuristics import ReferencePolicy
from .record import build_logical_request_payload, build_wire_http_body
from .schema import (
    MAX_BATCH_CALLS,
    TOOL_SCHEMAS,
    ToolCall,
    canonical_json,
    rules_text_for,
    semantic_sha256,
)

DEFAULT_MAX_TOKENS = 32768
DEFAULT_REQUEST_TIMEOUT_S = 600
MAX_PRE_SEND_RETRIES = 4


class ProviderError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        uncertain_billing: bool = False,
        reserved_usd: float = 0.0,
        context_overflow: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.uncertain_billing = uncertain_billing
        self.reserved_usd = float(reserved_usd)
        self.context_overflow = bool(context_overflow)


class CapExceededError(RuntimeError):
    """Raised when a per-attempt spend reservation cannot be granted under the campaign cap."""


@dataclass(frozen=True)
class ModelSpec:
    key: str
    model_id: str
    tier: str  # "small" | "medium" | "frontier"
    input_price_per_m: float
    output_price_per_m: float
    max_tokens: int = DEFAULT_MAX_TOKENS
    reasoning: dict[str, Any] | None = None
    temperature: float | None = None
    # "auto" selects provider default; explicit "none" disables caching (M4 fix)
    cache_policy: str = "auto"
    route_order: tuple[str, ...] | None = None
    tool_choice: str | None = None


@dataclass
class AttemptOutcome:
    request_id: str
    winning_attempt: bool
    calls: list[ToolCall]
    response: dict[str, Any] | None
    assistant_message_for_history: dict[str, Any] | None
    http_status: int | None
    error: str | None
    finish_reason: str | None
    turn_issue: str | None
    usage: dict[str, Any]
    cost: dict[str, Any]
    timing: dict[str, Any]
    served_by: dict[str, Any]
    uncertain_billing: bool = False
    reservation_id: str | None = None
    reserved_usd: float = 0.0


class AgentAdapter(ABC):
    adapter_type: str = "llm"  # "llm" | "policy"

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @property
    def metadata(self) -> dict[str, Any]:
        return {}

    def reset(self) -> None:
        pass


class PolicyAdapter(AgentAdapter):
    """Zero-API deterministic policy adapter (shares exact engine, logging, verifier, and metrics)."""

    adapter_type = "policy"

    def __init__(self, policy: ReferencePolicy) -> None:
        self.policy = policy

    @property
    def name(self) -> str:
        return self.policy.name

    @property
    def metadata(self) -> dict[str, Any]:
        return {
            "adapter_type": "policy",
            "policy_name": self.policy.name,
            "clairvoyant": self.policy.clairvoyant,
        }

    def reset(self) -> None:
        self.policy.reset()

    def choose(self, static_ctx: dict[str, Any], dyn_state: dict[str, Any]) -> list[ToolCall]:
        return self.policy.choose(static_ctx, dyn_state)


def _reject_nan_constant(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {val}")


def _reject_nonfinite_float(val: str) -> float:
    fv = float(val)
    if not math.isfinite(fv):
        raise ValueError(f"Non-finite JSON number: {val}")
    return fv


def _safe_nonneg_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv >= 0 else None


def _safe_nonneg_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if (math.isfinite(fv) and fv >= 0.0) else None


def _normalize_tool_call(raw_tc: dict[str, Any]) -> tuple[ToolCall, str | None]:
    """Always return a 1-to-1 ToolCall (name='' if malformed) so tool_call_id replies stay aligned (M4 & C2 fixes)."""
    fn = raw_tc.get("function") if isinstance(raw_tc.get("function"), dict) else {}
    name = fn.get("name")
    pid = raw_tc.get("id")
    if not isinstance(name, str) or not name:
        return ToolCall(name="", arguments={}, provider_call_id=pid), "missing function.name"
    raw_args = fn.get("arguments", "{}")
    if isinstance(raw_args, str):
        try:
            args = (
                json.loads(raw_args, parse_constant=_reject_nan_constant, parse_float=_reject_nonfinite_float)
                if raw_args.strip()
                else {}
            )
        except (json.JSONDecodeError, ValueError) as exc:
            return ToolCall(name=name, arguments={"__raw__": raw_args}, provider_call_id=pid), f"json parse error: {exc}"
        if not isinstance(args, dict):
            return ToolCall(name=name, arguments={"__raw__": raw_args}, provider_call_id=pid), "arguments must be a JSON object"
    elif isinstance(raw_args, dict):
        try:
            # Verify no NaN/Infinity nested inside dict arguments
            canonical_json(raw_args)
        except (TypeError, ValueError) as exc:
            return ToolCall(name=name, arguments={"__raw__": str(raw_args)}, provider_call_id=pid), f"invalid arguments: {exc}"
        args = dict(raw_args)
    else:
        return ToolCall(name=name, arguments={"__raw__": raw_args}, provider_call_id=pid), "arguments must be a JSON object"

    # Normalize v3 -> v4 parameter alias at single adapter boundary
    if name == "plate" and "recipe" in args and "recipe_id" not in args:
        args["recipe_id"] = args.pop("recipe")
    return ToolCall(name=name, arguments=args, provider_call_id=pid), None


def _parse_assistant_message(
    msg: dict[str, Any],
    *,
    finish_reason: str | None = None,
) -> tuple[list[ToolCall], dict[str, Any], list[str]]:
    """Parse tool calls (truncated to MAX_BATCH_CALLS) and build sanitized assistant_message_for_history (H1 & PR#4 H1 fixes)."""
    raw_tcs = msg.get("tool_calls")
    parse_errors: list[str] = []
    calls: list[ToolCall] = []
    kept_raw_tcs: list[dict[str, Any]] = []
    was_sliced = False

    if isinstance(raw_tcs, list):
        was_sliced = len(raw_tcs) > MAX_BATCH_CALLS
        for idx, tc in enumerate(raw_tcs[:MAX_BATCH_CALLS]):
            if not isinstance(tc, dict):
                parse_errors.append("non-dict tool_call entry")
                continue
            parsed, err = _normalize_tool_call(tc)
            if err:
                parse_errors.append(err)
            safe_tc = copy.deepcopy(tc)
            # H1 fix: guarantee valid string id, type, function.name, and JSON-object arguments in history
            if not isinstance(safe_tc.get("id"), str) or not safe_tc["id"]:
                safe_tc["id"] = f"malformed_tc_{idx}"
                parsed = ToolCall(name=parsed.name, arguments=parsed.arguments, provider_call_id=safe_tc["id"])
            if not isinstance(safe_tc.get("type"), str) or not safe_tc["type"]:
                safe_tc["type"] = "function"
            safe_fn = safe_tc.get("function") if isinstance(safe_tc.get("function"), dict) else {}
            if not isinstance(safe_fn.get("name"), str) or not safe_fn["name"]:
                safe_fn["name"] = "__invalid_tool__"
            if err is not None:
                safe_fn["arguments"] = canonical_json(parsed.arguments)
            elif not isinstance(safe_fn.get("arguments"), str):
                safe_fn["arguments"] = canonical_json(parsed.arguments)
            safe_tc["function"] = safe_fn
            kept_raw_tcs.append(safe_tc)
            calls.append(parsed)

    # Preserve content, sanitized tool_calls[:8], and provider reasoning payloads (strip on finish_reason=='length' & filter dropped IDs)
    content = msg.get("content")
    if not kept_raw_tcs and not (isinstance(content, str) and content.strip()):
        content = "(no tool calls)"
    asst_msg: dict[str, Any] = {"role": "assistant", "content": content}
    if kept_raw_tcs:
        asst_msg["tool_calls"] = kept_raw_tcs
    if finish_reason != "length":
        r_det = msg.get("reasoning_details")
        if isinstance(r_det, list) and r_det:
            if was_sliced and kept_raw_tcs:
                kept_ids = {tc["id"] for tc in kept_raw_tcs if isinstance(tc.get("id"), str)}
                filtered = [
                    item
                    for item in r_det
                    if not (isinstance(item, dict) and item.get("id") is not None and item.get("id") not in kept_ids)
                ]
                if filtered:
                    asst_msg["reasoning_details"] = filtered
            else:
                asst_msg["reasoning_details"] = r_det
        if msg.get("thinking") is not None:
            asst_msg["thinking"] = msg["thinking"]
    return calls, asst_msg, parse_errors


def _default_cache_policy(model_id: str) -> str:
    lower = model_id.lower()
    if lower.startswith("anthropic/"):
        return "anthropic_ephemeral_latest"
    if lower.startswith("google/"):
        return "google_ephemeral_latest"
    if lower.startswith("openai/"):
        return "openai_auto"
    return "none"


def load_openrouter_key(env_paths: tuple[Path, ...] | None = None) -> str:
    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        return key
    if env_paths is not None:
        candidates = env_paths
    else:
        parents = Path(__file__).resolve().parents
        cands = [Path(".env"), parents[3] / ".env"]
        # PR #4 M2 fix: support git worktrees under .worktrees/<name>/ where repo root is parents[5]
        if len(parents) > 5:
            cands.append(parents[5] / ".env")
        candidates = tuple(cands)
    for p in candidates:
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("OPENROUTER_API_KEY="):
                    val = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if val:
                        return val
    raise RuntimeError("OPENROUTER_API_KEY not set in environment or .env")


VALID_CACHE_POLICIES = frozenset({"none", "anthropic_ephemeral_latest", "google_ephemeral_latest", "openai_auto"})
_UNCERTAIN_HTTP_CODES = frozenset({408, 500, 502, 504, 520, 521, 522, 524})


def _classify_error(code: int | None, err_obj: Any) -> tuple[bool, bool]:
    """Classify provider/HTTP error into (safe_retry, known_non_billed) (shared by adapters & verify: H1 fix)."""
    # Outer HTTP 408/500/502/504/52x are ALWAYS uncertain billing, never non-billed
    if code in _UNCERTAIN_HTTP_CODES:
        return False, False

    parsed = err_obj
    if isinstance(err_obj, str):
        try:
            parsed = json.loads(err_obj)
        except json.JSONDecodeError:
            parsed = None

    err = parsed.get("error") if isinstance(parsed, dict) and "error" in parsed else parsed
    embedded_code: int | None = None
    msg = ""
    metadata: dict[str, Any] = {}
    if isinstance(err, dict):
        ec = err.get("code")
        if isinstance(ec, int) and not isinstance(ec, bool):
            embedded_code = ec
        elif isinstance(ec, str) and ec.strip().isdigit():
            embedded_code = int(ec.strip())
        msg = str(err.get("message", "")).lower()
        if isinstance(err.get("metadata"), dict):
            metadata = err["metadata"]
    elif isinstance(err, str):
        msg = err.lower()

    # Mid-stream / embedded 50x-408 markers are ALWAYS uncertain billing
    if embedded_code in _UNCERTAIN_HTTP_CODES or any(k in msg for k in ("mid-stream", "stream interrupted")):
        return False, False

    # Outer HTTP 429 (even when OpenRouter wraps upstream provider 429) -> safe retry, known non-billed
    if code == 429:
        return True, True

    # Outer HTTP 400/401/402/403/404/422 -> non-retryable, known non-billed
    if code in (400, 401, 402, 403, 404, 422):
        return False, True

    # For 503 / 200 / ambiguous status codes, reject upstream provider dispatch markers as uncertain
    has_upstream_provider = bool(metadata.get("provider_name")) or ("upstream" in str(metadata).lower())
    if has_upstream_provider or any(k in msg for k in ("provider returned error", "upstream")):
        return False, False

    # Embedded auth / credit / client errors (only when not upstream) -> non-retryable, known non-billed
    if (
        embedded_code in (400, 401, 402, 403, 404, 422)
        or any(k in msg for k in ("invalid api key", "insufficient credits", "unauthorized", "forbidden"))
    ):
        return False, True

    # Embedded 429 on non-429 status (non-upstream) -> safe retry, known non-billed (PR #4 H4 fix)
    if embedded_code == 429:
        return True, True

    # Confirmed pre-dispatch 503 (never upstream)
    pre_dispatch_phrases = (
        "no endpoints",
        "no allowed providers",
        "model is currently overloaded",
    )
    if code == 503 and any(k in msg for k in pre_dispatch_phrases):
        return True, True

    # Confirmed pre-dispatch HTTP-200 JSON error (non-billed, no auto-retry)
    if code == 200 and any(k in msg for k in ("no endpoints", "no allowed providers")):
        return False, True

    # Everything else (unconfirmed 503, unknown HTTP-200 error, etc.) -> uncertain billing
    return False, False


def _is_context_overflow_error(code: int | None, err_obj: Any) -> bool:
    """Detect model-caused context-window overflow HTTP 400s (Opus M4 fix)."""
    if code not in (400, 413, 422, 200, None):
        return False
    text = json.dumps(err_obj).lower() if isinstance(err_obj, dict) else str(err_obj or "").lower()
    if code == 200 and '"code": 400' not in text and '"code":400' not in text and "context_length_exceeded" not in text:
        return False
    phrases = (
        "context_length_exceeded",
        "maximum context length",
        "context length",
        "prompt is too long",
        "input is too long",
        "too many tokens",
        "exceeds the model's maximum",
        "token limit",
    )
    return any(p in text for p in phrases)


def _compute_retry_delay(attempt_idx: int, base_backoff_s: float, retry_after_raw: str | None = None) -> float:
    if base_backoff_s <= 0:
        return 0.0
    if retry_after_raw is not None:
        try:
            ra = float(retry_after_raw.strip())
            if math.isfinite(ra) and ra > 0:
                return min(120.0, ra)
        except ValueError:
            pass
    return min(60.0, base_backoff_s * (2 ** attempt_idx)) + random.uniform(0.2, 1.5)


def _is_confirmed_pre_dispatch_error(err_obj: Any) -> bool:
    """Backwards-compatible helper returning True iff err_obj is confirmed pre-dispatch non-billed."""
    _, known_non_billed = _classify_error(503, err_obj)
    return known_non_billed


def build_initial_delta(static_ctx: dict[str, Any], dyn_state: dict[str, Any]) -> list[dict[str, Any]]:
    rules_text, _ = rules_text_for(bool(static_ctx.get("allow_speculative_preparation", False)), static_ctx.get("protocol", ""))
    sys_text = f"{rules_text}\n\nKITCHEN_SPEC_JSON:\n{canonical_json(static_ctx)}"
    user_text = f"STATE_JSON:\n{canonical_json(dyn_state)}"
    return [
        {"role": "system", "content": sys_text},
        {"role": "user", "content": user_text},
    ]


def build_followup_delta(
    prev_asst_msg: dict[str, Any] | None,
    prev_actions: list[dict[str, Any]],
    dyn_state: dict[str, Any],
) -> list[dict[str, Any]]:
    delta: list[dict[str, Any]] = []
    by_pid = {
        a["provider_call_id"]: a
        for a in prev_actions
        if isinstance(a.get("provider_call_id"), str) and a.get("provider_call_id")
    }
    raw_tcs = (prev_asst_msg or {}).get("tool_calls") or []
    aligned = len(prev_actions) == len(raw_tcs)
    for idx, tc in enumerate(raw_tcs):
        if not isinstance(tc, dict):
            continue
        tc_id = tc.get("id")
        if not isinstance(tc_id, str) or not tc_id:
            continue
        # Match positionally first when aligned & IDs agree (L6 fix for duplicate tool_call.id),
        # otherwise match by provider_call_id.
        act = None
        if aligned and prev_actions[idx].get("provider_call_id") in (None, tc_id):
            act = prev_actions[idx]
        else:
            act = by_pid.get(tc_id)
            if act is None and not by_pid and idx < len(prev_actions):
                act = prev_actions[idx]
        if act is not None:
            payload = {
                "status": act["status"],
                "reason_code": act.get("reason_code"),
                "note": act.get("note"),
            }
        else:
            payload = {"status": "cancelled", "reason_code": None, "note": "cancelled"}
        delta.append({"role": "tool", "tool_call_id": tc_id, "content": canonical_json(payload)})
    if prev_asst_msg is not None and not raw_tcs:
        pending_note = " and more orders will still arrive" if dyn_state.get("more_orders_pending") else ""
        nudge = (
            f"No tool calls were executed on the last turn. The episode is still active{pending_note}. "
            "You MUST call 1 to 8 tools every turn (use bounded wait(seconds) calls to advance time until new orders arrive or cooking finishes).\n"
        )
        delta.append({"role": "user", "content": f"{nudge}STATE_JSON:\n{canonical_json(dyn_state)}"})
    else:
        delta.append({"role": "user", "content": f"STATE_JSON:\n{canonical_json(dyn_state)}"})
    return delta


class OpenRouterToolAdapter(AgentAdapter):
    """Native batched tool-calling adapter with strict H3/H4 pre-send retry vs. uncertain billing."""

    ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
    adapter_type = "llm"

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str | None = None,
        timeout: int = DEFAULT_REQUEST_TIMEOUT_S,
        transport: Callable[[dict[str, Any], int], tuple[int, dict[str, Any]]] | None = None,
        max_pre_send_retries: int = 2,
        retry_backoff_s: float = 4.0,
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.spec = spec
        self._api_key = api_key
        self.timeout = timeout
        self._transport = transport
        if type(max_pre_send_retries) is not int or not (0 <= max_pre_send_retries <= MAX_PRE_SEND_RETRIES):
            raise ValueError(
                f"max_pre_send_retries must be an int in [0, {MAX_PRE_SEND_RETRIES}], got {max_pre_send_retries!r}"
            )
        self.max_pre_send_retries = max_pre_send_retries
        self.retry_backoff_s = float(retry_backoff_s)
        self._extra_metadata = dict(extra_metadata) if extra_metadata else {}
        self.cache_policy = _default_cache_policy(spec.model_id) if spec.cache_policy == "auto" else spec.cache_policy
        if self.cache_policy not in VALID_CACHE_POLICIES:
            raise ValueError(f"Unknown cache_policy {self.cache_policy!r}; valid: {sorted(VALID_CACHE_POLICIES)}")
        reasoning_enabled = bool(
            spec.reasoning
            and spec.reasoning.get("enabled") is not False
            and spec.reasoning.get("effort") != "none"
        )
        # PR #4 M3 fix: reject non-default temperature alongside enabled reasoning
        if reasoning_enabled and spec.temperature is not None:
            raise ValueError(
                f"ModelSpec {spec.key!r} sets temperature={spec.temperature} with enabled reasoning"
            )
        if spec.tool_choice is not None:
            self.tool_choice = spec.tool_choice
        else:
            lower_id = spec.model_id.lower()
            if lower_id.startswith("anthropic/") and (reasoning_enabled or ":thinking" in lower_id):
                self.tool_choice = "auto"
            else:
                self.tool_choice = "required"

    def ensure_ready(self) -> None:
        if self._transport is None and not self._api_key:
            self._api_key = load_openrouter_key()

    @property
    def name(self) -> str:
        return self.spec.key

    @property
    def metadata(self) -> dict[str, Any]:
        meta = {
            "adapter_type": "llm",
            "model_id": self.spec.model_id,
            "tier": self.spec.tier,
            "max_tokens": self.spec.max_tokens,
            "reasoning": self.spec.reasoning,
            "temperature": self.spec.temperature,
            "cache_policy": self.cache_policy,
            "tool_choice": self.tool_choice,
            "route_order": list(self.spec.route_order) if self.spec.route_order else None,
            "input_price_per_m": self.spec.input_price_per_m,
            "output_price_per_m": self.spec.output_price_per_m,
        }
        for k, v in self._extra_metadata.items():
            if k not in meta:
                meta[k] = v
        return meta

    def build_params(self) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.spec.model_id,
            "max_tokens": self.spec.max_tokens,
            "tool_choice": self.tool_choice,
            "cache_policy": self.cache_policy,
        }
        if self.spec.temperature is not None:
            params["temperature"] = self.spec.temperature
        if self.spec.reasoning is not None:
            params["reasoning"] = dict(self.spec.reasoning)
        if self.spec.route_order:
            params["provider"] = {
                "order": list(self.spec.route_order),
                "allow_fallbacks": False,
                "require_parameters": True,
            }
        return params

    def build_initial_delta(self, static_ctx: dict[str, Any], dyn_state: dict[str, Any]) -> list[dict[str, Any]]:
        return build_initial_delta(static_ctx, dyn_state)

    def build_followup_delta(
        self,
        prev_asst_msg: dict[str, Any] | None,
        prev_actions: list[dict[str, Any]],
        dyn_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        return build_followup_delta(prev_asst_msg, prev_actions, dyn_state)

    def estimate_payload_reserve_usd(self, wire_body_bytes: bytes) -> float:
        est_in_tok = max(1000, len(wire_body_bytes) // 3)
        return (est_in_tok * 1.25 * self.spec.input_price_per_m + self.spec.max_tokens * self.spec.output_price_per_m) / 1e6

    def min_turn_reserve_usd(self) -> float:
        """Conservative baseline single-turn reserve for pre-episode budget gating (PR #4 H3)."""
        return (4000 * 1.25 * self.spec.input_price_per_m + self.spec.max_tokens * self.spec.output_price_per_m) / 1e6

    def _send_http(self, http_body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if self._transport is not None:
            return self._transport(http_body, self.timeout)
        api_key = self._api_key or load_openrouter_key()
        body_bytes = canonical_json(http_body).encode("utf-8")
        req = urllib.request.Request(
            self.ENDPOINT,
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/bassimeledath/kitchen-rush",
                "X-Title": "Kitchen Rush v4",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return int(resp.status), json.loads(
                resp.read().decode("utf-8"),
                parse_constant=_reject_nan_constant,
                parse_float=_reject_nonfinite_float,
            )

    def execute_turn(
        self,
        *,
        episode_id: str,
        turn: int,
        tick: int,
        state_hash: str,
        observation_sha256: str,
        logical_messages: list[dict[str, Any]],
        delta: list[dict[str, Any]],
        recorder: Any,
        reserve_attempt: Callable[[float, str], tuple[bool, str | None, str]],
        release_attempt: Callable[[str | None, bool, str], None],
    ) -> AttemptOutcome:
        """Persist request_intent pre-send, perform H3/H4-compliant retries, persist model_response pre-exec."""
        # C2 fix: fail fast before reserving spend or writing request_intent if API key is missing
        if self._transport is None and not self._api_key:
            self._api_key = load_openrouter_key()
        params = self.build_params()
        cand_messages = logical_messages + delta
        logical_payload = build_logical_request_payload(cand_messages, params, getattr(recorder, "tool_schemas", TOOL_SCHEMAS))
        full_sha = semantic_sha256(logical_payload)
        http_body = build_wire_http_body(logical_payload, self.cache_policy)
        wire_sha = semantic_sha256(http_body)
        reserve_usd = self.estimate_payload_reserve_usd(canonical_json(http_body).encode("utf-8"))

        empty_usage = {
            "input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
        }

        last_err: ProviderError | None = None
        for attempt_idx in range(self.max_pre_send_retries + 1):
            req_id = f"{episode_id}:t{turn}:a{attempt_idx}"
            ok_res, res_id, cap_msg = reserve_attempt(reserve_usd, req_id)
            if not ok_res:
                raise CapExceededError(cap_msg)

            # 1. FSYNC request_intent BEFORE network send!
            recorder.write_request_intent(
                turn=turn,
                request_id=req_id,
                tick=tick,
                state_hash=state_hash,
                observation_sha256=observation_sha256,
                delta=delta,
                params=params,
                full_sha256=full_sha,
                wire_sha256=wire_sha,
                spend_reservation_usd=round(reserve_usd, 6),
            )

            sent_wall = round(time.time(), 6)
            t0 = time.monotonic()
            try:
                http_status, raw = self._send_http(http_body)
                latency_s = round(time.monotonic() - t0, 4)
                recv_wall = round(time.time(), 6)
            except urllib.error.HTTPError as exc:
                latency_s = round(time.monotonic() - t0, 4)
                recv_wall = round(time.time(), 6)
                # H1, H3 & L3 fixes: guard exc.read(), always close handle, persist full bounded error_body
                try:
                    raw_err_body = exc.read(65536).decode("utf-8", errors="replace")
                except (OSError, TimeoutError, http.client.HTTPException):
                    raw_err_body = ""
                finally:
                    try:
                        exc.close()
                    except Exception:
                        pass
                err_body = raw_err_body[:400]
                code = int(exc.code)
                retry_after = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
                safe_retry, known_non_billed = _classify_error(code, raw_err_body)
                ctx_overflow = _is_context_overflow_error(code, raw_err_body)
                uncertain = not known_non_billed
                # Codex H1 fix: persist model_response BEFORE releasing spend reservation
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=None,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=code,
                    error=f"HTTP {code}: {err_body}",
                    error_body=raw_err_body,
                    finish_reason=None,
                    turn_issue="context_overflow" if ctx_overflow else "http_error",
                    usage=empty_usage,
                    cost={
                        "reported_usd": 0.0 if known_non_billed else None,
                        "cost_source": "non_billed" if known_non_billed else "uncertain",
                        "list_usd": None,
                        "price_id": self.spec.key,
                    },
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": self.spec.model_id, "provider": None},
                    uncertain_billing=uncertain,
                    winning_attempt=False,
                )
                release_attempt(res_id, uncertain, f"HTTP {code}: {err_body}")
                if safe_retry and attempt_idx < self.max_pre_send_retries:
                    last_err = ProviderError(f"HTTP {code}: {err_body}", code, uncertain_billing=False, reserved_usd=0.0)
                    delay = _compute_retry_delay(attempt_idx, self.retry_backoff_s, retry_after)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise ProviderError(
                    f"HTTP {code}: {err_body}",
                    code,
                    uncertain_billing=uncertain,
                    reserved_usd=reserve_usd if uncertain else 0.0,
                    context_overflow=ctx_overflow,
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                latency_s = round(time.monotonic() - t0, 4)
                recv_wall = round(time.time(), 6)
                pre_send = isinstance(exc, urllib.error.URLError) and isinstance(
                    exc.reason, (socket.gaierror, ConnectionRefusedError)
                )
                error_kind = (
                    f"URLError:{type(exc.reason).__name__}"
                    if isinstance(exc, urllib.error.URLError)
                    else type(exc).__name__
                )
                uncertain = not pre_send
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=None,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=None,
                    error=f"Transport/stream error: {exc}",
                    error_kind=error_kind,
                    finish_reason=None,
                    turn_issue="transport_error",
                    usage=empty_usage,
                    cost={
                        "reported_usd": 0.0 if pre_send else None,
                        "cost_source": "non_billed" if pre_send else "uncertain",
                        "list_usd": None,
                        "price_id": self.spec.key,
                    },
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": self.spec.model_id, "provider": None},
                    uncertain_billing=uncertain,
                    winning_attempt=False,
                )
                release_attempt(res_id, uncertain, f"Transport/stream error: {exc}")
                if pre_send and attempt_idx < self.max_pre_send_retries:
                    last_err = ProviderError(f"Pre-send transport error: {exc}", uncertain_billing=False, reserved_usd=0.0)
                    delay = _compute_retry_delay(attempt_idx, self.retry_backoff_s)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise ProviderError(
                    f"Transport/stream error: {exc}", uncertain_billing=uncertain, reserved_usd=reserve_usd if uncertain else 0.0
                ) from exc

            # Check truthy JSON error (H1, H3, PR#4 H4 & Opus M4 fixes)
            if isinstance(raw, dict) and raw.get("error"):
                err_str = str(raw["error"])[:400]
                safe_retry, known_non_billed = _classify_error(http_status, raw)
                ctx_overflow = _is_context_overflow_error(http_status, raw)
                uncertain = not known_non_billed
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=raw,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=http_status,
                    error=err_str,
                    finish_reason=None,
                    turn_issue="context_overflow" if ctx_overflow else "provider_json_error",
                    usage=empty_usage,
                    cost={
                        "reported_usd": 0.0 if known_non_billed else None,
                        "cost_source": "non_billed" if known_non_billed else "uncertain",
                        "list_usd": None,
                        "price_id": self.spec.key,
                    },
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": self.spec.model_id, "provider": raw.get("provider")},
                    uncertain_billing=uncertain,
                    winning_attempt=False,
                )
                release_attempt(res_id, uncertain, f"Provider JSON error: {err_str}")
                if safe_retry and attempt_idx < self.max_pre_send_retries:
                    last_err = ProviderError(f"Provider JSON error: {err_str}", http_status, uncertain_billing=False, reserved_usd=0.0)
                    delay = _compute_retry_delay(attempt_idx, self.retry_backoff_s)
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise ProviderError(
                    f"Provider JSON error: {err_str}",
                    http_status,
                    uncertain_billing=uncertain,
                    reserved_usd=reserve_usd if uncertain else 0.0,
                    context_overflow=ctx_overflow,
                )

            choices = raw.get("choices") if isinstance(raw, dict) else None
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                release_attempt(res_id, True, "Empty or malformed choices in provider response")
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=raw if isinstance(raw, dict) else None,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=http_status,
                    error="Empty or malformed choices",
                    finish_reason=None,
                    turn_issue="empty_choices",
                    usage=empty_usage,
                    cost={"reported_usd": None, "cost_source": "uncertain", "list_usd": None, "price_id": self.spec.key},
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": self.spec.model_id, "provider": raw.get("provider") if isinstance(raw, dict) else None},
                    uncertain_billing=True,
                    winning_attempt=False,
                )
                raise ProviderError("Empty or malformed choices in response", http_status, uncertain_billing=True, reserved_usd=reserve_usd)

            choice = choices[0]
            # M2 fix: OpenRouter mid-generation error inside choices[0] (error or finish_reason == "error")
            if choice.get("error") or choice.get("finish_reason") == "error":
                err_str = str(choice.get("error") or "choice finish_reason=error")[:400]
                release_attempt(res_id, True, f"Mid-generation provider error: {err_str}")
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=raw,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=http_status,
                    error=err_str,
                    finish_reason=choice.get("finish_reason"),
                    turn_issue="provider_json_error",
                    usage=empty_usage,
                    cost={"reported_usd": None, "cost_source": "uncertain", "list_usd": None, "price_id": self.spec.key},
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": raw.get("model") or self.spec.model_id, "provider": raw.get("provider")},
                    uncertain_billing=True,
                    winning_attempt=False,
                )
                raise ProviderError(
                    f"Mid-generation provider error: {err_str}", http_status, uncertain_billing=True, reserved_usd=reserve_usd
                )
            raw_msg = choice.get("message")
            if not isinstance(raw_msg, dict):
                release_attempt(res_id, True, "Missing or malformed choices[0].message in provider response")
                recorder.write_model_response(
                    turn=turn,
                    request_id=req_id,
                    response=raw,
                    assistant_message_for_history=None,
                    batch=[],
                    http_status=http_status,
                    error="Missing or malformed choices[0].message",
                    finish_reason=choice.get("finish_reason"),
                    turn_issue="malformed_message",
                    usage=empty_usage,
                    cost={"reported_usd": None, "cost_source": "uncertain", "list_usd": None, "price_id": self.spec.key},
                    timing={"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s},
                    served_by={"model": raw.get("model") or self.spec.model_id, "provider": raw.get("provider")},
                    uncertain_billing=True,
                    winning_attempt=False,
                )
                raise ProviderError(
                    "Missing or malformed choices[0].message in response",
                    http_status,
                    uncertain_billing=True,
                    reserved_usd=reserve_usd,
                )
            msg = raw_msg
            calls, asst_msg, parse_errors = _parse_assistant_message(msg, finish_reason=choice.get("finish_reason"))
            usage_raw = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
            in_tok = _safe_nonneg_int(usage_raw.get("prompt_tokens"))
            out_tok = _safe_nonneg_int(usage_raw.get("completion_tokens"))
            p_det = usage_raw.get("prompt_tokens_details") if isinstance(usage_raw.get("prompt_tokens_details"), dict) else {}
            c_det = usage_raw.get("completion_tokens_details") if isinstance(usage_raw.get("completion_tokens_details"), dict) else {}
            cache_read = _safe_nonneg_int(p_det.get("cached_tokens"))
            cache_write = _safe_nonneg_int(p_det.get("cache_write_tokens"))
            reason_tok = _safe_nonneg_int(c_det.get("reasoning_tokens"))

            list_usd = (
                (in_tok * self.spec.input_price_per_m + out_tok * self.spec.output_price_per_m) / 1e6
                if (in_tok is not None and out_tok is not None)
                else None
            )
            parsed_cost = _safe_nonneg_finite_float(usage_raw.get("cost"))
            if parsed_cost is not None:
                reported_usd = parsed_cost
                cost_source = "provider"
            else:
                reported_usd = None
                cost_source = "missing"

            usage_obj = {
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "reasoning_tokens": reason_tok,
                "cache_read_tokens": cache_read,
                "cache_write_tokens": cache_write,
            }
            cost_obj = {
                "reported_usd": reported_usd,
                "cost_source": cost_source,
                "list_usd": round(list_usd, 8) if list_usd is not None else None,
                "price_id": self.spec.key,
            }
            timing_obj = {"sent_wall": sent_wall, "received_wall": recv_wall, "latency_s": latency_s}
            served_by = {"model": raw.get("model") or self.spec.model_id, "provider": raw.get("provider")}
            batch_dicts = [
                {
                    "name": c.name,
                    "arguments": dict(c.arguments) if isinstance(c.arguments, dict) else {"__raw__": c.arguments},
                    "provider_call_id": c.provider_call_id,
                }
                for c in calls
            ]
            turn_issue = "; ".join(parse_errors) if parse_errors else ("empty_batch" if not calls else None)

            # 2. FSYNC model_response BEFORE executing tools!
            recorder.write_model_response(
                turn=turn,
                request_id=req_id,
                response=raw,
                assistant_message_for_history=asst_msg,
                batch=batch_dicts,
                http_status=http_status,
                error=None,
                finish_reason=choice.get("finish_reason"),
                turn_issue=turn_issue,
                usage=usage_obj,
                cost=cost_obj,
                timing=timing_obj,
                served_by=served_by,
                uncertain_billing=False,
                winning_attempt=True,
            )

            return AttemptOutcome(
                request_id=req_id,
                winning_attempt=True,
                calls=calls,
                response=raw,
                assistant_message_for_history=asst_msg,
                http_status=http_status,
                error=None,
                finish_reason=choice.get("finish_reason"),
                turn_issue=turn_issue,
                usage=usage_obj,
                cost=cost_obj,
                timing=timing_obj,
                served_by=served_by,
                uncertain_billing=False,
                reservation_id=res_id,
                reserved_usd=reserve_usd,
            )

        raise last_err or ProviderError("Exhausted pre-send retries", uncertain_billing=False, reserved_usd=0.0)
