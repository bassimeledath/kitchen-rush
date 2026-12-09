"""Online no-lookahead reference policies and clearly labeled offline clairvoyant witness policy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .schema import MAX_BATCH_CALLS, MAX_WAIT_SECONDS, ToolCall


def _idle_wait_batch(dyn: dict[str, Any]) -> list[ToolCall]:
    """Bounded 1s-wait batch while waiting for pending arrivals so order_arrived interrupts immediately."""
    if dyn.get("more_orders_pending"):
        return [ToolCall("wait", {"seconds": 1}) for _ in range(MAX_BATCH_CALLS)]
    return [ToolCall("wait", {"seconds": 1})]


def _has_free_hand(dyn: dict[str, Any]) -> bool:
    fh = dyn.get("free_hands")
    return fh is None or fh > 0


def _hands_full(dyn: dict[str, Any]) -> bool:
    fh = dyn.get("free_hands")
    return fh is not None and fh <= 0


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
            return _idle_wait_batch(dyn)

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
            if not already and _has_free_hand(dyn) and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                if any(sl["appliance"] == it["cook"] and sl["status"] == "FREE" for sl in dyn["slots"]):
                    return [ToolCall("collect", {"ingredient": ing})]

        # Collect non-cook items for target order
        for it in rec:
            if it["cook"] is None:
                ing = it["ingredient"]
                if not any(h["ingredient"] == ing for h in unp) and _has_free_hand(dyn) and _capped_allows_from_obs(static_ctx, dyn, ing, "collect"):
                    return [ToolCall("collect", {"ingredient": ing})]

        # Pick up READY items
        rdy = sorted([sl for sl in dyn["slots"] if sl["status"] == "READY"], key=lambda sl: (sl["burn_tick"], sl["slot_id"]))
        if rdy and _has_free_hand(dyn):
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
            return _idle_wait_batch(dyn)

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
        if _has_free_hand(dyn) and not imminent_burn:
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
            if rdy_all and _has_free_hand(dyn) and (rdy_all[0]["burn_tick"] - tick) <= 5:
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
            if target_rdy and _has_free_hand(dyn) and (target_rdy[0]["burn_tick"] - tick) <= 5:
                return [ToolCall("collect_cooked", {"ingredient": target_rdy[0]["ingredient"], "slot_id": target_rdy[0]["slot_id"]})]
            # Chop any held RAW non-cookable item ONLY if target_o requires it chopped
            target_chop_noncook = {it["ingredient"] for it in rec if it["cook"] is None and it["chop"]}
            for h in unp:
                if h["state"] == "RAW" and h["ingredient"] in target_chop_noncook and _capped_allows_from_obs(static_ctx, dyn, h["ingredient"], "chop"):
                    return [ToolCall("chop", {"ingredient": h["ingredient"]})]
            if target_rdy and _has_free_hand(dyn):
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
                        if _has_free_hand(dyn) and _capped_allows_from_obs(static_ctx, dyn, it["ingredient"], "collect"):
                            return [ToolCall("collect", {"ingredient": it["ingredient"]})]

        # 8. Rescue imminent burn if hand free
        if rdy_all and _has_free_hand(dyn) and (rdy_all[0]["burn_tick"] - tick) <= 3:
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
            if _hands_full(dyn) or (not has_cooking and not rdy_all):
                return [ToolCall("discard", {"item": unp[0]["ingredient"], "state": unp[0]["state"]})]

        # 9. Wait for next ready event (cap blind wait while more_orders_pending so hidden arrivals are noticed without stalling)
        nxts = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        if rdy_all:
            nxts.append(max(tick + 1, rdy_all[0]["burn_tick"] - 2))
        if nxts:
            raw_wait = max(1, min(nxts) - tick)
            cap = 10 if dyn.get("more_orders_pending") else MAX_WAIT_SECONDS
            return [ToolCall("wait", {"seconds": min(cap, raw_wait)})]
        return _idle_wait_batch(dyn)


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


def _min_order_time_from_obs(rec: list[dict[str, Any]], rules: dict[str, Any]) -> int:
    """Lower bound on ticks needed to complete an order from scratch with infinite slots."""
    from .schema import DUR_LONG, DUR_SHORT

    cooked = [it for it in rec if it["cook"] is not None]
    noncook = [it for it in rec if it["cook"] is None]
    t_prep = 0
    max_ready = 0
    for it in sorted(cooked, key=lambda x: -rules[x["ingredient"]]["cook_time_s"]):
        r = rules[it["ingredient"]]
        t_prep += DUR_SHORT + (DUR_LONG if r["cookable_from"] == "CHOPPED" else 0) + DUR_SHORT
        max_ready = max(max_ready, t_prep + r["cook_time_s"])
    nc_t = sum(DUR_SHORT + (DUR_LONG if it["chop"] else 0) for it in noncook)
    return max(max_ready, t_prep + nc_t) + len(cooked) * DUR_SHORT + DUR_LONG + DUR_SHORT


class SmartTriagePolicy(_PrioritizedOnlinePolicy):
    """Cherry-picking online policy: abandons tight/unfeasible orders to maximize served/N on feasible ones."""

    def __init__(self) -> None:
        super().__init__("policy:smart_triage", mode="smart")

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = dyn["tick"]
        menu = static_ctx["menu"]
        rules = static_ctx["ingredient_rules"]
        active = [o for o in dyn["orders"] if o["status"] == "ACTIVE"]
        if len(active) > 1:
            feasible = []
            for o in active:
                rem = o["deadline_tick"] - tick
                rec_ings = {it["ingredient"] for it in menu[o["recipe_id"]] if it["cook"] is not None}
                in_flight = any(
                    sl["status"] != "FREE" and sl.get("ingredient") in rec_ings for sl in dyn["slots"]
                ) or any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"])
                lb = _min_order_time_from_obs(menu[o["recipe_id"]], rules)
                if in_flight or rem >= lb + 4:
                    feasible.append(o)
            if feasible and len(feasible) < len(active):
                keep_ids = {o["order_id"] for o in feasible}
                dyn = dict(dyn)
                dyn["orders"] = [
                    o if (o["status"] != "ACTIVE" or o["order_id"] in keep_ids) else dict(o, status="SKIPPED")
                    for o in dyn["orders"]
                ]
        return super().choose(static_ctx, dyn)

    def _order_priority(self, static_ctx: dict[str, Any], dyn: dict[str, Any], o: dict[str, Any]) -> tuple[int, int, str]:
        tick = dyn["tick"]
        lb = _min_order_time_from_obs(static_ctx["menu"][o["recipe_id"]], static_ctx["ingredient_rules"])
        slack = (o["deadline_tick"] - tick) - lb
        tier = 0 if slack >= 8 else (1 if slack >= 2 else 2)
        return (tier, o["deadline_tick"], o["order_id"])


class NaiveGreedyPolicy(ReferencePolicy):
    """v3.2-style naive greedy overlapper without burn-window or hand-collision foresight."""

    name = "policy:naive_greedy"

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = dyn["tick"]
        rules = static_ctx["ingredient_rules"]
        menu = static_ctx["menu"]
        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: (
                int(o["deadline_tick"]),
                int(o["arrival_tick"]),
                int(o["order_id"][1:]) if o["order_id"][1:].isdigit() else 0,
                o["order_id"],
            ),
        )
        if not active:
            return _idle_wait_batch(dyn)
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
        if _has_free_hand(dyn):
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
        if _has_free_hand(dyn):
            for sl in rdy:
                if any(it["ingredient"] == sl["ingredient"] and it["cook"] for it in rec) and not any(
                    h["ingredient"] == sl["ingredient"] and h["state"] == "COOKED" for h in unp
                ):
                    return [ToolCall("collect_cooked", {"ingredient": sl["ingredient"], "slot_id": sl["slot_id"]})]
            for it in rec:
                if it["cook"] is None and not any(h["ingredient"] == it["ingredient"] for h in unp):
                    if _capped_allows_from_obs(static_ctx, dyn, it["ingredient"], "collect"):
                        return [ToolCall("collect", {"ingredient": it["ingredient"]})]
        if _hands_full(dyn) and unp:
            return [ToolCall("discard", {"item": unp[0]["ingredient"], "state": unp[0]["state"]})]
        cooking = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        if cooking:
            return [ToolCall("wait", {"seconds": min(MAX_WAIT_SECONDS, max(1, min(cooking) - tick))})]
        if unp:
            rec_ings = {it["ingredient"] for it in rec}
            extra = next((h for h in unp if h["ingredient"] not in rec_ings), None)
            if extra is not None:
                return [ToolCall("discard", {"item": extra["ingredient"], "state": extra["state"]})]
        return [ToolCall("wait", {"seconds": 1})]


def run_online_pipelined_witness(
    instance: Any,
    *,
    max_actions: int | None = None,
    clear_pad: int = 2,
    burn_safety: int = 1,
    max_cohort_wait: int = 12,
) -> dict[str, Any]:
    """Unthrottled v3.2-style full-slot online pipelining witness with cohort burst-start
    and exact first_touch tracking (non-clairvoyant, 0 invalids, 0 burns).

    Packs all free appliance slots across active orders in serve-order sequence with precise
    earliest-launch wakeups, while ensuring no order's 1st cooked item starts if another cooked
    item of the same order must wait > max_cohort_wait seconds for a slot (preventing artificial
    queue-backlog window inflation).
    """
    from .env import KitchenEnv
    from .schema import DUR_LONG, DUR_SHORT, max_actions_for_n

    act_cap = int(max_actions) if max_actions is not None else max_actions_for_n(len(instance.orders))
    env = KitchenEnv(instance, early_stop=False, max_actions=act_cap, max_turns=act_cap)
    sctx = env.static_context()
    rules = sctx["ingredient_rules"]
    menu = sctx["menu"]

    slot_owner: dict[str, str] = {}
    hand_owner: str | None = None
    actions: list[ToolCall] = []
    serve_ticks: dict[str, int] = {}
    first_touch: dict[str, int] = {}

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
            "first_touch": first_touch,
            "final_tick": env.tick,
        }

    def step(call: ToolCall, oid_hint: str | None = None) -> bool:
        nonlocal hand_owner
        if env.terminated or len(actions) >= act_cap:
            return False
        t_start = env.tick
        if oid_hint is not None and oid_hint not in first_touch:
            first_touch[oid_hint] = t_start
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
        rem2.sort(key=lambda it: -rules[it["ingredient"]]["cook_time_s"])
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

    def prep_cost(ing: str) -> int:
        r = rules[ing]
        return DUR_SHORT + (DUR_LONG if r["cookable_from"] == "CHOPPED" else 0) + DUR_SHORT

    def estimate_order_finish(dyn: dict[str, Any], o: dict[str, Any], t_after_prev: int) -> int:
        tick = dyn["tick"]
        owned = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == o["order_id"]]
        unstarted = order_cooked_needed(dyn, o)
        t_ready = max([tick] + [sl["ready_tick"] for sl in owned if sl["status"] == "COOKING"])
        t_cur = tick
        for it in unstarted:
            t_cur += prep_cost(it["ingredient"])
            t_ready = max(t_ready, t_cur + rules[it["ingredient"]]["cook_time_s"])
        nc = order_noncook_needed(dyn, o)
        nc_cost = sum(DUR_SHORT + (DUR_LONG if it["chop"] else 0) for it in nc)
        pick_cost = len(owned) * DUR_SHORT
        start_clear = max(t_after_prev, t_ready)
        return start_clear + pick_cost + nc_cost + DUR_LONG + DUR_SHORT + clear_pad

    def cohort_ready_for_first_start(dyn: dict[str, Any], cand: dict[str, Any]) -> tuple[bool, int]:
        tick = dyn["tick"]
        need = order_cooked_needed(dyn, cand)
        if len(need) <= 1:
            return True, tick
        req_by_app: dict[str, int] = {}
        for it in need:
            app = it["cook"]
            req_by_app[app] = req_by_app.get(app, 0) + 1
        worst_wait_tick = tick
        for app, cnt in req_by_app.items():
            avail = sorted(
                tick if sl["status"] == "FREE" else max(tick, sl["ready_tick"])
                for sl in dyn["slots"]
                if sl["appliance"] == app
            )
            if len(avail) < cnt:
                continue
            nth_avail = avail[cnt - 1]
            if nth_avail > tick + max_cohort_wait:
                worst_wait_tick = max(worst_wait_tick, nth_avail - max_cohort_wait)
        if worst_wait_tick > tick:
            return False, worst_wait_tick
        return True, tick

    def can_start_cook(
        dyn: dict[str, Any],
        cand: dict[str, Any],
        it: dict[str, Any],
        ordered: list[dict[str, Any]],
    ) -> tuple[bool, int]:
        if _hands_full(dyn) or free_slot_for(dyn, it["cook"]) is None:
            return False, 10**9
        tick = dyn["tick"]
        ing = it["ingredient"]
        pc = prep_cost(ing)
        r = rules[ing]

        for sl in dyn["slots"]:
            if sl["status"] != "FREE" and tick + pc + burn_safety >= sl["burn_tick"]:
                return False, 10**9

        cand_slots = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == cand["order_id"]]
        if not cand_slots and cand["order_id"] != ordered[0]["order_id"]:
            c_ok, c_t = cohort_ready_for_first_start(dyn, cand)
            if not c_ok:
                return False, c_t

        t_prev_done = tick
        for o in ordered:
            if o["order_id"] == cand["order_id"]:
                break
            if order_cooked_needed(dyn, o):
                return False, 10**9
            t_prev_done = estimate_order_finish(dyn, o, t_prev_done)

        target_burn_min = 0 if cand["order_id"] == ordered[0]["order_id"] else t_prev_done + burn_safety
        for sl in cand_slots:
            if cand["order_id"] != ordered[0]["order_id"]:
                target_burn_min = max(target_burn_min, sl["ready_tick"] + 2)

        new_burn = tick + pc + r["cook_time_s"] + r["burn_window_s"]
        if new_burn >= target_burn_min:
            return True, tick
        earliest_launch = target_burn_min - (pc + r["cook_time_s"] + r["burn_window_s"])
        return False, max(tick + 1, earliest_launch)

    def start_cook(dyn: dict[str, Any], o: dict[str, Any], ing: str) -> bool:
        r = rules[ing]
        sid = free_slot_for(dyn, r["appliance"])
        if sid is None:
            return False
        oid = o["order_id"]
        if not step(ToolCall("collect", {"ingredient": ing}), oid_hint=oid):
            return False
        if r["cookable_from"] == "CHOPPED":
            if not step(ToolCall("chop", {"ingredient": ing}), oid_hint=oid):
                return False
        if not step(ToolCall("cook", {"ingredient": ing, "slot_id": sid}), oid_hint=oid):
            return False
        slot_owner[sid] = oid
        return True

    while not env.terminated and len(actions) < act_cap:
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
                if not step(ToolCall("serve", {"order_id": o["order_id"]}), oid_hint=o["order_id"]):
                    return _fail()
                served_now = True
                break
        if served_now:
            continue

        if not active:
            if not step(ToolCall("wait", {"seconds": 1})):
                break
            continue

        # 2. Serve-order sequence (hand_owner first, then earliest burning slot, then deadline/arrival)
        def okey(o: dict[str, Any]) -> tuple[int, int, int, int, str]:
            is_ho = 0 if o["order_id"] == hand_owner else 1
            bs = [sl["burn_tick"] for sl in dyn["slots"] if sl["status"] != "FREE" and slot_owner.get(sl["slot_id"]) == o["order_id"]]
            if bs:
                return (is_ho, 0, min(bs), o["deadline_tick"], o["order_id"])
            return (is_ho, 1, 10**9, o["deadline_tick"], o["order_id"])

        ordered = sorted(active, key=okey)
        focus = ordered[0]
        unp = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        have_set = {(h["ingredient"], h["state"]) for h in unp}

        # 3. Plate focus if exact match held
        if hand_owner == focus["order_id"] and len(unp) == len(have_set):
            need_set = {(it["ingredient"], _recipe_target_state(it)) for it in menu[focus["recipe_id"]]}
            if have_set == need_set:
                if not step(ToolCall("plate", {"recipe_id": focus["recipe_id"]}), oid_hint=focus["order_id"]):
                    return _fail()
                continue

        # 4. Lift READY item owned by focus immediately
        focus_rdy = sorted(
            [sl for sl in dyn["slots"] if sl["status"] == "READY" and slot_owner.get(sl["slot_id"]) == focus["order_id"]],
            key=lambda sl: (sl["burn_tick"], sl["slot_id"]),
        )
        if focus_rdy and _has_free_hand(dyn):
            hand_owner = focus["order_id"]
            if not step(ToolCall("collect_cooked", {"ingredient": focus_rdy[0]["ingredient"], "slot_id": focus_rdy[0]["slot_id"]}), oid_hint=focus["order_id"]):
                return _fail()
            continue

        # 5. Unthrottled full-slot packing across ordered active orders
        launched = False
        next_launch = 10**9
        if _has_free_hand(dyn):
            for cand in ordered:
                for it in order_cooked_needed(dyn, cand):
                    ok_now, lt = can_start_cook(dyn, cand, it, ordered)
                    if ok_now:
                        if not start_cook(dyn, cand, it["ingredient"]):
                            return _fail()
                        launched = True
                        break
                    elif lt < next_launch:
                        next_launch = lt
                if launched:
                    break
        if launched:
            continue

        # 6. Prep non-cooked items for focus once its cooked items are all started
        min_burn = min((sl["burn_tick"] for sl in dyn["slots"] if sl["status"] != "FREE"), default=10**9)
        if not order_cooked_needed(dyn, focus):
            chopped_now = False
            for h in unp:
                if h["state"] == "RAW" and any(
                    it["ingredient"] == h["ingredient"] and it["cook"] is None and it["chop"]
                    for it in menu[focus["recipe_id"]]
                ):
                    if tick + DUR_LONG + 1 < min_burn:
                        if not step(ToolCall("chop", {"ingredient": h["ingredient"]}), oid_hint=focus["order_id"]):
                            return _fail()
                        chopped_now = True
                        break
            if chopped_now:
                continue
            nc_need = order_noncook_needed(dyn, focus)
            if nc_need and _has_free_hand(dyn):
                it = nc_need[0]
                cost = DUR_SHORT + (DUR_LONG if it["chop"] else 0)
                if tick + cost + 1 < min_burn:
                    hand_owner = focus["order_id"]
                    if not step(ToolCall("collect", {"ingredient": it["ingredient"]}), oid_hint=focus["order_id"]):
                        return _fail()
                    continue

        # 7. Wait precisely to earliest of: focus ready_tick, next_launch wakeup, or burn guard
        focus_cooking = [
            sl["ready_tick"]
            for sl in dyn["slots"]
            if sl["status"] == "COOKING" and slot_owner.get(sl["slot_id"]) == focus["order_id"] and sl["ready_tick"] > tick
        ]
        all_cooking = [sl["ready_tick"] for sl in dyn["slots"] if sl["status"] == "COOKING" and sl["ready_tick"] > tick]
        cands_t = []
        if focus_cooking:
            cands_t.append(min(focus_cooking))
        elif all_cooking:
            cands_t.append(min(all_cooking))
        if tick < next_launch < 10**9:
            cands_t.append(next_launch)
        if cands_t:
            target_t = min(cands_t)
            dt = max(1, min(MAX_WAIT_SECONDS, target_t - tick))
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
        "first_touch": first_touch,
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


class BoundedWIPOraclePolicy(ReferencePolicy):
    """Exact CP-SAT concurrency-bounded offline oracle capped at `max_wip` in-flight orders.

    Designed to measure monotonically increasing concurrency across levels with zero heuristic
    burn/deadlock noise: replays timestamped CP-SAT actions cleanly through KitchenEnv,
    automatically re-synchronizing across mid-wait `order_arrived` and `order_expired` interrupts.
    """

    clairvoyant = True

    def __init__(
        self,
        instance: Any,
        *,
        max_wip: int = 2,
        time_limit_s: float = 3.0,
        solver_seed: int = 42,
    ) -> None:
        if int(max_wip) < 1:
            raise ValueError(f"max_wip must be >= 1, got {max_wip!r}")
        self.instance = instance
        self.max_wip = int(max_wip)
        self.name = f"policy:oracle_wip_{self.max_wip}"
        self._time_limit_s = float(time_limit_s)
        self._solver_seed = int(solver_seed)
        self._schedule: tuple[tuple[int, int, ToolCall], ...] | None = None
        self._cursor = 0
        self._last_sent_turn: int | None = None
        self._sent_non_wait = False

    def _ensure_solved(self) -> tuple[tuple[int, int, ToolCall], ...]:
        if self._schedule is None:
            from .exact_solver import solve_bounded_wip_oracle

            res = solve_bounded_wip_oracle(
                self.instance,
                self.max_wip,
                time_limit_s=self._time_limit_s,
                solver_seed=self._solver_seed,
            )
            self._schedule = tuple(res["schedule"])
        return self._schedule

    def reset(self) -> None:
        self._cursor = 0
        self._last_sent_turn = None
        self._sent_non_wait = False

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        sched = self._ensure_solved()
        lt = dyn.get("last_turn")
        if lt is not None and lt.get("turn") != self._last_sent_turn:
            self._last_sent_turn = lt.get("turn")
            if self._sent_non_wait:
                done_non_wait = sum(
                    1 for c in lt.get("calls", []) if c.get("status") == "done" and c.get("name") != "wait"
                )
                self._cursor += done_non_wait
                self._sent_non_wait = False

        if self._cursor >= len(sched):
            self._sent_non_wait = False
            return [ToolCall("wait", {"seconds": MAX_WAIT_SECONDS})]

        cur_tick = int(dyn["tick"])
        next_start, _, next_call = sched[self._cursor]
        if cur_tick < next_start:
            self._sent_non_wait = False
            return [ToolCall("wait", {"seconds": min(MAX_WAIT_SECONDS, next_start - cur_tick)})]

        self._sent_non_wait = True
        return [next_call]


class OnlineMPCPolicy(ReferencePolicy):
    """Non-clairvoyant Receding-Horizon Online CP-SAT planner (frontier LLM proxy).

    - Sees ONLY `static_ctx` and current `dyn` (zero lookahead on PENDING orders).
    - Re-plans whenever `ACTIVE` orders change (new arrival or expiry) or current plan empties.
    - Models exact in-flight slots, held ingredients, burn windows, PLATE_EXTRA, and MAX_HANDS.
    """

    name = "policy:online_mpc"
    clairvoyant = False

    def __init__(self, *, time_limit_s: float = 1.0, solver_seed: int = 42) -> None:
        self._time_limit_s = float(time_limit_s)
        self._solver_seed = int(solver_seed)
        self._plan: list[tuple[int, ToolCall]] = []
        self._last_active_ids: tuple[str, ...] = ()

    def reset(self) -> None:
        self._plan = []
        self._last_active_ids = ()

    def _solve_horizon(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[tuple[int, ToolCall]]:
        from ortools.sat.python import cp_model
        from .schema import APPLIANCES, DUR_LONG, DUR_SHORT, MAX_HANDS

        T0 = int(dyn["tick"])
        rules = static_ctx["ingredient_rules"]
        menu = static_ctx["menu"]
        capacities = static_ctx["appliance_slots"]

        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: (int(o["arrival_tick"]), int(o["order_id"][1:]) if o["order_id"][1:].isdigit() else 0, o["order_id"]),
        )
        if not active:
            return []

        raw_horizon = max(int(o["deadline_tick"]) for o in active) + 2
        if raw_horizon <= T0:
            return []
        est_max_dur = (
            sum(
                sum(
                    int(rules[it["ingredient"]]["cook_time_s"])
                    + int(rules[it["ingredient"]]["burn_window_s"])
                    + 20
                    for it in menu[o["recipe_id"]]
                )
                + 20
                for o in active
            )
            + 60
        )
        horizon = T0 + max(180, est_max_dur)

        unp_held = [h for h in dyn["hands"] if h["kind"] == "ingredient"]
        busy_slots = [sl for sl in dyn["slots"] if sl["status"] != "FREE" and int(sl["burn_tick"]) > T0]

        model = cp_model.CpModel()
        nodes: list[tuple[Any, Any, int, int, ToolCall, Any]] = []
        chef_ivs = []
        cook_ivs: dict[str, list[Any]] = {app: [] for app in APPLIANCES}
        hand_ivs: list[tuple[int, Any, bool, Any]] = []

        served_b = [model.NewBoolVar(f"srv_{oi}") for oi in range(len(active))]
        ord_plate_node: dict[int, tuple[Any, Any]] = {}
        ord_serve_node: dict[int, tuple[Any, Any]] = {}

        slot_used_vars: dict[int, list[Any]] = {si: [] for si in range(len(busy_slots))}
        held_used_vars: dict[int, list[Any]] = {hi: [] for hi in range(len(unp_held))}
        fresh_collects_by_ing: dict[str, list[tuple[Any, Any]]] = {}
        active_demand_by_ing: dict[str, int] = {}
        existing_supply_by_ing: dict[str, int] = {}
        for o in active:
            for it in menu[o["recipe_id"]]:
                ing_k = it["ingredient"]
                active_demand_by_ing[ing_k] = active_demand_by_ing.get(ing_k, 0) + 1
        for h in unp_held:
            ing_k = h["ingredient"]
            existing_supply_by_ing[ing_k] = existing_supply_by_ing.get(ing_k, 0) + 1
        for sl in busy_slots:
            ing_k = sl.get("ingredient")
            if ing_k:
                existing_supply_by_ing[ing_k] = existing_supply_by_ing.get(ing_k, 0) + 1

        def add_node(dur: int, oi: int, call: ToolCall, pres: Any, name_pfx: str) -> tuple[Any, Any]:
            s = model.NewIntVar(T0, horizon, f"s_{name_pfx}")
            e = model.NewIntVar(T0, horizon, f"e_{name_pfx}")
            model.Add(e == s + dur)
            iv = model.NewOptionalFixedSizeIntervalVar(s, dur, pres, f"c_{name_pfx}")
            chef_ivs.append(iv)
            nodes.append((s, e, dur, oi, call, pres))
            return s, e

        for oi, o in enumerate(active):
            pres = served_b[oi]
            rec = menu[o["recipe_id"]]
            s_pl, e_pl = add_node(DUR_LONG, oi, ToolCall("plate", {"recipe_id": o["recipe_id"]}), pres, f"pl_{oi}")
            s_sv, e_sv = add_node(DUR_SHORT, oi, ToolCall("serve", {"order_id": o["order_id"]}), pres, f"sv_{oi}")
            ord_plate_node[oi] = (s_pl, e_pl)
            ord_serve_node[oi] = (s_sv, e_sv)

            model.Add(s_sv == e_pl).OnlyEnforceIf(pres)
            model.Add(e_sv <= int(o["deadline_tick"])).OnlyEnforceIf(pres)
            hand_ivs.append((oi, model.NewOptionalFixedSizeIntervalVar(e_pl, DUR_SHORT, pres, f"div_{oi}"), False, pres))

            for ji, it in enumerate(rec):
                ing = it["ingredient"]
                r = rules[ing]
                is_cook = it["cook"] is not None
                need_chop = bool(it["chop"])

                s_matches: list[tuple[int, Any]] = []
                if is_cook:
                    for si, sl in enumerate(busy_slots):
                        if sl.get("ingredient") == ing:
                            b_sl = model.NewBoolVar(f"msl_{oi}_{ji}_{si}")
                            model.AddImplication(b_sl, pres)
                            s_matches.append((si, b_sl))
                            slot_used_vars[si].append(b_sl)

                h_matches: list[tuple[int, Any]] = []
                for hi, h in enumerate(unp_held):
                    if h["ingredient"] != ing:
                        continue
                    hst = h["state"]
                    if hst == "COOKED" and not is_cook:
                        continue
                    if hst == "CHOPPED" and not is_cook and not need_chop:
                        continue
                    b_hd = model.NewBoolVar(f"mhd_{oi}_{ji}_{hi}")
                    model.AddImplication(b_hd, pres)
                    h_matches.append((hi, b_hd))
                    held_used_vars[hi].append(b_hd)

                b_fresh = model.NewBoolVar(f"fr_{oi}_{ji}")
                model.AddImplication(b_fresh, pres)
                src_vars = [b_fresh] + [b for _, b in s_matches] + [b for _, b in h_matches]
                model.Add(sum(src_vars) == pres)

                s_col, e_col = add_node(DUR_SHORT, oi, ToolCall("collect", {"ingredient": ing}), b_fresh, f"col_{oi}_{ji}")
                fresh_collects_by_ing.setdefault(ing, []).append((b_fresh, s_col))

                if need_chop:
                    need_chop_vars = [b_fresh] + [b for hi, b in h_matches if unp_held[hi]["state"] == "RAW"]
                    b_chop = model.NewBoolVar(f"bch_{oi}_{ji}")
                    model.Add(b_chop == sum(need_chop_vars))
                    s_ch, e_ch = add_node(DUR_LONG, oi, ToolCall("chop", {"ingredient": ing}), b_chop, f"ch_{oi}_{ji}")
                    model.Add(s_ch >= e_col).OnlyEnforceIf([b_fresh, b_chop])
                else:
                    b_chop = None
                    s_ch = e_ch = None

                if is_cook:
                    app = it["cook"]
                    need_cook_vars = [b_fresh] + [b for hi, b in h_matches if unp_held[hi]["state"] in ("RAW", "CHOPPED")]
                    b_cook = model.NewBoolVar(f"bck_{oi}_{ji}")
                    model.Add(b_cook == sum(need_cook_vars))
                    s_ck, e_ck = add_node(DUR_SHORT, oi, ToolCall("cook", {"ingredient": ing}), b_cook, f"ck_{oi}_{ji}")
                    if b_chop is not None:
                        model.Add(s_ck >= e_ch).OnlyEnforceIf([b_chop, b_cook])
                    model.Add(s_ck >= e_col).OnlyEnforceIf([b_fresh, b_cook])

                    b_pick = model.NewBoolVar(f"bpk_{oi}_{ji}")
                    model.Add(b_pick == b_cook + sum(b for _, b in s_matches))
                    s_pk, e_pk = add_node(DUR_SHORT, oi, ToolCall("collect_cooked", {"ingredient": ing}), b_pick, f"pk_{oi}_{ji}")
                    model.Add(s_pl >= e_pk).OnlyEnforceIf(b_pick)

                    ct = int(r["cook_time_s"])
                    bw = int(r["burn_window_s"])
                    model.Add(s_pk >= e_ck + ct).OnlyEnforceIf(b_cook)
                    model.Add(s_pk <= e_ck + ct + bw - 1).OnlyEnforceIf(b_cook)
                    sd_new = model.NewIntVar(ct + DUR_SHORT, ct + DUR_SHORT + bw - 1, f"sdn_{oi}_{ji}")
                    model.Add(sd_new == s_pk - s_ck).OnlyEnforceIf(b_cook)
                    cook_ivs[app].append(model.NewOptionalIntervalVar(s_ck, sd_new, s_pk, b_cook, f"sivn_{oi}_{ji}"))

                    for si, b_sl in s_matches:
                        sl = busy_slots[si]
                        rdy_t = max(T0, int(sl["ready_tick"]))
                        brn_t = int(sl["burn_tick"])
                        model.Add(s_pk >= rdy_t).OnlyEnforceIf(b_sl)
                        model.Add(s_pk <= brn_t - 1).OnlyEnforceIf(b_sl)
                        sd_sl = model.NewIntVar(0, max(0, brn_t - T0), f"sdsl_{oi}_{ji}_{si}")
                        model.Add(sd_sl == s_pk - T0).OnlyEnforceIf(b_sl)
                        cook_ivs[app].append(model.NewOptionalIntervalVar(T0, sd_sl, s_pk, b_sl, f"sivsl_{oi}_{ji}_{si}"))

                    for hi, b_hd in h_matches:
                        if unp_held[hi]["state"] == "COOKED":
                            h_dur = model.NewIntVar(0, max(0, horizon - T0), f"hdck_{oi}_{ji}_{hi}")
                            model.Add(h_dur == e_pl - T0).OnlyEnforceIf(b_hd)
                            hand_ivs.append((oi, model.NewOptionalIntervalVar(T0, h_dur, e_pl, b_hd, f"hck_{oi}_{ji}_{hi}"), True, b_hd))
                        else:
                            h_dur = model.NewIntVar(0, max(0, horizon - T0), f"hdpre_{oi}_{ji}_{hi}")
                            model.Add(h_dur == e_ck - T0).OnlyEnforceIf(b_hd)
                            hand_ivs.append((oi, model.NewOptionalIntervalVar(T0, h_dur, e_ck, b_hd, f"hpre_{oi}_{ji}_{hi}"), True, b_hd))

                    h1d = model.NewIntVar(DUR_SHORT, max(DUR_SHORT, horizon - T0), f"h1d_{oi}_{ji}")
                    model.Add(h1d == e_ck - s_col).OnlyEnforceIf(b_fresh)
                    hand_ivs.append((oi, model.NewOptionalIntervalVar(s_col, h1d, e_ck, b_fresh, f"h1_{oi}_{ji}"), True, b_fresh))

                    h2d = model.NewIntVar(DUR_SHORT, max(DUR_SHORT, horizon - T0), f"h2d_{oi}_{ji}")
                    model.Add(h2d == e_pl - s_pk).OnlyEnforceIf(b_pick)
                    hand_ivs.append((oi, model.NewOptionalIntervalVar(s_pk, h2d, e_pl, b_pick, f"h2_{oi}_{ji}"), True, b_pick))
                else:
                    if b_chop is not None:
                        model.Add(s_pl >= e_ch).OnlyEnforceIf(b_chop)
                    model.Add(s_pl >= e_col).OnlyEnforceIf(b_fresh)
                    hd = model.NewIntVar(DUR_SHORT, max(DUR_SHORT, horizon - T0), f"hd_{oi}_{ji}")
                    model.Add(hd == e_pl - s_col).OnlyEnforceIf(b_fresh)
                    hand_ivs.append((oi, model.NewOptionalIntervalVar(s_col, hd, e_pl, b_fresh, f"h_{oi}_{ji}"), True, b_fresh))
                    for hi, b_hd in h_matches:
                        hd_h = model.NewIntVar(0, max(0, horizon - T0), f"hdh_{oi}_{ji}_{hi}")
                        model.Add(hd_h == e_pl - T0).OnlyEnforceIf(b_hd)
                        hand_ivs.append((oi, model.NewOptionalIntervalVar(T0, hd_h, e_pl, b_hd, f"hh_{oi}_{ji}_{hi}"), True, b_hd))

        unused_slots_by_ing: dict[str, list[tuple[Any, int]]] = {}
        unused_slot_bools: list[Any] = []
        for si, sl in enumerate(busy_slots):
            b_used = model.NewBoolVar(f"sl_used_{si}")
            model.Add(b_used == sum(slot_used_vars[si]))
            b_unused = model.NewBoolVar(f"sl_un_{si}")
            model.Add(b_unused + b_used == 1)
            unused_slot_bools.append(b_unused)
            brn_tick = int(sl["burn_tick"])
            brn_dur = max(1, brn_tick - T0)
            cook_ivs[sl["appliance"]].append(model.NewOptionalFixedSizeIntervalVar(T0, brn_dur, b_unused, f"slburn_{si}"))
            if sl.get("ingredient"):
                unused_slots_by_ing.setdefault(str(sl["ingredient"]), []).append((b_unused, brn_tick))

        disc_held_by_ing: dict[str, list[tuple[Any, Any]]] = {}
        for hi, h in enumerate(unp_held):
            b_hused = model.NewBoolVar(f"h_used_{hi}")
            model.Add(b_hused == sum(held_used_vars[hi]))
            b_disc = model.NewBoolVar(f"h_disc_{hi}")
            model.Add(b_disc + b_hused == 1)
            s_dc, e_dc = add_node(DUR_SHORT, -1 - hi, ToolCall("discard", {"item": h["ingredient"], "state": h["state"]}), b_disc, f"dc_{hi}")
            hd_dc = model.NewIntVar(0, max(0, horizon - T0), f"hddc_{hi}")
            model.Add(hd_dc == e_dc - T0).OnlyEnforceIf(b_disc)
            hand_ivs.append((-1 - hi, model.NewOptionalIntervalVar(T0, hd_dc, e_dc, b_disc, f"hdc_{hi}"), True, b_disc))
            disc_held_by_ing.setdefault(str(h["ingredient"]), []).append((b_disc, e_dc))

        # Non-speculative capped-supply parity: if existing supply + fresh collects can exceed active demand,
        # any fresh collect must wait until abandoned cooking slots burn or discarded held items are discarded.
        if not static_ctx.get("allow_speculative_preparation"):
            for ing_k, fresh_list in fresh_collects_by_ing.items():
                if len(fresh_list) + existing_supply_by_ing.get(ing_k, 0) <= active_demand_by_ing.get(ing_k, 0):
                    continue
                for b_fr, s_col in fresh_list:
                    for b_un, brn_tick in unused_slots_by_ing.get(ing_k, ()):
                        model.Add(s_col >= brn_tick).OnlyEnforceIf([b_fr, b_un])
                    for b_dc, e_dc in disc_held_by_ing.get(ing_k, ()):
                        model.Add(s_col >= e_dc).OnlyEnforceIf([b_fr, b_dc])

        model.AddNoOverlap(chef_ivs)
        for app, ivs in cook_ivs.items():
            if ivs:
                cap = capacities[app]
                if cap == 1:
                    model.AddNoOverlap(ivs)
                else:
                    model.AddCumulative(ivs, [1] * len(ivs), cap)
        max_hands = static_ctx.get("max_hands", MAX_HANDS)
        if max_hands is not None:
            model.AddCumulative([iv for _, iv, _, _ in hand_ivs], [1] * len(hand_ivs), max_hands)

        for oi in range(len(active)):
            s_pl, e_pl = ord_plate_node[oi]
            pres_oi = served_b[oi]
            for o_other, iv_other, is_unplated, pres_other in hand_ivs:
                if not is_unplated or o_other == oi:
                    continue
                b = model.NewBoolVar(f"pe_{oi}_{iv_other.Name()}")
                both = [pres_oi, pres_other]
                model.Add(iv_other.EndExpr() <= s_pl).OnlyEnforceIf(both + [b])
                model.Add(iv_other.StartExpr() >= e_pl).OnlyEnforceIf(both + [b.Not()])

        sum_sv = model.NewIntVar(0, len(active) * horizon, "sum_sv")
        max_sp = model.NewIntVar(0, horizon, "max_sp")
        sv_terms = []
        for oi, o in enumerate(active):
            t_v = model.NewIntVar(0, horizon, f"svt_{oi}")
            model.Add(t_v == ord_serve_node[oi][1]).OnlyEnforceIf(served_b[oi])
            model.Add(t_v == 0).OnlyEnforceIf(served_b[oi].Not())
            sv_terms.append(t_v)
            sp_v = model.NewIntVar(0, horizon, f"sp_{oi}")
            model.Add(sp_v == ord_serve_node[oi][1] - int(o["arrival_tick"])).OnlyEnforceIf(served_b[oi])
            model.Add(sp_v == 0).OnlyEnforceIf(served_b[oi].Not())
            model.Add(max_sp >= sp_v)
        model.Add(sum_sv == sum(sv_terms))
        w_burn = (len(active) + 10) * horizon + 1
        w_serve = (len(unused_slot_bools) + 1) * w_burn
        model.Maximize(sum(served_b) * w_serve - sum(unused_slot_bools) * w_burn - (10 * max_sp + sum_sv))

        solver = cp_model.CpSolver()
        solver.parameters.max_deterministic_time = self._time_limit_s
        solver.parameters.max_time_in_seconds = max(10.0, 4.0 * self._time_limit_s)
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = self._solver_seed
        st = solver.Solve(model)
        if st not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return []

        plan: list[tuple[int, ToolCall]] = []
        for s_v, _, _, _, call, pres in nodes:
            if solver.Value(pres) == 1:
                plan.append((int(solver.Value(s_v)), call))
        plan.sort(key=lambda x: x[0])
        return plan

    def choose(self, static_ctx: dict[str, Any], dyn: dict[str, Any]) -> list[ToolCall]:
        tick = int(dyn["tick"])
        active = sorted(
            [o for o in dyn["orders"] if o["status"] == "ACTIVE"],
            key=lambda o: (
                int(o["deadline_tick"]),
                int(o["arrival_tick"]),
                int(o["order_id"][1:]) if o["order_id"][1:].isdigit() else 0,
                o["order_id"],
            ),
        )
        for o in active:
            if any(h["kind"] == "dish" and h["recipe_id"] == o["recipe_id"] for h in dyn["hands"]):
                if (
                    self._plan
                    and self._plan[0][0] <= tick
                    and self._plan[0][1].name == "serve"
                    and self._plan[0][1].arguments.get("order_id") == o["order_id"]
                ):
                    self._plan.pop(0)
                else:
                    self._plan = []
                return [ToolCall("serve", {"order_id": o["order_id"]})]
        active_rids = {o["recipe_id"] for o in active}
        for h in dyn["hands"]:
            if h["kind"] == "dish" and h["recipe_id"] not in active_rids:
                self._plan = []
                return [ToolCall("discard", {"item": f"dish:{h['recipe_id']}"})]

        if not active:
            self._plan = []
            self._last_active_ids = ()
            return _idle_wait_batch(dyn)

        active_ids = tuple(o["order_id"] for o in active)
        new_arrival = not set(active_ids).issubset(self._last_active_ids)
        if new_arrival or not self._plan or self._plan[0][0] < tick:
            self._last_active_ids = active_ids
            self._plan = self._solve_horizon(static_ctx, dyn)
        elif active_ids != self._last_active_ids:
            self._last_active_ids = active_ids

        if not self._plan:
            if dyn.get("more_orders_pending"):
                return _idle_wait_batch(dyn)
            nxt_exp = min(int(o["deadline_tick"]) for o in active)
            if nxt_exp > tick:
                return [ToolCall("wait", {"seconds": min(10, nxt_exp - tick)})]
            return [ToolCall("wait", {"seconds": 1})]

        s_t, call = self._plan[0]
        if tick < s_t:
            dt = min(MAX_WAIT_SECONDS, s_t - tick)
            if dyn.get("more_orders_pending"):
                return [ToolCall("wait", {"seconds": 1}) for _ in range(min(MAX_BATCH_CALLS, dt))]
            return [ToolCall("wait", {"seconds": dt})]
        if call.name == "collect":
            ing_arg = str(call.arguments.get("ingredient", ""))
            if not _capped_allows_from_obs(static_ctx, dyn, ing_arg, "collect"):
                self._plan = self._solve_horizon(static_ctx, dyn)
                if not self._plan:
                    return _idle_wait_batch(dyn)
                s_t, call = self._plan[0]
                if tick < s_t:
                    dt = min(MAX_WAIT_SECONDS, s_t - tick)
                    if dyn.get("more_orders_pending"):
                        return [ToolCall("wait", {"seconds": 1}) for _ in range(min(MAX_BATCH_CALLS, dt))]
                    return [ToolCall("wait", {"seconds": dt})]
        self._plan.pop(0)
        return [call]


def measure_min_wip_required(
    instance: Any,
    *,
    max_check: int | None = None,
    time_limit_s: float = 2.0,
) -> dict[str, Any]:
    """Compute exact concurrency-cap curve {m: served/N} and minimum WIP needed for 100% clear."""
    from .exact_solver import solve_bounded_wip_oracle

    n = len(instance.orders)
    hi = min(n, int(max_check)) if max_check is not None else n
    curve: dict[int, float] = {}
    served_by_m: dict[int, int] = {}
    min_wip: int | None = None
    for m in range(1, hi + 1):
        res = solve_bounded_wip_oracle(instance, m, time_limit_s=time_limit_s)
        srv = int(res["served"])
        served_by_m[m] = srv
        curve[m] = srv / n if n else 0.0
        if srv == n and min_wip is None:
            min_wip = m
    return {
        "n_orders": n,
        "min_wip_to_clear": min_wip if min_wip is not None else n,
        "served_by_wip": served_by_m,
        "completion_by_wip": curve,
    }


def make_online_policy(name: str) -> ReferencePolicy:
    mapping = {
        "sequential": SequentialPolicy,
        "naive_greedy": NaiveGreedyPolicy,
        "greedy_overlap": GreedyOverlapPolicy,
        "edd": EDDPolicy,
        "min_slack": MinSlackPolicy,
        "smart_online": SmartOnlinePolicy,
        "smart_triage": SmartTriagePolicy,
        "online_mpc": OnlineMPCPolicy,
    }
    key = name.replace("policy:", "")
    if key not in mapping:
        raise ValueError(f"Unknown online policy {name!r}; available: {sorted(mapping)}")
    return mapping[key]()
