"""Comprehensive offline acceptance & regression test suite for Kitchen Rush v4 (zero API calls)."""

from __future__ import annotations

import http.client
import io
import json
import random
import sqlite3
import tempfile
import unittest
import urllib.error
from pathlib import Path
from typing import Any

from kitchenrush.v4.adapters import ModelSpec, OpenRouterToolAdapter, PolicyAdapter
from kitchenrush.v4.calibrate import allocate_capacities, calibrate_candidate, compute_abundant_peaks
from kitchenrush.v4.env import KitchenEnv, apply_changes_to_flat_state
from kitchenrush.v4.exact_solver import chunk_witness_batches, replay_verify_witness, solve_parallel_cpsat
from kitchenrush.v4.generator import (
    UnsupportedConfiguration,
    derive_matched_p_variants,
    generate_kitchen,
    generate_matched_r_family,
    save_instance,
)
from kitchenrush.v4.heuristics import OfflineWitnessPolicy, SequentialPolicy, SmartOnlinePolicy
from kitchenrush.v4.index import build_index, query_cell_summary, query_single_counted_burns
from kitchenrush.v4.metrics import format_markdown_report, paired_bootstrap_delta, summarize_from_db
from kitchenrush.v4.recipes import UnsupportedK, generate_ingredient_rules, generate_recipe_menu, recipe_diagnostics
from kitchenrush.v4.record import EpisodeRecorder
from kitchenrush.v4.replay import build_v4_replay_from_jsonl
from kitchenrush.v4.runner import SpendLedger, create_campaign, resume_campaign, run_episode
from kitchenrush.v4.schema import (
    CONFIG_VERSION,
    LEVEL_PRESETS,
    PROTOCOL,
    RC_BAD_ARGUMENTS,
    RC_NO_ACTIVE_ORDER_FOR_RECIPE,
    RC_NO_CHOP_NEEDED,
    RC_NO_COOK_NEEDED,
    RC_NO_FREE_HAND,
    RC_NO_FREE_SLOT,
    RC_NO_MATCHING_DISH,
    RC_NOT_HOLDING,
    RC_NOT_NEEDED,
    RC_NOT_READY,
    RC_NOTHING_TO_COLLECT,
    RC_ORDER_NOT_ACTIVE,
    RC_PLATE_EXTRA,
    RC_PLATE_MISSING,
    RC_UNKNOWN_INGREDIENT,
    RC_UNKNOWN_ORDER,
    RC_UNKNOWN_RECIPE,
    RC_UNKNOWN_SLOT,
    RC_UNKNOWN_TOOL,
    RC_WRONG_APPLIANCE,
    RC_WRONG_INPUT_STATE,
    IngredientRule,
    KitchenInstance,
    Order,
    Recipe,
    RecipeItem,
    ToolCall,
    state_at_tick_sha256,
)
from kitchenrush.v4.verify import verify_campaign, verify_episode


def _make_handcrafted_instance(
    *,
    orders: tuple[Order, ...],
    menu: dict[str, Recipe],
    capacities: dict[str, int] | None = None,
    rules_override: dict[str, IngredientRule] | None = None,
    allow_spec: bool = False,
) -> KitchenInstance:
    rules = generate_ingredient_rules(random.Random(7))
    rules["beef"] = IngredientRule("beef", "pan", "RAW", 10, 15, False)
    rules["egg"] = IngredientRule("egg", "pan", "RAW", 12, 15, False)
    rules["mushroom"] = IngredientRule("mushroom", "grill", "CHOPPED", 20, 15, True)
    rules["broth"] = IngredientRule("broth", "pot", "RAW", 15, 15, False)
    if rules_override:
        rules.update(rules_override)
    caps = capacities or {"pan": 2, "pot": 1, "oven": 1, "grill": 1}
    return KitchenInstance(
        protocol=PROTOCOL,
        config_version=CONFIG_VERSION,
        seed=1,
        K=1,
        P=0.0,
        R=0.0,
        allow_speculative_preparation=allow_spec,
        ingredient_rules=rules,
        menu=menu,
        orders=orders,
        capacities=caps,
        horizon_tick=max(o.deadline_tick for o in orders),
    )


class TestV4Engine(unittest.TestCase):
    def test_all_tools_and_error_codes(self) -> None:
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None))),
            "R2": Recipe("R2", (RecipeItem("tomato", True, None), RecipeItem("cheese", False, None))),
            "R3": Recipe("R3", (RecipeItem("beef", False, "pan"), RecipeItem("cheese", False, None))),
        }
        orders = (
            Order("O1", "R1", 0, 120),
            Order("O2", "R2", 0, 120),
            Order("O3", "R3", 80, 200),
        )
        inst = _make_handcrafted_instance(orders=orders, menu=menu, capacities={"pan": 1, "pot": 1, "oven": 1, "grill": 1})
        env = KitchenEnv(inst, early_stop=False, stall_turns=50)

        # Hidden order O3 never leaked in observation and returns UNKNOWN_ORDER
        obs = env.dynamic_state()
        self.assertEqual([o["order_id"] for o in obs["orders"]], ["O1", "O2"])
        self.assertEqual(env.step_batch([ToolCall("serve", {"order_id": "O3"})]).actions[0].reason_code, RC_UNKNOWN_ORDER)
        self.assertEqual(env.step_batch([ToolCall("serve", {"order_id": "O999"})]).actions[0].reason_code, RC_UNKNOWN_ORDER)

        # Common checks
        self.assertEqual(env.step_batch([ToolCall("fly", {})]).actions[0].reason_code, RC_UNKNOWN_TOOL)
        self.assertEqual(env.step_batch([ToolCall("wait", {"seconds": 0})]).actions[0].reason_code, RC_BAD_ARGUMENTS)
        self.assertEqual(env.step_batch([ToolCall("wait", {"seconds": True})]).actions[0].reason_code, RC_BAD_ARGUMENTS)

        # collect / chop / cook / collect_cooked / plate / serve / discard checks
        self.assertEqual(env.step_batch([ToolCall("collect", {"ingredient": "unicorn"})]).actions[0].reason_code, RC_UNKNOWN_INGREDIENT)
        self.assertEqual(env.step_batch([ToolCall("collect", {"ingredient": "egg"})]).actions[0].reason_code, RC_NOT_NEEDED)
        self.assertEqual(env.step_batch([ToolCall("chop", {"ingredient": "unicorn"})]).actions[0].reason_code, RC_UNKNOWN_INGREDIENT)
        self.assertEqual(env.step_batch([ToolCall("chop", {"ingredient": "tomato"})]).actions[0].reason_code, RC_NOT_HOLDING)
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "unicorn"})]).actions[0].reason_code, RC_UNKNOWN_INGREDIENT)
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "beef", "slot_id": "pan:99"})]).actions[0].reason_code, RC_UNKNOWN_SLOT)
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "beef", "slot_id": "pot:0"})]).actions[0].reason_code, RC_WRONG_APPLIANCE)
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "beef"})]).actions[0].reason_code, RC_NOT_HOLDING)
        self.assertEqual(env.step_batch([ToolCall("collect_cooked", {"ingredient": "unicorn"})]).actions[0].reason_code, RC_UNKNOWN_INGREDIENT)
        self.assertEqual(env.step_batch([ToolCall("collect_cooked", {"ingredient": "beef", "slot_id": "pan:99"})]).actions[0].reason_code, RC_UNKNOWN_SLOT)
        self.assertEqual(env.step_batch([ToolCall("collect_cooked", {"ingredient": "beef"})]).actions[0].reason_code, RC_NOTHING_TO_COLLECT)
        self.assertEqual(env.step_batch([ToolCall("plate", {"recipe_id": "R99"})]).actions[0].reason_code, RC_UNKNOWN_RECIPE)
        self.assertEqual(env.step_batch([ToolCall("plate", {"recipe_id": "R3"})]).actions[0].reason_code, RC_NO_ACTIVE_ORDER_FOR_RECIPE)
        self.assertEqual(env.step_batch([ToolCall("plate", {"recipe_id": "R1"})]).actions[0].reason_code, RC_PLATE_MISSING)
        self.assertEqual(env.step_batch([ToolCall("serve", {"order_id": "O1"})]).actions[0].reason_code, RC_NO_MATCHING_DISH)
        self.assertEqual(env.step_batch([ToolCall("discard", {"item": "beef"})]).actions[0].reason_code, RC_NOT_HOLDING)

        # Fill 4 hands -> NO_FREE_HAND, NO_CHOP_NEEDED, NO_COOK_NEEDED, WRONG_INPUT_STATE, PLATE_EXTRA
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("collect", {"ingredient": "tomato"}),
            ToolCall("collect", {"ingredient": "cheese"}),
        ])
        self.assertEqual(env.step_batch([ToolCall("collect", {"ingredient": "beef"})]).actions[0].reason_code, RC_NO_FREE_HAND)
        self.assertEqual(env.step_batch([ToolCall("chop", {"ingredient": "bun"})]).actions[0].reason_code, RC_NO_CHOP_NEEDED)
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "bun"})]).actions[0].reason_code, RC_NO_COOK_NEEDED)
        env.step_batch([ToolCall("chop", {"ingredient": "tomato"})])
        self.assertEqual(env.step_batch([ToolCall("chop", {"ingredient": "tomato"})]).actions[0].reason_code, RC_WRONG_INPUT_STATE)
        self.assertEqual(env.step_batch([ToolCall("plate", {"recipe_id": "R2"})]).actions[0].reason_code, RC_PLATE_EXTRA)

        # Cook beef -> NOT_READY -> wait(10) + collect_cooked in SAME batch (non-ready interrupt!)
        env.step_batch([ToolCall("cook", {"ingredient": "beef"})])
        self.assertEqual(env.step_batch([ToolCall("collect_cooked", {"ingredient": "beef"})]).actions[0].reason_code, RC_NOT_READY)
        batch_out = env.step_batch([ToolCall("wait", {"seconds": 10}), ToolCall("collect_cooked", {"ingredient": "beef"})])
        self.assertEqual([a.status for a in batch_out.actions], ["done", "done"])
        self.assertIsNone(batch_out.cancel_cause)

        # L2: discard(item_id, state=...) must respect state!
        tomato_id = next(h for h in env.hands if h in env.items and env.items[h].ingredient == "tomato")
        self.assertEqual(env.step_batch([ToolCall("discard", {"item": tomato_id, "state": "RAW"})]).actions[0].reason_code, RC_NOT_HOLDING)
        self.assertEqual(env.step_batch([ToolCall("discard", {"item": tomato_id, "state": "CHOPPED"})]).actions[0].status, "done")

    def test_no_free_slot_and_order_not_active_codes(self) -> None:
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("egg", False, "pan")))}
        orders = (Order("O1", "R1", 0, 5), Order("O2", "R1", 0, 100))
        inst = _make_handcrafted_instance(orders=orders, menu=menu, capacities={"pan": 1, "pot": 1, "oven": 1, "grill": 1})
        env = KitchenEnv(inst, early_stop=False)
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "egg"}),
        ])
        self.assertEqual(env.step_batch([ToolCall("cook", {"ingredient": "egg"})]).actions[0].reason_code, RC_NO_FREE_SLOT)
        # O1 expired at tick 5 -> serve(O1) must return ORDER_NOT_ACTIVE
        self.assertEqual(env.orders["O1"].status, "EXPIRED")
        self.assertEqual(env.step_batch([ToolCall("serve", {"order_id": "O1"})]).actions[0].reason_code, RC_ORDER_NOT_ACTIVE)

    def test_c1_plate_exploit_blocked(self) -> None:
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None))),
            "R2": Recipe("R2", (RecipeItem("egg", False, "pan"), RecipeItem("cheese", False, None))),
            "R3": Recipe("R3", (RecipeItem("beef", False, "pan"), RecipeItem("cheese", False, None))),
        }
        orders = (Order("O1", "R1", 0, 200), Order("O2", "R2", 0, 200), Order("O3", "R3", 50, 200))
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        env = KitchenEnv(inst, early_stop=False)
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "cheese"}),
            ToolCall("wait", {"seconds": 10}),
            ToolCall("collect_cooked", {"ingredient": "beef"}),
        ])
        out = env.step_batch([ToolCall("plate", {"recipe_id": "R3"})])
        self.assertEqual(out.actions[0].reason_code, RC_NO_ACTIVE_ORDER_FOR_RECIPE)

    def test_c2_no_deadlock_on_order_expiry_mid_cook(self) -> None:
        menu = {
            "R1": Recipe("R1", (RecipeItem("mushroom", True, "grill"), RecipeItem("bun", False, None))),
            "R2": Recipe("R2", (RecipeItem("mushroom", True, None), RecipeItem("cheese", False, None))),
        }
        orders = (Order("O1", "R1", 0, 10), Order("O2", "R2", 0, 100))
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        env = KitchenEnv(inst, early_stop=False)
        env.step_batch([
            ToolCall("collect", {"ingredient": "mushroom"}),
            ToolCall("chop", {"ingredient": "mushroom"}),
            ToolCall("cook", {"ingredient": "mushroom"}),
            ToolCall("wait", {"seconds": 8}),
        ])
        self.assertEqual(env.orders["O1"].status, "EXPIRED")
        out = env.step_batch([
            ToolCall("collect", {"ingredient": "mushroom"}),
            ToolCall("chop", {"ingredient": "mushroom"}),
            ToolCall("collect", {"ingredient": "cheese"}),
            ToolCall("plate", {"recipe_id": "R2"}),
            ToolCall("serve", {"order_id": "O2"}),
        ])
        self.assertTrue(all(a.status == "done" for a in out.actions))
        self.assertEqual(env.orders["O2"].status, "SERVED")

    def test_c1_early_stop_does_not_double_count_pending_arrival(self) -> None:
        """Review C1 regression: cooking item + solvable PENDING order must NOT falsely early-stop."""
        rules_ov = {"beef": IngredientRule("beef", "pan", "RAW", 80, 18, False)}
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        # O1 expires at t=10 after beef starts cooking at t=2 (ready@82); O2 arrives at t=70 with deadline=140!
        orders = (Order("O1", "R1", 0, 10), Order("O2", "R1", 70, 140))
        inst = _make_handcrafted_instance(orders=orders, menu=menu, rules_override=rules_ov)
        env = KitchenEnv(inst, early_stop=True)
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("wait", {"seconds": 8}),
        ])
        self.assertEqual(env.orders["O1"].status, "EXPIRED")
        # O2 is easily solvable (serve at tick 87 <= 140) -> MUST NOT early-stop!
        self.assertFalse(env.terminated)
        env.step_batch([ToolCall("wait", {"seconds": 72})])
        out = env.step_batch([
            ToolCall("collect_cooked", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("plate", {"recipe_id": "R1"}),
            ToolCall("serve", {"order_id": "O2"}),
        ])
        self.assertTrue(all(a.status == "done" for a in out.actions))
        self.assertEqual(env.orders["O2"].status, "SERVED")

    def test_h1_horizon_clamp_prevents_phantom_post_horizon_burns(self) -> None:
        """Review H1 regression: wait(120) crossing horizon_tick must clamp at horizon and emit zero post-horizon burns."""
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        # beef ready@12, burn@27; horizon_tick = 20 -> wait(120) at tick 2 MUST clamp at 20 with 0 burns!
        orders = (Order("O1", "R1", 0, 20),)
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        env = KitchenEnv(inst, early_stop=False)
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("wait", {"seconds": 120}),
        ])
        self.assertEqual(env.tick, 20)
        self.assertEqual(env.burn_count, 0)
        self.assertTrue(env.terminated)

    def test_h2_max_turns_allows_full_final_batch(self) -> None:
        """Review H2 regression: multi-call batch on the final turn (max_turns) must execute all calls."""
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        orders = (Order("O1", "R1", 0, 100),)
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        env = KitchenEnv(inst, early_stop=False, max_turns=1)
        out = env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
        ])
        self.assertEqual([a.status for a in out.actions], ["done", "done", "done"])
        self.assertTrue(env.terminated)
        self.assertEqual(env.terminal_reason, "harness_limit")

    def test_exact_deadline_and_burn_boundaries(self) -> None:
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        orders = (Order("O1", "R1", 0, 17),)
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        env = KitchenEnv(inst, early_stop=False)
        out = env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("wait", {"seconds": 10}),
            ToolCall("collect_cooked", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("plate", {"recipe_id": "R1"}),
            ToolCall("serve", {"order_id": "O1"}),
        ])
        self.assertTrue(all(a.status == "done" for a in out.actions))
        self.assertEqual(env.tick, 17)
        self.assertTrue(env.full_clear)

        orders2 = (Order("O1", "R1", 0, 100),)
        env2 = KitchenEnv(_make_handcrafted_instance(orders=orders2, menu=menu), early_stop=False)
        out2 = env2.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("wait", {"seconds": 25}),
            ToolCall("collect_cooked", {"ingredient": "beef"}),
        ])
        self.assertEqual(env2.burn_count, 1)
        self.assertEqual(out2.cancel_cause, "burned")
        self.assertEqual(out2.actions[-1].status, "cancelled")

    def test_batch_interrupt_on_arrival_and_determinism(self) -> None:
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        orders = (Order("O1", "R1", 0, 100), Order("O2", "R1", 5, 100))
        inst = _make_handcrafted_instance(orders=orders, menu=menu)
        e1 = KitchenEnv(inst, early_stop=False)
        e2 = KitchenEnv(inst, early_stop=False)
        batch = [
            ToolCall("wait", {"seconds": 5}),
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
        ]
        o1 = e1.step_batch(batch)
        o2 = e2.step_batch(batch)
        self.assertEqual(o1.cancel_cause, "order_arrived")
        self.assertEqual([a.status for a in o1.actions], ["done", "cancelled", "cancelled"])
        self.assertEqual(o1.changes, o2.changes)
        rebuilt = apply_changes_to_flat_state(e1.initial_flat_state, e1.t0_changes + o1.changes)
        self.assertEqual(state_at_tick_sha256(e1.tick, rebuilt), e1.state_hash())


class TestV4RecipesSolverAndGenerator(unittest.TestCase):
    def test_recipes_k_domain_and_presets(self) -> None:
        self.assertEqual(len(LEVEL_PRESETS), 6)
        with self.assertRaises(UnsupportedK):
            generate_recipe_menu(0, generate_ingredient_rules(random.Random(1)), random.Random(1))
        with self.assertRaises(UnsupportedK):
            generate_recipe_menu(5, generate_ingredient_rules(random.Random(1)), random.Random(1))

        for K in (1, 2, 3, 4):
            rng = random.Random(100 + K)
            rules = generate_ingredient_rules(rng)
            menu = generate_recipe_menu(K, rules, rng)
            self.assertEqual(len(menu), 8)
            for rec in menu.values():
                d = recipe_diagnostics(rec)
                self.assertEqual(d["n_prep"], K + 1)
                self.assertEqual(d["q_types"], min(1 + (K + 2) // 2, 5))
                self.assertGreaterEqual(d["n_cook"], 1)
                self.assertLessEqual(d["n_ingredients"], 4)
                ings = [it.ingredient for it in rec.ingredients]
                self.assertEqual(len(ings), len(set(ings)))

    def test_peaks_and_exact_hamilton_allocation(self) -> None:
        rules = generate_ingredient_rules(random.Random(7))
        rules["beef"] = IngredientRule("beef", "pan", "RAW", 80, 18, False)
        rules["broth"] = IngredientRule("broth", "pot", "RAW", 80, 18, False)
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("broth", False, "pot")))}
        orders = (Order("O1", "R1", 0, 500), Order("O2", "R1", 0, 500), Order("O3", "R1", 10, 500))
        peaks = compute_abundant_peaks(orders, menu, rules)
        self.assertEqual(peaks, {"pan": 3, "pot": 3})
        caps, C, r_act = allocate_capacities(peaks, 0.5, random.Random(1))
        self.assertEqual(C, 4)
        self.assertAlmostEqual(r_act, 0.5)
        self.assertEqual(caps["pan"], 2)
        self.assertEqual(caps["pot"], 2)
        self.assertEqual(caps["oven"], 1)

    def test_negative_single_appliance_rejected_and_unsupported_config(self) -> None:
        rules = generate_ingredient_rules(random.Random(42))
        rules["beef"] = IngredientRule("beef", "pan", "RAW", 80, 18, False)
        menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        orders = (
            Order("O1", "R1", 0, 10000),
            Order("O2", "R1", 0, 10000),
            Order("O3", "R1", 30, 10000),
            Order("O4", "R1", 60, 10000),
        )
        cal = calibrate_candidate(
            K=1, P=1.0, R=1.0, seed=1, rules=rules, menu=menu, draft_orders=orders, rng_alloc=random.Random(1)
        )
        self.assertFalse(cal.accepted)
        self.assertEqual(cal.rejection_stage, "A_BAND")

        # With n_orders=2 and K=1, C <= 2 always -> R_actual in {0.0, 0.5, 1.0}; R=0.25 is mathematically impossible within 0.10!
        with self.assertRaises(UnsupportedConfiguration):
            generate_kitchen(1, 0.5, 0.25, seed=99, n_orders=2, max_candidates=5)

    def test_cpsat_matches_exact_tiny_and_h6_offline_witness_midbatch_arrival(self) -> None:
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None))),
            "R2": Recipe("R2", (RecipeItem("broth", False, "pot"), RecipeItem("cheese", False, None))),
        }
        orders = [Order("O1", "R1", 0, 1000), Order("O2", "R2", 2, 1000)]
        inst = _make_handcrafted_instance(orders=tuple(orders), menu=menu, capacities={"pan": 1, "pot": 1, "oven": 1, "grill": 1})
        res = solve_parallel_cpsat(orders, menu, inst.ingredient_rules, inst.capacities, objective="makespan", time_limit_s=5.0)
        self.assertEqual(res.status, "OPTIMAL")
        rep = replay_verify_witness(inst, res.actions)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["final_tick"], res.objective)

        # H6 regression: OfflineWitnessPolicy MUST full-clear even when O2 arrives mid-batch at tick=2!
        batches = chunk_witness_batches(res.actions)
        pol = OfflineWitnessPolicy(batches)
        env = KitchenEnv(inst, early_stop=False)
        while not env.terminated:
            env.step_batch(pol.choose(env.static_context(), env.dynamic_state()))
        self.assertTrue(env.full_clear)
        self.assertEqual(env.invalid_count, 0)
        self.assertEqual(env.burn_count, 0)

    def test_generate_matched_p_and_matched_r(self) -> None:
        inst_base, val_base = generate_kitchen(2, 0.35, 0.0, seed=50001)
        self.assertEqual(val_base["certification"], "KPR_CERTIFIED")
        variants = derive_matched_p_variants(inst_base, val_base, (0.0, 0.5, 1.0))
        for a, b, c in zip(
            [o.deadline_tick for o in variants[0][0].orders],
            [o.deadline_tick for o in variants[1][0].orders],
            [o.deadline_tick for o in variants[2][0].orders],
        ):
            self.assertGreater(a, b)
            self.assertGreater(b, c)
        for p_idx, expect_seq in ((0, True), (1, False), (2, False)):
            env = KitchenEnv(variants[p_idx][0], early_stop=True)
            pol = SequentialPolicy()
            while not env.terminated:
                env.step_batch(pol.choose(env.static_context(), env.dynamic_state()))
            self.assertEqual(env.full_clear, expect_seq)

        fam = generate_matched_r_family(2, 0.5, (0.0, 0.5, 0.75), seed=50002)
        self.assertEqual(len(fam), 3)
        self.assertEqual(fam[0][0].menu, fam[2][0].menu)
        self.assertEqual([o.arrival_tick for o in fam[0][0].orders], [o.arrival_tick for o in fam[2][0].orders])


class TestV4PersistenceVerificationAndSQLite(unittest.TestCase):
    def test_mock_llm_caching_reasoning_retry429_replay_and_c2_tamper_guards(self) -> None:
        """Full offline LLM durability test + H4 replay retry count + C2 verifier tamper tests."""
        inst, val = generate_kitchen(1, 0.0, 0.0, seed=51001)
        witness_batches = val["witness_batches"]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            save_instance(inst_root, inst, val)

            call_state = {"sent": 0, "batch_idx": 0}

            def mock_transport(wire_payload: dict[str, Any], timeout: int) -> tuple[int, dict[str, Any]]:
                call_state["sent"] += 1
                self.assertIsInstance(wire_payload["messages"][0]["content"], list)
                self.assertEqual(wire_payload["messages"][0]["content"][0]["cache_control"], {"type": "ephemeral"})
                if call_state["sent"] == 1:
                    raise urllib.error.HTTPError(
                        "https://mock", 429, "Rate Limited", {}, io.BytesIO(b'{"error":{"message":"rate limit"}}')
                    )
                bi = call_state["batch_idx"]
                call_state["batch_idx"] += 1
                batch = witness_batches[bi] if bi < len(witness_batches) else [{"name": "wait", "arguments": {"seconds": 1}}]
                return 200, {
                    "model": "anthropic/claude-mock",
                    "provider": "Anthropic",
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {"id": f"tc_{bi}_{j}", "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                                for j, c in enumerate(batch)
                            ],
                            "reasoning_details": [{"type": "reasoning.text", "text": f"plan {bi}"}],
                        },
                    }],
                    "usage": {
                        "prompt_tokens": 500,
                        "completion_tokens": 80,
                        "prompt_tokens_details": {"cached_tokens": 300},
                        "completion_tokens_details": {"reasoning_tokens": 40},
                        "cost": 0.0025,
                    },
                }

            spec = ModelSpec("claude-mock", "anthropic/claude-mock", "frontier", 2.0, 10.0)
            adapter = OpenRouterToolAdapter(spec, transport=mock_transport)
            # M4: explicit cache_policy="none" must NOT be overridden!
            self.assertEqual(OpenRouterToolAdapter(ModelSpec("x", "anthropic/x", "small", 1.0, 1.0, cache_policy="none")).cache_policy, "none")

            cdir = root / "camp1"
            create_campaign(cdir, campaign_id="camp1", instances=[inst], adapters=[adapter], campaign_cap_usd=5.0)
            with self.assertRaises(FileExistsError):
                create_campaign(cdir, campaign_id="camp1", instances=[inst], adapters=[adapter])

            resume_campaign(cdir, instances_root=inst_root, adapters=[adapter], verbose=False)
            ver_camp = verify_campaign(cdir, instances_root=inst_root)
            self.assertEqual(ver_camp["counts"]["verified"], 1)
            self.assertEqual(ver_camp["counts"]["scorable"], 1)
            rep = ver_camp["reports"][0]
            ep_path = Path(rep["episode_path"])
            recs = [json.loads(l) for l in ep_path.read_text(encoding="utf-8").splitlines()]
            final_rec = recs[-1]

            # H4 regression: replay MUST skip failed 429 attempt (exact turn count & frame count!)
            replay_doc = build_v4_replay_from_jsonl(ep_path)
            self.assertTrue(replay_doc["meta"]["clear"])
            self.assertEqual(replay_doc["meta"]["turns"], final_rec["turns"])
            self.assertEqual(len(replay_doc["frames"]), final_rec["turns"] + 1)

            # C2 Tamper Tests:
            # 1) Forged final.terminal
            t_term = root / "t_term.jsonl"
            r_mod = json.loads(json.dumps(recs))
            r_mod[-1]["terminal"] = "partial"
            t_term.write_text("\n".join(json.dumps(r) for r in r_mod) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(t_term, instances_root=inst_root)["verified"])

            # 2) Tampered final.cost_total.reported_usd
            t_cost = root / "t_cost.jsonl"
            r_mod = json.loads(json.dumps(recs))
            r_mod[-1]["cost_total"]["reported_usd"] = 0.0001
            t_cost.write_text("\n".join(json.dumps(r) for r in r_mod) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(t_cost, instances_root=inst_root)["verified"])

            # 3) Tampered final.usage_total.output_tokens
            t_tok = root / "t_tok.jsonl"
            r_mod = json.loads(json.dumps(recs))
            r_mod[-1]["usage_total"]["output_tokens"] = 1
            t_tok.write_text("\n".join(json.dumps(r) for r in r_mod) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(t_tok, instances_root=inst_root)["verified"])

            # 4) Dangling model_response without turn_result
            t_dang = root / "t_dang.jsonl"
            last_mr = max(i for i, r in enumerate(recs) if r["type"] == "model_response")
            t_dang.write_text("\n".join(json.dumps(r) for r in recs[: last_mr + 1]) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(t_dang, instances_root=inst_root)["verified"])

            # 5) Missing validation.json sidecar when instances_root provided
            (inst_root / inst.instance_id / "validation.json").unlink()
            self.assertFalse(verify_episode(ep_path, instances_root=inst_root)["verified"])

    def test_h3_c3_error_classification_stream_drop_and_ledger_reload(self) -> None:
        """H3 & C3 regressions: HTTP 500, HTTP 400, IncompleteRead, HTTP-200 error, and SpendLedger reload."""
        inst, val = generate_kitchen(1, 0.0, 0.0, seed=51002)
        spec = ModelSpec("m_err", "openai/gpt-mock", "frontier", 2.0, 10.0)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) HTTP 500 -> uncertain billing, NO auto-retry, verifies cleanly as non-scorable runner_error!
            calls_500 = {"n": 0}
            def tr_500(w: dict[str, Any], t: int) -> tuple[int, dict[str, Any]]:
                calls_500["n"] += 1
                raise urllib.error.HTTPError("https://mock", 500, "Internal Error", {}, io.BytesIO(b"err"))

            ledger = SpendLedger(root / "spend500.jsonl", cap_usd=10.0)
            ep500 = root / "ep500.jsonl"
            run_episode(
                episode_id="ep500", campaign_id="c", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=tr_500), episode_path=ep500, ledger=ledger,
            )
            self.assertEqual(calls_500["n"], 1)
            self.assertGreater(ledger.uncertain_usd, 0.0)
            ver500 = verify_episode(ep500)
            self.assertTrue(ver500["verified"], ver500["errors"])
            self.assertFalse(ver500["scorable"])
            self.assertFalse(ver500["cost_complete"])

            # 2) http.client.IncompleteRead -> caught cleanly as uncertain_billing runner_error!
            def tr_inc(w: dict[str, Any], t: int) -> tuple[int, dict[str, Any]]:
                raise http.client.IncompleteRead(b"partial")

            ep_inc = root / "ep_inc.jsonl"
            res_inc = run_episode(
                episode_id="ep_inc", campaign_id="c", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=tr_inc), episode_path=ep_inc,
            )
            self.assertEqual(res_inc["terminal"], "runner_error")
            self.assertTrue(verify_episode(ep_inc)["verified"])

            # 3) HTTP 400 -> non_billed, no retry, verified runner_error
            def tr_400(w: dict[str, Any], t: int) -> tuple[int, dict[str, Any]]:
                raise urllib.error.HTTPError("https://mock", 400, "Bad Request", {}, io.BytesIO(b'{"error":"bad"}'))

            ep400 = root / "ep400.jsonl"
            run_episode(
                episode_id="ep400", campaign_id="c", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=tr_400), episode_path=ep400,
            )
            self.assertTrue(verify_episode(ep400)["verified"])

            # 4) C3 regression: SpendLedger.settle(actual_usd=None) MUST persist uncertain_usd across reload!
            sp = root / "spend_c3.jsonl"
            l1 = SpendLedger(sp, cap_usd=1.0)
            ok, rid, _ = l1.reserve(0.4, "r1")
            self.assertTrue(ok)
            l1.settle(rid, None, "r1")
            self.assertAlmostEqual(l1.uncertain_usd, 0.4)
            # Reload fresh ledger from disk -> uncertain_usd MUST still be 0.4!
            l2 = SpendLedger(sp, cap_usd=1.0)
            self.assertAlmostEqual(l2.uncertain_usd, 0.4)
            self.assertAlmostEqual(l2.committed_usd, 0.4)
            ok2, _, _ = l2.reserve(0.7, "r2")
            self.assertFalse(ok2)  # Cap enforcement preserved across resume!

    def test_h5_m6_sqlite_truncated_jsonl_unequal_orders_and_paired_ci(self) -> None:
        """H5, M6, SQLite weighting, truncated JSONL resilience, single-counted burns, paired bootstrap."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            inst1, val1 = generate_kitchen(1, 0.0, 0.0, seed=52001)
            inst2, val2 = generate_kitchen(2, 0.7, 0.5, seed=52002)
            save_instance(inst_root, inst1, val1)
            save_instance(inst_root, inst2, val2)

            cdir = root / "camp_pol"
            adapters = [PolicyAdapter(SequentialPolicy()), PolicyAdapter(SmartOnlinePolicy())]
            create_campaign(cdir, campaign_id="camp_pol", instances=[inst1, inst2], adapters=adapters, campaign_cap_usd=0.0)
            resume_campaign(cdir, instances_root=inst_root, adapters=adapters, verbose=False)

            # H5 regression: place a truncated crashed JSONL file in episodes/ -> build_index MUST NOT crash!
            valid_ep = next((cdir / "episodes").glob("*.jsonl"))
            lines = valid_ep.read_text(encoding="utf-8").splitlines()
            trunc_ep = cdir / "episodes" / "crashed_trunc.jsonl"
            m0 = json.loads(lines[0])
            m0["episode_id"] = "crashed_trunc"
            trunc_ep.write_text(json.dumps(m0) + "\n" + lines[1] + "\n" + '{"type":"turn_res', encoding="utf-8")

            db = build_index([cdir], inst_root, root / "index.sqlite")
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            tr_row = dict(conn.execute("SELECT * FROM episodes WHERE episode_id='crashed_trunc'").fetchone())
            self.assertEqual(tr_row["verified"], 0)
            self.assertEqual(tr_row["scorable"], 0)

            # Unequal order counts (2 vs 6) + M6 missing cost label check
            conn.execute(
                """
                INSERT INTO episodes VALUES (
                    'ep_u1','c','i1','test_m','llm',0,1,0.0,0.0,2,2,'p','l','c','full_clear',1,1,1,1,1,100,200,0,0,0.01,0.01,0,0,0,0,5,10,'h','p','s',100,50
                )
                """
            )
            conn.execute(
                """
                INSERT INTO episodes VALUES (
                    'ep_u2','c','i2','test_m','llm',0,1,0.0,0.0,6,0,'p','l','c','partial',1,1,1,1,1,300,400,0,0,0.03,0.03,0,0,0,0,5,10,'h','p','s',100,50
                )
                """
            )
            conn.execute(
                """
                INSERT INTO episodes VALUES (
                    'ep_mc','c','i1','missing_cost_m','llm',0,1,0.0,0.0,4,4,'p','l','c','full_clear',1,1,1,1,0,100,200,0,0,NULL,0.01,0,0,0,0,5,10,'h','p','s',100,50
                )
                """
            )
            conn.commit()
            conn.close()

            rows = query_cell_summary(db)
            tm = next(r for r in rows if r["model_setup"] == "test_m")
            self.assertAlmostEqual(tm["clear_rate"], 0.5)
            self.assertAlmostEqual(tm["usd_per_cleared_order"], 0.04 / 2.0)

            summ = summarize_from_db(db)
            md = format_markdown_report(summ)
            self.assertIn("missing cost", md)  # M6 fix: clears > 0 with missing cost prints "missing cost", not "no clear"!

            # Paired bootstrap CI test
            eps_a = [
                {"instance_id": "a", "verified": 1, "scorable": 1, "terminal": "full_clear", "served_orders": 4, "n_orders": 4, "tool_calls": 20, "invalids": 0, "burns": 0},
                {"instance_id": "b", "verified": 1, "scorable": 1, "terminal": "full_clear", "served_orders": 4, "n_orders": 4, "tool_calls": 20, "invalids": 0, "burns": 0},
            ]
            eps_b = [
                {"instance_id": "a", "verified": 1, "scorable": 1, "terminal": "partial", "served_orders": 2, "n_orders": 4, "tool_calls": 20, "invalids": 0, "burns": 0},
                {"instance_id": "b", "verified": 1, "scorable": 1, "terminal": "partial", "served_orders": 2, "n_orders": 4, "tool_calls": 20, "invalids": 0, "burns": 0},
            ]
            pb = paired_bootstrap_delta(eps_a, eps_b, reps=200)
            self.assertEqual(pb["paired_instances"], 2)
            self.assertAlmostEqual(pb["point_delta"]["clear_rate"], 1.0)

            # Single-counted burn verification
            menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
            b_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 100),), menu=menu)
            b_cdir = root / "camp_burn"
            b_ep = b_cdir / "episodes" / "burn_ep.jsonl"
            env = KitchenEnv(b_inst, early_stop=False)
            with EpisodeRecorder(b_ep) as rec:
                rec.write_meta(
                    episode_id="burn_ep", campaign_id="cb", instance=b_inst, model_setup_id="p",
                    attempt=0, adapter_type="policy", model_meta={}, harness_limits={"early_stop": False},
                )
                rec.write_kitchen_ref(b_inst)
                rec.write_initial_state(0, env.initial_flat_state, env.initial_state_hash)
                rec.write_changes(env.t0_changes, do_fsync=True)
                for ti, batch in enumerate([
                    [ToolCall("collect", {"ingredient": "beef"}), ToolCall("cook", {"ingredient": "beef"})],
                    [ToolCall("wait", {"seconds": 26})],
                ], start=1):
                    rid = f"burn_ep:t{ti}:a0"
                    rec.write_policy_decision(
                        turn=ti, request_id=rid, tick=env.tick, state_hash=env.state_hash(),
                        observation_sha256="x", batch=[{"name": c.name, "arguments": c.arguments} for c in batch],
                        policy_name="p",
                    )
                    out = env.step_batch(batch)
                    rec.write_turn_result(rid, out)
                rec.write_final(
                    terminal="partial", tick=env.tick, state_hash=env.state_hash(), turns=env.turn_count,
                    tool_calls=env.action_count, served=0, requested=1, full_clear=False, invalids=0,
                    burns=env.burn_count, reason_counts={}, empty_turns=0, truncated_turns=0,
                    usage_total={}, cost_total={}, usage_complete=False, cost_complete=False,
                )
            b_db = build_index([b_cdir], None, root / "burn.sqlite")
            self.assertEqual(query_single_counted_burns(b_db, "burn_ep"), 1)


if __name__ == "__main__":
    unittest.main()
