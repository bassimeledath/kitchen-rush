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

        # Default env has unlimited hands (max_hands=None -> no artificial 4-hand cap)
        self.assertIsNone(env.static_context()["max_hands"])
        self.assertIsNone(env.dynamic_state()["free_hands"])
        env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("collect", {"ingredient": "tomato"}),
            ToolCall("collect", {"ingredient": "cheese"}),
        ])
        self.assertEqual(len(env.hands), 4)
        # Explicit max_hands=4 still raises NO_FREE_HAND when full
        capped_env = KitchenEnv(inst, early_stop=False, max_hands=4)
        capped_env.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("collect", {"ingredient": "tomato"}),
            ToolCall("collect", {"ingredient": "cheese"}),
        ])
        self.assertEqual(capped_env.dynamic_state()["free_hands"], 0)
        self.assertEqual(capped_env.step_batch([ToolCall("collect", {"ingredient": "beef"})]).actions[0].reason_code, RC_NO_FREE_HAND)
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
        self.assertEqual(len(LEVEL_PRESETS), 5)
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

        # L5 (spec §4.1): K=1 only permits R in {0.0, 1.0}; H1: certified n_orders must equal 4
        with self.assertRaises(ValueError):
            generate_kitchen(1, 0.5, 0.25, seed=99, max_candidates=5)
        with self.assertRaises(ValueError):
            generate_kitchen(2, 0.5, 0.5, seed=99, n_orders=2, max_candidates=2)
        # max_candidates=0 cannot certify -> UnsupportedConfiguration
        with self.assertRaises(UnsupportedConfiguration):
            generate_kitchen(1, 0.0, 0.0, seed=99, max_candidates=0)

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
                    'ep_u1','c','i1','test_m','sha_a','llm',0,1,0.0,0.0,0,2,2,'p','l','c','full_clear',1,1,1,1,1,1,100,200,0,0,0.01,0.01,0,0,0,0,5,10,'h','p','s',100,50,1.0,0.0
                )
                """
            )
            conn.execute(
                """
                INSERT INTO episodes VALUES (
                    'ep_u2','c','i2','test_m','sha_a','llm',0,1,0.0,0.0,0,6,0,'p','l','c','partial',1,1,1,1,1,1,300,400,0,0,0.03,0.03,0,0,0,0,5,10,'h','p','s',100,50,1.0,0.0
                )
                """
            )
            conn.execute(
                """
                INSERT INTO episodes VALUES (
                    'ep_mc','c','i1','missing_cost_m','sha_b','llm',0,1,0.0,0.0,0,4,4,'p','l','c','full_clear',1,1,1,1,1,0,100,200,0,0,NULL,0.01,0,0,0,0,5,10,'h','p','s',100,50,1.0,0.0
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

    def test_round2_c1_verifier_tamper_authenticates_raw_response_delta_and_limits(self) -> None:
        """Round-2 C1: forged batch/usage/cost vs raw response, tampered delta, missing schemas, bad limits, dup id, post-term turn."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
            inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu)
            spec = ModelSpec("m:test", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none")

            def _transport(_payload: dict, _timeout: int) -> tuple[int, dict]:
                return 200, {
                    "model": "openai/gpt-test",
                    "provider": "mock",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {"id": "tc1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                                    {"id": "tc2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                                    {"id": "tc3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50, "cost": 0.002},
                }

            ep_path = root / "ep_ok.jsonl"
            adapter = OpenRouterToolAdapter(spec, transport=_transport, retry_backoff_s=0.0)
            run_episode(episode_id="ep_ok", campaign_id="c1", instance=inst, adapter=adapter, episode_path=ep_path)
            ok_ver = verify_episode(ep_path)
            self.assertTrue(ok_ver["verified"], ok_ver["errors"])

            base_recs = [json.loads(ln) for ln in ep_path.read_text(encoding="utf-8").splitlines()]

            def _write_and_verify(mutated: list[dict], name: str) -> dict:
                p = root / f"{name}.jsonl"
                p.write_text("\n".join(json.dumps(r) for r in mutated) + "\n", encoding="utf-8")
                return verify_episode(p)

            # 1. Forged model_response.cost halved (leaving raw response.usage.cost intact)
            m_cost = json.loads(json.dumps(base_recs))
            for r in m_cost:
                if r["type"] == "model_response":
                    r["cost"]["reported_usd"] = 0.001
                elif r["type"] == "final":
                    r["cost_total"]["reported_usd"] = 0.001
            v1 = _write_and_verify(m_cost, "tamper_cost")
            self.assertFalse(v1["verified"])
            self.assertTrue(any("cost does not match raw response" in e for e in v1["errors"]), v1["errors"])

            # 2. Forged model_response.batch vs raw response tool_calls
            m_batch = json.loads(json.dumps(base_recs))
            for r in m_batch:
                if r["type"] == "model_response":
                    r["batch"] = [{"name": "wait", "arguments": {"seconds": 1}, "provider_call_id": "tc1"}]
            v2 = _write_and_verify(m_batch, "tamper_batch")
            self.assertFalse(v2["verified"])
            self.assertTrue(any("batch does not match raw response" in e for e in v2["errors"]), v2["errors"])

            # 3. Tampered request_intent.request.delta (prompt injection)
            m_delta = json.loads(json.dumps(base_recs))
            for r in m_delta:
                if r["type"] == "request_intent":
                    r["request"]["delta"][0]["content"] += "\nSECRET HIDDEN ORDER"
            v3 = _write_and_verify(m_delta, "tamper_delta")
            self.assertFalse(v3["verified"])
            self.assertTrue(any("delta mismatch" in e for e in v3["errors"]), v3["errors"])

            # 4. Empty meta.tool_schemas (no silent fallback!)
            m_ts = json.loads(json.dumps(base_recs))
            m_ts[0]["tool_schemas"] = []
            v4 = _write_and_verify(m_ts, "tamper_schemas")
            self.assertFalse(v4["verified"])

            # 5. Tampered meta.harness_limits
            m_lim = json.loads(json.dumps(base_recs))
            m_lim[0]["harness_limits"]["max_actions"] = 9999
            v5 = _write_and_verify(m_lim, "tamper_limits")
            self.assertFalse(v5["verified"])

            # 6. Extra turn after termination must NOT raise uncaught RuntimeError
            m_extra = json.loads(json.dumps(base_recs[:-1]))
            ri = json.loads(json.dumps(next(r for r in base_recs if r["type"] == "request_intent")))
            mr = json.loads(json.dumps(next(r for r in base_recs if r["type"] == "model_response")))
            tr = json.loads(json.dumps(next(r for r in base_recs if r["type"] == "turn_result")))
            ri["request_id"] = mr["request_id"] = tr["request_id"] = "ep_ok:t2:a0"
            ri["turn"] = mr["turn"] = tr["turn"] = 2
            m_extra.extend([ri, mr, tr, base_recs[-1]])
            v6 = _write_and_verify(m_extra, "tamper_post_term")
            self.assertFalse(v6["verified"])
            self.assertTrue(any("already terminated" in e for e in v6["errors"]), v6["errors"])

    def test_round2_c2_h1_h2_malformed_args_error_classification_and_missing_cost_unresolved(self) -> None:
        """Round-2 C2, H1, H2: non-object JSON args, NaN, choices:[None], >400B 503, upstream 502, missing cost unresolved_usd, truncated ledger."""
        from kitchenrush.v4.adapters import _classify_error, _normalize_tool_call

        # C2: non-object JSON args & NaN never crash _normalize_tool_call or KitchenEnv
        for raw_arg in ("null", "[]", "42", '"beef"', "NaN"):
            tc, err = _normalize_tool_call({"id": "tc_x", "function": {"name": "plate", "arguments": raw_arg}})
            self.assertIsNotNone(err)
            self.assertIsInstance(tc.arguments, dict)
            self.assertIn("__raw__", tc.arguments)

        # C2: non-dict ToolCall.arguments directly into KitchenEnv must not crash
        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu)
        env = KitchenEnv(inst, early_stop=False)
        out = env.step_batch([ToolCall("collect", "not_a_dict"), ToolCall("wait", [1, 2])])  # type: ignore[arg-type]
        self.assertEqual(out.actions[0].status, "invalid")
        self.assertEqual(out.actions[0].reason_code, "BAD_ARGUMENTS")
        self.assertEqual(out.actions[1].status, "cancelled")

        # H1: >400B HTTP 503 pre-dispatch vs upstream 502 vs 503 auth error
        big_503 = json.dumps({"pad": "x" * 600, "error": {"code": 503, "message": "No endpoints found for model"}})
        self.assertEqual(_classify_error(503, big_503), (True, True))
        upstream_502 = json.dumps({"error": {"code": 502, "message": "Provider returned error: upstream unavailable"}})
        self.assertEqual(_classify_error(503, upstream_502), (False, False))
        self.assertEqual(_classify_error(200, upstream_502), (False, False))
        auth_503 = json.dumps({"error": {"code": 503, "message": "Invalid API key"}})
        self.assertEqual(_classify_error(503, auth_503), (False, True))

        # C2 + H2: missing cost retains unresolved_reservations_usd, choices:[None] handled safely, truncated spend.jsonl loads
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = ModelSpec("m:mc", "openai/gpt-mc", "small", 1.0, 2.0, cache_policy="none")
            ledger_path = root / "spend.jsonl"
            ledger = SpendLedger(ledger_path, cap_usd=10.0)

            def _missing_cost_transport(_payload: dict, _timeout: int) -> tuple[int, dict]:
                return 200, {
                    "model": "openai/gpt-mc",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {"id": "c1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                                    {"id": "c2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                                    {"id": "c3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                                ],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},  # cost omitted!
                }

            ep_mc = root / "ep_mc.jsonl"
            run_episode(
                episode_id="ep_mc",
                campaign_id="c_mc",
                instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_missing_cost_transport, retry_backoff_s=0.0),
                episode_path=ep_mc,
                ledger=ledger,
            )
            final_rec = json.loads(ep_mc.read_text(encoding="utf-8").splitlines()[-1])
            self.assertFalse(final_rec["cost_complete"])
            self.assertGreater(final_rec["unresolved_reservations_usd"], 0.0)
            self.assertTrue(verify_episode(ep_mc)["verified"])

            # Truncated tail line in spend.jsonl must not crash reload
            with ledger_path.open("a", encoding="utf-8") as f:
                f.write('{"event":"reserve","reservation_id":"trunc')
            reloaded = SpendLedger(ledger_path, cap_usd=10.0)
            self.assertGreater(reloaded.uncertain_usd, 0.0)

            # choices: [None] -> ProviderError(uncertain_billing=True) without crash
            ep_none = root / "ep_none.jsonl"
            run_episode(
                episode_id="ep_none",
                campaign_id="c_mc",
                instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=lambda _p, _t: (200, {"choices": [None]}), retry_backoff_s=0.0),
                episode_path=ep_none,
                ledger=reloaded,
            )
            fin_none = json.loads(ep_none.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(fin_none["terminal"], "runner_error")
            self.assertGreater(fin_none["unresolved_reservations_usd"], 0.0)

    def test_round2_m1_l3_l4_engine_edge_cases(self) -> None:
        """Round-2 M1 (pre-arrival plating soundness & prio 4 before 5), L3 (discard dish+state), L4 (turn:end before episode:end)."""
        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        # M1 counterexample: O1 active (d=4), O2 pending (a=4, d=5). At t=2 chef holds bun:
        # O1 needs 3s (plate 2 + serve 1 -> t=5 > 4), O2 can be plated at t=2..4 (legal via O1!) & served at t=4..5!
        inst = _make_handcrafted_instance(
            orders=(Order("O1", "R1", 0, 4), Order("O2", "R1", 4, 5)),
            menu=menu,
        )
        env = KitchenEnv(inst, early_stop=True)
        out1 = env.step_batch([ToolCall("collect", {"ingredient": "bun"}), ToolCall("wait", {"seconds": 1})])
        self.assertFalse(out1.terminated, "M1: must NOT falsely early-stop when O2 can be plated via O1 before arrival")
        out2 = env.step_batch([ToolCall("plate", {"recipe_id": "R1"})])
        self.assertEqual(env.tick, 4)
        out3 = env.step_batch([ToolCall("serve", {"order_id": "O2"})])
        self.assertEqual(out3.actions[0].status, "done")
        self.assertEqual(env.served_count, 1)

        # M1: same-tick serve (priority 4) must precede sibling order_expired (priority 5)
        inst_prio = _make_handcrafted_instance(
            orders=(Order("O1", "R1", 0, 4), Order("O2", "R1", 0, 4)),
            menu=menu,
        )
        env_p = KitchenEnv(inst_prio, early_stop=False)
        env_p.step_batch([ToolCall("collect", {"ingredient": "bun"}), ToolCall("plate", {"recipe_id": "R1"})])
        self.assertEqual(env_p.tick, 3)
        out_p = env_p.step_batch([ToolCall("serve", {"order_id": "O1"}), ToolCall("wait", {"seconds": 1})])
        causes = [row[8] for row in out_p.changes]
        serve_idx = max(i for i, c in enumerate(causes) if c == "call:2.0")
        exp_idx = min(i for i, c in enumerate(causes) if c == "event:expired:O2")
        self.assertLess(serve_idx, exp_idx, f"Priority 4 serve must precede priority 5 expiry; causes={causes}")

        # L4: turn:N:end must never be preceded by episode:end
        turn_end_idx = causes.index("turn:2:end")
        if "episode:end" in causes:
            self.assertLess(turn_end_idx, causes.index("episode:end"))

        # L3: discard("dish:R1", state="RAW") rejected with BAD_ARGUMENTS
        env_d = KitchenEnv(inst_prio, early_stop=False)
        env_d.step_batch([ToolCall("collect", {"ingredient": "bun"}), ToolCall("plate", {"recipe_id": "R1"})])
        out_d = env_d.step_batch([ToolCall("discard", {"item": "dish:R1", "state": "RAW"})])
        self.assertEqual(out_d.actions[0].status, "invalid")
        self.assertEqual(out_d.actions[0].reason_code, "BAD_ARGUMENTS")

    def test_round2_h3_h4_m2_m4_l1_policies_index_replay_and_hamilton(self) -> None:
        """Round-2 H3 (index witness verify), H4 (policy hand conflict recovery), M2 (replay dangling), M4 (partial-cost *), L1 (R=0.9, C=5)."""
        # L1: allocate_capacities exact half-edge R=0.9, C=5 -> B=1 (not 0)
        caps, C, _ = allocate_capacities({"pan": 6}, 0.9, random.Random(1))
        self.assertEqual(C, 5)
        self.assertEqual(caps["pan"], 2)

        # H4: SmartOnlinePolicy discards conflicting held item instead of looping wait(1) into STALL_TURNS
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"),)),
            "R2": Recipe("R2", (RecipeItem("egg", False, "pan"),)),
        }
        inst_h4 = _make_handcrafted_instance(
            orders=(Order("O1", "R1", 0, 50), Order("O2", "R2", 0, 50)),
            menu=menu,
            capacities={"pan": 2, "pot": 1, "oven": 1, "grill": 1},
        )
        env_h4 = KitchenEnv(inst_h4, early_stop=False)
        # Put cooked beef + cooked egg in hands simultaneously (free_hands=2, nothing on slots)
        env_h4.step_batch([
            ToolCall("collect", {"ingredient": "beef"}),
            ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "egg"}),
            ToolCall("cook", {"ingredient": "egg"}),
        ])
        env_h4.step_batch([ToolCall("wait", {"seconds": 12})])
        env_h4.step_batch([
            ToolCall("collect_cooked", {"ingredient": "beef"}),
            ToolCall("collect_cooked", {"ingredient": "egg"}),
        ])
        self.assertEqual(len(env_h4.hands), 2)
        pol = SmartOnlinePolicy()
        chosen = pol.choose(env_h4.static_context(), env_h4.dynamic_state())
        self.assertEqual(chosen[0].name, "discard")

        # H3 + M2: build_index checks witness; replay skips dangling model_response without turn_result
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            inst, val = generate_kitchen(1, 0.0, 0.0, seed=53001)
            save_instance(inst_root, inst, val)
            cdir = root / "camp_h3"
            adapters = [PolicyAdapter(SmartOnlinePolicy())]
            create_campaign(cdir, campaign_id="camp_h3", instances=[inst], adapters=adapters, campaign_cap_usd=0.0)
            resume_campaign(cdir, instances_root=inst_root, adapters=adapters, verbose=False)

            # Corrupt archived witness -> build_index must mark verified=0 (matching verify_campaign!)
            vpath = inst_root / inst.instance_id / "validation.json"
            vdata = json.loads(vpath.read_text(encoding="utf-8"))
            vdata["witness_actions"] = [{"name": "wait", "arguments": {"seconds": 1}}]
            vpath.write_text(json.dumps(vdata), encoding="utf-8")
            db = build_index([cdir, cdir], inst_root, root / "idx.sqlite")  # also tests duplicate cdir dedup
            conn = sqlite3.connect(str(db))
            row = conn.execute("SELECT verified, scorable FROM episodes").fetchone()
            conn.close()
            self.assertEqual(row, (0, 0))

            # M2: truncated JSONL with dangling policy_decision must not fabricate a replay frame
            ep_file = next((cdir / "episodes").glob("*.jsonl"))
            lines = ep_file.read_text(encoding="utf-8").splitlines()
            # Keep through first policy_decision (before its turn_result) + truncated tail
            pd_idx = next(i for i, ln in enumerate(lines) if json.loads(ln).get("type") == "policy_decision")
            dang_path = root / "dangling.jsonl"
            dang_path.write_text("\n".join(lines[: pd_idx + 1]) + '\n{"type":"turn_', encoding="utf-8")
            rep = build_v4_replay_from_jsonl(dang_path)
            self.assertEqual(len(rep["frames"]), 1)  # only initial frame; dangling decision not executed!

    def test_round3_c1_c2_m1_manifest_spoof_nonwinning_cherrypick_and_call_id(self) -> None:
        """Round-3 C1, C2, M1: manifest adapter/model spoofing, forged non-winning retries, call_id tamper, AttributeError guard."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            inst, val = generate_kitchen(1, 0.0, 0.0, seed=54001)
            save_instance(inst_root, inst, val)
            spec = ModelSpec("m:llm", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none")

            def _ok_transport(_p: dict, _t: int) -> tuple[int, dict]:
                return 200, {
                    "model": "openai/gpt-test",
                    "choices": [
                        {
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "wait", "arguments": '{"seconds":1}'}}],
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.001},
                }

            cdir = root / "camp_c1"
            llm_ad = OpenRouterToolAdapter(spec, transport=_ok_transport, retry_backoff_s=0.0)
            manifest = create_campaign(cdir, campaign_id="camp_c1", instances=[inst], adapters=[llm_ad], campaign_cap_usd=10.0)

            # C1: spoofing a policy episode under an LLM's model_setup_id must fail verify_episode(manifest=manifest)
            ep_id = manifest["planned_episodes"][0]["episode_id"]
            spoof_path = cdir / "episodes" / f"{ep_id}.jsonl"
            pol = PolicyAdapter(SmartOnlinePolicy())
            run_episode(episode_id=ep_id, campaign_id="camp_c1", instance=inst, adapter=pol, episode_path=spoof_path)
            recs = [json.loads(ln) for ln in spoof_path.read_text(encoding="utf-8").splitlines()]
            recs[0]["model_setup_id"] = "m:llm"
            spoof_path.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
            ver_spoof = verify_episode(spoof_path, instances_root=inst_root, manifest=manifest)
            self.assertFalse(ver_spoof["verified"])
            self.assertTrue(any("adapter_type" in e or "model_meta" in e for e in ver_spoof["errors"]), ver_spoof["errors"])

            # C1: resume_campaign rejects mismatched adapter metadata
            bad_spec = ModelSpec("m:llm", "openai/gpt-stronger", "frontier", 5.0, 15.0, cache_policy="none")
            with self.assertRaises(ValueError):
                resume_campaign(cdir, instances_root=inst_root, adapters=[OpenRouterToolAdapter(bad_spec, transport=_ok_transport)], verbose=False)

            # C2: forged non-winning HTTP 504 labelled non_billed + uncertain_billing=False must fail verify_episode
            menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
            tiny = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu)
            ep_llm = root / "ep_c2.jsonl"
            def _win_transport(_p: dict, _t: int) -> tuple[int, dict]:
                return 200, {
                    "model": "openai/gpt-test",
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant", "content": None,
                            "tool_calls": [
                                {"id": "a1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                                {"id": "a2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                                {"id": "a3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                            ],
                        },
                    }],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "cost": 0.001},
                }
            run_episode(
                episode_id="ep_c2", campaign_id="c2", instance=tiny,
                adapter=OpenRouterToolAdapter(spec, transport=_win_transport, retry_backoff_s=0.0),
                episode_path=ep_llm,
            )
            base_recs = [json.loads(ln) for ln in ep_llm.read_text(encoding="utf-8").splitlines()]
            ri_idx = next(i for i, r in enumerate(base_recs) if r["type"] == "request_intent")
            fake_ri = json.loads(json.dumps(base_recs[ri_idx]))
            fake_ri["request_id"] = "ep_c2:t1:a_fake"
            fake_mr = {
                "type": "model_response", "turn": 1, "request_id": "ep_c2:t1:a_fake",
                "response": None, "assistant_message_for_history": None, "batch": [],
                "http_status": 504, "error": "HTTP 504: Gateway Timeout", "finish_reason": None,
                "turn_issue": "http_error", "usage": {}, "cost": {"reported_usd": 0.0, "cost_source": "non_billed", "list_usd": None},
                "timing": {}, "served_by": {}, "uncertain_billing": False, "winning_attempt": False,
            }
            forged = base_recs[:ri_idx] + [fake_ri, fake_mr] + base_recs[ri_idx:]
            forged_p = root / "forged_504.jsonl"
            forged_p.write_text("\n".join(json.dumps(r) for r in forged) + "\n", encoding="utf-8")
            v_c2 = verify_episode(forged_p)
            self.assertFalse(v_c2["verified"])
            self.assertTrue(any("504" in e or "non-retryable" in e for e in v_c2["errors"]), v_c2["errors"])

            # M1: tampering turn_result.actions[0].call_id must fail verify_episode
            tamper_cid = json.loads(json.dumps(base_recs))
            for r in tamper_cid:
                if r["type"] == "turn_result":
                    r["actions"][0]["call_id"] = "call:1.999"
            cid_p = root / "tamper_cid.jsonl"
            cid_p.write_text("\n".join(json.dumps(r) for r in tamper_cid) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(cid_p)["verified"])

    def test_round3_c3_cli_run_baselines_with_offline_witness(self) -> None:
        """Round-3 C3: end-to-end scripts/run_v4.py build-bank + run-baselines (including offline_witness) + report."""
        import os
        import subprocess
        import sys

        script = Path(__file__).resolve().parents[1] / "scripts" / "run_v4.py"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_dir = root / "instances"
            bank = root / "bank.json"
            camp = root / "camp"
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

            r1 = subprocess.run(
                [sys.executable, str(script), "build-bank", "--instances-dir", str(inst_dir), "--bank", str(bank), "--levels", "L1", "--seeds-per-level", "1", "--start-seed", "55000"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)

            r2 = subprocess.run(
                [sys.executable, str(script), "run-baselines", "--instances-dir", str(inst_dir), "--bank", str(bank), "--campaign-dir", str(camp), "--campaign-id", "cli_test", "--policies", "smart_online,offline_witness"],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
            self.assertIn("policy:offline_witness_clairvoyant", r2.stdout)
            self.assertIn("1/1 (100%", r2.stdout)

            r3 = subprocess.run(
                [sys.executable, str(script), "report", "--db", str(camp / "index.sqlite")],
                capture_output=True, text=True, env=env, check=False,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr + r3.stdout)
            self.assertIn("planned=2 | attempted=2", r3.stdout)

    def test_round3_h1_h2_h3_h4_m2_ledger_repair_policies_errors_and_speculative(self) -> None:
        """Round-3 H1 (two-step SpendLedger repair), H2 (dup held cooked & orphan dish), H3 (504/503 metadata), H4 (speculative physics), M2 (horizon clamp)."""
        from kitchenrush.v4.adapters import _classify_error

        # H1: two-step SpendLedger crash recovery (torn tail -> repair -> new append -> second reload!)
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "spend.jsonl"
            led1 = SpendLedger(lp, cap_usd=10.0)
            ok, rid1, _ = led1.reserve(1.25, "req1")
            self.assertTrue(ok)
            led1.settle(rid1, 0.5, "req1")
            with lp.open("ab") as f:
                f.write(b'{"event":"reserve","reservation_id":"torn_tail')
            led2 = SpendLedger(lp, cap_usd=10.0)  # repairs torn tail on disk
            ok2, rid2, _ = led2.reserve(0.75, "req2")
            self.assertTrue(ok2)
            led2.settle(rid2, 0.25, "req2")
            led3 = SpendLedger(lp, cap_usd=10.0)  # second reload must succeed cleanly!
            self.assertAlmostEqual(led3.settled_usd, 0.75)

        # H2: duplicate held cooked ingredient & orphaned plated dish recovery
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"),)),
            "R2": Recipe("R2", (RecipeItem("bun", False, None),)),
        }
        inst_dup = _make_handcrafted_instance(
            orders=(Order("O1", "R1", 0, 50), Order("O2", "R1", 0, 50)),
            menu=menu,
            capacities={"pan": 2, "pot": 1, "oven": 1, "grill": 1},
        )
        env_dup = KitchenEnv(inst_dup, early_stop=False)
        env_dup.step_batch([
            ToolCall("collect", {"ingredient": "beef"}), ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "beef"}), ToolCall("cook", {"ingredient": "beef"}),
        ])
        env_dup.step_batch([ToolCall("wait", {"seconds": 10})])
        env_dup.step_batch([
            ToolCall("collect_cooked", {"ingredient": "beef"}),
            ToolCall("collect_cooked", {"ingredient": "beef"}),
        ])
        self.assertEqual(len(env_dup.hands), 2)
        self.assertEqual(SmartOnlinePolicy().choose(env_dup.static_context(), env_dup.dynamic_state())[0].name, "discard")

        # H2: orphaned plated dish after order expiry -> discarded by both SequentialPolicy & SmartOnlinePolicy
        inst_orph = _make_handcrafted_instance(orders=(Order("O1", "R2", 0, 3), Order("O2", "R1", 0, 50)), menu=menu)
        env_o = KitchenEnv(inst_orph, early_stop=False)
        env_o.step_batch([ToolCall("collect", {"ingredient": "bun"}), ToolCall("plate", {"recipe_id": "R2"}), ToolCall("wait", {"seconds": 1})])
        self.assertEqual(SmartOnlinePolicy().choose(env_o.static_context(), env_o.dynamic_state())[0].name, "discard")
        self.assertEqual(SequentialPolicy().choose(env_o.static_context(), env_o.dynamic_state())[0].name, "discard")

        # H3: outer HTTP 504/502 with embedded 429 is STILL uncertain; HTTP 503 with metadata.provider_name is uncertain
        self.assertEqual(_classify_error(504, json.dumps({"error": {"code": 429, "message": "rate limit"}})), (False, False))
        self.assertEqual(_classify_error(502, json.dumps({"error": {"code": 400, "message": "unauthorized"}})), (False, False))
        upstream_503 = json.dumps({"error": {"message": "Model is currently overloaded", "metadata": {"provider_name": "DeepInfra"}}})
        self.assertEqual(_classify_error(503, upstream_503), (False, False))

        # H4: allow_speculative_preparation=True sets physics["allow_speculative_preparation"]=True
        spec_inst = _make_handcrafted_instance(orders=(Order("O1", "R2", 0, 20),), menu=menu, allow_spec=True)
        self.assertTrue(spec_inst.physics["allow_speculative_preparation"])

        # M2: DUR_LONG chop clamped at horizon_tick - 1 charges 1 busy_tick and reports horizon-interrupted note
        menu_ch = {"R1": Recipe("R1", (RecipeItem("tomato", True, None),))}
        inst_cl = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 2),), menu=menu_ch)
        env_cl = KitchenEnv(inst_cl, early_stop=False)
        out_cl = env_cl.step_batch([ToolCall("collect", {"ingredient": "tomato"}), ToolCall("chop", {"ingredient": "tomato"})])
        self.assertEqual(env_cl.tick, 2)
        self.assertEqual(env_cl.busy_ticks, 2)  # 1 (collect) + 1 (clamped chop), not 3!
        self.assertIn("interrupted by horizon", out_cl.actions[1].note)

    def test_round4_h1_m2_openrouter_upstream429_big503_and_midgen_choice_error(self) -> None:
        """Round-4 H1 & M2: live OpenRouter upstream 429, >400B pre-dispatch 503 verify parity, and mid-gen choice.finish_reason=='error'."""
        import io
        import urllib.error

        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu)
        spec = ModelSpec("m:or", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none", route_order=("OpenAI",))

        def _win_resp() -> tuple[int, dict]:
            return 200, {
                "model": "openai/gpt-test",
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                            {"id": "c2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                            {"id": "c3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                        ],
                    },
                }],
                "usage": {"prompt_tokens": 80, "completion_tokens": 30, "cost": 0.001},
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # H1 #1: OpenRouter upstream HTTP 429 ("Provider returned error" + provider_name) -> retries & verifies!
            calls_429 = {"n": 0}
            def _t_up429(_p: dict, _t: int) -> tuple[int, dict]:
                calls_429["n"] += 1
                if calls_429["n"] == 1:
                    body = json.dumps({
                        "error": {"code": 429, "message": "Provider returned error", "metadata": {"provider_name": "Anthropic"}}
                    }).encode("utf-8")
                    raise urllib.error.HTTPError("https://openrouter.ai", 429, "Too Many Requests", {}, io.BytesIO(body))
                return _win_resp()

            ep1 = root / "ep_up429.jsonl"
            run_episode(
                episode_id="ep_up429", campaign_id="c4", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_t_up429, retry_backoff_s=0.0),
                episode_path=ep1,
            )
            v1 = verify_episode(ep1)
            self.assertTrue(v1["verified"], v1["errors"])
            self.assertFalse(v1["scorable"])  # L1: instances_root=None is never scorable

            # H1 #2: >400B pre-dispatch HTTP 503 -> retries & verifies via persisted error_body!
            calls_503 = {"n": 0}
            def _t_big503(_p: dict, _t: int) -> tuple[int, dict]:
                calls_503["n"] += 1
                if calls_503["n"] == 1:
                    body = json.dumps({"pad": "x" * 700, "error": {"code": 503, "message": "No endpoints found for model"}}).encode("utf-8")
                    raise urllib.error.HTTPError("https://openrouter.ai", 503, "Service Unavailable", {}, io.BytesIO(body))
                return _win_resp()

            ep2 = root / "ep_big503.jsonl"
            run_episode(
                episode_id="ep_big503", campaign_id="c4", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_t_big503, retry_backoff_s=0.0),
                episode_path=ep2,
            )
            v2 = verify_episode(ep2)
            self.assertTrue(v2["verified"], v2["errors"])
            self.assertFalse(v2["scorable"])  # L1: instances_root=None is never scorable

            # M2: OpenRouter mid-generation HTTP 200 with choices[0].finish_reason == "error" -> uncertain runner_error, not winning empty turn
            def _t_midgen(_p: dict, _t: int) -> tuple[int, dict]:
                return 200, {
                    "model": "openai/gpt-test",
                    "choices": [{"finish_reason": "error", "error": {"code": 502, "message": "Upstream stream dropped"}, "message": {"role": "assistant", "content": ""}}],
                }

            ep3 = root / "ep_midgen.jsonl"
            res3 = run_episode(
                episode_id="ep_midgen", campaign_id="c4", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_t_midgen, retry_backoff_s=0.0),
                episode_path=ep3,
            )
            self.assertEqual(res3["terminal"], "runner_error")
            v3 = verify_episode(ep3)
            self.assertTrue(v3["verified"], v3["errors"])
            self.assertFalse(v3["scorable"])

    def test_round4_h2_h3_m1_interleaved_intents_filename_binding_and_params_lock(self) -> None:
        """Round-4 H2 (interleaved intents), H3 (verbatim file copy substitution), M1 (route_order & extra params key)."""
        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu)
        spec = ModelSpec("m:lock", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none", route_order=("OpenAI",))

        def _win(_p: dict, _t: int) -> tuple[int, dict]:
            return 200, {
                "model": "openai/gpt-test",
                "choices": [{
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": "c1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                            {"id": "c2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                            {"id": "c3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                        ],
                    },
                }],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20, "cost": 0.001},
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_p = root / "ep_base.jsonl"
            run_episode(
                episode_id="ep_base", campaign_id="c4", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_win, retry_backoff_s=0.0),
                episode_path=ep_p,
            )
            base_recs = [json.loads(ln) for ln in ep_p.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(verify_episode(ep_p)["verified"])

            # H2: interleaved request_intent(a0) -> request_intent(a1) -> model_response(a0, 400) -> model_response(a1, win)
            ri_idx = next(i for i, r in enumerate(base_recs) if r["type"] == "request_intent")
            mr_idx = next(i for i, r in enumerate(base_recs) if r["type"] == "model_response")
            ri0 = json.loads(json.dumps(base_recs[ri_idx]))
            ri0["request_id"] = "ep_base:t1:a_pre"
            mr0 = {
                "type": "model_response", "turn": 1, "request_id": "ep_base:t1:a_pre",
                "response": None, "assistant_message_for_history": None, "batch": [],
                "http_status": 400, "error": "HTTP 400: bad req", "finish_reason": None,
                "turn_issue": "http_error", "usage": {}, "cost": {"reported_usd": 0.0, "cost_source": "non_billed", "list_usd": None},
                "timing": {}, "served_by": {}, "uncertain_billing": False, "winning_attempt": False,
            }
            interleaved = base_recs[:ri_idx] + [ri0, base_recs[ri_idx], mr0] + base_recs[mr_idx:]
            p_inter = root / "interleaved.jsonl"
            p_inter.write_text("\n".join(json.dumps(r) for r in interleaved) + "\n", encoding="utf-8")
            v_h2 = verify_episode(p_inter)
            self.assertFalse(v_h2["verified"])
            self.assertTrue(any("Interleaved" in e or "Out-of-order" in e for e in v_h2["errors"]), v_h2["errors"])

            # M1: injecting extra param key (top_p) into request_intent.request.params must be rejected
            inj = json.loads(json.dumps(base_recs))
            inj[ri_idx]["request"]["params"]["top_p"] = 0.5
            p_inj = root / "inj_param.jsonl"
            p_inj.write_text("\n".join(json.dumps(r) for r in inj) + "\n", encoding="utf-8")
            v_m1 = verify_episode(p_inj)
            self.assertFalse(v_m1["verified"])
            self.assertTrue(any("params mismatch" in e for e in v_m1["errors"]), v_m1["errors"])

            # H3: verbatim episode copy from ep_easy.jsonl -> ep_hard.jsonl fails verify_campaign!
            inst_root = root / "instances"
            inst_a, val_a = generate_kitchen(1, 0.0, 0.0, seed=56001)
            inst_b, val_b = generate_kitchen(1, 0.0, 0.0, seed=56002)
            save_instance(inst_root, inst_a, val_a)
            save_instance(inst_root, inst_b, val_b)
            cdir = root / "camp_h3"
            ad = PolicyAdapter(SmartOnlinePolicy())
            man = create_campaign(cdir, campaign_id="camp_h3", instances=[inst_a, inst_b], adapters=[ad], campaign_cap_usd=0.0)
            ep_a_id = man["planned_episodes"][0]["episode_id"]
            ep_b_id = man["planned_episodes"][1]["episode_id"]
            ep_a_path = cdir / "episodes" / f"{ep_a_id}.jsonl"
            ep_b_path = cdir / "episodes" / f"{ep_b_id}.jsonl"
            run_episode(
                episode_id=ep_a_id, campaign_id="camp_h3", instance=inst_a, adapter=ad,
                episode_path=ep_a_path, pricing_ref=man["pricing_sha256"],
            )
            ep_b_path.write_bytes(ep_a_path.read_bytes())  # verbatim substitution!
            vc = verify_campaign(cdir, instances_root=inst_root, write_reports=False)
            self.assertEqual(vc["counts"]["verified"], 1)
            self.assertEqual(vc["counts"]["excluded"], 1)

    def test_round4_m3_m4_l1_l2_l3_savepoint_speculative_nan_policy_and_metrics(self) -> None:
        """Round-4 M3 (sqlite3.Error savepoint), M4 (speculative rules), L1 (NaN SpendLedger), L2 (cooked conflict while cooking), L3 (per_100)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # L1: SpendLedger rejects NaN/negative without mutating state
            led = SpendLedger(root / "spend.jsonl", cap_usd=10.0)
            with self.assertRaises(ValueError):
                led.reserve(float("nan"), "r_nan")
            with self.assertRaises(ValueError):
                led.reserve(-1.0, "r_neg")
            self.assertEqual(led.committed_usd, 0.0)

            # M3: corrupt episode causing sqlite3.IntegrityError rolls back savepoint & does not crash build_index
            inst_root = root / "instances"
            inst_s, val_s = generate_kitchen(1, 0.0, 0.0, seed=57001, allow_speculative_preparation=True)
            self.assertTrue(inst_s.allow_speculative_preparation)
            self.assertTrue(val_s["requested"]["allow_speculative_preparation"])
            save_instance(inst_root, inst_s, val_s)

            # M4: speculative LLM episode uses RULES_TEXT_SPECULATIVE and passes verify_episode
            cdir = root / "camp_spec"
            spec = ModelSpec("m:sp", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none")
            ad_sp = OpenRouterToolAdapter(spec, transport=lambda _p, _t: (200, {
                "model": "openai/gpt-test",
                "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [{"id": "w1", "type": "function", "function": {"name": "wait", "arguments": '{"seconds":120}'}}]}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10, "cost": 0.001},
            }), retry_backoff_s=0.0)
            man_sp = create_campaign(cdir, campaign_id="camp_spec", instances=[inst_s], adapters=[ad_sp], campaign_cap_usd=1.0, instances_root=inst_root)
            resume_campaign(cdir, instances_root=inst_root, adapters=[ad_sp], verbose=False)
            ep_spec = cdir / "episodes" / f"{man_sp['planned_episodes'][0]['episode_id']}.jsonl"
            vs = verify_episode(ep_spec, instances_root=inst_root, manifest=man_sp)
            self.assertTrue(vs["verified"] and vs["scorable"], vs["errors"])

            # Add corrupt episode with campaign_id=None (triggers sqlite3.IntegrityError NOT NULL)
            corrupt_p = cdir / "episodes" / "corrupt_null.jsonl"
            lines = ep_spec.read_text(encoding="utf-8").splitlines()
            m0 = json.loads(lines[0])
            m0["episode_id"] = "corrupt_null"
            m0["campaign_id"] = None
            corrupt_p.write_text(json.dumps(m0) + "\n" + lines[1] + "\n", encoding="utf-8")
            db = build_index([cdir], inst_root, root / "idx.sqlite")
            summ = summarize_from_db(db)
            self.assertEqual(len(summ["cells"]), 1)
            self.assertTrue(summ["cells"][0]["allow_speculative_preparation"])
            # L3: empty_turns_per_100 and truncated_turns_per_100 present
            self.assertIn("empty_turns_per_100", summ["cells"][0])
            self.assertIn("truncated_turns_per_100", summ["cells"][0])

        # L2: SmartOnlinePolicy discards conflicting COOKED items immediately even while another order is COOKING
        menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"),)),
            "R2": Recipe("R2", (RecipeItem("egg", False, "pan"),)),
            "R3": Recipe("R3", (RecipeItem("chicken", False, "oven"),)),
        }
        inst_l2 = _make_handcrafted_instance(
            orders=(Order("O1", "R1", 0, 50), Order("O2", "R2", 0, 50), Order("O3", "R3", 0, 150)),
            menu=menu,
            capacities={"pan": 2, "pot": 1, "oven": 1, "grill": 1},
            rules_override={"chicken": IngredientRule("chicken", "oven", "RAW", 90, 18, False)},
        )
        env_l2 = KitchenEnv(inst_l2, early_stop=False)
        env_l2.step_batch([
            ToolCall("collect", {"ingredient": "beef"}), ToolCall("cook", {"ingredient": "beef"}),
            ToolCall("collect", {"ingredient": "egg"}), ToolCall("cook", {"ingredient": "egg"}),
        ])
        env_l2.step_batch([
            ToolCall("collect", {"ingredient": "chicken"}), ToolCall("cook", {"ingredient": "chicken"}),
        ])
        env_l2.step_batch([ToolCall("wait", {"seconds": 12})])
        env_l2.step_batch([
            ToolCall("collect_cooked", {"ingredient": "beef"}),
            ToolCall("collect_cooked", {"ingredient": "egg"}),
        ])
        # chicken is still COOKING on oven, free_hands == 2, hands hold conflicting cooked beef + egg -> must discard immediately!
        chosen = SmartOnlinePolicy().choose(env_l2.static_context(), env_l2.dynamic_state())
        self.assertEqual(chosen[0].name, "discard")

    def test_round5_h1_m1_m2_l1_l2_l3_l4_history_sanitization_transport_physics_and_polish(self) -> None:
        """Round-5 H1 (malformed/empty history sanitization), M1 (transport error_kind), M2 (physics tamper), L1-L4."""
        from kitchenrush.v4.adapters import _classify_error, _parse_assistant_message

        # H1 #1: malformed tool_call (missing id, missing name, invalid/non-object JSON args) sanitized in history
        calls, asst_msg, errs = _parse_assistant_message({
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"type": "function", "function": {"name": "collect", "arguments": "{bad_json"}},
                {"id": "", "function": {"name": "", "arguments": "42"}},
                {"id": "tc_num", "type": "function", "function": {"name": "wait", "arguments": "42"}},
            ],
        })
        self.assertEqual(len(calls), 3)
        self.assertTrue(errs)
        self.assertEqual(asst_msg["tool_calls"][0]["id"], "malformed_tc_0")
        self.assertEqual(calls[0].provider_call_id, "malformed_tc_0")
        self.assertEqual(json.loads(asst_msg["tool_calls"][0]["function"]["arguments"]), {"__raw__": "{bad_json"})
        self.assertEqual(asst_msg["tool_calls"][1]["id"], "malformed_tc_1")
        self.assertEqual(asst_msg["tool_calls"][1]["function"]["name"], "__invalid_tool__")
        self.assertEqual(json.loads(asst_msg["tool_calls"][1]["function"]["arguments"]), {})
        self.assertEqual(json.loads(asst_msg["tool_calls"][2]["function"]["arguments"]), {"__raw__": "42"})

        # H1 #2: empty assistant turn (no tool_calls, content=None) gets non-empty fallback "(no tool calls)"
        calls_e, asst_e, _ = _parse_assistant_message({"role": "assistant", "content": None})
        self.assertEqual(calls_e, [])
        self.assertEqual(asst_e["content"], "(no tool calls)")

        # H1 end-to-end multi-turn recovery (turn 1 malformed JSON + turn 2 empty turn + turn 3 full clear) passes verify_episode!
        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 25),), menu=menu)
        spec = ModelSpec("m:h1", "openai/gpt-test", "small", 1.0, 2.0, cache_policy="none")
        turn_n = {"n": 0}
        def _t_h1(payload: dict, _t: int) -> tuple[int, dict]:
            turn_n["n"] += 1
            if turn_n["n"] == 1:
                return 200, {
                    "model": "openai/gpt-test",
                    "choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": None, "tool_calls": [{"type": "function", "function": {"name": "collect", "arguments": '{"ingredient":'}}]}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 20, "cost": 0.001},
                }
            if turn_n["n"] == 2:
                # Verify turn-1 malformed tool call was sanitized to valid JSON object + tool reply emitted
                hist = payload["messages"]
                asst1 = next(m for m in hist if m["role"] == "assistant")
                self.assertIsInstance(json.loads(asst1["tool_calls"][0]["function"]["arguments"]), dict)
                self.assertTrue(any(m["role"] == "tool" and m["tool_call_id"] == "malformed_tc_0" for m in hist))
                return 200, {
                    "model": "openai/gpt-test",
                    "choices": [{"finish_reason": "length", "message": {"role": "assistant", "content": None}}],
                    "usage": {"prompt_tokens": 60, "completion_tokens": 20, "cost": 0.001},
                }
            # Turn 3: verify turn-2 empty assistant content was sanitized to "(no tool calls)"
            asst_msgs = [m for m in payload["messages"] if m["role"] == "assistant"]
            self.assertEqual(asst_msgs[-1]["content"], "(no tool calls)")
            return 200, {
                "model": "openai/gpt-test",
                "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "k1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                    {"id": "k2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                    {"id": "k3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                ]}}],
                "usage": {"prompt_tokens": 70, "completion_tokens": 30, "cost": 0.001},
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_h1 = root / "ep_h1.jsonl"
            res = run_episode(
                episode_id="ep_h1", campaign_id="c5", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_t_h1, retry_backoff_s=0.0),
                episode_path=ep_h1,
            )
            self.assertTrue(res["full_clear"])
            v_h1 = verify_episode(ep_h1)
            self.assertTrue(v_h1["verified"], v_h1["errors"])
            self.assertFalse(v_h1["scorable"])  # L1: instances_root=None is never scorable

            # M1: forging transport_error TimeoutError as uncertain_billing=False, cost_source='non_billed' must fail verify_episode!
            recs = [json.loads(ln) for ln in ep_h1.read_text(encoding="utf-8").splitlines()]
            ri_idx = next(i for i, r in enumerate(recs) if r["type"] == "request_intent")
            ri_fake = json.loads(json.dumps(recs[ri_idx]))
            ri_fake["request_id"] = "ep_h1:t1:a_to"
            mr_fake = {
                "type": "model_response", "turn": 1, "request_id": "ep_h1:t1:a_to",
                "response": None, "assistant_message_for_history": None, "batch": [],
                "http_status": None, "error": "Transport/stream error: timed out", "error_kind": "TimeoutError",
                "finish_reason": None, "turn_issue": "transport_error", "usage": {},
                "cost": {"reported_usd": 0.0, "cost_source": "non_billed", "list_usd": None},
                "timing": {}, "served_by": {}, "uncertain_billing": False, "winning_attempt": False,
            }
            forged_m1 = root / "forged_m1.jsonl"
            forged_m1.write_text("\n".join(json.dumps(r) for r in (recs[:ri_idx] + [ri_fake, mr_fake] + recs[ri_idx:])) + "\n", encoding="utf-8")
            v_m1 = verify_episode(forged_m1)
            self.assertFalse(v_m1["verified"])
            self.assertTrue(any("error_kind" in e for e in v_m1["errors"]), v_m1["errors"])

            # M2: deleting or tampering kitchen_ref.kitchen.physics on a speculative episode must NOT be silently healed!
            spec_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 20),), menu=menu, allow_spec=True)
            ep_m2 = root / "ep_m2.jsonl"
            run_episode(episode_id="ep_m2", campaign_id="c5", instance=spec_inst, adapter=PolicyAdapter(SmartOnlinePolicy()), episode_path=ep_m2)
            self.assertTrue(verify_episode(ep_m2)["verified"])
            m2_recs = [json.loads(ln) for ln in ep_m2.read_text(encoding="utf-8").splitlines()]
            m2_recs[1]["kitchen"]["physics"]["allow_speculative_preparation"] = False
            p_m2 = root / "tamper_m2.jsonl"
            p_m2.write_text("\n".join(json.dumps(r) for r in m2_recs) + "\n", encoding="utf-8")
            self.assertFalse(verify_episode(p_m2)["verified"])

            # L1: SpendLedger rejects NaN and negative cap_usd
            with self.assertRaises(ValueError):
                SpendLedger(root / "bad_cap1.jsonl", cap_usd=float("nan"))
            with self.assertRaises(ValueError):
                SpendLedger(root / "bad_cap2.jsonl", cap_usd=-5.0)

        # L2: Anthropic :thinking slug auto-downgrades tool_choice to "auto", while disabled reasoning keeps "required"
        ad_think = OpenRouterToolAdapter(ModelSpec("a:t", "anthropic/claude-3.7-sonnet:thinking", "frontier", 3.0, 15.0))
        self.assertEqual(ad_think.tool_choice, "auto")
        ad_off = OpenRouterToolAdapter(ModelSpec("a:o", "anthropic/claude-3.7-sonnet", "frontier", 3.0, 15.0, reasoning={"enabled": False}))
        self.assertEqual(ad_off.tool_choice, "required")

        # L3: stringified integer error.code "502" is caught as uncertain
        self.assertEqual(_classify_error(200, json.dumps({"error": {"code": "502", "message": "bad gw"}})), (False, False))

        # L4: zero-API policy with 0 clears prints "n/a" (not "no clear") in Markdown report
        md = format_markdown_report({
            "counts": {"planned": 1, "attempted": 1, "complete": 1, "verified": 1, "scorable": 1, "excluded": 0, "missing": 0},
            "cells": [{
                "model_setup": "policy:sequential", "adapter_type": "policy", "K": 2, "P": 0.7, "R": 0.5,
                "scorable": 1, "clears": 0, "clear_rate": 0.0, "clear_rate_ci95": [0.0, 0.79],
                "order_completion": 0.25, "out_tok_per_cleared_order": None, "usd_per_cleared_order": None,
                "combined_reliability_per_100": 0.0, "missing_cost_episodes": 1,
            }],
        })
        self.assertIn("| n/a | n/a |", md)

    def test_round6_opus_h1_h2_m1_m2_m3_l1_to_l7(self) -> None:
        """Round-6 Opus audit: H1 (discard non-str state), H2 (1e999 inf JSON), M1 (crash resilience), M2 (seed determinism), M3 (policy replay check), L1-L6."""
        from kitchenrush.v4.adapters import _parse_assistant_message
        from kitchenrush.v4.heuristics import ReferencePolicy
        from kitchenrush.v4.record import build_wire_http_body

        menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 40),), menu=menu)

        # H1: discard with non-string/unhashable state must return RC_BAD_ARGUMENTS, not raise TypeError
        env = KitchenEnv(inst, early_stop=True)
        out_h1a = env.step_batch([
            ToolCall("collect", {"ingredient": "bun"}),
            ToolCall("discard", {"item": "bun", "state": ["RAW"]}),
        ])
        self.assertEqual(out_h1a.actions[0].status, "done")
        self.assertEqual(out_h1a.actions[1].reason_code, RC_BAD_ARGUMENTS)
        out_h1b = env.step_batch([ToolCall("discard", {"item": "bun", "state": {"nested": 1}})])
        self.assertEqual(out_h1b.actions[0].reason_code, RC_BAD_ARGUMENTS)

        # H2: overflowing JSON number "1e999" must be rejected as a parse error (never float('inf'))
        calls_inf, _, errs_inf = _parse_assistant_message({
            "role": "assistant",
            "tool_calls": [
                {"id": "tc_inf", "type": "function", "function": {"name": "wait", "arguments": '{"seconds": 1e999}'}}
            ],
        })
        self.assertTrue(errs_inf)
        self.assertIn("__raw__", calls_inf[0].arguments)

        # H2 end-to-end in run_episode: "1e999" does not crash canonical_json or leak reservation
        spec = ModelSpec("m-r6", "anthropic/m-r6", "small", 1.0, 2.0)
        turn_n = {"n": 0}
        def _t_inf(http_body: dict, _t: int) -> tuple[int, dict]:
            # L3: verify actual http_body has usage.include=True and no cache_policy key
            self.assertNotIn("cache_policy", http_body)
            self.assertEqual(http_body.get("usage"), {"include": True})
            turn_n["n"] += 1
            if turn_n["n"] == 1:
                return 200, {
                    "choices": [{"finish_reason": "tool_calls", "message": {
                        "role": "assistant",
                        "tool_calls": [{"id": "tc_inf", "type": "function", "function": {"name": "wait", "arguments": '{"seconds": 1e999}'}}],
                    }}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "cost": 0.001},
                }
            return 200, {
                "choices": [{"finish_reason": "tool_calls", "message": {
                    "role": "assistant",
                    "tool_calls": [
                        {"id": "tc1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                        {"id": "tc2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                        {"id": "tc3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                    ],
                }}],
                "usage": {"prompt_tokens": 60, "completion_tokens": 20, "cost": 0.001},
            }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ep_inf = root / "ep_inf.jsonl"
            ledger = SpendLedger(root / "spend.jsonl", cap_usd=1.0)
            res_inf = run_episode(
                episode_id="ep_inf", campaign_id="c6", instance=inst,
                adapter=OpenRouterToolAdapter(spec, transport=_t_inf, retry_backoff_s=0.0),
                episode_path=ep_inf, ledger=ledger,
            )
            self.assertTrue(res_inf["full_clear"])
            v_inf = verify_episode(ep_inf)
            self.assertTrue(v_inf["verified"], v_inf["errors"])
            # L1: without instances_root, verified=True but scorable=False
            self.assertFalse(v_inf["scorable"])

            # L6: tampering request_id format or final.unresolved_reservations_usd fails verify_episode
            inf_recs = [json.loads(ln) for ln in ep_inf.read_text(encoding="utf-8").splitlines()]
            bad_ur = json.loads(json.dumps(inf_recs))
            bad_ur[-1]["unresolved_reservations_usd"] = 0.25
            p_bad_ur = root / "bad_ur.jsonl"
            p_bad_ur.write_text("\n".join(json.dumps(r) for r in bad_ur) + "\n", encoding="utf-8")
            v_ur = verify_episode(p_bad_ur)
            self.assertFalse(v_ur["verified"])
            self.assertTrue(any("unresolved_reservations_usd" in e for e in v_ur["errors"]), v_ur["errors"])

            bad_rid = json.loads(json.dumps(inf_recs))
            for r in bad_rid:
                if r.get("request_id") == "ep_inf:t1:a0":
                    r["request_id"] = "ep_inf:t1:a9"
            p_bad_rid = root / "bad_rid.jsonl"
            p_bad_rid.write_text("\n".join(json.dumps(r) for r in bad_rid) + "\n", encoding="utf-8")
            v_rid = verify_episode(p_bad_rid)
            self.assertFalse(v_rid["verified"])
            self.assertTrue(any("request_id" in e for e in v_rid["errors"]), v_rid["errors"])

            # L2: early_stop=False fails verify_episode even without manifest
            ep_no_es = root / "ep_no_es.jsonl"
            run_episode(
                episode_id="ep_no_es", campaign_id="c6", instance=inst,
                adapter=PolicyAdapter(SmartOnlinePolicy()), episode_path=ep_no_es, early_stop=False,
            )
            v_es = verify_episode(ep_no_es)
            self.assertFalse(v_es["verified"])
            self.assertTrue(any("harness_limits" in e for e in v_es["errors"]), v_es["errors"])

            # M3: tampering a policy_decision batch on policy:smart_online fails verify_episode
            ep_pol = root / "ep_pol.jsonl"
            run_episode(
                episode_id="ep_pol", campaign_id="c6", instance=inst,
                adapter=PolicyAdapter(SmartOnlinePolicy()), episode_path=ep_pol, early_stop=True,
            )
            self.assertTrue(verify_episode(ep_pol)["verified"])
            # Record an episode driven by SequentialPolicy but stamped as SmartOnlinePolicy
            class _FakeSmartPolicy(ReferencePolicy):
                name = "policy:smart_online"
                clairvoyant = False
                def choose(self, static_ctx: dict, dyn: dict) -> list[ToolCall]:
                    return [ToolCall("wait", {"seconds": 1})]
            ep_spoof_pol = root / "ep_spoof_pol.jsonl"
            run_episode(
                episode_id="ep_spoof_pol", campaign_id="c6", instance=inst,
                adapter=PolicyAdapter(_FakeSmartPolicy()), episode_path=ep_spoof_pol, early_stop=True,
            )
            v_sp = verify_episode(ep_spoof_pol)
            self.assertFalse(v_sp["verified"])
            self.assertTrue(any("deterministic policy" in e for e in v_sp["errors"]), v_sp["errors"])

            # M1: unexpected exception inside a policy writes final(terminal="runner_error") and resume_campaign continues
            class _BoomPolicy(ReferencePolicy):
                name = "policy:smart_online"
                clairvoyant = False
                def choose(self, static_ctx: dict, dyn: dict) -> list[ToolCall]:
                    raise RuntimeError("boom_inside_policy")
            ep_boom = root / "ep_boom.jsonl"
            res_boom = run_episode(
                episode_id="ep_boom", campaign_id="c6", instance=inst,
                adapter=PolicyAdapter(_BoomPolicy()), episode_path=ep_boom, early_stop=True,
            )
            self.assertEqual(res_boom["terminal"], "runner_error")
            self.assertIn("boom_inside_policy", res_boom["runner_error"] or "")
            boom_recs = [json.loads(ln) for ln in ep_boom.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(boom_recs[-1]["type"], "final")
            self.assertEqual(boom_recs[-1]["terminal"], "runner_error")

        # M2: seed determinism — generating the same (K, P, R, seed) twice gives identical instance & witness
        inst_a, val_a = generate_kitchen(2, 0.5, 0.5, seed=42, max_candidates=30, time_limit_s=5.0)
        inst_b, val_b = generate_kitchen(2, 0.5, 0.5, seed=42, max_candidates=30, time_limit_s=5.0)
        self.assertEqual(inst_a.full_sha256, inst_b.full_sha256)
        self.assertEqual(val_a["witness_actions"], val_b["witness_actions"])
        self.assertEqual(val_a["diagnostics"]["h_parallel"], val_b["diagnostics"]["h_parallel"])

        # L4 & L5: non-matching config_version and K=1 with R not in {0, 1} raise ValueError
        with self.assertRaises(ValueError):
            generate_kitchen(2, 0.5, 0.5, seed=42, config_version="kpr-v99")
        with self.assertRaises(ValueError):
            generate_kitchen(1, 0.5, 0.5, seed=42)

        # Sanity-check build_wire_http_body helper directly
        wb = build_wire_http_body(
            {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "u"}],
             "params": {"model": "m", "cache_policy": "anthropic_ephemeral_latest"},
             "tools": []},
            "anthropic_ephemeral_latest",
        )
        self.assertNotIn("cache_policy", wb)
        self.assertEqual(wb["usage"], {"include": True})
        self.assertIsInstance(wb["messages"][0]["content"], list)

    def test_round7_codex_c1_to_c3_h1_to_h5_m1_to_m6_l1_to_l3(self) -> None:
        """Round-7 Codex audit: C1-C3, H1-H5, M1-M6, L1-L3 regressions."""
        import subprocess
        import sys
        from kitchenrush.v4.calibrate import compute_abundant_peaks
        from kitchenrush.v4.metrics import compute_cell_metrics
        from kitchenrush.v4.runner import _campaign_lock

        # C1: exact solver enforces Order.deadline_tick (85 -> INFEASIBLE, 86 -> OPTIMAL + replayable)
        c1_rules = {
            "beef": IngredientRule("beef", "pan", "RAW", 80, 15, False),
            "bun": IngredientRule("bun", None, None, 0, 0, False),
        }
        c1_menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("bun", False, None)))}
        c1_caps = {"pan": 1, "pot": 1, "oven": 1, "grill": 1}
        res_85 = solve_parallel_cpsat([Order("O1", "R1", 0, 85)], c1_menu, c1_rules, c1_caps, objective="makespan", time_limit_s=5.0)
        self.assertEqual(res_85.status, "INFEASIBLE")
        res_86 = solve_parallel_cpsat([Order("O1", "R1", 0, 86)], c1_menu, c1_rules, c1_caps, objective="makespan", time_limit_s=5.0)
        self.assertEqual(res_86.status, "OPTIMAL")
        self.assertEqual(res_86.objective, 86)
        c1_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 86),), menu=c1_menu, capacities=c1_caps)
        c1_inst_r = KitchenInstance(
            protocol=c1_inst.protocol, config_version=c1_inst.config_version,
            K=1, P=0.0, R=0.0, seed=1, horizon_tick=c1_inst.horizon_tick,
            capacities=c1_caps, ingredient_rules=c1_rules, menu=c1_menu,
            orders=(Order("O1", "R1", 0, 86),),
            allow_speculative_preparation=False,
        )
        self.assertTrue(replay_verify_witness(c1_inst_r, res_86.actions)["ok"])

        # M4: K=1 menu always has n_cook == 1 and C <= 3 across seeds (including seed=3)
        for s in range(1, 15):
            rng = random.Random(s)
            rls = generate_ingredient_rules(rng)
            mn = generate_recipe_menu(1, rls, rng)
            for rec in mn.values():
                d = recipe_diagnostics(rec)
                self.assertEqual(d["n_cook"], 1)
                self.assertEqual(d["n_chop"], 1)
            ords = tuple(Order(f"O{i+1}", rng.choice(sorted(mn)), 0, 1000) for i in range(4))
            peaks = compute_abundant_peaks(ords, mn, rls)
            C = sum(max(0, v - 1) for v in peaks.values())
            self.assertLessEqual(C, 3)

        # M5: SmartOnline picks earliest-burning ready item first (broth burning at 100 before beef burning at 103)
        m5_rules = {
            "beef": IngredientRule("beef", "pan", "RAW", 40, 10, False),
            "broth": IngredientRule("broth", "pot", "RAW", 40, 10, False),
            "bun": IngredientRule("bun", None, None, 0, 0, False),
        }
        m5_menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"), RecipeItem("broth", False, "pot"), RecipeItem("bun", False, None)))}
        m5_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 200),), menu=m5_menu, capacities={"pan": 1, "pot": 1, "oven": 1, "grill": 1})
        m5_static = KitchenEnv(m5_inst).static_context()
        # Fake dyn state at tick 99: beef ready burn_tick=103, broth ready burn_tick=100
        m5_dyn = {
            "tick": 99,
            "chef": {"cell": [0, 0], "station": "pantry"},
            "hands": [],
            "free_hands": 4,
            "slots": [
                {"slot_id": "pan_1", "appliance": "pan", "status": "READY", "ingredient": "beef", "ready_tick": 93, "burn_tick": 103},
                {"slot_id": "pot_1", "appliance": "pot", "status": "READY", "ingredient": "broth", "ready_tick": 90, "burn_tick": 100},
            ],
            "orders": [{"order_id": "O1", "recipe_id": "R1", "status": "ACTIVE", "arrival_tick": 0, "deadline_tick": 200, "time_left_s": 101}],
        }
        m5_calls = SmartOnlinePolicy().choose(m5_static, m5_dyn)
        self.assertEqual(m5_calls[0].name, "collect_cooked")
        self.assertEqual(m5_calls[0].arguments["ingredient"], "broth")

        # L2: dynamic_state() includes chef cell and station
        env_l2 = KitchenEnv(m5_inst, early_stop=True)
        obs_l2 = env_l2.dynamic_state()
        self.assertIn("chef", obs_l2)
        self.assertEqual(obs_l2["chef"]["cell"], list(env_l2.chef_cell))
        self.assertEqual(obs_l2["chef"]["station"], env_l2.chef_station)

        # M6: OpenRouterToolAdapter rejects max_pre_send_retries > MAX_PRE_SEND_RETRIES or < 0
        spec = ModelSpec("m-r7", "openai/m-r7", "small", 1.0, 2.0)
        with self.assertRaises(ValueError):
            OpenRouterToolAdapter(spec, max_pre_send_retries=5)
        with self.assertRaises(ValueError):
            OpenRouterToolAdapter(spec, max_pre_send_retries=-1)

        # L1: zero-action cell returns None for action-normalized rates and renders '—'
        m_zero = compute_cell_metrics([{
            "verified": True, "scorable": True, "terminal": "stalled", "adapter_type": "llm",
            "served_orders": 0, "n_orders": 4, "invalids": 0, "burns": 0, "tool_calls": 0,
            "empty_turns": 12, "truncated_turns": 0, "usage_complete": True, "cost_complete": True,
            "output_tokens": 0, "reported_usd": 0.0, "reason_counts": {},
        }])
        self.assertIsNone(m_zero["empty_turns_per_100"])
        self.assertIsNone(m_zero["combined_reliability_per_100"])
        md_zero = format_markdown_report({
            "counts": {"planned": 1, "attempted": 1, "complete": 1, "verified": 1, "scorable": 1, "excluded": 0, "missing": 0},
            "cells": [{"model_setup": "m-zero", "K": 1, "P": 0.0, "R": 0.0, "allow_speculative_preparation": False, **m_zero}],
        })
        self.assertIn("| — | 12/0 | 0 |", md_zero)

        # Generate one real certified K=1 instance for C2, C3, H1-H5, M1, M2, L3 checks
        cert_inst, cert_val = generate_kitchen(1, 0.0, 0.0, seed=42001, max_candidates=30, time_limit_s=5.0)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            save_instance(inst_root, cert_inst, cert_val)

            # H3: missing choices[0].message becomes malformed_message + runner_error (NOT scored stall!)
            ep_h3 = root / "ep_h3.jsonl"
            res_h3 = run_episode(
                episode_id="ep_h3", campaign_id="c7", instance=cert_inst,
                adapter=OpenRouterToolAdapter(spec, transport=lambda _p, _t: (200, {"choices": [{"index": 0}]}), retry_backoff_s=0.0),
                episode_path=ep_h3,
            )
            self.assertEqual(res_h3["terminal"], "runner_error")
            v_h3 = verify_episode(ep_h3, instances_root=inst_root)
            self.assertTrue(v_h3["verified"], v_h3["errors"])
            self.assertFalse(v_h3["scorable"])

            # C3 + H1 + H4 + H2: primary: false is non-scorable; verify_witness=False is non-scorable;
            # H4 resume reconciles missing verification JSON; H2 concurrent lock raises BlockingIOError
            cdir = root / "camp_c7"
            pol_ad = PolicyAdapter(SmartOnlinePolicy())
            man = create_campaign(cdir, campaign_id="c7", instances=[cert_inst], adapters=[pol_ad], campaign_cap_usd=0.0, instances_root=inst_root)
            self.assertIn("validation_sha256", man["planned_episodes"][0])
            resume_campaign(cdir, instances_root=inst_root, adapters=[pol_ad], verbose=False)
            ep_id = man["planned_episodes"][0]["episode_id"]
            ep_p = cdir / "episodes" / f"{ep_id}.jsonl"
            ver_p = cdir / "verification" / f"{ep_id}.json"

            # C3: primary=False must make precommitted_primary=False and scorable=False
            man_nonprim = json.loads(json.dumps(man))
            man_nonprim["planned_episodes"][0]["primary"] = False
            v_np = verify_episode(ep_p, instances_root=inst_root, manifest=man_nonprim)
            self.assertTrue(v_np["verified"], v_np["errors"])
            self.assertFalse(v_np["precommitted_primary"])
            self.assertFalse(v_np["scorable"])

            # C3: manifest=None must also be non-scorable
            v_noman = verify_episode(ep_p, instances_root=inst_root, manifest=None)
            self.assertTrue(v_noman["verified"], v_noman["errors"])
            self.assertFalse(v_noman["precommitted_primary"])
            self.assertFalse(v_noman["scorable"])

            # H1: verify_witness=False cannot be scorable
            v_nowit = verify_episode(ep_p, instances_root=inst_root, manifest=man, verify_witness=False)
            self.assertTrue(v_nowit["verified"], v_nowit["errors"])
            self.assertFalse(v_nowit["scorable"])

            # H4: delete verification report & resume -> reconciles report without re-running episode
            ver_p.unlink()
            res_rec = resume_campaign(cdir, instances_root=inst_root, adapters=[pol_ad], verbose=False)
            self.assertEqual(res_rec["executed"], 0)
            self.assertEqual(res_rec["reconciled"], 1)
            self.assertTrue(ver_p.exists())

            # H2: holding campaign lock blocks a second resume_campaign immediately
            with _campaign_lock(cdir):
                with self.assertRaises(BlockingIOError):
                    resume_campaign(cdir, instances_root=inst_root, adapters=[pol_ad], verbose=False)

            # M2: replay.py rejects tampered decision / contradictory final
            recs_ok = [json.loads(ln) for ln in ep_p.read_text(encoding="utf-8").splitlines()]
            recs_bad = json.loads(json.dumps(recs_ok))
            for r in recs_bad:
                if r.get("type") == "policy_decision":
                    r["batch"] = [{"name": "wait", "arguments": {"seconds": 1}, "provider_call_id": None}]
                    break
            bad_rep_p = root / "bad_replay.jsonl"
            bad_rep_p.write_text("\n".join(json.dumps(r) for r in recs_bad) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_v4_replay_from_jsonl(bad_rep_p)

            # M1: zeroing sub-microdollar provider charge ($0.0000005 -> 0.0) fails verify_episode!
            tiny_menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
            tiny_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 40),), menu=tiny_menu)
            ep_m1 = root / "ep_m1_cost.jsonl"
            run_episode(
                episode_id="ep_m1_cost", campaign_id="c7", instance=tiny_inst,
                adapter=OpenRouterToolAdapter(
                    spec,
                    transport=lambda _p, _t: (200, {
                        "choices": [{"finish_reason": "tool_calls", "message": {
                            "role": "assistant", "content": None,
                            "tool_calls": [
                                {"id": "t1", "type": "function", "function": {"name": "collect", "arguments": '{"ingredient":"bun"}'}},
                                {"id": "t2", "type": "function", "function": {"name": "plate", "arguments": '{"recipe_id":"R1"}'}},
                                {"id": "t3", "type": "function", "function": {"name": "serve", "arguments": '{"order_id":"O1"}'}},
                            ],
                        }}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0000005},
                    }),
                    retry_backoff_s=0.0,
                ),
                episode_path=ep_m1,
            )
            self.assertTrue(verify_episode(ep_m1)["verified"])
            m1_recs = [json.loads(ln) for ln in ep_m1.read_text(encoding="utf-8").splitlines()]
            for r in m1_recs:
                if r.get("type") == "model_response":
                    r["cost"]["reported_usd"] = 0.0
            m1_recs[-1]["cost_total"]["reported_usd"] = 0.0
            p_m1_zero = root / "ep_m1_zeroed.jsonl"
            p_m1_zero.write_text("\n".join(json.dumps(r) for r in m1_recs) + "\n", encoding="utf-8")
            v_m1z = verify_episode(p_m1_zero)
            self.assertFalse(v_m1z["verified"])
            self.assertTrue(any("cost" in e or "reported_usd" in e for e in v_m1z["errors"]), v_m1z["errors"])

            # H5: missing kitchen.json in stored instance returns verified=False instead of raising FileNotFoundError;
            # corrupt sidecar does not abort build_index
            bad_inst_root = root / "bad_instances"
            bad_dir = bad_inst_root / cert_inst.instance_id
            bad_dir.mkdir(parents=True)
            (bad_dir / "validation.json").write_text("{corrupt", encoding="utf-8")
            v_h5 = verify_episode(ep_p, instances_root=bad_inst_root, manifest=man)
            self.assertFalse(v_h5["verified"])
            self.assertTrue(any("Failed to load stored instance" in e for e in v_h5["errors"]), v_h5["errors"])
            build_index([cdir], bad_inst_root, root / "idx_h5.sqlite")

            # C2: two campaigns sharing setup key "shared_m" with different model_meta stay separate in SQL & metrics!
            cdir_a = root / "camp_a"
            cdir_b = root / "camp_b"
            spec_a = ModelSpec("shared_m", "openai/model-a", "small", 1.0, 2.0)
            spec_b = ModelSpec("shared_m", "anthropic/model-b", "frontier", 3.0, 15.0)
            w_batches = [[ToolCall(c["name"], dict(c["arguments"])) for c in b] for b in cert_val["witness_batches"]]
            idx_a = {"i": 0}
            def _tr_a(_p: dict, _t: int) -> tuple[int, dict]:
                b = w_batches[idx_a["i"]] if idx_a["i"] < len(w_batches) else [ToolCall("wait", {"seconds": 1})]
                idx_a["i"] += 1
                return 200, {
                    "choices": [{"finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": f"a_{idx_a['i']}_{j}", "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                            for j, c in enumerate(b)
                        ],
                    }}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "cost": 0.001},
                }
            def _tr_b(_p: dict, _t: int) -> tuple[int, dict]:
                return 200, {
                    "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "noop"}}],
                    "usage": {"prompt_tokens": 50, "completion_tokens": 10, "cost": 0.001},
                }
            ad_a = OpenRouterToolAdapter(spec_a, transport=_tr_a, retry_backoff_s=0.0)
            ad_b = OpenRouterToolAdapter(spec_b, transport=_tr_b, retry_backoff_s=0.0)
            create_campaign(cdir_a, campaign_id="ca", instances=[cert_inst], adapters=[ad_a], campaign_cap_usd=1.0, instances_root=inst_root)
            create_campaign(cdir_b, campaign_id="cb", instances=[cert_inst], adapters=[ad_b], campaign_cap_usd=1.0, instances_root=inst_root)
            resume_campaign(cdir_a, instances_root=inst_root, adapters=[ad_a], verbose=False)
            resume_campaign(cdir_b, instances_root=inst_root, adapters=[ad_b], verbose=False)
            db_c2 = build_index([cdir_a, cdir_b], inst_root, root / "idx_c2.sqlite")
            sql_rows = query_cell_summary(db_c2)
            self.assertEqual(len(sql_rows), 2)
            self.assertEqual(sorted(r["clears"] for r in sql_rows), [0, 1])
            sum_c2 = summarize_from_db(db_c2)
            self.assertEqual(len(sum_c2["cells"]), 2)
            self.assertTrue(all("shared_m [" in c["model_setup"] for c in sum_c2["cells"]))

            # L3: run_v4.py verify exits non-zero when planned episode files are missing
            cdir_miss = root / "camp_miss"
            create_campaign(cdir_miss, campaign_id="cmiss", instances=[cert_inst], adapters=[pol_ad], campaign_cap_usd=0.0, instances_root=inst_root)
            repo_root = Path(__file__).resolve().parents[1]
            r_miss = subprocess.run(
                [sys.executable, str(repo_root / "scripts/run_v4.py"), "verify", "--instances-dir", str(inst_root), "--campaign-dir", str(cdir_miss)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_miss.returncode, 0)

    def test_round8_opus_codex_pr4_v32_fixes(self) -> None:
        """Round-8 regressions: Codex C1-C3/H1-H3/M1-M6/L2, Opus M4/L4/L6, PR #4 v3.2 H1-H4/M1-M4."""
        import subprocess
        import sys
        from kitchenrush.v4.adapters import _parse_assistant_message
        from kitchenrush.v4.generator import load_instance
        from kitchenrush.v4.heuristics import EDDPolicy
        from kitchenrush.v4.verify import validate_certified_instance

        # Codex C3: integer P=0, R=0 normalizes to float and round-trips through save_instance/load_instance
        inst_int, val_int = generate_kitchen(1, 0, 0, seed=43001, max_candidates=30, time_limit_s=5.0)
        self.assertIsInstance(inst_int.P, float)
        self.assertIsInstance(inst_int.R, float)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            save_instance(inst_root, inst_int, val_int)
            reloaded, _ = load_instance(inst_root / inst_int.instance_id)
            self.assertEqual(reloaded.full_sha256, inst_int.full_sha256)

            # Codex M1: stored witness_batches are singleton batches and clear cleanly via direct step_batch
            env_w = KitchenEnv(inst_int, early_stop=False)
            for b in val_int["witness_batches"]:
                self.assertEqual(len(b), 1)
                if env_w.terminated:
                    break
                out_w = env_w.step_batch([ToolCall(c["name"], dict(c["arguments"])) for c in b])
                self.assertTrue(all(a.status == "done" for a in out_w.actions))
            self.assertTrue(env_w.full_clear)

            # Codex C2 / Opus L4: validate_certified_instance rejects stub solver rows & tampered deadline
            bad_val = json.loads(json.dumps(val_int))
            bad_val["solver_runs"] = [{"purpose": "T_parallel", "status": "OPTIMAL"}]
            self.assertTrue(validate_certified_instance(inst_int, bad_val))

            # Codex H3 + M5: pricing.json tamper fails verify_campaign; truncated JSONL exits 1 without KeyError
            cdir = root / "camp_r8"
            pol = PolicyAdapter(SmartOnlinePolicy())
            man = create_campaign(cdir, campaign_id="r8", instances=[inst_int], adapters=[pol], campaign_cap_usd=0.0, instances_root=inst_root)
            resume_campaign(cdir, instances_root=inst_root, adapters=[pol], verbose=False)
            self.assertTrue(verify_campaign(cdir, instances_root=inst_root, write_reports=False)["pricing_verified"])
            orig_pricing = (cdir / "pricing.json").read_text(encoding="utf-8")
            (cdir / "pricing.json").write_text('{"tampered": true}\n', encoding="utf-8")
            vc_bad_p = verify_campaign(cdir, instances_root=inst_root, write_reports=False)
            self.assertFalse(vc_bad_p["pricing_verified"])
            self.assertEqual(vc_bad_p["counts"]["verified"], 0)
            (cdir / "pricing.json").write_text(orig_pricing, encoding="utf-8")

            # Codex M6: replay.py rejects tampered final.burns
            ep_id = man["planned_episodes"][0]["episode_id"]
            ep_p = cdir / "episodes" / f"{ep_id}.jsonl"
            recs = [json.loads(ln) for ln in ep_p.read_text(encoding="utf-8").splitlines()]
            recs[-1]["burns"] = 42
            bad_rep = root / "bad_burns_replay.jsonl"
            bad_rep.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                build_v4_replay_from_jsonl(bad_rep)

            # Codex M5: truncated JSONL in run_v4.py verify exits 1 without KeyError
            cdir_tr = root / "camp_trunc_cli"
            man_tr = create_campaign(cdir_tr, campaign_id="r8tr", instances=[inst_int], adapters=[pol], campaign_cap_usd=0.0, instances_root=inst_root)
            tr_ep = cdir_tr / "episodes" / f"{man_tr['planned_episodes'][0]['episode_id']}.jsonl"
            tr_ep.write_text("{truncated_json", encoding="utf-8")
            repo_root = Path(__file__).resolve().parents[1]
            r_tr = subprocess.run(
                [sys.executable, str(repo_root / "scripts/run_v4.py"), "verify", "--instances-dir", str(inst_root), "--campaign-dir", str(cdir_tr)],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_tr.returncode, 0)
            self.assertNotIn("KeyError", r_tr.stderr)

            # Codex M2: multi-campaign SQLite index accurately counts missing planned episodes
            db_m2 = build_index([cdir, cdir_tr], inst_root, root / "idx_m2.sqlite")
            summ_m2 = summarize_from_db(db_m2)
            self.assertEqual(summ_m2["counts"]["planned"], 2)

            # Codex H1: SpendLedger.reconcile_from_episodes releases pre-intent orphan reservation
            led = SpendLedger(root / "reconcile_spend.jsonl", cap_usd=1.0)
            ok, rid, _ = led.reserve(0.75, "ep_orphan:t1:a0")
            self.assertTrue(ok and rid)
            self.assertFalse(led.can_spend(0.50))
            empty_eps = root / "empty_eps"
            empty_eps.mkdir()
            n_rec = led.reconcile_from_episodes(empty_eps)
            self.assertEqual(n_rec, 1)
            self.assertTrue(led.can_spend(0.50))

            # Codex H2: tampered sidecar caught BEFORE spending inside resume_campaign
            bad_ir = root / "bad_inst_root"
            save_instance(bad_ir, inst_int, val_int)
            (bad_ir / inst_int.instance_id / "validation.json").write_text(json.dumps({**val_int, "certification": "FAKE"}), encoding="utf-8")
            cdir_h2 = root / "camp_h2"
            called = {"n": 0}
            spec_h2 = ModelSpec("m-h2", "openai/m-h2", "small", 1.0, 2.0)
            def _never_called(_p: dict, _t: int) -> tuple[int, dict]:
                called["n"] += 1
                raise AssertionError("transport must not be called on invalid instance")
            ad_h2 = OpenRouterToolAdapter(spec_h2, transport=_never_called, retry_backoff_s=0.0)
            create_campaign(cdir_h2, campaign_id="ch2", instances=[inst_int], adapters=[ad_h2], campaign_cap_usd=1.0, instances_root=inst_root)
            res_h2 = resume_campaign(cdir_h2, instances_root=bad_ir, adapters=[ad_h2], verbose=False)
            self.assertEqual(called["n"], 0)
            self.assertEqual(res_h2["input_errors"], 1)

            # PR #4 H3: pre-episode budget check skips unstarted episode without creating .jsonl
            cdir_cap = root / "camp_cap_skip"
            ad_cap = OpenRouterToolAdapter(ModelSpec("m-exp", "anthropic/m-exp", "frontier", 4.0, 20.0), transport=_never_called, retry_backoff_s=0.0)
            man_cap = create_campaign(cdir_cap, campaign_id="ccap", instances=[inst_int], adapters=[ad_cap], campaign_cap_usd=0.01, instances_root=inst_root)
            res_cap = resume_campaign(cdir_cap, instances_root=inst_root, adapters=[ad_cap], verbose=False)
            self.assertEqual(res_cap["skipped_cap"], 1)
            self.assertFalse((cdir_cap / "episodes" / f"{man_cap['planned_episodes'][0]['episode_id']}.jsonl").exists())

            # Opus M4: context_overflow HTTP 400 ends with scored terminal="context_overflow"
            cdir_ctx = root / "camp_ctx"
            def _ctx_400(_p: dict, _t: int) -> tuple[int, dict]:
                body = json.dumps({"error": {"code": 400, "message": "This model's maximum context length is 128000 tokens"}}).encode("utf-8")
                raise urllib.error.HTTPError("https://openrouter.ai", 400, "Bad Request", {}, io.BytesIO(body))
            ad_ctx = OpenRouterToolAdapter(ModelSpec("m-ctx", "openai/m-ctx", "small", 0.1, 0.5), transport=_ctx_400, retry_backoff_s=0.0)
            man_ctx = create_campaign(cdir_ctx, campaign_id="cctx", instances=[inst_int], adapters=[ad_ctx], campaign_cap_usd=1.0, instances_root=inst_root)
            resume_campaign(cdir_ctx, instances_root=inst_root, adapters=[ad_ctx], verbose=False)
            v_ctx = verify_episode(cdir_ctx / "episodes" / f"{man_ctx['planned_episodes'][0]['episode_id']}.jsonl", instances_root=inst_root, manifest=man_ctx)
            self.assertTrue(v_ctx["verified"], v_ctx["errors"])
            self.assertEqual(v_ctx["terminal"], "context_overflow")
            self.assertTrue(v_ctx["scorable"])

        # Codex C1: fungible recipe-grouped plate bijection allows inverted-deadline clear
        c1_menu = {"R1": Recipe("R1", (RecipeItem("bun", False, None),))}
        c1_rules = {"bun": IngredientRule("bun", None, None, 0, 0, False)}
        c1_caps = {"pan": 1, "pot": 1, "oven": 1, "grill": 1}
        inv_orders = [Order("O1", "R1", 0, 100), Order("O2", "R1", 90, 91)]
        res_c1 = solve_parallel_cpsat(inv_orders, c1_menu, c1_rules, c1_caps, objective="makespan", time_limit_s=5.0)
        self.assertEqual(res_c1.status, "OPTIMAL")

        # Codex L2: early-stop triggers at t=0 when all orders are impossible from tick 0
        imp_menu = {"R1": Recipe("R1", (RecipeItem("beef", False, "pan"),))}
        imp_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 10),), menu=imp_menu)
        env_t0 = KitchenEnv(imp_inst, early_stop=True)
        self.assertTrue(env_t0.terminated)
        self.assertEqual(env_t0.terminal_reason, "early_stop_impossible")

        # Codex M4: EDDPolicy chooses earliest deadline over ready later-deadline order; SmartOnline does the reverse
        m4_menu = {
            "R1": Recipe("R1", (RecipeItem("beef", False, "pan"),)),
            "R2": Recipe("R2", (RecipeItem("broth", False, "pot"),)),
        }
        m4_inst = _make_handcrafted_instance(orders=(Order("O1", "R1", 0, 100), Order("O2", "R2", 0, 150)), menu=m4_menu)
        m4_static = KitchenEnv(m4_inst).static_context()
        m4_dyn = {
            "tick": 50, "chef": {"cell": [3, 3], "station": None}, "hands": [], "free_hands": 4,
            "slots": [
                {"slot_id": "pan_1", "appliance": "pan", "status": "COOKING", "ingredient": "beef", "ready_tick": 55, "burn_tick": 73},
                {"slot_id": "pot_1", "appliance": "pot", "status": "READY", "ingredient": "broth", "ready_tick": 48, "burn_tick": 66},
            ],
            "orders": [
                {"order_id": "O1", "recipe_id": "R1", "status": "ACTIVE", "arrival_tick": 0, "deadline_tick": 100, "time_left_s": 50},
                {"order_id": "O2", "recipe_id": "R2", "status": "ACTIVE", "arrival_tick": 0, "deadline_tick": 150, "time_left_s": 100},
            ],
        }
        edd_c = EDDPolicy().choose(m4_static, m4_dyn)
        smart_c = SmartOnlinePolicy().choose(m4_static, m4_dyn)
        self.assertEqual(smart_c[0].name, "collect_cooked")
        self.assertEqual(smart_c[0].arguments["ingredient"], "broth")
        self.assertEqual(edd_c[0].name, "wait")

        # PR #4 H1: strip reasoning_details/thinking on finish_reason=='length' and filter sliced tool_calls[:8] IDs
        _, am_len, _ = _parse_assistant_message(
            {"role": "assistant", "content": None, "reasoning_details": [{"id": "r1", "text": "loop"}], "thinking": "loop"},
            finish_reason="length",
        )
        self.assertNotIn("reasoning_details", am_len)
        self.assertNotIn("thinking", am_len)

        ten_tcs = [{"id": f"tc_{i}", "type": "function", "function": {"name": "wait", "arguments": '{"seconds":1}'}} for i in range(10)]
        _, am_sl, _ = _parse_assistant_message(
            {
                "role": "assistant", "content": None, "tool_calls": ten_tcs,
                "reasoning_details": [{"id": "tc_0", "text": "keep"}, {"id": "tc_9", "text": "drop"}],
            },
            finish_reason="tool_calls",
        )
        self.assertEqual([r["id"] for r in am_sl["reasoning_details"]], ["tc_0"])

        # PR #4 M3: reject temperature with enabled reasoning; route_order emits allow_fallbacks=False & require_parameters=True
        with self.assertRaises(ValueError):
            OpenRouterToolAdapter(ModelSpec("bad-t", "openai/x", "small", 1.0, 2.0, reasoning={"effort": "low"}, temperature=0.5))
        ad_rt = OpenRouterToolAdapter(ModelSpec("rt", "openai/x", "small", 1.0, 2.0, route_order=("OpenAI",)))
        self.assertEqual(ad_rt.build_params()["provider"], {"order": ["OpenAI"], "allow_fallbacks": False, "require_parameters": True})

        # PR #4 H2 + M4: official-15 roster & unbounded nkpr_for_level(L) monotonicity (L1..L20)
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import run_v4 as rv4
        from kitchenrush.v4.schema import nkpr_for_level
        self.assertEqual(len(rv4.resolve_model_keys("official-15")), 15)
        ns = [nkpr_for_level(i)["N"] for i in range(1, 21)]
        ks = [nkpr_for_level(i)["K"] for i in range(1, 21)]
        ps = [nkpr_for_level(i)["P"] for i in range(1, 21)]
        rs = [nkpr_for_level(i)["R"] for i in range(1, 21)]
        self.assertEqual(ns, sorted(ns))
        self.assertEqual(len(set(ns)), 20)
        self.assertEqual(ks, sorted(ks))
        self.assertEqual(ps, sorted(ps))
        self.assertEqual(rs, sorted(rs))

    def test_v4_difficulty_ladder_monotonicity(self) -> None:
        """CI gate: verify pure (N, K, P, R) monotonicity, BoundedWIP concurrency ladder (L1..L5), 1D P-sweep, and L10/L20."""
        import statistics
        from kitchenrush.v4.generator import generate_level_kitchen, generate_nkpr_kitchen
        from kitchenrush.v4.heuristics import BoundedWIPOraclePolicy, make_online_policy, measure_min_wip_required
        from kitchenrush.v4.schema import (
            NKPR_COOK_MAX_TICKS,
            NKPR_COOK_MIN_TICKS,
            burn_window_for_p,
            deadline_pad_for_p,
            max_actions_for_n,
            nkpr_for_level,
        )
        from kitchenrush.v4.verify import validate_certified_instance

        # Verify LEVEL_PRESETS and nkpr_for_level have zero hidden knobs beyond (N, K, P, R, label)
        for lv, spec in LEVEL_PRESETS.items():
            self.assertEqual(set(spec.keys()), {"N", "K", "P", "R", "label"}, f"{lv} has unexpected extra knobs: {spec.keys()}")

        # Verify bit-for-bit determinism of wave CP-SAT generation
        inst_d1, _ = generate_level_kitchen("L4", 95400)
        inst_d2, _ = generate_level_kitchen("L4", 95400)
        self.assertEqual(inst_d1.full_sha256, inst_d2.full_sha256)

        stats = []
        for lv_idx in range(1, 7):
            lv = f"L{lv_idx}"
            spec = nkpr_for_level(lv_idx)
            P = float(spec["P"])
            cps_list, acts_list, tol_list, slots_list = [], [], [], []
            pk_act_list, pk_wip_list, avg_win_list, max_win_list = [], [], [], []
            seq_list, go_list, sm_list, tr_list, mpc_list = [], [], [], [], []
            orw1_list = []
            for i in range(6):
                inst, val = generate_level_kitchen(lv, 95000 + i)
                self.assertEqual(val["certification"], "NKPR_CERTIFIED")
                self.assertEqual(validate_certified_instance(inst, val), [], f"{lv} seed {i} failed validation")
                self.assertEqual(inst.physics["cook_min_ticks"], NKPR_COOK_MIN_TICKS)
                self.assertEqual(inst.physics["cook_max_ticks"], NKPR_COOK_MAX_TICKS)
                self.assertEqual(inst.physics["burn_window_ticks"], burn_window_for_p(inst.P))
                d = val["diagnostics"]
                slots_list.append(sum(inst.capacities.values()))
                cps_list.append(float(d["cooked_per_slot"]))
                acts_list.append(len(val["witness_actions"]))
                tol_list.append(float(d["error_tolerance_s"]))
                pk_act_list.append(int(d["peak_active_orders"]))
                pk_wip_list.append(int(d["peak_inflight_orders"]))
                avg_win_list.append(float(d["avg_order_window_s"]))
                max_win_list.append(max(o.deadline_tick - o.arrival_tick for o in inst.orders))

                ma = max_actions_for_n(len(inst.orders))
                for pname, bucket in (("sequential", seq_list), ("greedy_overlap", go_list), ("smart_online", sm_list), ("smart_triage", tr_list), ("online_mpc", mpc_list)):
                    env_p = KitchenEnv(inst, max_actions=ma, max_turns=ma)
                    pol_p = make_online_policy(pname)
                    pol_p.reset()
                    sctx = env_p.static_context()
                    while not env_p.terminated:
                        env_p.step_batch(pol_p.choose(sctx, env_p.dynamic_state()))
                    bucket.append(env_p.served_count / len(inst.orders))

                # Measure pure required concurrency via exact BoundedWIPOraclePolicy(max_wip=1) across all 6 paired seeds
                env_o = KitchenEnv(inst, max_actions=ma, max_turns=ma)
                pol_o = BoundedWIPOraclePolicy(inst, max_wip=1, time_limit_s=2.0)
                pol_o.reset()
                sctx = env_o.static_context()
                while not env_o.terminated:
                    env_o.step_batch(pol_o.choose(sctx, env_o.dynamic_state()))
                self.assertEqual(env_o.invalid_count, 0, f"{pol_o.name} had invalids on {lv}")
                self.assertEqual(env_o.burn_count, 0, f"{pol_o.name} had burns on {lv}")
                orw1_list.append(env_o.served_count / len(inst.orders))

            stats.append({
                "level": lv,
                "N": int(spec["N"]),
                "K": int(spec["K"]),
                "P": P,
                "R": float(spec["R"]),
                "burn_window": burn_window_for_p(P),
                "pad": deadline_pad_for_p(P),
                "slots": statistics.mean(slots_list),
                "cps": statistics.mean(cps_list),
                "acts": statistics.mean(acts_list),
                "tol": statistics.mean(tol_list),
                "pk_act": statistics.mean(pk_act_list),
                "pk_wip": statistics.mean(pk_wip_list),
                "avg_win": statistics.mean(avg_win_list),
                "max_win": statistics.mean(max_win_list),
                "seq": statistics.mean(seq_list),
                "go": statistics.mean(go_list),
                "sm": statistics.mean(sm_list),
                "tr": statistics.mean(tr_list),
                "mpc": statistics.mean(mpc_list),
                "orw1": statistics.mean(orw1_list),
            })

        for a, b in zip(stats, stats[1:]):
            self.assertLess(a["N"], b["N"], f"N not increasing: {a} vs {b}")
            self.assertLessEqual(a["K"], b["K"], f"K decreased: {a} vs {b}")
            self.assertLess(a["P"], b["P"], f"P not increasing: {a} vs {b}")
            self.assertLess(a["R"], b["R"], f"R not increasing: {a} vs {b}")
            self.assertGreater(a["burn_window"], b["burn_window"], f"burn_window(P) not tightening: {a} vs {b}")
            self.assertGreaterEqual(a["pad"], b["pad"], f"deadline_pad(P) loosened: {a} vs {b}")
            self.assertLess(a["cps"], b["cps"], f"cooked/slot did not increase: {a} vs {b}")
            self.assertLess(a["acts"], b["acts"], f"witness_actions did not increase: {a} vs {b}")
            self.assertGreaterEqual(a["tol"], b["tol"], f"error_tolerance loosened: {a} vs {b}")
            self.assertLessEqual(b["tr"], b["sm"] + 0.15, f"SmartTriage beat SmartOnline (triage exploit!): {b}")
            self.assertLessEqual(b["avg_win"], 120.0, f"avg_order_window_s bloated: {b}")
        # Slot reduction across K=4 (L4 > L5 >= L6) and max_win <= 145.0 on L2..L6
        self.assertGreater(stats[3]["slots"], stats[4]["slots"])
        self.assertLessEqual(stats[5]["slots"], stats[4]["slots"] + 0.5)
        self.assertGreater(stats[3]["slots"], stats[5]["slots"])
        for b in stats[1:]:
            self.assertLessEqual(b["max_win"], 145.0, f"max_win outlier freebie: {b}")
        for a, b in zip(stats[:2], stats[1:3]):
            self.assertLess(a["pk_wip"], b["pk_wip"], f"peak_inflight_orders did not increase L1..L3: {a} vs {b}")
        self.assertLessEqual(stats[2]["pk_wip"], stats[3]["pk_wip"], f"peak_inflight_orders dropped L3->L4: {stats[2]} vs {stats[3]}")
        self.assertGreaterEqual(stats[4]["pk_wip"], 3.5)
        # BoundedWIPOracle(max_wip=1) & Sequential ladder (L1 > L2 >= L3 >= L4 >= L5 >= L6)
        for a, b in zip(stats[:2], stats[1:3]):
            self.assertGreater(a["orw1"], b["orw1"], f"Oracle WIP<=1 not strictly decreasing L1..L3: {a} vs {b}")
        self.assertGreater(stats[0]["seq"], stats[1]["seq"], f"Sequential did not drop L1->L2: {stats[0]} vs {stats[1]}")
        self.assertGreaterEqual(stats[1]["seq"], stats[2]["seq"], f"Sequential increased L2->L3: {stats[1]} vs {stats[2]}")
        for a, b in zip(stats[2:5], stats[3:6]):
            self.assertLessEqual(b["orw1"], a["orw1"] + 0.05, f"Oracle WIP<=1 increased L3..L6: {a} vs {b}")
            self.assertLessEqual(b["seq"], a["seq"] + 0.03, f"Sequential increased L3..L6: {a} vs {b}")
        self.assertGreater(stats[2]["seq"], stats[5]["seq"], f"Sequential did not drop L3->L6: {stats[2]} vs {stats[5]}")
        self.assertGreaterEqual(stats[0]["orw1"] - stats[-1]["orw1"], 0.55)
        # Partial-info solvability certification: non-clairvoyant OnlineMPC must clear ~100% across L1..L6
        for row in stats:
            self.assertGreaterEqual(row["mpc"], 0.99, f"OnlineMPC dropped below 99% on {row['level']}: {row}")
        # SmartOnline & GreedyOverlap: L1 >= L2 > L3 > L4, staying floored through L6
        self.assertGreaterEqual(stats[0]["sm"], stats[1]["sm"], f"SmartOnline increased L1->L2: {stats[0]} vs {stats[1]}")
        self.assertGreaterEqual(stats[0]["go"], stats[1]["go"], f"GreedyOverlap increased L1->L2: {stats[0]} vs {stats[1]}")
        for a, b in zip(stats[1:3], stats[2:4]):
            self.assertGreater(a["sm"], b["sm"], f"SmartOnline completion not strictly decreasing L2..L4: {a} vs {b}")
            self.assertGreater(a["go"], b["go"], f"GreedyOverlap completion not strictly decreasing L2..L4: {a} vs {b}")
        for row in stats[3:]:
            self.assertLessEqual(row["sm"], 0.35, f"SmartOnline not floored on {row['level']}: {row}")
            self.assertLessEqual(row["go"], 0.35, f"GreedyOverlap not floored on {row['level']}: {row}")
        self.assertLess(stats[0]["pk_act"], stats[3]["pk_act"])
        self.assertLess(stats[0]["pk_act"], stats[4]["pk_act"])
        self.assertLess(stats[0]["pk_act"], stats[5]["pk_act"])
        self.assertGreater(stats[0]["pad"], stats[-1]["pad"])
        self.assertGreater(stats[0]["go"] - stats[-1]["go"], 0.65)
        self.assertGreater(stats[0]["seq"] - stats[-1]["seq"], 0.70)

        # Verify unbounded high-tier generation + validation + witness replay + OnlineMPC/Sequential/slots at L10, L15, L20
        prev_cps = stats[-1]["cps"]
        prev_acts = stats[-1]["acts"]
        hi_mpc: dict[str, float] = {}
        hi_seq: dict[str, float] = {}
        hi_slots: dict[str, float] = {}
        hi_pk_wip: list[int] = []
        for hi_lv in ("L10", "L15", "L20"):
            lv_num = int(hi_lv[1:])
            n_hi = 5 if lv_num == 10 else (3 if lv_num == 15 else 1)
            mpc_vals: list[float] = []
            seq_vals: list[float] = []
            slots_vals: list[int] = []
            for j in range(n_hi):
                inst_hi, val_hi = generate_level_kitchen(hi_lv, 90000 + j)
                self.assertEqual(val_hi["certification"], "NKPR_CERTIFIED")
                self.assertEqual(len(inst_hi.orders), 2 * lv_num)
                self.assertEqual(validate_certified_instance(inst_hi, val_hi), [], f"{hi_lv} failed validation")
                self.assertLessEqual(float(val_hi["diagnostics"]["avg_order_window_s"]), 145.0, f"{hi_lv} avg_win bloated")
                slots_vals.append(sum(inst_hi.capacities.values()))
                hi_pk_wip.append(int(val_hi["diagnostics"]["peak_inflight_orders"]))
                if j == 0:
                    cps_hi = float(val_hi["diagnostics"]["cooked_per_slot"])
                    acts_hi = len(val_hi["witness_actions"])
                    self.assertGreater(cps_hi, prev_cps)
                    self.assertGreater(acts_hi, prev_acts)
                    prev_cps, prev_acts = cps_hi, acts_hi
                ma_hi = max_actions_for_n(len(inst_hi.orders))
                for pname, bucket in (("sequential", seq_vals), ("online_mpc", mpc_vals)):
                    if lv_num == 20 and pname == "online_mpc":
                        continue
                    pol = make_online_policy(pname)
                    env_hi = KitchenEnv(inst_hi, early_stop=True, max_actions=ma_hi, max_turns=ma_hi)
                    sctx_hi = env_hi.static_context()
                    while not env_hi.terminated:
                        env_hi.step_batch(pol.choose(sctx_hi, env_hi.dynamic_state()))
                    bucket.append(env_hi.served_count / len(inst_hi.orders))
            hi_seq[hi_lv] = statistics.mean(seq_vals)
            hi_slots[hi_lv] = statistics.mean(slots_vals)
            if mpc_vals:
                hi_mpc[hi_lv] = statistics.mean(mpc_vals)
        self.assertGreaterEqual(statistics.mean(hi_pk_wip), 4.0)
        self.assertGreater(stats[-1]["slots"], hi_slots["L10"])
        self.assertGreater(hi_slots["L10"], hi_slots["L15"])
        self.assertGreaterEqual(hi_slots["L15"], hi_slots["L20"])
        self.assertGreaterEqual(hi_mpc["L10"], 0.99, f"OnlineMPC failed partial-info solvability on L10: {hi_mpc}")
        self.assertGreaterEqual(hi_mpc["L15"], 0.99, f"OnlineMPC failed partial-info solvability on L15: {hi_mpc}")
        self.assertGreater(stats[-1]["seq"], hi_seq["L15"], f"Sequential did not drop L6->L15: {stats[-1]['seq']} vs {hi_seq}")
        self.assertGreater(hi_seq["L10"], hi_seq["L15"], f"Sequential did not drop L10->L15: {hi_seq}")

        # Verify P genuinely drives burn_window & deadline tightness in a pure 1D P-sweep (holding N, K, R fixed)
        p_tols = []
        p_bws = []
        for p_val in (0.0, 0.5, 1.0):
            inst_p, val_p = generate_nkpr_kitchen(4, 2, p_val, 0.40, 77000)
            self.assertEqual(validate_certified_instance(inst_p, val_p), [])
            p_tols.append(int(val_p["diagnostics"]["error_tolerance_s"]))
            p_bws.append(int(val_p["diagnostics"]["burn_window"]))
        self.assertGreater(p_bws[0], p_bws[1])
        self.assertGreater(p_bws[1], p_bws[2])
        self.assertGreater(p_tols[0], p_tols[1])
        self.assertGreater(p_tols[1], p_tols[2])

    def test_level_ladder_verify_roundtrip_and_solo_l_setdefault_fix(self) -> None:
        """Verify NKPR_CERTIFIED full episode/campaign/index roundtrip (incl. BoundedWIPOraclePolicy & L10) + tamper checks + KPR solo_L fix."""
        from dataclasses import replace
        from kitchenrush.v4.generator import generate_level_kitchen
        from kitchenrush.v4.heuristics import BoundedWIPOraclePolicy, make_online_policy
        from kitchenrush.v4.verify import validate_certified_instance

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inst_root = root / "instances"
            cdir = root / "camp"
            insts = []
            for lv, seed in (("L1", 61000), ("L4", 64000), ("L10", 70000)):
                inst, val = generate_level_kitchen(lv, seed)
                self.assertEqual(validate_certified_instance(inst, val), [])
                bad_orders = (replace(inst.orders[0], deadline_tick=inst.orders[0].deadline_tick + 5),) + inst.orders[1:]
                bad_inst = replace(inst, orders=bad_orders, horizon_tick=max(o.deadline_tick for o in bad_orders))
                bad_val = dict(val, instance_id=bad_inst.instance_id, instance_full_sha256=bad_inst.full_sha256)
                self.assertTrue(validate_certified_instance(bad_inst, bad_val))
                save_instance(inst_root, inst, val)
                insts.append(inst)

            ad = PolicyAdapter(SmartOnlinePolicy())
            create_campaign(cdir, campaign_id="lvl_rt", instances=insts, adapters=[ad], campaign_cap_usd=0.0, instances_root=inst_root)
            resume_campaign(cdir, instances_root=inst_root, adapters=[ad], verbose=False)
            ver = verify_campaign(cdir, instances_root=inst_root)
            self.assertEqual(ver["counts"]["verified"], 3)
            self.assertEqual(ver["counts"]["scorable"], 3)
            db = root / "idx.sqlite"
            build_index([cdir], inst_root, db)
            summ = summarize_from_db(db)
            md = format_markdown_report(summ)
            self.assertIn("L1 (2, 1, 0.000, 0.00)", md)
            self.assertIn("L4 (8, 4, 0.600, 0.50)", md)
            self.assertIn("L10 (20, 4, 0.818, 0.69)", md)

            # Verify BoundedWIPOraclePolicy and OnlineMPCPolicy full campaign/verify/index/report roundtrip on L4
            cdir_wip = root / "camp_wip"
            ad_wip2 = PolicyAdapter(BoundedWIPOraclePolicy(insts[1], max_wip=2))
            ad_mpc = PolicyAdapter(make_online_policy("online_mpc"))
            create_campaign(cdir_wip, campaign_id="wip_rt", instances=[insts[1]], adapters=[ad_wip2, ad_mpc], campaign_cap_usd=0.0, instances_root=inst_root)
            resume_campaign(cdir_wip, instances_root=inst_root, adapters=[ad_wip2, ad_mpc], verbose=False)
            ver_wip = verify_campaign(cdir_wip, instances_root=inst_root)
            self.assertEqual(ver_wip["counts"]["verified"], 2)
            self.assertEqual(ver_wip["counts"]["scorable"], 2)
            db_wip = root / "idx_wip.sqlite"
            build_index([cdir_wip], inst_root, db_wip)
            con_wip = sqlite3.connect(db_wip)
            rows_wip = con_wip.execute("SELECT model_setup, invalids, burns, served_orders, n_orders FROM episodes ORDER BY model_setup").fetchall()
            con_wip.close()
            self.assertEqual(rows_wip[0][0], "policy:online_mpc")
            self.assertEqual(rows_wip[0][1], 0)
            self.assertEqual(rows_wip[1][1:3], (0, 0))
            self.assertLess(rows_wip[1][3], 8)  # L4 WIP<=2 cannot clear L4 (8 orders)

            # Regression test for solo_L by_purpose.setdefault fix
            inst_kpr, val_kpr = generate_kitchen(4, 1.0, 0.75, 100002)
            self.assertEqual(validate_certified_instance(inst_kpr, val_kpr), [])

    def test_empty_turn_nudge_and_more_orders_pending(self) -> None:
        """Verify build_followup_delta injects a continuation nudge after an empty turn and dynamic_state exposes more_orders_pending safely."""
        from kitchenrush.v4.adapters import build_followup_delta
        from kitchenrush.v4.generator import generate_level_kitchen
        from kitchenrush.v4.schema import RULES_TEXT

        self.assertIn("more_orders_pending=true", RULES_TEXT)
        self.assertIn("wait(seconds)", RULES_TEXT)
        self.assertNotIn("interrupts automatically as soon as a new order arrives", RULES_TEXT)
        from kitchenrush.v4.schema import deadline_pad_for_p
        self.assertEqual(deadline_pad_for_p(0.0), deadline_pad_for_p(1e-6))

        inst, _ = generate_level_kitchen("L2", 98500)
        env = KitchenEnv(inst, early_stop=True)
        obs0 = env.dynamic_state()
        self.assertTrue(obs0["more_orders_pending"])

        empty_msg = {"role": "assistant", "content": "I give up.", "tool_calls": []}
        delta = build_followup_delta(empty_msg, [], obs0)
        self.assertEqual(len(delta), 1)
        self.assertIn("No tool calls were executed on the last turn", delta[0]["content"])
        self.assertIn("more orders will still arrive", delta[0]["content"])
        self.assertIn("STATE_JSON:", delta[0]["content"])

        obs_no_more = dict(obs0, more_orders_pending=False)
        delta_no_more = build_followup_delta(empty_msg, [], obs_no_more)
        self.assertNotIn("more orders will still arrive", delta_no_more[0]["content"])

        normal_msg = {"role": "assistant", "content": None, "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "wait", "arguments": "{\"seconds\":1}"}}]}
        normal_delta = build_followup_delta(normal_msg, [{"provider_call_id": "tc1", "status": "done", "reason_code": None, "note": "waited"}], obs0)
        self.assertTrue(normal_delta[-1]["content"].startswith("STATE_JSON:\n"))

    def test_narrow_strategy_2_pad_window_cap_and_paired_rng(self) -> None:
        """Verify strictly decreasing L1..L10 deadline_pad(P), window_cap_for_pr enforcement, and K-paired RNG nesting."""
        from dataclasses import replace
        from kitchenrush.v4.generator import generate_level_kitchen
        from kitchenrush.v4.schema import deadline_pad_for_p, nkpr_for_level, window_cap_for_pr
        from kitchenrush.v4.verify import validate_certified_instance

        pads = [deadline_pad_for_p(nkpr_for_level(lv)["P"]) for lv in range(1, 11)]
        for a, b in zip(pads, pads[1:]):
            self.assertGreater(a, b, f"deadline_pad_for_p must strictly decrease L1..L10: {pads}")
        self.assertEqual(pads[0], 32)
        self.assertEqual(pads[-1], 2)
        self.assertGreater(window_cap_for_pr(0.0, 0.5), window_cap_for_pr(0.5, 0.5))
        self.assertGreater(window_cap_for_pr(0.5, 0.5), window_cap_for_pr(1.0, 0.5))

        # Paired RNG salt by K: when L4 and L5 accept the same candidate_id on a seed, they share menu and O1..O8 order prefix
        paired_checked = False
        inst4 = val4 = None
        for s_pair in range(96000, 96010):
            i4, v4 = generate_level_kitchen("L4", s_pair)
            i5, v5 = generate_level_kitchen("L5", s_pair)
            self.assertEqual(validate_certified_instance(i4, v4), [])
            self.assertEqual(validate_certified_instance(i5, v5), [])
            if inst4 is None:
                inst4, val4 = i4, v4
            if v4["accepted_candidate_id"] == v5["accepted_candidate_id"]:
                self.assertEqual(i4.menu, i5.menu)
                self.assertEqual([o.recipe_id for o in i4.orders], [o.recipe_id for o in i5.orders[: len(i4.orders)]])
                paired_checked = True
                break
        self.assertTrue(paired_checked, "No seed in 96000..96009 had matching accepted_candidate_id for L4 and L5")

        # Verifier catches an order whose window exceeds window_cap_for_pr even when deadline == serve_tick + pad
        win_cap = window_cap_for_pr(inst4.P, inst4.R)
        pad_s = deadline_pad_for_p(inst4.P)
        bad_ts = inst4.orders[0].arrival_tick + win_cap - pad_s + 5
        bad_orders = (replace(inst4.orders[0], deadline_tick=bad_ts + pad_s),) + inst4.orders[1:]
        bad_inst = replace(inst4, orders=bad_orders, horizon_tick=max(o.deadline_tick for o in bad_orders))
        bad_diag = dict(val4["diagnostics"], serve_ticks_online={**val4["diagnostics"]["serve_ticks_online"], inst4.orders[0].order_id: bad_ts})
        bad_val = dict(val4, instance_id=bad_inst.instance_id, instance_full_sha256=bad_inst.full_sha256, diagnostics=bad_diag)
        errs = validate_certified_instance(bad_inst, bad_val)
        self.assertTrue(any("window_cap" in e for e in errs), f"Expected window_cap verifier error, got: {errs}")

    def test_strategy_5_exogenous_wave_arrivals_and_verifier_enforcement(self) -> None:
        """Verify Strategy 5 exogenous wave arrivals are strictly decoupled from the witness and enforced by verify.py."""
        from dataclasses import replace
        from kitchenrush.v4.generator import generate_level_kitchen
        from kitchenrush.v4.schema import (
            exogenous_wave_arrivals,
            nkpr_for_level,
            nkpr_wave_sizes,
            wave_cadence_for_p,
        )
        from kitchenrush.v4.verify import validate_certified_instance

        # Cadence strictly decreases with P across L1..L20
        cadences = [wave_cadence_for_p(nkpr_for_level(lv)["P"]) for lv in range(1, 21)]
        for a, b in zip(cadences, cadences[1:]):
            self.assertGreater(a, b, f"wave_cadence_for_p must strictly decrease with P: {cadences}")

        # Generated orders across L1, L4, L8, L10 match exact closed-form exogenous arrival ticks across distinct seeds
        for lv in ("L1", "L4", "L8", "L10"):
            spec = nkpr_for_level(lv)
            ws = nkpr_wave_sizes(int(spec["N"]))
            exp_waves = exogenous_wave_arrivals(ws, float(spec["P"]))
            exp_per_order = [arr for wsz, arr in zip(ws, exp_waves) for _ in range(wsz)]
            for sd in (50000, 50001):
                inst, val = generate_level_kitchen(lv, sd)
                self.assertEqual(validate_certified_instance(inst, val), [])
                self.assertEqual([o.arrival_tick for o in inst.orders], exp_per_order)
                self.assertEqual(val["requested"]["wave_arrival_ticks"], list(exp_waves))

        # Verifier rejects any instance whose arrival_tick deviates from the exogenous schedule (e.g. witness-stretched arrivals)
        inst8, val8 = generate_level_kitchen("L8", 50000)
        stretched = list(inst8.orders)
        stretched[-1] = replace(stretched[-1], arrival_tick=stretched[-1].arrival_tick + 10)
        bad_inst = replace(inst8, orders=tuple(stretched))
        bad_val = dict(val8, instance_id=bad_inst.instance_id, instance_full_sha256=bad_inst.full_sha256)
        errs = validate_certified_instance(bad_inst, bad_val)
        self.assertTrue(any("exogenous" in e for e in errs), f"Expected exogenous arrival error, got: {errs}")


if __name__ == "__main__":
    unittest.main()
