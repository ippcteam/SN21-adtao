"""The validator's daily loop — the single entrypoint the host timer calls.

Audit 2026-07-29's dominant finding was wiring: settle-day scoring, the
D9 capture fold, the compliance view, and D11 publication were all
correct, tested libraries that NOTHING invoked. This module is the
invoker — one call, five steps, each fail-soft with its own summary so
one broken step never silences the others:

  1. settle   — run_settle_day: settled outcomes -> scores -> standing
                ledger (per-pair markers make re-runs cheap no-ops)
  1c. liveness — fold EXECUTION results (shadow ledger ok/error) into the
                chronic-failure state machine: strikes, eviction, re-entry.
                Always records; ENFORCEMENT is gated on
                SN21_CHRONIC_FAILURE_POLICY and lands in step 5. The days it
                folds come from the SHADOW LEDGER, not from `day`: the
                ledger is keyed by BASKET day (yesterday's, written by
                shadow_daily.sh) whereas `day` is the SETTLE day, so asking
                whether the subnet ran on `day` answered "no" every day
                forever. See liveness_days_to_observe. A shadow day that is
                genuinely absent is still skipped entirely — absence is our
                non-run, never a miner failure.
  2. capture  — [D9] fold the day's earned alpha through the capture
                path into persisted CaptureStates. Pre-M4 the injected
                earnings provider returns {} (nothing earns yet); the
                wiring exists so M4 needs nothing.
  3. advisory — compliance_view written to <ledger_root>/collateral/
                compliance_<day>.json (the review-pack artifact §8
                promises; never touches weights)
  4. publish  — [D11] publish_day over the results step 1 entered,
                hash-chained + attested; the anchor digest goes on-chain
                via the injected committer ONLY when SN21_ANCHOR_COMMITS
                is true (default off — chain spend is a deliberate act)
  5. weights  — when SN21_DAILY_STREAM_WEIGHTS is on, compute the day's
                allocation and WRITE it to <ledger_root>/intended_weights_
                <day>.json. Chain submission stays with the existing
                runner path (onchain_runner's daily block) — a second
                set_weights caller would race it; at M4 the runner reads
                the same ledger this loop maintains. Also writes
                day_volume.json (the [D3] gate's volume handoff — the
                env-var contract had no producer).

Idempotency: steps 1 and 4 are idempotent by their own machinery
(entered-markers; append-only feed). Steps 2/3/5 overwrite per-day
artifacts deterministically. Running the loop twice in a day is safe.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, timedelta

from hope import ledger_files
from hope.scoring import standing_ledger
from hope.scoring.collateral_floor import (
    ANCHOR_FIRST_SETTLEMENT,
    CaptureState,
    active_floor,
    compliance_view,
    fold_day,
    ladder_anchor_from,
)
from hope.scoring.settle_day_flow import run_settle_day
from hope.validator.daily_stream_weights import (
    allocation_from_ledger,
    daily_stream_enabled,
)

ANCHOR_FLAG_ENV = "SN21_ANCHOR_COMMITS"

# How far back step 1c will reach for shadow days it has never observed.
# Bounds the cold-start fold (and any catch-up after an outage) without
# needing a high-water mark file: once the strike log exists, the last
# observed day is the floor instead.
LIVENESS_LOOKBACK_DAYS = 14


def liveness_days_to_observe(
    shadow_root: str,
    prior_events,
    day: date,
    lookback_days: int = LIVENESS_LOOKBACK_DAYS,
) -> list:
    """Which SHADOW days step 1c should fold when the loop runs on `day`.

    THE BUG THIS EXISTS TO KILL: the loop used to ask
    `subnet_ran(shadow_root, str(day))` — its own calendar day. The shadow
    ledger is keyed by BASKET day and scripts/shadow_daily.sh runs
    `BD-$(date -d yesterday)`, so the loop's day is NEVER a shadow day. Step
    1c therefore reported "subnet did not run this day" every single day,
    forever, while reading as an honest statement — and the whole flag-off
    design rests on the claim that the evidence base accumulates from day
    one. `day` is also the SETTLE day, a different namespace again (an
    episode predicted on X settles X+15/22/36), so a one-day offset would
    not have fixed it either.

    Rule: fold every shadow day on disk that (a) the subnet actually ran,
    (b) is not after `day`, and (c) is at or after the floor. The floor is
    the LAST day already observed in the strike log — re-folding exactly
    that day is what lets a same-day re-run retract a recorded strike
    (chronic_failure._observations) — or, on a cold ledger,
    `day - lookback_days`. Days strictly before the floor are never
    re-folded: re-observing an ancient clean day against today's state would
    spuriously reinstate a currently evicted miner.
    """
    from hope.backtest.shadow import shadow_days
    from hope.scoring.chronic_failure import OBSERVATION_KINDS

    observed = [e.day for e in prior_events if e.kind in OBSERVATION_KINDS]
    floor = max(observed) if observed else day - timedelta(days=int(lookback_days))
    out = []
    for name in shadow_days(shadow_root):
        try:
            d = date.fromisoformat(name)
        except ValueError:
            continue
        if floor <= d <= day:
            out.append(d)
    return out


def liveness_late_days(
    shadow_root: str,
    prior_events,
    day: date,
    lookback_days: int = LIVENESS_LOOKBACK_DAYS,
) -> list:
    """Shadow days before the floor that were never observed, within the reach, ascending.

    A catch-up runs the oldest missed day first, but when it fails and the next day's run goes ahead, the
    missed day lands on disk after a later day was observed: it sits before the floor and
    liveness_days_to_observe never folds it, so its failed runs were never strikes. These days are folded
    late (chronic_failure.observe_day(late=True)): their strikes count, and they never end or make an
    eviction by themselves (30 Nov 2026). A day with any observation already recorded is not late.
    """
    from hope.backtest.shadow import shadow_days
    from hope.scoring.chronic_failure import OBSERVATION_KINDS

    observed = {e.day for e in prior_events if e.kind in OBSERVATION_KINDS}
    if not observed:
        return []
    floor, start = max(observed), day - timedelta(days=int(lookback_days))
    out = []
    for name in shadow_days(shadow_root):
        try:
            d = date.fromisoformat(name)
        except ValueError:
            continue
        if start <= d < floor and d not in observed:
            out.append(d)
    return out


# ---- capture-state persistence ([D9]) ----------------------------------------

def _collateral_dir(ledger_root: str) -> str:
    return os.path.join(ledger_root, "collateral")


def _states_path(ledger_root: str) -> str:
    return os.path.join(_collateral_dir(ledger_root), "capture_states.json")


def load_capture_states(ledger_root: str) -> dict[str, CaptureState]:
    path = _states_path(ledger_root)
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        raw = json.load(f)
    return {hk: CaptureState(**rec) for hk, rec in raw.items()}


def save_capture_states(ledger_root: str, states: dict[str, CaptureState]) -> None:
    os.makedirs(_collateral_dir(ledger_root), exist_ok=True)
    tmp = _states_path(ledger_root) + ".tmp"
    with open(tmp, "w") as f:
        json.dump({hk: asdict(st) for hk, st in states.items()}, f, indent=1)
    os.replace(tmp, _states_path(ledger_root))


# ---- the loop ----------------------------------------------------------------


def _mem(step: str) -> None:
    """One line of this process's memory after a step of the daily loop (16 Oct 2026):
    the settle stage holds ~1.8 GB and the pipeline's own [mem] lines only show the
    stage as a whole. Logging only; never raises."""
    try:
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
        with open("/proc/self/statm") as f:
            rss = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576.0
        print(f"[mem-settle] after {step}: rss={rss:.0f} MiB peak={peak:.0f} MiB", flush=True)
    except Exception:  # not Linux, or no /proc: nothing to log
        pass

def _release_standing_memory() -> None:
    """Free the standing entries a step loaded (see standing_method.release_standing_cache)."""
    try:
        from hope.scoring.standing_method import release_standing_cache
        release_standing_cache()
    except Exception:  # memory housekeeping must never fail the run
        pass


def run_daily_loop(
    shadow_root: str,
    ledger_root: str,
    day: date,
    outcomes_provider: Callable[[date], list],
    earnings_provider: Callable[[date], dict[str, float]] | None = None,
    floor_alpha: float | None = None,
    key_loader: Callable[[], object] | None = None,
    chain_committer: Callable[[bytes], object] | None = None,
    coldkey_reader: Callable[[], object] | None = None,
    chain_reader: Callable[[str], float | None] | None = None,
    # {hotkey: alpha held on chain}, read once per run. Feeds the alpha-hold
    # gate on the PUBLISHED vector (SN21_STAKING.md: fail the hold -> not
    # paid). None or a failed read: nothing is gated and the audit says so.
    alpha_reader: Callable[[], object] | None = None,
    day_volume_provider: Callable[[date], int] | None = None,
    vertical_map_provider: Callable[[list], dict] | None = None,
    transition_key_provider: Callable[[list], dict] | None = None,
    # episode_id -> basket day the prediction was made on, for the receipt's
    # `predicted_on` field (rule amendment 2026-09-14). None keeps the
    # receipt byte-identical to the pre-amendment shape.
    basket_day_provider: Callable[[list], dict] | None = None,
    # Change-type weight multiplier for NEW standing-ledger entries
    # (type_weights.py). None = weight 1.0 everywhere, identical to the
    # pre-type-weight pipeline. Only ever wired from a RATIFIED table —
    # load_table_for_scoring enforces that; this parameter trusts its caller.
    type_weight_fn: Callable[[str], float] | None = None,
    liveness_lookback_days: int = LIVENESS_LOOKBACK_DAYS,
    environ=os.environ,
) -> dict:
    """One day, five fail-soft steps. Returns a per-step summary dict."""
    summary: dict = {"day": str(day)}

    # 1. settle-day scoring -> standing ledger
    horizon_results = []
    settle_components: dict = {}
    settled_outcomes: list = []
    prediction_index: dict = {}
    prediction_models: dict = {}
    censored_counts: dict = {}
    try:
        settle = run_settle_day(shadow_root, ledger_root, day,
                                outcomes_provider, return_results=True,
                                environ=environ,
                                type_weight_fn=type_weight_fn)
        horizon_results = settle.pop("horizon_results", [])
        settle_components = settle.pop("components", {})
        settled_outcomes = settle.pop("settled_outcomes", [])
        prediction_index = settle.pop("prediction_index", {})
        prediction_models = settle.pop("prediction_models", {})
        censored_counts = settle.pop("censored_counts", {})
        summary["settle"] = settle
    except Exception as e:
        summary["settle"] = {"error": str(e)}

    _mem("settle")
    # 1b. [D4 condition 2] vertical-error series — the operator's episode->vertical
    # map tags each newly settled entry at entry time (J3, 2026-07-29).
    # vertical_map_provider: Callable[[list[str]], dict[episode_id -> vertical]]
    # (the reference implementation runs sql/j3_episode_vertical_map.sql over
    # the same operator-platform connection the outcomes provider uses). Raw score
    # components are stored so the operator's pending formula decision recomputes the
    # series instead of rebuilding it. Skipped silently when no provider.
    if vertical_map_provider is not None and horizon_results:
        try:
            from hope.scoring.daily_score_flow import horizon_entry_weight
            from hope.scoring.vertical_error_series import (
                SeriesEntry,
            )
            from hope.scoring.vertical_error_series import (
                append_entries as append_series,
            )
            vmap = vertical_map_provider(
                sorted({r.episode_id for r in horizon_results}))
            series = []
            for r in horizon_results:
                comps = settle_components.get(
                    (r.episode_id, r.horizon_days, r.miner))
                series.append(SeriesEntry(
                    episode_id=r.episode_id,
                    horizon_days=r.horizon_days,
                    miner=r.miner,
                    vertical=vmap.get(r.episode_id, "untagged"),
                    score=r.score,
                    pinball_component=comps[0] if comps else r.score,
                    direction_component=comps[1] if comps else r.score,
                    entry_weight=horizon_entry_weight(r.horizon_days,
                                                      r.resolution),
                    settled_on=str(r.finalized_on),
                ))
            summary["vertical_series"] = {
                "entries_appended": append_series(ledger_root, series),
                "untagged": sum(1 for e in series
                                if e.vertical == "untagged"),
            }
        except Exception as e:
            summary["vertical_series"] = {"error": str(e)}

    _mem("vertical series")
    # 1c. Accuracy by change type (Rob, 20 Aug) — the one aggregation behind
    # the public accuracy page (7/14/28 selector) and per-miner win/lose
    # feedback. Same provider pattern as 1b: the operator platform maps
    # episode ids to transition keys; a missing map row buckets as UNKNOWN
    # rather than thinning the page. Fail-soft like every other step.
    _tkey_map: dict = {}
    if transition_key_provider is not None and horizon_results:
        try:
            _tkey_map = transition_key_provider(
                sorted({str(r.episode_id) for r in horizon_results})) or {}
        except Exception as e:
            summary["transition_keys"] = {"error": str(e)}
    if transition_key_provider is not None and horizon_results:
        try:
            from hope.reporting.type_accuracy import (
                aggregate_type_accuracy,
                build_scored_entries,
            )
            # The "winning model" column is the day's leaderboard #1 —
            # recomputed from the ledger as of THIS day with the same
            # half-life the live standing uses, so the accuracy table and
            # the leaderboard cannot name different winners. Deterministic
            # tie-break matches the winner series: standing, evidence,
            # hotkey. Without this the table published with the winner
            # column empty on every report.
            _winner = None
            try:
                from hope.scoring.episode_average import (
                    episode_weighted_average,
                )
                from hope.scoring.standing_method import load_standing_entries
                _by_miner = load_standing_entries(ledger_root, day)
                _standing = {
                    hk: s for hk, eps in _by_miner.items()
                    if (s := episode_weighted_average(eps, day)) is not None
                }
                if _standing:
                    _winner = max(
                        _standing,
                        key=lambda hk: (_standing[hk],
                                        len(_by_miner.get(hk) or ()), hk))
                _by_miner = _standing = None         # only the winner is needed
            except Exception:
                _winner = None
            agg = aggregate_type_accuracy(
                build_scored_entries(horizon_results, _tkey_map),
                champion_miner=_winner)
            _ta_dir = os.path.join(ledger_root, "accuracy_by_type")
            os.makedirs(_ta_dir, exist_ok=True)
            _ta_path = os.path.join(_ta_dir, f"{day}.json")
            with open(_ta_path, "w") as _f:
                json.dump({"day": str(day), **agg}, _f, sort_keys=True)
            summary["type_accuracy"] = {
                "entries": agg["totals"]["entries"],
                "miners": agg["totals"]["miners"],
                "types": agg["totals"]["types"],
                "path": _ta_path,
            }
        except Exception as e:
            summary["type_accuracy"] = {"error": str(e)}

    _release_standing_memory()
    _mem("type accuracy")
    # 1e. Absence penalties (Rob's ruling, 24 Aug) — every uncovered episode
    # on a subnet-run day enters the absentee's standing at the published
    # floor, so a board position cannot be held from the sidelines. Runs
    # BEFORE the weights step so the day's published standings already carry
    # the day's penalties. Flag-gated until the rule is published; fail-soft
    # like every other step.
    try:
        from hope.scoring.absence_penalty import (
            absence_penalty_enabled,
            apply_penalties,
        )
        if absence_penalty_enabled(environ):
            summary["absence_penalty"] = apply_penalties(
                ledger_root, day, environ=environ)
        else:
            summary["absence_penalty"] = {
                "skipped": "SN21_ABSENCE_PENALTY off"}
    except Exception as e:
        summary["absence_penalty"] = {"error": str(e)}

    _mem("absence penalties")
    # 1c. liveness — chronic-failure observation (strikes/eviction).
    # Reads the day's EXECUTION facts off the shadow ledger and folds them
    # into the liveness state machine. Runs whether or not
    # SN21_CHRONIC_FAILURE_POLICY is on: recording is free and builds the
    # evidence base the amendment's numbers need; only ENFORCEMENT (step 5,
    # via allocation_from_ledger) is gated.
    #
    # The skip below is the single most important safety property here: the
    # shadow day is driven by a manual script, so an absent day means WE did
    # not run, not that miners failed. No run, no observation — never a
    # strike (see hope.backtest.shadow.subnet_ran).
    #
    # WHICH day is observed comes from the SHADOW LEDGER, never from the
    # loop's own calendar day — see liveness_days_to_observe.
    try:
        from hope.backtest.shadow import day_coverage, day_run_status
        from hope.scoring import chronic_failure as cf

        params = cf.params_from_env(environ)
        prior_events = standing_ledger.load_strike_events(
            ledger_root, as_of=day,
            window_days=params.window_days + liveness_lookback_days)
        days = liveness_days_to_observe(shadow_root, prior_events, day,
                                        liveness_lookback_days)
        late_days = liveness_late_days(shadow_root, prior_events, day, liveness_lookback_days)
        if not days and not late_days:
            summary["liveness"] = {
                "skipped": f"no shadow day the subnet ran on or before {day} "
                           f"within the {liveness_lookback_days}-day reach",
                "strikes": 0,
            }
        else:
            states = standing_ledger.load_eviction_states(ledger_root)
            log = list(prior_events)
            emitted: list = []
            struck: list = []
            excluded: list = []
            evicted: list = []
            reinstated: list = []
            retracted: list = []
            withheld: list = []
            observed = 0
            # A cancelled absence charge was our failure, so it is not a strike
            # either; an eviction it brought about is undone (MINER_MODEL_SPEC §5;
            # 12 Nov 2026). Applied before the new days, from the published record.
            cancelled = []
            for c in standing_ledger.load_cancellations(ledger_root):
                try:
                    cancelled.append((date.fromisoformat(str(c["day"])[:10]), str(c["hotkey"])))
                except (KeyError, ValueError):
                    continue
            undo = cf.apply_cancellations(states, log, cancelled, params)
            states = undo.states
            log.extend(undo.events)
            emitted.extend(undo.events)
            retracted.extend(undo.retracted)
            for d, late in [(d, True) for d in late_days] + [(d, False) for d in days]:
                runs = day_run_status(shadow_root, str(d))
                # "Delivered nothing usable" counts from the rule's first day,
                # so one eviction window is never judged by two definitions.
                if params.effective_from is None or d >= params.effective_from:
                    runs = cf.with_delivery(runs, day_coverage(shadow_root, str(d)))
                observed += len(runs)
                decision = cf.observe_day(states, log, d, runs, params, cancelled=cancelled, late=late)
                states = decision.states
                log.extend(decision.events)
                emitted.extend(decision.events)
                struck.extend(decision.struck)
                excluded.extend(decision.excluded)
                evicted.extend(decision.evicted)
                reinstated.extend(decision.reinstated)
                retracted.extend(decision.retracted)
                withheld.extend(decision.withheld)
            # EVENTS BEFORE STATE, deliberately. retract_eviction reconstructs
            # evictions_total purely from the KIND_EVICTED lines in the log, so
            # a crash between these two writes must not leave an eviction in
            # the state with no line behind it — that miner could never have
            # the eviction retracted correctly, and his counters would be
            # unreconstructable. The append-only log is the source of truth;
            # state is a derived cache. Losing the state and keeping the events
            # is recoverable, the reverse is not, so the log goes first.
            written = standing_ledger.append_strike_events(ledger_root, emitted)
            standing_ledger.save_eviction_states(ledger_root, states)
            summary["liveness"] = {
                "shadow_days_observed": [str(d) for d in days],
                "late_days_observed": [str(d) for d in late_days],
                "models_observed": observed,
                "strikes": len(struck),
                "struck": struck,
                "excluded": excluded,
                "evicted": evicted,
                "reinstated": reinstated,
                "retracted": retracted,
                # the non-empty-field floor firing. MUST be surfaced: a withheld eviction
                # means a model that earned removal is still earning, and the
                # only reason it is still here is that removing it would have
                # emptied the subnet. Silent is exactly wrong — the operator
                # needs to see it every day it happens.
                "withheld": withheld,
                "events_written": written,
                "enforced": cf.chronic_failure_policy_enabled(environ),
                "currently_evicted": sorted(cf.evicted_hotkeys(states, day)),
            }
    except Exception as e:
        summary["liveness"] = {"error": str(e)}

    # THE FLOOR IN FORCE TODAY. An explicit floor_alpha still wins (tests, and
    # the review-restatement override the policy reserves), but the default is
    # now resolved from configuration: SN21_IM_LAUNCH_DATE drives the ladder,
    # and until a date is named it holds at week 0. This is what makes the
    # launch date a value we set rather than a code change and a deploy — the
    # ladder was previously pinned to LAUNCH_FLOOR_ALPHA here and could never
    # step, no matter what collateral_floor computed.
    # first_settlement is only READ when the anchor is configured to use it;
    # computing it unconditionally would scan the whole ledger every day for a
    # value the launch anchor never looks at.
    _first_settled = (standing_ledger.first_scored_day(ledger_root)
                      if ladder_anchor_from(environ) == ANCHOR_FIRST_SETTLEMENT
                      else None)
    effective_floor = (float(floor_alpha) if floor_alpha is not None
                       else active_floor(day, environ, _first_settled))
    summary["collateral_floor_alpha"] = effective_floor

    _mem("liveness")
    # 2. [D9] capture fold — persisted; pre-M4 the provider returns {}
    try:
        earned = (earnings_provider or (lambda d: {}))(day)
        states = load_capture_states(ledger_root)
        escrowed = paid = 0.0
        for hk, alpha in sorted(earned.items()):
            st = states.get(hk) or CaptureState(hotkey=hk)
            folded = fold_day(st, float(alpha), effective_floor)
            states[hk] = folded.state
            escrowed += folded.escrowed_alpha
            paid += folded.paid_alpha
        save_capture_states(ledger_root, states)
        summary["capture"] = {"miners_earned": len(earned),
                              "escrowed_alpha": round(escrowed, 6),
                              "paid_alpha": round(paid, 6),
                              "states_tracked": len(states)}
    except Exception as e:
        summary["capture"] = {"error": str(e)}

    # 3. advisory compliance view (never touches weights)
    try:
        states = load_capture_states(ledger_root)
        view = compliance_view(states, effective_floor, chain_reader=chain_reader)
        os.makedirs(_collateral_dir(ledger_root), exist_ok=True)
        out_path = os.path.join(_collateral_dir(ledger_root),
                                f"compliance_{day}.json")
        with open(out_path + ".tmp", "w") as f:
            json.dump(view, f, indent=1)
        os.replace(out_path + ".tmp", out_path)
        summary["advisory"] = {"path": out_path,
                               "floors_met": view["floors_met"],
                               "floors_total": view["floors_total"]}
    except Exception as e:
        summary["advisory"] = {"error": str(e)}

    _mem("capture and advisory")
    # 4. [D11] publication + gated anchor
    try:
        if key_loader is None:
            summary["publish"] = {"skipped": "no key_loader (set "
                                  "SN21_ED25519_KEY_FILE and pass a loader)"}
        else:
            from hope.publication.daily_accuracy_runner import publish_day
            from hope.publication.receipt_feed import receipt_path, run_daily_receipt

            # A day whose rows were entered by a run that then died has no
            # results in THIS process, so the receipt would be skipped for
            # "no scored results" and the day would stay unpublishable
            # forever — standings hold it, nobody can recompute it, and every
            # control reading the receipts is blind for that day. Re-derive
            # from the rows that run entered. Scoring is pure; nothing here
            # enters anything, so no score can be counted twice.
            if not horizon_results and not ledger_files.exists(
                    receipt_path(ledger_root, day)):
                try:
                    from hope.scoring.settle_day_flow import score_day_for_receipt
                    repair = score_day_for_receipt(
                        shadow_root, ledger_root, day, outcomes_provider,
                        environ=environ)
                    if repair["horizon_results"]:
                        horizon_results = repair["horizon_results"]
                        settle_components = repair["components"]
                        settled_outcomes = repair["settled_outcomes"]
                        prediction_index = repair["prediction_index"]
                        prediction_models = repair.get("prediction_models", {})
                        censored_counts = repair["censored_counts"]
                        summary["receipt_repair"] = {
                            "results_scored": repair["results_scored"],
                            "miners": repair["miners"],
                        }
                except Exception as e:
                    summary["receipt_repair"] = {"error": str(e)}

            # The basket day of every episode about to be published, so a
            # reader of the receipt ages the entry from the day it was
            # predicted without deriving it from the settle schedule.
            _predicted_on_map = None
            if basket_day_provider is not None and horizon_results:
                try:
                    _predicted_on_map = basket_day_provider(
                        sorted({str(r.episode_id) for r in horizon_results}))
                except Exception as exc:
                    print(f"[receipt] basket-day map unavailable ({exc}) — "
                          f"publishing without predicted_on", flush=True)
                    _predicted_on_map = None

            # Which entries' predictions came from a later run of their basket
            # day (resumed after a cut, or a retry of a failure on our side).
            # Only basket days with a run record can say it (runs_recorded).
            _run_map = _runs_recorded = None
            if _predicted_on_map:
                from hope.backtest import shadow as _shadow_store
                _runs_recorded = [d for d in sorted({str(v) for v in _predicted_on_map.values()})
                                  if _shadow_store.runs_recorded(shadow_root, d)]
                _run_map = {(d, hk): kind for d in _runs_recorded
                            for hk, kind in _shadow_store.later_run_hotkeys(shadow_root, d).items()}

            # RECEIPT FIRST, deliberately: the accuracy document embeds the
            # receipt's sha256 and the chain anchors the accuracy document,
            # so one anchor covers both (governance ruling 2026-08-05: miners must be able
            # to rerun and reproduce their score — the receipt carries their
            # predictions verbatim, the settled actuals, the components and
            # the formula weights; scripts/verify_day.py is the rerun).
            receipt = run_daily_receipt(
                ledger_root, day, settled_outcomes, prediction_index,
                horizon_results, settle_components, key_loader(),
                generated_at=f"{day}T00:00:00Z", environ=environ,
                censored=censored_counts,
                # Change type per entry (Rob, 21 Aug): the receipt is where a
                # miner already looks, so the where-do-I-lose signal rides in
                # it. None (no provider) keeps the receipt byte-identical to
                # the pre-21-Aug shape.
                transition_map=(_tkey_map if transition_key_provider is not None
                                else None),
                predicted_on_map=_predicted_on_map,
                model_map=prediction_models,
                run_map=_run_map,
                runs_recorded=_runs_recorded,
            )
            summary["receipt"] = {"published": receipt.published,
                                  "sha256": receipt.sha256,
                                  "skipped_reason": receipt.skipped_reason}
            # The receipt carried the predictions and the settled rows
            # verbatim; nothing after this point reads them. Drop them so
            # the publish steps do not run on top of the settle peak.
            prediction_index = {}
            prediction_models = {}
            settled_outcomes = []

            published = publish_day(
                ledger_root, day, horizon_results, key_loader(),
                generated_at=f"{day}T00:00:00Z",
                receipt_sha256=receipt.sha256,
            )
            pub: dict = {"published": published.published,
                         "zero_day": published.zero_day,
                         "skipped_reason": published.skipped_reason,
                         "anchor_sha256": published.anchor_sha256}
            if published.published and published.anchor_sha256:
                # ANCHOR THE ROLLING ROOT, NOT THIS DAY'S HASH (decided
                # 2026-08-05). Commitments::CommitmentOf holds ONE entry per
                # (netuid, hotkey) and every commit overwrites the previous, so
                # committing per-day hashes would erase yesterday's anchor and
                # leave only the newest day verifiable at chain head. The root
                # covers every published day, so one commit keeps the whole
                # history checkable from head with a small inclusion proof.
                from hope.publication.feed_root import feed_root
                root_hex = feed_root(ledger_root)
                pub["feed_root"] = root_hex
                anchor_on = environ.get(ANCHOR_FLAG_ENV, "").strip().lower() in (
                    "1", "true", "yes", "on")
                if not anchor_on:
                    pub["anchor"] = "off (SN21_ANCHOR_COMMITS unset)"
                elif chain_committer is None:
                    pub["anchor"] = "skipped_no_committer"
                elif not root_hex:
                    # Cannot happen alongside published=True, but committing a
                    # zero/absent root would read on chain as a real anchor over
                    # an empty history — refuse loudly instead.
                    pub["anchor"] = "skipped_no_feed_root"
                else:
                    res = chain_committer(bytes.fromhex(root_hex))
                    pub["anchor"] = f"committed: {res}"
            summary["publish"] = pub
    except FileExistsError:
        summary["publish"] = {"skipped": "already published for this day"}
    except Exception as e:
        summary["publish"] = {"error": str(e)}

    _mem("publish and receipt")
    # 5. weights intent + [D3] volume handoff
    try:
        vol = None
        if day_volume_provider is not None:
            vol = int(day_volume_provider(day))
            tmp = os.path.join(ledger_root, "day_volume.json.tmp")
            with open(tmp, "w") as f:
                json.dump({"day": str(day), "volume": vol}, f)
            os.replace(tmp, os.path.join(ledger_root, "day_volume.json"))
        if daily_stream_enabled(environ):
            # One coldkey, one seat. Injected the same way the chain
            # committer is, so the loop stays testable without a chain and a
            # read failure cannot take the day's weights down with it.
            coldkey_of = None
            if coldkey_reader is not None:
                try:
                    coldkey_of = coldkey_reader()
                except Exception as exc:
                    # Fail OPEN, loudly. A metagraph we could not read is not
                    # evidence that anybody is farming, and confiscating seats
                    # over our own outage would be the worse error.
                    print(f"[coldkey-cap] metagraph read failed ({exc}) — "
                          f"the cap is NOT applied today", flush=True)
                    coldkey_of = None
                else:
                    print(f"[coldkey-cap] identities read for "
                          f"{len(coldkey_of or {})} hotkey(s)", flush=True)

            # The alpha hold (SN21_STAKING.md), judged inside the allocation
            # like tenure: a hotkey under the day's hold is not seated and
            # the next-ranked eligible miner takes the seat. The committer's
            # gate on the chain path is the backstop; applying it here first
            # is what makes the audit, the report and the chain agree on who
            # was paid and why. Fail OPEN: no read, no hold judged, and the
            # audit says so.
            alpha_of = None
            if alpha_reader is not None:
                try:
                    alpha_of = alpha_reader()
                except Exception as exc:
                    print(f"[alpha-hold] metagraph read failed ({exc}) — "
                          f"the hold is NOT applied today", flush=True)
                    alpha_of = None
                else:
                    print(f"[alpha-hold] alpha read for "
                          f"{len(alpha_of or {})} hotkey(s); floor "
                          f"{float(effective_floor):.0f}", flush=True)

            alloc = allocation_from_ledger(ledger_root, day, vol or 0,
                                           environ=environ,
                                           coldkey_of=coldkey_of,
                                           alpha_of=alpha_of,
                                           alpha_floor=float(effective_floor))
            _hold = (alloc.collapse_audit.get("policies") or {}).get("alpha_hold") or {}
            print(f"[alpha-hold] floor {float(effective_floor):.0f} "
                  f"{'ENFORCED' if _hold.get('applied') else ('enforced' if _hold.get('enforced') else 'observing')}: "
                  f"{_hold.get('below_floor', 0)} below the hold, "
                  f"{_hold.get('excluded', 0)} unseated, "
                  f"{_hold.get('unreadable_kept', 0)} unreadable kept"
                  f"{'' if not _hold.get('reason') else ' — ' + str(_hold.get('reason'))}",
                  flush=True)
            out_path = os.path.join(ledger_root, f"intended_weights_{day}.json")
            with open(out_path + ".tmp", "w") as f:
                json.dump({
                    "day": str(day), "gated": alloc.gated,
                    "day_episode_volume": alloc.day_episode_volume,
                    "weights": alloc.weights,
                    # Raw D13 standings (hotkey -> average), separate from the
                    # gated weight vector: the public leaderboard shows SCORES,
                    # which are facts even on a gated day when weights hold.
                    "standings": alloc.standings,
                    # Absolute accuracy over the same window (headline number
                    # on the board); equals `standings` under the absolute rule.
                    "standings_absolute": alloc.standings_absolute,
                    "earning_set_size": alloc.earning_set_size,
                    "champion": (alloc.promotion.state.champion
                                 if alloc.promotion else None),
                    "evicted": list(alloc.evicted),
                    # The anti-clone working: who lost a seat, to whom, under
                    # which parameter version, with the pairwise numbers. It
                    # was being computed and discarded, which left
                    # verify_day --recheck-grouping comparing against nothing.
                    "collapse_audit": alloc.collapse_audit,
                }, f, indent=1)
            os.replace(out_path + ".tmp", out_path)

            # The allocation audit as a PUBLIC document. The rules promise
            # that every detected group is published with its working, and
            # until now the audit existed only in the operator's own store
            # and, per miner, on the leaderboard — so a miner could see that
            # a control had acted on them but could not see the group it
            # acted on, or check a group they were not in. "Evidence, not
            # accusation" needs the evidence to be fetchable.
            try:
                from hope.publication.allocation_audit import (
                    write_allocation_audit,
                )
                summary["allocation_audit"] = write_allocation_audit(
                    ledger_root, day, alloc.collapse_audit)
            except Exception as e:
                # Never take the day's weights down for a published extra.
                summary["allocation_audit"] = {"error": str(e)}

            # Dry run of the prediction-day standing (SN21_STANDING_AGE_BASIS_
            # PREVIEW): what the amendment would rank today, written to the
            # operator's store and summarised here. Never reaches the vector,
            # the audit or the report.
            try:
                from hope.scoring.episode_average import model_epoch_in_force
                from hope.scoring.standing_method import preview_enabled, standing_preview
                if preview_enabled(environ) and model_epoch_in_force(environ, day):
                    # The rule the dry run previews is the rule in force
                    # now: computing it a second time would only cost the
                    # extra allocation. The published audit carries it.
                    print("[standing-preview] adopted rule in force — dry run "
                          "retired; the audit is the record", flush=True)
                    summary["standing_preview"] = {"retired": True,
                                                   "reason": "rule in force"}
                elif preview_enabled(environ):
                    _preview = standing_preview(
                        ledger_root, day, environ, with_controls=True,
                        current_alloc=alloc, coldkey_of=coldkey_of,
                        alpha_of=alpha_of, alpha_floor=float(effective_floor),
                        day_episode_volume=vol or 0)
                    _pdir = os.path.join(ledger_root, "standing_preview")
                    os.makedirs(_pdir, exist_ok=True)
                    _ppath = os.path.join(_pdir, f"{day}.json")
                    with open(_ppath + ".tmp", "w") as f:
                        json.dump(_preview, f, indent=1, sort_keys=True)
                    os.replace(_ppath + ".tmp", _ppath)
                    _ps = _preview["summary"]
                    print(f"[standing-preview] prediction-day basis (dry run): "
                          f"{_ps['hotkeys_ranked_preview']} ranked vs "
                          f"{_ps['hotkeys_ranked_current']} today; top-20 seats "
                          f"changed {_ps['top20_seats_changed']}; previous-model "
                          f"discount on {len((_preview['preview'].get('previous_model') or {}).get('hotkeys_discounted') or [])} "
                          f"hotkey(s); written {_ppath}", flush=True)
                    summary["standing_preview"] = {"path": _ppath, **_ps,
                                                   "preview": _preview["preview"]}
            except Exception as e:
                summary["standing_preview"] = {"error": str(e)}

            summary["weights"] = {"path": out_path, "gated": alloc.gated,
                                  "earning_set_size": alloc.earning_set_size,
                                  "evicted": list(alloc.evicted),
                                  "alpha_hold": (alloc.collapse_audit.get(
                                      "policies") or {}).get("alpha_hold"),
                    # The anti-clone working: who lost a seat, to whom, under
                    # which parameter version, with the pairwise numbers. It
                    # was being computed and discarded, which left
                    # verify_day --recheck-grouping comparing against nothing.
                    "collapse_audit": alloc.collapse_audit,
                                  "day_volume": vol}
        else:
            summary["weights"] = {"skipped": "SN21_DAILY_STREAM_WEIGHTS off",
                                  "day_volume": vol}
    except Exception as e:
        summary["weights"] = {"error": str(e)}

    _release_standing_memory()
    _mem("weights")
    return summary


def read_day_volume(ledger_root: str, day: date) -> int | None:
    """The [D3] volume handoff for the runner: day_volume.json, trusted
    only when it records THIS day (a stale file must fail closed, not
    smuggle yesterday's volume past the gate)."""
    path = os.path.join(ledger_root, "day_volume.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            rec = json.load(f)
        if rec.get("day") != str(day):
            return None
        return int(rec["volume"])
    except Exception:
        return None
