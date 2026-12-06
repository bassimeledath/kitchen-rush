"""Deterministic Kitchen Rush v4 engine (1 tick = 1 s), capped-supply fungible gating, and change-row diffing."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .schema import (
    APPLIANCES,
    CHEF_START,
    DUR_LONG,
    DUR_SHORT,
    INTERRUPT_EVENTS,
    INVALID_PENALTY_TICKS,
    MAX_ACTIONS,
    MAX_BATCH_CALLS,
    MAX_HANDS,
    MAX_TURNS,
    MAX_WAIT_SECONDS,
    RC_BAD_ARGUMENTS,
    RC_EXPIRED_IN_TRANSIT,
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
    STALL_TURNS,
    STATION_COORDS,
    STATION_STAND,
    KitchenInstance,
    Order,
    ToolCall,
    state_at_tick_sha256,
)

VALID_TOOLS = frozenset({"collect", "chop", "cook", "collect_cooked", "plate", "serve", "discard", "wait"})
DISCARD_STATE_ORDER = {"RAW": 0, "CHOPPED": 1, "COOKED": 2}
_UNSET: Any = object()


@dataclass
class ItemRecord:
    item_id: str
    ingredient: str
    state: str          # "RAW" | "CHOPPED" | "COOKED"
    chopped: bool
    cooked_on: str | None
    location: str       # "hand" | "slot:<slot_id>" | "discarded" | "plated" | "burned"
    reserved_for: str | None = None
    created_seq: int = 0


@dataclass
class DishRecord:
    dish_id: str
    recipe_id: str
    contents: list[str]
    location: str       # "hand" | "served" | "discarded"
    created_seq: int = 0


@dataclass
class SlotRecord:
    slot_id: str
    appliance: str
    status: str = "FREE"  # "FREE" | "COOKING" | "READY"
    item_id: str | None = None
    ingredient: str | None = None
    chopped: bool = False
    started_tick: int | None = None
    ready_tick: int | None = None
    burn_tick: int | None = None


@dataclass
class OrderRecord:
    order: Order
    status: str = "PENDING"  # "PENDING" | "ACTIVE" | "SERVED" | "EXPIRED"
    served_tick: int | None = None


@dataclass
class ActionOutcome:
    call_index: int
    call_id: str
    provider_call_id: str | None
    name: str
    arguments: dict[str, Any]
    status: str             # "done" | "invalid" | "cancelled"
    reason_code: str | None
    note: str
    start_tick: int
    end_tick: int


@dataclass
class BatchOutcome:
    turn: int
    start_tick: int
    end_tick: int
    actions: list[ActionOutcome]
    events: list[dict[str, Any]]
    changes: list[list[Any]]
    cancelled_call_ids: list[str]
    cancel_cause: str | None
    state_hash_after: str
    terminated: bool
    terminal_reason: str | None


def diff_flat_state(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    tick: int,
    cause: str,
    seq_start: int,
) -> tuple[list[list[Any]], int]:
    """Emit canonical sorted [seq, tick, entity, id, field, op, before, after, cause] rows."""
    diffs: list[tuple[str, str, str, str, Any, Any]] = []

    def _compare_entity_map(entity: str, b_map: dict[str, Any], a_map: dict[str, Any]) -> None:
        all_ids = sorted(set(b_map.keys()) | set(a_map.keys()))
        for eid in all_ids:
            b_obj = b_map.get(eid)
            a_obj = a_map.get(eid)
            if b_obj is None and a_obj is not None:
                for f in sorted(a_obj.keys()):
                    diffs.append((entity, eid, f, "set", None, copy.deepcopy(a_obj[f])))
            elif a_obj is None and b_obj is not None:
                for f in sorted(b_obj.keys()):
                    diffs.append((entity, eid, f, "del", copy.deepcopy(b_obj[f]), None))
            else:
                assert isinstance(b_obj, dict) and isinstance(a_obj, dict)
                for f in sorted(set(b_obj.keys()) | set(a_obj.keys())):
                    if f not in a_obj:
                        diffs.append((entity, eid, f, "del", copy.deepcopy(b_obj[f]), None))
                    elif f not in b_obj or b_obj[f] != a_obj[f]:
                        diffs.append((entity, eid, f, "set", copy.deepcopy(b_obj.get(f)), copy.deepcopy(a_obj[f])))

    # Single-instance entities ("chef", "agent") use id="0"
    for single in ("chef", "agent"):
        _compare_entity_map(single, {"0": before[single]}, {"0": after[single]})

    # Multi-instance entity maps
    for entity, key in (
        ("dish", "dishes"),
        ("item", "items"),
        ("order", "orders"),
        ("slot", "slots"),
    ):
        _compare_entity_map(entity, before[key], after[key])

    diffs.sort(key=lambda x: (x[0], x[1], x[2]))
    rows: list[list[Any]] = []
    seq = seq_start
    for entity, eid, fld, op, b_val, a_val in diffs:
        rows.append([seq, int(tick), entity, eid, fld, op, b_val, a_val, cause])
        seq += 1
    return rows, seq


def apply_changes_to_flat_state(state: dict[str, Any], changes: list[list[Any]]) -> dict[str, Any]:
    """Reconstruct flat state by applying recorded change rows (used by independent verifier)."""
    s = copy.deepcopy(state)
    entity_to_key = {"item": "items", "dish": "dishes", "slot": "slots", "order": "orders"}
    for row in changes:
        _, _, entity, eid, fld, op, _, after_val, _ = row
        if entity in ("chef", "agent"):
            if op == "del":
                s[entity].pop(fld, None)
            else:
                s[entity][fld] = copy.deepcopy(after_val)
        else:
            bucket = s[entity_to_key[entity]]
            if op == "del":
                if eid in bucket:
                    bucket[eid].pop(fld, None)
                    if not bucket[eid]:
                        del bucket[eid]
            else:
                if eid not in bucket:
                    bucket[eid] = {}
                bucket[eid][fld] = copy.deepcopy(after_val)
    return s


class KitchenEnv:
    """Deterministic Kitchen Rush v4 simulation engine."""

    def __init__(
        self,
        instance: KitchenInstance,
        *,
        early_stop: bool = True,
        max_actions: int = MAX_ACTIONS,
        max_turns: int = MAX_TURNS,
        stall_turns: int = STALL_TURNS,
        max_hands: int | None = _UNSET,
    ) -> None:
        self.instance = instance
        self.early_stop = early_stop
        self.max_actions = max_actions
        self.max_turns = max_turns
        self.stall_turns = stall_turns
        if max_hands is _UNSET:
            phys = instance.physics if isinstance(instance.physics, dict) else {}
            self.max_hands: int | None = phys.get("max_hands", MAX_HANDS)
        else:
            self.max_hands = max_hands

        self.tick: int = 0
        self.chef_station: str = "center"
        self.chef_cell: tuple[int, int] = CHEF_START
        self.chef_activity: str = "idle"
        self.chef_activity_call: str | None = None

        self.hands: list[str] = []  # ordered list of item_id / dish_id
        self.items: dict[str, ItemRecord] = {}
        self.dishes: dict[str, DishRecord] = {}
        self.slots: dict[str, SlotRecord] = {}
        for app in APPLIANCES:
            for idx in range(instance.capacities[app]):
                sid = f"{app}:{idx}"
                self.slots[sid] = SlotRecord(slot_id=sid, appliance=app)

        self.orders: dict[str, OrderRecord] = {
            o.order_id: OrderRecord(order=o) for o in instance.orders
        }

        # Agent-level flat state fields (Appendix C)
        self.agent_turn: int = 0
        self.agent_batch: list[str] = []
        self.agent_call_index: int | None = None
        self.agent_call_status: str | None = None
        self.agent_call_note: str | None = None
        self.agent_reason_code: str | None = None
        self.agent_cancelled: list[str] = []
        self.agent_cancel_cause: str | None = None

        self._next_item_num: int = 1
        self._next_dish_num: int = 1
        self._seq: int = 0

        # Counters & episode tracking
        self.turn_count: int = 0
        self.action_count: int = 0
        self.busy_ticks: int = 0
        self.invalid_count: int = 0
        self.burn_count: int = 0
        self.reason_counts: dict[str, int] = {}
        self.no_progress_turns: int = 0
        self.terminated: bool = False
        self.terminal_reason: str | None = None
        self.last_batch_feedback: dict[str, Any] | None = None

        # Capture pre-t0 flat state (before time-zero arrivals), then emit t0 changes
        self.initial_flat_state: dict[str, Any] = self.sorted_flat_state()
        self.initial_state_hash: str = state_at_tick_sha256(0, self.initial_flat_state)
        self._last_flat: dict[str, Any] = copy.deepcopy(self.initial_flat_state)

        self.t0_events: list[dict[str, Any]] = []
        self.t0_changes: list[list[Any]] = []
        self._advance_events_to(0, self.t0_events, self.t0_changes)
        # Codex L2 fix: check terminal / t=0 early-stop unconditionally after t=0 events
        self._check_terminal(self.t0_changes)

    # ------------------------------------------------------------------
    # Canonical Flat State & Change Recording
    # ------------------------------------------------------------------
    def sorted_flat_state(self) -> dict[str, Any]:
        return {
            "agent": {
                "batch": list(self.agent_batch),
                "call_index": self.agent_call_index,
                "call_note": self.agent_call_note,
                "call_status": self.agent_call_status,
                "cancel_cause": self.agent_cancel_cause,
                "cancelled": list(self.agent_cancelled),
                "reason_code": self.agent_reason_code,
                "turn": self.agent_turn,
            },
            "chef": {
                "activity": self.chef_activity,
                "activity_call": self.chef_activity_call,
                "cell": [self.chef_cell[0], self.chef_cell[1]],
                "hands": list(self.hands),
                "station": self.chef_station,
            },
            "dishes": {
                did: {
                    "contents": list(d.contents),
                    "location": d.location,
                    "recipe_id": d.recipe_id,
                }
                for did, d in sorted(self.dishes.items())
            },
            "items": {
                iid: {
                    "chopped": it.chopped,
                    "cooked_on": it.cooked_on,
                    "ingredient": it.ingredient,
                    "location": it.location,
                    "reserved_for": it.reserved_for,
                    "state": it.state,
                }
                for iid, it in sorted(self.items.items())
            },
            "orders": {
                oid: {"status": os_.status}
                for oid, os_ in sorted(self.orders.items())
            },
            "slots": {
                sid: {
                    "appliance": sl.appliance,
                    "burn_tick": sl.burn_tick,
                    "item": sl.item_id,
                    "ready_tick": sl.ready_tick,
                    "started_tick": sl.started_tick,
                    "status": sl.status,
                }
                for sid, sl in sorted(self.slots.items())
            },
        }

    def state_hash(self) -> str:
        return state_at_tick_sha256(self.tick, self.sorted_flat_state())

    def _emit_diff(self, cause: str, changes_out: list[list[Any]]) -> None:
        cur = self.sorted_flat_state()
        rows, self._seq = diff_flat_state(
            self._last_flat, cur, tick=self.tick, cause=cause, seq_start=self._seq
        )
        if rows:
            changes_out.extend(rows)
            self._last_flat = cur

    # ------------------------------------------------------------------
    # Observations (Zero Hidden-Order Leaks)
    # ------------------------------------------------------------------
    def static_context(self) -> dict[str, Any]:
        """Cache-aligned static kitchen context; never leaks seed, K/P/R, n_orders, or hidden orders."""
        return {
            "protocol": self.instance.protocol,
            "tick_seconds": 1,
            "action_durations_s": {
                "collect": DUR_SHORT,
                "chop": DUR_LONG,
                "cook": DUR_SHORT,
                "collect_cooked": DUR_SHORT,
                "plate": DUR_LONG,
                "serve": DUR_SHORT,
                "discard": DUR_SHORT,
                "invalid_penalty": INVALID_PENALTY_TICKS,
            },
            "max_hands": self.max_hands,
            "max_batch_calls": MAX_BATCH_CALLS,
            "allow_speculative_preparation": self.instance.allow_speculative_preparation,
            "appliance_slots": {app: self.instance.capacities[app] for app in APPLIANCES},
            "stations": {k: list(v) for k, v in sorted(STATION_COORDS.items())},
            "ingredient_rules": {
                ing: {
                    "appliance": r.appliance,
                    "choppable": r.choppable,
                    "cookable_from": r.cookable_from,
                    "cook_time_s": r.cook_time,
                    "burn_window_s": r.burn_window,
                }
                for ing, r in sorted(self.instance.ingredient_rules.items())
            },
            "menu": {
                rid: [it.to_dict() for it in rec.ingredients]
                for rid, rec in sorted(self.instance.menu.items())
            },
        }

    def dynamic_state(self) -> dict[str, Any]:
        """Online visible observation at self.tick (strictly excludes PENDING orders!)."""
        hands_view = []
        for hid in self.hands:
            if hid in self.items:
                it = self.items[hid]
                hands_view.append({"id": hid, "kind": "ingredient", "ingredient": it.ingredient, "state": it.state})
            else:
                d = self.dishes[hid]
                hands_view.append({"id": hid, "kind": "dish", "recipe_id": d.recipe_id})

        slots_view = []
        for sid, sl in sorted(self.slots.items()):
            entry: dict[str, Any] = {"slot_id": sid, "appliance": sl.appliance, "status": sl.status}
            if sl.status != "FREE":
                entry["ingredient"] = sl.ingredient
                entry["ready_tick"] = sl.ready_tick
                entry["burn_tick"] = sl.burn_tick
            slots_view.append(entry)

        # Strictly filter to orders with arrival_tick <= self.tick (never reveal PENDING!)
        visible_orders = []
        for oid, os_ in sorted(self.orders.items()):
            if os_.order.arrival_tick <= self.tick and os_.status != "PENDING":
                entry = {
                    "order_id": oid,
                    "recipe_id": os_.order.recipe_id,
                    "status": os_.status,
                    "arrival_tick": os_.order.arrival_tick,
                    "deadline_tick": os_.order.deadline_tick,
                }
                if os_.status == "ACTIVE":
                    entry["time_left_s"] = os_.order.deadline_tick - self.tick
                elif os_.served_tick is not None:
                    entry["served_tick"] = os_.served_tick
                visible_orders.append(entry)

        obs: dict[str, Any] = {
            "tick": self.tick,
            "chef": {"cell": list(self.chef_cell), "station": self.chef_station},
            "hands": hands_view,
            "free_hands": None if self.max_hands is None else (self.max_hands - len(self.hands)),
            "slots": slots_view,
            "orders": visible_orders,
            "more_orders_pending": any(os_.status == "PENDING" for os_ in self.orders.values()),
        }
        if self.last_batch_feedback is not None:
            obs["last_turn"] = self.last_batch_feedback
        return obs

    # ------------------------------------------------------------------
    # Event Processing (Exact Same-Tick Priority)
    # ------------------------------------------------------------------
    def _advance_events_to(
        self,
        target_tick: int,
        events_out: list[dict[str, Any]],
        changes_out: list[list[Any]],
        *,
        exempt_serve_order: str | None = None,
        max_priority_at_target: int = 5,
    ) -> list[str]:
        """Process all world events <= min(target_tick, horizon_tick) in exact priority order (H1 & M1 fixes)."""
        clamped_target = min(int(target_tick), self.instance.horizon_tick)
        interrupts: list[str] = []
        while True:
            cands: list[tuple[int, int, str, str]] = []
            # Priority at same tick:
            # 1: arrived, 2: ready, 3: burned, (4: serve handled by caller), 5: expired
            for oid, os_ in self.orders.items():
                if os_.status == "PENDING" and os_.order.arrival_tick <= clamped_target:
                    if os_.order.arrival_tick < clamped_target or 1 <= max_priority_at_target:
                        cands.append((os_.order.arrival_tick, 1, oid, "order_arrived"))
                if os_.status == "ACTIVE" and os_.order.deadline_tick <= clamped_target:
                    if exempt_serve_order == oid and os_.order.deadline_tick == clamped_target:
                        continue
                    if os_.order.deadline_tick < clamped_target or 5 <= max_priority_at_target:
                        cands.append((os_.order.deadline_tick, 5, oid, "order_expired"))
            for sid, sl in self.slots.items():
                if sl.status == "COOKING" and sl.ready_tick is not None and sl.ready_tick <= clamped_target:
                    if sl.ready_tick < clamped_target or 2 <= max_priority_at_target:
                        cands.append((sl.ready_tick, 2, sid, "ready"))
                if sl.status in ("COOKING", "READY") and sl.burn_tick is not None and sl.burn_tick <= clamped_target:
                    if sl.burn_tick < clamped_target or 3 <= max_priority_at_target:
                        cands.append((sl.burn_tick, 3, sid, "burned"))

            if not cands:
                break
            cands.sort(key=lambda x: (x[0], x[1], x[2]))
            ev_tick, _, eid, kind = cands[0]
            self.tick = ev_tick

            if kind == "order_arrived":
                self.orders[eid].status = "ACTIVE"
                events_out.append({"tick": ev_tick, "type": "order_arrived", "order_id": eid, "recipe_id": self.orders[eid].order.recipe_id})
                self._emit_diff(f"event:arrived:{eid}", changes_out)
                interrupts.append("order_arrived")
            elif kind == "ready":
                sl = self.slots[eid]
                if sl.status == "COOKING":
                    sl.status = "READY"
                    events_out.append({"tick": ev_tick, "type": "ready", "slot_id": eid, "ingredient": sl.ingredient})
                    self._emit_diff(f"event:ready:{eid}", changes_out)
                    # Note: `ready` is deliberately NOT an interrupt!
            elif kind == "burned":
                sl = self.slots[eid]
                if sl.status != "FREE":
                    burned_ing = sl.ingredient
                    if sl.item_id and sl.item_id in self.items:
                        self.items[sl.item_id].location = "burned"
                    sl.status = "FREE"
                    sl.item_id = None
                    sl.ingredient = None
                    sl.chopped = False
                    sl.started_tick = None
                    sl.ready_tick = None
                    sl.burn_tick = None
                    self.burn_count += 1
                    events_out.append({"tick": ev_tick, "type": "burned", "slot_id": eid, "ingredient": burned_ing})
                    self._emit_diff(f"event:burned:{eid}", changes_out)
                    interrupts.append("burned")
            elif kind == "order_expired":
                os_ = self.orders[eid]
                if os_.status == "ACTIVE":
                    os_.status = "EXPIRED"
                    events_out.append({"tick": ev_tick, "type": "order_expired", "order_id": eid})
                    self._emit_diff(f"event:expired:{eid}", changes_out)
                    interrupts.append("order_expired")

        self.tick = clamped_target
        return interrupts

    # ------------------------------------------------------------------
    # Capped Useful-Supply Fungible Demand Gating (Fixes C1 & C2)
    # ------------------------------------------------------------------
    def unmatched_active_orders(self) -> list[Order]:
        active = sorted(
            [os_.order for os_ in self.orders.values() if os_.status == "ACTIVE"],
            key=lambda o: (o.deadline_tick, o.order_id),
        )
        held_dishes = [self.dishes[h].recipe_id for h in self.hands if h in self.dishes]
        unmatched: list[Order] = []
        for o in active:
            if o.recipe_id in held_dishes:
                held_dishes.remove(o.recipe_id)
            else:
                unmatched.append(o)
        return unmatched

    def _capped_supply_allows(self, ing: str, op: str) -> bool:
        if self.instance.allow_speculative_preparation:
            return True
        unmatched = self.unmatched_active_orders()
        d_raw = d_chop = d_cook = 0
        for o in unmatched:
            for it in self.instance.menu[o.recipe_id].ingredients:
                if it.ingredient == ing:
                    if it.cook is not None:
                        d_cook += 1
                    elif it.chop:
                        d_chop += 1
                    else:
                        d_raw += 1

        s_raw = sum(1 for h in self.hands if h in self.items and self.items[h].ingredient == ing and self.items[h].state == "RAW")
        s_chop = sum(1 for h in self.hands if h in self.items and self.items[h].ingredient == ing and self.items[h].state == "CHOPPED")
        s_cook = (
            sum(1 for h in self.hands if h in self.items and self.items[h].ingredient == ing and self.items[h].state == "COOKED")
            + sum(1 for sl in self.slots.values() if sl.status != "FREE" and sl.ingredient == ing)
        )
        u_cook = min(s_cook, d_cook)
        rule = self.instance.ingredient_rules[ing]
        if rule.cookable_from == "CHOPPED":
            need_chop_total = d_chop + (d_cook - u_cook)
            u_chop = min(s_chop, need_chop_total)
            if op == "collect":
                return s_raw < d_raw + need_chop_total - u_chop
            if op == "chop":
                return s_chop < need_chop_total
            if op == "cook":
                return s_cook < d_cook
        else:
            u_chop = min(s_chop, d_chop)
            if op == "collect":
                return s_raw < d_raw + (d_chop - u_chop) + (d_cook - u_cook)
            if op == "chop":
                return s_chop < d_chop
            if op == "cook":
                return s_cook < d_cook
        return False

    # ------------------------------------------------------------------
    # Provable Early-Stopping Lower Bound (Absolute-Tick Soundness: C1 Fix)
    # ------------------------------------------------------------------
    def _earliest_serve_tick(self, order: Order) -> int:
        """Relaxed absolute-tick lower bound for serving `order` (zero contention; never double-counts arrival)."""
        rec = self.instance.menu[order.recipe_id]
        base_t = max(self.tick, order.arrival_tick)
        # If a plated dish matching this recipe is already in hand, only serve (1s) remains after arrival
        if any(h in self.dishes and self.dishes[h].recipe_id == order.recipe_id for h in self.hands):
            return base_t + DUR_SHORT

        # Ingredient prep (and potentially plating via an active same-recipe order or speculative mode)
        # can start as early as self.tick; only serve cannot start before base_t = max(self.tick, arrival) (M1 fix).
        max_ready_tick = self.tick
        for it in rec.ingredients:
            # Already held in final target state? Ready right now (self.tick)
            if any(h in self.items and self.items[h].ingredient == it.ingredient and self.items[h].state == it.target_state for h in self.hands):
                ready_t = self.tick
            elif it.cook is not None:
                on_slot = [sl for sl in self.slots.values() if sl.status != "FREE" and sl.ingredient == it.ingredient]
                if on_slot:
                    earliest_rdy = min(sl.ready_tick if sl.ready_tick is not None else self.tick for sl in on_slot)
                    ready_t = max(self.tick, earliest_rdy) + DUR_SHORT
                else:
                    rule = self.instance.ingredient_rules[it.ingredient]
                    has_chopped = any(h in self.items and self.items[h].ingredient == it.ingredient and self.items[h].state == "CHOPPED" for h in self.hands)
                    has_raw = any(h in self.items and self.items[h].ingredient == it.ingredient and self.items[h].state == "RAW" for h in self.hands)
                    if (rule.cookable_from == "CHOPPED" and has_chopped) or (rule.cookable_from == "RAW" and has_raw):
                        ready_t = self.tick + DUR_SHORT + rule.cook_time + DUR_SHORT
                    elif has_raw and rule.cookable_from == "CHOPPED":
                        ready_t = self.tick + DUR_LONG + DUR_SHORT + rule.cook_time + DUR_SHORT
                    else:
                        ready_t = self.tick + DUR_SHORT + (DUR_LONG if rule.cookable_from == "CHOPPED" else 0) + DUR_SHORT + rule.cook_time + DUR_SHORT
            else:
                has_raw = any(h in self.items and self.items[h].ingredient == it.ingredient and self.items[h].state == "RAW" for h in self.hands)
                if it.chop:
                    ready_t = self.tick + (DUR_LONG if has_raw else (DUR_SHORT + DUR_LONG))
                else:
                    ready_t = self.tick + DUR_SHORT
            if ready_t > max_ready_tick:
                max_ready_tick = ready_t
        return max(base_t, max_ready_tick + DUR_LONG) + DUR_SHORT  # plate (may precede arrival) + serve

    def _is_provably_impossible(self) -> bool:
        remaining = [os_ for os_ in self.orders.values() if os_.status in ("ACTIVE", "PENDING")]
        if not remaining:
            return False
        for os_ in remaining:
            if self._earliest_serve_tick(os_.order) <= os_.order.deadline_tick:
                return False
        return True

    def _check_terminal(
        self,
        changes_out: list[list[Any]],
        *,
        end_of_turn: bool = False,
        emit_diff: bool = True,
    ) -> bool:
        if self.terminated:
            return True
        all_resolved = all(os_.status in ("SERVED", "EXPIRED") for os_ in self.orders.values())
        if all_resolved:
            self.terminated = True
            self.terminal_reason = "full_clear" if self.full_clear else "partial"
        elif self.tick >= self.instance.horizon_tick:
            self.terminated = True
            self.terminal_reason = "full_clear" if self.full_clear else "timeout"
        elif self.early_stop and self._is_provably_impossible():
            self.terminated = True
            self.terminal_reason = "early_stop_impossible"
        elif self.action_count >= self.max_actions or (end_of_turn and self.turn_count >= self.max_turns):
            self.terminated = True
            self.terminal_reason = "harness_limit"
        elif end_of_turn and self.no_progress_turns >= self.stall_turns:
            self.terminated = True
            self.terminal_reason = "stalled"
        if self.terminated:
            self.chef_activity = "idle"
            self.chef_activity_call = None
            if emit_diff:
                self._emit_diff("episode:end", changes_out)
        return self.terminated

    # ------------------------------------------------------------------
    # Single Tool Execution (Exact rc-v4.2 Validation Order)
    # ------------------------------------------------------------------
    def _fail_call(
        self,
        call_idx: int,
        call_id: str,
        call: ToolCall,
        reason_code: str,
        note: str,
        events_out: list[dict[str, Any]],
        changes_out: list[list[Any]],
        *,
        charge_penalty: bool = True,
    ) -> tuple[ActionOutcome, list[str]]:
        start_t = self.tick
        self.invalid_count += 1
        self.reason_counts[reason_code] = self.reason_counts.get(reason_code, 0) + 1
        self.agent_call_index = call_idx
        self.agent_call_status = "invalid"
        self.agent_call_note = note
        self.agent_reason_code = reason_code
        self.chef_activity = "idle"
        self.chef_activity_call = call_id
        self._emit_diff(f"call:{self.turn_count}.{call_idx}", changes_out)

        ints: list[str] = ["invalid_action"]
        if charge_penalty:
            ints.extend(self._advance_events_to(self.tick + INVALID_PENALTY_TICKS, events_out, changes_out))
        return (
            ActionOutcome(
                call_index=call_idx,
                call_id=call_id,
                provider_call_id=call.provider_call_id,
                name=call.name,
                arguments=dict(call.arguments) if isinstance(call.arguments, dict) else {"__raw__": call.arguments},
                status="invalid",
                reason_code=reason_code,
                note=note,
                start_tick=start_t,
                end_tick=self.tick,
            ),
            ints,
        )

    def _move_to_station(self, station: str) -> None:
        self.chef_station = station
        self.chef_cell = STATION_STAND[station]

    def _exec_one(
        self,
        call_idx: int,
        call: ToolCall,
        events_out: list[dict[str, Any]],
        changes_out: list[list[Any]],
    ) -> tuple[ActionOutcome, list[str]]:
        call_id = f"call:{self.turn_count}.{call_idx}"
        self.action_count += 1
        start_t = self.tick
        name = call.name
        args = call.arguments

        if name not in VALID_TOOLS:
            return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_TOOL, f"unknown tool {name!r}", events_out, changes_out)
        if not isinstance(args, dict):
            return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "arguments must be an object", events_out, changes_out)

        # ---- wait(seconds) ----
        if name == "wait":
            secs = args.get("seconds")
            if set(args.keys()) - {"seconds"} or not isinstance(secs, int) or isinstance(secs, bool) or secs < 1 or secs > MAX_WAIT_SECONDS:
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, f"seconds must be integer 1..{MAX_WAIT_SECONDS}", events_out, changes_out)
            self.chef_activity = "waiting"
            self.chef_activity_call = call_id
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = f"waited {secs}s"
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            ints = self._advance_events_to(self.tick + secs, events_out, changes_out)
            elapsed_s = self.tick - start_t
            self.agent_call_note = f"waited {elapsed_s}s"
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- collect(ingredient) ----
        if name == "collect":
            ing = args.get("ingredient")
            if set(args.keys()) - {"ingredient"} or not isinstance(ing, str):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "ingredient string required", events_out, changes_out)
            if ing not in self.instance.ingredient_rules:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_INGREDIENT, f"unknown ingredient {ing!r}", events_out, changes_out)
            if self.max_hands is not None and len(self.hands) >= self.max_hands:
                return self._fail_call(call_idx, call_id, call, RC_NO_FREE_HAND, f"hands full ({len(self.hands)}/{self.max_hands})", events_out, changes_out)
            if not self._capped_supply_allows(ing, "collect"):
                return self._fail_call(call_idx, call_id, call, RC_NOT_NEEDED, f"{ing} not needed by unmatched active orders", events_out, changes_out)

            self._move_to_station(f"ing:{ing}")
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            self.busy_ticks += DUR_SHORT
            ints = self._advance_events_to(self.tick + DUR_SHORT, events_out, changes_out)
            iid = f"item_{self._next_item_num}"
            self._next_item_num += 1
            self.items[iid] = ItemRecord(iid, ing, "RAW", False, None, "hand", None, self._next_item_num)
            self.hands.append(iid)
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = f"collected {ing} ({iid})"
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- chop(ingredient) ----
        if name == "chop":
            ing = args.get("ingredient")
            if set(args.keys()) - {"ingredient"} or not isinstance(ing, str):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "ingredient string required", events_out, changes_out)
            if ing not in self.instance.ingredient_rules:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_INGREDIENT, f"unknown ingredient {ing!r}", events_out, changes_out)
            held_matching = [h for h in self.hands if h in self.items and self.items[h].ingredient == ing]
            if not held_matching:
                return self._fail_call(call_idx, call_id, call, RC_NOT_HOLDING, f"not holding {ing}", events_out, changes_out)
            raw_hid = next((h for h in held_matching if self.items[h].state == "RAW"), None)
            if raw_hid is None:
                return self._fail_call(call_idx, call_id, call, RC_WRONG_INPUT_STATE, f"held {ing} is not RAW", events_out, changes_out)
            if not self.instance.ingredient_rules[ing].choppable or not self._capped_supply_allows(ing, "chop"):
                return self._fail_call(call_idx, call_id, call, RC_NO_CHOP_NEEDED, f"no chop needed for {ing}", events_out, changes_out)

            self._move_to_station("board")
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            end_t = self.tick + DUR_LONG
            ints = self._advance_events_to(end_t, events_out, changes_out)
            self.busy_ticks += (self.tick - start_t)
            if self.tick >= end_t:
                self.items[raw_hid].state = "CHOPPED"
                self.items[raw_hid].chopped = True
                note = f"chopped {ing} ({raw_hid})"
            else:
                note = f"chop {ing} interrupted by horizon"
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = note
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- cook(ingredient, slot_id?) ----
        if name == "cook":
            ing = args.get("ingredient")
            want_sid = args.get("slot_id")
            if set(args.keys()) - {"ingredient", "slot_id"} or not isinstance(ing, str) or (want_sid is not None and not isinstance(want_sid, str)):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "ingredient string (and optional slot_id string) required", events_out, changes_out)
            if ing not in self.instance.ingredient_rules:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_INGREDIENT, f"unknown ingredient {ing!r}", events_out, changes_out)
            rule = self.instance.ingredient_rules[ing]
            if want_sid is not None:
                if want_sid not in self.slots:
                    return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_SLOT, f"unknown slot_id {want_sid!r}", events_out, changes_out)
                if rule.appliance is None or self.slots[want_sid].appliance != rule.appliance:
                    return self._fail_call(call_idx, call_id, call, RC_WRONG_APPLIANCE, f"{ing} requires {rule.appliance}, not {self.slots[want_sid].appliance}", events_out, changes_out)
            held_matching = [h for h in self.hands if h in self.items and self.items[h].ingredient == ing]
            if not held_matching:
                return self._fail_call(call_idx, call_id, call, RC_NOT_HOLDING, f"not holding {ing}", events_out, changes_out)
            if rule.appliance is None or not self._capped_supply_allows(ing, "cook"):
                return self._fail_call(call_idx, call_id, call, RC_NO_COOK_NEEDED, f"{ing} does not need cooking", events_out, changes_out)
            ready_hid = next((h for h in held_matching if self.items[h].state == rule.cookable_from), None)
            if ready_hid is None:
                return self._fail_call(call_idx, call_id, call, RC_WRONG_INPUT_STATE, f"{ing} must be {rule.cookable_from} to cook", events_out, changes_out)
            free_sids = sorted(
                (sid for sid, sl in self.slots.items() if sl.appliance == rule.appliance and sl.status == "FREE"),
                key=lambda s: (s.split(":", 1)[0], int(s.split(":", 1)[1])),
            )
            if want_sid is not None:
                if want_sid not in free_sids:
                    return self._fail_call(call_idx, call_id, call, RC_NO_FREE_SLOT, f"slot {want_sid} is busy", events_out, changes_out)
                sid = want_sid
            else:
                if not free_sids:
                    return self._fail_call(call_idx, call_id, call, RC_NO_FREE_SLOT, f"no free {rule.appliance} slot", events_out, changes_out)
                sid = free_sids[0]

            self._move_to_station(rule.appliance)
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            self.busy_ticks += DUR_SHORT
            ints = self._advance_events_to(self.tick + DUR_SHORT, events_out, changes_out)
            self.hands.remove(ready_hid)
            it = self.items[ready_hid]
            it.location = f"slot:{sid}"
            sl = self.slots[sid]
            sl.status = "COOKING"
            sl.item_id = ready_hid
            sl.ingredient = ing
            sl.chopped = it.chopped
            sl.started_tick = self.tick
            sl.ready_tick = self.tick + rule.cook_time
            sl.burn_tick = self.tick + rule.cook_time + rule.burn_window
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = f"cooking {ing} on {sid} (ready@{sl.ready_tick}, burn@{sl.burn_tick})"
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- collect_cooked(ingredient, slot_id?) ----
        if name == "collect_cooked":
            ing = args.get("ingredient")
            want_sid = args.get("slot_id")
            if set(args.keys()) - {"ingredient", "slot_id"} or not isinstance(ing, str) or (want_sid is not None and not isinstance(want_sid, str)):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "ingredient string (and optional slot_id string) required", events_out, changes_out)
            if ing not in self.instance.ingredient_rules:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_INGREDIENT, f"unknown ingredient {ing!r}", events_out, changes_out)
            if want_sid is not None and want_sid not in self.slots:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_SLOT, f"unknown slot_id {want_sid!r}", events_out, changes_out)
            matching_slots = [
                sl for sid, sl in sorted(self.slots.items())
                if sl.status != "FREE" and sl.ingredient == ing and (want_sid is None or sid == want_sid)
            ]
            if not matching_slots:
                return self._fail_call(call_idx, call_id, call, RC_NOTHING_TO_COLLECT, f"no {ing} on matching slot", events_out, changes_out)
            ready_slots = [
                sl for sl in matching_slots
                if sl.status == "READY" and sl.ready_tick is not None and sl.burn_tick is not None and sl.ready_tick <= self.tick < sl.burn_tick
            ]
            if not ready_slots:
                return self._fail_call(call_idx, call_id, call, RC_NOT_READY, f"{ing} is still cooking", events_out, changes_out)
            if self.max_hands is not None and len(self.hands) >= self.max_hands:
                return self._fail_call(call_idx, call_id, call, RC_NO_FREE_HAND, f"hands full ({len(self.hands)}/{self.max_hands})", events_out, changes_out)

            ready_slots.sort(key=lambda sl: (sl.burn_tick or 0, sl.slot_id.split(":", 1)[0], int(sl.slot_id.split(":", 1)[1])))
            sl = ready_slots[0]
            iid = sl.item_id
            assert iid is not None
            app = sl.appliance
            # Lift immediately at start_tick (frees slot before handling!)
            sl.status = "FREE"
            sl.item_id = None
            sl.ingredient = None
            sl.chopped = False
            sl.started_tick = None
            sl.ready_tick = None
            sl.burn_tick = None
            self.items[iid].location = "chef_lifting"
            self._move_to_station(app)
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)

            self.busy_ticks += DUR_SHORT
            ints = self._advance_events_to(self.tick + DUR_SHORT, events_out, changes_out)
            it = self.items[iid]
            it.state = "COOKED"
            it.cooked_on = app
            it.location = "hand"
            self.hands.append(iid)
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = f"collected cooked {ing} from {sl.slot_id} ({iid})"
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- plate(recipe_id) ----
        if name == "plate":
            # Normalize v3 alias `recipe` -> `recipe_id` only at adapter boundary; engine strictly expects `recipe_id`
            rid = args.get("recipe_id")
            if set(args.keys()) - {"recipe_id"} or not isinstance(rid, str):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "recipe_id string required", events_out, changes_out)
            if rid not in self.instance.menu:
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_RECIPE, f"unknown recipe_id {rid!r}", events_out, changes_out)
            if not self.instance.allow_speculative_preparation:
                if not any(o.recipe_id == rid for o in self.unmatched_active_orders()):
                    return self._fail_call(call_idx, call_id, call, RC_NO_ACTIVE_ORDER_FOR_RECIPE, f"no unmatched active order for {rid}", events_out, changes_out)
            rec = self.instance.menu[rid]
            need = {(it.ingredient, it.target_state) for it in rec.ingredients}
            unplated_ids = [h for h in self.hands if h in self.items]
            have_list = [(self.items[h].ingredient, self.items[h].state) for h in unplated_ids]
            have_set = set(have_list)
            missing = need - have_set
            if missing:
                return self._fail_call(call_idx, call_id, call, RC_PLATE_MISSING, f"missing ingredients for {rid}: {sorted(missing)}", events_out, changes_out)
            if len(have_list) != len(need) or have_set != need:
                return self._fail_call(call_idx, call_id, call, RC_PLATE_EXTRA, f"extra unplated ingredients in hand for {rid}", events_out, changes_out)

            self._move_to_station("plate")
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            end_t = self.tick + DUR_LONG
            ints = self._advance_events_to(end_t, events_out, changes_out)
            self.busy_ticks += (self.tick - start_t)
            if self.tick >= end_t:
                for h in unplated_ids:
                    self.hands.remove(h)
                    self.items[h].location = "plated"
                did = f"dish_{self._next_dish_num}"
                self._next_dish_num += 1
                self.dishes[did] = DishRecord(did, rid, sorted(unplated_ids), "hand", self._next_dish_num)
                self.hands.append(did)
                note = f"plated {rid} ({did})"
            else:
                note = f"plate {rid} interrupted by horizon"
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = note
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        # ---- serve(order_id) ----
        if name == "serve":
            oid = args.get("order_id")
            if set(args.keys()) - {"order_id"} or not isinstance(oid, str):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "order_id string required", events_out, changes_out)
            # Never distinguish PENDING from nonexistent (prevents hidden-order leaks!)
            if oid not in self.orders or self.orders[oid].status == "PENDING":
                return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_ORDER, f"unknown order {oid!r}", events_out, changes_out)
            os_ = self.orders[oid]
            if os_.status != "ACTIVE":
                return self._fail_call(call_idx, call_id, call, RC_ORDER_NOT_ACTIVE, f"order {oid} is {os_.status}", events_out, changes_out)
            did = next((h for h in self.hands if h in self.dishes and self.dishes[h].recipe_id == os_.order.recipe_id), None)
            if did is None:
                return self._fail_call(call_idx, call_id, call, RC_NO_MATCHING_DISH, f"not holding plated {os_.order.recipe_id}", events_out, changes_out)

            self._move_to_station("pass")
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            self.busy_ticks += DUR_SHORT
            end_t = self.tick + DUR_SHORT
            # M1 fix: advance events < end_t and same-tick priorities 1..3 before serve (priority 4),
            # then process same-tick priority 5 (order_expired) strictly after serve!
            ints = self._advance_events_to(end_t, events_out, changes_out, exempt_serve_order=oid, max_priority_at_target=3)
            if self.tick >= end_t and end_t <= os_.order.deadline_tick and os_.status == "ACTIVE":
                self.hands.remove(did)
                self.dishes[did].location = "served"
                os_.status = "SERVED"
                os_.served_tick = end_t
                self.chef_activity = "idle"
                self.chef_activity_call = None
                self.agent_call_index = call_idx
                self.agent_call_status = "done"
                self.agent_call_note = f"served {oid} ({os_.order.recipe_id}) at tick {end_t}"
                self.agent_reason_code = None
                self._emit_diff(call_id, changes_out)
                ints.extend(self._advance_events_to(end_t, events_out, changes_out, max_priority_at_target=5))
                return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints
            ints.extend(self._advance_events_to(end_t, events_out, changes_out, max_priority_at_target=5))
            # Expired before service completed (preserve start_t & emitted ints; no extra 3s penalty)
            fail_out, fail_ints = self._fail_call(
                call_idx, call_id, call, RC_EXPIRED_IN_TRANSIT,
                f"order {oid} expired before service completed",
                events_out, changes_out, charge_penalty=False,
            )
            fail_out.start_tick = start_t
            return fail_out, ints + fail_ints

        # ---- discard(item, state?) ----
        if name == "discard":
            target = args.get("item")
            want_state = args.get("state")
            if set(args.keys()) - {"item", "state"} or not isinstance(target, str):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "item string required", events_out, changes_out)
            if want_state is not None and (not isinstance(want_state, str) or want_state not in DISCARD_STATE_ORDER):
                return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "state must be RAW, CHOPPED, or COOKED", events_out, changes_out)

            chosen_hid: str | None = None
            if target.startswith("dish:"):
                if want_state is not None:
                    return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "state is not valid when discarding a dish", events_out, changes_out)
                rid = target.split(":", 1)[1]
                chosen_hid = next((h for h in self.hands if h in self.dishes and self.dishes[h].recipe_id == rid), None)
            elif target in self.dishes and target in self.hands:
                if want_state is not None:
                    return self._fail_call(call_idx, call_id, call, RC_BAD_ARGUMENTS, "state is not valid when discarding a dish", events_out, changes_out)
                chosen_hid = target
            elif target in self.items and target in self.hands:
                if want_state is None or self.items[target].state == want_state:
                    chosen_hid = target
            else:
                # Ingredient name matching with optional state & deterministic fallback order
                cands = [
                    h for h in self.hands
                    if h in self.items and self.items[h].ingredient == target
                    and (want_state is None or self.items[h].state == want_state)
                ]
                if cands:
                    cands.sort(key=lambda h: (DISCARD_STATE_ORDER[self.items[h].state], self.items[h].created_seq))
                    chosen_hid = cands[0]

            if chosen_hid is None:
                return self._fail_call(call_idx, call_id, call, RC_NOT_HOLDING, f"not holding {target!r}", events_out, changes_out)

            self._move_to_station("bin")
            self.chef_activity = "handling"
            self.chef_activity_call = call_id
            self._emit_diff(call_id, changes_out)
            self.busy_ticks += DUR_SHORT
            ints = self._advance_events_to(self.tick + DUR_SHORT, events_out, changes_out)
            self.hands.remove(chosen_hid)
            if chosen_hid in self.items:
                self.items[chosen_hid].location = "discarded"
            else:
                self.dishes[chosen_hid].location = "discarded"
            self.chef_activity = "idle"
            self.chef_activity_call = None
            self.agent_call_index = call_idx
            self.agent_call_status = "done"
            self.agent_call_note = f"discarded {chosen_hid}"
            self.agent_reason_code = None
            self._emit_diff(call_id, changes_out)
            return ActionOutcome(call_idx, call_id, call.provider_call_id, name, dict(args), "done", None, self.agent_call_note, start_t, self.tick), ints

        return self._fail_call(call_idx, call_id, call, RC_UNKNOWN_TOOL, f"unhandled tool {name!r}", events_out, changes_out)

    # ------------------------------------------------------------------
    # Batched Turn Step with Non-Ready Event-Driven Interrupts
    # ------------------------------------------------------------------
    def step_batch(self, calls: list[ToolCall]) -> BatchOutcome:
        if self.terminated:
            raise RuntimeError("Episode already terminated")

        self.turn_count += 1
        turn_num = self.turn_count
        start_tick = self.tick
        events_out: list[dict[str, Any]] = []
        changes_out: list[list[Any]] = []
        outcomes: list[ActionOutcome] = []
        cancelled_ids: list[str] = []
        cancel_cause: str | None = None

        capped = list(calls[:MAX_BATCH_CALLS])
        self.agent_turn = turn_num
        self.agent_batch = [c.name for c in capped]
        self.agent_call_index = None
        self.agent_call_status = None
        self.agent_call_note = None
        self.agent_reason_code = None
        self.agent_cancelled = []
        self.agent_cancel_cause = None
        self._emit_diff(f"turn:{turn_num}", changes_out)

        made_progress = False
        if not capped:
            self.no_progress_turns += 1
        else:
            for idx, call in enumerate(capped):
                if cancel_cause is not None:
                    cid = f"call:{turn_num}.{idx}"
                    cancelled_ids.append(cid)
                    outcomes.append(
                        ActionOutcome(
                            call_index=idx,
                            call_id=cid,
                            provider_call_id=call.provider_call_id,
                            name=call.name,
                            arguments=dict(call.arguments) if isinstance(call.arguments, dict) else {"__raw__": call.arguments},
                            status="cancelled",
                            reason_code=None,
                            note=f"cancelled due to {cancel_cause}",
                            start_tick=self.tick,
                            end_tick=self.tick,
                        )
                    )
                    continue

                if self.action_count >= self.max_actions:
                    cancel_cause = "terminal"
                    cid = f"call:{turn_num}.{idx}"
                    cancelled_ids.append(cid)
                    outcomes.append(
                        ActionOutcome(
                            call_index=idx,
                            call_id=cid,
                            provider_call_id=call.provider_call_id,
                            name=call.name,
                            arguments=dict(call.arguments) if isinstance(call.arguments, dict) else {"__raw__": call.arguments},
                            status="cancelled",
                            reason_code=None,
                            note="cancelled due to harness_limit",
                            start_tick=self.tick,
                            end_tick=self.tick,
                        )
                    )
                    continue

                outcome, ints = self._exec_one(idx, call, events_out, changes_out)
                outcomes.append(outcome)
                if outcome.status == "done" and call.name != "wait":
                    made_progress = True

                # Check terminal after each action (defer episode:end diff until after turn:N:end: L4 fix)
                if self._check_terminal(changes_out, emit_diff=False):
                    cancel_cause = "terminal"
                    continue

                # Check non-ready interrupt events
                real_ints = [ev for ev in ints if ev in INTERRUPT_EVENTS]
                if real_ints:
                    cancel_cause = real_ints[0]

            if made_progress or any(ev["type"] in ("order_arrived", "ready") for ev in events_out):
                self.no_progress_turns = 0
            else:
                self.no_progress_turns += 1

        self.agent_cancelled = list(cancelled_ids)
        self.agent_cancel_cause = cancel_cause
        self._emit_diff(f"turn:{turn_num}:end", changes_out)
        self._check_terminal(changes_out, end_of_turn=True, emit_diff=False)
        if self.terminated:
            self._emit_diff("episode:end", changes_out)

        self.last_batch_feedback = {
            "turn": turn_num,
            "calls": [
                {
                    "name": o.name,
                    "arguments": o.arguments,
                    "status": o.status,
                    "reason_code": o.reason_code,
                    "note": o.note,
                }
                for o in outcomes
            ],
            "events": list(events_out),
            "cancel_cause": cancel_cause,
        }

        return BatchOutcome(
            turn=turn_num,
            start_tick=start_tick,
            end_tick=self.tick,
            actions=outcomes,
            events=events_out,
            changes=changes_out,
            cancelled_call_ids=cancelled_ids,
            cancel_cause=cancel_cause,
            state_hash_after=self.state_hash(),
            terminated=self.terminated,
            terminal_reason=self.terminal_reason,
        )

    @property
    def served_count(self) -> int:
        return sum(1 for os_ in self.orders.values() if os_.status == "SERVED")

    @property
    def full_clear(self) -> bool:
        return self.served_count == len(self.orders)
