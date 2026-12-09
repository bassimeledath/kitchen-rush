#!/usr/bin/env python3
"""Local CLI smoke-test runner for Kitchen Rush v4 (zero OpenRouter API calls).

Drives real Kitchen Rush v4 episodes through the full frozen harness
(KitchenEnv -> EpisodeRecorder -> verify_campaign -> SQLite index -> REPORT.md)
using local subscription CLIs (`claude`, `codex`, `gemini`, `copilot`) instead of OpenRouter API
calls. Intended strictly for local development & smoke testing (non-canonical
compared to OpenRouter API campaigns).

Examples:
  # Dry-run all local CLI adapters offline (no external CLI calls):
  python scripts/local_cli_smoke_v4.py --dry-run

  # Live local CLI smoke run with Claude + Codex + Gemini on 1 certified L1 kitchen:
  python scripts/local_cli_smoke_v4.py \
      --models claude:sonnet:medium,codex:gpt-6.2-sol:medium,gemini:gemini-2.5-pro \
      --levels L1 --seeds-per-level 1

  # Live run with three models billed through GitHub Copilot:
  python scripts/local_cli_smoke_v4.py \
      --models copilot:gpt-6.2-sol:low,copilot:claude-opus-5.5:low,copilot:gemini-4-neon:low \
      --levels L1 --seeds-per-level 1 --include-baselines ""
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kitchenrush.v4.adapters import ModelSpec, OpenRouterToolAdapter, PolicyAdapter  # noqa: E402
from kitchenrush.v4.generator import generate_level_kitchen, load_instance, save_instance  # noqa: E402
from kitchenrush.v4.heuristics import make_online_policy  # noqa: E402
from kitchenrush.v4.index import build_index  # noqa: E402
from kitchenrush.v4.metrics import format_markdown_report, summarize_from_db  # noqa: E402
from kitchenrush.v4.runner import create_campaign, resume_campaign  # noqa: E402
from kitchenrush.v4.schema import MAX_BATCH_CALLS, TOOL_SCHEMAS, parse_level_number  # noqa: E402
from kitchenrush.v4.verify import verify_campaign  # noqa: E402

TOOL_NAMES = [t["function"]["name"] for t in TOOL_SCHEMAS]

# Strict JSON Schema accepted by OpenAI/Codex --output-schema, Claude --json-schema, and Gemini prompts.
# Uses `arguments_json` (JSON-encoded object string) because strict mode forbids open `additionalProperties`.
CLI_TOOL_CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tool_calls"],
    "properties": {
        "tool_calls": {
            "type": "array",
            "maxItems": MAX_BATCH_CALLS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["name", "arguments_json"],
                "properties": {
                    "name": {"type": "string", "enum": TOOL_NAMES},
                    "arguments_json": {"type": "string"},
                },
            },
        }
    },
}


@dataclass(frozen=True)
class CLIBackendSpec:
    backend: str  # "claude" | "codex" | "gemini" | "copilot"
    model: str
    effort: str | None = None
    binary: str | None = None

    @property
    def setup_key(self) -> str:
        base = f"cli:{self.backend}:{self.model}"
        return f"{base}:{self.effort}" if self.effort else base

    @property
    def model_id(self) -> str:
        return f"local-cli/{self.backend}/{self.model}"


def parse_cli_model_spec(raw: str, *, bin_overrides: dict[str, str] | None = None) -> CLIBackendSpec:
    """Parse `<backend>[:<model>[:<effort>]]` into a CLIBackendSpec."""
    parts = [p.strip() for p in raw.split(":")]
    if not parts or not parts[0]:
        raise ValueError(f"Empty model spec: {raw!r}")
    backend = parts[0].lower()
    defaults = {
        "claude": ("sonnet", "medium"),
        "codex": ("gpt-6.2-sol", "medium"),
        "gemini": ("gemini-2.5-pro", None),
        "copilot": ("gpt-6.2-sol", None),
    }
    if backend not in defaults:
        raise ValueError(f"Unsupported CLI backend {backend!r}; expected one of {sorted(defaults)}")
    def_model, def_effort = defaults[backend]
    model = parts[1] if len(parts) >= 2 and parts[1] else def_model
    effort = parts[2] if len(parts) >= 3 and parts[2] else def_effort
    if effort in ("none", "default", "-"):
        effort = None
    binary = (bin_overrides or {}).get(backend)
    return CLIBackendSpec(backend=backend, model=model, effort=effort, binary=binary)


def _flatten_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
            else:
                chunks.append(json.dumps(part, ensure_ascii=False))
        return "\n".join(chunks)
    return json.dumps(content, ensure_ascii=False)


def render_http_body_to_cli_prompt(http_body: dict[str, Any]) -> tuple[str, str]:
    """Convert an OpenRouter-style http_body into (system_prompt, user_transcript_prompt)."""
    messages = http_body.get("messages") or []
    tools = http_body.get("tools") or TOOL_SCHEMAS

    system_parts: list[str] = []
    transcript_lines: list[str] = [
        f"You are playing Kitchen Rush v4. Choose the next batch of 1 to {MAX_BATCH_CALLS} tool calls.",
        "Available tool schemas (JSON):",
        json.dumps(tools, separators=(",", ":"), ensure_ascii=False),
        "",
        "Conversation transcript so far:",
    ]
    for msg in messages:
        role = msg.get("role", "user")
        text = _flatten_content(msg.get("content"))
        if role == "system":
            if text:
                system_parts.append(text)
            continue
        if role == "assistant":
            tcs = msg.get("tool_calls") or []
            if tcs:
                compact_tcs = [
                    {
                        "id": tc.get("id"),
                        "name": (tc.get("function") or {}).get("name"),
                        "arguments": (tc.get("function") or {}).get("arguments"),
                    }
                    for tc in tcs
                ]
                transcript_lines.append(f"[ASSISTANT tool_calls] {json.dumps(compact_tcs, ensure_ascii=False)}")
            elif text:
                transcript_lines.append(f"[ASSISTANT] {text}")
            continue
        if role == "tool":
            tid = msg.get("tool_call_id", "")
            transcript_lines.append(f"[TOOL_RESULT id={tid}] {text}")
            continue
        transcript_lines.append(f"[{role.upper()}] {text}")

    transcript_lines.extend([
        "",
        "Respond ONLY with a valid JSON object matching this exact schema (no prose, no markdown fences):",
        '{"tool_calls":[{"name":"<tool_name>","arguments_json":"{...}"}]}',
        f"Rules: emit between 1 and {MAX_BATCH_CALLS} tool calls; arguments_json MUST be a JSON-encoded object string.",
    ])

    system_prompt = "\n\n".join(system_parts) if system_parts else (
        "You are an expert Kitchen Rush v4 player. Output strictly valid JSON matching the requested schema."
    )
    return system_prompt, "\n".join(transcript_lines)


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Extract a JSON object from raw CLI output, fenced code blocks, or embedded JSON (preferring tool_calls)."""
    s = text.strip()
    if not s:
        return None
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    fallback: dict[str, Any] | None = None
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.DOTALL):
        try:
            obj = json.loads(m.group(1))
            if isinstance(obj, dict):
                if "tool_calls" in obj:
                    return obj
                if fallback is None:
                    fallback = obj
        except json.JSONDecodeError:
            continue
    if fallback is not None:
        return fallback

    # Fallback: raw_decode scan from last '{' backwards (handles unfenced trailing prose)
    dec = json.JSONDecoder()
    starts = [i for i, ch in enumerate(s) if ch == "{"]
    for idx in reversed(starts):
        try:
            obj, _ = dec.raw_decode(s, idx)
            if isinstance(obj, dict):
                if "tool_calls" in obj:
                    return obj
                if fallback is None:
                    fallback = obj
        except json.JSONDecodeError:
            continue
    return fallback


def _normalize_cli_tool_calls(payload: dict[str, Any] | None, turn_seq: int) -> list[dict[str, Any]]:
    """Convert parsed CLI JSON payload into OpenRouter-style assistant.tool_calls list."""
    if not isinstance(payload, dict):
        return []
    raw_calls = payload.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []

    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_calls[:MAX_BATCH_CALLS]):
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        if "arguments_json" in item and isinstance(item["arguments_json"], str):
            args_str = item["arguments_json"]
        elif "arguments" in item:
            raw_args = item["arguments"]
            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, separators=(",", ":"))
        else:
            args_str = "{}"
        out.append({
            "id": f"cli_tc_{turn_seq}_{idx}",
            "type": "function",
            "function": {"name": name, "arguments": args_str},
        })
    return out


class LocalCLITransport:
    """Pluggable OpenRouterToolAdapter transport backed by local model CLIs."""

    def __init__(
        self,
        cli_spec: CLIBackendSpec,
        *,
        dry_run: bool = False,
        runner_fn: Callable[[list[str], str, int, Path], subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.cli_spec = cli_spec
        self.dry_run = dry_run
        self._runner_fn = runner_fn
        self._turn_seq = itertools.count(1)

    def resolve_binary(self) -> str:
        if self.cli_spec.binary:
            return self.cli_spec.binary
        found = shutil.which(self.cli_spec.backend)
        if not found:
            hints = {
                "claude": "Install Claude Code CLI and run `claude /login`.",
                "codex": "Install Codex CLI (`brew install --cask codex`) and run `codex login`.",
                "gemini": "Install Gemini CLI (`npm install -g @google/gemini-cli` or `brew install gemini-cli`) and sign in.",
                "copilot": "Install GitHub Copilot CLI and run `copilot login`.",
            }
            raise FileNotFoundError(
                f"Local CLI binary {self.cli_spec.backend!r} not found on PATH. {hints.get(self.cli_spec.backend, '')}"
            )
        return found

    def _run_subprocess(self, cmd: list[str], stdin_text: str, timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env.pop("OPENROUTER_API_KEY", None)
        last_proc: subprocess.CompletedProcess[str] | None = None
        for attempt in range(3):
            for cleanup_flag in ("--usage-output-file", "-o"):
                if cleanup_flag in cmd:
                    fidx = cmd.index(cleanup_flag) + 1
                    if fidx < len(cmd):
                        try:
                            Path(cmd[fidx]).unlink(missing_ok=True)
                        except OSError:
                            pass
            if self._runner_fn is not None:
                proc = self._runner_fn(cmd, stdin_text, timeout, cwd)
            else:
                proc = subprocess.run(
                    cmd,
                    input=stdin_text,
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                    cwd=str(cwd),
                    env=env,
                    check=False,
                )
            last_proc = proc
            if proc.returncode == 0:
                return proc
            combined_low = f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
            if any(
                tok in combined_low
                for tok in (
                    "usage limit",
                    "quota",
                    "upgrade to pro",
                    "login",
                    "not logged in",
                    "premium request",
                    "rate limit",
                    "invalid model",
                    "not available",
                    "unknown option",
                    "unrecognized",
                    "invalid option",
                    "unauthorized",
                    "authentication",
                    "permission denied",
                )
            ):
                return proc
            if attempt < 2 and self._runner_fn is None:
                time.sleep(1.5 * (attempt + 1))
        assert last_proc is not None
        return last_proc

    def _invoke_claude(self, system_prompt: str, user_prompt: str, timeout: int, tmp_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        binary = self.resolve_binary()
        cmd = [
            binary,
            "-p",
            "--model",
            self.cli_spec.model,
            "--tools",
            "",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(CLI_TOOL_CALL_SCHEMA, separators=(",", ":")),
            "--system-prompt",
            system_prompt,
        ]
        if self.cli_spec.effort:
            cmd.extend(["--effort", self.cli_spec.effort])
        proc = self._run_subprocess(cmd, user_prompt, timeout, tmp_dir)
        if proc.returncode != 0:
            raise RuntimeError(f"claude CLI exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")

        envelope = _extract_json_object(proc.stdout) or {}
        structured = envelope.get("structured_output")
        if isinstance(structured, dict):
            parsed = structured
        else:
            parsed = _extract_json_object(str(envelope.get("result") or proc.stdout))

        usage_raw = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
        has_in = any(usage_raw.get(k) is not None for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
        in_tok = (
            int(usage_raw.get("input_tokens") or 0)
            + int(usage_raw.get("cache_creation_input_tokens") or 0)
            + int(usage_raw.get("cache_read_input_tokens") or 0)
            if has_in
            else None
        )
        out_tok = int(usage_raw["output_tokens"]) if usage_raw.get("output_tokens") is not None else None
        cache_tok = int(usage_raw["cache_read_input_tokens"]) if usage_raw.get("cache_read_input_tokens") is not None else None
        usage: dict[str, Any] = {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "prompt_tokens_details": {"cached_tokens": cache_tok},
        }
        return parsed, usage, proc.stdout[:1000]

    def _invoke_codex(self, system_prompt: str, user_prompt: str, timeout: int, tmp_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        binary = self.resolve_binary()
        schema_path = tmp_dir / "tool_calls_schema.json"
        out_path = tmp_dir / "last_message.json"
        schema_path.write_text(json.dumps(CLI_TOOL_CALL_SCHEMA, indent=2), encoding="utf-8")

        cmd = [
            binary,
            "exec",
            "-m",
            self.cli_spec.model,
            "-s",
            "read-only",
            "-C",
            str(tmp_dir),
            "--skip-git-repo-check",
            "--ephemeral",
            "--json",
            "--output-schema",
            str(schema_path),
            "-o",
            str(out_path),
            "-",
        ]
        if self.cli_spec.effort:
            cmd.extend(["-c", f"model_reasoning_effort={self.cli_spec.effort}"])

        combined_prompt = f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}"
        proc = self._run_subprocess(cmd, combined_prompt, timeout, tmp_dir)
        if proc.returncode != 0:
            raise RuntimeError(f"codex CLI exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")

        raw_last = out_path.read_text(encoding="utf-8") if out_path.exists() else proc.stdout
        parsed = _extract_json_object(raw_last)

        # Extract token usage from Codex --json JSONL events if present (never fabricate zeros when absent)
        in_tok: int | None = None
        out_tok: int | None = None
        cached_tok: int | None = None
        for line in proc.stdout.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict) and isinstance(ev.get("usage"), dict):
                u = ev["usage"]
                if u.get("input_tokens") is not None:
                    in_tok = int(u["input_tokens"])
                if u.get("output_tokens") is not None:
                    out_tok = int(u["output_tokens"])
                if u.get("cached_input_tokens") is not None:
                    cached_tok = int(u["cached_input_tokens"])

        usage: dict[str, Any] = {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "prompt_tokens_details": {"cached_tokens": cached_tok},
        }
        return parsed, usage, raw_last[:1000]

    def _invoke_gemini(self, system_prompt: str, user_prompt: str, timeout: int, tmp_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        binary = self.resolve_binary()
        # Codex H4 / Opus L3 fix: deny all host tools via temporary Gemini CLI --admin-policy
        policy_path = tmp_dir / "deny_all_tools.toml"
        policy_path.write_text(
            '[[rule]]\ntoolName = "*"\ndecision = "deny"\npriority = 999\n',
            encoding="utf-8",
        )
        cmd = [
            binary,
            "-m",
            self.cli_spec.model,
            "--admin-policy",
            str(policy_path),
            "-o",
            "json",
            "-p",
            "",
        ]
        combined_prompt = f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}"
        proc = self._run_subprocess(cmd, combined_prompt, timeout, tmp_dir)
        if proc.returncode != 0:
            raise RuntimeError(f"gemini CLI exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[:400]}")

        envelope = _extract_json_object(proc.stdout)
        if envelope and isinstance(envelope.get("response"), str):
            parsed = _extract_json_object(envelope["response"])
        elif envelope and "tool_calls" in envelope:
            parsed = envelope
        else:
            parsed = _extract_json_object(proc.stdout)

        # Parse Gemini CLI stats.models usage if present (never fabricate zeros when absent)
        in_tok: int | None = None
        out_tok: int | None = None
        cached_tok: int | None = None
        stats = envelope.get("stats") if isinstance(envelope, dict) else None
        if isinstance(stats, dict) and isinstance(stats.get("models"), dict):
            for mstat in stats["models"].values():
                if isinstance(mstat, dict) and isinstance(mstat.get("tokens"), dict):
                    t = mstat["tokens"]
                    p_val = t.get("prompt") if t.get("prompt") is not None else t.get("input")
                    c_val = t.get("candidates") if t.get("candidates") is not None else t.get("output")
                    k_val = t.get("cached")
                    if p_val is not None:
                        in_tok = (in_tok or 0) + int(p_val)
                    if c_val is not None:
                        out_tok = (out_tok or 0) + int(c_val)
                    if k_val is not None:
                        cached_tok = (cached_tok or 0) + int(k_val)

        usage: dict[str, Any] = {
            "prompt_tokens": in_tok,
            "completion_tokens": out_tok,
            "prompt_tokens_details": {"cached_tokens": cached_tok},
        }
        return parsed, usage, proc.stdout[:1000]

    def _invoke_copilot(
        self, system_prompt: str, user_prompt: str, timeout: int, tmp_dir: Path,
    ) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
        usage_path = tmp_dir / "copilot_usage.json"
        cmd = [
            self.resolve_binary(),
            "--model", self.cli_spec.model,
            "--silent",
            "--no-custom-instructions",
            "--no-ask-user",
            "--disable-builtin-mcps",
            "--available-tools=__kitchenrush_no_tools__",
            "--sync-session=off",
            "--usage-output-file", str(usage_path),
            "-p", "",
        ]
        if self.cli_spec.effort:
            cmd.extend(["--reasoning-effort", self.cli_spec.effort])

        # An empty -p makes Copilot read the prompt from stdin, including long transcripts.
        combined_prompt = f"[SYSTEM]\n{system_prompt}\n\n[USER]\n{user_prompt}"
        proc = self._run_subprocess(cmd, combined_prompt, timeout, tmp_dir)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()[:400]
            raise RuntimeError(f"copilot CLI exited {proc.returncode}: {detail}")

        report: dict[str, Any] = {}
        if usage_path.exists():
            try:
                data = json.loads(usage_path.read_text(encoding="utf-8"), parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
                if isinstance(data, dict):
                    report = data
            except (OSError, json.JSONDecodeError, ValueError):
                report = {}

        models = report.get("modelMetrics")
        metrics = list(models.values()) if isinstance(models, dict) else []

        def token_total(key: str) -> int | None:
            total = 0
            for entry in metrics:
                tokens = entry.get("usage") if isinstance(entry, dict) else None
                value = tokens.get(key) if isinstance(tokens, dict) else None
                if type(value) is not int or value < 0:
                    return None
                total += value
            return total if metrics else None

        raw_nano_aiu = report.get("totalNanoAiu")
        nano_aiu = raw_nano_aiu if (isinstance(raw_nano_aiu, (int, float)) and not isinstance(raw_nano_aiu, bool) and math.isfinite(raw_nano_aiu)) else None
        usage = {
            "prompt_tokens": token_total("inputTokens"),
            "completion_tokens": token_total("outputTokens"),
            "prompt_tokens_details": {
                "cached_tokens": token_total("cacheReadTokens"),
                "cache_write_tokens": token_total("cacheWriteTokens"),
            },
            "completion_tokens_details": {"reasoning_tokens": token_total("reasoningTokens")},
            "copilot_ai_credits_status": report.get("aiCreditsStatus") if isinstance(report.get("aiCreditsStatus"), str) else None,
            "copilot_total_nano_aiu": nano_aiu,
        }
        return _extract_json_object(proc.stdout), usage, proc.stdout[:1000]

    def _dry_run_response(self, http_body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str]:
        """Deterministic offline mock responder that drives SmartOnlinePolicy from the prompt JSON."""
        messages = http_body.get("messages") or []
        static_ctx: dict[str, Any] | None = None
        dyn_state: dict[str, Any] | None = None
        decoder = json.JSONDecoder()

        for m in messages:
            if m.get("role") not in ("system", "user"):
                continue
            txt = _flatten_content(m.get("content"))
            pos = 0
            while pos < len(txt):
                brace = txt.find("{", pos)
                if brace == -1:
                    break
                try:
                    obj, end = decoder.raw_decode(txt, brace)
                except json.JSONDecodeError:
                    pos = brace + 1
                    continue
                pos = end
                if isinstance(obj, dict) and "menu" in obj and "ingredient_rules" in obj:
                    static_ctx = obj
                elif isinstance(obj, dict) and "tick" in obj and "orders" in obj and "hands" in obj:
                    dyn_state = obj

        if static_ctx is not None and dyn_state is not None:
            calls = make_online_policy("smart_online").choose(static_ctx, dyn_state)
            payload = {
                "tool_calls": [
                    {"name": c.name, "arguments_json": json.dumps(c.arguments, separators=(",", ":"))}
                    for c in calls
                ]
            }
        else:
            payload = {"tool_calls": [{"name": "wait", "arguments_json": '{"seconds":1}'}]}

        usage = {
            "prompt_tokens": max(1, len(json.dumps(messages)) // 4),
            "completion_tokens": max(1, len(json.dumps(payload)) // 4),
            "prompt_tokens_details": {"cached_tokens": 0},
        }
        return payload, usage, json.dumps(payload)

    def __call__(self, http_body: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
        turn_seq = next(self._turn_seq)
        system_prompt, user_prompt = render_http_body_to_cli_prompt(http_body)

        if self.dry_run:
            parsed, usage, raw_preview = self._dry_run_response(http_body)
        else:
            # Opus M1 fix: translate subprocess timeout/CLI exit errors to TimeoutError/OSError so adapter logs & verifies cleanly
            try:
                with tempfile.TemporaryDirectory(prefix=f"kr_v4_{self.cli_spec.backend}_") as td:
                    tmp_dir = Path(td)
                    if self.cli_spec.backend == "claude":
                        parsed, usage, raw_preview = self._invoke_claude(system_prompt, user_prompt, timeout, tmp_dir)
                    elif self.cli_spec.backend == "codex":
                        parsed, usage, raw_preview = self._invoke_codex(system_prompt, user_prompt, timeout, tmp_dir)
                    elif self.cli_spec.backend == "gemini":
                        parsed, usage, raw_preview = self._invoke_gemini(system_prompt, user_prompt, timeout, tmp_dir)
                    elif self.cli_spec.backend == "copilot":
                        parsed, usage, raw_preview = self._invoke_copilot(
                            system_prompt, user_prompt, timeout, tmp_dir,
                        )
                    else:
                        raise ValueError(f"Unsupported backend {self.cli_spec.backend!r}")
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError(f"{self.cli_spec.backend} CLI timed out after {timeout}s") from exc
            except RuntimeError as exc:
                raise OSError(str(exc)) from exc

        tool_calls = _normalize_cli_tool_calls(parsed, turn_seq)
        msg: dict[str, Any] = {
            "role": "assistant",
            "content": None if tool_calls else raw_preview,
        }
        if tool_calls:
            msg["tool_calls"] = tool_calls

        provider_prefix = "local-cli-mock" if self.dry_run else "local-cli"
        return 200, {
            "model": f"{provider_prefix}/{self.cli_spec.backend}/{self.cli_spec.model}",
            "provider": f"{provider_prefix}:{self.cli_spec.backend}",
            "choices": [
                {
                    "finish_reason": "tool_calls" if tool_calls else "stop",
                    "message": msg,
                }
            ],
            "usage": usage,
        }


def make_cli_adapter(
    cli_spec: CLIBackendSpec,
    *,
    dry_run: bool = False,
    timeout: int = 600,
    runner_fn: Callable[[list[str], str, int, Path], subprocess.CompletedProcess[str]] | None = None,
) -> OpenRouterToolAdapter:
    """Wrap a LocalCLITransport in OpenRouterToolAdapter with distinct mock vs live identity (Codex C4 fix)."""
    mode = "dry_run" if dry_run else "live_cli"
    setup_key = cli_spec.setup_key.replace("cli:", "cli-mock:", 1) if dry_run else cli_spec.setup_key
    model_id = cli_spec.model_id.replace("local-cli/", "local-cli-mock/", 1) if dry_run else cli_spec.model_id
    spec = ModelSpec(
        key=setup_key,
        model_id=model_id,
        tier="local-cli-mock" if dry_run else "local-cli",
        input_price_per_m=0.0,
        output_price_per_m=0.0,
        cache_policy="none",
        tool_choice="required",
    )
    transport = LocalCLITransport(cli_spec, dry_run=dry_run, runner_fn=runner_fn)
    return OpenRouterToolAdapter(
        spec,
        timeout=timeout,
        transport=transport,
        retry_backoff_s=0.0,
        max_pre_send_retries=0,
        extra_metadata={"execution_mode": mode},
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Kitchen Rush v4 local CLI smoke tests (claude / codex / gemini / copilot)"
    )
    parser.add_argument(
        "--models",
        default="claude:sonnet:medium,codex:gpt-6.2-sol:medium,gemini:gemini-2.5-pro",
        help="Comma-separated <backend>[:<model>[:<effort>]] (claude, codex, gemini, copilot)",
    )
    parser.add_argument(
        "--include-baselines",
        default="greedy_overlap,online_mpc",
        help="Optional comma-separated online baselines to run alongside CLI models (empty string to disable)",
    )
    parser.add_argument("--levels", default="L1", help="Comma-separated presets (e.g. L1 or L1,L2)")
    parser.add_argument("--seeds-per-level", type=int, default=1)
    parser.add_argument("--start-seed", type=int, default=40000)
    parser.add_argument(
        "--bank",
        default=None,
        help="Optional path to a frozen bank.json created by run_v4.py build-bank (skips generation and reuses exact instances)",
    )
    parser.add_argument(
        "--bank-seeds-per-level",
        type=int,
        default=None,
        help="Optional cap on how many seeds per level to take from --bank (default: all seeds in bank)",
    )
    parser.add_argument("--instances-dir", default=str(ROOT / "runs/v4_local_cli_smoke/instances"))
    parser.add_argument("--campaign-dir", default=str(ROOT / "runs/v4_local_cli_smoke/campaign"))
    parser.add_argument("--campaign-id", default="v4_local_cli_smoke")
    parser.add_argument("--workers", type=int, default=1, help="Parallel episode workers (default: 1)")
    parser.add_argument("--timeout", type=int, default=600, help="Per-turn CLI subprocess timeout in seconds")
    parser.add_argument("--claude-bin", default=None, help="Optional override path for claude binary")
    parser.add_argument("--codex-bin", default=None, help="Optional override path for codex binary")
    parser.add_argument("--gemini-bin", default=None, help="Optional override path for gemini binary")
    parser.add_argument("--copilot-bin", help="Optional override path for copilot binary")
    parser.add_argument(
        "--skip-missing-cli",
        action="store_true",
        help="Skip backends whose CLI binary is not installed instead of failing fast",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run end-to-end offline using a deterministic mock responder instead of spawning real CLIs",
    )
    args = parser.parse_args()

    bin_overrides = {
        k: v
        for k, v in (
            ("claude", args.claude_bin),
            ("codex", args.codex_bin),
            ("gemini", args.gemini_bin),
            ("copilot", args.copilot_bin),
        )
        if v
    }

    cli_specs = [parse_cli_model_spec(tok, bin_overrides=bin_overrides) for tok in args.models.split(",") if tok.strip()]
    adapters: list[Any] = []
    for cs in cli_specs:
        ad = make_cli_adapter(cs, dry_run=args.dry_run, timeout=args.timeout)
        if not args.dry_run:
            try:
                assert isinstance(ad._transport, LocalCLITransport)
                resolved = ad._transport.resolve_binary()
                print(f"[cli-ready] {cs.setup_key} -> {resolved}")
            except FileNotFoundError as exc:
                if args.skip_missing_cli:
                    print(f"[cli-skip] {exc}")
                    continue
                raise SystemExit(str(exc)) from exc
        else:
            print(f"[dry-run]   {cs.setup_key} (mock CLI responder)")
        adapters.append(ad)

    for pname in [p.strip() for p in args.include_baselines.split(",") if p.strip()]:
        adapters.append(PolicyAdapter(make_online_policy(pname)))

    if not adapters:
        raise SystemExit("No adapters selected to run.")

    inst_root = Path(args.instances_dir)
    instances = []
    if args.bank:
        bank = json.loads(Path(args.bank).read_text(encoding="utf-8"))
        raw_entries = list(bank["instances"])
        # Interleave by seed index across levels so partial/interrupted runs have balanced level coverage
        by_level: dict[str, list[dict[str, Any]]] = {}
        lv_order: list[str] = []
        for e in raw_entries:
            lv = str(e.get("level") or "")
            if lv not in by_level:
                by_level[lv] = []
                lv_order.append(lv)
            if args.bank_seeds_per_level is not None and len(by_level[lv]) >= args.bank_seeds_per_level:
                continue
            by_level[lv].append(e)
        ordered_entries: list[dict[str, Any]] = []
        max_len = max((len(v) for v in by_level.values()), default=0)
        for idx in range(max_len):
            for lv in lv_order:
                if idx < len(by_level[lv]):
                    ordered_entries.append(by_level[lv][idx])
        for e in ordered_entries:
            loaded_inst, _ = load_instance(inst_root / e["instance_id"])
            if e.get("instance_full_sha256") and loaded_inst.full_sha256 != e["instance_full_sha256"]:
                raise SystemExit(
                    f"Bank hash mismatch for {e['instance_id']}: expected {e['instance_full_sha256']}, got {loaded_inst.full_sha256}"
                )
            instances.append(loaded_inst)
        print(f"[bank] Loaded {len(instances)} frozen certified instance(s) from {args.bank}")
    else:
        levels = [x.strip() for x in args.levels.split(",") if x.strip()]
        for lname in levels:
            lv_num = parse_level_number(lname)
            level_stride = lv_num * 10000
            for i in range(args.seeds_per_level):
                seed = args.start_seed + level_stride + i
                inst, val = generate_level_kitchen(lv_num, seed)
                save_instance(inst_root, inst, val)
                loaded_inst, _ = load_instance(inst_root / inst.instance_id)
                instances.append(loaded_inst)

    cdir = Path(args.campaign_dir)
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

    print(
        f"\nRunning {len(manifest['planned_episodes'])} episode(s) in {cdir} "
        f"(dry_run={args.dry_run}, workers={args.workers})..."
    )
    resume_campaign(cdir, instances_root=inst_root, adapters=adapters, verbose=True, workers=max(1, args.workers))

    ver = verify_campaign(cdir, instances_root=inst_root)
    print("\nVerification counts:", json.dumps(ver["counts"]))
    db_path = cdir / "index.sqlite"
    build_index([cdir], inst_root, db_path)
    summary = summarize_from_db(db_path, planned_total=len(manifest.get("planned_episodes", [])))
    md = format_markdown_report(summary)
    (cdir / "REPORT.md").write_text(md + "\n", encoding="utf-8")
    print("\n" + md)


if __name__ == "__main__":
    main()
