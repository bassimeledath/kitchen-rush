# Kitchen Rush v4 — Level Difficulty Parameterization & Tuning Guide

This guide documents **how Kitchen Rush v4 (`NKPR_CERTIFIED`) levels are parameterized**, **how the generator, causal `OnlineMPCPolicy` witness, exogenous wave pacing, and slot allocator interact**, **which failure modes to avoid**, and **how to safely re-tune or extend the ladder**.

Source-of-truth modules:
- Constants & closed-form curves: [`src/kitchenrush/v4/schema.py`](../../src/kitchenrush/v4/schema.py)
- Slot allocation (`compute_two_wave_peaks`, `allocate_capacities`): [`src/kitchenrush/v4/calibrate.py`](../../src/kitchenrush/v4/calibrate.py)
- Causal rolling-horizon MPC witness (`OnlineMPCPolicy`): [`src/kitchenrush/v4/heuristics.py`](../../src/kitchenrush/v4/heuristics.py)
- Instance generation & certification (`generate_nkpr_kitchen`): [`src/kitchenrush/v4/generator.py`](../../src/kitchenrush/v4/generator.py)
- Replay & physics/wave/window-cap verification (`validate_certified_instance`): [`src/kitchenrush/v4/verify.py`](../../src/kitchenrush/v4/verify.py)
- CI monotonicity & structural gates (`test_v4_difficulty_ladder_monotonicity`): [`tests/test_v4.py`](../../tests/test_v4.py)
- Verified offline & live OpenRouter results: [`docs/v4/BENCHMARK_RESULTS.md`](./BENCHMARK_RESULTS.md)

---

## 1. Closed-Form 4-Knob Parameterization (`nkpr_for_level(L)`)

Every level $L \ge 1$ (`L1, L2, ..., L10, L15, L20, ...`) is mapped deterministically to four orthogonal coordinates $(N, K, P, R)$ with **zero hidden per-level lookup tables**:

$$N(L) = 2L, \qquad K(L) = \min(4,\, L), \qquad P(L) = \frac{L - 1}{L + 1.6}, \qquad R(L) = 0.88 \cdot \frac{L - 1}{L + 2.0}$$

Why **extended hyperbolic** $(L - 1)/(L + 1.6)$ and $0.88 \cdot (L - 1)/(L + 2.0)$ instead of half-life `1.0`:
- Half-life `1.0` saturated `P`, `R`, `burn_window`, and `pad` by `L6`, leaving `L7..L10` flat and prone to inversions.
- Extended half-lives (`1.6` for `P`, `2.0` for `R`) preserve clean, strictly monotonic separation across `L1..L10+` while keeping `L1..L4` sharply separated via $K = 1 \to 2 \to 3 \to 4$.

### Derived Physics Curves (Pure Functions of $P$)

Fixed universal physics across all $L \ge 1$: randomized cook time `[38s, 60s]` (`NKPR_COOK_MIN_TICKS=38`, `NKPR_COOK_MAX_TICKS=60`), `MAX_HANDS = 4`, `MAX_BATCH_CALLS = 8`, `NKPR_MAX_WAVE_SIZE = 4`, action/turn cap `max_actions_for_n(N) = max(160, 30 * N)`.

| Function | Formula (`schema.py`) | Role |
| :--- | :--- | :--- |
| `burn_window_for_p(P)` | `max(3, round(18 * (1 - min(1, P / 0.84)) ** 1.05))` | Tightens pickup/burn tolerance from `18s` (`L1`) down to `3s` (`L7+`) without causing `L15+` CP-SAT burn failures. |
| `deadline_pad_for_p(P)` | `max(3, round(32 * max(0, 1 - (min(1, P / 0.84)) ** 1.45)))` | Extra slack above causal `OnlineMPCPolicy` `serve_tick`: `32 -> 26 -> 20 -> 15 -> 12 -> 10 -> 8 -> 6 -> 5 -> 3s` (`L1..L10`). |
| `wave_cadence_for_p(P)` | `0.88 + 0.46 * ((1 - P) ** 1.25)` | Exogenous wave-spacing scale factor strictly decreasing in `P` (`1.34 -> 0.88`). |
| `exogenous_wave_arrivals(ws, P)` | `acc += (30 + 12 * wsz) * scale` (`scale >= 1.32 + 0.04*(waves-6)` if `waves > 5`) | Closed-form wave arrival ticks decoupled from the witness solver, eliminating `release_cap` negative-feedback stalls. |
| `window_cap_for_pr(P, R)` | `round(230.0 - 18.0 * P)` | Monotonically non-increasing per-order arrival-to-deadline ceiling (`230s -> 212s`), enforced in generator & verifier. |

### Reference Coordinate Table (`L1..L20`)

| Level | `N` | `K` | `P` | `R` | `bw` | `pad` | `cap` | `cadence` | `wave_sizes` | `wave_arrivals` |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| **L1** | 2 | 1 | 0.000 | 0.000 | 18 s | 32 s | 230 s | 1.340 | `(1, 1)` | `(0, 0)` |
| **L2** | 4 | 2 | 0.278 | 0.220 | 12 s | 26 s | 225 s | 1.186 | `(2, 2)` | `(0, 64)` |
| **L3** | 6 | 3 | 0.435 | 0.352 | 8 s | 20 s | 222 s | 1.105 | `(3, 3)` | `(0, 73)` |
| **L4** | 8 | 4 | 0.536 | 0.440 | 6 s | 15 s | 220 s | 1.056 | `(2, 2, 2, 2)` | `(0, 57, 114, 171)` |
| **L5** | 10 | 4 | 0.606 | 0.503 | 5 s | 12 s | 219 s | 1.024 | `(3, 3, 2, 2)` | `(0, 68, 135, 190)` |
| **L6** | 12 | 4 | 0.658 | 0.550 | 4 s | 10 s | 218 s | 1.000 | `(3, 3, 3, 3)` | `(0, 66, 132, 198)` |
| **L7** | 14 | 4 | 0.698 | 0.587 | 3 s | 8 s | 217 s | 0.983 | `(4, 4, 3, 3)` | `(0, 77, 153, 218)` |
| **L8** | 16 | 4 | 0.729 | 0.616 | 3 s | 6 s | 217 s | 0.970 | `(4, 4, 4, 4)` | `(0, 76, 151, 227)` |
| **L9** | 18 | 4 | 0.755 | 0.640 | 3 s | 5 s | 216 s | 0.959 | `(4, 4, 4, 3, 3)` | `(0, 75, 150, 225, 288)` |
| **L10** | 20 | 4 | 0.776 | 0.660 | 3 s | 3 s | 216 s | 0.951 | `(4, 4, 4, 4, 4)` | `(0, 74, 148, 223, 297)` |
| **L15** | 30 | 4 | 0.843 | 0.725 | 3 s | 3 s | 215 s | 1.400* | `(4,4,4,4,4,4,3,3)` | `(0, 109, ..., 748)` |
| **L20** | 40 | 4 | 0.880 | 0.760 | 3 s | 3 s | 214 s | 1.480* | `(4,) * 10` | `(0, 115, ..., 1039)` |

*\* High-tier steady-state floor `max(1.32 + 0.04 * (waves - 6), wave_cadence_for_p(P))` applies only for `waves > 5` (`N > 20`, `L11+`) to prevent supercritical queue blowup on 8-slot kitchens while leaving `L1..L10` bit-for-bit unchanged.*

---

## 2. Appliance Slot Allocation (`R` & `NKPR_PEAK_CAP = 6`)

In `calibrate.py`:
1. `compute_two_wave_peaks(draft_orders, menu, rules)` computes the per-appliance abundant peak over fixed sliding windows of width `w = min(N, 2 * NKPR_MAX_WAVE_SIZE)` (`w = 8`), capping each window's per-appliance peak at `NKPR_PEAK_CAP = 6` before averaging.
2. `allocate_capacities(peaks, R, rng)` removes fraction `R` of spare slots $C = \sum (M_k - 1)$ via exact integer Hamilton largest-remainder apportionment (every appliance keeps $\ge 1$ slot).
3. Candidate rejection gate in `generate_nkpr_kitchen`: requires `C >= (1 if K == 1 else 3)` and `|R_actual - R| <= R_TOLERANCE + 0.06`.

---

## 3. Exogenous Waves, K-Paired RNG, & Causal `OnlineMPCPolicy` Witness

### Zero-Sawtooth Balanced Wave Partition (`nkpr_wave_sizes`)
- For `N <= 6` (`L1..L3`): two balanced waves `(1,1)`, `(2,2)`, `(3,3)` driving strict `min_wip` scaling `1 -> 2 -> 3`.
- For `N > 6` (`L4+`): balanced waves capped at `NKPR_MAX_WAVE_SIZE = 4` (`n_waves = max(4, ceil(N / 4))`, distributing `N` evenly across `n_waves` with larger waves first). Every level from `L4` (`2,2,2,2`) through `L8` (`4,4,4,4`) and `L10` (`4,4,4,4,4`) increases wave density smoothly without repeating easy 2-order tail waves.

### Exogenous Wave Arrivals (`exogenous_wave_arrivals`)
- Wave arrival ticks are computed purely in closed form from `(wave_sizes, P)` **before** running the witness solver (`_run_causal_online_witness`), and verified verbatim by `verify.py`.
- Decoupling wave arrivals from witness completion eliminates the `release_cap = 5` negative-feedback loop (where harder kitchens delayed subsequent waves, stretching `avg_order_window_s` to `109s` and inverting `L7+`).

### K-Paired RNG Nesting & Causal Solvability Gate (`generator.py`, `heuristics.py`)
- `rng = _deterministic_rng(seed, cand_id, config_version, salt=f"nkpr:K={K}")` guarantees that across `K=4` levels (`L4..L20`), the same `(seed, cand_id)` shares identical ingredient rules, recipe menu, and order prefix, reducing cross-level seed variance.
- Deadlines are anchored to non-clairvoyant `OnlineMPCPolicy` (with tight serve-on-plate constraint `s_sv == e_pl` and numeric order-ID tie-break): `deadline_tick = causal_serve_tick + pad(P)` (and `max(serial_serve_tick + 15, serve_tick + pad(0))` at `L1`).
- Every certified instance must pass `WINDOW_CAP` (`max_order_window <= window_cap_for_pr(P, R)`), lossless `WITNESS_REPLAY`, and `ONLINE_MPC_GATE` (live tight-deadline `OnlineMPCPolicy` clearing `100%` with `0` burns and `0` invalids).

---

## 4. Failure Modes & Anti-Patterns (Do Not Re-Introduce)

1. **`release_cap = 5` feedback pacing:** Delaying wave releases whenever `active_orders >= 5` created a negative feedback loop on `L7+`, pushing waves further apart as kitchens got harder and inverting `L7`/`L8`. Keep wave arrivals strictly exogenous.
2. **Repeated 2-order tail waves `(4, 2, 2, ...)`:** Diluted concurrency across `L5..L10` so `L7`/`L8` felt easier than `L6`. Keep balanced waves capped at `4`.
3. **Removing `MAX_HANDS = 4` (`MAX_HANDS = None`):** Eliminated hand/burn contention — frontier models got `0` burns through `L10` even at `bw = 2s` and full-cleared `L8`. Always keep `MAX_HANDS = 4`.
4. **Raising `MAX_HANDS = 5` + `K = min(5, L)` (or `NKPR_MAX_WAVE_SIZE = 5` under `MAX_HANDS = 4`):** `K = 5` (6 prep ops/order) bloated `avgW` to `106s`, slowed `L8` 4× (`cand = 1.4`), and stalled `L9 > 2m`; 5-order waves under `MAX_HANDS = 4` stalled `L10 > 3m`.
5. **Witness-anchoring paradox / Little's Law bloat:** Crushing slots too low or allowing `avg_order_window_s > 120s` *helps* mid-tier LLMs and inverts higher tiers.
6. **Half-life `1.0` saturation:** `P(L) = (L - 1) / (L + 1.0)` saturated `pad`/`bw`/`R` by `L6`; keep the extended half-lives (`1.6` / `2.0`).

---

## 5. Safe Re-Tuning Checklist

If you ever adjust constants in `schema.py`, `generator.py`, or `heuristics.py`:
1. **Verify `L1..L10` 10-seed offline monotonicity** (`SmartOnline` strictly decreasing `L1..L8`, `OnlineMPC = 100%`, `cand_retry <= 0.3`, `avg_win <= 120s`).
2. **Run the full test suite** (`37/37` tests — never weaken assertions to make a sweep pass):
   ```bash
   PYTHONPATH=src python -m unittest tests.test_v4 tests.test_v4_local_cli -v
   ```
3. **Confirm on a live OpenRouter slice** (`L4, L6, L8, L10` with `--workers 1`) before committing.

---

## 6. Known Design Note (`kpr-v2` Follow-Up)

- **4-hand simultaneous-plating cap saturates `K` at 4:** In `kpr-v1`, `plate(recipe_id)` requires holding all prepared ingredients of a recipe in the chef's hands at the same tick (`MAX_HANDS = 4`), capping `K <= 4`. A future `kpr-v2` could add incremental counter plating if scaling `K >= 5` is desired without removing hand contention.
