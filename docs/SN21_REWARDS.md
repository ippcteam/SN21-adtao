# SN21 — Rewards (daily stream)

| | |
| :---- | :---- |
| **Version** | 1.1 |
| **Audience** | Miners |
| **Status** | Authoritative for daily-stream emissions |
| **Last updated** | 2026-08-04 |
| **Update independently of** | [SN21_SCORING.md](./SN21_SCORING.md) · [SN21_STAKING.md](./SN21_STAKING.md) · [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md) |

This document explains **how emissions are allocated** once you have a standing. It does **not** explain how individual predictions are scored — that is [SN21_SCORING.md](./SN21_SCORING.md).

---

## In one line

Your **standing** (moving-average score) is mapped through a **published weight curve** into on-chain weights; emissions flow continuously on Bittensor’s tempo from those weights. The model that **runs live** (champion) is chosen by a separate, stricter rule.

> **Where you see it.** The public dashboard updates itself daily: each
> day's report publishes automatically when the scoring run completes
> (from 20 August 2026). Only corrections and weekly-era reports go
> through manual review.

> **Leaderboard vs chain — the timing, stated once.** Scores, the
> leaderboard, and on-chain weights update on three clocks:
> 1. **Scoring** happens once per day, when the daily run settles matured
>    outcomes (late morning UTC).
> 2. **The leaderboard** publishes minutes after that run — it reads the
>    fresh standings directly.
> 3. **The chain** lags by design: the validator commits the new weight
>    vector under Bittensor's commit-reveal, which reveals roughly **72
>    minutes** after the commit, and emissions then move on the chain's own
>    tempo. So on-chain rankings normally reflect a leaderboard change
>    within **one to three hours**, not instantly.
>
> If the chain has not caught up with the leaderboard within ~6 hours,
> that is not the mechanism — report it in the miner channel. (This
> happened 2026-08-22→24: a scheduler fault stopped fresh commits while
> the activity heartbeat kept re-signing the previous vector, so the chain
> looked alive but frozen. A miner's report surfaced it; the commit path
> no longer depends on the retired weekly cadence.)

## From standing to weight

1. Scoring produces a per-miner standing ([SN21_SCORING.md](./SN21_SCORING.md)).
2. Standings pass through the **weight curve** below.
3. Validators set weights on chain; emissions follow Bittensor’s own tempo (~every 72 minutes). There is **no weekly payout event** in the steady-state daily stream.

During cutover, bridge rules and **indicative** burn rates may temporarily modify who is paid — see [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md). Burn is not fixed; it may be adjusted at any time (see below).

## The weight curve

Steep, but **no winner-take-all cliff**. Rank-based shares among earners; below the score threshold → zero weight. Hard ceiling on how many miners earn.

| Rank | Share of miner emissions (before re-normalisation) |
| :---- | :---- |
| 1st | **50%** |
| 2nd | **25%** |
| 3rd | **10%** |
| 4th+ | Geometric tail: each next rank gets **80%** of the previous share (50% before 11 September 2026; see Parameter reviews) |
| Cap | At most **20** earners |
| Floor | Standing **below** the published score threshold → **0** weight |

If fewer than the full curve of earners qualify, shares are re-normalised so weights still sum to 1.0 (ratios preserved).

**If you ranked outside the cap, your row says so.** The paid set is a fixed
size, so on any day where more than 20 miners qualify, qualifying miners will
place outside it. That is not a penalty and nothing is held against you: your
score stands, your model keeps being executed daily, and tenure keeps
accruing. The daily report shows this on your own row as **"Ranked below the
earning cut"**, so an unfunded row always carries a reason rather than being
left blank.

Ties break deterministically: higher standing first; equal standing → miner id ascending.

**Published score threshold:** starts at **0.0** (review-adjustable). At threshold or above earns; strictly below does not.

> Under the relative standing method ([SN21_SCORING.md](./SN21_SCORING.md),
> rule amendment of 2026-09-04) a standing of 0.0 means "level with the
> field", so the threshold is **not applied** there: the top **20** by
> standing earn the shares above, exactly as this table states. The threshold
> in force is published in each day's allocation audit.

## Placement eligibility

You need enough scored predictions in the standing window before the curve can place you:

- **250** scored predictions → eligible for placement
- **1000** → full standing confidence
- under the floor you are still listed on the leaderboard, with your accuracy
  so far and your evidence against the floor; the curve cannot place you
  until you reach it

> **The floor is 250 from the run of 2026-11-17** (notice of 2026-11-10).
> During the weekly→daily transition the settled evidence was thin by
> construction, so the placement floor started at **50**. Daily volume has
> since built up: on 10 Nov every hotkey in the top 25 held more than 1,700
> scored predictions, so the step-up to 250 changes no paid seat. The
> full-standing floor stays **1000**.

(Details in [SN21_SCORING.md](./SN21_SCORING.md).)

## Absence penalty (rule amendment, published 2026-08-24)

A board position must be defended every day the subnet runs. From the
published effective date:

**Every episode of a subnet-run day that you do not return a scoreable
prediction for enters your standing as a zero (floor score 0.00), carried
at the full episode weight — the same 1.0 standing mass a covered episode
contributes across its horizons.** Miss a 400-episode day, carry 400
full-weight zeros in your average. Cover the day fully and this rule never
touches you.

> **Corrected 2026-08-24, the same day the rule went live, before any
> charge was ever applied** (the public penalty log was still empty). The
> floor was first published as 0.30, argued from day-MEAN score bands.
> That was wrong in two ways, and we would rather say so than let anyone
> optimise against it: 11.4% of real per-entry honest scores fall below
> 0.30 (measured over 134,425 production entries), so on those episodes
> the "penalty" would have paid better than an honest prediction; and the
> single 0.20-weight charge carried a fifth of a covered episode's
> standing mass, so dropping a below-average episode stayed rational.
> Both corrected: floor 0.00 at full weight, so covering an episode at
> any honest score always leaves a standing at least as high as dropping
> it. No penalty was ever applied under the old numbers.

The design, stated plainly so nobody has to reverse-engineer it:

0. **What counts as covered.** An episode is covered when your output carries a
   non-empty block for every horizon the episode lists in
   `episode_metadata.outcome_horizons_days`. An empty, partial or null
   `horizons` is an abstention and the episode is charged as uncovered.
1. **No threshold to duck under.** The score penalty charges every
   uncovered episode — covering 80% of a day still charges the other 20%.
   Predicting only the comfortable episodes is not a strategy.
2. **No exit.** You are charged for every uncovered subnet-run day for as
   long as you hold any entries in the 35-day absence window (this
   window decides only who is charged; your standing averages the last 28
   days, see [SN21_SCORING.md](./SN21_SCORING.md)). Going
   quiet does not freeze your number — it bleeds it toward the floor
   until you return, or your entries age out and you leave the board the
   natural way. This is deliberate: a standing you are not defending is
   not a standing.
3. **A penalty can never beat honesty.** The floor (0.00) is at or below
   every achievable honest score, and the charge carries the same weight
   a covered episode would have — so predicting always weakly dominates
   skipping, episode by episode, with no tail exception. The floor value
   is published here and any change to it is a published rule change.
4. **Days the subnet fails to run charge nobody.** Our downtime is never
   your penalty.
5. **One charge per (day, miner), forever** — re-runs and catch-up sweeps
   cannot double-charge, and every applied charge is published at
   `/v1/daily/absence-penalties` beside the receipts, so your standing —
   penalties included — reproduces from public documents alone.

Why: under the previous rules, absence touched only transient weight and
never the score, so a miner absent on hard days kept an average built
only on easy days — and held first place with it while every participant
moved. That is not a board worth topping. This amendment makes absence a
scored event, which is the only way "show up every day" means anything.

## Absence and model updates (rule amendment, published 2026-10-23, effective 2026-10-30)

From the run of **2026-10-30**:

1. **Absence stops when nothing real is left.** Point 2 of the absence
   penalty ("No exit") said charges last until you return or your entries
   age out. In practice they never aged out: each day's charge was itself an
   entry in the window. From this date a hotkey is charged only while it
   holds at least one **real** scored result in the 35-day window. A miner
   who has left stops being charged once its last real result is older than
   35 days; its remaining zeros then age out and it leaves the board. A
   miner whose model is running is charged exactly as before.
2. **A new model does not stop your running one.** If you commit a new
   model and it is waiting for admission or is rejected, your **last
   admitted model keeps running** and being scored. The new model takes
   over on the first run after it is admitted. The model that runs is
   always one that passed admission, and only ever your own. The
   registration status feed shows both: `current_digest` (the one you
   committed) and `running_digest` (the one still running).

Results already scored and charges already applied do not change.

## Models unchanged for 40 days (rule amendment, published 2026-11-09, effective 2026-11-16)

From the run of **2026-11-16**, a model that has run unchanged for 40 days is
no longer run.

1. **Unchanged** means the same image digest. The count starts on the first
   daily run on which that digest delivered predictions (that day is day 1)
   and runs every calendar day after it. A day your model did not run does
   not reset it; committing a new digest that is admitted and runs starts a
   new count from its own first run. The count belongs to the digest, not to
   the hotkey: going back to a digest you ran before continues its count from
   its first run, and the same digest on another hotkey counts from its first
   run too.
2. **From day 41 the model is not run:** no score, no pay and no absence
   charge for it. Your hotkey stays registered. To come back, commit a new
   model; it goes through admission like any new model and starts its own 40
   days from its first run.
3. **A removed model cannot come back unchanged.** Its digest is never run
   again, from any hotkey. A rebuilt copy has a new digest, so at admission
   every new model's predictions on the admission corpus are compared with
   each removed model's, using the same check as "One payer per model". A
   model that predicts the same is refused as `same_as_removed_model`. A real
   update is a model that predicts differently.
4. **Models already past 40 days on 2026-11-16** are not run from that day.
   No model stops before 2026-11-16.

**How to see your date.** From the run of 2026-11-10, the registration status feed
(see the miner quickstart, step 3) carries three fields for each hotkey whose
committed digest is the one it has been running: `model_since` (its first
run day), `days_unchanged` (counting that day as 1) and `not_run_from` (the
first day it will not run). The same date is shown on the miner status page
at adtao.io/sn21/miner-status. A model that has not run yet has no date.

**Working it out from the chain.** Your commitment
(`sn21-model:v1:<repo>@sha256:<digest>`) is on chain with the block it was
made in. A digest can first run on the first daily run after it is admitted,
so its first run day is never earlier than the day of that block, and
`not_run_from` is that first run day plus 40 days. The commitment gives the
earliest possible date; the status feed gives the exact one, because
admission can take more than a day.

Results already scored and charges already applied do not change.

## Stopping your model (rule amendment, published 2026-12-13, effective 2026-12-20)

From the run of **2026-12-20**, a miner can stop its own model by committing
`sn21-model:v1:stop` from its hotkey (MINER_MODEL_SPEC.md, "Stopping your
model"). From the first run that reads it, and for at least 7 run days:

1. **The hotkey is not run**, nor its last admitted model.
2. **No absence charge** for the baskets of those runs. A basket missed
   before the stop is charged as before.
3. **No pay and no seat.** A stopped champion's seat is vacated. Past scores
   are kept and age as any model's do.
4. **The 40-day count does not pause.** It runs every calendar day, so a
   digest that reaches day 41 while stopped is not run again when the stop
   ends.

The registration status feed and the miner status page show `stopped`, with
`stopped_from` and `can_restart_from`. Before 2026-12-20 a stop commitment is
read like any commitment that is not a model, and the absence rule applies.

## Shared negative keyword list changes (rule amendment, published 2026-10-23, effective 2026-10-30)

From the run of **2026-10-30**, keywords added to or removed from a shared negative
keyword list are served as episodes, one per campaign the list is attached
to (`SHARED_NEGATIVE_KEYWORD_ADD` / `SHARED_NEGATIVE_KEYWORD_REMOVE`). They
are scored exactly like every other change. The fields, and how the time of
a change is worked out, are in [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md)
("Shared negative keyword lists"). A model that does not recognise the new
types keeps working; an episode it covers is scored as usual.

## Every episode lists 28 days (rule amendment, published 2026-10-13, effective 2026-10-20)

Scoring and the admission gate have always used the 7, 14 and 28-day
horizons, but each episode's `episode_metadata.outcome_horizons_days` listed
only `[7, 14]`. A model that followed the payload and skipped 28 days was
rejected at admission.

From the basket of **2026-10-19** (run on **20 October**), every episode lists
`[7, 14, 28]`. Under
rule 0 above, an episode then counts as covered only when your output has a
non-empty block for all three. A model that already returns 7, 14 and 28 (as
the reference model and most miners do) needs no change. A model that returns
only 7 and 14 must add 28 before that date, or each episode is charged as
uncovered.

Nothing else changes: the horizon blend, the settle days (15, 22 and 36 days
after the change) and the admission gate stay as they are.

## Earning-set activation (rule amendment, published 2026-08-26)

Two rules governing WHO the curve pays are active from **2026-08-26**,
applied from that day's run forward, never retroactively. Standings,
receipts, and past weights are unchanged.

**1. One payer per model — switched ON.** The rule below ("One payer per
model") was published with its switch-on pending; that switch-on is now
effective 2026-08-26. Detected groups are published with their working in
the day's allocation audit, as promised.

**2. Earning-set tenure — new.** A hotkey enters the paid earning set only
once it has scored entries on at least **7 distinct settle days** within the
standing window. Before that:

- the hotkey appears on the leaderboard as usual — scores are facts and
  accrue from the first settled entry;
- its model keeps being executed daily, which is exactly how tenure
  accrues: keep a model committed and running, and the horizons maturing
  do the rest;
- it holds no seat in the paid curve, so a standing computed over a small
  number of settled days cannot out-earn a track record.

Why: a standing is an average, and an average over one or two settled days
carries no evidence of sustained accuracy. Payment follows a track record.
The day count uses the same distinct-scored-days measure the champion rules
already use; absence-penalty entries count as scored days (sitting out
accrues days only at full-weight zero scores, which is not a path into the
curve anyone would want). The gate never removes the last remaining
eligible miners: if applying it would empty the curve entirely, it stands
down for that day and the allocation audit records that it did.

## Copy detection: point estimates and lineage (rule amendment, published 2026-08-29)

Two additions to "One payer per model" below, effective **2026-08-29**,
applied from that day's run forward, never retroactively. Standings,
receipts and past weights are unchanged.

**1. Matching point estimates count as the same model.** The rule below
grouped hotkeys whose predictions were byte-identical. A prediction carries
a point estimate and an interval around it, so two submissions could carry
the same point estimate on every episode and still be counted as separate
payees because their interval bounds differed. From the effective date the
point estimates are also compared on their own: hotkeys whose point
estimates match exactly across the day's shared episodes form one group and
pay one principal.

Both tests are exact. There is no tolerance and no parameter to sit outside,
and both publish their groups in the day's allocation audit, so anyone
holding the day's receipt can recompute the grouping and check it.

**2. Behavioural lineage is in force, at parameter version `lineage-v1`.**
The four-signal test described in [the threat
model](./SN21_THREAT_MODEL.md#12-copy-a-model-and-perturb-the-output-slightly)
is switched on. As published there, we give the mechanism and the parameter
version rather than the four numbers; the version in force is recorded in
every day's allocation audit alongside the groups it produced.

The exemptions in "One payer per model" apply unchanged to both tests. In
particular the published reference model is exempt: a group containing a
hotkey running the reference stands down as a whole rather than paying one
member and excluding the rest. The allocation audit records whether an
exemption was in force on the day, so its absence is visible rather than
assumed.

## Champion vs earner (two different seats)

| | **Weights (who earns)** | **Champion (who runs live)** |
| :---- | :---- | :---- |
| Decides | Emission share via the curve | Which model runs across real accounts |
| Changes when | Standings move through the curve | All three promotion tests pass |

### Champion promotion

The champion changes **only** when a challenger:

1. leads the incumbent’s moving average by at least **5%** (relative) — under
   the relative standing method ([SN21_SCORING.md](./SN21_SCORING.md), rule
   amendment of 2026-09-04) this becomes an **absolute** lead of at least
   **0.01**, because a standing measured against the field sits near zero
   and a percentage of it means nothing — **and**
2. has held that lead for **7 consecutive days**, **and**
3. has at least **14 scored days** of history.

Miss any one → incumbent stays. Weights can shift gradually while the champion seat does not.

## One earning seat per coldkey

One coldkey holds at most one earning seat. When several hotkeys under the
same coldkey are placed, the one with the highest standing keeps the seat;
ties go to the earlier model commitment, then the hotkey. The others still
run, still score and stay on the leaderboard, but they earn nothing that
day. The seat is decided again every day from the standings, so it moves
when they do. Each day's allocation audit lists the hotkeys left out by this
rule. Why the limit is one: see [SN21_THREAT_MODEL.md](./SN21_THREAT_MODEL.md) §1.5.

## One payer per model (copied models)

Models must be public and pullable, so copying one is trivial. The rules
make it unprofitable rather than pretending it is impossible:

- **Ties go to the first submission.** Ranking is standing, then precedence,
  then hotkey — precedence being when a model was first committed on chain,
  and for identical behaviour, when the published daily receipts first
  record a miner producing it. You can grind a hotkey; you cannot commit
  before the model you copied existed, and you cannot appear in the
  receipts before its author did.
- **Identical models pay once.** When several hotkeys run the same model —
  same digest, or a different digest producing the same behaviour — only the
  earliest submission earns. The rest are excluded from that day's earning
  set. Standings are untouched and the container keeps running: the
  exclusion lapses the moment the hotkey runs a model of its own. Same
  behaviour means any of three tests: byte-identical predictions, matching
  point estimates, or one lineage under the four-signal test (see the
  amendment above for the second and third).
- **The published reference model is exempt.** Running the reference
  unchanged is participation, not plagiarism. It is also how everyone
  starts. It cannot earn on its own, because admission requires beating the
  naive baseline by a published margin (5%, MINER_MODEL_SPEC.md §3) and the reference model does not clear
  its own bar — you are expected to start from it and improve on it.
- **Evidence, not accusation.** Every detected group is published with its
  working — the shared digest, or the matching prediction fingerprint,
  which anyone can recompute from the day's receipt. Applies from the day
  of switch-on, never retroactively.

Rebuilding your own image is safe: identity over a behaviour follows the
published record, so a rebuild does not reset your seniority to someone who
copied the old build. Protect a new model before its first commitment by
committing the digest while the image is still private — see the
[quickstart](./miner_quickstart.md).

> **Corrected 2026-10-09: one earner, not none.** When the same hotkeys are
> grouped by more than one of the tests above, the groups now agree on one
> earner: the earliest submission. For identical predictions, two hotkeys
> that first produce a day's fingerprint on the same day are ordered by the
> first day the published receipts record each of them, the same order the
> lineage test uses; previously that tie fell to the hotkey. If two groups
> would still leave a model with no earner, its earliest member keeps the
> seat, and the allocation audit lists it under `payee_restored`. This
> applies the rule as written above ("only the earliest submission earns");
> on 2026-10-07 and 2026-10-08 one pair was left with no earner.

## Quiet days

No special weekend multiplier. Thin baskets simply produce fewer scored predictions; your standing is per-prediction, so volume self-scales.

---

## Worked examples

### Example A — three earners (curve re-normalised)

Standings on a given day (all above threshold, all placement-eligible):

| Miner | Standing | Rank |
| :---- | ---: | ---: |
| Alice | 0.82 | 1 |
| Bob | 0.75 | 2 |
| Carol | 0.70 | 3 |

Raw curve shares: 50% / 25% / 10%. Sum = **0.85**. Re-normalise:

| Miner | Raw share | Weight after re-norm | Share of miner emissions |
| :---- | ---: | ---: | ---: |
| Alice | 0.50 | 0.50 / 0.85 ≈ **0.588** | ~58.8% |
| Bob | 0.25 | 0.25 / 0.85 ≈ **0.294** | ~29.4% |
| Carol | 0.10 | 0.10 / 0.85 ≈ **0.118** | ~11.8% |
| **Total** | 0.85 | **1.000** | 100% |

There is no cliff: if Bob’s standing rises toward Alice’s, ranks can swap and weights move — but nothing jumps from 0% to 100% on a single tick.

### Example B — five earners (geometric tail)

| Rank | Miner | Standing | Raw share |
| ---: | :---- | ---: | ---: |
| 1 | Alice | 0.84 | 0.50 |
| 2 | Bob | 0.78 | 0.25 |
| 3 | Carol | 0.72 | 0.10 |
| 4 | Dave | 0.68 | 0.10 × 0.8 = **0.08** |
| 5 | Eve | 0.65 | 0.08 × 0.8 = **0.064** |

Raw sum = **0.994**. After re-norm: Alice ≈ 50.3%, Bob ≈ 25.2%, Carol ≈ 10.1%, Dave ≈ 8.0%, Eve ≈ 6.4%.

Miners outside the top 20, or below the score threshold, get **0**.

### Example D — a full field of twenty (effective shares and the on-chain floor)

With twenty earners the tail is long enough to matter, and the shares you
actually receive are the re-normalised ones. Chain weights are 16-bit
integers (a share is multiplied by 65,535 and rounded), so a share below
about 0.0008% pays nothing on chain however it appears on a board.

| Rank | Share of miner emissions | On-chain weight (of 65,535) |
| ---: | ---: | ---: |
| 1 | 40.3% | 26,404 |
| 2 | 20.1% | 13,202 |
| 3 | 8.1% | 5,281 |
| 4 | 6.4% | 4,225 |
| 5 | 5.2% | 3,380 |
| 10 | 1.7% | 1,107 |
| 15 | 0.55% | 363 |
| 20 | 0.18% | 119 |
| **Top 3** | **68.5%** | |
| **Ranks 4–10** | **25.5%** | |
| **Ranks 11–20** | **6.0%** | |

Every listed earner is paid on chain. Below about rank 15 the share is
small; it is no longer zero. Under the previous 50% tail the same field paid
rank 1 52.6%, ranks 11–20 shared 0.08%, and ranks 17–20 rounded to zero on
chain.

### Example C — burn during cutover (does not change the curve)

Burn rates are **planned and indicative only** — they may change at any time. Using the *illustrative* 30% burn from the transition plan on **12 August**: if Alice’s curve weight is 0.588 of the *miner* pool after burn:

- **70%** of subnet miner emissions are paid out under the curve  
- Alice receives `0.588 × 70%` ≈ **41%** of total miner-side emissions that day  
- The burned share is not redistributed through the curve  

Stake hold is a separate gate: fail the alpha hold → **0** payout that day even with a high standing.

### Example D — champion vs earner

| Day | Alice standing | Bob standing | Bob lead vs Alice | Bob consecutive lead days | Bob scored days | Result |
| ---: | ---: | ---: | ---: | ---: | ---: | :---- |
| 1–6 | 0.80 | 0.86 | 7.5% (≥ 5%) | 1…6 | 20 | Bob earns more via the curve if ranked higher; **Alice stays champion** (hold not yet 7 days) |
| 7 | 0.80 | 0.86 | 7.5% | **7** | 20 | **Bob promoted** to champion (margin + hold + history all met) |

If on day 7 Bob’s lead shrinks to 3% (&lt; 5%), the hold clock resets — Alice remains champion.

## What replaces weekly tiers / EMA

The daily stream **does not** use Elite / Competitive / Participating bands or four-week EMA pools. Those were weekly-epoch machinery. The curve + standing replace them.

## Burn rate and stake

- **Burn** during cutover is published as a **plan only** in [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md). Figures are **indicative**. Because Bittensor’s emissions-allocation methodology is changing significantly, SN21 may **adjust burn at any time** to **protect and grow alpha value for all holders**. Adjustments will be announced as soon as practical; do not treat the transition table as a locked schedule.
- **Alpha hold / staking** requirements are in [SN21_STAKING.md](./SN21_STAKING.md).

Neither changes how an individual prediction is scored.

## Self-mining (operator-run miners)

The subnet operator runs its own miners on SN21. They are disclosed here so
every miner knows who else is in the game.

| UID | Run by |
| :---- | :---- |
| 1 | SN21 operator |
| 154 | SN21 operator |
| 221 | SN21 operator |

Last updated 2026-10-09. A UID can change (for example after a
deregistration); when one does, this table is updated.

## Parameter reviews

Numeric curve parameters (threshold, shares, cap, tail) are restated at **four-weekly** published reviews. Changes are announced in advance; nothing silent between reviews.

| Date | Change | Applies from |
| :---- | :---- | :---- |
| 10 September 2026 | Tail decay **0.5 → 0.8** (each rank after third gets 80% of the previous share). Top-three raw shares and the cap are unchanged. Reason: with a rising alpha hold, a seat that rounds to zero on chain cannot fund it; under 0.8 all twenty listed earners are paid on chain. | 11 September 2026, from that day's run forward; never retroactively |

The tail in force on any day is recorded in that day's allocation audit
(`controls.standing_method.curve_tail_decay`), so a vector can be recomputed
across the change.

## Related

- Scoring: [SN21_SCORING.md](./SN21_SCORING.md)
- Staking: [SN21_STAKING.md](./SN21_STAKING.md)
- Cutover: [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md)
- Why daily: [SN21_WHY_DAILY.md](./SN21_WHY_DAILY.md)

