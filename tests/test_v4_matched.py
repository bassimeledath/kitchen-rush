"""Offline checks for the matched family and certificate boundary."""

from copy import deepcopy
from dataclasses import replace
from unittest import TestCase

from kitchenrush.v4.exact_solver import replay_verify_witness
from kitchenrush.v4.matched import generate_matched_family
from kitchenrush.v4.schema import ToolCall
from kitchenrush.v4.verify import validate_certified_instance


class TestMatched(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.family = generate_matched_family(113001)

    def test_same_parent_and_timing(self):
        parent, cert = self.family["L5"]
        self.assertEqual(cert["level"], "L8")
        schedule = cert["diagnostics"]["serve_ticks_online"]
        for i, b in enumerate((18, 18, 12, 9, 3), 1):
            k, v = self.family[f"L{i}"]
            self.assertEqual(validate_certified_instance(k, v), [])
            self.assertEqual(k.menu, parent.menu)
            self.assertEqual(k.capacities, parent.capacities)
            self.assertEqual(len(k.orders), 8 if i == 1 else 16)
            for j, o in enumerate(k.orders):
                self.assertEqual(
                    o, replace(parent.orders[j], deadline_tick=schedule[o.order_id] + 2 * b)
                )
            self.assertEqual(k.horizon_tick, max(o.deadline_tick for o in k.orders))
            self.assertEqual(
                {r.burn_window for r in k.ingredient_rules.values() if r.appliance}, {b}
            )
            calls = [ToolCall(**a) for a in v["witness_actions"]]
            self.assertTrue(replay_verify_witness(k, calls)["ok"])

    def test_strict_clean_inclusion(self):
        actions = [ToolCall(**a) for a in self.family["L5"][1]["witness_actions"]]
        self.assertEqual(actions[-1].name, "serve")
        for i, delay in enumerate((25, 19, 7), 2):
            later = actions[:-1] + [ToolCall("wait", {"seconds": delay}), actions[-1]]
            self.assertTrue(replay_verify_witness(self.family[f"L{i}"][0], later)["ok"])
            self.assertFalse(replay_verify_witness(self.family[f"L{i + 1}"][0], later)["ok"])

    def test_reject_unrelated_or_corrupt_sidecars(self):
        k, v = self.family["L2"]
        for key in (
            "parent",
            "parent_validation",
            "witness_actions",
            "witness_batches",
            "requested",
        ):
            with self.subTest(key=key):
                bad = deepcopy(v)
                bad[key] = {}
                self.assertTrue(validate_certified_instance(k, bad))
        self.assertTrue(validate_certified_instance(k, dict(v, level="L3")))
        altered = replace(k, horizon_tick=k.horizon_tick + 1)
        rewritten = dict(
            v, instance_id=altered.instance_id, instance_full_sha256=altered.full_sha256
        )
        self.assertTrue(validate_certified_instance(altered, rewritten))

    def test_serial_control_keeps_the_entire_short_kitchen(self):
        k, cert = self.family["L0"]
        short, _ = self.family["L1"]
        shift = k.horizon_tick - short.horizon_tick
        self.assertGreater(shift, 0)
        self.assertEqual(
            k,
            replace(
                short,
                horizon_tick=k.horizon_tick,
                orders=tuple(
                    replace(o, deadline_tick=o.deadline_tick + shift) for o in short.orders
                ),
            ),
        )
        self.assertEqual(validate_certified_instance(k, cert), [])
        bad = deepcopy(cert)
        bad["requested"]["deadline_pad"] -= 1
        self.assertTrue(validate_certified_instance(k, bad))

    def test_matched_rehearsal_and_live_guard(self):
        import io
        import json
        import sys
        import tempfile
        from argparse import Namespace
        from contextlib import redirect_stdout
        from pathlib import Path
        from unittest.mock import patch

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import matched_campaign as campaign
        import run_v4

        with tempfile.TemporaryDirectory() as tmp:
            bank = Path(tmp) / "bank"
            args = Namespace(
                bank=bank,
                out=bank / "dry",
                count=1,
                budget=0,
                roster=campaign.ROSTER,
                offline=True,
                workers=1,
                start_seed=113001,
                seeds_per_level=1,
                approve_sha256=None,
            )
            with patch.object(run_v4, "generate_matched_family", return_value=self.family):
                run_v4.cmd_build_matched(Namespace(**{**vars(args), "out": bank}))
            campaign.prepare(args)
            campaign.resume(args)
            campaign.resume(args)
            result = io.StringIO()
            with redirect_stdout(result):
                campaign.report(args)
            report = json.loads(result.getvalue())
            self.assertEqual(report["coverage"]["scorable"], 6)
            self.assertEqual(report["paid"], 0)
            model = report["models"]["policy:sequential"]
            self.assertEqual(model["L0"]["clears"], 1)
            self.assertAlmostEqual(
                model["score"], sum(model[s]["mean"] for s in campaign.SCORED) / 5
            )
            args.out = bank / "preview"
            args.offline = False
            campaign.prepare(args)
            m = campaign.read(args.out / "manifest.json")
            self.assertEqual(len(m["planned_episodes"]), 90)
            args.approve_sha256 = campaign.semantic_sha256(m)
            with patch.object(campaign, "check_prices") as check:
                with self.assertRaisesRegex(ValueError, "positive cap"):
                    campaign.resume(args)
                check.assert_not_called()
            p = args.out / "pricing.json"
            p.write_text("{}")
            with self.assertRaisesRegex(ValueError, "Pricing or code"):
                campaign.resume(args)
