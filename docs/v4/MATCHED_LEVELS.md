# Matched kitchens

**How much work can a model finish when orders overlap and timing margins shrink?**
One chef acts sequentially while several ingredients can cook at once. Inference pauses
the kitchen. The model sees current orders, never the future order list. Within a family
we change how long the chef must sustain coordination, then tighten two timing margins
on exactly the same workload. The [evaluation plan](MATCHED_CAMPAIGN.md) defines scoring
and cost. This is an experimental protocol separate from the default v4 ladder.

## Five settings, four scored

Each family starts with a certified L8 kitchen from [Phuc's generator](https://github.com/bassimeledath/kitchen-rush/pull/5).
Keep its hardware, recipes, cook times, four-hand limit, and waves of four at
0, 76, 151 and 227 seconds. No preparation for future orders. L0 and L1 keep
only the first two waves. Let Sᵢ be the reference service tick for order i on
the parent. The scored deadline is Dᵢ = Sᵢ + 2b, for pickup window b in seconds.

| Setting | Orders | Pickup b | Margin after Sᵢ | Question |
|---|---:|---:|---:|---|
| L0, diagnostic | 8 | 18 s | 36 s + Δ | Can it execute dishes with time to work serially? |
| L1 | 8 | 18 s | 36 s | Can it coordinate two waves? |
| L2 | 16 | 18 s | 36 s | Can it sustain this for four waves? |
| L3 | 16 | 9 s | 18 s | What happens when both margins halve? |
| L4 | 16 | 3 s | 6 s | How much work survives tight timing? |

For L0 run the serial controller on L1 with nonbinding deadlines to obtain its
delivery ticks Tᵢ. Add Δ = 36 + max(0, maxᵢ(Tᵢ − Dᵢ)) to all L1 deadlines and the
horizon. Replaying must yield the same actions and ticks with empty hands and
free appliances after each serve. Ingredients within one order can cook together.
A serial solution exists. The agent can still choose to overlap work. L0 failures
can reflect execution, timing, reasoning effort or tool use.

L1 preserves the exact prefix of L2 and uses its own verified online plan. Its
hardware and deadline priorities still come from the whole parent. This is a
controlled duration comparison with shared constraints. It cannot establish how
a standalone short kitchen would perform. On the frozen panel, the sum of the
longest required cook in each order is at least 378 seconds even on L1. Its
longest horizon is 293 seconds. Thus strictly order-by-order execution cannot
clear any scored kitchen. L1 is a useful short comparison, with limited evidence
that it separates weaker models.

## What is monotone?

From L2 through L4 a **clean** winning schedule on a tighter setting replays
unchanged on each looser one. Later deadlines and burn points cannot interrupt
that schedule because it has no expirations, burns or invalid actions. Delaying
only the parent plan's final serve by 19 seconds wins L2 and loses L3. A seven
second delay wins L3 and loses L4. Both tests passed on every frozen family.
This proves strict nesting for clean schedules on those families. Burns can
free slots, and the gameplay score allows recovery. Policies may adapt, and
even a deterministic agent's score can increase on a tighter setting.

The workload step L1 → L2 is discrete. The timing rule is linear in b. The
chosen points are uneven samples with no interpretation as IQ or simultaneous
task count. More points could use b = round(18 × 6⁻ᵗ), 0 ≤ t ≤ 1, deduplicating
integer values and rechecking solvability. For example, b = 6 would sit between
L3 and L4. Changing pickup and delivery together cannot identify which caused a
miss. Deadlines reveal a reference priority order. The benchmark measures
execution with that cue and native tool batching. Independent priority discovery
would require a separate experiment.

## Protocol and evidence

The opt-in wake protocol retains the four-hand resource constraint from v4.
[Phuc's v4.1 experiment](https://github.com/bassimeledath/kitchen-rush/tree/ba9b3499fa2dc36254cac282b7938760dbd0cffe)
changes the capacity assumptions. Its scores are separate. A valid wait now
counts as progress and wakes at the first new order. Cooking-ready events do
not wake it. The same limits apply to one-call and batching models. Their
different feedback frequency and context costs remain part of the comparison.

Every family must pass a clean serial replay at L0 and a live visible-state
OnlineMPCPolicy run at each scored setting under actual limits. The verifier
recomputes L1's online trace. Longer settings also replay the parent witness.
This establishes feasibility for the frozen instances. Selection favors kitchens
solvable by that controller. A solver timeout can affect generation. Compare
instance hashes before combining results.

| Setting | Mean served by three scripted policies | Drop to next scored setting in percentage points (paired 95% interval) |
|---|---:|---:|
| L0 | 95.83% | separate |
| L1 | 50.83% | 2.08 [−3.13, 6.98] |
| L2 | 48.75% | 11.25 [7.40, 15.10] |
| L3 | 37.50% | 12.08 [8.44, 15.63] |
| L4 | 25.42% | — |

These are 20 families, averaging SmartOnline, EDD and SmartTriage within each
family before paired resampling. The policies share code. These intervals
describe family variation for this policy mix. L1 → L2 is weak. No claim of
statistically distinct adjacent model scores or frontier headroom follows.

### Which margin matters?

We also crossed the L2 and L4 margins offline on the same 20 families. The
parent plan still clears both diagnostic variants. Keeping delivery slack at
36 seconds and reducing pickup to 3 seconds cut mean completion from 48.75%
to 28.44%. Keeping pickup at 18 seconds and reducing delivery slack to 6 seconds
cut it to 43.44%. Both changes together produced 25.42%. Pickup timing mattered
more for these three scripts. A model with few burns could be limited by delivery
instead. These two extra variants are excluded from the paid design.

### Historical context

The [earlier study](https://github.com/bassimeledath/kitchen-rush/blob/9d5ff048e4072b40f302d8d43034ad741fdf6c1f/docs/v4/MATCHED_LEVELS.md),
[scripted CSV](matched-scripted.csv) and [model CSV](matched-pilots.csv) use the
old rules and numbering. Neon served 47, 45 and 42 of 48 orders at the old L2,
L4 and L5. This small exploratory sample gave little reason to fund an extra
b = 12 point between 18 and 9. It was dropped. Old L4 and L5 correspond to
today's L3 and L4 margins. The protocol version participates in generation,
so the instances changed. Do not pool the old and new results. Use the earlier
commit for historical replay.

## Reproduce a development family offline

Use Python 3.12 and OR-Tools 9.15.6755. Use a fresh private output path.

```sh
python -m pip install -e ".[v4]" pytest
d=runs/v4/matched-demo
python scripts/run_v4.py build-matched --out "$d" --start-seed 113001 --seeds-per-level 1
python scripts/matched_campaign.py prepare --offline --bank "$d" --out "$d/demo" --count 1
python scripts/matched_campaign.py resume --bank "$d" --out "$d/demo"
python scripts/matched_campaign.py report --bank "$d" --out "$d/demo"
python scripts/audit_wake_v4.py --bank "$d" --count 1
python -m pytest -q tests/test_v4_matched.py
```

The rehearsal uses the serial policy. The private reference plans, certificates,
generated store, manifests and raw model transcripts should stay out of version control.
