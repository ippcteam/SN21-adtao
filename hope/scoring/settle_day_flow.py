"""Settle-day scoring — shadow predictions meet settled outcomes (E1 inflow).

The missing glue between M3 shadow mode and the D13 standings: when an
(episode, horizon) outcome finalises under the settle clock, every shadow
prediction for that episode is scored, becomes a HorizonResult, flows
through day_flow (horizon blend weights), and lands in the standing
ledger. From the first settlements (~stream day 15) standings begin
differentiating with no manual step.

Scoring formula: the backtest gate's published pair (gate.py) at
per-(episode,horizon) granularity — 0.7 × quantile + 0.3 × direction,
pinball loss normalised by the entry's own actual magnitudes, and the
zero-abstention rule (a zero p50 against a nonzero actual is a direction
MISS; without it a persistence model scores perfect direction by
abstaining — caught on the real W28–W30 corpus). The chain scorer
(onchain_adapter.score_one_miner_per_episode) is NOT reused here because
it blends a probability-calibration term whose truth (goal-miss /
instability observations) the outcome tables do not carry; inventing
that truth would corrupt 30% of every score.

Missing prediction for a settled episode → NO entry, not a zero: under
D13 each prediction contributes exactly one unit of evidence weight, so
absence self-discounts the miner's evidence mass (and the cold-start
floors) without fabricating a judgement they never made. Abstention
economics are handled where they belong: coverage requirements at
admission ([M1] ≥90%) and the participation gate at weights.

Date basis (audit 2026-07-29): an entry's day is its SETTLE-CLOCK date —
action_window_end + 1 + horizon + OUTCOME_SETTLING_WINDOW_DAYS — never
the operational write date (measured_at). A pipeline outage that delays
measurement therefore shifts nothing: the late-measured row still enters
on (well, dated to) its true settle date at the next run.

Idempotency (audit 2026-07-29): per-(episode, horizon) entered-markers in
<ledger_root>/standing/_entered_results.jsonl replace the old per-day
marker. A re-run enters exactly the not-yet-entered settled results, so
the same-day race the old marker had — measurement landing after the
settle run had already marked the DAY done, silently skipping those
outcomes forever — cannot occur: they simply enter on the next run.

Formula restoration (2026-07-30), behind SN21_SETTLE_SCORING_V2
-----------------------------------------------------------------
The gate pair above is the SIMPLIFIED formula. The published spec
(docs/SN21_REWARD_MECHANISM.md:133) is four components:

    0.50×quantile + 0.20×calibration + 0.15×directional + 0.15×goal

with directional and goal both scoring "the account's primary goal
metric" (spec:137-138), not the three-metric average. The simplification
dropped calibration and goal wholesale on the grounds that the outcome
tables carry no truth for them. Re-excavation found that half true:

  * calibration = probability-calibration (goal_miss / instability
    frequencies) AND interval coverage. The probability half genuinely
    has no truth in our tables and stays dropped. The COVERAGE half —
    does [P10,P90] contain the actual — is computable from exactly the
    data we already have, and comes back at its own half-weight (0.10).
  * goal = P50 accuracy on the goal metric. Fully computable. The
    legacy scorer already implements it (onchain_adapter._p50_goal_score)
    and the resolver that reads each account's configured goal already
    runs in production (the operator's episode payload builder:282-307).

So v2 = 0.50 quantile + 0.10 coverage + 0.15 directional + 0.15 goal,
renormalised by 0.90 (the dropped probability half is removed from the
denominator, not silently redistributed — a miner cannot be scored on a
component we cannot measure, and must not be diluted by it either).

Nothing here is invented: each component is the legacy implementation
ported to this module's units (see the constants block). The ONE
deliberate deviation is the quantile term, which keeps this module's
per-entry normalisation (by the entry's own actual magnitudes) rather
than the legacy fixed PINBALL_SCALE=300 dpct — the legacy constant's own
code comment records that at 300 "a half-right prediction, a do-nothing,
and a wrong-direction one all score ~0.86", i.e. it does not
differentiate. The spec names the component, not the constant.

The goal metric is `efficiency_delta_pct` in prediction space; which
COLUMN feeds its truth (cpa_delta_pct vs conversion_value_delta_pct)
is the account-goal question, resolved in operator_outcomes_provider.

Default OFF. The composition and the efficiency-truth basis are both
miner-facing and ship with the governance amendment; the flag is the
single switch for both, so one announcement covers one behaviour change.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from hope import ledger_files
from hope.backtest.gate import METRICS, QUANTILES, pinball
from hope.scoring import standing_ledger
from hope.scoring.daily_score_flow import HorizonResult, day_flow, resolution_in_force

# Floor for the per-entry pinball normalisation scale — same spirit as
# gate_score's 1e-9 guard, but per entry a tiny |actual| would otherwise
# zero any honest prediction; 0.01 (1%) is the smallest move the stream
# treats as a real magnitude.
MIN_ENTRY_SCALE = 0.01

# Settle clock: settle date = window_end + 1 + horizon + settling window. The
# window mirrors what the operator platform RUNS (OUTCOME_SETTLING_WINDOW_DAYS
# = 2 — verified against every published receipt on 2026-09-14: finalized_on
# is 10 / 17 / 31 days after the basket), not the 7 this constant carried
# until then, which put the registration feed's first-settle dates two days
# early. Same variable as the standing's derived prediction day; the legacy
# SN21_SETTLING_WINDOW_DAYS is no longer read. Read once at import.
SETTLING_WINDOW_DAYS = int(os.environ.get("SN21_OUTCOME_SETTLING_WINDOW_DAYS", "2") or "2")

# ---- v2 restoration constants ------------------------------------------------
# Ported from hope/scoring/onchain_adapter.py, converted from that module's
# DECI-PERCENT integers to this module's DELTA FRACTIONS. The conversion is
# ÷1000: deci-percent = percent×10, fraction = percent÷100. The operator platform writes these
# as ratios — outcome_measurement_service:191 `(o_cpa - b_cpa) / max(b_cpa, 1)`
# — so 0.40 here is the +40% that is 400 dpct there.
#
# The account's primary goal metric, in prediction space. Miners always
# predict a metric named efficiency_delta_pct; the account's goal decides
# which measured column supplies its truth (see operator_outcomes_provider).
GOAL_METRIC = "efficiency_delta_pct"

# _p50_goal_score: 1.0 at exact, decaying linearly to 0. Legacy 400 dpct.
P50_GOAL_SCALE = 0.40
# _coverage_score: convex width penalty — a band this wide earns no coverage
# credit at all, so coverage cannot be bought with [-inf, +inf]. Legacy 1000 dpct.
INTERVAL_WIDTH_SCALE = 1.0
# _direction_score: below this magnitude a move is "flat". Legacy 5 dpct.
DIRECTION_FLAT_BAND = 0.005

# Spec weights (docs/SN21_REWARD_MECHANISM.md:133), with the probability half
# of calibration removed and the remainder renormalised — see module docstring.
W_QUANTILE = 0.50
W_COVERAGE = 0.10      # = 0.20 calibration × the computable half
W_DIRECTION = 0.15
W_GOAL = 0.15
W_TOTAL = W_QUANTILE + W_COVERAGE + W_DIRECTION + W_GOAL   # 0.90

# Legacy-corpus boundary (audit 2026-07-29): 3,136 outcome rows measured
# before the settle-clock cutover ran under the old 17-day launch clock
# and are frozen at values that were NOT final when written. They must
# never enter live standings; the reference provider excludes them and
# reports the exclusion count loudly.
SETTLE_CLOCK_CUTOVER_UTC = datetime(2026, 7, 22, 10, 10, tzinfo=timezone.utc)


@dataclass(frozen=True)
class SettledHorizon:
    """One finalised (episode, horizon) truth, in delta fractions.

    ``finalized_on`` is the SETTLE-CLOCK date (window_end+1+h+2), not the
    measurement write date.
    """
    episode_id: str
    horizon_days: int
    cost_delta_pct: float
    # None = too few conversions to measure (fewer than 3 expected in the after
    # days, from the operator's published date): not scored, like efficiency.
    conversions_delta_pct: float | None
    # None = not measurable (spend and zero conversions on a CPA basis, Sir Rob
    # 16 Oct 2026): the entry is scored on cost and conversions only.
    efficiency_delta_pct: float | None
    finalized_on: date
    # Which measured column supplied efficiency_delta_pct: "cpa" (the
    # account's goal is cost-per-acquisition, or it has no configured goal)
    # or "conversion_value" (a ROAS/value goal). Recorded, never scored on —
    # it exists so a verifier can see WHY an entry's goal metric is what it
    # is without re-running the resolver. Default preserves the pre-v2
    # behaviour, where efficiency was always CPA.
    goal_basis: str = "cpa"
    # Measurement resolution from the operator (high / medium / low), the
    # April table derived from what the episode touched. Historic rows: high.
    resolution: str = "high"
    # Conversion counts over the horizon, set only where there is no
    # conversion percentage because too few were expected (the count score,
    # Sir Rob 19 Oct 2026): expected = daily conversions before x horizon days,
    # actual = daily conversions after x horizon days.
    expected_conversions: float | None = None
    actual_conversions: float | None = None


def settle_date(action_window_end: date, horizon_days: int) -> date:
    """The settle-clock date for an (episode, horizon)."""
    return action_window_end + timedelta(days=1 + horizon_days + SETTLING_WINDOW_DAYS)


def score_entry(pred: dict, actual: dict[str, float]) -> float:
    """Gate formula for ONE (episode, horizon): 0.7×quantile + 0.3×direction.

    ``pred`` is the shadow/model shape: {metric: {p10, p50, p90}, ...}
    (extra keys like goal_miss_probability are ignored). ``actual`` maps
    the three METRICS to delta fractions. Metrics the model omitted score
    nothing on the quantile side and count as direction misses when the
    actual is nonzero (same abstention discipline).
    """
    losses: list[float] = []
    scales: list[float] = []
    dir_hits = 0
    dir_total = 0
    for m in METRICS:
        a = actual.get(m)
        if a is None:
            continue    # not measurable for this entry: neither scored nor a miss
        trio = pred.get(m)
        if trio:
            for q, key in QUANTILES:
                losses.append(pinball(a, float(trio[key]), q))
            scales.append(abs(a))
        if a != 0:
            dir_total += 1
            p50 = float(trio["p50"]) if trio else 0.0
            if p50 != 0 and (a > 0) == (p50 > 0):
                dir_hits += 1
    if not losses:
        return 0.0
    scale = max(sum(scales) / len(scales), MIN_ENTRY_SCALE)
    quantile = max(0.0, 1.0 - (sum(losses) / len(losses)) / scale)
    direction = (dir_hits / dir_total) if dir_total else 0.0
    return round(0.7 * quantile + 0.3 * direction, 6)


def entry_components(pred: dict, actual: dict[str, float]) -> tuple[float, float]:
    """(quantile, direction) components of score_entry, same arithmetic.

    Exposed for the J3 vertical-error series, which stores RAW components
    so the weekly aggregate survives a formula recomposition (the goal-
    metric term is under governance review). Kept as a separate walk of the same
    logic rather than a refactor of score_entry so the scoring hot path
    and its tests stay byte-identical.
    """
    losses: list[float] = []
    scales: list[float] = []
    dir_hits = 0
    dir_total = 0
    for m in METRICS:
        a = actual.get(m)
        if a is None:
            continue    # not measurable for this entry: neither scored nor a miss
        trio = pred.get(m)
        if trio:
            for q, key in QUANTILES:
                losses.append(pinball(a, float(trio[key]), q))
            scales.append(abs(a))
        if a != 0:
            dir_total += 1
            p50 = float(trio["p50"]) if trio else 0.0
            if p50 != 0 and (a > 0) == (p50 > 0):
                dir_hits += 1
    if not losses:
        return 0.0, 0.0
    scale = max(sum(scales) / len(scales), MIN_ENTRY_SCALE)
    quantile = max(0.0, 1.0 - (sum(losses) / len(losses)) / scale)
    direction = (dir_hits / dir_total) if dir_total else 0.0
    return round(quantile, 6), round(direction, 6)


# ---- v2 components (spec restoration; see module docstring) ------------------
# Each is the legacy onchain_adapter implementation in this module's units.
# A MISSING metric scores 0 in all three rather than being skipped: the
# quantile term averages only over metrics the miner supplied, so omission
# must cost somewhere or a partial predictor drops their hard metrics and
# gains. This matches the existing direction term, which already counts an
# omitted metric as a miss.

def _coverage_score(trio: dict | None, actual: float) -> float:
    """Does [P10,P90] contain the actual, less a convex width penalty.

    Note what the legacy formula does and does not do (measured, not
    assumed): the penalty saturates at 1.0 and carries a 0.5 coefficient,
    so ANY covering band scores at least 0.5 no matter how absurdly wide.
    Coverage alone therefore does not punish a band-inflation strategy —
    the QUANTILE term does, and decisively. A [-5.0, +5.0] band against a
    0.4 actual takes coverage 0.5 but drives pinball loss to the
    normalisation scale, collapsing the 0.50-weighted quantile term to
    0.0. Net, inflation is heavily loss-making. Ported unchanged from
    onchain_adapter._coverage_score — the shape is the system's own.
    """
    if not trio:
        return 0.0
    p10, p90 = float(trio["p10"]), float(trio["p90"])
    covered = 1.0 if p10 <= actual <= p90 else 0.0
    width_penalty = min(1.0, max(0.0, p90 - p10) / INTERVAL_WIDTH_SCALE)
    return max(0.0, covered - 0.5 * width_penalty)


def _goal_p50_score(trio: dict | None, actual: float) -> float:
    """P50 accuracy on the goal metric: 1.0 exact, decaying linearly to 0."""
    if not trio:
        return 0.0
    return max(0.0, 1.0 - abs(float(trio["p50"]) - actual) / P50_GOAL_SCALE)


def _goal_direction_score(trio: dict | None, actual: float) -> float:
    """Direction of the goal metric only (spec:137), legacy semantics.

    Both-flat earns HALF, not full: predicting flat is the trivial call and
    must not score like a committed up/down one. The legacy comment records
    why — giving it 1.0 floored the predict-zero baseline higher than it
    deserved on stable epochs. This is the v2 form of the same abstention
    discipline the gate formula enforces with its zero-p50 rule.
    """
    if not trio:
        return 0.0
    p50 = float(trio["p50"])
    sp = 0 if abs(p50) < DIRECTION_FLAT_BAND else (1 if p50 > 0 else -1)
    st = 0 if abs(actual) < DIRECTION_FLAT_BAND else (1 if actual > 0 else -1)
    if sp != st:
        return 0.0
    return 0.5 if sp == 0 else 1.0


def entry_components_v2(pred: dict, actual: dict[str, float]) -> dict:
    """The four spec components for one (episode, horizon) entry.

    Quantile is this module's per-entry-normalised term (shared with the v1
    scorer — one implementation, no drift). Coverage averages the three
    metrics; direction and goal score the GOAL metric alone, per spec:137-138.
    """
    quantile, _v1_direction = entry_components(pred, actual)
    present = [m for m in METRICS if actual.get(m) is not None]
    coverage = (sum(_coverage_score(pred.get(m), actual[m]) for m in present) / len(present)
                if present else 0.0)
    goal_trio = pred.get(GOAL_METRIC)
    goal_actual = actual.get(GOAL_METRIC)
    if goal_actual is None:
        # No goal result to judge against: direction and goal are not scored
        # (score_entry_v2 re-weights over quantile and coverage).
        return {"quantile": quantile, "coverage": round(coverage, 6),
                "direction": None, "goal": None}
    return {
        "quantile": quantile,
        "coverage": round(coverage, 6),
        "direction": round(_goal_direction_score(goal_trio, goal_actual), 6),
        "goal": round(_goal_p50_score(goal_trio, goal_actual), 6),
    }


def score_entry_v2(pred: dict, actual: dict[str, float]) -> float:
    """Spec-restored formula for ONE (episode, horizon). See module docstring.

    An empty prediction still scores exactly 0.0, as under v1.
    """
    c = entry_components_v2(pred, actual)
    if c["direction"] is None:
        blended = (W_QUANTILE * c["quantile"] + W_COVERAGE * c["coverage"]) / (W_QUANTILE + W_COVERAGE)
        return round(max(0.0, min(1.0, blended)), 6)
    blended = (
        W_QUANTILE * c["quantile"]
        + W_COVERAGE * c["coverage"]
        + W_DIRECTION * c["direction"]
        + W_GOAL * c["goal"]
    ) / W_TOTAL
    return round(max(0.0, min(1.0, blended)), 6)


# ---- goal-basis resolution (governance ruling, 2026-07-31) ------------------
# Ecommerce accounts are scored on ROAS and lead-generation accounts on CPA,
# taken from the account's configured (or implied) goal rather than from the
# campaign's bid strategy.
#
# Configured = accountgoals.metric_type. IMPLIED = the account's taxonomy root,
# which is the account-level ecommerce signal the system already carries; the
# campaign's bid strategy is deliberately NOT consulted, per the ruling.
#
# Then the GUARD, which is not optional. outcome_measurement_service.py:195
# computes conversion-value delta as
#     cv_delta = (o_cv - b_cv) / max(b_cv, 1) if b_cv else 0
# so when an account's baseline conversion value is zero the truth is a CONSTANT
# ZERO no matter what happened. Scoring such an episode on conversion value hands
# any miner who predicts zero a near-perfect goal term, the both-flat half of
# direction, trivial coverage and a third of quantile — roughly 30% of the
# composed score, free and deterministic. So a value basis requires that the
# account actually recorded conversion value in the baseline window.
#
# Measured 2026-08-01 (exact per-episode signal): of 874 measured
# ecommerce-tagged episodes 554 (63%) survive the guard and 320 (37%) fall back
# to CPA — value-based truth is ~7% of all episodes, NOT the ~10% an
# account-level proxy suggested. The gap is the point: an account can record
# conversion value somewhere over six months yet have none in a specific
# episode's baseline window. Per-episode catches those; account-level misses them.
VALUE_GOAL_MARKERS = ("ROAS", "VALUE", "REVENUE")
TAXONOMY_VALUE_ROOT = "retail"


def resolve_goal_basis(goal_metric_type: str | None,
                       taxonomy_root: str | None,
                       baseline_conv_value_micros) -> tuple[str, bool]:
    """(basis, guard_applied) for one episode. Pure.

    Cascade: configured account goal -> implied account taxonomy -> CPA.
    Then the zero-baseline guard vetoes a value basis. Returned separately
    from the basis so the veto is countable rather than silent.
    """
    metric = (goal_metric_type or "").strip()
    if metric:
        # A CONFIGURED goal wins outright — taxonomy must never override it.
        # Same precedence the operator's J3 map states: "goal type is present and
        # says not-ecommerce, so taxonomy does NOT override." Without this
        # branch a configured CPA goal on a retail account was silently
        # flipped to conversion_value.
        intended = ("conversion_value"
                    if any(m in metric.upper() for m in VALUE_GOAL_MARKERS)
                    else "cpa")
    elif (taxonomy_root or "").strip().lower() == TAXONOMY_VALUE_ROOT:
        intended = "conversion_value"
    else:
        intended = "cpa"

    if intended == "conversion_value" and not float(baseline_conv_value_micros or 0) > 0:
        return "cpa", True
    return intended, False


def basis_for_row(frozen_basis: str | None,
                  frozen_guarded,
                  goal_metric_type: str | None,
                  taxonomy_root: str | None,
                  baseline_conv_value_micros) -> tuple[str, bool, bool]:
    """(basis, guard_applied, was_frozen) for one measured row.

    THE FROZEN VALUE WINS. The operator platform resolves the basis at REVEAL and persists it on
    ``bittensor_episode_candidates.goal_basis`` (see
    app/services/bittensor/goal_basis_service.py). When it is present, this
    reader uses it verbatim and does not consult accountgoals, the taxonomy or
    the baseline at all — that is the whole point: the tables those come from
    keep moving after reveal, and re-deriving here would re-open the gap the
    freeze closes.

    ``resolve_goal_basis`` is the PRE-FREEZE FALLBACK, not dead code: the
    4,377 candidates reserved before the freeze shipped carry NULL and must
    still score. Their basis is recomputed, and the counts are reported
    separately so the residual is visible rather than assumed away.
    """
    if frozen_basis:
        return str(frozen_basis), bool(frozen_guarded), True
    basis, guarded = resolve_goal_basis(
        goal_metric_type, taxonomy_root, baseline_conv_value_micros)
    return basis, guarded, False


def settle_scoring_v2_enabled(environ=os.environ) -> bool:
    """Single source of truth for which settle formula is active.

    Default OFF: the composition and the efficiency-truth basis are
    miner-facing and ship with the governance amendment.
    """
    return environ.get("SN21_SETTLE_SCORING_V2", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def score_entry_active(pred: dict, actual: dict[str, float],
                       environ=os.environ) -> float:
    """The active per-entry scorer. Every scoring path goes through here so
    the ledger can never mix formulas within a run."""
    if settle_scoring_v2_enabled(environ):
        return score_entry_v2(pred, actual)
    return score_entry(pred, actual)


# Small-campaign count scores pooled per miner per settle day (option c), from
# the last score_settled call: {settle_day: count_score.Pooled}. Published beside
# the standing for the first four weeks, never counted in it.
_LAST_COUNT_POOLED: dict = {}


def last_count_pooled() -> dict:
    return {d: p.report() for d, p in sorted(_LAST_COUNT_POOLED.items())}


def score_settled(
    prediction_index: dict[str, dict[str, dict]],
    outcomes: Iterable[SettledHorizon],
    environ=None,
) -> list[HorizonResult]:
    """Every (settled outcome × miner prediction), dated to each outcome's
    OWN settle date.

    ``prediction_index``: episode_id -> miner -> horizons dict (the model
    output shape: {"7": {...}, "14": {...}, "28": {...}}). Episodes with
    no prediction from a miner yield no entry for that miner (see module
    docstring). Nothing is rescored (v0.5 §4) — the caller's entered-
    markers guarantee each (episode, horizon) flows exactly once.
    """
    from hope.scoring import count_score
    results: list[HorizonResult] = []
    _LAST_COUNT_POOLED.clear()
    for o in outcomes:
        actual = {
            "cost_delta_pct": o.cost_delta_pct,
            "conversions_delta_pct": o.conversions_delta_pct,
            "efficiency_delta_pct": o.efficiency_delta_pct,
        }
        for miner, horizons in (prediction_index.get(o.episode_id) or {}).items():
            pred = horizons.get(str(o.horizon_days))
            if not pred:
                continue
            _env = environ if environ is not None else os.environ
            score = score_entry_active(pred, actual, environ=_env)
            if o.conversions_delta_pct is None and o.expected_conversions:
                if count_score.in_force(o.finalized_on, _env):
                    # Small campaign: the conversion part is scored as a count.
                    score = count_score.blend(score, count_score.count_component(
                        pred, o.expected_conversions, o.actual_conversions or 0.0))
                if count_score.shown(o.finalized_on, _env):
                    _LAST_COUNT_POOLED.setdefault(
                        o.finalized_on.isoformat(), count_score.Pooled()).add(
                        miner, pred, o.expected_conversions, o.actual_conversions or 0.0)
            results.append(HorizonResult(
                episode_id=o.episode_id,
                horizon_days=o.horizon_days,
                miner=miner,
                score=score,
                finalized_on=o.finalized_on,
                # Measurement resolution (operator-derived, April table),
                # applied from the published effective date; "high" before.
                resolution=resolution_in_force(o.finalized_on,
                                               getattr(o, "resolution", "high"), _env),
            ))
    return results


def score_settled_with_components(
    prediction_index: dict,
    outcomes: Iterable[SettledHorizon],
    environ=None,
) -> tuple[list[HorizonResult], dict]:
    """score_settled plus a components map for the J3 vertical series:
    {(episode_id, horizon_days, miner): (quantile, direction, coverage, goal)}
    — raw parts of each entry's score, stored so the series survives a
    formula recomposition (a pending governance decision).

    Positions 0 and 1 keep their original meaning for existing consumers.
    Position 1 is the ACTIVE formula's direction term: the three-metric
    average under v1, the goal metric alone under v2 (spec:137). Coverage
    and goal are computed either way — under v1 they are unused by the
    score but still recorded, which is the whole point of the series.
    """
    outcomes = list(outcomes)  # consumed twice; a generator would starve pass 2
    results = score_settled(prediction_index, outcomes, environ=environ)
    comps: dict = {}
    for o in outcomes:
        actual = {
            "cost_delta_pct": o.cost_delta_pct,
            "conversions_delta_pct": o.conversions_delta_pct,
            "efficiency_delta_pct": o.efficiency_delta_pct,
        }
        for miner, horizons in (prediction_index.get(o.episode_id) or {}).items():
            pred = horizons.get(str(o.horizon_days))
            if not pred:
                continue
            v1_quantile, v1_direction = entry_components(pred, actual)
            c2 = entry_components_v2(pred, actual)
            direction = (c2["direction"]
                         if settle_scoring_v2_enabled(
                             environ if environ is not None else os.environ)
                         else v1_direction)
            comps[(o.episode_id, o.horizon_days, miner)] = (
                v1_quantile, direction, c2["coverage"], c2["goal"],
            )
    return results, comps


# ---- shadow-ledger prediction lookup ----------------------------------------

# How far back a settle run has to read shadow days. A row finalized on F
# was predicted for an episode whose window closed on F - 1 - h - settle
# (h <= 28), and the shadow day is the run day after the window closed, so
# its predictions live in a day directory dated F - 36 or later. Five days'
# margin on top; anything older can never be the prediction for a row that
# is settling now.
INDEX_LOOKBACK_DAYS = 1 + 28 + SETTLING_WINDOW_DAYS + 5


def index_window_start(outcomes: Iterable[SettledHorizon]) -> date | None:
    """Earliest shadow day that can hold a prediction for these outcomes,
    or None when there are no outcomes (nothing to read at all)."""
    days = [o.finalized_on for o in outcomes
            if getattr(o, "finalized_on", None) is not None]
    if not days:
        return None
    return min(days) - timedelta(days=INDEX_LOOKBACK_DAYS)


def _shadow_day_before(day_dir: str, not_before: date) -> bool:
    """True when a shadow day directory is dated before `not_before`.
    A directory whose name is not a date is kept (never silently skipped)."""
    try:
        return date.fromisoformat(day_dir[:10]) < not_before
    except ValueError:
        return False


def load_prediction_index(
    shadow_root: str,
    episode_ids: set[str] | None = None,
    not_before: date | None = None,
    models: dict | None = None,
) -> dict[str, dict[str, dict]]:
    """episode_id -> miner -> horizons, across the shadow days that matter.

    An episode predicted on day X settles on days X+15/X+22/X+36, so the
    lookup must span day directories. Later records win per (episode,
    miner) — a re-run day supersedes (record_day appends; last line is
    the operative run, matching finalize_day's `lines[-1]` discipline).

    Bounded to the work in hand: `episode_ids` keeps only the episodes the
    caller is about to score, and `not_before` skips day directories that
    predate the earliest possible shadow day for them (see
    INDEX_LOOKBACK_DAYS). Without both, the index held every prediction ever
    made — a set that grows by every day's models × episodes and never
    shrinks — and the settle step's memory was the size of the subnet's
    history rather than of the day. Both default to None (read everything)
    so a caller with no bound gets the old behaviour explicitly.
    """
    index: dict[str, dict[str, dict]] = {}
    base = os.path.join(shadow_root, "shadow")
    if not os.path.isdir(base):
        return index
    for day_dir in sorted(os.listdir(base)):
        d = os.path.join(base, day_dir)
        if not os.path.isdir(d):
            continue
        if not_before is not None and _shadow_day_before(day_dir, not_before):
            continue
        for fn in sorted(ledger_files.listdir(d)):
            if not fn.endswith(".jsonl"):
                continue
            with ledger_files.open_text(os.path.join(d, fn)) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    rec = json.loads(line)
                    miner = rec.get("hotkey")
                    digest = rec.get("image_digest")
                    for ep_id, horizons in (rec.get("predictions") or {}).items():
                        if episode_ids is not None and ep_id not in episode_ids:
                            continue
                        index.setdefault(ep_id, {})[miner] = horizons
                        # The image that produced the prediction, for the
                        # receipt (`models` is filled in the same walk; the
                        # index itself stays the verbatim prediction).
                        if models is not None and digest:
                            models[(ep_id, miner)] = str(digest)
    return index


def index_for_outcomes(shadow_root: str,
                       outcomes: list[SettledHorizon],
                       models: dict | None = None) -> dict[str, dict[str, dict]]:
    """The prediction index for exactly these outcomes — empty when there
    are none, so a day with nothing to settle reads no shadow file at all."""
    if not outcomes:
        return {}
    return load_prediction_index(
        shadow_root,
        episode_ids={str(o.episode_id) for o in outcomes},
        not_before=index_window_start(outcomes),
        models=models,
    )


# ---- entered-result markers (idempotency) ------------------------------------

def _entered_path(ledger_root: str) -> str:
    return os.path.join(standing_ledger.standing_dir(ledger_root),
                        "_entered_results.jsonl")


def entered_results(ledger_root: str) -> set[tuple[str, int]]:
    """The (episode_id, horizon) pairs whose results already entered."""
    path = _entered_path(ledger_root)
    if not os.path.exists(path):
        return set()
    out: set[tuple[str, int]] = set()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            out.add((str(rec["episode_id"]), int(rec["horizon_days"])))
    return out


def entered_on_run(ledger_root: str, run_day: date) -> set[tuple[str, int]]:
    """The (episode_id, horizon) pairs a given run day entered.

    The marker file stamps the run that consumed each row, which is what
    makes a half-finished day recoverable: the rows a crashed run took are
    identifiable after the fact, so its unwritten receipt can be rebuilt
    from exactly them.
    """
    path = _entered_path(ledger_root)
    if not os.path.exists(path):
        return set()
    want = str(run_day)
    out: set[tuple[str, int]] = set()
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if str(rec.get("entered_on_run")) == want:
                out.add((str(rec["episode_id"]), int(rec["horizon_days"])))
    return out


def _mark_entered(ledger_root: str, pairs: Iterable[tuple[str, int]],
                  run_day: date) -> None:
    os.makedirs(standing_ledger.standing_dir(ledger_root), exist_ok=True)
    with open(_entered_path(ledger_root), "a") as f:
        f.writelines(json.dumps({"episode_id": ep, "horizon_days": h,
                                "entered_on_run": str(run_day)}) + "\n" for ep, h in pairs)


# ---- the daily entrypoint ----------------------------------------------------

def run_settle_day(
    shadow_root: str,
    ledger_root: str,
    day: date,
    outcomes_provider: Callable[[date], list[SettledHorizon]],
    return_results: bool = False,
    environ=None,
    type_weight_fn=None,
) -> dict:
    """Enter every settled-but-not-yet-entered result as of `day`.

    ``outcomes_provider(day)`` returns ALL measured rows whose settle date
    is <= day (see operator_outcomes_provider); the entered-markers reduce that
    to exactly the new ones, so re-runs are cheap no-ops and late-measured
    rows enter on the next run, dated to their true settle date. Entries
    are flowed through day_flow PER settle date, preserving D13's
    entry-day semantics even for backfill.
    """
    already = entered_results(ledger_root)
    outcomes = [
        o for o in outcomes_provider(day)
        if (str(o.episode_id), int(o.horizon_days)) not in already
    ]
    # Only the predictions these rows can match, from the shadow days that
    # can hold them. Nothing to enter means nothing to read.
    models: dict = {}
    index = index_for_outcomes(shadow_root, outcomes, models=models)
    # environ THREADED, not defaulted. score_entry_active's os.environ
    # default meant an injected flag set scored with whatever the process env
    # said — the rehearsal ran v1 while every flag said v2, and only the
    # receipt reproduction (2026-08-05) exposed it. On the real host process
    # env and injected env agree, which is exactly why nothing else caught it.
    results, components = score_settled_with_components(index, outcomes,
                                                        environ=environ)

    written = 0
    by_settle_date: dict[date, list[HorizonResult]] = {}
    for r in results:
        by_settle_date.setdefault(r.finalized_on, []).append(r)
    for settle_day_, day_results in sorted(by_settle_date.items()):
        entries = day_flow(day_results, settle_day_,
                           type_weight_fn=type_weight_fn)
        written += standing_ledger.append_entries(ledger_root, entries)

    # Mark every processed (episode,horizon) — including ones with zero
    # matching predictions: their outcome is final and no later prediction
    # can legitimately appear (models predict before windows close).
    _mark_entered(ledger_root, {(str(o.episode_id), int(o.horizon_days))
                                for o in outcomes}, day)

    out = {
        "status": "settled",
        "day": str(day),
        "new_outcomes": len(outcomes),
        "already_entered": len(already),
        "results_scored": len(results),
        "entries_written": written,
        "miners": len({r.miner for r in results}),
        "settle_dates": sorted(str(d) for d in by_settle_date),
    }
    if return_results:
        # in-process consumers only (daily_loop feeds these to the D11
        # aggregation, the J3 vertical series and the daily RECEIPT) — not
        # part of the JSON-able summary contract
        out["horizon_results"] = results
        out["components"] = components
        # the receipt needs the raw materials, not our summary of them:
        # the settled actuals and each miner's prediction VERBATIM
        out["settled_outcomes"] = outcomes
        out["prediction_index"] = index
        out["prediction_models"] = models
        out["censored_counts"] = last_censored_counts()
    return out


def score_day_for_receipt(shadow_root: str, ledger_root: str, day: date,
                          outcomes_provider, environ=None) -> dict:
    """The day's scored results, ignoring entered-markers and writing nothing.

    WHY THIS IS NOT run_settle_day
        The markers answer "has this result already been counted into the
        standings", which is the right question for ENTRY and the wrong one
        for the receipt. A run that writes entries, marks them, and then dies
        before publication leaves the day in a state no later run can
        publish: the next run finds nothing new, scores nothing, and the
        receipt is skipped for want of results — so the standings hold a day
        that nobody outside can recompute, and every control that reads the
        receipts is blind for that day.

        Re-deriving here cannot double-count anything. Scoring is pure: it
        reads the prediction index and the outcomes and returns results.
        Only `append_entries` changes standings, and this does not call it.

    Returns the same raw materials run_settle_day hands the receipt, so the
    publication step cannot tell which of the two produced them.

    Scope is taken from the markers themselves — the rows stamped with this
    run day — not from every row the provider offers. That reproduces the
    receipt the dead run would have written, rather than a different and
    much larger document that happens to be publishable.
    """
    entered_today = entered_on_run(ledger_root, day)
    outcomes = [o for o in outcomes_provider(day)
                if (str(o.episode_id), int(o.horizon_days)) in entered_today]
    models: dict = {}
    index = index_for_outcomes(shadow_root, outcomes, models=models)
    results, components = score_settled_with_components(index, outcomes,
                                                        environ=environ)
    return {
        "horizon_results": results,
        "components": components,
        "settled_outcomes": outcomes,
        "prediction_index": index,
        "prediction_models": models,
        "censored_counts": last_censored_counts(),
        "results_scored": len(results),
        "miners": len({r.miner for r in results}),
    }


# ---- production outcomes reader (reference implementation) -------------------

def _has_frozen_basis_column(session) -> bool:
    """Whether the operator database has migration 20260801_btc_goal_basis applied.

    The validator host and the operator platform deploy independently, so this reader can run
    against a database that predates the freeze columns. A probe beats a
    validator that crashes on `column c.goal_basis does not exist`; without the
    columns everything simply recomputes, which is the documented pre-freeze
    behaviour, and the provenance line says so out loud.

    Three things this gets right that the first cut did not:

    * SAVEPOINT. A failed statement poisons the whole transaction on
      PostgreSQL, so a bare try/except here would leave the session unusable
      and the very next query — the real one — would fail with
      "current transaction is aborted". begin_nested() rolls back just the
      probe. This is the same defect the operator side was repaired for; it lived
      on in this twin.
    * BOTH columns. The query this gates selects goal_basis AND
      goal_basis_guarded. Probing only the first means a half-applied
      migration reads as applied and the reader crashes on the second — the
      exact failure the probe exists to prevent.
    * table_schema pinned. Without it, a same-named table in another schema
      on the search_path answers for ours.
    """
    from sqlalchemy import text as T
    try:
        with session.begin_nested():
            n = session.execute(T("""
                SELECT count(*) FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'bittensor_episode_candidates'
                  AND column_name IN ('goal_basis', 'goal_basis_guarded')
            """)).scalar() or 0
        if 0 < n < 2:
            print(f"[settle-day] PARTIAL freeze migration: {n}/2 goal_basis "
                  f"columns present — recomputing every basis", flush=True)
        return n == 2
    except Exception as err:
        print(f"[settle-day] frozen-basis column probe failed ({err}) — "
              f"recomputing every basis", flush=True)
        return False


# Censor counts from the most recent provider read. Module-level because the
# provider is a plain Callable[[date], list] by contract — widening that
# signature would break every injected test provider for one diagnostic.
_LAST_CENSORED_COUNTS: dict = {}


def last_censored_counts() -> dict:
    """{reason: n} from the last operator_outcomes_provider call, or {}."""
    return dict(_LAST_CENSORED_COUNTS)


def _has_censoring_column(session) -> bool:
    """Whether operator-platform migration 20260804_censoring is applied. Same probe
    discipline as _has_frozen_basis_column (SAVEPOINT, current_schema) and the
    same reason: the validator host and the operator platform deploy independently, and a reader
    that crashes on `column o.censored_reason does not exist` takes the whole
    settle run with it. Without the column, no rows are censored yet and the
    filter is a no-op by definition — say so and read everything."""
    from sqlalchemy import text as T
    try:
        with session.begin_nested():
            n = session.execute(T("""
                SELECT count(*) FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'bittensor_episode_outcomes'
                  AND column_name = 'censored_reason'
            """)).scalar() or 0
        return n == 1
    except Exception as err:
        print(f"[settle-day] censoring column probe failed ({err}) — "
              f"reading all outcome rows", flush=True)
        return False


# How far back the HTTP provider asks for settled rows. A settle run can only
# ENTER rows it has not entered before, and an episode's last horizon settles
# 36 days after its window closes, so rows finalized long ago are either
# already entered or unreachable. Wider than INDEX_LOOKBACK_DAYS on purpose:
# a row measured late still enters on its true settle date as long as it is
# inside this window, and the entered-markers make a window that is too
# wide cost bandwidth, never correctness. Without a window the download was
# every settled row ever (140,443 rows, 35 MB) of which ~85% were discarded.
OUTCOMES_LOOKBACK_DAYS = 60


def full_fetch_day(day: date) -> bool:
    """Sunday: the one day a week the outcomes request has no lower bound."""
    return day.weekday() == 6


# The Sunday fetch in pieces (21 Dec 2026). On 20 Dec the one unbounded request
# had grown to 350,586 rows: the operator built it, but it reached the executor
# as HTTP 520 and no miner was scored that day. The same range is now asked for
# in pieces of at most FULL_FETCH_PIECE_DAYS settle days, each smaller than a
# weekday's bounded request (the busiest month so far, December 2026, settles
# about 110,000 rows). The first piece has no lower bound and ends on the floor,
# so a row settled before it (none on 21 Dec; the first settled on 7 Apr 2026)
# still arrives.
FULL_FETCH_FLOOR = date(2026, 1, 1)
FULL_FETCH_PIECE_DAYS = 30


def outcome_windows(day: date, lookback_days: int | None) -> list[tuple[date | None, date]]:
    """The (finalized_after, settled_on_or_before) of each request for `day`.

    The endpoint's finalized_after is exclusive and settled_on_or_before
    inclusive, so consecutive pieces that share an end and a start cover every
    settle day once and together are exactly the unbounded answer."""
    if lookback_days is None:
        return [(None, day)]
    if not full_fetch_day(day):
        return [(day - timedelta(days=int(lookback_days)), day)]
    if day <= FULL_FETCH_FLOOR:
        return [(None, day)]
    windows: list[tuple[date | None, date]] = [(None, FULL_FETCH_FLOOR)]
    start = FULL_FETCH_FLOOR
    while start < day:
        end = min(start + timedelta(days=FULL_FETCH_PIECE_DAYS), day)
        windows.append((start, end))
        start = end
    return windows


def http_outcomes_provider(base_url: str, api_key: str, timeout_s: int = 60,
                           lookback_days: int | None = OUTCOMES_LOOKBACK_DAYS):
    """Settled outcomes over HTTP, so the host running the loop needs no
    database credentials at all.

    `lookback_days` bounds the request to rows finalized after
    `day - lookback_days` (None asks for everything, the pre-window shape).

    WHY THIS EXISTS. The daily loop has to know what actually happened to each
    advertising account before it can score anything, and that lives in the
    operator's database. The obvious host for the loop is the validator, which
    is public-facing — and putting database credentials on a public box to read
    a handful of columns is a poor trade.

    The loop already takes its outcomes provider as an argument, so the fix is
    a different provider rather than a different architecture: the validator
    asks the operator's keyed internal API for the day's settled rows and holds
    an API key instead of a database login. An API key reaches exactly one
    read-only endpoint; a database login reaches a database.

    Returns the same SettledHorizon list as the direct-database provider, so
    the two are interchangeable and the scoring path cannot tell them apart.
    """
    import json as _json
    import urllib.error
    import urllib.request

    def fetch(day: date, after: date | None, cutoff: date) -> dict:
        url = (f"{base_url.rstrip('/')}/internal/bittensor/v1/daily/outcomes"
               f"?settled_on_or_before={cutoff.isoformat()}")
        if after is not None:
            url += f"&finalized_after={after.isoformat()}"
        req = urllib.request.Request(url, headers={"X-API-Key": api_key})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return _json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            raise RuntimeError(
                f"settled-outcomes endpoint returned {exc.code} — the loop "
                f"cannot score {day} without it, and scoring a partial day "
                f"would write receipts that never settle correctly") from exc

    def provider(day: date) -> list[SettledHorizon]:
        # Once a week the request reaches back to the start: a row that was
        # never entered for longer than the window (an outage, a repair) must
        # still enter, late, rather than never. The entered markers make the
        # extra rows a no-op, and the prediction index is sized to the rows
        # that are new, so the weekly full fetch costs a download, not memory.
        # It comes in pieces (outcome_windows); one failed piece fails the day.
        windows = outcome_windows(day, lookback_days)
        outcomes: list = []
        payload: dict = {}
        for after, cutoff in windows:
            payload = fetch(day, after, cutoff)
            outcomes.extend(payload.get("outcomes", []))

        rows = []
        for r in outcomes:
            rows.append(SettledHorizon(
                episode_id=str(r["episode_id"]),
                horizon_days=int(r["horizon_days"]),
                cost_delta_pct=float(r["cost_delta_pct"]),
                conversions_delta_pct=(None if r.get("conversions_delta_pct") is None
                                       else float(r["conversions_delta_pct"])),
                efficiency_delta_pct=(None if r.get("efficiency_delta_pct") is None
                                      else float(r["efficiency_delta_pct"])),
                finalized_on=date.fromisoformat(str(r["finalized_on"])[:10]),
                goal_basis=(r.get("goal_basis") or "cpa"),
                resolution=str(r.get("measurement_resolution") or "high").lower(),
                # Sent only when the conversions % is missing on a campaign with
                # conversions before the change; the count score reads them.
                expected_conversions=(None if r.get("expected_conversions") is None
                                      else float(r["expected_conversions"])),
                actual_conversions=(None if r.get("actual_conversions") is None
                                    else float(r["actual_conversions"])),
            ))
        # The horizons the endpoint left out as censored, by reason, for the
        # ones settling on this day: the receipt states them (SN21_VERIFYING).
        # `payload` is the last piece's, the only one asked for the day itself.
        # Until 4 Nov 2026 only the database reader filled this, so every
        # receipt written over HTTP said {}. An operator that does not send
        # the field yet reads as nothing censored, as before.
        _LAST_CENSORED_COUNTS.clear()
        _LAST_CENSORED_COUNTS.update(
            {str(k): int(v) for k, v in (payload.get("censored_on_day") or {}).items()})
        return rows

    return provider


def operator_outcomes_provider(day: date) -> list[SettledHorizon]:
    """All measured rows settle-dated on or before `day`, post-cutover.

    Reference implementation for the validator/ops host — requires the
    the operator platform package importable (same pattern as scripts/run_shadow_day_bd.py);
    the module itself stays importable without it. Values arrive as delta
    fractions, possibly saturated at ±9999.999999 (the outcome writer's
    numeric(10,6) clamp) — passed through unchanged; the per-entry scale
    normalisation keeps saturated actuals from distorting neighbours.

    finalized_on is COMPUTED from the settle clock (action_window_end +
    1 + horizon + 7), never taken from measured_at. Rows measured before
    SETTLE_CLOCK_CUTOVER_UTC (the old 17-day launch clock — values not
    final when written) are excluded, loudly.

    EFFICIENCY TRUTH. Under v1 this is always cpa_delta_pct. Under v2 it is
    the account's own goal metric per resolve_goal_basis — cpa_delta_pct or
    conversion_value_delta_pct — which is the operator's 2026-07-31 ruling. The flag
    gates the truth basis and the formula together on purpose: both are
    miner-facing and ship with one amendment, so there is one announcement
    rather than two silent changes.

    WHAT THE FLAG DOES NOT GUARANTEE. It does not make "scored on a basis that
    was never published" impossible, and the previous version of this paragraph
    said it did. Two gaps: (1) the pre-freeze population below is scored on a
    RECOMPUTED basis while the payload publishes nothing for a NULL frozen
    column, so those episodes are scored on a basis no miner ever saw; (2) this
    flag is read in the validator process, while the one that turns the payload
    disclosure on (goal_basis_service.publish_goal_basis_enabled) is read in
    the operator platform's web process on another host — setting it here does not set it
    there. The pairing is a deployment convention, not an interlock.

    FREEZE AT REVEAL — shipped, with a residual. The operator platform now resolves the basis at
    REVEAL (the reservation UPDATE in daily_basket_service / release_service)
    and persists it on bittensor_episode_candidates.goal_basis /
    .goal_basis_guarded; app/services/bittensor/goal_basis_service.py is the
    authority and mirrors resolve_goal_basis byte-for-byte. This reader prefers
    the frozen value and never recomputes when it is present, so accountgoals
    edits, account_hierarchy_assignment retags and late-settling baselines can
    no longer move an episode's basis after a miner has seen it.

    THE RESIDUAL, stated rather than buried: episodes revealed BEFORE the
    freeze shipped have goal_basis NULL — 4,377 already-reserved candidates,
    2,041 of them in BD- baskets. They are deliberately not backfilled, since
    writing today's resolution onto them would assert a freeze that never
    happened. They fall back to resolve_goal_basis here, exactly as before, and
    the summary below reports frozen vs recomputed with denominators so the
    residual shrinks visibly as the pre-freeze population settles out.

    The frozen columns are read defensively (see _has_frozen_basis_column): a
    validator host whose operator database has not yet had migration
    20260801_btc_goal_basis applied recomputes everything and says so, instead
    of crashing on an undefined column.
    """
    import sys
    _platform_path = os.environ.get("SN21_PLATFORM_PATH")
    if _platform_path:
        sys.path.insert(0, _platform_path)
    try:
        from app.models import get_session
    except ImportError as exc:                      # pragma: no cover - config
        raise RuntimeError(
            "the operator data platform package is not importable — set "
            "SN21_PLATFORM_PATH to its location. This provider reads the "
            "operator's own database and is not usable without it."
        ) from exc
    from sqlalchemy import text as T

    goal_aware = settle_scoring_v2_enabled()

    with get_session() as s:
        frozen_cols = ("c.goal_basis AS frozen_basis, "
                       "c.goal_basis_guarded AS frozen_guarded"
                       if _has_frozen_basis_column(s)
                       else "NULL::text AS frozen_basis, "
                            "NULL::boolean AS frozen_guarded")
        # Attrition censoring (governance ruling 2026-08-04): censored horizons are DROPPED
        # from scoring — never a zero. Counted first and printed, because a
        # silently shrinking scoreable set is exactly the failure shape this
        # codebase keeps paying for.
        has_censoring = _has_censoring_column(s)
        censor_filter = ("AND o.censored_reason IS NULL" if has_censoring else "")
        if has_censoring:
            # The censored horizons that settle on this day, as the HTTP
            # reader gets them (it counted every censored row ever, so a
            # receipt's figure grew each day instead of describing the day).
            censored_counts = s.execute(T("""
                SELECT o.censored_reason, count(*)
                FROM bittensor_episode_outcomes o
                JOIN bittensor_episode_candidates c ON c.id = o.episode_candidate_id
                WHERE o.censored_reason IS NOT NULL
                  AND o.measured_at >= :cutover
                  AND (c.action_window_end::date
                       + make_interval(days => 1 + o.horizon_days + :settle)) = :day
                GROUP BY 1
            """), {"day": day, "cutover": SETTLE_CLOCK_CUTOVER_UTC,
                   "settle": SETTLING_WINDOW_DAYS}).fetchall()
            if censored_counts:
                print("[settle-day] censored horizons excluded from scoring: "
                      + ", ".join(f"{r[0]}={r[1]}" for r in censored_counts),
                      flush=True)
            # Stashed on the module so run_settle_day can put it in the
            # RECEIPT. A count that only reaches our logs does not reach the
            # miner reading the document.
            _LAST_CENSORED_COUNTS.clear()
            _LAST_CENSORED_COUNTS.update({str(r[0]): int(r[1])
                                          for r in censored_counts})
        else:
            print("[settle-day] censoring migration not applied on this DB — "
                  "no censor filter (no rows can be censored yet)", flush=True)
            _LAST_CENSORED_COUNTS.clear()
        rows = s.execute(T(f"""
            WITH ep AS (
                SELECT o.episode_candidate_id      AS episode_id,
                       o.horizon_days              AS horizon_days,
                       o.cost_delta_pct            AS cost_delta,
                       o.conversions_delta_pct     AS conv_delta,
                       o.cpa_delta_pct             AS cpa_delta,
                       o.conversion_value_delta_pct AS cv_delta,
                       COALESCE(o.baseline_avg_conv_value_micros, 0) AS b_cv,
                       o.baseline_avg_conversions  AS b_conv,
                       o.outcome_avg_conversions   AS o_conv,
                       c.action_window_end         AS window_end,
                       {frozen_cols},
                       r.google_ads_account_id     AS gads_id,
                       r.customer_id               AS customer_id
                FROM bittensor_episode_outcomes o
                JOIN bittensor_episode_candidates c ON c.id = o.episode_candidate_id
                LEFT JOIN bittensor_account_registry r ON r.id = c.bittensor_account_id
                WHERE o.measured_at >= :cutover
                  {censor_filter}
                  AND (c.action_window_end::date
                       + make_interval(days => 1 + o.horizon_days + :settle)) <= :day
            )
            SELECT ep.*,
                -- CONFIGURED goal: the account's own configured metric.
                -- priority is text ('high' / 'medium' / 'low'), so a plain
                -- DESC sort put 'medium' first. Ranked like the operator's
                -- goal lookup: high, medium, low, then the newest goal.
                (SELECT g.metric_type FROM accountgoals g
                  WHERE g.googleadsaccountid = ep.gads_id
                    AND g.is_active = true AND g.goal_kind = 'main'
                  ORDER BY CASE g.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1
                                           WHEN 'low' THEN 2 ELSE 3 END,
                           g.createdat DESC
                  LIMIT 1) AS goal_metric_type,
                -- IMPLIED goal: account taxonomy root. lineage->>0 is the same
                -- accessor the operator's verified J3 map uses, so this code and the
                -- measured ~7% coverage describe the same population. Ordering
                -- is explicit: an unordered LIMIT 1 under multiple assignments
                -- was an audit finding on the operator side.
                (SELECT aha.lineage->>0 FROM account_hierarchy_assignment aha
                  WHERE aha.customer_id = ep.customer_id
                  ORDER BY aha.updated_at DESC NULLS LAST, aha.id DESC
                  LIMIT 1) AS taxonomy_root
            FROM ep
        """), {"day": day, "cutover": SETTLE_CLOCK_CUTOVER_UTC,
               "settle": SETTLING_WINDOW_DAYS}).fetchall()
        legacy = s.execute(T("""
            SELECT count(*) FROM bittensor_episode_outcomes
            WHERE measured_at < :cutover
        """), {"cutover": SETTLE_CLOCK_CUTOVER_UTC}).scalar() or 0

    if legacy:
        print(f"[settle-day] excluded {legacy} pre-cutover legacy outcome rows "
              f"(old launch clock; values not final when written)", flush=True)

    out = []
    basis_counts = {"cpa": 0, "conversion_value": 0}
    guarded = 0
    frozen_n = 0
    recomputed_n = 0
    for r in rows:
        m = r._mapping
        we = m["window_end"]
        we = we.date() if hasattr(we, "date") else we

        if goal_aware:
            basis, guard_hit, was_frozen = basis_for_row(
                m["frozen_basis"], m["frozen_guarded"],
                m["goal_metric_type"], m["taxonomy_root"], m["b_cv"])
            guarded += 1 if guard_hit else 0
            frozen_n += 1 if was_frozen else 0
            recomputed_n += 0 if was_frozen else 1
        else:
            basis, guard_hit = "cpa", False

        efficiency = (m["cv_delta"] if basis == "conversion_value"
                      else m["cpa_delta"])
        # .get, not [basis]: the frozen column is written by another repo, and
        # an unrecognised value must show up in the summary rather than take
        # the validator down with a KeyError.
        basis_counts[basis] = basis_counts.get(basis, 0) + 1

        h = int(m["horizon_days"])
        b_conv, o_conv = m.get("b_conv"), m.get("o_conv")
        counts = (m["conv_delta"] is None and b_conv is not None and float(b_conv) > 0
                  and o_conv is not None)
        out.append(SettledHorizon(
            episode_id=str(m["episode_id"]),
            horizon_days=h,
            cost_delta_pct=float(m["cost_delta"] or 0),
            conversions_delta_pct=None if m["conv_delta"] is None else float(m["conv_delta"]),
            efficiency_delta_pct=None if efficiency is None else float(efficiency),
            finalized_on=settle_date(we, h),
            goal_basis=basis,
            expected_conversions=float(b_conv) * h if counts else None,
            actual_conversions=float(o_conv) * h if counts else None,
        ))

    # Fail loud, with denominators — a coverage number without its denominator
    # is exactly what the 2026-08-01 bus rule forbids, and these two lines are
    # the ones that end up quoted in the amendment.
    total = len(out)
    if goal_aware and total:
        value_n = basis_counts["conversion_value"]
        print(f"[settle-day] goal basis: {value_n}/{total} "
              f"({100.0 * value_n / total:.1f}%) conversion_value, "
              f"{basis_counts['cpa']}/{total} cpa; "
              f"zero-baseline guard moved {guarded} to cpa", flush=True)
        # Frozen vs recomputed, with denominators. recomputed > 0 is not an
        # error — it is the pre-freeze population (episodes revealed before
        # 20260801_btc_goal_basis) still being scored on a basis derived after
        # the fact. It should fall to 0 as those settle out; if it climbs, the
        # freeze has stopped writing on one of the reveal paths.
        print(f"[settle-day] basis provenance: {frozen_n}/{total} "
              f"({100.0 * frozen_n / total:.1f}%) frozen at reveal, "
              f"{recomputed_n}/{total} recomputed at settle "
              f"(pre-freeze episodes — no frozen basis exists for them)",
              flush=True)
    elif total:
        print(f"[settle-day] goal basis: cpa for all {total} rows "
              f"(SN21_SETTLE_SCORING_V2 off)", flush=True)
    return out
