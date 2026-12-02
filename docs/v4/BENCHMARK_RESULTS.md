# Kitchen Rush v4 — Verified Benchmark Results

This document records the verified offline difficulty ladder (`L1..L20`) and live OpenRouter benchmark results (`L1..L6`) for the Kitchen Rush v4 (`kpr-v1` / `kr-log-v4.2`) difficulty architecture on branch `phuc/v4`.

## 1. Closed-Form Level Architecture (`nkpr_for_level(L)`)

- **Workload**: `N(L) = 2 * L` (unbounded: `L1=2 .. L6=12, L10=20, L15=30, L20=40, ...`)
- **Recipe complexity**: `K(L) = min(4, L)` (`1 -> 2 -> 3 -> 4`, saturating at the 4-hand cap from `L4+`)
- **Time pressure**: `P(L) = (L - 1) / (L + 1.0)` driving `burn_window_for_p(P)` (`18 > 11 > 8 > 6 > 5 > 4 > 3 > 2 > 1`s), `deadline_pad_for_p(P)` (`32 -> 19 -> 12 -> 7 -> 4 -> 2 -> 0`s), `arrival_lead_for_p(P)` (`12 -> 0`s), and `wave_cadence_for_p(P)` (`18.0 + 68.0 * (1 - P)^1.40`)
- **Appliance scarcity**: `R(L) = 0.80 * (L - 1) / (L + 1.0)` with `NKPR_PEAK_CAP = 6`
- **Wave pacing & CP-SAT witness**:
  - Zero-freebie waves: `(1,1)`, `(2,2)`, `(3,3)` for `L1..L3`; `(4, 2, 2, ...)` for `L4+`
  - 8-order CP-SAT sliding-window lookahead (`solve_sliding_wave_cpsat`) minimizing `40 * max_sp + 10 * sum(spans) + 8 * sum(active_spans) + ms` to prevent outlier `t=0` freebie windows while keeping active spans compact
  - Witness-anchored hidden arrivals (`max(o.arrival_tick, first_touch[oid] - lead_s)`), preserving 100% causal witness replay and eliminating queue-wait `avg_win` bloat across `L2..L20`

## 2. Offline Difficulty Ladder Verification (`L1..L20`)

Measured across `L1..L6` (`6` seeds/level: `95100..95605`), `L10` (`5` seeds), `L15` (`3` seeds), and `L20` (`1` seed). All instances pass `validate_certified_instance(inst, val) == []` with `0` invalids and `0` burns on the witness and `OnlineMPC`.

| Lvl | N | K | P | R | slots | pk_act | pk_wip | avg_win | max_w (mean/worst) | pad | bw | `seq` | `orw1` | `go` | `sm` | `tr` | **`mpc`** | **`mpc_clr`** | inv |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| L1 | 2 | 1 | 0.000 | 0.000 | 5.0 | 2.00 | 1.00 | 118.2 | 148 / 162 | 32 | 18 | 1.000 | 1.000 | 1.000 | 1.000 | 0.917 | **1.000** | **1.000** | 0 |
| L2 | 4 | 2 | 0.333 | 0.267 | 7.7 | 4.00 | 2.33 | 82.0 | 88 / 93 | 19 | 11 | 0.333 | 0.500 | 0.792 | 0.917 | 0.583 | **1.000** | **1.000** | 0 |
| L3 | 6 | 3 | 0.500 | 0.400 | 9.7 | 4.83 | 3.33 | 77.9 | 97 / 118 | 12 | 8 | 0.167 | 0.333 | 0.417 | 0.639 | 0.500 | **1.000** | **1.000** | 0 |
| L4 | 8 | 4 | 0.600 | 0.480 | 12.8 | 5.17 | 4.83 | 85.5 | 118 / 134 | 7 | 6 | 0.167 | 0.333 | 0.188 | 0.396 | 0.396 | **0.917** | **0.333** | 0 |
| L5 | 10 | 4 | 0.667 | 0.533 | 11.7 | 4.83 | 4.00 | 81.0 | 136 / 184 | 4 | 5 | 0.117 | 0.300 | 0.217 | 0.383 | 0.233 | **0.817** | **0.167** | 0 |
| L6 | 12 | 4 | 0.714 | 0.571 | 11.7 | 4.83 | 4.83 | 77.2 | 123 / 137 | 2 | 4 | 0.111 | 0.278 | 0.153 | 0.292 | 0.250 | **0.792** | **0.167** | 0 |
| L10 | 20 | 4 | 0.818 | 0.655 | 10.2 | 4.80 | 4.60 | 78.9 | 157 / 209 | 0 | 3 | 0.120 | — | 0.270 | 0.370 | 0.230 | **0.710** | **0.000** | 0 |
| L15 | 30 | 4 | 0.875 | 0.700 | 9.0 | 4.67 | 4.00 | 83.0 | 211 / 309 | 0 | 2 | 0.078 | — | 0.244 | 0.267 | 0.289 | **0.700** | **0.000** | 0 |
| L20 | 40 | 4 | 0.905 | 0.724 | 9.0 | 6.00 | 5.00 | 70.8 | 149 / 149 | 0 | 1 | 0.100 | — | 0.175 | 0.175 | 0.225 | — | — | 0 |

Key invariants verified in `tests/test_v4.py`:
- **`OnlineMPC`**: strictly decreasing `L3 > L4 > L5 > L6 > L10 > L15` (`1.000 -> 0.917 -> 0.817 -> 0.792 -> 0.710 -> 0.700`; `L4 - L6 = 0.125`, `L6 - L10 = 0.082`).
- **`SmartOnline`**: strictly decreasing `L1..L6` (`1.000 -> 0.917 -> 0.639 -> 0.396 -> 0.383 -> 0.292`), with anti-triage check `tr <= sm + 0.085` passing on all `L1..L20`.
- **Slots (`K=4`)**: strictly non-increasing `L4 (12.8) > L5 (11.7) >= L6 (11.7) > L10 (10.2) > L15 (9.0) >= L20 (9.0)`.
- **Targeted tests**: `test_v4_difficulty_ladder_monotonicity`, `test_level_ladder_verify_roundtrip_and_solo_l_setdefault_fix`, `test_empty_turn_nudge_and_more_orders_pending`, and `test_v4_local_cli` — **`Ran 6 tests in 773.817s — OK`**.

## 3. Live OpenRouter Verification (`L1–L6`, Frozen 2-Seed Bank)

All live runs used the exact same frozen 12-instance bank (`--levels L1,L2,L3,L4,L5,L6 --seeds-per-level 2 --start-seed 55000`). Every episode was independently verified (`verified=100%`) with `0` empty turns.

### 3a. Full `L1–L6` Low-Effort + Offline Baselines

| Model / Policy | **L1** `(2,1,0.00,0.00)` | **L2** `(4,2,0.33,0.27)` | **L3** `(6,3,0.50,0.40)` | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **93.8%** (1/2 clr) | **75.0%** | **70.8%** | 12/12 | n/a |
| `gpt-6.2-sol-low` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **87.5%** *(1 seed)* | **70.0%** *(1 seed)* | *(err @ 5/12)* | 8/12 | \$2.36 |
| `claude-opus-5.5-low` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **75.0%** | **75.0%** *(1 seed)* | **60.0%** *(1 seed)* | **45.8%** *(2 seeds)* | 10/12 | \$3.52 |
| `claude-sonnet-5.5-low` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **58.3%** | **37.5%** | **40.0%** | **8.3%** *(1 seed; s2 err @ 2/12)* | 11/12 | \$1.86 |
| `claude-haiku-5.5-low` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **58.3%** | **31.2%** | **25.0%** | **20.8%** | 12/12 | \$0.17 |
| `policy:greedy_overlap` | **100.0%** (2/2 clr) | **87.5%** (1/2 clr) | **50.0%** | **18.8%** | **15.0%** | **4.2%** | 12/12 | n/a |
| `gpt-6-luna-low` | **75.0%** (1/2 clr) | **25.0%** | **8.3%** | **12.5%** | **0.0%** | **0.0%** | 12/12 | \$0.10 |

### 3b. Frontier Medium-Effort (`L4–L6`, Same 2 Seeds, `--workers 1`)

`18/18` planned, `18/18` verified, `18/18` scorable (`0` errors, `0` empty turns, `2` truncated turns total across 18 episodes, total spend `\$17.41`):

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | ---: |
| `gemini-4-neon-medium` | **100.0%** (2/2 clr, `0i/0b`) | **95.0%** (1/2 clr, `0i/0b`) | **79.2%** (0/2 clr, `0i/0b`) | 6/6 | \$6.03 |
| `claude-opus-5.5-medium` | **87.5%** (1/2 clr) | **70.0%** (0/2 clr) | **79.2%** (0/2 clr) | 6/6 | \$6.15 |
| `gpt-6.2-sol-medium` | **62.5%** *(4/8 w/ 6b, 6/8)* | **80.0%** *(8/10, 8/10)* | **66.7%** *(7/12, 9/12)* | 6/6 | \$5.23 |
| **3-Model Medium Mean** | **83.3%** (**50%** clr) | **81.7%** (**17%** clr) | **75.0%** (**0%** clr) | **18/18** | **\$17.41** |
| `policy:online_mpc` | **93.8%** (1/2 clr) | **75.0%** (0/2 clr) | **70.8%** (0/2 clr) | 6/6 | n/a |
