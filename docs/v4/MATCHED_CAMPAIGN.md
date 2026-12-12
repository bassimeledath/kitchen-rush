# Proposed matched evaluation

This is the pre-run plan for [PR #6](https://github.com/bassimeledath/kitchen-rush/pull/6).
The [level definitions and pilot](MATCHED_LEVELS.md) explain why L1 changes workload
and L2–L5 change only timing. The candidate roster and funding still need approval.
The prepared preview has a **$0 cap**. No new model responses were collected.

## What counts

- Use the same 20 unseen kitchen families for each of the [15 proposed configurations](matched-roster.json).
  Run one fresh history per model, kitchen and setting. No carry-over or best-of retries.
  This gives 1,500 scored shifts and 300 L0 diagnostics, 24,000 requested orders in total.
  Each family contributes 72 scored orders plus eight control orders per configuration.
- Hold the v4 prompt and native tool interface fixed. Use the recorded effort for each
  model, up to eight tools per response and 16,384 output tokens per turn. Enforce
  separate action and turn limits of 30 per order. Pause the clock during inference.
  The comparison covers the model, effort and provider's tool behavior together.
- Compute served / requested for every verified scorable shift. Average across
  kitchens within a level and weight L1–L5 equally. Report L0 separately. Show
  full clears, sample sizes, missingness, truncations, invalid actions, burns and
  actual cost alongside the scores. Stalls count as gameplay. Provider failures
  stay missing. Withhold a model's aggregate until every scored cell is available.
  The CLI reports core scores and coverage. Use the episode logs for error analysis.
- Compare models and adjacent levels on shared families. Report the number of
  pairs and resample whole families together for 10,000 paired bootstrap draws
  with 2.5th and 97.5th percentiles. Treat intervals as descriptive. With 20
  families a single clear changes a level's clear rate by five points. One draw
  per cell cannot isolate model randomness. Smaller panels are exploratory.
  Avoid a strict ranking when differences are uncertain or coverage differs.
- Freeze the order of families before observing model outputs. Any cost checkpoint
  uses the same prefix for every model and counts toward the final run. Do not
  retune the benchmark or replace difficult kitchens based on performance.

## Offline verification on the frozen bank

The private ordered panel has SHA-256
`4ab4ff0cb2425e0e539e11906a7cd6b03c9da2d142dd5d66098290fd53c36a98`.
This is `semantic_sha256` of the list of 120 instance hashes in family order,
L0 through L5 within each family, before model replication. The seeds are disjoint
from the development panels. Keep the bank, solutions, manifests and raw histories private.

- All 120 reference plans replayed to full completion under the episode limits
  with zero burns and zero invalid actions. This proves existence for these specific
  instances. It gives no guarantee of discovery by any model.
- The serial policy cleared 20/20 L0 and 0/20 at each scored setting. At L1 the
  sum of the longest required cook in each order was at least 397 s across all
  kitchens. Even the longest horizon was 286 s. A strictly serial chef cannot clear L1.
- All 60 adjacent timing checks passed using the delayed last serve described in
  [the level study](MATCHED_LEVELS.md). The strict nesting argument concerns clean
  schedules on L2–L5. The serial policy itself served 10.0% at L4 and 10.625% at L5.
  Changing deadlines changes behavior, even for a deterministic policy.
- A separate 90-episode fake transport test interrupted execution after 16 episodes.
  Restart skipped those 16 and verified the remaining 74. A simulated budget stop
  retained $0.005 across restart and sent no further calls. This tests local
  accounting and recovery between episodes. Live routing, caching and actual
  provider billing remain untested for this configuration.

## Expected API spend

The [per-model calculation](matched-costs.csv) uses 38 verified D5 shifts from the
[original 15-model pilot](https://github.com/bassimeledath/kitchen-rush/blob/9df77168fc98d92c81be800aa1ba323607716cea/docs/v3/PHASE1_PILOT_REPORT.md).
Each configuration contributes only two or three episodes. We reprice per-turn
usage at December 12, 2026 [route rates](matched-roster.json) from the OpenRouter
model endpoints. Keep one pinned route per model with fallbacks disabled.
See [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection).

| All 15 models | Episodes | Base USD | Stress USD |
|---|---:|---:|---:|
| 1 family | 90 | 89.47 | 163.58 |
| 3 families | 270 | 268.41 | 490.74 |
| 10 families | 900 | 894.70 | 1,635.79 |
| 20 families | 1,800 | 1,789.39 | 3,271.58 |

L0 accounts for $173.45 of the full base estimate. Excluding L0 gives $1,615.94.
The old pilot used up to 32,768 output tokens per turn. The new protocol halves
that limit, but longer shifts can require more turns and repeatedly transmit history.

For each setting, divide its mean reference action count (130.4 for L0, 125.3
for L1, 247.15 for each long shift) by 97.6 for D5 to get r. Multiply new
input tokens and output tokens by r and cache reads by r². Apply projected
long-context pricing where applicable, Claude write pricing for fresh input
and the lower DeepSeek Pro time-of-day rate. For Neon long shifts use the
[observed](matched-pilots.csv) $11.445243 / 9 per shift. The stress case scales
all inputs by r², prices fresh tokens at the higher of input and write rates,
uses the highest listed rates for output and cache reads and extrapolates Neon
like other models. These scenarios depend heavily on batching and cache behavior.
Actual charges can exceed both. They exclude previous experiments, top-up fees and taxes.

## Rehearse without credentials

Use the installation steps in [the level study](MATCHED_LEVELS.md). The following
example uses a public development seed. It makes no network calls.

```sh
umask 077
d=runs/v4/matched-check
python scripts/run_v4.py build-matched --out "$d" --start-seed 113001 --seeds-per-level 1
python scripts/matched_campaign.py prepare --bank "$d" --out "$d/dry" --count 1 --offline
python scripts/matched_campaign.py resume --bank "$d" --out "$d/dry"
python scripts/matched_campaign.py report --bank "$d" --out "$d/dry"
python scripts/matched_campaign.py prepare --bank "$d" --out "$d/preview" --count 1
```

The final command only builds a priced preview. Preparation checks family identity,
hashes, sidecars and clean replay. A funded run requires a newly prepared manifest
with an explicit positive `--budget` in USD and its exact digest supplied with
`--approve-sha256` on resume. Use one directory for the entire funded run.
The runner checks code and price hashes, refreshes route metadata before execution
and reserves a conservative full-context amount before each request. The shared
ledger counts settled costs, outstanding reservations and uncertain charges.
A tight cap can leave episodes incomplete. Check provider receipts before resolving
uncertain billing. Do not use a new directory to bypass a stop.
