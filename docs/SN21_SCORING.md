# SN21 — Scoring (daily stream)

| | |
| :---- | :---- |
| **Version** | 1.4 |
| **Audience** | Miners |
| **Status** | Authoritative for daily-stream scoring |
| **Last updated** | 2026-08-21 |
| **Update independently of** | [SN21_REWARDS.md](./SN21_REWARDS.md) · [SN21_STAKING.md](./SN21_STAKING.md) · [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md) |

This document explains **how your predictions are scored**. It does **not** explain who gets paid or how much — that is [SN21_REWARDS.md](./SN21_REWARDS.md).

---


> **Reading a basket's name.** `BD-2026-08-03` contains the changes that
> happened on **3 August** and was delivered to miners on the morning of
> **4 August**. Every scoring clock in this document counts from the basket's
> own date, not its delivery date.

## In one line

Each day a basket of real account changes is revealed; you predict outcomes; later, each prediction is scored **exactly once** against a settled outcome; those scores feed a **per-prediction moving average** that is your standing.

## The daily clock (scoring side)

**Miner submission wall clock:** **midnight EST** each day. That is the day boundary for the daily basket and prediction lock.

| When | What happens |
| :---- | :---- |
| **Each day (midnight EST cut-off)** | A fresh basket ships. Your predictions for that basket are locked **before** any outcome exists. |
| **Horizon + settle** | Outcomes are measured at **7 / 14 / 28 days**, then held for a **2-day settling window** so late-reported conversions are included. |
| **Settle day** | That (episode, horizon) is scored once. The score enters your standing. It is never re-scored. |

Settle date for a horizon:

`action_window_end + 1 day + horizon days + 2-day settling window`

> **Corrected 2026-09-14.** This document said "7-day settling window" and
> "~day 15 / 22 / 36" from launch. The platform has always run a **2-day**
> settling window, and every published receipt shows it: `finalized_on` is
> **10 / 17 / 31** days after the basket day for the 7 / 14 / 28-day horizons
> (the basket day is the action-window end). Nothing in scoring changed; the
> text now matches what runs. Found by a miner from the receipts.

Examples (from action-window end):

| Horizon | First scoreable (approx.) |
| :---- | :---- |
| 7-day | day 10 |
| 14-day | day 17 |
| 28-day | day 31 |

## How each result is measured (rule amendment, published 2026-10-23, effective 2026-10-30)

For the episodes of every basket served from the run of **2026-10-30** (the
first is `BD-2026-10-29`), each result compares the campaign's daily averages
after the change with its daily averages before it:

1. **The 28 days before the change** are the comparison period (it was 60
   days). Four whole weeks balance weekdays and stay in the same season.
2. **Both periods count the same days:** every day with data, in the period
   before and the period after. (The period before used to count only days
   with spend, which made it look higher and pulled cost results down.)
3. **Spend and no conversions after the change: no efficiency result.** Cost
   and conversions are still scored; the parts of the score that judge
   efficiency are left out for that result.
4. **Fewer than 3 conversions expected after the change: no conversion or
   efficiency result.** The expectation is the campaign's daily conversions
   before the change times the days after it. On campaigns that small, a
   percentage change is mostly chance (one conversion more or less reads
   +100% or -100%). Cost is still scored.

The v5 training data (published 2026-10-23) is labelled with exactly these
rules. Episodes of earlier baskets keep the earlier rules at every horizon,
including results scored after 2026-10-30; nothing already scored is
re-scored. The daily receipt shows the values each score used: a result left
out under rule 3 or 4 is `null` there.

### The exact calculation (written down 2026-11-22; nothing changes)

This says exactly how each result is worked out today. It describes what already
runs and changes no result. Asked by miners on Discord.

**The two periods.** The period after the change starts the day after the change
window ends and runs for the horizon (7, 14 or 28 days). The period before is the
28 days before the change. For each period we take the campaign's daily figures
(the account's, for a campaign pause) and average them over every day with a
row: cost, conversions and conversion value. A day with a row and no conversion
value counts as 0 in the average, the same as a day with no conversions.

**When it is measured.** A result is measured once, on the morning of the day
after the change window ends + 1 + the horizon + **2** days (day 10, 17 or 31),
from the daily figures we hold then. It is never measured again. The figures
are Google's, as reported by Google for each day: conversions and conversion
value are credited to the day of the click, and our daily copy is re-read for
the last 30 days, so it holds Google's latest figures when the result is
measured. Conversions credited after that are not counted, and the training
labels are measured at the same age.

**The changes**, from the two daily averages (before `b`, after `o`):

| Result | Calculation |
| :---- | :---- |
| cost | `(o_cost − b_cost) / b_cost` |
| conversions | `(o_conv − b_conv) / b_conv` (`b_conv` at least 0.001) |
| cost per conversion | `(o_cpa − b_cpa) / b_cpa`, where cpa = daily cost ÷ daily conversions |
| conversion value | `(o_value − b_value) / max(b_value, 1)`, value in the account's currency |

A period before with no cost, no conversions or no conversion value gives a
change of 0 for that figure. Each change is a fraction (0.12 is +12%), stored to
6 decimals and held between −9999.999999 and +9999.999999.

**Efficiency.** For an account scored on cost per conversion
(`efficiency_basis` `cpa`), the efficiency result is the cost per conversion
change. For an account scored on conversion value (`conversion_value`), it is
the **conversion value change**: the change in daily conversion value, not a
change in ROAS. An account is scored on conversion value only when its period
before had some conversion value; otherwise it is scored on cost per
conversion, with `guarded: true` (see `account_state.goal_basis` in
MINER_MODEL_SPEC.md).

**The rules above, on conversion value.**
- Rule 4 (fewer than 3 conversions expected): no conversion value result either.
- Rule 3 (spend and no conversions after the change) leaves out the cost per
  conversion result only. On an account scored on conversion value, a period
  after with no conversion value is measured: it reads −100%.

> **Clarified 2026-10-24.** This section said "episodes scored from the run of
> 2026-10-30". The rules apply by basket: the first basket under them is the
> one the run of 2026-10-30 serves, `BD-2026-10-29`, so the first results
> under them are its 7-day results, scored on 2026-11-08. Asked by a miner.

## Campaign pauses: measured on the whole account (rule amendment, published 2026-10-31, effective 2026-11-07)

For the episodes of every basket served from the run of **2026-11-07** (the
first is `BD-2026-11-06`), a `CAMPAIGN_PAUSE` is measured on the **account**,
not on the paused campaign: the account's daily cost, conversions and cost per
conversion over all its campaigns, the paused one included, in the period
before the pause and the period after it. Every rule in the section above
applies to these results the same way.

Until then a pause was measured on the paused campaign. A campaign that really
stops has no data after the pause, so those pauses were never scored. On the
account, the result is what the rest of the account does when one campaign
stops.

If the account has no data at all after the pause, the pause is not scored
(`left_system`, see [Account attrition](#account-attrition-stop-spending--leave-the-network)).
Episodes of earlier baskets keep the earlier rule; nothing already scored is
re-scored.

## What you predict

Unchanged from launch: probabilistic distributions (P10 / P50 / P90) for the published metrics at each horizon, plus goal-related fields required by the episode schema.

Horizons in the daily stream: **7, 14, and 28 days**.

## Per-prediction score (episode × horizon)

Each finalised (episode, horizon) receives a score in **[0, 1]** from four components:

> **Production formula (what the settle scorer actually runs).** The published
> component weights are below; in production, calibration's interval-coverage
> half is the computable part, so the live blend is **quantile 0.50 · coverage
> 0.10 · direction 0.15 · goal-p50 0.15, renormalised over 0.90**
> (`hope/scoring/settle_day_flow.py:score_entry_v2`). Direction and goal are
> scored on the **account's goal metric** (basis frozen at reveal). The
> `goal_miss_probability` and `instability_risk` fields are **not scored** —
> no ground truth exists for them.

> **Is v2 actually what runs? Check the receipt, not the code default.** In
> the code, v2 sits behind `SN21_SETTLE_SCORING_V2` and the default is off —
> a fresh checkout without that flag would score v1. That default is not what
> production runs: the flag is set on the production scoring validator (there
> is exactly one), and **every daily settle since the first scored day,
> 2026-08-16, has run v2**. No daily-stream results were ever scored with v1.
> You do not have to take this paragraph's word for it: every published daily
> receipt records `formula.version` and the exact weights that scored it, and
> `scripts/verify_day.py` recomputes your scores with the receipt's own
> recorded formula — so a scorer change without a receipt change is
> impossible to hide. Fetch any day and look:
> `https://hope-bittensor-api.onrender.com/v1/daily/2026-08-18/receipt`
> (`document.metrics.formula` → `{"version": "v2", "weights": {"quantile":
> 0.5, "coverage": 0.1, "direction": 0.15, "goal": 0.15, "normaliser":
> 0.9}}`). Train against v2.

| Component | Weight |
| :---- | :---- |
| Quantile accuracy (pinball on P10/P50/P90) | **50%** |
| Calibration | **20%** |
| Directional accuracy | **15%** |
| Goal-metric accuracy | **15%** |

> **Amended 2026-08-24 — missing an episode now costs a full-weight zero.**
> This document previously said a missed prediction "does not insert a zero
> score; it simply adds no evidence." That rule made absence on hard days
> strictly profitable and is retired: from 24 August, every episode of a
> subnet-run day you do not return a scoreable prediction for enters your
> standing as a **zero at the full episode weight** — the same standing mass
> a covered episode contributes. Covering an episode at any honest score
> therefore always leaves a standing at least as high as skipping it. Days
> the subnet fails to run charge nobody, and every applied charge is
> published at `/v1/daily/absence-penalties`. Full rule and the openly
> recorded same-day floor correction: [SN21_REWARDS.md](./SN21_REWARDS.md).

## Small campaigns: conversions as a count (rule amendment, published 2026-10-31)

Rule 4 of [How each result is measured](#how-each-result-is-measured-rule-amendment-published-2026-10-23-effective-2026-10-30)
leaves out the conversion result when fewer than 3 conversions are expected
after the change. For those results your conversions forecast is also scored
as a **count**:

- expected count `E` = the campaign's daily conversions before the change ×
  the days after it (the same expectation as rule 4); actual count `y` = its
  daily conversions after the change × the same days;
- your predicted count `μ = E × (1 + p50)`, from the `conversions_delta_pct`
  p50 you already send (a count below 0 reads as 0). No new field;
- the error is the Poisson deviance `D(y, μ) = 2 · (y · ln(y / μ) − (y − μ))`,
  with `y · ln(y / μ)` = 0 when `y` = 0, so zero counts are handled;
- **count score** `= D(y, E) / (D(y, μ) + D(y, E))`: 0.5 is as good as
  predicting no change, 1.0 is exact, below 0.5 is worse. When both errors
  are 0 the score is 0.5.

Two dates, both by the day a result is scored:

| From the results scored on | What happens |
| :---- | :---- |
| **2026-11-07** | The daily accuracy record shows, under `small_campaign_counts`, each miner's count score pooled over that day's small-campaign results (the deviances summed first). Shown, not counted. |
| **2026-12-05** | On each such result the count score is the conversion part of the score: entry score = ½ × the score it would get without the count + ½ × the count score. |

Only results that rule 4 left without a conversion result are affected, so
in practice only episodes of `BD-2026-10-29` and later; their first 7-day
results are scored on 2026-11-08. A result with no conversions forecast keeps
its score. Results already scored do not change.

**Example.** `E` = 1.4 (0.2 conversions a day before, 7-day horizon) and the
campaign gets `y` = 0. "No change" (μ = 1.4) has `D` = 2.8.

| Your p50 | μ | D(y, μ) | Count score |
| :---- | :---- | :---- | :---- |
| −50% | 0.7 | 1.4 | 2.8 / (1.4 + 2.8) = **0.67** |
| 0% | 1.4 | 2.8 | **0.50** |
| +50% | 2.1 | 4.2 | 2.8 / (4.2 + 2.8) = **0.40** |

## Account attrition (stop spending / leave the network)

Some accounts stop spending or disconnect after a change is already in a basket. Scoring keeps whatever has **already settled**, and **explicitly drops** every horizon that has not yet settled — with a recorded reason. This is the same for every miner: no reward and no penalty on the dropped horizons.

| Rule | Effect |
| :---- | :---- |
| Horizon whose settle day is **already past** when the account leaves / goes unmeasurable | **Still scored** once, as usual. Never re-opened. |
| Horizon that has **not yet settled** | **Dropped** from scoring for all miners. Recorded as censored with a reason (e.g. `left_system`, `spend_inactive`). Not a zero. |
| Longer horizons after a censor | Also dropped. Censoring a horizon implies censoring all later unsettled horizons on that episode. |
| Horizon blend weights | Already-scored horizons keep their published blend weight. Dropped horizons contribute no standing entry and are **not** renormalised onto the survivors. |

**Example.** Action-window ends day 0. Horizons first score on day 10 / 17 / 31. The account leaves the network on **day 12**:

| Horizon | Settle (approx.) | What happens |
| :---- | :---- | :---- |
| 7-day | day 10 | Already settled → **scored and kept** |
| 14-day | day 17 | Not yet settled → **dropped** (`left_system`) |
| 28-day | day 31 | Not yet settled → **dropped** (`left_system`) |

Your standing keeps the 7-day entry only. That is absent evidence for 14- and 28-day — the same shape as a missing prediction, except the reason is account attrition, not a miner miss.

Accounts that have already left or gone quiet are also filtered out of **future** baskets (they no longer contribute new qualifying changes). Attrition above is only about episodes that were already revealed.

## How horizons blend into your standing

When a horizon finalises, it enters your standing with a **horizon blend weight** that depends on measurement resolution. Across an episode’s three horizons, blend weights sum to **1.0**.

| Resolution | 7-day | 14-day | 28-day |
| :---- | :---- | :---- | :---- |
| High | 0.20 | 0.35 | 0.45 |
| Medium | 0.15 | 0.30 | 0.55 |
| Low | 0.00 | 0.20 | 0.80 |

Longer horizons weigh more; noisier (lower) resolution shifts weight further toward 28-day.

### Measurement resolution (rule amendment, published 2026-09-05)

The table above has always been published with three rows. From the
effective date below the row an episode uses is **derived from what the
episode touched**, per the April 2026 design; until then every episode was
scored as *high*.

| Resolution | When | 7d / 14d / 28d blend | Episode weight |
| :---- | :---- | :---- | :---- |
| High | every change in the episode is campaign-level (budget, campaign pause, bid strategy, target, campaign criteria, campaign assets) | 0.20 / 0.35 / 0.45 | 1.0 |
| Medium | any change sits below the campaign (ad group, ad, keyword, ad-group criterion or asset), measured on its parent campaign | 0.15 / 0.30 / 0.55 | 0.7 |
| Low | a sub-campaign change whose share of the parent is below the published impact floor | 0.00 / 0.20 / 0.80 | 0.4 |

A composite episode is judged on **every** constituent: all campaign-level
is high; any sub-campaign constituent is medium. *Low* needs the impact
ratio, which is not yet recorded per episode; until it is, no episode is
low. The episode weight multiplies the entry's standing mass, so a medium
entry carries 0.7 of a high entry's evidence.

The resolution and the resulting entry weight are written on every receipt
entry (`resolution`, `weight`) from the effective date, and the resolution
you are being scored at is the `measurement_resolution` in the episode
payload you receive.

Effective date: **2026-09-05** — applied to entries finalised on or after
that date. Entries already in the standing ledger are unchanged.

## Your standing (moving average)

Your published standing is an **episode-age-weighted** mean of scored entries — **not** a per-day average.

- Each scored (episode, horizon) enters at its settle day.
- Weight decays with age: half-life **12 days**, window **35 days** (amended below).
- A thin Saturday contributes fewer entries and therefore less influence — automatically. No special weekend rule.

### Standing method (rule amendment, published 2026-09-04)

From the effective date below, three things change in how the entries above
are averaged. Nothing changes in how an entry is scored, and the receipts
stay as they are.

1. **Entries are relative to the field on the same change.** Each entry
   becomes your score **minus the mean score of every miner scored on that
   same (episode, horizon)**, computed from the receipt of the settle day. A
   standing of +0.03 means you were 0.03 above the field on the identical
   changes; the mix of change types you were scored on no longer moves your
   number. Every input is in the published receipt.
2. **Half-life 7 days, window 28 days** (were 12 and 35). Your standing is
   your last four weeks, with the most recent week counting most: evidence
   from three weeks ago carries one eighth of the weight of today's, and
   nothing older than four weeks counts at all. No position can be held on
   stale evidence.
3. **Shrinkage toward the field.** The average carries a prior of **250**
   prediction-mass at the field level (0.0 in relative terms): a standing
   starts at the field and moves out only as evidence accumulates. The
   number is the placement floor; a miner at the floor has exactly half of
   its standing decided by evidence.

An uncovered episode (absence rule) enters at the published floor as
before; in relative terms that is the floor minus the field, i.e. below
every honest entry.

| Parameter | Before | From the effective date |
| :---- | :---- | :---- |
| Entry value | score | score − field mean on the same (episode, horizon) |
| Half-life | 12 days | 7 days |
| Prior mass toward the field | none | 250 |
| Window | 35 days | 28 days |
| Champion promotion lead | 5% relative | 0.01 absolute (see rewards doc) |
| Weight-curve score threshold | 0.0 | not applied: the top 20 by standing earn the published shares |

The half-life, prior mass and window belong to this amendment and take effect
with it, on its effective date; a run before that date keeps the "before"
column whatever the operator has configured ahead of time.

**What the public board shows.** A relative standing sits near zero by
construction (a field-average model reads 0.000), so the leaderboard's
headline number is the **absolute accuracy** — the age-weighted mean of the
absolute scores over the same window and half-life, without the prior — and the
relative standing is shown beneath it as a signed edge over the field. Rows are
ranked by the relative standing, which is what pays. Both numbers are published
per hotkey in each day's allocation audit (`standings`: `relative`, `absolute`,
`rank`). A hotkey whose evidence is still under the placement floor has no
standing and no rank yet; it is listed all the same, with its accuracy so far
and its evidence against the floor, and the audit's `placement` block carries
the same numbers.

**What this means for a new model.** Its first entries land 10 days after
its first basket (the 7-day horizon plus the 2-day settling window), the
14-day entries a week later, the 28-day entries two weeks after that. From
the first landing it accrues evidence every day; it clears the placement
floor within days at full coverage, the earning-set tenure after seven
scored days, and from then on its rank follows its edge over the field on
the changes of the last four weeks. Incumbents are measured on exactly the
same window, so a better recent model overtakes within two to three weeks
of its first landing, and no faster than the evidence supports.

Effective date: **2026-09-05** (the daily run of that date and every run
after it). The parameters in force are published in each day's allocation
audit (`/v1/daily/{day}/allocation-audit`, `standing_method`); a run before
the effective date reports `absolute` there. Applied forward, never
retroactively: no published score, receipt or past weight changes.

### Current model, current form (rule amendment, announced 2026-09-14, revised 2026-09-15)

Under the settle-day rule above, a replaced model kept deciding a miner's
rank for weeks: nothing the new model predicts settles for 10 days, the old
model's 14- and 28-day results keep landing at full weight for 31 days, and a
bad settle day then takes a week to lose half its weight. A miner who fixed
their model saw accuracy rise and rank stay flat. From the effective date
below, two things change in how entries are weighted. Nothing changes in how
an entry is scored, in how entries are aged, or in the half-life, window and
prior; the receipts stay as they are; and everything below is recomputable
from published documents.

> **Revised 2026-09-15.** The version announced on 14 September also aged
> entries from the prediction day with a 7-day half-life. Miners showed from
> the receipts that this would have cut the 28-day horizon's share of a
> standing from 29% to about 6%, against the published blend weights. That
> part is withdrawn; entries keep settle-day ages.

1. **A replaced model fades as the current one shows evidence.** Each
   hotkey's **current model** is the digest it runs, dated from the first
   basket day that digest ran (published per hotkey in the allocation audit,
   `standing_method.model_since`). Entries predicted **before** that day are
   weighted down **in proportion to the evidence the current model has
   shown**: their weight falls linearly from full at zero current-model mass
   to **one quarter** once the current model's own entries inside the window
   carry **250** prediction-mass (the placement floor), and stays at a
   quarter above that. The discount applies to an entry's share of the
   **mean** only: the prior toward the field, the placement floor and
   tenure count every entry's full mass. So a switch to an equally good
   model leaves the standing where it was, a better one lifts it as its
   rows arrive, a worse one lowers it, and switching as such costs nothing.
   In symbols, standing = (Σ rel·w·f / Σ w·f) × (Σ w / (Σ w + 250)), with
   f the discount and w the age-weighted entry weight. A new commit cannot
   shed a bad month before it has shown anything; a model with half the
   floor's evidence is half-way there; and there is no single day on which
   a standing jumps. The boundary is the
   **latest** model change, but a change counts only if it comes at least
   **7 days** after the previously counted change, so re-committing every
   few days cannot keep restarting the discount.
2. **The field mean counts one hotkey per copy group.** An entry is still
   your score minus the field mean on the same (episode, horizon), but the
   mean is taken over one hotkey per group the duplicate-model and lineage
   controls identify that day (the member that holds the seat, named in the
   audit), so a model's weight in the benchmark does not grow with the
   number of hotkeys running it. Copies are still scored against the mean.
   A cell scored only by copies keeps the plain mean.
3. Everything else is unchanged: settle-day ageing, half-life 7, window 28,
   prior 250, the absence rule, tenure, the placement floor, the curve.

| Parameter | Settle-day rule (2026-09-05) | From the effective date |
| :---- | :---- | :---- |
| Age measured from | settle day | settle day (unchanged) |
| Half-life / window / prior | 7 / 28 / 250 | 7 / 28 / 250 (unchanged) |
| Previous model's entries | full weight | share of the mean × linear from 1.0 (current model has 0 mass) to 0.25 (250 mass in the window); full mass for the prior and the floors |
| Model boundary | — | latest model change, at least 7 days after the previous counted change |
| Field mean averages | every scored hotkey | one hotkey per copy group |

**What this means for a new model.** Its first entries still land 10 days
after its first basket; outcomes must mature and no rule changes that. As
its own evidence accumulates, the old model's entries count for less, down
to a quarter once the new model holds the floor's worth of evidence, so a
better model is ranked on its own work within about two weeks of its first
landing rather than five. The leaderboard's headline accuracy uses the same
weights, so the number a miner watches and the number that ranks them move
together.

**Receipts** carry the basket day as `predicted_on` (from 14 September 2026)
and the producing image as `model` (short digest, from 15 September 2026);
for older receipts the prediction day is the basket the episode was released
in, or `finalized_on − horizon − 3`.

An entry whose prediction was made by a later run of its basket day carries
`run`:

- `"resumed"`: the day's first run stopped before it reached your model, and a
  later run finished the day;
- `"retry"`: your model failed on our side (a failed pull, low disk, our own
  limit) with no predictions, and was run again.

Each receipt lists in `runs_recorded_for` the basket days of its entries whose
runs are recorded from the day's first run on. On those days an entry without
`run` came from the day's first run. An entry predicted on any other basket day (one run before run
records were kept, December 2026) can't say which run made it.

Effective date: **the daily run of 2026-09-17** and every run after it.
Applied forward, never retroactively: no published score, receipt or past
weight changes. The parameters in force are published in each day's
allocation audit (`standing_method.model_epoch`, `model_since`,
`previous_model` naming the hotkeys discounted that day and the factor
applied, and `previous_model.ramp` giving, for every hotkey with a model
boundary, the current model's in-window prediction-mass, the mass still
needed to reach the 250 threshold and the factor its earlier entries
carry, `field_mean`). Before it took effect, a daily dry run of the rule was
published for 14-16 Sep 2026 at `/v1/daily/{day}/standing-preview`; it
retired when the rule came into force (see SN21_VERIFYING.md).

Cold-start evidence floors (used when placing you for emissions — see rewards doc):

| Floor | Predictions in window | Meaning |
| :---- | :---- | :---- |
| Placement | **250** | Minimum evidence before you can earn under the curve |
| Full standing | **1000** | Full standing confidence |

**First-cycle bootstrap.** During the weekly→daily transition the placement
floor started at **50**; it is **250** from the run of 2026-11-17 (notice of
2026-11-10). The full-standing floor stays **1000**. See the note in [SN21_REWARDS.md](./SN21_REWARDS.md#placement-eligibility).

---

## Worked examples

### Example A — one (episode × horizon) score

Suppose the four component scores for a single high-resolution 7-day prediction are:

| Component | Raw score | Weight | Contribution |
| :---- | ---: | ---: | ---: |
| Quantile | 0.80 | 0.50 | 0.40 |
| Calibration | 0.70 | 0.20 | 0.14 |
| Directional | 1.00 | 0.15 | 0.15 |
| Goal | 0.60 | 0.15 | 0.09 |
| **Episode×horizon score** | | | **0.78** |

That **0.78** is what enters the standing machinery for this finalisation (before horizon blend weight).

### Example B — one episode across three horizons (high resolution)

Same episode, three horizons finalise on different days. High-resolution blend weights: 0.20 / 0.35 / 0.45.

| Horizon | Settle day | Score | Blend weight | Standing entry weight |
| :---- | :---- | ---: | ---: | ---: |
| 7-day | Day 10 | 0.78 | 0.20 | 0.20 |
| 14-day | Day 17 | 0.72 | 0.35 | 0.35 |
| 28-day | Day 31 | 0.70 | 0.45 | 0.45 |
| **Episode total** | | | **1.00** | **1.00** |

Each row is a separate standing entry on its settle day. Nothing is re-scored when a later horizon lands.

### Example C — standing with age decay (half-life 12 days)

As of **Day 31**, you have only the three entries above (ages 21, 14, and 0 days). Age weight = `0.5 ** (age / 12)`:

| Entry | Score | Blend | Age (days) | Age weight | Effective weight (`blend × age`) | Weighted score |
| :---- | ---: | ---: | ---: | ---: | ---: | ---: |
| 7-day | 0.78 | 0.20 | 21 | 0.5^(21/12) ≈ **0.297** | 0.20 × 0.297 ≈ **0.059** | 0.78 × 0.059 ≈ **0.046** |
| 14-day | 0.72 | 0.35 | 14 | 0.5^(14/12) ≈ **0.445** | 0.35 × 0.445 ≈ **0.156** | 0.72 × 0.156 ≈ **0.112** |
| 28-day | 0.70 | 0.45 | 0 | **1.000** | 0.45 × 1.000 = **0.450** | 0.70 × 0.450 = **0.315** |
| **Totals** | | | | | **≈ 0.665** | **≈ 0.473** |

**Standing** ≈ `0.473 / 0.665` ≈ **0.71**.

A thin day with fewer entries would simply add fewer rows — there is no per-day average step.

### Example D — missing a prediction

**Pre-amendment behaviour (until 23 August):** if you never submitted the 14-day prediction, the Day-22 row never appeared — absent evidence, no zero.

**From 24 August (absence penalty):** an episode you do not cover at all on a subnet-run day enters your standing as a zero at full episode weight on that day, so skipping is never better than an honest prediction. (A *partially* covered episode still scores only the horizons you submitted; the penalty charges per uncovered episode of the day's basket, not per horizon.) See [SN21_REWARDS.md](./SN21_REWARDS.md#absence-penalty-rule-amendment-published-2026-08-24).

### Example E — account leaves after 7-day has settled

Same high-resolution episode as Example B. The account disconnects on **day 12**.

| Horizon | Settle day | Result |
| :---- | :---- | :---- |
| 7-day | Day 10 | **Scored** (0.78 × blend 0.20) — already settled before disconnect |
| 14-day | Day 17 | **Dropped** — reason `left_system`; no standing entry for anyone |
| 28-day | Day 31 | **Dropped** — reason `left_system`; no standing entry for anyone |

Standing uses only the 7-day row. Blend weight stays **0.20** for that entry; the 0.35 / 0.45 from the dropped horizons are not redistributed.

## What scoring does **not** decide

- **Who earns emissions** and the share curve → [SN21_REWARDS.md](./SN21_REWARDS.md)
- **Alpha stake / hold requirements** → [SN21_STAKING.md](./SN21_STAKING.md)
- **Cutover dates and bridge payouts** → [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md)

## Related

- Why daily: [SN21_WHY_DAILY.md](./SN21_WHY_DAILY.md)
- Model / container contract: [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md)
- **Checking our arithmetic:** [SN21_VERIFYING.md](./SN21_VERIFYING.md) — every
  scored day is published as a signed receipt (outcomes used, predictions
  verbatim, each score's components) and you can recompute your own scores from
  it with `scripts/verify_day.py`. Censored horizons are stated in the receipt
  with their count and reason, so a dropped horizon is visible rather than
  silent.
