# Kitchen Rush v4 — Verified Benchmark Results

This document records the verified offline difficulty ladder (`L1..L20`) and live OpenRouter benchmark results (`L1..L6`) for the Kitchen Rush v4 (`kpr-v1` / `kr-log-v4.2`) difficulty architecture on branch `phuc/v4`.

## 1. Closed-Form Level Architecture (`nkpr_for_level(L)`)

- **Workload**: `N(L) = 2 * L` (unbounded: `L1=2 .. L6=12, L10=20, L15=30, L20=40, ...`)
- **Recipe complexity**: `K(L) = min(4, L)` (`1 -> 2 -> 3 -> 4`, saturating at the 4-hand cap from `L4+`)
- **Time pressure**: `P(L) = (L - 1) / (L + 1.0)` driving `burn_window_for_p(P)` (`18 > 11 > 8 > 6 > 5 > 4 > 3 > 2 > 1`s), concave `deadline_pad_for_p(P)` (`32 -> 26 -> 19 -> 13 -> 9 -> 5 -> 4`s floor via `NKPR_PAD_CUTOFF_P = 0.78`, `NKPR_PAD_EXPONENT = 2.00`, `NKPR_PAD_MIN_TICKS = 4`), and `wave_cadence_for_p(P)` (`18.0 + 68.0 * (1 - P)^1.40`)
- **Appliance scarcity**: `R(L) = 0.80 * (L - 1) / (L + 1.0)` with `NKPR_PEAK_CAP = 6`
- **Causal (partial-info) witness & solvability gate**:
  - Zero-freebie waves: `(1,1)`, `(2,2)`, `(3,3)` for `L1..L3`; `(4, 2, 2, ...)` for `L4+`, released online via `wave_cadence_for_p(P)` with active-order release cap `5`
  - Deadlines are anchored to non-clairvoyant `OnlineMPCPolicy` (numeric order-ID tie-break so `O10–O12` never preempt `O2–O9`, `deadline_tick = causal_serve_tick + pad(P)`) with unshifted wave `arrival_tick`s and gated by `ONLINE_MPC_GATE` (requiring both witness replay and live tight-deadline `OnlineMPCPolicy` to clear `100%` with `0` burns / `0` invalids)
  - True `NKPR` physics (`cook_min_ticks=38`, `cook_max_ticks=60`, `burn_window_ticks=burn_window(P)`) are stamped onto `instance.physics` and enforced by `verify.py`

## 2. Offline Difficulty Ladder Verification (Post-Fix Causal Witness)

Measured across `8` seeds/level on `L1..L6` (`55000..55007`, `48` kitchens total). All instances pass `validate_certified_instance(inst, val) == []` and full `tests/test_v4.py` (`34/34` tests OK, covering `L1..L6`, `L10`, `L15`, `L20`).

| Lvl | N | K | P | R | `pad`/`bw` | Gen (s) | Avg Win (s) | **`OnlineMPC` (ord / clr)** | `SmartOnline` | `EDD` | `Sequential` |
| :--- |---:|---:|---:|---:| :---: |---:|---:| :---: | :---: | :---: | :---: |
| **L1** | 2 | 1 | 0.000 | 0.000 | 32s / 18s | 0.02s | 103.5s | **100.0% / 100.0%** | 100.0% | 100.0% | 100.0% |
| **L2** | 4 | 2 | 0.333 | 0.267 | 26s / 11s | 0.10s | 90.3s | **100.0% / 100.0%** | 90.6% | 90.6% | 31.2% |
| **L3** | 6 | 3 | 0.500 | 0.400 | 19s / 8s | 0.79s | 94.4s | **100.0% / 100.0%** | 62.5% | 62.5% | 20.8% |
| **L4** | 8 | 4 | 0.600 | 0.480 | 13s / 6s | 2.51s | 97.4s | **100.0% / 100.0%** | 29.7% | 31.2% | 17.2% |
| **L5** | 10 | 4 | 0.667 | 0.533 | 9s / 5s | 2.04s | 95.9s | **100.0% / 100.0%** | 33.8% | 36.2% | 12.5% |
| **L6** | 12 | 4 | 0.714 | 0.571 | 5s / 4s | 3.78s | 92.2s | **100.0% / 100.0%** | 24.0% | 26.0% | 11.5% |

## 3. Live OpenRouter Verification

### 3a. Concave `pad(P)` + Numeric Sort Fix — `gemini-4-neon-medium` Spot-Check (`L4–L6`, 1 seed, `--workers 1`)

`3/3` planned, `3/3` verified, `3/3` scorable (`0` invalids, `0` burns, total spend `\$2.49`):

| Model | **L4** `(pad=13s)` | **L5** `(pad=9s)` | **L6** `(pad=5s)` | Burns / Invalids | Spend |
| :--- | :---: | :---: | :---: | :---: | ---: |
| `gemini-4-neon-medium` | **100.0%** (8/8 clr) | **90.0%** (9/10) | **83.3%** (10/12) | `0b / 0i` | \$2.49 |

### 3b. Causal Bank (`cdb6171`, `pad` floor 4s) — Full 18/18 Frontier Medium-Effort (`L4–L6`, 2 seeds, `--workers 1`)

`18/18` planned, `18/18` verified, `18/18` scorable (`0` burns across all 18 episodes, total spend `\$19.76`):

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Spend |
| :--- | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | n/a |
| `claude-opus-5.5-medium` | **100.0%** (2/2 clr) | **90.0%** (0/2 clr) | **75.0%** (0/2 clr) | \$7.17 |
| `gpt-6.2-sol-medium` | **93.8%** (1/2 clr) | **85.0%** (0/2 clr) | **79.2%** (0/2 clr) | \$7.16 |
| `gemini-4-neon-medium` | **93.8%** (1/2 clr) | **80.0%** (0/2 clr) | **87.5%** (0/2 clr) | \$5.43 |
| **3-Model Medium Mean** | **95.8%** (67% clr) | **85.0%** (0% clr) | **80.6%** (0% clr) | **\$19.76** |
| `policy:sequential` | 12.5% (0/2 clr) | 10.0% (0/2 clr) | 12.5% (0/2 clr) | n/a |

### 3c. Pre-Fix Clairvoyant Bank (Historical Reference, `L1–L6` Low-Effort)

Run prior to replacing the clairvoyant sliding-window witness with the causal `OnlineMPCPolicy` witness (`--levels L1,L2,L3,L4,L5,L6 --seeds-per-level 2 --start-seed 55000`; `L1–L3` are unchanged by the fix, while `L4–L6` previously suffered from clairvoyance oven-slot traps and `OnlineMPC`'s `wait(10)` bug):

| Model / Policy | **L1** `(2,1,0.00,0.00)` | **L2** `(4,2,0.33,0.27)` | **L3** `(6,3,0.50,0.40)` | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **93.8%** (1/2 clr) | **75.0%** | **70.8%** | 12/12 | n/a |
| `gpt-6.2-sol-low` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **87.5%** *(1 seed)* | **70.0%** *(1 seed)* | *(err @ 5/12)* | 8/12 | \$2.36 |
| `claude-opus-5.5-low` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **75.0%** | **75.0%** *(1 seed)* | **60.0%** *(1 seed)* | **45.8%** *(2 seeds)* | 10/12 | \$3.52 |
| `claude-sonnet-5.5-low` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **58.3%** | **37.5%** | **40.0%** | **8.3%** *(1 seed; s2 err @ 2/12)* | 11/12 | \$1.86 |
| `claude-haiku-5.5-low` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **58.3%** | **31.2%** | **25.0%** | **20.8%** | 12/12 | \$0.17 |
| `policy:greedy_overlap` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **50.0%** | **18.8%** | **15.0%** | **4.2%** | 12/12 | n/a |
| `gpt-6-luna-low` | **75.0%** (1/2 clr) | **25.0%** | **8.3%** | **12.5%** | **0.0%** | **0.0%** | 12/12 | \$0.10 |

### 3d. Pre-Fix Clairvoyant Bank — Frontier Medium-Effort (`L4–L6`, Historical Reference)

`18/18` planned, `18/18` verified, `18/18` scorable (`0` errors, `0` empty turns, `2` truncated turns total across 18 episodes, total spend `\$17.41`):

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | ---: |
| `gemini-4-neon-medium` | **100.0%** (2/2 clr, `0i/0b`) | **95.0%** (1/2 clr, `0i/0b`) | **79.2%** (0/2 clr, `0i/0b`) | 6/6 | \$6.03 |
| `claude-opus-5.5-medium` | **87.5%** (1/2 clr) | **70.0%** (0/2 clr) | **79.2%** (0/2 clr) | 6/6 | \$6.15 |
| `gpt-6.2-sol-medium` | **62.5%** *(4/8 w/ 6b, 6/8)* | **80.0%** *(8/10, 8/10)* | **66.7%** *(7/12, 9/12)* | 6/6 | \$5.23 |
| **3-Model Medium Mean** | **83.3%** (**50%** clr) | **81.7%** (**17%** clr) | **75.0%** (**0%** clr) | **18/18** | **\$17.41** |
| `policy:online_mpc` | **93.8%** (1/2 clr) | **75.0%** (0/2 clr) | **70.8%** (0/2 clr) | 6/6 | n/a |
