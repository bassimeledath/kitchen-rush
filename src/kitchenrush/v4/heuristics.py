"""Online no-lookahead reference policies and clearly labeled offline clairvoyant witness policy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .schema import MAX_BATCH_CALLS, MAX_WAIT_SECONDS, ToolCall


def _capped_allows_from_obs(static_ctx: dict[str, Any], dyn: dict[str, Any], ing: str, op: str) -> bool:
    """Compute exact Rev-2 capped useful-supply demand check strictly from public observations."""
    if static_ctx.get("allow_speculative_preparation"):
        return True
    active = sorted(
        [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
        key=lambda o: (o["deadline_tick"], o["order_id"]),
    )
    dishes = [h["recipe_id"] for h in dyn["hands"] if h["kind"] == "dish"]
    unmatched = []
    for o in active:
        if o["recipe_id"] in dishes:
            dishes.remove(o["recipe_id"])
        else:
            unmatched.append(o)

    menu = static_ctx["menu"]
    d_raw = d_chop = d_cook = 0
    for o in unmatched:
        for it in menu[o["recipe_id"]]:
            if it["ingredient"] == ing:
                if it["cook"] is not None:
                    d_cook += 1
                elif it["chop"]:
                    d_chop += 1
                else:
                    d_raw += 1

    s_raw = sum(1 for h in dyn["hands"] if h["kind"] == "ingredient" and h["ingredient"] == ing and h["state"] == "RAW")
    s_chop = sum(1 for h in dyn["hands"] if h["kind"] == "ingredient" and h["ingredient"] == ing and h["state"] == "CHOPPED")
    s_cook = (
        sum(1 for h in dyn["hands"] if h["kind"] == "ingredient" and h["ingredient"] == ing and h["state"] == "COOKED")
        + sum(1 for sl in dyn["slots"] if sl["status"] != "FREE" and sl.get("ingredient") == ing)
    )
    u_cook = min(s_cook, d_cook)
    rule = static_ctx["ingredient_rules"][ing]
    if rule["cookable_from"] == "CHOPPED":
        need_chop = d_chop + (d_cook - u_cook)
        u_chop = min(s_chop, need_chop)
        if op == "collect":
            return s_raw < d_raw + need_chop - u_chop
        if op == "chop":
            return s_chop < need_chop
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


def _recipe_target_state(it: dict[str, Any]) -> str:
    if it["cook"] is not None:
        return "COOKED"
    return "CHOPPED" if it["chop"] else "RAW"


class ReferencePolicy(ABC):
    name: str
    clairvoyant: bool = False

    def reset(self) -> None:
        pass

    @abstractmethod
    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        ...


class SequentialPolicy(ReferencePolicy):
    """Strict one-order-at-a-time online policy (EDD order selection; within-order parallel cooking)."""

    name = "policy:sequential"
    clairvoyant = False

    def __init__(self) -> None:
        self._target_order_id: str | None = None

    def reset(self) -> None:
        self._target_order_id = None

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = dyn["tick"]
        active = sorted([o for o in dyn["orders"] if o["status"] == "ACTIVE"], key=lambda o: (o["deadline_tick"], o["order_id"]))
        if not active:
            return [ToolCall("wait", {"seconds": 10 if tick < 90 else 1})]

        # Serve any held dish first
        for o in active:
            if any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"]):
                self._target_order_id = None
                return [ToolCall("serve", {"order_id": o["order_id"]})]

        # H2 fix: discard any orphaned plated dish whose order expired (prevents permanent hand-slot loss on K=4)
        active_rids = {o["recipe_id"] for o in active}
        for h in dyn["hands"]:
            if h["kind"] == "dish" and h["recipe_id"] not in active_rids:
                return [ToolCall("discard", {"item": f"dish:{h['recipe_id']}"})]

        if self._target_order_id not in {o["order_id"] for o in active}:
            self._target_order_id = active[0]["order_id"]
        target = next(o for o in active if o["order_id"] == self._target_order_id)
        rec = static_ctx["menu"][target["recipe_id"]]
        rules = static_ctx["ingredient_rules"]
        unp = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        have_set = {(h["ingredient"], h["state"]) for h in unp}
        need_set = {(it["ingredient"], _recipe_target_state(it)) for it in rec}

        # Plate if ready
        if len(unp) == len(have_set) and have_set == need_set:
            return [ToolCall("plate", {"recipe_id": target["recipe_id"]})]

        # H4 fix: discard any held unplated item incompatible with target's recipe (e.g. after order expiry)
        target_ings = {it["ingredient"]: _recipe_target_state(it) for it in rec}
        for h in unp:
            ing = h["ingredient"]
            st = h["state"]
            want_st = target_ings.get(ing)
            if want_st is None or (want_st == "RAW" and st != "RAW") or (want_st == "CHOPPED" and st == "COOKED"):
                return [ToolCall("discard", {"item": ing, "state": st})]

        # Cook any held ready-to-cook item
        for h in unp:
            r = rules[h["ingredient"]]
            if r["appliance"] and h["state"] == r["cookable_from"] and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "cook"):
                if any(sl["appliance"] == r["appliance"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                    return [ToolCall("cook", {"ingredient": h["ingredient"]})]

        # Chop any held RAW item ONLY if target order's recipe requires it chopped
        target_needs_chop = {it["ingredient"] for it in rec if it["chop"]}
        for h in unp:
            if (
                h["state"] == "RAW"
                and h["ingredient"] in target_needs_chop
                and rules[h["ingredient"]]["choppable"]
                and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop")
            ):
                return [ToolCall("chop", {"ingredient": h["ingredient"]})]

        # Start missing cooks for target order (longest cook first)
        cook_its = sorted([it for it in rec if it["cook"] is not None], key=lambda it: -rules[it["ingredient"]]["cook_time_s"])
        for it in cook_its:
            ing = it["ingredient"]
            already = any(h["ingredient"] == ing and h["state"] == "COOKED" for h in unp) or any(
                sl["status"] != "FREE" and sl.get("ingredient") == ing for sl in dyn["slots"]
            )
            if not already and dyn["free_hands"] > 0 and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                if any(sl["appliance"] == it["cook"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                    return [ToolCall("collect", {"ingredient": ing})]

        # Collect non-cook items for target order
        for it in rec:
            if it["cook"] is None:
                ing = it["ingredient"]
                if not any(h["ingredient"] == ing for h in unp) and dyn["free_hands"] > 0 and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                    return [ToolCall("collect", {"ingredient": ing})]

        # Pick up READY items
        rdy = sorted([sl for sl in dyn["slots"] if sl["status"] == "READY"], key=lambda sl: (sl["burn_tick"], sl["slot_id"]))
        if rdy and dyn["free_hands"] > 0:
            return [ToolCall("collect_cooked", {"ingredient": rdy[0]["ingredient"], "slot_id": rdy[0]["slot_id"]})]

        # Wait until next ready event (1s if nothing cooking)
        cooking = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING"]
        if cooking:
            return [ToolCall("wait", {"seconds": min(MAX_WAIT_SECONDS, max(1, min(cooking) - tick))})]
        return [ToolCall("wait", {"seconds": 1})]


class _PrioritizedOnlinePolicy(ReferencePolicy):
    """Configurable no-lookahead online pipeliner supporting EDD, MinSlack, GreedyOverlap, and SmartOnline."""

    def __init__(self, name: str, *, mode: str = "smart") -> None:
        self.name = name
        self.mode = mode  # "greedy" | "edd" | "min_slack" | "smart"

    def _order_priority(self, static_ctx: dict[str, Any], dyn: dict[str, Any], o: dict[str, Any]) -> tuple[Any, ...]:
        if self.mode == "min_slack":
            rules = static_ctx["ingredient_rules"]
            rec = static_ctx["menu"][o["recipe_id"]]
            est_work = max((rules[it["ingredient"]]["cook_time_s"] for it in rec if it["cook"]), default=0) + 10
            slack = (o["deadline_tick"] - dyn["tick"]) - est_work
            return (slack, o["deadline_tick"], o["order_id"])
        return (o["deadline_tick"], o["order_id"])

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = dyn["tick"]
        rules = static_ctx["ingredient_rules"]
        menu = static_ctx["menu"]
        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: self._order_priority(static_ctx, dyn, o),
        )
        if not active:
            return [ToolCall("wait", {"seconds": 10 if tick < 90 else 1})]

        # 1. Serve any held plated dish immediately
        for o in active:
            if any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"]):
                return [ToolCall("serve", {"order_id": o["order_id"]})]

        # 1b. H2 fix: discard any orphaned plated dish matching no active order
        active_rids = {o["recipe_id"] for o in active}
        for h in dyn["hands"]:
            if h["kind"] == "dish" and h["recipe_id"] not in active_rids:
                return [ToolCall("discard", {"item": f"dish:{h['recipe_id']}"})]

        unp = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        have_set = {(h["ingredient"], h["state"]) for h in unp}

        # 2. Plate exact match immediately
        if len(unp) == len(have_set):
            for o in active:
                need = {(it["ingredient"], _recipe_target_state(it)) for it in menu[o["recipe_id"]]}
                if have_set == need:
                    return [ToolCall("plate", {"recipe_id": o["recipe_id"]})]

        # 3. Cook held cookable item on a free slot (frees hand)
        for h in unp:
            r = rules[h["ingredient"]]
            if r["appliance"] and h["state"] == r["cookable_from"] and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "cook"):
                if any(sl["appliance"] == r["appliance"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                    return [ToolCall("cook", {"ingredient": h["ingredient"]})]

        # 4. Chop held RAW cookable item (cookable_from == CHOPPED) immediately to feed appliances
        for h in unp:
            r = rules[h["ingredient"]]
            if (
                h["state"] == "RAW"
                and r["appliance"] is not None
                and r["cookable_from"] == "CHOPPED"
                and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop")
            ):
                return [ToolCall("chop", {"ingredient": h["ingredient"]})]

        rdy_all = sorted([sl for sl in dyn["slots"] if sl["status"] == "READY"], key=lambda sl: (sl["burn_tick"], sl["slot_id"]))

        # 5. Start unstarted cooks on free slots (unless imminent burn <= 4s)
        imminent_burn = bool(rdy_all and (rdy_all[0]["burn_tick"] - tick) <= 4)
        if dyn["free_hands"] > 0 and not imminent_burn:
            cands = []
            for o in active:
                prio = self._order_priority(static_ctx, dyn, o)
                for it in menu[o["recipe_id"]]:
                    ing = it["ingredient"]
                    if it["cook"] and _capped_allows_from_obs(static_ctx, dyn, ing, "cook") and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                        if any(sl["appliance"] == it["cook"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                            cands.append((prio, -rules[ing]["cook_time_s"], ing))
            if cands:
                cands.sort()
                return [ToolCall("collect", {"ingredient": cands[0][2]})]

        # 6. Greedy mode: pick up any ready item urgently without smart hand reservation
        if self.mode == "greedy":
            if rdy_all and dyn["free_hands"] > 0 and (rdy_all[0]["burn_tick"] - tick) <= 5:
                return [ToolCall("collect_cooked", {"ingredient": rdy_all[0]["ingredient"], "slot_id": rdy_all[0]["slot_id"]})]

        # 7. Select one compatible target assembly order (H2 fix: duplicate held ingredients cannot plate any recipe)
        target_o = None
        best_key = None
        no_dup_ings = len(unp) == len({h["ingredient"] for h in unp})
        for o in (active if no_dup_ings else []):
            rec = menu[o["recipe_id"]]
            need = {(it["ingredient"], _recipe_target_state(it)) for it in rec}
            if not all(
                (h["ingredient"], h["state"]) in need or (h["state"] == "RAW" and any(it["ingredient"] == h["ingredient"] for it in rec))
                for h in unp
            ):
                continue
            max_wait = 0
            possible = True
            for it in rec:
                if it["cook"] is None:
                    continue
                if any(h["ingredient"] == it["ingredient"] and h["state"] == "COOKED" for h in unp):
                    continue
                mjs = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and sl.get("ingredient") == it["ingredient"]]
                if not mjs:
                    possible = False
                    break
                max_wait = max(max_wait, max(0, min(sl["ready_tick"] for sl in mjs) - tick))
            if not possible:
                continue
            # Codex M4 fix: EDD prioritizes earliest deadline first; SmartOnline prioritizes readiness first
            if self.mode == "edd":
                key = (self._order_priority(static_ctx, dyn, o), 0 if max_wait == 0 else 1, max_wait)
            else:
                key = (0 if max_wait == 0 else 1, max_wait, self._order_priority(static_ctx, dyn, o))
            if best_key is None or key < best_key:
                best_key = key
                target_o = o

        if target_o is not None:
            rec = menu[target_o["recipe_id"]]
            missing_cooked = {
                it["ingredient"]
                for it in rec
                if it["cook"] and not any(h["ingredient"] == it["ingredient"] and h["state"] == "COOKED" for h in unp)
            }
            target_rdy = [sl for sl in rdy_all if sl.get("ingredient") in missing_cooked]
            # Rescue urgent target cooked item before chopping (M5 fix)
            if target_rdy and dyn["free_hands"] > 0 and (target_rdy[0]["burn_tick"] - tick) <= 5:
                return [ToolCall("collect_cooked", {"ingredient": target_rdy[0]["ingredient"], "slot_id": target_rdy[0]["slot_id"]})]
            # Chop any held RAW non-cookable item ONLY if target_o requires it chopped
            target_chop_noncook = {it["ingredient"] for it in rec if it["cook"] is None and it["chop"]}
            for h in unp:
                if h["state"] == "RAW" and h["ingredient"] in target_chop_noncook and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop"):
                    return [ToolCall("chop", {"ingredient": h["ingredient"]})]
            if target_rdy and dyn["free_hands"] > 0:
                return [ToolCall("collect_cooked", {"ingredient": target_rdy[0]["ingredient"], "slot_id": target_rdy[0]["slot_id"]})]
            # Collect non-cookables once all cooked items are within 8s of ready
            all_close = True
            for it in rec:
                if it["cook"] and not any(h["ingredient"] == it["ingredient"] and h["state"] == "COOKED" for h in unp):
                    mjs = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and sl.get("ingredient") == it["ingredient"]]
                    if not mjs or (min(sl["ready_tick"] for sl in mjs) - tick) > 8:
                        all_close = False
                        break
            if all_close:
                for it in rec:
                    if it["cook"] is None and not any(h["ingredient"] == it["ingredient"] for h in unp):
                        if dyn["free_hands"] > 0 and _capped_allows_from_obs(static_ctx, dyn, it["ingredient"], "collect"):
                            return [ToolCall("collect", {"ingredient": it["ingredient"]})]

        # 8. Rescue imminent burn if hand free
        if rdy_all and dyn["free_hands"] > 0 and (rdy_all[0]["burn_tick"] - tick) <= 3:
            return [ToolCall("collect_cooked", {"ingredient": rdy_all[0]["ingredient"], "slot_id": rdy_all[0]["slot_id"]})]

        # 8b. Discard deadweight/conflicting unplated items (H4 & L2 fixes)
        if unp and target_o is None:
            active_ings = {it["ingredient"] for o in active for it in menu[o["recipe_id"]]}
            for h in unp:
                if h["ingredient"] not in active_ings:
                    return [ToolCall("discard", {"item": h["ingredient"], "state": h["state"]})]
            # L2 fix: if items that cannot leave hands via `cook` (COOKED or non-cookable) already have
            # duplicate ingredients or cannot be a compatible subset of any active recipe, discard immediately!
            stuck = [h for h in unp if h["state"] == "COOKED" or rules[h["ingredient"]]["appliance"] is None]
            if stuck:
                stuck_has_dup = len(stuck) != len({h["ingredient"] for h in stuck})
                stuck_compatible = any(
                    all(
                        (h["ingredient"], h["state"]) in {(it["ingredient"], _recipe_target_state(it)) for it in menu[o["recipe_id"]]}
                        or (h["state"] == "RAW" and any(it["ingredient"] == h["ingredient"] for it in menu[o["recipe_id"]]))
                        for h in stuck
                    )
                    for o in active
                )
                if stuck_has_dup or not stuck_compatible:
                    top_ings = {it["ingredient"] for it in menu[active[0]["recipe_id"]]}
                    drop = next((h for h in stuck if h["ingredient"] not in top_ings), stuck[0])
                    return [ToolCall("discard", {"item": drop["ingredient"], "state": drop["state"]})]
            has_cooking = any(sl["status"] == "COOKING" and sl["ready_tick"] > tick for sl in dyn["slots"])
            # Free a hand immediately if hands are full (including to rescue READY items),
            # or break cross-order hand deadlock when nothing is cooking/ready.
            if dyn["free_hands"] == 0 or (not has_cooking and not rdy_all):
                return [ToolCall("discard", {"item": unp[0]["ingredient"], "state": unp[0]["state"]})]

        # 9. Wait for next ready event (cap blind wait to 15s early in episode so hidden orders are noticed without stalling)
        nxts = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        if rdy_all:
            nxts.append(max(tick + 1, rdy_all[0]["burn_tick"] - 2))
        if nxts:
            raw_wait = max(1, min(nxts) - tick)
            cap = 15 if tick < 90 else MAX_WAIT_SECONDS
            return [ToolCall("wait", {"seconds": min(cap, raw_wait)})]
        return [ToolCall("wait", {"seconds": 1})]


class GreedyOverlapPolicy(_PrioritizedOnlinePolicy):
    def __init__(self) -> None:
        super().__init__("policy:greedy_overlap", mode="greedy")


class EDDPolicy(_PrioritizedOnlinePolicy):
    def __init__(self) -> None:
        super().__init__("policy:edd", mode="edd")


class MinSlackPolicy(_PrioritizedOnlinePolicy):
    def __init__(self) -> None:
        super().__init__("policy:min_slack", mode="min_slack")


class SmartOnlinePolicy(_PrioritizedOnlinePolicy):
    def __init__(self) -> None:
        super().__init__("policy:smart_online", mode="smart")


class NaiveGreedyPolicy(ReferencePolicy):
    """v3.2-style naive greedy overlapper without burn-window or hand-collision foresight."""

    name = "policy:naive_greedy"

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = dyn["tick"]
        rules = static_ctx["ingredient_rules"]
        menu = static_ctx["menu"]
        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: (o["deadline_tick"], o["order_id"]),
        )
        if not active:
            return [ToolCall("wait", {"seconds": 10 if tick < 90 else 1})]
        for o in active:
            if any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"]):
                return [ToolCall("serve", {"order_id": o["order_id"]})]
        unp = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        have_set = {(h["ingredient"], h["state"]) for h in unp}
        if len(unp) == len(have_set):
            for o in active:
                need = {(it["ingredient"], _recipe_target_state(it)) for it in menu[o["recipe_id"]]}
                if have_set == need:
                    return [ToolCall("plate", {"recipe_id": o["recipe_id"]})]
        for h in unp:
            r = rules[h["ingredient"]]
            if r["appliance"] and h["state"] == r["cookable_from"] and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "cook"):
                if any(sl["appliance"] == r["appliance"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                    return [ToolCall("cook", {"ingredient": h["ingredient"]})]
        for h in unp:
            r = rules[h["ingredient"]]
            if h["state"] == "RAW" and r["appliance"] and r["cookable_from"] == "CHOPPED" and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop"):
                return [ToolCall("chop", {"ingredient": h["ingredient"]})]
        if dyn["free_hands"] > 0:
            for o in active:
                for it in menu[o["recipe_id"]]:
                    ing = it["ingredient"]
                    if it["cook"] and _capped_allows_from_obs(static_ctx, dyn, ing, "cook") and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                        if any(sl["appliance"] == it["cook"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                            return [ToolCall("collect", {"ingredient": ing})]
        tgt = active[0]
        rec = menu[tgt["recipe_id"]]
        for h in unp:
            if h["state"] == "RAW" and any(it["ingredient"] == h["ingredient"] and it["cook"] is None and it["chop"] for it in rec):
                if _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop"):
                    return [ToolCall("chop", {"ingredient": h["ingredient"]})]
        rdy = sorted([sl for sl in dyn["slots"] if sl["status"] == "READY"], key=lambda sl: (sl["burn_tick"], sl["slot_id"]))
        if dyn["free_hands"] > 0:
            for sl in rdy:
                if any(it["ingredient"] == sl["ingredient"] and it["cook"] for it in rec) and not any(
                    h["ingredient"] == sl["ingredient"] and h["state"] == "COOKED" for h in unp
                ):
                    return [ToolCall("collect_cooked", {"ingredient": sl["ingredient"], "slot_id": sl["slot_id"]})]
            for it in rec:
                if it["cook"] is None and not any(h["ingredient"] == it["ingredient"] for h in unp):
                    if _capped_allows_from_obs(static_ctx, dyn, it["ingredient"], "collect"):
                        return [ToolCall("collect", {"ingredient": it["ingredient"]})]
        if dyn["free_hands"] == 0 and unp:
            return [ToolCall("discard", {"item": unp[0]["ingredient"], "state": unp[0]["state"]})]
        cooking = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        if cooking:
            return [ToolCall("wait", {"seconds": min(MAX_WAIT_SECONDS, max(1, min(cooking) - tick))})]
        return [ToolCall("wait", {"seconds": 1})]


def run_online_pipelined_witness(
    instance: Any,
    *,
    max_actions: int = 160,
) -> dict[str, Any]:
    """Non-clairvoyant, slot-owned, burn-safe parallel pipelining witness (0 future peeking, 0 invalids, 0 burns)."""
    from .env import KitchenEnv
    from .schema import DUR_LONG, DUR_SHORT

    env = KitchenEnv(instance, early_stop=False, max_actions=max_actions, max_turns=max_actions)
    sctx = env.static_context()
    rules = sctx["ingredient_rules"]
    menu = sctx["menu"]

    slot_owner: dict[str, str] = {}
    hand_owner: str | None = None
    actions: list[ToolCall] = []
    serve_ticks: dict[str, int] = {}

    def _fail() -> dict[str, Any]:
        return {
            "ok": False,
            "clear": False,
            "served": env.served_count,
            "requested": len(instance.orders),
            "invalids": env.invalid_count,
            "burns": env.burn_count,
            "actions": tuple(actions),
            "serve_ticks": serve_ticks,
            "final_tick": env.tick,
        }

    def step(call: ToolCall) -> bool:
        nonlocal hand_owner
        if env.terminated or len(actions) >= max_actions:
            return False
        out = env.step_batch([call])
        if not out.actions:
            return False
        a = out.actions[0]
        actions.append(call)
        if a.status != "done" or env.burn_count > 0:
            return False
        if call.name == "serve":
            serve_ticks[call.arguments["order_id"]] = a.end_tick
        dyn_now = env.dynamic_state()
        for sl in dyn_now["slots"]:
            if sl["status"] == "FREE":
                slot_owner.pop(sl["slot_id"], None)
        if not any(h["kind"] == "ingredient" for h in dyn_now["hands"]):
            hand_owner = None
        return True

    def order_cooked_needed(dyn: dict[str, Any], o: dict[str, Any]) -> list[dict[str, Any]]:
        rec = menu[o["recipe_id"]]
        needed = [it for it in rec if it["cook"] is not None]
        if hand_owner == o["order_id"]:
            held_cooked = [h["ingredient"] for h in dyn["hands"] if h["kind"] == "ingredient" and h["state"] == "COOKED"]
            rem = []
            for it in needed:
                if it["ingredient"] in held_cooked:
                    held_cooked.remove(it["ingredient"])
                else:
                    rem.append(it)
            needed = rem
        owned = [
            sl["ingredient"]
            for sl in dyn["slots"]
            if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == o["order_id"]
        ]
        rem2 = []
        for it in needed:
            if it["ingredient"] in owned:
                owned.remove(it["ingredient"])
            else:
                rem2.append(it)
        return rem2

    def order_noncook_needed(dyn: dict[str, Any], o: dict[str, Any]) -> list[dict[str, Any]]:
        rec = menu[o["recipe_id"]]
        needed = [it for it in rec if it["cook"] is None]
        if hand_owner != o["order_id"]:
            return needed
        held = [(h["ingredient"], h["state"]) for h in dyn["hands"] if h["kind"] == "ingredient"]
        rem = []
        for it in needed:
            st = _recipe_target_state(it)
            if (it["ingredient"], st) in held:
                held.remove((it["ingredient"], st))
            else:
                rem.append(it)
        return rem

    def free_slot_for(dyn: dict[str, Any], app: str) -> str | None:
        for sl in dyn["slots"]:
            if sl["appliance"] == app and sl["status"] == "FREE":
                return sl["slot_id"]
        return None

    def prep_time_to_cook(ing: str) -> int:
        r = rules[ing]
        return DUR_SHORT + (DUR_LONG if r["cookable_from"] == "CHOPPED" else 0) + DUR_SHORT

    def focus_finish_est(dyn: dict[str, Any], focus: dict[str, Any]) -> int:
        tick = dyn["tick"]
        owned_slots = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == focus["order_id"]]
        unstarted = order_cooked_needed(dyn, focus)
        max_rdy = tick
        for sl in owned_slots:
            if sl["status"] == "COOKING":
                max_rdy = max(max_rdy, sl["ready_tick"])
        t_cur = tick
        for it in unstarted:
            pt = prep_time_to_cook(it["ingredient"])
            t_cur += pt
            max_rdy = max(max_rdy, t_cur + rules[it["ingredient"]]["cook_time_s"])
        n_pick = len(owned_slots) + len(unstarted)
        noncook = order_noncook_needed(dyn, focus)
        nc_time = sum(DUR_SHORT + (DUR_LONG if it["chop"] else 0) for it in noncook)
        return max(tick, max_rdy) + n_pick * DUR_SHORT + nc_time + DUR_LONG + 2

    def earliest_burn_any(dyn: dict[str, Any]) -> int:
        bs = [sl["burn_tick"] for sl in dyn["slots"] if sl["status"] != "FREE" and sl.get("burn_tick") is not None]
        return min(bs) if bs else 10**9

    def start_cook(dyn: dict[str, Any], o: dict[str, Any], ing: str) -> bool:
        r = rules[ing]
        sid = free_slot_for(dyn, r["appliance"])
        if sid is None:
            return False
        if not step(ToolCall("collect", {"ingredient": ing})):
            return False
        if r["cookable_from"] == "CHOPPED":
            if not step(ToolCall("chop", {"ingredient": ing})):
                return False
        if not step(ToolCall("cook", {"ingredient": ing, "slot_id": sid})):
            return False
        slot_owner[sid] = o["order_id"]
        return True

    while not env.terminated and len(actions) < max_actions:
        dyn = env.dynamic_state()
        tick = dyn["tick"]
        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: (o["deadline_tick"], o["arrival_tick"], o["order_id"]),
        )

        # 1. Serve held plated dish immediately
        served_now = False
        for o in active:
            if any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"]):
                if not step(ToolCall("serve", {"order_id": o["order_id"]})):
                    return _fail()
                served_now = True
                break
        if served_now:
            continue

        if not active:
            if not step(ToolCall("wait", {"seconds": 1})):
                break
            continue

        # 2. Choose focus order (preserve hand_owner; else earliest burning slot; else earliest deadline)
        active_map = {o["order_id"]: o for o in active}
        if hand_owner in active_map:
            focus = active_map[hand_owner]
        else:
            def fkey(o: dict[str, Any]) -> tuple[int, int, int, str]:
                bs = [sl["burn_tick"] for sl in dyn["slots"] if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == o["order_id"]]
                if bs:
                    return (0, min(bs), o["deadline_tick"], o["order_id"])
                return (1, o["deadline_tick"], o["arrival_tick"], o["order_id"])
            focus = min(active, key=fkey)

        unp = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        have_set = {(h["ingredient"], h["state"]) for h in unp}

        # 3. Plate focus if exact match held
        if hand_owner == focus["order_id"] and len(unp) == len(have_set):
            need_set = {(it["ingredient"], _recipe_target_state(it)) for it in menu[focus["recipe_id"]]}
            if have_set == need_set:
                if not step(ToolCall("plate", {"recipe_id": focus["recipe_id"]})):
                    return _fail()
                continue

        # 4. Lift READY item owned by focus
        focus_rdy = sorted(
            [sl for sl in dyn["slots"] if sl["status"] == "READY" and slot_owner.get(sl["slot_id"]) == focus["order_id"]],
            key=lambda sl: (sl["burn_tick"], sl["slot_id"]),
        )
        if focus_rdy and dyn["free_hands"] > 0:
            hand_owner = focus["order_id"]
            if not step(ToolCall("collect_cooked", {"ingredient": focus_rdy[0]["ingredient"], "slot_id": focus_rdy[0]["slot_id"]})):
                return _fail()
            continue

        # 5. Start cooking focus's unstarted items (longest cook_time first) if burn-safe
        min_burn = earliest_burn_any(dyn)
        focus_to_cook = sorted(order_cooked_needed(dyn, focus), key=lambda it: -rules[it["ingredient"]]["cook_time_s"])
        started = False
        if dyn["free_hands"] > 0:
            for it in focus_to_cook:
                ing = it["ingredient"]
                pt = prep_time_to_cook(ing)
                if free_slot_for(dyn, it["cook"]) is not None and tick + pt + 1 < min_burn:
                    if not start_cook(dyn, focus, ing):
                        return _fail()
                    started = True
                    break
        if started:
            continue

        # 6. Pre-start cooking OTHER active orders on free slots ONLY when burn_tick falls safely after focus clears hands
        if not unp and dyn["free_hands"] > 0:
            f_fin = focus_finish_est(dyn, focus)
            for other in active:
                if other["order_id"] == focus["order_id"]:
                    continue
                other_to_cook = sorted(order_cooked_needed(dyn, other), key=lambda it: -rules[it["ingredient"]]["cook_time_s"])
                for it in other_to_cook:
                    ing = it["ingredient"]
                    pt = prep_time_to_cook(ing)
                    r = rules[ing]
                    if free_slot_for(dyn, it["cook"]) is None or tick + pt + 1 >= min_burn:
                        continue
                    est_burn = tick + pt + r["cook_time_s"] + r["burn_window_s"]
                    if est_burn >= f_fin + 3:
                        if not start_cook(dyn, other, ing):
                            return _fail()
                        started = True
                        break
                if started:
                    break
        if started:
            continue

        # 7. Prep non-cooked items for focus once its cooked items are all started
        if not focus_to_cook:
            chopped_now = False
            for h in unp:
                if h["state"] == "RAW" and any(
                    it["ingredient"] == h["ingredient"] and it["cook"] is None and it["chop"]
                    for it in menu[focus["recipe_id"]]
                ):
                    if tick + DUR_LONG + 1 < min_burn:
                        if not step(ToolCall("chop", {"ingredient": h["ingredient"]})):
                            return _fail()
                        chopped_now = True
                        break
            if chopped_now:
                continue
            nc_need = order_noncook_needed(dyn, focus)
            if nc_need and dyn["free_hands"] > 0:
                it = nc_need[0]
                cost = DUR_SHORT + (DUR_LONG if it["chop"] else 0)
                if tick + cost + 1 < min_burn:
                    hand_owner = focus["order_id"]
                    if not step(ToolCall("collect", {"ingredient": it["ingredient"]})):
                        return _fail()
                    continue

        # 8. Wait precisely to next relevant event (focus ready, pipeline launch window, or burn guard)
        focus_cooking = [
            sl["ready_tick"]
            for sl in dyn["slots"]
            if sl["status"] == "COOKING" and slot_owner.get(sl["slot_id"]) == focus["order_id"] and sl["ready_tick"] > tick
        ]
        all_cooking = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        if focus_cooking:
            target_t = min(focus_cooking)
            if not unp and dyn["free_hands"] > 0:
                f_fin = focus_finish_est(dyn, focus)
                for other in active:
                    if other["order_id"] == focus["order_id"]:
                        continue
                    for it in order_cooked_needed(dyn, other):
                        if free_slot_for(dyn, it["cook"]) is not None:
                            r = rules[it["ingredient"]]
                            pt = prep_time_to_cook(it["ingredient"])
                            launch_t = (f_fin + 3) - (pt + r["cook_time_s"] + r["burn_window_s"])
                            if tick < launch_t < target_t:
                                target_t = launch_t
            dt = max(1, min(MAX_WAIT_SECONDS, target_t - tick))
            if tick + dt >= min_burn:
                dt = max(1, min_burn - tick - 1)
            if not step(ToolCall("wait", {"seconds": dt})):
                return _fail()
        elif all_cooking:
            dt = max(1, min(MAX_WAIT_SECONDS, min(all_cooking) - tick))
            if tick + dt >= min_burn:
                dt = max(1, min_burn - tick - 1)
            if not step(ToolCall("wait", {"seconds": dt})):
                return _fail()
        else:
            if not step(ToolCall("wait", {"seconds": 1})):
                return _fail()

    ok = env.full_clear and env.invalid_count == 0 and env.burn_count == 0 and len(serve_ticks) == len(instance.orders)
    return {
        "ok": ok,
        "clear": env.full_clear,
        "served": env.served_count,
        "requested": len(instance.orders),
        "invalids": env.invalid_count,
        "burns": env.burn_count,
        "actions": tuple(actions),
        "serve_ticks": serve_ticks,
        "final_tick": env.tick,
    }


class OfflineWitnessPolicy(ReferencePolicy):
    """Information-advantaged offline clairvoyant witness replayer (handles mid-batch interrupts safely: H6 fix)."""

    name = "policy:offline_witness_clairvoyant"
    clairvoyant = True

    def __init__(self, witness_batches: list[list[ToolCall]]) -> None:
        self._actions: list[ToolCall] = [c for b in witness_batches for c in b]
        self._cursor = 0
        self._last_sent_turn: int | None = None

    def reset(self) -> None:
        self._cursor = 0
        self._last_sent_turn = None

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        lt = dyn.get("last_turn")
        if lt is not None and lt.get("turn") != self._last_sent_turn:
            done_cnt = sum(1 for c in lt.get("calls", []) if c.get("status") == "done")
            self._cursor += done_cnt
            self._last_sent_turn = lt.get("turn")

        if self._cursor >= len(self._actions):
            return [ToolCall("wait", {"seconds": 1})]

        # Emit up to MAX_BATCH_CALLS actions from self._cursor, stopping right after any wait
        batch: list[ToolCall] = []
        i = self._cursor
        while i < len(self._actions) and len(batch) < MAX_BATCH_CALLS:
            c = self._actions[i]
            batch.append(c)
            i += 1
            if c.name == "wait":
                break
        return batch


def make_online_policy(name: str) -> ReferencePolicy:
    mapping = {
        "sequential": SequentialPolicy,
        "naive_greedy": NaiveGreedyPolicy,
        "greedy_overlap": GreedyOverlapPolicy,
        "edd": EDDPolicy,
        "min_slack": MinSlackPolicy,
        "smart_online": SmartOnlinePolicy,
    }
    key = name.replace("policy:", "")
    if key not in mapping:
        raise ValueError(f"Unknown online policy {name!r}; available: {sorted(mapping)}")
    return mapping[key]()
