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
