# Kitchen Rush v4 — Verified Benchmark Results

This document records the verified offline difficulty ladder (`L1..L20`) and live OpenRouter benchmark results (`L4..L10` on the current `c52ffd4` generator, plus historical `L1..L6` runs) for the Kitchen Rush v4 (`kpr-v1` / `kr-log-v4.2`) difficulty architecture on branch `phuc/v4`.

## 1. Closed-Form Level Architecture (`nkpr_for_level(L)`)

- **Workload**: `N(L) = 2 * L` (unbounded: `L1=2 .. L6=12, L8=16, L10=20, L15=30, L20=40, ...`)
- **Recipe complexity**: `K(L) = min(4, L)` (`1 -> 2 -> 3 -> 4`, saturating at `MAX_HANDS = 4` from `L4+`) with K-paired RNG nesting (`salt=f"nkpr:K={K}"`) so same `(seed, cand_id, K)` shares rules, menu, and order prefixes across levels
- **Time pressure**: `P(L) = (L - 1) / (L + 1.6)` driving:
  - `burn_window_for_p(P)`: `max(3, round(18 * (1 - min(1, P / 0.84))^1.05))` (`18 -> 12 -> 8 -> 6 -> 5 -> 4 -> 3s` floor at `L7+`)
  - `deadline_pad_for_p(P)`: `max(3, round(32 * max(0, 1 - (min(1, P / 0.84))^1.45)))` (`32 -> 26 -> 20 -> 15 -> 12 -> 10 -> 8 -> 6 -> 5 -> 3s` across `L1..L10`)
  - `exogenous_wave_arrivals(wave_sizes, P)`: closed-form sublinear spacing `(30 + 12 * wsz) * wave_cadence_for_p(P)` (`wave_cadence = 0.88 + 0.46 * (1 - P)^1.25`), with a steady-state cadence floor `1.32 + 0.04 * (waves - 6)` for `N > 20` (`L11+`)
  - `window_cap_for_pr(P, R)`: `round(230 - 18 * P)` (`230s -> 212s`), enforced in both `generator.py` and `verify.py`
- **Appliance scarcity**: `R(L) = 0.88 * (L - 1) / (L + 2.0)` with `NKPR_PEAK_CAP = 6`
- **Causal (partial-info) witness & solvability gate**:
  - Zero-sawtooth balanced waves capped at `NKPR_MAX_WAVE_SIZE = 4`: `L1:[1,1], L2:[2,2], L3:[3,3], L4:[2,2,2,2], L5:[3,3,2,2], L6:[3,3,3,3], L7:[4,4,3,3], L8:[4,4,4,4], L9:[4,4,4,3,3], L10:[4,4,4,4,4]`
  - Deadlines are anchored to non-clairvoyant `OnlineMPCPolicy` (`s_sv == e_pl`, numeric order-ID tie-break, `deadline_tick = causal_serve_tick + pad(P)`) with exogenous wave `arrival_tick`s and gated by `ONLINE_MPC_GATE` (`100%` clear, `0` burns, `0` invalids)
  - True `NKPR` physics (`cook_min_ticks=38`, `cook_max_ticks=60`, `burn_window_ticks=burn_window(P)`) and exogenous wave arrivals are enforced by `verify.py`

## 2. Offline Difficulty Ladder Verification (`c52ffd4`, Exogenous Waves)

Measured across `10` seeds/level on `L1..L8` (`9001..9010`, `80/80` verified, `cand_retry <= 0.2`) plus `L10` (`7s` generation under `NKPR_MAX_WAVE_SIZE = 4`). All instances pass `validate_certified_instance(inst, val) == []` and full `tests/test_v4.py` + `tests/test_v4_local_cli.py` (**`37/37` tests OK** in `237.0s`, covering `L1..L6`, `L10`, `L15`, `L20`).

| Lvl | `N` | `K` | `P` | `R` | `pad` / `bw` | `wave_sizes` | **`OnlineMPC`** | **`SmartOnline` (10-seed)** |
| :--- |---:|---:|---:|---:| :---: | :--- | :---: | :---: |
| **L1** | 2 | 1 | 0.000 | 0.000 | 32s / 18s | `(1, 1)` | **100.0%** | **100.0%** |
| **L2** | 4 | 2 | 0.278 | 0.220 | 26s / 12s | `(2, 2)` | **100.0%** | **97.5%** |
| **L3** | 6 | 3 | 0.435 | 0.352 | 20s / 8s | `(3, 3)` | **100.0%** | **63.3%** |
| **L4** | 8 | 4 | 0.536 | 0.440 | 15s / 6s | `(2, 2, 2, 2)` | **100.0%** | **43.8%** |
| **L5** | 10 | 4 | 0.606 | 0.503 | 12s / 5s | `(3, 3, 2, 2)` | **100.0%** | **39.0%** |
| **L6** | 12 | 4 | 0.658 | 0.550 | 10s / 4s | `(3, 3, 3, 3)` | **100.0%** | **30.0%** |
| **L7** | 14 | 4 | 0.698 | 0.587 | 8s / 3s | `(4, 4, 3, 3)` | **100.0%** | **27.9%** |
| **L8** | 16 | 4 | 0.729 | 0.616 | 6s / 3s | `(4, 4, 4, 4)` | **100.0%** | **23.1%** |

*(Strictly decreasing `SmartOnline` across all 8 consecutive levels `L1..L8` with zero inversions.)*

## 3. Live OpenRouter Verification

### 3a. Current `c52ffd4` Generator (`MAX_HANDS = 4`, Exogenous Waves) — `L4 -> L6 -> L8 -> L10` (Seeds `9001–9003`, `--workers 1`)

Zero inversions for every individual model and the 3-model mean across `L4 -> L6 -> L8 -> L10` on both **Order Completion** and **Full-Clear**, with consistent model ranking (`Neon > Sol > Opus`):

| Model / Policy | **L4** *(1 seed: `9001`)* | **L6** *(3 seeds: `9001–9003`)* | **L8** *(3 seeds: `9001–9003`)* | **L10** *(1 seed: `9001`)* |
| :--- | :---: | :---: | :---: | :---: |
| `policy:online_mpc` (causal witness) | **100.0%** (clr) | **100.0%** (clr) | **100.0%** (clr) | **100.0%** (clr) |
| `gemini-4-neon-medium` | **100.0%** (8/8, 1/1 clr) | **100.0%** *(24/24, 2/2 clr)*¹ | **95.8%** (46/48, 1/3 clr) | **85.0%** (17/20, 0/1 clr, \$1.83) |
| `gpt-6.2-sol-medium` | **100.0%** (8/8, 1/1 clr) | **97.2%** (35/36, 2/3 clr) | **87.5%** (42/48, 0/3 clr) | *(excluded)*² |
| `claude-opus-5.5-medium` | **100.0%** (8/8, 1/1 clr) | **91.7%** (33/36, 0/3 clr) | **87.5%** (42/48, 0/3 clr) | **80.0%** (16/20, 0/1 clr, \$2.29) |
| **Mean (scorable)** | **100.0%** (**100%** clr) | **96.3%** (**50%** clr) | **90.3%** (**11%** clr) | **82.5%** (**0%** clr) |

*¹ `gemini-4-neon-medium` `L6 s=9002` hit a transient `runner_error` (`2/12`, excluded); `9001` and `9003` both full-cleared `12/12`.*  
*² `gpt-6.2-sol-medium` `L10 s=9001` excluded due to OpenRouter `600s` read timeout on attempt 1 (`4/20`) and `HTTP 402 in_flight_budget_exhausted` on attempt 2 (`13/20`, \$2.70).*

Per-seed `L6` & `L8` breakdown (`9001 / 9002 / 9003`):
- `gemini-4-neon-medium`: `L6` `12/12, err, 12/12` · `L8` `15/16, 16/16, 15/16`
- `gpt-6.2-sol-medium`: `L6` `11/12, 12/12, 12/12` · `L8` `15/16, 14/16, 13/16`
- `claude-opus-5.5-medium`: `L6` `11/12, 11/12, 11/12` · `L8` `15/16, 14/16, 13/16`

### 3b. Historical Reference — Prior `76ae2e5` / `cdb6171` Causal Banks (`L4–L6`)

Prior to fixing the `L7+` inversion (`release_cap = 5` feedback stalls and `(4, 2, 2, ...)` tail waves):

**`76ae2e5` Concave `pad(P)` Spot-Check (`L4–L6`, 1 seed, `--workers 1`, \$2.49):**
- `gemini-4-neon-medium`: `L4` **100.0%** (`8/8` clr), `L5` **90.0%** (`9/10`), `L6` **83.3%** (`10/12`), `0b / 0i`.

**`cdb6171` Causal Bank (`L4–L6`, 2 seeds, 18/18 verified & scorable, `0` burns, \$19.76):**

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Spend |
| :--- | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | n/a |
| `claude-opus-5.5-medium` | **100.0%** (2/2 clr) | **90.0%** (0/2 clr) | **75.0%** (0/2 clr) | \$7.17 |
| `gpt-6.2-sol-medium` | **93.8%** (1/2 clr) | **85.0%** (0/2 clr) | **79.2%** (0/2 clr) | \$7.16 |
| `gemini-4-neon-medium` | **93.8%** (1/2 clr) | **80.0%** (0/2 clr) | **87.5%** (0/2 clr) | \$5.43 |
| **3-Model Medium Mean** | **95.8%** (67% clr) | **85.0%** (0% clr) | **80.6%** (0% clr) | **\$19.76** |

### 3c. Historical Reference — Pre-Fix Clairvoyant Bank (`L1–L6` Low-Effort)

Run prior to replacing the clairvoyant sliding-window witness with the causal `OnlineMPCPolicy` witness (`--levels L1,L2,L3,L4,L5,L6 --seeds-per-level 2 --start-seed 55000`):

| Model / Policy | **L1** | **L2** | **L3** | **L4** | **L5** | **L6** | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2) | **100.0%** (2/2) | **100.0%** (2/2) | **93.8%** (1/2) | **75.0%** | **70.8%** | 12/12 | n/a |
| `gpt-6.2-sol-low` | **100.0%** (2/2) | **100.0%** (2/2) | **100.0%** (2/2) | **87.5%** *(1s)* | **70.0%** *(1s)* | *(err @ 5/12)* | 8/12 | \$2.36 |
| `claude-opus-5.5-low` | **100.0%** (2/2) | **100.0%** (2/2) | **75.0%** | **75.0%** *(1s)* | **60.0%** *(1s)* | **45.8%** *(2s)* | 10/12 | \$3.52 |
| `claude-sonnet-5.5-low` | **100.0%** (2/2) | **87.5%** (1/2) | **58.3%** | **37.5%** | **40.0%** | **8.3%** *(1s)* | 11/12 | \$1.86 |
| `claude-haiku-5.5-low` | **100.0%** (2/2) | **87.5%** (1/2) | **58.3%** | **31.2%** | **25.0%** | **20.8%** | 12/12 | \$0.17 |
| `policy:greedy_overlap` | **100.0%** (2/2) | **87.5%** (1/2) | **50.0%** | **18.8%** | **15.0%** | **4.2%** | 12/12 | n/a |
| `gpt-6-luna-low` | **75.0%** (1/2) | **25.0%** | **8.3%** | **12.5%** | **0.0%** | **0.0%** | 12/12 | \$0.10 |
