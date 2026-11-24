"""Versioned schemas, frozen kpr-v1 physics, 7x7 catalog, rc-v4.2 codes, and canonical hashing."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# =============================================================================
# Protocol & Schema Versions
# =============================================================================
PROTOCOL = "kitchen-rush-v4-kpr-1"
LOG_SCHEMA = "kr-log-v4.2"
CONFIG_VERSION = "kpr-v1"
REASON_CODE_VERSION = "rc-v4.2"

# =============================================================================
# Frozen Physics Constants (kpr-v1, Phase-0 Verified; 1 tick = 1 second)
# =============================================================================
TICK_SECONDS = 1.0
MAX_HANDS = 4
DUR_SHORT = 1        # collect, cook, collect_cooked, serve, discard
DUR_LONG = 2         # chop, plate
COOK_MIN_TICKS = 80  # 80s..120s unattended cooking (fits in single wait(120))
COOK_MAX_TICKS = 120
BURN_WINDOW_TICKS = 18
INVALID_PENALTY_TICKS = 3
MAX_WAIT_SECONDS = 120
MAX_BATCH_CALLS = 8
MAX_ACTIONS = 160
MAX_TURNS = 160
STALL_TURNS = 12

N_ORDERS_DEFAULT = 4
N_INITIAL_VISIBLE = 2
N_MENU_RECIPES = 8
ARRIVAL_MIN_TICKS = 25
ARRIVAL_MAX_TICKS = 90
DELTA_ONLINE_TICKS = 8
CHEF_BUSY_MAX = 0.40
A_MIN = 0.25
A_MAX = 0.65
R_TOLERANCE = 0.10
BINDING_MIN_TICKS = 5
PAD_GAP_MIN_TICKS = 10
PAD_GAP_MED_L_FRAC = 0.15

SUPPORTED_K = (1, 2, 3, 4)

# Canonical 6-level strictly monotonic difficulty staircase (v4.3, modeled on v3.2 ladder principles)
LEVEL_PRESETS: dict[str, dict[str, Any]] = {
    "L1": {
        "K": 1,
        "P": 0.00,
        "R": 0.00,
        "n_orders": 2,
        "n_initial_visible": 2,
        "burn_window": 18,
        "cook_time_range": (14, 22),
        "arrival_range": (0, 0),
        "deadline_slack": 0.65,
        "min_deadline_pad": 16,
        "label": "Serial Warmup",
    },
    "L2": {
        "K": 2,
        "P": 0.35,
        "R": 0.25,
        "n_orders": 3,
        "n_initial_visible": 2,
        "burn_window": 14,
        "cook_time_range": (22, 34),
        "arrival_range": (10, 20),
        "deadline_slack": 0.24,
        "min_deadline_pad": 9,
        "label": "Basic Overlap",
    },
    "L3": {
        "K": 2,
        "P": 0.60,
        "R": 0.40,
        "n_orders": 4,
        "n_initial_visible": 2,
        "burn_window": 11,
        "cook_time_range": (28, 44),
        "arrival_range": (12, 28),
        "deadline_slack": 0.12,
        "min_deadline_pad": 5,
        "label": "Multi-Wave Overlap",
    },
    "L4": {
        "K": 3,
        "P": 0.80,
        "R": 0.50,
        "n_orders": 5,
        "n_initial_visible": 3,
        "burn_window": 9,
        "cook_time_range": (34, 54),
        "arrival_range": (14, 36),
        "deadline_slack": 0.055,
        "min_deadline_pad": 3,
        "label": "Tight Pipeline",
    },
    "L5": {
        "K": 3,
        "P": 0.92,
        "R": 0.65,
        "n_orders": 6,
        "n_initial_visible": 4,
        "burn_window": 7,
        "cook_time_range": (40, 64),
        "arrival_range": (16, 42),
        "deadline_slack": 0.025,
        "min_deadline_pad": 2,
        "label": "High-Pressure Rush",
    },
    "L6": {
        "K": 4,
        "P": 1.00,
        "R": 0.75,
        "n_orders": 7,
        "n_initial_visible": 4,
        "burn_window": 6,
        "cook_time_range": (46, 74),
        "arrival_range": (16, 50),
        "deadline_slack": 0.008,
        "min_deadline_pad": 1,
        "label": "Frontier Stress",
    },
}

INTERRUPT_EVENTS = frozenset({"order_arrived", "burned", "order_expired", "invalid_action", "terminal"})

# =============================================================================
# Appendix A: Frozen 7x7 Grid, 20 Perimeter Stations, & 12-Ingredient Catalog
# =============================================================================
GRID_SIZE = 7
CHEF_START = (3, 3)

STATION_COORDS: dict[str, tuple[int, int]] = {
    # Top wall (row=0)
    "pan": (0, 1),
    "pot": (0, 2),
    "oven": (0, 3),
    "grill": (0, 4),
    "board": (0, 5),
    # Bottom wall (row=6)
    "plate": (6, 1),
    "pass": (6, 2),
    "bin": (6, 3),
    "ing:bun": (6, 4),
    "ing:lettuce": (6, 5),
    # Left wall (col=0)
    "ing:beef": (1, 0),
    "ing:chicken": (2, 0),
    "ing:mushroom": (3, 0),
    "ing:carrot": (4, 0),
    "ing:tomato": (5, 0),
    # Right wall (col=6)
    "ing:egg": (1, 6),
    "ing:noodles": (2, 6),
    "ing:broth": (3, 6),
    "ing:potato": (4, 6),
    "ing:cheese": (5, 6),
}

STATION_STAND: dict[str, tuple[int, int]] = {
    "pan": (1, 1),
    "pot": (1, 2),
    "oven": (1, 3),
    "grill": (1, 4),
    "board": (1, 5),
    "plate": (5, 1),
    "pass": (5, 2),
    "bin": (5, 3),
    "ing:bun": (5, 4),
    "ing:lettuce": (5, 5),
    "ing:beef": (1, 1),
    "ing:chicken": (2, 1),
    "ing:mushroom": (3, 1),
    "ing:carrot": (4, 1),
    "ing:tomato": (5, 1),
    "ing:egg": (1, 5),
    "ing:noodles": (2, 5),
    "ing:broth": (3, 5),
    "ing:potato": (4, 5),
    "ing:cheese": (5, 5),
}

APPLIANCES = ("pan", "pot", "oven", "grill")
PREP_RESOURCE_CATALOG_SIZE = len(APPLIANCES) + 1  # 4 cooking appliances + board = 5

COOKABLE_APPLIANCE: dict[str, str] = {
    "beef": "pan",
    "egg": "pan",
    "broth": "pot",
    "noodles": "pot",
    "chicken": "oven",
    "potato": "oven",
    "mushroom": "grill",
    "carrot": "grill",
}
CHOPPABLE_ONLY = ("tomato", "lettuce")
RAW_ONLY = ("bun", "cheese")
ALL_INGREDIENTS = tuple(sorted(list(COOKABLE_APPLIANCE.keys()) + list(CHOPPABLE_ONLY) + list(RAW_ONLY)))

# =============================================================================
# Appendix B: Frozen rc-v4.2 Error Reason Codes
# =============================================================================
RC_UNKNOWN_TOOL = "UNKNOWN_TOOL"
RC_BAD_ARGUMENTS = "BAD_ARGUMENTS"
RC_UNKNOWN_INGREDIENT = "UNKNOWN_INGREDIENT"
RC_NO_FREE_HAND = "NO_FREE_HAND"
RC_NOT_NEEDED = "NOT_NEEDED"
RC_NOT_HOLDING = "NOT_HOLDING"
RC_WRONG_INPUT_STATE = "WRONG_INPUT_STATE"
RC_NO_CHOP_NEEDED = "NO_CHOP_NEEDED"
RC_UNKNOWN_SLOT = "UNKNOWN_SLOT"
RC_WRONG_APPLIANCE = "WRONG_APPLIANCE"
RC_NO_COOK_NEEDED = "NO_COOK_NEEDED"
RC_NO_FREE_SLOT = "NO_FREE_SLOT"
RC_NOTHING_TO_COLLECT = "NOTHING_TO_COLLECT"
RC_NOT_READY = "NOT_READY"
RC_BURNED_IN_TRANSIT = "BURNED_IN_TRANSIT"
RC_UNKNOWN_RECIPE = "UNKNOWN_RECIPE"
RC_NO_ACTIVE_ORDER_FOR_RECIPE = "NO_ACTIVE_ORDER_FOR_RECIPE"
RC_PLATE_MISSING = "PLATE_MISSING"
RC_PLATE_EXTRA = "PLATE_EXTRA"
RC_UNKNOWN_ORDER = "UNKNOWN_ORDER"
RC_ORDER_NOT_ACTIVE = "ORDER_NOT_ACTIVE"
RC_NO_MATCHING_DISH = "NO_MATCHING_DISH"
RC_EXPIRED_IN_TRANSIT = "EXPIRED_IN_TRANSIT"

ALL_REASON_CODES = frozenset({
    RC_UNKNOWN_TOOL,
    RC_BAD_ARGUMENTS,
    RC_UNKNOWN_INGREDIENT,
    RC_NO_FREE_HAND,
    RC_NOT_NEEDED,
    RC_NOT_HOLDING,
    RC_WRONG_INPUT_STATE,
    RC_NO_CHOP_NEEDED,
    RC_UNKNOWN_SLOT,
    RC_WRONG_APPLIANCE,
    RC_NO_COOK_NEEDED,
    RC_NO_FREE_SLOT,
    RC_NOTHING_TO_COLLECT,
    RC_NOT_READY,
    RC_BURNED_IN_TRANSIT,
    RC_UNKNOWN_RECIPE,
    RC_NO_ACTIVE_ORDER_FOR_RECIPE,
    RC_PLATE_MISSING,
    RC_PLATE_EXTRA,
    RC_UNKNOWN_ORDER,
    RC_ORDER_NOT_ACTIVE,
    RC_NO_MATCHING_DISH,
    RC_EXPIRED_IN_TRANSIT,
})


def frozen_physics_dict(*, allow_speculative_preparation: bool = False) -> dict[str, Any]:
    return {
        "protocol": PROTOCOL,
        "config_version": CONFIG_VERSION,
        "log_schema": LOG_SCHEMA,
        "reason_code_version": REASON_CODE_VERSION,
        "tick_seconds": TICK_SECONDS,
        "grid_size": GRID_SIZE,
        "chef_start": list(CHEF_START),
        "max_hands": MAX_HANDS,
        "dur_short": DUR_SHORT,
        "dur_long": DUR_LONG,
        "cook_min_ticks": COOK_MIN_TICKS,
        "cook_max_ticks": COOK_MAX_TICKS,
        "burn_window_ticks": BURN_WINDOW_TICKS,
        "invalid_penalty_ticks": INVALID_PENALTY_TICKS,
        "max_wait_seconds": MAX_WAIT_SECONDS,
        "max_batch_calls": MAX_BATCH_CALLS,
        "max_actions": MAX_ACTIONS,
        "max_turns": MAX_TURNS,
        "stall_turns": STALL_TURNS,
        "delta_online_ticks": DELTA_ONLINE_TICKS,
        "chef_busy_max": CHEF_BUSY_MAX,
        "a_band": [A_MIN, A_MAX],
        "r_tolerance": R_TOLERANCE,
        "binding_min_ticks": BINDING_MIN_TICKS,
        "allow_speculative_preparation": bool(allow_speculative_preparation),
    }


# =============================================================================
# Native 8-Tool Schemas & Static Rules Text
# =============================================================================
def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _tool(
        "collect",
        "Collect 1 RAW unit of an ingredient into an empty hand slot (1s). Must be needed by an unmatched active order.",
        {"ingredient": {"type": "string", "enum": list(ALL_INGREDIENTS)}},
        ["ingredient"],
    ),
    _tool(
        "chop",
        "Chop a held RAW ingredient into CHOPPED at the cutting board (2s).",
        {"ingredient": {"type": "string", "enum": list(ALL_INGREDIENTS)}},
        ["ingredient"],
    ),
    _tool(
        "cook",
        "Place a held ingredient (matching ingredient_rules.cookable_from) onto a free slot of its required appliance (1s).",
        {
            "ingredient": {"type": "string", "enum": list(ALL_INGREDIENTS)},
            "slot_id": {"type": "string", "description": "Optional stable slot ID such as 'pan:0'."},
        },
        ["ingredient"],
    ),
    _tool(
        "collect_cooked",
        "Lift a READY, unburned cooked item off its appliance into an empty hand slot (1s; frees slot immediately).",
        {
            "ingredient": {"type": "string", "enum": list(ALL_INGREDIENTS)},
            "slot_id": {"type": "string", "description": "Optional stable slot ID such as 'pan:0'."},
        },
        ["ingredient"],
    ),
    _tool(
        "plate",
        "Assemble an active recipe at the plating counter from held unplated items (2s; exact match, no extra unplated items).",
        {"recipe_id": {"type": "string"}},
        ["recipe_id"],
    ),
    _tool(
        "serve",
        "Deliver a held plated dish matching an ACTIVE order before or on its deadline (1s).",
        {"order_id": {"type": "string"}},
        ["order_id"],
    ),
    _tool(
        "discard",
        "Discard a held ingredient (optionally disambiguated by state) or plated dish at the bin (1s).",
        {
            "item": {"type": "string", "description": "Ingredient name, 'dish:<recipe_id>', or dish_id."},
            "state": {"type": "string", "enum": ["RAW", "CHOPPED", "COOKED"]},
        },
        ["item"],
    ),
    _tool(
        "wait",
        f"Advance the kitchen clock atomically by an integer number of seconds (1 to {MAX_WAIT_SECONDS}).",
        {"seconds": {"type": "integer", "minimum": 1, "maximum": MAX_WAIT_SECONDS}},
        ["seconds"],
    ),
]

RULES_TEXT = (
    "You are the sole chef in a deterministic integer-second kitchen (1 tick = 1 second). "
    "Your primary goal is to FULL-CLEAR the kitchen (serve every order on or before its deadline) "
    "with zero invalid actions and zero burns while minimizing token usage.\n"
    "- Inference pauses game time; only executed tool calls advance the clock.\n"
    "- Action durations (fixed transit + handling): collect=1s, cook=1s, collect_cooked=1s, serve=1s, "
    "discard=1s, chop=2s, plate=2s. Invalid actions cost 3s and cancel remaining calls in the batch.\n"
    "- You may emit 1 to 8 sequential tool calls per turn. A batch interrupts (canceling remaining unexecuted calls) "
    "ONLY on: invalid_action, order_arrived, burned, order_expired, or terminal. Normal cooking-ready events do NOT interrupt.\n"
    "- `wait(seconds)` runs atomically for the full requested integer seconds (1..120).\n"
    "- You have 4 hand slots. `plate(recipe_id)` requires an unmatched ACTIVE order for `recipe_id` and holding the exact "
    "prepared ingredients for that recipe with NO extra unplated items (already-plated dishes in hand are allowed).\n"
    "- Certified non-speculative mode: you may only collect, chop, cook, or plate for currently ACTIVE unmatched orders.\n"
    "- `collect_cooked` requires the item to be READY (ready_tick <= tick < burn_tick) when called; lifting frees the slot immediately. "
    "Burned food disappears at burn_tick and frees its slot.\n"
    "- Read this kitchen's `ingredient_rules` and 8-recipe `menu` carefully; cook times, burn windows, and `cookable_from` (RAW vs CHOPPED) "
    "are freshly randomized per kitchen. Later orders are hidden until arrival."
)

RULES_TEXT_SPECULATIVE = RULES_TEXT.replace(
    "- You have 4 hand slots. `plate(recipe_id)` requires an unmatched ACTIVE order for `recipe_id` and holding the exact "
    "prepared ingredients for that recipe with NO extra unplated items (already-plated dishes in hand are allowed).\n"
    "- Certified non-speculative mode: you may only collect, chop, cook, or plate for currently ACTIVE unmatched orders.\n",
    "- You have 4 hand slots. `plate(recipe_id)` requires holding the exact prepared ingredients for that recipe "
    "with NO extra unplated items (already-plated dishes in hand are allowed).\n"
    "- Speculative preparation mode: you may collect, chop, cook, or plate ingredients in advance of future order arrivals; "
    "you may only serve currently ACTIVE orders.\n",
)


# =============================================================================
# Core Dataclasses
# =============================================================================
@dataclass(frozen=True)
class ToolCall:
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    provider_call_id: str | None = None


@dataclass(frozen=True)
class IngredientRule:
    ingredient: str
    appliance: str | None
    cookable_from: str | None  # "RAW" | "CHOPPED" | None
    cook_time: int             # ticks (0 if non-cookable)
    burn_window: int           # ticks (0 if non-cookable)
    choppable: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> IngredientRule:
        return cls(
            ingredient=str(d["ingredient"]),
            appliance=d.get("appliance"),
            cookable_from=d.get("cookable_from"),
            cook_time=int(d["cook_time"]),
            burn_window=int(d["burn_window"]),
            choppable=bool(d["choppable"]),
        )


@dataclass(frozen=True)
class RecipeItem:
    ingredient: str
    chop: bool
    cook: str | None

    @property
    def target_state(self) -> str:
        if self.cook is not None:
            return "COOKED"
        return "CHOPPED" if self.chop else "RAW"

    def to_dict(self) -> dict[str, Any]:
        return {"ingredient": self.ingredient, "chop": self.chop, "cook": self.cook}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> RecipeItem:
        return cls(ingredient=str(d["ingredient"]), chop=bool(d["chop"]), cook=d.get("cook"))


@dataclass(frozen=True)
class Recipe:
    recipe_id: str
    ingredients: tuple[RecipeItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "ingredients": [it.to_dict() for it in self.ingredients],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Recipe:
        return cls(
            recipe_id=str(d["recipe_id"]),
            ingredients=tuple(RecipeItem.from_dict(x) for x in d["ingredients"]),
        )


@dataclass(frozen=True)
class Order:
    order_id: str
    recipe_id: str
    arrival_tick: int
    deadline_tick: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "recipe_id": self.recipe_id,
            "arrival_tick": self.arrival_tick,
            "deadline_tick": self.deadline_tick,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Order:
        return cls(
            order_id=str(d["order_id"]),
            recipe_id=str(d["recipe_id"]),
            arrival_tick=int(d["arrival_tick"]),
            deadline_tick=int(d["deadline_tick"]),
        )


@dataclass(frozen=True)
class KitchenInstance:
    protocol: str
    config_version: str
    seed: int
    K: int
    P: float
    R: float
    allow_speculative_preparation: bool
    ingredient_rules: dict[str, IngredientRule]
    menu: dict[str, Recipe]
    orders: tuple[Order, ...]
    capacities: dict[str, int]
    horizon_tick: int
    physics: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        # Codex C3 fix: normalize P and R to float before hashing so int 0/1 round-trips identically
        object.__setattr__(self, "P", float(self.P))
        object.__setattr__(self, "R", float(self.R))
        # M2 fix: only populate default physics when omitted (None); never heal missing/tampered physics from from_dict()
        if self.physics is None:
            object.__setattr__(
                self,
                "physics",
                frozen_physics_dict(allow_speculative_preparation=self.allow_speculative_preparation),
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "config_version": self.config_version,
            "seed": self.seed,
            "K": self.K,
            "P": self.P,
            "R": self.R,
            "allow_speculative_preparation": self.allow_speculative_preparation,
            "ingredient_rules": {k: self.ingredient_rules[k].to_dict() for k in sorted(self.ingredient_rules)},
            "menu": {k: self.menu[k].to_dict() for k in sorted(self.menu)},
            "orders": [o.to_dict() for o in self.orders],
            "capacities": {app: int(self.capacities[app]) for app in APPLIANCES},
            "horizon_tick": self.horizon_tick,
            "physics": dict(self.physics),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> KitchenInstance:
        return cls(
            protocol=str(d["protocol"]),
            config_version=str(d["config_version"]),
            seed=int(d["seed"]),
            K=int(d["K"]),
            P=float(d["P"]),
            R=float(d["R"]),
            allow_speculative_preparation=bool(d.get("allow_speculative_preparation", False)),
            ingredient_rules={k: IngredientRule.from_dict(v) for k, v in d["ingredient_rules"].items()},
            menu={k: Recipe.from_dict(v) for k, v in d["menu"].items()},
            orders=tuple(Order.from_dict(x) for x in d["orders"]),
            capacities={app: int(d["capacities"][app]) for app in APPLIANCES},
            horizon_tick=int(d["horizon_tick"]),
            physics=dict(d["physics"]) if isinstance(d.get("physics"), dict) else {},
        )

    @property
    def full_sha256(self) -> str:
        return semantic_sha256(self.to_dict())

    @property
    def instance_id(self) -> str:
        return self.full_sha256[:16]


# =============================================================================
# Canonical Serialization & Hashing
# =============================================================================
def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def semantic_sha256(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def state_at_tick_sha256(tick: int, flat_state: dict[str, Any]) -> str:
    return semantic_sha256({"tick": int(tick), "state": flat_state})


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


TOOL_SCHEMAS_SHA256 = semantic_sha256(TOOL_SCHEMAS)
RULES_TEXT_SHA256 = semantic_sha256(RULES_TEXT)
RULES_TEXT_SPECULATIVE_SHA256 = semantic_sha256(RULES_TEXT_SPECULATIVE)


def rules_text_for(allow_speculative: bool) -> tuple[str, str]:
    if allow_speculative:
        return RULES_TEXT_SPECULATIVE, RULES_TEXT_SPECULATIVE_SHA256
    return RULES_TEXT, RULES_TEXT_SHA256
