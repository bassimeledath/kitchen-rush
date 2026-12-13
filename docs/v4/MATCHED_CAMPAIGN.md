# Matched evaluation plan

[PR #6](https://github.com/bassimeledath/kitchen-rush/pull/6) is a proposal.
The private preview has a **$0 cap**. No evaluation kitchen has been sent to a
provider. The [design](MATCHED_LEVELS.md) uses one serial diagnostic and four
scored settings. It targets online execution under overlapping work and time
pressure in the presence of visible deadline priorities.

## Roster checked December 12, 2026

The [route snapshot](matched-roster.json) records OpenRouter IDs, requested efforts,
pinned providers, maximum context and rate tiers. Grok, Qwen Max and Gemini Carbon
are excluded. The selection covers current models within the retained product lines.
It does not cover every flagship. GPT-6.3 Astra and Claude Fable 5.2 occupy additional
tiers. New releases, alias updates and routing changes require rechecking before use.

| Provider | Requested low | Requested medium | Requested high |
|---|---|---|---|
| [OpenAI](https://developers.openai.com/api/docs/models) | GPT-6 Luna | GPT-6.1 Terra, GPT-6.2 Sol | |
| [Anthropic](https://platform.claude.com/docs/en/models/overview) | Haiku 5.5 | Sonnet 5.5, Opus 5.5 | |
| [Google](https://aistudio.google.com/docs/models) | [Gemini 3.8 Flash](https://aistudio.google.com/docs/models/gemini-3.8-flash) | Gemini 4 Hydrogen, Gemini 4 Neon | |
| [DeepSeek](https://api-docs.deepseek.com/quick_start/pricing) | V4.1 Flash 1017 | | V4 Pro 0813 |
| [NVIDIA](https://research.nvidia.com/labs/nemotron/Nemotron-3.5-Super-and-Lightning/) | [Nemotron 3.5 Super VL](https://openrouter.ai/nvidia/nemotron-3.5-super-vl) | | |

DeepSeek [maps medium to high](https://api-docs.deepseek.com/api/create-response/).
Request high explicitly for Pro and use the dated Flash release. The route can
affect actual effort and tool handling. Effort labels are provider-specific.
The estimand is performance of each configured system. Earlier Luna runs on
the same L0 scored 4/8 at low and 8/8 at high. One pair suggests sensitivity
to effort. It cannot estimate an effort effect. Retain the original low setting
without selecting configurations on observed scores.

## Scoring and uncertainty

- Use one independent history per configuration, family and setting. Twenty
  families × 12 configurations × 5 settings gives 1,200 episodes, including
  240 controls. Each family requests 56 scored orders and eight control orders
  per configuration. Keep 16,384 output tokens per response, up to eight native
  tool calls and 30 actions and 30 turns per order (240 or 480 each).
- Average served / requested by family within level. Weight L1–L4 equally.
  Report L0 separately. Show full clears, sample sizes, missingness, cost per
  served order, burns, invalids and truncations alongside the scores. Serving
  only easy orders can improve partial credit. The prompt still asks for a full
  clear. A cheap partial shift or a stall is distinguishable from a clean finish.
- Count gameplay stalls under the fixed interface. Infrastructure failures and
  budget stops are missing. Retain their bills in total spend. Withhold an
  aggregate until every scored cell is present. No best-of retries. Report
  paired differences on shared families with the actual number of pairs.
- Resample whole paired families 10,000 times with seed 20261212. Use percentile
  95% intervals for adjacent levels and differences between configurations.
  These are descriptive. One draw per cell cannot separate model randomness
  from family variation. A single clear moves a 20-family clear rate by five
  percentage points. Treat smaller panels as exploratory.
- Freeze the order and use the same prefix for all configurations at any spending
  checkpoint. Keep those episodes in the final analysis. Do not replace difficult
  families, drop failed attempts, retune levels or switch efforts based on scores.

## Offline verification

The ordered panel digest is
`99a18b6a97d5cc5fbc249ee13e6b89779504479ccbcf3d1b008b2ff3c8862c73`.
It hashes the 100 instance hashes in family order, L0–L4 within each family,
before replication. The development kitchen lies outside this panel. We
regenerated all 20 families under the wake rules without substituting seeds.

- 100/100 clean witness replays, including 20 clean serial controls. The online
  controller also cleared all 80 scored instances. All 40 strict timing checks
  passed. The sequential policy cleared every control and zero scored shifts.
- All 100 offline rehearsal logs verified and separated correctly in SQL and
  Markdown. A 60-episode fake-provider campaign interrupted after 16 episodes
  verified the remaining 44 on restart without replaying the 16. A simulated
  spending stop retained its $0.005 charge after restart and sent no further calls.
- The [offline audit](../../scripts/audit_wake_v4.py) reproduces the panel digest,
  script results and separate pickup and delivery tests. Use
  `python scripts/test_protocols.py` for CI. It runs three historical test modules
  against the hash-checked v2 simulator in a temporary directory and the rest
  against current source. A bare pytest invocation uses today's package to
  verify old evidence, which fails the original protocol identity checks.

## Cost diagnostic

The [per-configuration CSV](matched-costs.csv) uses one common 16-order development
L2 kitchen. The simulator rules, tools and five development instance hashes match
the current generator. The pilot used a separate development runner. Keep results
out of the evaluation. Luna's existing low-effort run was reused. Sol reached a
conservative spending reservation twice. Both continuations verified earlier
request hashes and replayed prior responses locally before sending the next turn.
All 257 calls are counted once. The interruptions may have affected caching.
DeepSeek Pro's original route returned an unbilled HTTP 404 before any action.
The same kitchen was then attempted on Alibaba with fallbacks disabled.

Pro finished 9/16 in 64 turns at $0.77. Its first seven turns each exhausted
16,384 output tokens without a tool call. All seven are included. Flash had
one truncated turn and Nemotron two. This is material evidence of a tool-use
and output-budget interaction. Disclose it alongside results. Dropping Pro
would reduce the base estimate to $811, but selecting on the observed score
would compromise the comparison. Freeze eligibility before funding.

### All twelve configurations

Provider receipts total $11.26 for these L2 shifts, versus $105.95 if the same
input tokens had been charged at ordinary prompt rates. Providers reported 97.7%
of input tokens as cache reads. The estimated net saving was 89.4% of the
counterfactual bill, including the effect of writes. These numbers describe
the token mix of this kitchen. New charges were $11.22 excluding prior Luna. They do not guarantee a future discount.

| Families | Episodes | Base USD | 25% more turns USD |
|---:|---:|---:|---:|
| 1 | 60 | 43.57 | 60.36 |
| 3 | 180 | 130.71 | 181.09 |
| 5 | 300 | 217.85 | 301.81 |
| 10 | 600 | 435.69 | 603.63 |
| 20 | 1,200 | 871.39 | 1,207.26 |

Use the actual price tier of each request and reported completion charge.
For Alibaba, receipt rates varied between $0.5808 and $0.66 per million fresh
prompt tokens during this pilot. Both fit under the pinned maximum. Use the
corresponding per-request read and generation rates in the calculation.
At constant tokens the uncached comparison replaces the full prompt charge
with regular input pricing. For projections, let C be the observed L2 charge
and R its cache-read component. Price a shift at (C − R)r + Rr². Repeated
history grows with both the number of turns and their length. The short ratios
are r = 130.85/251 at L0 and 143.75/251 at L1, using mean reference actions.
Use r = 1 at L2–L4. Luna uses its own five measured shifts instead. The stress
column multiplies r by 1.25, including for each Luna shift. Another sensitivity
test charges 1% of estimated cache reads at regular input rates, adding $68.50
over 20 families. Scenarios exclude tariff changes, retries and credit fees.
One kitchen per configuration gives no statistical cost bound.

## Launch boundary

The [runner](../../scripts/matched_campaign.py) requires a new explicitly funded
manifest, matching source and price hashes, a positive cap and the exact manifest
digest for live execution. It checks route metadata and reserves at maximum
recorded rates. See [OpenRouter routing](https://openrouter.ai/docs/guides/routing/provider-selection).
Reservations can stop execution before settled costs reach the cap. Use one
ledger and reconcile outstanding provider charges before resuming. No full
evaluation or credit purchase is authorized by these instructions.
