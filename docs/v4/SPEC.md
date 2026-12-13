# Kitchen Rush v4.2 (Rev 3 — Phase-0 Verified) — Implementation Specification

**Status:** Single, normative, **Phase-0 empirically verified** handoff specification for implementing Kitchen Rush v4 on branch `phuc/v4` (incorporating Rev 1 adjustments, full Gemini 4 Neon audit fixes **C1–C5, H1–H6, M1–M5, L1–L2**, and the Phase-0 50-seed CP-SAT verification findings).  
**Game protocol:** `kitchen-rush-v4-kpr-1`  
**Log schema:** `kr-log-v4.2` · **Generator config:** `kpr-v1` · **Reason codes:** `rc-v4.2`  
**Scope:** Engine changes, K/P/R generation and certification, agent evaluation, durable logging, SQLite index, independent replay verification, and acceptance tests. Where a v3 rule is not explicitly changed, keep unified v3 behavior without mutating v3 protocols or runs.

> **Goal:** Benchmark AI agents' ability to **use tools and schedule dynamically arriving recipes under precedence, limited appliances, time constraints, and hidden future orders**, while measuring inference cost. This is an *online resource-constrained multi-project scheduling* environment with realistic tool execution—not a natural-language recipe understanding task.

---

## 1. Product Decisions and v3 Delta

| Area | Required v4 behavior |
|---|---|
| Complexity | Replace v3's single `D` dial with `K` (recipe complexity), `P` (required concurrency), `R` (appliance scarcity). Never secretly vary unrelated mechanics with these knobs. |
| Recipes | Retain v3 ingredient + preparation-rule representation; no externally specified DAG; **no duplicate ingredients within a single recipe**. Implicit precedence is enforced by the engine, permitting multiple valid action sequences. |
| Chef / actions | Retain **one chef**, **four hands**, automatic Manhattan walking, short **nonzero** tool handling times, and 8 native JSON tool calls. |
| Appliances | Fixed catalog of **4 unattended cooking appliance types** (`pan`, `pot`, `oven`, `grill`) plus 1 chef-occupied cutting `board` (`M = 5` prep resource types). Vary independently usable slots `m_k >= 1`, **not station positions**, for `R`. |
| Layout | Fixed **7×7 perimeter grid** (5×5 obstacle-free interior, **20 accessible perimeter cells**: 8 utility stations + 12 fixed ingredient dispensers), fixed walking rate, physics, and timer distributions across all K/P/R studies. |
| Orders & menu | Fixed `n_orders = 4` (`2` visible at `t = 0`, `2` hidden arriving on integer seconds in `{25..90}`), sampled with replacement from a fixed-size **8-recipe kitchen menu** disclosed at `t = 0`. Online observations never reveal hidden order count, identities, or arrival timestamps (static physical kitchen hardware `m_k` is disclosed at `t = 0` to match calibrated scarcity `R`). |
| Tool events | Preserve v3's batched calls (`1..8`/turn), event-driven interrupts (`invalid_action`, `order_arrived`, `burned`, `order_expired`, `terminal` — **NOT** `ready`), atomic integer-second waits, invalid-action penalty, and burns. |
| Feasibility | Every **certified** instance has exact-solver (`ortools` CP-SAT) calibration (`OPTIMAL` in exact `1 tick = 1 s` integer seconds with fungible bounds) and an actual-engine replay witness serving every order with **zero invalid calls and zero burns**. |
| Metrics | Full-clear rate primary; order completion, tool reliability, output tokens and actual USD per cleared order secondary/diagnostic. |
| Persistence | Append-only JSONL with **3 records per turn** (`request_intent` pre-send, `model_response` pre-execution, `turn_result` post-execution); logical + wire cache-policy hashing; `reasoning_details` preserved; independent verifier; rebuildable SQLite index. |

**Do not implement:** natural-language recipes, standalone recipe DAGs, multiple chefs, manual move tool, purchasing, alternative production modes, or a fourth difficulty dial. `K`, `P`, and `R` are **independently requested generator controls**, not guarantees that performance effects are strictly orthogonal.

---

## 2. Episode, State, and Physics

### 2.1 Episode Input and Visibility

`generate_kitchen(K, P, R, seed, fixed_config)` produces one **deterministic resolved instance**:

- Static kitchen: fixed **7×7 grid** (see Appendix A for exact coordinates), 1 chef starting at `(3, 3)`, 4 hand slots, 4 unattended cooking appliance types (`pan`, `pot`, `oven`, `grill`) with `m_k >= 1` co-located slots each (unused appliances always have `m_k = 1`, never `0`), 1 cutting `board`, per-kitchen `ingredient_rules` for the **entire 12-ingredient catalog** (never filtered to realized orders), fixed **8-recipe menu** for the chosen `K`, and frozen physics.
- Orders `O_i = (order_id, recipe_id, a_i, d_i)` (`n_orders = 4`, `2` at `a_i = 0`, `2` hidden with integer-second `a_i ∈ {25..90}` sampled from the menu with replacement).
- Horizon `H = max_i d_i` (episode ends cleanly at or before `H`; an action whose `end_tick > H` is clamped at `H`, expiring any remaining orders at their deadlines `<= H` without post-horizon burns). Full order sequence is a **private engine input**, never exposed in observations.
- At tick `t`, observations show only orders with `a_i <= t`, current chef/hands, static 8-recipe menu & full 12-ingredient `ingredient_rules`, physical appliance slot counts `m_k` (calibrated to the full 4-order workload for exact `R`), station/slot contents, `ready_tick`/`burn_tick` for started items, active deadlines, and previous batch feedback. **Never** show `PENDING` orders, seed, K/P/R, witness, optimal schedule, or any cap derived from `n_orders`.

Game time is deterministic in **integer ticks** (`1 tick = 1 s`) and advances only via tool execution (folded transit + handling), waits, and invalid-call penalties; inference/network latency costs zero game time. Order status: `PENDING -> ACTIVE -> SERVED | EXPIRED`.

### 2.2 Frozen Physics Defaults (`kpr-v1` — Phase-0 Verified)

Empirically verified across **628 exact CP-SAT solves (`100.0% OPTIMAL`, `0.0%` timeout, `0.06–0.20 s` median)** and **314/314 lossless engine replays**. Why fixed-transit `1 tick = 1 s`? Phase-0 ablation proved that sequence-dependent 2D Manhattan `AddCircuit` travel caused CP-SAT to return `UNKNOWN` (>15 s) on 4-order `K=2..4` instances for a `~0.2 s` micro-TSP difference, whereas folding station transit into fixed integer-second action durations solves `K=4` (56–66 actions) to proven `OPTIMAL` in `~0.06–0.20 s`, eliminates sub-second `wait` quantization drift (C3), eliminates `L_start`/`L_pass` divergence (H2), and eliminates the `P=0` micro-TSP cliff (H5) while keeping the 7×7 kitchen layout for UI animation:

| Mechanic | Frozen `kpr-v1` value |
|---|---|
| Time representation | Integer seconds; **`1 tick = 1 s`** (exact integer boundaries; zero sub-second wait rounding drift) |
| Chef & hands | 1 chef; 4 hand slots (1 ingredient unit or plated dish each) |
| Grid & transit | Fixed **7×7 perimeter grid** (20 stations, Appendix A) retained for UI replay animation; station transit is folded into fixed deterministic per-tool durations (no sequence-dependent TSP) |
| Short action (`collect`, `cook`, `collect_cooked`, `serve`, `discard`) | **`1 s`** (fixed transit + handling) |
| Long action (`chop`, `plate`) | **`2 s`** (fixed transit + handling); `chop` occupies the chef |
| Unattended cooking duration | Fixed integer-second uniform distribution **`{80..120} s`** (fits in a single `wait(120)` call); per-ingredient per-kitchen |
| Burn window | Fixed **`18 s`** from `ready_tick` to `burn_tick` across all K/P/R |
| Hidden arrivals | `2` orders at `t = 0`, `2` hidden orders sampled uniformly on integer seconds **`{25..90} s`** |
| Online safety floor `δ_online` | **`8 s`** (`h_floor = h_parallel + 8`) |
| Invalid tool call penalty | **`3 s`**; no direct tool effect; cancels remaining batch |
| Wait | Integer `1..120` seconds; **atomic** |
| Model batch | `1..8` native tool calls/turn; cancels unexecuted queued calls on interrupt |
| Harness cap (`max_actions`, `max_turns`, `stall_turns`) | Fixed **`max_actions = 160`**, **`max_turns = 160`**, **`stall_turns = 12`** consecutive non-productive turns (independent of `n_orders`; ~2.5×–4× headroom over `40–66` witness actions). |

**Chef-bottleneck acceptance gate:** Evaluated on the accepted `h_parallel` reference schedule:
$$\text{chef\_busy\_share} = \frac{\text{handling\_ticks} + \text{walking\_ticks}}{\text{total\_elapsed\_ticks}} \le 0.40$$
where the numerator sums chef handling + folded transit ticks (`chef_busy_ticks`, excluding deliberate `wait` ticks) and the denominator is full active makespan (first release to final service, **including** unattended cooking/wait elapsed ticks). Record `chef_busy_share`, `chef_busy_ticks`, and per-cell rejection rates in `validation.json`.

### 2.3 Recipes, Item States, and Capped-Supply Fungible Demand Gating

Each recipe in the 8-recipe menu lists **2–4 distinct ingredients** (no duplicate ingredients within one recipe) with `chop: bool` and `cook: appliance_type | null`. Per-kitchen `ingredient_rules` cover all 12 catalog ingredients and specify each ingredient's compatible cooking appliance (`null` if non-cookable), `cookable_from ∈ {RAW, CHOPPED}` (if cookable), `cook_time_ticks`, and `burn_window_ticks`.

- `RAW -> CHOPPED` via `chop`; `(RAW | CHOPPED) -> COOKED` via `cook` + `collect_cooked`.
- Dependencies are implicit; `plate` requires holding the exact target multiset of unplated items with **no extra unplated ingredients** (already-plated dishes in hand are allowed).
- Item and dish IDs are unique and never reused (`item_1`, `item_2`, ..., `dish_1`, ...).

**Certified-mode demand gating (`allow_speculative_preparation = false`) — Capped Useful-Supply Fungible Check (Fixes C1 & C2):**
Prevents clairvoyant pre-preparation for hidden future orders, preserves full fungibility across active orders, **gates `plate(recipe_id)`**, and **cannot deadlock** when an order expires leaving irreversible `COOKING`/`COOKED` leftover items:

1. Match currently held plated dishes greedily to `ACTIVE` unserved orders of matching `recipe_id` (ordered by earliest `deadline_tick`, then `order_id`). Let $\mathcal{U}$ be the remaining **unmatched `ACTIVE` orders**.
2. **`plate(recipe_id)` gate (C1 fix):** Legal only if at least one order in $\mathcal{U}$ has `order.recipe_id == recipe_id` (else fail with `NO_ACTIVE_ORDER_FOR_RECIPE`).
3. For each ingredient `ing`, compute terminal demands across $\mathcal{U}$:
   - `d_raw`: count of occurrences in $\mathcal{U}$ needing final state `RAW` (`chop=false, cook=null`)
   - `d_chop`: count of occurrences in $\mathcal{U}$ needing final state `CHOPPED` (`chop=true, cook=null`)
   - `d_cook`: count of occurrences in $\mathcal{U}$ needing final state `COOKED` (`cook != null`; each cookable ingredient maps to one fixed appliance in `ingredient_rules`)
4. Compute unplated in-flight supplies for `ing` (hands + appliance slots):
   - `s_raw`: unplated units currently `RAW` (in hands)
   - `s_chop`: unplated units currently `CHOPPED` (in hands)
   - `s_cook`: unplated units currently `COOKING`/`READY` on an appliance slot or `COOKED` in hands
5. Compute **capped useful supplies** so deadweight excess `COOKING`/`COOKED` or `CHOPPED` items from expired orders never block lower-stage prep (C2 fix):
   - `u_cook = min(s_cook, d_cook)`
   - **If `cookable_from(ing) == CHOPPED`:**
     - `need_chop_total = d_chop + (d_cook - u_cook)`
     - `u_chop = min(s_chop, need_chop_total)`
     - `collect(ing)` legal iff `s_raw < d_raw + need_chop_total - u_chop` (else `NOT_NEEDED`)
     - `chop(ing)` legal iff `s_chop < need_chop_total` (else `NO_CHOP_NEEDED`)
     - `cook(ing, slot_id?)` legal iff `s_cook < d_cook` (else `NO_COOK_NEEDED`)
   - **If `cookable_from(ing) == RAW` or `null` (non-cookable):**
     - `u_chop = min(s_chop, d_chop)`
     - `collect(ing)` legal iff `s_raw < d_raw + (d_chop - u_chop) + (d_cook - u_cook)` (else `NOT_NEEDED`)
     - `chop(ing)` legal iff `s_chop < d_chop` (else `NO_CHOP_NEEDED`)
     - `cook(ing, slot_id?)` legal iff `s_cook < d_cook` (else `NO_COOK_NEEDED`)
6. `item.reserved_for` is always `null` under fungible gating (field retained nullable in `kr-log-v4.2`). An optional `allow_speculative_preparation = true` cohort must be recalibrated and reported separately.

### 2.4 The Eight Native Tools, Timing Boundaries, and Interrupts

| Tool | Required behavior |
|---|---|
| `collect(ingredient)` | Validate args, free hand, and capped-supply `collect` gate at call start; move to dispenser; add `RAW` item at **end of handling** (`+1 tick` / `1 s`). |
| `chop(ingredient)` | Validate args, held `RAW` item, and capped-supply `chop` gate at call start; move to `board`; set `CHOPPED` (`chopped = true`) at **end of handling** (`+2 ticks` / `2 s`). |
| `cook(ingredient, slot_id?)` | Validate args, slot/appliance compatibility, held item in `cookable_from` state, capped-supply `cook` gate, and free slot at call start; move to appliance; place item and start timer (`ready_tick = end_tick + cook_time_ticks`, `burn_tick = ready_tick + burn_window_ticks`) at **end of handling** (`+1 tick` / `1 s`). `slot_id` is a stable string `"<appliance>:<idx>"` (e.g., `"pan:0"`); if omitted, select lowest free numeric index. |
| `collect_cooked(ingredient, slot_id?)` | Validate args, free hand, and matching slot currently **`READY`** (`ready_tick <= start_tick < burn_tick`) at **call start** (no speculative pre-walking while `COOKING`). If `slot_id` was omitted, select among `READY` matching slots on that co-located appliance by earliest `burn_tick`, then lowest numeric `slot_id`. Lift item off heat immediately at `start_tick` (slot becomes `FREE`, item location becomes `chef_lifting` during handling), spend handling (`+1 tick` / `1 s`), and place `COOKED` item into hand at `end_tick`. |
| `plate(recipe_id)` | Validate args, `NO_ACTIVE_ORDER_FOR_RECIPE` gate, and exact held unplated multiset matching `recipe_id` (no missing or extra unplated items) at call start; move to `plate`; replace those ingredients with a plated dish at **end of handling** (`+2 ticks` / `2 s`). |
| `serve(order_id)` | Validate args, `order_id` is currently `ACTIVE` (never distinguish `PENDING` from nonexistent — both return `UNKNOWN_ORDER` before arrival), and matching plated dish held at call start; move to `pass`; spend handling (`+1 tick` / `1 s`); if `end_tick <= deadline_tick`, remove plated dish and mark order `SERVED` at `end_tick`. |
| `discard(item, state?)` | Validate held ingredient (optionally disambiguated by `state ∈ {RAW, CHOPPED, COOKED}`; if omitted, deterministic fallback order `RAW`, `CHOPPED`, `COOKED`, oldest `item_id`) or plated dish (`dish:<recipe_id>` or `dish_id`, rejecting non-null `state`) at call start; move to `bin`; remove at **end of handling** (`+1 tick` / `1 s`). |
| `wait(seconds)` | Validate integer `1 <= seconds <= 120`; advance clock atomically by `seconds` ticks (`1 tick = 1 s`) while processing all intermediate world events. |

**Frozen mid-action burn / expiry timing rules (identical in `env.py`, `exact_solver.py`, and `verify.py`):**
1. **Call-start validation failure:** Advance clock by `3 ticks` (`3 s`) while processing ordinary world events during those 3 ticks; record `status = "invalid"` with the first-failing `rc-v4.2` code (see Appendix B); cancel remaining queued calls in the batch.
2. **Immediate lift on `collect_cooked`:** Because transit is folded into the 1-tick handling duration and lifting happens immediately at `start_tick` (`ready_tick <= start_tick < burn_tick`), a valid `collect_cooked` frees the slot at `start_tick` and cannot burn during handling. (`BURNED_IN_TRANSIT` is retained in `rc-v4.2` and single-counted in combined reliability metrics for schema compatibility.)
3. **Order expiration during `serve` handling (`start_tick < deadline_tick < end_tick`):** At `deadline_tick`, `event:expired:<order>` fires (unless `end_tick == deadline_tick`, where service succeeds at priority 4 before sibling priority-5 expiries). If `deadline_tick < end_tick`, serve fails at `end_tick` with `status = "invalid"`, `reason_code = "EXPIRED_IN_TRANSIT"`, plated dish stays in hand, **no extra 3 s penalty** beyond completed handling, and remaining queued calls are cancelled.
4. **Same-tick event priority (frozen & unit-tested):**
   1. `event:arrived:<order>` (`PENDING -> ACTIVE`)
   2. `event:ready:<slot>` (`COOKING -> READY` at `ready_tick`; pickup valid for `ready_tick <= tick < burn_tick`)
   3. `event:burned:<slot>` (`READY -> FREE` at `burn_tick`; takes precedence over pickup at `burn_tick`)
   4. `serve` completion at `end_tick == deadline_tick` (takes precedence over expiration at `deadline_tick`)
   5. `event:expired:<order>` (`ACTIVE -> EXPIRED` at `deadline_tick` if unserved)
   - Break remaining same-tick ties by event kind order above, then lexicographic entity ID.

**Batch interrupts (`ready` is NOT an interrupt):**
- `INTERRUPT_EVENTS = {"order_arrived", "burned", "order_expired", "invalid_action", "terminal"}`.
- Already-started handling is nonpreemptible; interrupts cancel only *unexecuted* subsequent calls in the batch.

**Provable early-stopping (retained from v3):**
- Terminate immediately (`terminal = "early_stop_impossible"`) when **no** remaining `ACTIVE` or `PENDING` order can mathematically meet its deadline (`earliest_serve_tick(order) > deadline_tick`, using a sound relaxed absolute-tick lower bound with zero contention and infinite appliances). Preserves exact `Full Clear` and `Order Completion` without leaking hidden orders to any future turn.

---

## 3. Recipe Complexity: `K`

**Certified domain: `K ∈ {1, 2, 3, 4}`** (`n_orders = 4`, `M_app = 4` cooking appliances + `board` → `M = 5`). Reject other `K` with `UnsupportedK`.

$$N_{\text{prep}}(K) = K + 1, \qquad Q_{\text{types}}(K) = \min\Bigl(1 + \Bigl\lfloor \frac{K + 2}{2} \Bigr\rfloor,\; M\Bigr)$$

| `K` | `N_prep` | `Q_types` | Recipe shape (2–4 distinct ingredients; `K=1` enforces `n_cook=1`; other `K` allow any valid `(n_chop, n_cook)` matching `(N_prep, Q_types)`) | Median non-wait acts (`n = 4`) | Supported `R` grid |
| :-: | :-: | :-: | :--- | :-: | :--- |
| **1** | 2 | 2 | 2–4 ing: 1 chop + 1 cook (1 app) + optional raw | ~42 | **`R = 0.0`** (or `{0.0, 1.0}`; see C4) |
| **2** | 3 | 3 | 2–4 ing: 1 chop + 2 cooks (2 apps) + optional raw | ~50–51 | **`R ∈ {0.0, 0.5, 0.75}`** (`C >= 4`) |
| **3** | 4 | 3 | 2–4 ing: 2 chops + 2 cooks (2 apps) + optional raw | ~56 | **`R ∈ {0.0, 0.5, 0.75}`** (`C >= 4`) |
| **4** | 5 | 4 | 3–4 ing: 2 chops + 3 cooks (3 apps) + optional raw | ~66 | **`R ∈ {0.0, 0.5, 0.75}`** (`C >= 4`) |

**Fixed-size menu (`M_recipes = 8`):** `generate_recipe_menu(K, seed, catalog)` deterministically generates **8 distinct recipes** all conforming to `(N_prep(K), Q_types(K))` under one consistent 12-ingredient `ingredient_rules` table. The 4 orders sample from this menu with replacement.

---

## 4. Kitchen Generation: `R`, `P`, and Exact Certification

```python
def generate_kitchen(
    K: int, P: float, R: float, seed: int, *,
    n_orders: int = 4,
    arrival_profile: str = "v4_fixed_online",
    config_version: str = "kpr-v1",
) -> Kitchen:
    ...
```

- Fixed arrival profile `v4_fixed_online`: `2` orders at `a_i = 0`, `2` hidden orders sampled uniformly on integer seconds `{25..90}` (`25..90 ticks`).

### 4.1 Appliance Scarcity `R`

1. **Deterministic peak demand `M_k` (M3 fix):** Compute pure earliest-feasible cooking interval overlap across realized orders: for each cooked ingredient `j` of order `i`, its earliest interval is `[a_i + min_prep_ticks(j), a_i + min_prep_ticks(j) + cook_time_ticks(j))` where `min_prep_ticks(j) = 1 (collect) + (2 if chop else 0) + 1 (cook_start)`. `M_k >= 1` is the maximum simultaneous overlap on appliance `k` among used appliances. Unused appliances always receive `m_k = 1` (never `0`, M2 fix).
2. **Slot allocation (M3 fix):** Let $C = \sum_{k \text{ used}} (M_k - 1)$. Use standard **round-half-up** for $B(R) = \lfloor (1 - R) C + 0.5 \rfloor$, and **Hamilton largest-remainder apportionment** (seeded tie-break) to assign $0 \le x_k \le M_k - 1$ with $\sum x_k = B(R)$ and $m_k = 1 + x_k$. Set $R_{\text{actual}} = 1 - \sum(m_k - 1) / C$.
3. **Acceptance gates:**
   - For `K ∈ {2, 3, 4}` matched-`R` grids (`R ∈ {0.0, 0.5, 0.75}`): require `C >= 4` and `|R_actual - R| <= 0.10`.
   - For `K = 1` (`C <= 3` always): evaluate at `R = 0.0` (or `{0.0, 1.0}`) with `C >= 1`.
   - **Binding scarcity gate when `R > 0` (M3 fix):** Require $\max\bigl(T_{\text{parallel}}(R) - T_{\text{parallel}}(0),\; h_{\text{parallel}}(R) - h_{\text{parallel}}(0)\bigr) \ge 5\text{ ticks}$ (`5 s`).

### 4.2 Exact Solver (`exact_solver.py`), Required Concurrency `P`, and `δ_online`

Install `ortools>=9.10` (`[project.optional-dependencies] v4 = ["ortools>=9.10"]`). Every calibration solve must return proven **`OPTIMAL`** (with bounded per-solve timeout, e.g., `15–30 s`, verified in Phase-0 to have `<= 5%` timeout rate).

**Exact modeling requirements (Phase-0 Verified):**
1. **Integer-second `1 tick = 1 s` fixed-transit intervals:** Every chef action is a fixed-size interval (`1 s` short, `2 s` long) with `AddNoOverlap(chef_ivs)`—translating every idle gap losslessly into native `wait(seconds)` calls (`<= 120 s` chunks) with zero rounding drift.
2. **Exact slot-occupancy boundary (`[start[cook], start[pickup])`):** Because `cook` checks for a free slot at `start[cook]` and `collect_cooked` lifts/frees the slot immediately at `start[pickup]` (`ready_tick <= start[pickup] < burn_tick`), model each appliance slot interval as `[start[cook], start[pickup])` (duration `cook_time + 1` to `cook_time + burn_window`).
3. **Exact fungible release bounds (H1, M2 & C1 fixes):** Constrain the `r`-th chronological operation of each shared `(ingredient, op)` (`collect`, `chop`, `cook`) and each recipe-grouped `plate` via a bijection to sorted arrival times `a_{(r)}`, and enforce `start[serve] >= a_i` and `end[serve] <= d_i` (or only `start[serve] >= a_i` and `end[serve] <= d_i` under `allow_speculative_preparation=True`).
4. **Strict order-by-order cross-order serial via 4 single-order solves + `4!` enumeration:** Because fixed-transit action durations are position-independent, solve 4 tiny single-order CP-SATs `L_i` under slots `m_k`, set `b_i = a_i + L_i`, and enumerate all `4! = 24` permutations (`start_k = max(C_{k-1}, a_{π(k)})`, `C_k = start_k + L_{π(k)}`) to obtain **100% exact `T_serial` and `h_serial` in < 0.05 s**.

**Overlap advantage & deadlines with `δ_online = 8 s`:**
1. Overlap advantage gate:
   $$A = \frac{T_{\text{serial}} - T_{\text{parallel}}}{T_{\text{serial}}}, \qquad \boxed{0.25 \le A \le 0.65}$$
2. Floored parallel pad `h_floor = h_parallel + δ_online` (`δ_online = 8 s`), requiring:
   $$h_{\text{serial}} - h_{\text{floor}} \ge \max\bigl(10\text{ s},\; 0.15 \cdot \operatorname{median}(L_i)\bigr)$$
3. Interpolated pad and individual deadlines:
   $$h(P) = \left\lceil (1 - P)\cdot h_{\text{serial}} + P\cdot (h_{\text{parallel}} + \delta_{\text{online}}) \right\rceil, \qquad d_i(P) = a_i + L_i + h(P)$$
4. **Witness reuse & replay verification:** Translate the optimal `h_parallel` schedule directly into native tool batches and replay through `env.py`, requiring `full_clear`, `invalids == 0`, `burns == 0`, `chef_busy_share <= 0.40`, and `actions <= 160`.

### 4.3 Unbounded Pure `(N, K, P, R)` Level Family (`L >= 1` — Zero Hidden Knobs, Triage-Proof)

While exact 4-order `(K, P, R)` CP-SAT certification (`generate_kitchen`) remains available for legacy matched-`P`/matched-`R` slices, the canonical leaderboard ladder (`generate_nkpr_kitchen(N, K, P, R, seed)` / `generate_level_kitchen(level, seed)`, `certification = "NKPR_CERTIFIED"`) is an **unbounded closed-form family for any integer `L >= 1`** (`L1, L2, ..., L6, ..., L10, ..., L20, ...`) **100% determined by 4 orthogonal OR-grounded coordinates `(N, K, P, R)` with zero hidden per-level knobs** (see [`docs/v4/LEVEL_TUNING.md`](./LEVEL_TUNING.md) for full tuning rationale and [`docs/v4/BENCHMARK_RESULTS.md`](./BENCHMARK_RESULTS.md) for live OpenRouter results):

$$N(L) = 2L, \qquad K(L) = \min(4,\, L), \qquad P(L) = \frac{L - 1}{L + 1.6}, \qquad R(L) = 0.88 \cdot \frac{L - 1}{L + 2.0}$$

- **`N` (Workload, any integer `>= 2`):** total orders in the kitchen (`L1 = 2`, `L2 = 4`, `L3 = 6`, `L4 = 8`, `L5 = 10`, `L6 = 12`, `L8 = 16`, `L10 = 20`, `L20 = 40`, ...). Partitioned into zero-sawtooth balanced waves capped at `NKPR_MAX_WAVE_SIZE = 4`. The per-episode action/turn cap scales linearly as `max_actions_for_n(N) = max(160, 30 * N)`.
- **`K` (Recipe Complexity, `1..4`):** prep operations and distinct station types per recipe (`N_prep = K + 1`), saturating at the physical 4-hand cap (`K = 4` for `L4+`). Uses K-paired RNG nesting (`salt=f"nkpr:K={K}"`) so the same `(seed, cand_id, K)` shares rules, menu, and order prefixes across levels.
- **`P` (Time Pressure, `[0, 1]`):** directly determines burn window, per-order deadline pad, exogenous wave spacing, and window cap in closed form:
  $$\text{burn\_window}(P) = \max\!\bigl(3,\; \operatorname{round}(18 \cdot (1 - \min(1, P / 0.84))^{1.05})\bigr), \qquad \text{pad}(P) = \max\!\bigl(3,\; \operatorname{round}(32 \cdot \max(0, 1 - \min(1, P / 0.84)^{1.45}))\bigr)$$
  $$\text{cadence}(P) = 0.88 + 0.46 \cdot (1 - P)^{1.25}, \qquad \text{window\_cap}(P, R) = \operatorname{round}(230.0 - 18.0 \cdot P)$$
  Scheduled via a 100% causal (non-clairvoyant) rolling-horizon `OnlineMPCPolicy` witness (`s_sv == e_pl`, numeric order-ID tie-break) on exogenous sublinear wave arrivals `acc += (30 + 12 * wsz) * scale` (with steady-state floor `1.32 + 0.04 * (waves - 6)` for `waves > 5`, `N > 20`):
  - For `P = 0` (`L1`): `arrival_tick = 0`, `deadline_tick = max(serial_serve_tick[i] + 15, serve_tick[i] + pad(0))` (`100%` serial-solvable warmup).
  - For `P > 0` (`L2+`): orders arrive at exact exogenous wave ticks with `deadline_tick = causal_serve_tick[i] + pad(P)`, gated by `WINDOW_CAP`, lossless `WITNESS_REPLAY`, and `ONLINE_MPC_GATE` (`100%` partial-info solvability with `0` burns / `0` invalids).
- **`R` (Appliance Scarcity, `[0, 0.88]`):** fraction of spare appliance slots removed via exact Hamilton apportionment from fixed 8-order sliding-window peaks (`NKPR_PEAK_CAP = 6`), ensuring slots decrease smoothly across `K=4` (`L4..L20`) without ballooning with `N`.
- **Universal fixed physics across all `L >= 1`:** randomized cook time `[38 s, 60 s]`, `MAX_HANDS = 4`, `MAX_BATCH_CALLS = 8`. `wait(seconds)` runs atomically and never stops early on arrivals; batches interrupt only between calls.

| Level | `(N, K, P, R)` | Derived `BW / pad` | `wave_sizes` | `SmartOnline` (10-seed) | `OnlineMPC` | Role |
| :-: | :-: | :-: | :--- | ---: | ---: | :--- |
| **L1** | `(2, 1, 0.000, 0.000)` | `18 s / 32 s` | `(1, 1)` | `100.0%` | `100.0%` | **Serial Warmup** |
| **L2** | `(4, 2, 0.278, 0.220)` | `12 s / 26 s` | `(2, 2)` | `97.5%` | `100.0%` | **Basic Overlap** |
| **L3** | `(6, 3, 0.435, 0.352)` | `8 s / 20 s` | `(3, 3)` | `63.3%` | `100.0%` | **Scarce Pipeline** |
| **L4** | `(8, 4, 0.536, 0.440)` | `6 s / 15 s` | `(2, 2, 2, 2)` | `43.8%` | `100.0%` | **Frontier Rush** |
| **L5** | `(10, 4, 0.606, 0.503)` | `5 s / 12 s` | `(3, 3, 2, 2)` | `39.0%` | `100.0%` | **Super-Frontier Marathon** |
| **L6** | `(12, 4, 0.658, 0.550)` | `4 s / 10 s` | `(3, 3, 3, 3)` | `30.0%` | `100.0%` | **Unbounded Tier 6** |
| **L7** | `(14, 4, 0.698, 0.587)` | `3 s / 8 s` | `(4, 4, 3, 3)` | `27.9%` | `100.0%` | **Unbounded Tier 7** |
| **L8** | `(16, 4, 0.729, 0.616)` | `3 s / 6 s` | `(4, 4, 4, 4)` | `23.1%` | `100.0%` | **Unbounded Tier 8** |
| **L10** | `(20, 4, 0.776, 0.660)` | `3 s / 3 s` | `(4, 4, 4, 4, 4)` | — | `100.0%` | **Unbounded Tier 10** |
| **L15** | `(30, 4, 0.843, 0.725)` | `3 s / 3 s` | `(4,4,4,4,4,4,3,3)` | — | `100.0%` | **Unbounded Tier 15** |

*(Strict monotonicity across `L1–L6` and high-tier `L10/L15/L20` on `N`, `P`, `R`, `burn_window(P)`, `deadline_pad(P)`, `OnlineMPC >= 99%`, `SmartOnline`, `K=4` slot reduction, `avg_win <= 120s`, `max_win` bounds, and `SmartTriage <= SmartOnline + 0.15` is enforced in CI by `test_v4_difficulty_ladder_monotonicity` — `37/37` tests passing.)*

---

## 5. Agent Harness, Baselines, and Scoring

- **Reference policies:** `Sequential`, `GreedyOverlap`, `EDD`, `MinSlack`, `SmartOnline` (strongest no-lookahead policy), and `OfflineWitness` (explicitly labeled clairvoyant). Always publish `SmartOnline` vs. `OfflineWitness` clear rates per `(K, R, P)` cell to expose any residual online-information gap (H5).
- **Primary & secondary metrics:** Full-clear rate (primary, 95% Wilson CI); Order completion; Reliability (`invalids`, `burns`, `BURNED_IN_TRANSIT`, `EXPIRED_IN_TRANSIT`, `empty_turns`, `truncated_turns` per 100 actions without double-counting); Output tokens / cleared order; USD / cleared order (`no clear` if 0 clears; `cost_complete = 1` strictly requires `cost_source == "provider"` on all billed turns, never estimated fallback — M5).
- **Cost & campaign design (M5):** Tier-stratified cost estimates at `K = 1..4` (`15–25` turns at `K = 4`): small/medium models **`$0.01–$0.35/ep`**, standard frontier (`$15/M` out) **`$0.30–$1.20/ep`**, ultra-expensive reasoning (`$75/M` out) **`$1.50–$5.00/ep`**. Prefer matched 1D/2D slices (~10–12 cells × `>= 20` held-out seeds) for live frontier campaigns rather than a dense 36-cell cube.

---

## 6. Durable Record Contract (`kr-log-v4.2`), Caching, Retries, and Verification

Artifact layout unchanged (`runs/v4/instances/<instance_id>/{kitchen,validation}.json`, `runs/v4/<campaign_id>/{manifest.json,pricing.json,runs.jsonl,episodes/<ep>.jsonl,verification/<ep>.json}`, disposable `index.sqlite`).

### Key Locking Amendments (C5, H4, M1, L2)

1. **Three-Record Append-Only Turn Lifecycle (C5 fix):**
   - `request_intent` (**fsync before HTTP send**): turn, `request_id = "<ep>:t<turn>:a<attempt>"`, tick, `state_at_tick_sha256`, logical `request.delta`, `request.params` (incl. `cache_policy`), `tool_schemas_sha256`, `full_sha256` (logical canonical JSON), optional `wire_sha256` (cache-decorated HTTP body), `spend_reservation_usd`, `intent_wall`.
   - `model_response` (**fsync after HTTP response, before tool execution**): `request_id`, unmodified `response` (subject to documented secret policy), exact `assistant_message_for_history` (preserving `content`, `tool_calls[:8]`, and provider reasoning payloads such as OpenRouter `reasoning_details` / Anthropic thinking blocks), normalized `batch`, `http_status`, `error`, `finish_reason`, `turn_issue`, `usage`, `cost` (`reported_usd`, `cost_source`, `list_usd`, `price_id`), `timing`, `served_by`.
   - `turn_result` (**fsync after tool execution**, preceded by individual `change` records): `request_id`, `turn`, `tick_after`, `state_at_tick_sha256`, executed `actions` (with `status`, `reason_code`, `start_tick`, `arrival_tick`, `end_tick`, `note`, `provider_call_id`), `events`, `cancelled_call_ids`, `cancel_cause`, `terminated`, `terminal_reason`.
   - *(For zero-API reference policies, set `adapter_type = "policy"` in `meta` and emit `policy_decision` + `turn_result` records — L2.)*

2. **Logical vs. Wire Request Hashing & Multi-Turn Safety (M1 fix):**
   - `full_sha256` hashes canonical JSON (`sort_keys=True, separators=(",", ":"), allow_nan=False`) of `{"messages": logical_messages, "params": params, "tools": tool_schemas}`.
   - A single pure function `apply_cache_policy(logical_payload, cache_policy)` is shared by `adapters.py` and `verify.py` to compute/verify `wire_sha256`.
   - On retried turns (`a0` failed, `a1` succeeded), `verify_episode()` asserts identical `full_sha256` across attempts and advances `logical_messages` **only on the winning attempt**.
   - Every `tool_call_id` retained in `assistant_message_for_history` (`tool_calls[:8]`) MUST receive a matching `role: "tool"` message in the next `request.delta` (including cancelled calls with `{"status": "cancelled", "reason_code": null, "note": ...}`).

3. **Strict Pre-Send Retries vs. Uncertain Billing (H4 fix):**
   - **Safe in-episode retry (max 2 retries):** Strictly pre-send DNS / `ConnectionRefusedError`, `HTTP 429`, and `HTTP 503` with a provider-confirmed pre-dispatch error body. Log `request_intent` + failed `model_response` (`response: null`, `cost.reported_usd: 0.0`, `cost_source: "non_billed"`) and release spend reservation before retrying.
   - **Uncertain billing (NO auto-retry):** **`HTTP 504`**, unconfirmed **`HTTP 502`**, post-send socket read timeouts, truncated streams, and `empty_choices`. Persist failed `model_response` (or leave `request_intent` unresolved on crash), retain spend reservation as unresolved liability, set `cost_complete = 0`, and terminate attempt as `runner_error` (unscorable).

---

## Appendix A: Frozen 7×7 Grid, Station Coordinates, and 12-Ingredient Catalog (`kpr-v1`)

- **Grid:** `7×7` (`row ∈ 0..6, col ∈ 0..6`). Interior walkable floor is `row ∈ 1..5, col ∈ 1..5` (convex 5×5 → row-first-then-col Manhattan is always shortest obstacle-free path). Chef starts at `(3, 3)`.
- **Perimeter stations (20 accessible cells; 4 corners `(0,0),(0,6),(6,0),(6,6)` are walls):**
  - **Top wall (`row=0`, chef stands at `row=1`):** `(0,1) pan`, `(0,2) pot`, `(0,3) oven`, `(0,4) grill`, `(0,5) board`
  - **Bottom wall (`row=6`, chef stands at `row=5`):** `(6,1) plate`, `(6,2) pass`, `(6,3) bin`, `(6,4) ing:bun`, `(6,5) ing:lettuce`
  - **Left wall (`col=0`, chef stands at `col=1`):** `(1,0) ing:beef`, `(2,0) ing:chicken`, `(3,0) ing:mushroom`, `(4,0) ing:carrot`, `(5,0) ing:tomato`
  - **Right wall (`col=6`, chef stands at `col=5`):** `(1,6) ing:egg`, `(2,6) ing:noodles`, `(3,6) ing:broth`, `(4,6) ing:potato`, `(5,6) ing:cheese`
- **Fixed 12-ingredient catalog & appliance affinity (2–3 cookable ingredients per appliance + 4 non-cookable):**
  - `pan`: `beef`, `egg` (`cookable_from ∈ {RAW, CHOPPED}` randomized per kitchen)
  - `pot`: `broth`, `noodles` (`cookable_from ∈ {RAW, CHOPPED}`)
  - `oven`: `chicken`, `potato` (`cookable_from ∈ {RAW, CHOPPED}`)
  - `grill`: `mushroom`, `carrot` (`cookable_from ∈ {RAW, CHOPPED}`)
  - Non-cookable (`cook = null`, choppable): `tomato`, `lettuce`
  - Non-cookable (`cook = null`, raw-only): `bun`, `cheese`
  - **Rule-sampling safeguard:** When randomizing `cookable_from ∈ {RAW, CHOPPED}` across the 8 cookable ingredients per kitchen, require at least `2 RAW` and `2 CHOPPED` cookable ingredients so all `K ∈ {1..4}` always yield `>= 8` valid distinct menu recipes.

## Appendix B: Frozen `rc-v4.2` Validation Precedence Order

Common checks first: `UNKNOWN_TOOL`, `BAD_ARGUMENTS`. Then tool-specific checks in exact order:
- `collect`: `UNKNOWN_INGREDIENT`, `NO_FREE_HAND`, `NOT_NEEDED`
- `chop`: `UNKNOWN_INGREDIENT`, `NOT_HOLDING`, `WRONG_INPUT_STATE`, `NO_CHOP_NEEDED`
- `cook`: `UNKNOWN_INGREDIENT`, `UNKNOWN_SLOT`, `WRONG_APPLIANCE`, `NOT_HOLDING`, `NO_COOK_NEEDED`, `WRONG_INPUT_STATE`, `NO_FREE_SLOT`
- `collect_cooked`: `UNKNOWN_INGREDIENT`, `UNKNOWN_SLOT`, `NOTHING_TO_COLLECT`, `NOT_READY`, `NO_FREE_HAND` *(plus runtime travel failure `BURNED_IN_TRANSIT`)*
- `plate`: `UNKNOWN_RECIPE`, `NO_ACTIVE_ORDER_FOR_RECIPE`, `PLATE_MISSING`, `PLATE_EXTRA`
- `serve`: `UNKNOWN_ORDER`, `ORDER_NOT_ACTIVE`, `NO_MATCHING_DISH` *(plus runtime travel/handling failure `EXPIRED_IN_TRANSIT`)*
- `discard`: `NOT_HOLDING`
- `wait`: `BAD_ARGUMENTS` only

## Appendix C: Canonical `sorted_flat_state` Schema

Every state checkpoint hashes canonical JSON `{"tick": tick, "state": sorted_flat_state}` where `sorted_flat_state` contains deterministically sorted keys for:
- `chef`: `{activity, activity_call, cell, hands, station}`
- `items`: `{<item_id>: {chopped, cooked_on, ingredient, location, reserved_for, state}}`
- `dishes`: `{<dish_id>: {contents, location, recipe_id}}`
- `slots`: `{<slot_id>: {appliance, burn_tick, item, ready_tick, started_tick, status}}`
- `orders`: `{<order_id>: {status}}`
- `agent`: `{batch, call_index, call_note, call_status, cancel_cause, cancelled, reason_code, turn}`
