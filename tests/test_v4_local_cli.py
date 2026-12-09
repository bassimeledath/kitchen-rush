"""Offline tests for scripts/local_cli_smoke_v4.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import local_cli_smoke_v4 as cli_smoke  # noqa: E402
from kitchenrush.v4.generator import generate_kitchen, save_instance  # noqa: E402
from kitchenrush.v4.index import build_index  # noqa: E402
from kitchenrush.v4.metrics import format_markdown_report, summarize_from_db  # noqa: E402
from kitchenrush.v4.runner import create_campaign, resume_campaign  # noqa: E402
from kitchenrush.v4.verify import verify_campaign  # noqa: E402


class TestV4LocalCLISmoke(unittest.TestCase):
    def test_parse_cli_model_specs(self) -> None:
        c = cli_smoke.parse_cli_model_spec("claude:opus:high")
        self.assertEqual((c.backend, c.model, c.effort, c.setup_key), ("claude", "opus", "high", "cli:claude:opus:high"))
        g = cli_smoke.parse_cli_model_spec("gemini")
        self.assertEqual((g.backend, g.model, g.effort), ("gemini", "gemini-2.5-pro", None))
        x = cli_smoke.parse_cli_model_spec("codex:gpt-6.2-sol:medium")
        self.assertEqual((x.backend, x.model, x.effort), ("codex", "gpt-6.2-sol", "medium"))
        p = cli_smoke.parse_cli_model_spec("copilot")
        self.assertEqual((p.model, p.effort), ("gpt-6.2-sol", None))
        with self.assertRaises(ValueError):
            cli_smoke.parse_cli_model_spec("unknown:foo")

    def test_subprocess_command_shapes_and_parsing_for_existing_clis(self) -> None:
        seen_cmds: dict[str, list[str]] = {}

        def _fake_runner(backend: str):
            def _run(cmd: list[str], stdin_text: str, timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
                seen_cmds[backend] = list(cmd)
                self.assertIn("Available tool schemas", stdin_text)
                payload = {"tool_calls": [{"name": "wait", "arguments_json": '{"seconds":5}'}]}
                if backend == "claude":
                    stdout = json.dumps({
                        "structured_output": payload,
                        "usage": {"input_tokens": 120, "output_tokens": 25, "cache_read_input_tokens": 40},
                    })
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
                if backend == "codex":
                    out_idx = cmd.index("-o") + 1
                    Path(cmd[out_idx]).write_text(json.dumps(payload), encoding="utf-8")
                    stdout = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 110, "output_tokens": 20, "cached_input_tokens": 30}}) + "\n"
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
                # gemini
                stdout = json.dumps({
                    "response": json.dumps(payload),
                    "stats": {"models": {"gemini-2.5-pro": {"tokens": {"prompt": 100, "candidates": 15, "cached": 10}}}},
                })
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
            return _run

        http_body = {
            "messages": [
                {"role": "system", "content": "You are a chef."},
                {"role": "user", "content": '{"tick":0}'},
            ],
            "tools": cli_smoke.TOOL_SCHEMAS,
        }
        for spec_str, expected_tokens in [
            ("claude:sonnet:medium", (160, 25)),
            ("codex:gpt-6.2-sol:high", (110, 20)),
            ("gemini:gemini-2.5-pro", (100, 15)),
        ]:
            cs = cli_smoke.parse_cli_model_spec(spec_str, bin_overrides={spec_str.split(":")[0]: f"/fake/{spec_str.split(':')[0]}"})
            tr = cli_smoke.LocalCLITransport(cs, dry_run=False, runner_fn=_fake_runner(cs.backend))
            status, raw = tr(http_body, 60)
            self.assertEqual(status, 200)
            self.assertEqual(raw["provider"], f"local-cli:{cs.backend}")
            tcs = raw["choices"][0]["message"]["tool_calls"]
            self.assertEqual(len(tcs), 1)
            self.assertEqual(tcs[0]["function"]["name"], "wait")
            self.assertEqual(json.loads(tcs[0]["function"]["arguments"]), {"seconds": 5})
            self.assertEqual((raw["usage"]["prompt_tokens"], raw["usage"]["completion_tokens"]), expected_tokens)
            # Codex M3 / Opus M2: never fabricate provider cost=0.0
            self.assertNotIn("cost", raw["usage"])

        self.assertIn("--tools", seen_cmds["claude"])
        self.assertIn("--json-schema", seen_cmds["claude"])
        self.assertIn("--output-schema", seen_cmds["codex"])
        self.assertIn("read-only", seen_cmds["codex"])
        self.assertIn("-o", seen_cmds["gemini"])
        self.assertIn("--admin-policy", seen_cmds["gemini"])

        # Opus M1 + M2: timeout/error translates to TimeoutError/OSError; missing usage stays None
        def _empty_usage_runner(cmd: list[str], stdin_text: str, timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"response": "{\\"tool_calls\\":[]}"}', stderr="")
        cs_g = cli_smoke.parse_cli_model_spec("gemini:gemini-2.5-pro", bin_overrides={"gemini": "/fake/gemini"})
        _, raw_none = cli_smoke.LocalCLITransport(cs_g, dry_run=False, runner_fn=_empty_usage_runner)(http_body, 30)
        self.assertIsNone(raw_none["usage"]["prompt_tokens"])
        self.assertIsNone(raw_none["usage"]["completion_tokens"])

        def _timeout_runner(cmd: list[str], stdin_text: str, timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
            raise subprocess.TimeoutExpired(cmd, timeout)
        with self.assertRaises(TimeoutError):
            cli_smoke.LocalCLITransport(cs_g, dry_run=False, runner_fn=_timeout_runner)(http_body, 10)

        def _nonzero_runner(cmd: list[str], stdin_text: str, timeout: int, cwd: Path) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="cli boom")
        with self.assertRaises(OSError):
            cli_smoke.LocalCLITransport(cs_g, dry_run=False, runner_fn=_nonzero_runner)(http_body, 10)

    def test_copilot_subprocess_parses_tool_calls_and_records_usage(self) -> None:
        spec = cli_smoke.parse_cli_model_spec(
            "copilot:gemini-4-neon:low", bin_overrides={"copilot": "/fake/copilot"},
        )
        self.assertEqual(spec.setup_key, "cli:copilot:gemini-4-neon:low")

        def fake_runner(
            cmd: list[str], stdin: str, timeout: int, cwd: Path,
        ) -> subprocess.CompletedProcess[str]:
            self.assertEqual(cmd[0], "/fake/copilot")
            self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon")
            self.assertEqual(cmd[cmd.index("--reasoning-effort") + 1], "low")
            self.assertEqual(cmd[cmd.index("-p") + 1], "")
            self.assertIn("--available-tools=__kitchenrush_no_tools__", cmd)
            self.assertIn("You are a chef.", stdin)
            self.assertIn('{"tick":0}', stdin)
            self.assertIn("Available tool schemas", stdin)
            usage_path = Path(cmd[cmd.index("--usage-output-file") + 1])
            self.assertEqual(usage_path.parent, cwd)
            usage_path.write_text(json.dumps({
                "modelMetrics": {"gemini-4-neon": {"usage": {
                    "inputTokens": 135,
                    "outputTokens": 28,
                    "cacheReadTokens": 10,
                    "cacheWriteTokens": 20,
                    "reasoningTokens": 7,
                }}},
                "aiCreditsStatus": "partial",
                "totalNanoAiu": 2100000000,
            }), encoding="utf-8")
            payload = {"tool_calls": [{"name": "wait", "arguments_json": '{"seconds":5}'}]}
            return subprocess.CompletedProcess(
                cmd, 0, stdout=f"```json\n{json.dumps(payload)}\n```", stderr="",
            )

        request = {"messages": [
            {"role": "system", "content": "You are a chef."},
            {"role": "user", "content": '{"tick":0}'},
        ]}
        _, response = cli_smoke.LocalCLITransport(spec, runner_fn=fake_runner)(request, 30)
        self.assertEqual(response["provider"], "local-cli:copilot")
        calls = response["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"], {"name": "wait", "arguments": '{"seconds":5}'})
        usage = response["usage"]
        self.assertEqual((usage["prompt_tokens"], usage["completion_tokens"]), (135, 28))
        self.assertEqual(
            usage["prompt_tokens_details"], {"cached_tokens": 10, "cache_write_tokens": 20},
        )
        self.assertEqual(usage["completion_tokens_details"], {"reasoning_tokens": 7})
        self.assertEqual(usage["copilot_total_nano_aiu"], 2100000000)
        self.assertEqual(usage["copilot_ai_credits_status"], "partial")
        self.assertNotIn("cost", usage)

        def no_usage(
            cmd: list[str], stdin: str, timeout: int, cwd: Path,
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"tool_calls":[]}', stderr="")

        _, response = cli_smoke.LocalCLITransport(spec, runner_fn=no_usage)(request, 30)
        self.assertIsNone(response["usage"]["prompt_tokens"])
        self.assertIsNone(response["usage"]["copilot_total_nano_aiu"])

        # Unfenced JSON with trailing prose + corrupt usage file must degrade cleanly (never abort billed turn)
        def trailing_and_corrupt_usage(
            cmd: list[str], stdin: str, timeout: int, cwd: Path,
        ) -> subprocess.CompletedProcess[str]:
            usage_path = Path(cmd[cmd.index("--usage-output-file") + 1])
            usage_path.write_text("{corrupt json", encoding="utf-8")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='Here is my plan:\n{"tool_calls": [{"name": "wait", "arguments_json": "{\\"seconds\\":2}"}]}\nDone!',
                stderr="",
            )

        _, response = cli_smoke.LocalCLITransport(spec, runner_fn=trailing_and_corrupt_usage)(request, 30)
        calls = response["choices"][0]["message"]["tool_calls"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "wait")
        self.assertIsNone(response["usage"]["prompt_tokens"])

    def test_end_to_end_dry_run_campaign_verifies_and_reports(self) -> None:
        inst, val = generate_kitchen(2, 0.4, 0.5, seed=41000, max_candidates=40, time_limit_s=5.0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            save_instance(inst_root, inst, val)
            cdir = root / "camp_cli"
            copilot = cli_smoke.parse_cli_model_spec("copilot:gemini-4-neon:low")
            adapters = [
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("claude:sonnet:medium"), dry_run=True),
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("codex:gpt-6.2-sol:medium"), dry_run=True),
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("gemini:gemini-2.5-pro"), dry_run=True),
                cli_smoke.make_cli_adapter(copilot, dry_run=True),
            ]
            # Codex C4: dry-run adapters have distinct setup_key + execution_mode and cannot resume as live adapters
            live_adapters = [
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("claude:sonnet:medium"), dry_run=False),
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("codex:gpt-6.2-sol:medium"), dry_run=False),
                cli_smoke.make_cli_adapter(cli_smoke.parse_cli_model_spec("gemini:gemini-2.5-pro"), dry_run=False),
                cli_smoke.make_cli_adapter(copilot, dry_run=False),
            ]
            manifest = create_campaign(cdir, campaign_id="smoke_cli", instances=[inst], adapters=adapters, campaign_cap_usd=0.0, instances_root=inst_root)
            with self.assertRaises(ValueError):
                resume_campaign(cdir, instances_root=inst_root, adapters=live_adapters, verbose=False)
            resume_campaign(cdir, instances_root=inst_root, adapters=adapters, workers=3, verbose=False)
            ver = verify_campaign(cdir, instances_root=inst_root)
            self.assertEqual(ver["counts"]["planned"], 4)
            self.assertEqual(ver["counts"]["verified"], 4)
            self.assertEqual(ver["counts"]["scorable"], 4)
            for rep in ver["reports"]:
                self.assertEqual(rep["terminal"], "full_clear", rep)
            db = cdir / "index.sqlite"
            build_index([cdir], inst_root, db)
            md = format_markdown_report(summarize_from_db(db, planned_total=len(manifest["planned_episodes"])))
            self.assertIn("cli-mock:claude:sonnet:medium", md)
            self.assertIn("cli-mock:codex:gpt-6.2-sol:medium", md)
            self.assertIn("cli-mock:gemini:gemini-2.5-pro", md)
            self.assertIn("cli-mock:copilot:gemini-4-neon:low", md)


if __name__ == "__main__":
    unittest.main()
