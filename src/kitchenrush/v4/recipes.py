"""v3-compatible procedural recipe menu generator for Kitchen Rush v4 (K in {1, 2, 3, 4})."""

from __future__ import annotations

import itertools
import random

from .schema import (
    ALL_INGREDIENTS,
    BURN_WINDOW_TICKS,
    CHOPPABLE_ONLY,
    COOKABLE_APPLIANCE,
    COOK_MAX_TICKS,
    COOK_MIN_TICKS,
    N_MENU_RECIPES,
    PREP_RESOURCE_CATALOG_SIZE,
    RAW_ONLY,
    SUPPORTED_K,
    IngredientRule,
    Recipe,
    RecipeItem,
)


class UnsupportedK(ValueError):
    """Raised when a requested recipe complexity K is outside the certified domain."""


def recipe_targets(K: int) -> tuple[int, int]:
    """Return (N_prep(K), Q_types(K)) for K in {1, 2, 3, 4}."""
    if not isinstance(K, int) or isinstance(K, bool) or K not in SUPPORTED_K:
        raise UnsupportedK(f"Unsupported K={K!r}; certified domain is {SUPPORTED_K}")
    n_prep = K + 1
    q_types = min(1 + (K + 2) // 2, PREP_RESOURCE_CATALOG_SIZE)
    return n_prep, q_types


def generate_ingredient_rules(
    rng: random.Random,
    *,
    cook_min: int = COOK_MIN_TICKS,
    cook_max: int = COOK_MAX_TICKS,
    burn_window: int = BURN_WINDOW_TICKS,
) -> dict[str, IngredientRule]:
    """Generate per-kitchen rules for all 12 catalog ingredients.

    Enforces >= 2 RAW and >= 2 CHOPPED cookable ingredients so all K in {1..4}
    always yield >= 8 valid distinct menu recipes (Appendix A safeguard).
    """
    cookables = sorted(COOKABLE_APPLIANCE.keys())
    while True:
        cfs = {ing: rng.choice(("RAW", "CHOPPED")) for ing in cookables}
        n_raw = sum(1 for v in cfs.values() if v == "RAW")
        n_chop = len(cookables) - n_raw
        if n_raw >= 2 and n_chop >= 2:
            break

    rules: dict[str, IngredientRule] = {}
    for ing in cookables:
        cf = cfs[ing]
        ct = rng.randint(cook_min, cook_max)
        rules[ing] = IngredientRule(
            ingredient=ing,
            appliance=COOKABLE_APPLIANCE[ing],
            cookable_from=cf,
            cook_time=ct,
            burn_window=burn_window,
            choppable=(cf == "CHOPPED"),
        )
    for ing in CHOPPABLE_ONLY:
        rules[ing] = IngredientRule(
            ingredient=ing,
            appliance=None,
            cookable_from=None,
            cook_time=0,
            burn_window=0,
            choppable=True,
        )
    for ing in RAW_ONLY:
        rules[ing] = IngredientRule(
            ingredient=ing,
            appliance=None,
            cookable_from=None,
            cook_time=0,
            burn_window=0,
            choppable=False,
        )
    return rules


def generate_recipe_menu(
    K: int,
    rules: dict[str, IngredientRule],
    rng: random.Random,
    *,
    n_recipes: int = N_MENU_RECIPES,
) -> dict[str, Recipe]:
    """Generate a fixed-size menu of distinct recipes matching (N_prep(K), Q_types(K))."""
    n_prep_target, q_types_target = recipe_targets(K)

    ing_options: list[tuple[str, list[RecipeItem]]] = []
    for ing in ALL_INGREDIENTS:
        r = rules[ing]
        opts: list[RecipeItem] = []
        if r.appliance is not None:
            opts.append(RecipeItem(ing, chop=(r.cookable_from == "CHOPPED"), cook=r.appliance))
        elif r.choppable:
            opts.append(RecipeItem(ing, chop=True, cook=None))
            opts.append(RecipeItem(ing, chop=False, cook=None))
        else:
            opts.append(RecipeItem(ing, chop=False, cook=None))
        ing_options.append((ing, opts))

    valid_sigs: set[tuple[tuple[str, bool, str | None], ...]] = set()
    valid_recipes: list[tuple[RecipeItem, ...]] = []

    for size in (2, 3, 4):
        for comb in itertools.combinations(ing_options, size):
            for choice in itertools.product(*(opts for _, opts in comb)):
                n_chop = sum(1 for it in choice if it.chop)
                n_cook = sum(1 for it in choice if it.cook is not None)
                if n_cook < 1 or (n_chop + n_cook) != n_prep_target:
                    continue
                if K == 1 and n_cook != 1:
                    continue
                rtypes = {it.cook for it in choice if it.cook is not None}
                if n_chop > 0:
                    rtypes.add("board")
                if len(rtypes) != q_types_target:
                    continue
                ordered = tuple(sorted(choice, key=lambda it: it.ingredient))
                sig = tuple((it.ingredient, it.chop, it.cook) for it in ordered)
                if sig not in valid_sigs:
                    valid_sigs.add(sig)
                    valid_recipes.append(ordered)

    if len(valid_recipes) < n_recipes:
        raise ValueError(f"Only {len(valid_recipes)} valid recipes for K={K} (need {n_recipes})")

    chosen = rng.sample(valid_recipes, n_recipes)
    return {f"R{i + 1}": Recipe(recipe_id=f"R{i + 1}", ingredients=items) for i, items in enumerate(chosen)}


def recipe_diagnostics(recipe: Recipe) -> dict[str, int]:
    n_chop = sum(1 for it in recipe.ingredients if it.chop)
    n_cook = sum(1 for it in recipe.ingredients if it.cook is not None)
    rtypes = {it.cook for it in recipe.ingredients if it.cook is not None}
    if n_chop > 0:
        rtypes.add("board")
    return {
        "n_ingredients": len(recipe.ingredients),
        "n_chop": n_chop,
        "n_cook": n_cook,
        "n_prep": n_chop + n_cook,
        "q_types": len(rtypes),
    }
