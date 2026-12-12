# Matched kitchen study

**How much useful work can one chef sustain while several dishes cook at once?**
The chef executes actions sequentially. Cooking continues while the chef works and
pauses during model inference. A model sees the current orders and kitchen state.
New orders can interrupt a batch. No speculative preparation is allowed.

This is a calibration proposal. The standard v4 generator and its serial warmup remain
available through `build-bank`. The experimental `build-matched` command generates one
accepted NKPR L8 per seed. A family shares recipes, appliances, cook durations, chef
capacity and the arrival times of all retained orders. The parent releases four orders
at each of seconds 0, 76, 151 and 227. L0 and L1 keep only the first two groups. See the [evaluation plan](MATCHED_CAMPAIGN.md) for scoring, sample size and costs.

| Setting | Orders | Delivery margin | Pickup window | Interpretation |
|---|---:|---:|---:|---|
| L0 (separate) | 8 | 36 s + Δ | 18 s | Execute one order at a time |
| L1 | 8 | 36 s | 18 s | Coordinate two waves |
| L2 | 16 | 36 s | 18 s | Sustain coordination over twice as many orders |
| L3 | 16 | 24 s | 12 s | Recover with less time |
| L4 | 16 | 18 s | 9 s | Schedule with half the L2 margin |
| L5 | 16 | 6 s | 3 s | Original L8, identical kitchen hash |

## What the numbers mean

Let Sᵢ be the original online planner's delivery tick for order i. For L1–L5 the deadline is
Sᵢ + 2b, where b is the pickup window in seconds. This keeps the parent's 2 to 1
ratio and the same priority ordering. Both margins scale together. The reference
plan need not be optimal. This design measures execution with priority cues, since
the deadlines reveal a service ordering. The parent also allocates hardware using
the entire order stream. Neither priority discovery nor a count of tasks handled
simultaneously can be inferred from the level number.

L0 adds one constant Δ to all L1 deadlines and to the horizon. First run
`SequentialPolicy` with nonbinding deadlines to obtain delivery ticks Tᵢ. For
L1 deadlines Dᵢ, use Δ = 36 + max(0, maxᵢ(Tᵢ − Dᵢ)). This preserves priority
order and gives that serial plan at least 36 seconds of delivery slack. Replaying
with the actual deadlines must yield the same actions and delivery ticks, with
empty hands and free appliances after each serve. Ingredients of one dish can
cook together. L0 checks basic tool use and within-dish timing. It does not
guarantee that an arbitrary serial strategy or language model will succeed.

The L1 to L2 step changes shift length and the total action and turn budgets.
The first eight recipes stay fixed. Later arrivals can compete for resources before
the earlier orders finish. On L2 through L5, only the two margins and corresponding
horizon change. A clean winning schedule has no burns, expirations or invalid actions.
Loosening deadlines and pickup windows introduces no event into such a schedule,
so its timing and resource use can be replayed unchanged. To distinguish adjacent
full-length levels, delay only the reference plan's final serve by 25, 19 or 7
seconds respectively. Each delay misses the tighter bound by one second and meets
the looser bound. All 189 checks passed on 63 families. Burns can free slots, so this
argument excludes recovered burns. The simulator's full-clear score allows recovery.

The full-length family is linear in b and could also be sampled at b = 18 × 6⁻ᵗ
for t between zero and one, rounding b once to whole seconds. For instance, b = 6
would fall between L4 and L5. Our settings are uneven, and the workload step is
discrete. Tightening past L5 requires fresh solvability checks.

## Evidence and limits

[Scripted scores](matched-scripted.csv) are per-seed counts from 60 families,
112001–112060. Each policy had a fresh state. The mean completion rates across
SmartOnline, EDD and SmartTriage were 55.8%, 50.9%, 43.6%, 37.6% and 26.3%.
Only 3 of 180 L1 attempts cleared and none cleared the longer shifts.
The policies share code. Their scores support average completion differences.
They provide little evidence for separating models by full clears.

[Model pilot rows](matched-pilots.csv) cover the same three development families
113001–113003 for each tested condition. Both models used medium effort, a
16,384-token output ceiling per turn, fresh histories and the native tool interface
with up to eight calls. Counts include simulator stalls. Cost is the sum of provider
usage charges. These were exploratory episodes outside the official campaign
manifest. No raw prompts, responses, hidden solutions or credentials are included.

| Model | L1 served | L2 served | L3 served | L4 served | L5 served |
|---|---:|---:|---:|---:|---:|
| GPT-OSS-20B | 0/24 | 1/48 | — | — | — |
| Gemini 4 Neon | — | 47/48 | — | 45/48 | 42/48 |

Neon cleared two of three L2 shifts and none at L4 or L5. GPT-OSS cleared none.
The latter had four truncated turns and only single calls on nonempty turns. Its
near-zero performance is a warning about the floor. It does not identify whether
simpler recipes, lower timing pressure or different tool behavior would help most.
Use share served as the primary measure, report full clears and coverage separately,
and keep unobserved cells missing. Use independent seeds for any scored campaign.

## Reproduce offline

Use Python 3.12. The study used OR-Tools 9.15.6755. From the repository root run

```sh
python -m pip install -e '.[v4]' 'ortools==9.15.6755' pytest
python -m pytest -q tests/test_v4_matched.py
python scripts/audit_matched_v4.py

# Use a new private output directory. The commands below make no API calls.
d=runs/v4/matched-demo
python scripts/run_v4.py build-matched --out "$d" --start-seed 113001 --seeds-per-level 3
for level in L1 L2 L3 L4 L5
do
  python scripts/run_v4.py run-baselines --instances-dir "$d/instances" \
    --bank "$d/$level.json" --campaign-dir "$d/$level" --campaign-id "demo-$level" \
    --policies offline_witness,smart_online,edd,smart_triage
  python scripts/run_v4.py verify --instances-dir "$d/instances" --campaign-dir "$d/$level"
done

# Longer check of the 900 scripted episodes in the CSV
python scripts/run_v4.py build-matched --out runs/v4/matched-audit \
  --start-seed 112001 --seeds-per-level 60
python scripts/audit_matched_v4.py --instances-dir runs/v4/matched-audit/instances
```

Keep the legacy `run-baselines` witness campaigns separate. The witness router
can see identical initial states for L1 and L2. The [matched campaign runner](MATCHED_CAMPAIGN.md)
instead uses a single ledger for all levels with 240 actions and 240 turns on
L0–L1 and 480 of each on L2–L5. The P and R fields describe the parent.
Use bank labels and hashes to group results. The original L8 sidecar stays intact
for L5. Derived levels require their own private sidecars, including the parent
and its certificate. Validation reconstructs the derivative and checks the plan.
The short shift gets its own plan, retrying with actual visible deadlines when needed.
A failed seed stops the build. Solver timeouts can affect candidate selection.
Compare hashes before interpreting any rerun. Never publish the generated instance store.
