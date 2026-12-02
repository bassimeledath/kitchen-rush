# Kitchen Rush v4 — Verified Benchmark Results

This document records the verified offline difficulty ladder (`L1..L20`) and live OpenRouter benchmark results (`L1..L6`) for the Kitchen Rush v4 (`kpr-v1` / `kr-log-v4.2`) difficulty architecture on branch `phuc/v4`.

## 1. Closed-Form Level Architecture (`nkpr_for_level(L)`)

- **Workload**: `N(L) = 2 * L` (unbounded: `L1=2 .. L6=12, L10=20, L15=30, L20=40, ...`)
- **Recipe complexity**: `K(L) = min(4, L)` (`1 -> 2 -> 3 -> 4`, saturating at the 4-hand cap from `L4+`)
- **Time pressure**: `P(L) = (L - 1) / (L + 1.0)` driving `burn_window_for_p(P)` (`18 > 11 > 8 > 6 > 5 > 4 > 3 > 2 > 1`s), `deadline_pad_for_p(P)` (`32 -> 19 -> 12 -> 7 -> 4`s floor via `NKPR_PAD_MIN_TICKS = 4`), and `wave_cadence_for_p(P)` (`18.0 + 68.0 * (1 - P)^1.40`)
- **Appliance scarcity**: `R(L) = 0.80 * (L - 1) / (L + 1.0)` with `NKPR_PEAK_CAP = 6`
- **Causal (partial-info) witness & solvability gate**:
  - Zero-freebie waves: `(1,1)`, `(2,2)`, `(3,3)` for `L1..L3`; `(4, 2, 2, ...)` for `L4+`, released online via `wave_cadence_for_p(P)` with active-order release cap `5`
  - Deadlines are anchored to non-clairvoyant `OnlineMPCPolicy` (`deadline_tick = causal_serve_tick + pad(P)`) with unshifted wave `arrival_tick`s and gated by `ONLINE_MPC_GATE` (requiring both witness replay and live tight-deadline `OnlineMPCPolicy` to clear `100%` with `0` burns / `0` invalids)
  - True `NKPR` physics (`cook_min_ticks=38`, `cook_max_ticks=60`, `burn_window_ticks=burn_window(P)`) are stamped onto `instance.physics` and enforced by `verify.py`

## 2. Offline Difficulty Ladder Verification (Post-Fix Causal Witness)

Measured across `8` seeds/level on `L1..L6` (`55000..55007`, `48` kitchens total) plus `L8`/`L10` spot-checks. All instances pass `validate_certified_instance(inst, val) == []` and full `tests/test_v4.py` (`34/34` tests OK, `763s`, covering `L1..L6`, `L10`, `L15`, `L20`).

| Lvl | N | K | P | R | Gen (s) | Avg Win (s) | Peak Active | **`OnlineMPC` (ord / clr)** | `SmartOnline` (ord / clr) | `EDD` (ord / clr) | `Sequential` (ord / clr) |
| :--- |---:|---:|---:|---:|---:|---:|---:| :---: | :---: | :---: | :---: |
| **L1** | 2 | 1 | 0.000 | 0.000 | 0.02s | 102.9s | 2.0 | **100.0% / 100.0%** | 100.0% / 100.0% | 100.0% / 100.0% | 100.0% / 100.0% |
| **L2** | 4 | 2 | 0.333 | 0.267 | 0.14s | 82.5s | 4.0 | **100.0% / 100.0%** | 93.8% / 75.0% | 90.6% / 62.5% | 28.1% / 0.0% |
| **L3** | 6 | 3 | 0.500 | 0.400 | 1.60s | 87.2s | 6.0 | **100.0% / 100.0%** | 50.0% / 0.0% | 50.0% / 0.0% | 18.8% / 0.0% |
| **L4** | 8 | 4 | 0.600 | 0.480 | 2.44s | 91.9s | 6.0 | **100.0% / 100.0%** | 31.2% / 0.0% | 31.2% / 0.0% | 17.2% / 0.0% |
| **L5** | 10 | 4 | 0.667 | 0.533 | 5.62s | 86.7s | 6.0 | **100.0% / 100.0%** | 28.7% / 0.0% | 26.2% / 0.0% | 12.5% / 0.0% |
| **L6** | 12 | 4 | 0.714 | 0.571 | 11.93s | 88.0s | 6.0 | **100.0% / 100.0%** | 30.2% / 0.0% | 28.1% / 0.0% | 10.4% / 0.0% |
| **L8** *(1 seed)* | 16 | 4 | 0.778 | 0.622 | 4.5s | — | — | **100.0% / 100.0%** | 25.0% / 0.0% | — | 6.2% / 0.0% |
| **L10** *(1 seed)* | 20 | 4 | 0.818 | 0.655 | 50.1s | — | — | **100.0% / 100.0%** | 30.0% / 0.0% | — | 5.0% / 0.0% |

## 3. Live OpenRouter Verification

### 3a. Post-Fix Causal Bank — Frontier Medium-Effort (`L4–L6`, `--workers 1`, `--start-seed 55000`)

`18/18` planned, `18/18` verified, `14` scorable (`0` burns across all 14 scorable LLM episodes, total spend `\$14.92`; OpenRouter credits exhausted on `L5` seed 2 `gemini-4-neon-medium`, so all 9/9 of seed 1 `L4–L6` plus `L4` seed 2 all models and `L5` seed 2 Opus/Sol completed cleanly):

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Burns / Invalids | Spend |
| :--- | :---: | :---: | :---: | :---: | ---: |
| `policy:online_mpc` | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | **100.0%** (2/2 clr) | `0b / 0i` | n/a |
| `claude-opus-5.5-medium` | **100.0%** (2/2 clr) | **90.0%** (0/2 clr) | **83.3%** (0/1 clr) | `0b / 2i` | \$5.32 |
| `gpt-6.2-sol-medium` | **93.8%** (1/2 clr) | **85.0%** (0/2 clr) | **83.3%** (0/1 clr) | `0b / 1i` | \$5.78 |
| `gemini-4-neon-medium` | **93.8%** (1/2 clr) | **80.0%** (0/1 clr) | **83.3%** (0/1 clr) | `0b / 0i` | \$3.49 |
| `policy:sequential` | 12.5% (0/2 clr) | 10.0% (0/2 clr) | 12.5% (0/2 clr) | — | n/a |

### 3b. Pre-Fix Clairvoyant Bank (Historical Reference, `L1–L6` Low-Effort)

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

### 3c. Pre-Fix Clairvoyant Bank — Frontier Medium-Effort (`L4–L6`, Historical Reference)

`18/18` planned, `18/18` verified, `18/18` scorable (`0` errors, `0` empty turns, `2` truncated turns total across 18 episodes, total spend `\$17.41`):

| Model / Policy | **L4** `(8,4,0.60,0.48)` | **L5** `(10,4,0.67,0.53)` | **L6** `(12,4,0.71,0.57)` | Scorable / Planned | Spend |
| :--- | :---: | :---: | :---: | :---: | ---: |
| `gemini-4-neon-medium` | **100.0%** (2/2 clr, `0i/0b`) | **95.0%** (1/2 clr, `0i/0b`) | **79.2%** (0/2 clr, `0i/0b`) | 6/6 | \$6.03 |
| `claude-opus-5.5-medium` | **87.5%** (1/2 clr) | **70.0%** (0/2 clr) | **79.2%** (0/2 clr) | 6/6 | \$6.15 |
| `gpt-6.2-sol-medium` | **62.5%** *(4/8 w/ 6b, 6/8)* | **80.0%** *(8/10, 8/10)* | **66.7%** *(7/12, 9/12)* | 6/6 | \$5.23 |
| **3-Model Medium Mean** | **83.3%** (**50%** clr) | **81.7%** (**17%** clr) | **75.0%** (**0%** clr) | **18/18** | **\$17.41** |
| `policy:online_mpc` | **93.8%** (1/2 clr) | **75.0%** (0/2 clr) | **70.8%** (0/2 clr) | 6/6 | n/a |
