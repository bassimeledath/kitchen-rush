# Kitchen Rush v4 — Level Difficulty Parameterization & Tuning Guide

This guide documents **how Kitchen Rush v4 (`NKPR_CERTIFIED`) levels are parameterized**, **how the generator, CP-SAT witness, and slot allocator interact**, **which failure modes to avoid**, and **how to safely re-tune or extend the ladder**.

Source-of-truth modules:
- Constants & closed-form curves: [`src/kitchenrush/v4/schema.py`](../../src/kitchenrush/v4/schema.py)
- Slot allocation (`compute_two_wave_peaks`, `allocate_capacities`): [`src/kitchenrush/v4/calibrate.py`](../../src/kitchenrush/v4/calibrate.py)
- Sliding-window CP-SAT witness (`solve_sliding_wave_cpsat`): [`src/kitchenrush/v4/exact_solver.py`](../../src/kitchenrush/v4/exact_solver.py)
- Instance generation & arrival anchoring (`generate_nkpr_kitchen`): [`src/kitchenrush/v4/generator.py`](../../src/kitchenrush/v4/generator.py)
- CI monotonicity & structural gates (`test_v4_difficulty_ladder_monotonicity`): [`tests/test_v4.py`](../../tests/test_v4.py)
- Verified offline & live OpenRouter results: [`docs/v4/BENCHMARK_RESULTS.md`](./BENCHMARK_RESULTS.md)

---

## 1. Closed-Form 4-Knob Parameterization (`nkpr_for_level(L)`)

Every level $L \ge 1$ (`L1, L2, ..., L6, L10, L15, L20, ...`) is mapped deterministically to four orthogonal coordinates $(N, K, P, R)$ with **zero hidden per-level lookup tables**:

$$N(L) = 2L, \qquad K(L) = \min(4,\, L), \qquad P(L) = \frac{L - 1}{L + 1.0}, \qquad R(L) = 0.80 \cdot \frac{L - 1}{L + 1.0}$$

Why **hyperbolic** $(L - 1)/(L + 1.0)$ instead of exponential $1 - 0.5^{L-1}$:
- Exponential decay saturates $P$ by `L4` (`0.875`) and `L5` (`0.938`), collapsing `burn_window`, `pad`, and `R` across `L4..L20`.
- Hyperbolic decay preserves clean separation from `L1` through `L20+` while keeping `L1..L4` sharply separated via $K = 1 \to 2 \to 3 \to 4$.

### Derived Physics Curves (Pure Functions of $P$)

Fixed universal physics across all $L \ge 1$: randomized cook time `[38s, 60s]` (`NKPR_COOK_MIN_TICKS=38`, `NKPR_COOK_MAX_TICKS=60`), `MAX_HANDS = 4`, `MAX_BATCH_CALLS = 8`, action/turn cap `max_actions_for_n(N) = max(160, 30 * N)`.

| Function | Formula (`schema.py`) | Role |
| :--- | :--- | :--- |
| `burn_window_for_p(P)` | `max(1, round(18 * (1 - P) ** 1.15))` | Tightens pickup/burn tolerance smoothly from `18s` (`L1`) down to `1s` (`L20`). **Do not alter without re-verifying all levels.** |
| `deadline_pad_for_p(P)` | `max(0, round(32 * max(0, 1 - P / 0.74) ** 0.90))` | Extra slack above CP-SAT `serve_tick`: `32 -> 19 -> 12 -> 7 -> 4 -> 2 -> 0s` (`L1..L10+`). |
| `arrival_lead_for_p(P)` | `max(0, round(12 * max(0, 1 - P / 0.88) ** 1.30))` | Advance notice before witness `first_touch` for anchored hidden orders (`12 -> 0s`). |
| `wave_cadence_for_p(P)` | `18.0 + 68.0 * (max(0, 1 - P) ** 1.40)` | Target inter-burst spacing (`dt_target`, ticks) for draft wave arrivals before backlog stabilization. |

### Reference Coordinate Table (`L1..L20`)

| Level | `N` | `K` | `P` | `R` | `bw` | `pad` | `lead` | `dt_target` | `wave_sizes` |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **L1** | 2 | 1 | 0.000 | 0.000 | 18 s | 32 s | *(all t=0)* | — | `(1, 1)` |
| **L2** | 4 | 2 | 0.333 | 0.267 | 11 s | 19 s | 7 s | 56.6 s | `(2, 2)` |
| **L3** | 6 | 3 | 0.500 | 0.400 | 8 s | 12 s | 5 s | 43.8 s | `(3, 3)` |
| **L4** | 8 | 4 | 0.600 | 0.480 | 6 s | 7 s | 3 s | 36.8 s | `(4, 2, 2)` |
| **L5** | 10 | 4 | 0.667 | 0.533 | 5 s | 4 s | 2 s | 32.6 s | `(4, 2, 2, 2)` |
| **L6** | 12 | 4 | 0.714 | 0.571 | 4 s | 2 s | 2 s | 29.7 s | `(4, 2, 2, 2, 2)` |
| **L10** | 20 | 4 | 0.818 | 0.655 | 3 s | 0 s | 1 s | 24.3 s | `(4, 2, ..., 2)` (9 waves) |
| **L15** | 30 | 4 | 0.875 | 0.700 | 2 s | 0 s | 0 s | 21.7 s | `(4, 2, ..., 2)` (14 waves) |
| **L20** | 40 | 4 | 0.905 | 0.724 | 1 s | 0 s | 0 s | 20.5 s | `(4, 2, ..., 2)` (19 waves) |

---

## 2. Appliance Slot Allocation (`R` & `NKPR_PEAK_CAP = 6`)

In `calibrate.py`:
1. `compute_two_wave_peaks(draft_orders, menu, rules)` computes the per-appliance abundant peak over fixed sliding windows of width `w = min(N, 2 * NKPR_MAX_WAVE_SIZE)` (`w = 8`), capping each window's per-appliance peak at `NKPR_PEAK_CAP = 6` before averaging.
   - **Why fixed window + per-window cap:** Prevents total kitchen slots from growing with `N` at `L10..L20`, while keeping `C` large enough (~`16–18` at `K=4`) that Hamilton apportionment produces smooth, strictly non-increasing slot counts across `L4..L20` (`12.8 -> 11.7 -> 11.7 -> 10.2 -> 9.0 -> 9.0`).
2. `allocate_capacities(peaks, R, rng)` removes fraction `R` of spare slots $C = \sum (M_k - 1)$ via exact integer Hamilton largest-remainder apportionment (every appliance keeps $\ge 1$ slot).
3. Candidate rejection gate in `generate_nkpr_kitchen`: requires `C >= (1 if K == 1 else 3)` and `|R_actual - R| <= R_TOLERANCE + 0.06`.

**Why `K(L) = min(4, L)` matters for slots:** Because `K = 4` is constant from `L4` onward, increasing `R(L)` strictly tightens appliance slots across `L4..L20`. When `K` instead jumped `3 -> 4` at `L6`, `C` jumped upward at `L6` and caused `L6` to receive *more* slots than `L4`/`L5`.

---

## 3. Wave Partitioning, Sliding-Window CP-SAT, & Arrival Anchoring

### Zero-Freebie Wave Partition (`nkpr_wave_sizes`)
- For `N <= 6` (`L1..L3`): two balanced waves `(1,1)`, `(2,2)`, `(3,3)` driving strict `min_wip` scaling `1 -> 2 -> 3`.
- For `N > 6` (`L4+`): initial 4-order burst followed by uniform 2-order overlapping bursts `(4, 2, 2, ...)`. Every even `N` divides cleanly with **zero small remainder tail** (unlike `(4, 4, 2)` on `L5`, which created a 2-order freebie tail).

### Decoupled Cadence + Proportional Backlog Stabilizer (`generator.py`)
- Wave 0 starts at `t = 0`.
- Wave 1 starts at `t1 = max(20, round(dt_target * min(1.35, 1.0 + 0.35 * (len(waves[0]) - 2))))`.
- Each subsequent wave `wi + 2` is spaced from `t_next` by:
  ```python
  mean_sojourn_b = sum(po["sv"] - t_next for po in wb_pos) / len(wb_pos)
  excess = max(0.0, mean_sojourn_b - 90.0)
  step_b = max(18, int(round(dt_target + 0.65 * excess)))
  ```
  This prevents queue divergence on `L15`/`L20` without prematurely slowing `L4..L6`.

### Sliding-Window CP-SAT Objective (`exact_solver.py`)
`solve_sliding_wave_cpsat` solves up to 8 consecutive orders at a time against committed chef/appliance/hand/plate obstacle intervals, minimizing:

$$\text{obj} = 40 \cdot \max_i (\text{sv}_i - \text{arr}_i) \;+\; 10 \cdot \sum_i (\text{sv}_i - \text{arr}_i) \;+\; 8 \cdot \sum_i (\text{sv}_i - \text{ft}_i) \;+\; \text{makespan}$$

Each term plays a distinct, necessary role:
1. **`40 * max_sp` (soft minimax sojourn):** Prevents CP-SAT from deferring a single `t=0` order to `160–218s` while prioritizing easier recipes (eliminates outlier freebie windows without causing `INFEASIBLE` candidate hangs on `L10`/`L15`).
2. **`10 * sum(spans)` (total sojourn):** Keeps throughput maximal and avoids idle gaps.
3. **`8 * sum(active_spans)` (active span `sv - ft`):** Forces CP-SAT to push each order's `first_touch` (`ft`) right up to its critical-path start rather than touching one unblocked ingredient 60s early while waiting on a congested appliance.
4. **`makespan`:** Breaks ties cleanly.

### Witness-Anchored Hidden Arrivals (`generator.py`)
- For `P == 0` (`L1`): all orders arrive at `t = 0`, with `deadline_tick = max(serial_serve_tick[i] + 15, serve_tick[i] + pad_s)` (guaranteed 100% serial-solvable).
- For `P > 0` (`L2+`):
  - Wave-0 orders remain at `arrival_tick = 0`.
  - Hidden orders are anchored to `arrival_tick = max(o.arrival_tick, first_touch[oid] - lead_s)` with `deadline_tick = serve_tick[oid] + pad_s`.
  - Because `o.arrival_tick <= first_touch[oid]` and `lead_s >= 0`, every witness action occurs at `t >= first_touch[oid] >= arrival_tick`, **guaranteeing 100% causal witness replay** while locking `avg_order_window_s` to `70–86s` across `L2..L20` and eliminating advance-notice clairvoyance leaks for online agents.

---

## 4. Empirically Validated Offline Proxies

From a 47-instance / 150-episode correlation audit against live CLI and OpenRouter runs:
- **Small LLMs** (e.g., `gpt-6-luna`): tracked by **`oracle_wip_1`** ($r = 0.84$) and **`sequential`** ($r = 0.80$).
- **Mid-tier & All-LLM rank** (e.g., `haiku`, `sonnet`): tracked by **`greedy_overlap`** (#1 overall rank $\rho = 0.74$) and **`smart_online`**.
- **Frontier LLMs** (e.g., `opus`, `gpt-6.2-sol`, `gemini-4-neon`): tracked 1-to-1 by **`online_mpc`** (MAE $= 0.066$ across all instances).
- **Anti-triage invariant:** `smart_triage <= smart_online + 0.085` (always compare `SmartTriage` against `SmartOnline`, never against `GreedyOverlap`).

---

## 5. Failure Modes & Anti-Patterns (Do Not Re-Introduce)

1. **Witness-anchoring paradox / Little's Law bloat:** Each `K=4` order requires ~`153` appliance-slot-seconds. Crushing slots too low (`NKPR_PEAK_CAP=5` + high `R`) or omitting `active_spans` forces CP-SAT to serialize and inflates `avg_order_window_s > 120s`, which *helps* mid-tier LLMs ($r = +0.57$ with `avg_win` on $N \ge 6$) and inverts `L10`/`L15`.
2. **Self-canceling overlap pacing (`t_next = wb_ms - overlap_s`):** As `R` shrinks slots, `wb_ms` grows faster than `overlap_s`, pushing waves *further apart* (`105s -> 112s -> 118s`) and leaving idle gaps on `L6`. Always drive cadence from `wave_cadence_for_p(P)` instead.
3. **Hard `max_sojourn` constraint inside CP-SAT:** Adding `model.Add(sp <= 115..130)` causes `L10`/`L15` candidate generation to hang or exhaust `max_candidates=120`. Use the soft `40 * max_sp` minimax objective term instead.
4. **Slowing `K(L)` to `(L + 2) // 2` + `P(L)` to `(L - 1)/(L + 2)`:** Made `L4` (`K=3`) easier than `L3` on live LLMs and caused slots to jump *up* at `L6` (`K: 3 -> 4`).
5. **Evaluating only `avg_win` without `max_win` and sample `arrs`/`wins`:** Eight tight hidden orders (`65s`) can hide two `160–218s` `t=0` freebies while keeping `avg_win = 83s`. Always inspect `max_win` and per-order `wins`.

---

## 6. Safe Re-Tuning Checklist

If you ever adjust constants in `schema.py`, `generator.py`, or `exact_solver.py`:
1. **Leave `burn_window_for_p` untouched** unless intentionally changing burn physics across all tiers.
2. **Inspect per-order `arrs`, `dls`, `wins`, and `max_w`** on sample `L3..L6` instances — verify no `160+s` `t=0` freebies and verify `L3` is strictly easier than `L4`.
3. **Verify `L1..L20` offline proxy monotonicity** (`OnlineMPC` strictly dropping `L3 > L4 > L5 > L6 > L10 > L15` with `L4 - L6 >= 0.10`, `SmartOnline` strictly dropping `L1..L6`, `tr <= sm + 0.085`, `avg_win <= 120.0` on all `L1..L20`, `K=4` slots non-increasing `L4 > L5 >= L6 > L10 > L15 >= L20`, `0` invalids/burns).
4. **Run the 4 targeted unit/CLI tests** (and never weaken assertions to make a sweep pass):
   ```bash
   python -m unittest \
     tests.test_v4.TestV4PersistenceVerificationAndSQLite.test_v4_difficulty_ladder_monotonicity \
     tests.test_v4.TestV4PersistenceVerificationAndSQLite.test_level_ladder_verify_roundtrip_and_solo_l_setdefault_fix \
     tests.test_v4.TestV4PersistenceVerificationAndSQLite.test_empty_turn_nudge_and_more_orders_pending \
     tests.test_v4_local_cli
   ```
5. **Confirm on a 2-seed live OpenRouter slice** (`L1–L6` low-effort + `L4–L6` medium-effort with `--workers 1`) before committing.

---

## 7. Known Design Bug / Follow-Up (`kpr-v2`)

- **4-hand simultaneous-plating cap artificially saturates `K` at 4:** In `kpr-v1`, `plate(recipe_id)` requires holding *every* prepared ingredient of a recipe in the chef's hands at the exact same tick (`MAX_HANDS = 4`). That forces `recipes.py` to cap recipe size at `4` ingredients (`for size in (2, 3, 4)`), which in turn makes `K >= 5` (`n_prep = K + 1 >= 6`) combinatorially infeasible on many kitchens and prevents `K` from scaling past `L4`.
- **Planned fix (`kpr-v2`):** Replace simultaneous all-in-hand plating with **incremental counter plating** (placing finished ingredients onto an active plate at the plating station one or more at a time) — or decouple `max_hands` as a function of `K` — then expand `SUPPORTED_K` beyond `4` and re-tune the ladder.

