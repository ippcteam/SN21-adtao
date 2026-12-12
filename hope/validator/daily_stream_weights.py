"""Daily-stream weight allocation — E1 + D13 + D7 + D8 behind one flag.

This is the wiring layer the design leaves last (v0.5 §12: "daily weight
updates behind the [D3] volume gate"). Everything it composes is already
built and tested pure:

    daily_score_flow (E1)     — per-(episode,horizon) entries as horizons finalise
    episode_average (D13)     — age-weighted standing, cold-start gates
    weight_curve (D7)         — published rank curve, ceiling 20
    champion_promotion (D8)   — separate promotion state machine + log
    standing_ledger           — persistence for entries + promotion state

Flag: SN21_DAILY_STREAM_WEIGHTS (off by default — the operator's switch, M4).
Flag: SN21_CHRONIC_FAILURE_POLICY (off by default — the liveness/eviction
amendment). Off, evicted miners still earn; the state machine observes and
records regardless (chronic_failure module docstring).
ON, the unstated blast radius is this: evicting every placement-eligible
model empties the WHOLE weight vector, and on this subnet today that is one
model (reference-v1, ours — the only model that has ever run in shadow). The
failure is soft (onchain_runner retains the previous epoch vector) but no
weight moves at all. That is a governance question, not something the code
should quietly floor around, so allocation_from_ledger logs a
refusal-level warning and sets DailyAllocation.
enforcement_emptied_earning_set instead of inventing a survivor.
[D3] gate: SN21_D3_MIN_DAILY_EPISODES (0 = gate disabled until the operator sets
the published threshold against the verified ~330/weekday figure). On a
gated day the standings still update (scores are facts); only the WEIGHT
UPDATE is withheld — callers keep the previous vector, which is the
design's "thin day" behaviour: no weight movement on unrepresentative
volume, no data thrown away.

Pure core (compute_daily_allocation) + a thin I/O convenience
(allocation_from_ledger) mirroring the shadow-module pattern.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date

from hope import ledger_files
from hope.scoring import chronic_failure, standing_ledger
from hope.scoring.champion_promotion import (
    PromotionDecision,
    PromotionParams,
    PromotionState,
    observe_day,
    vacate_seat,
)
from hope.scoring.chronic_failure import (
    chronic_failure_policy_enabled,
    evicted_hotkeys,
)
from hope.scoring.coldkey_cap import apply_coldkey_cap
from hope.scoring.collateral_gate import enforcement_enabled as _alpha_hold_enforced
from hope.scoring.duplication import (
    DuplicationReport,
    LineageParams,
    exempt_hotkeys_from,
    fingerprints_from_receipt,
    first_seen_fingerprints,
    lineage_collisions,
    one_payer_enabled,
    point_fingerprints_enabled,
    point_fingerprints_from_receipt,
    prediction_collisions,
    suppressed_copies,
)
from hope.scoring.episode_average import (
    PLACEMENT_FLOOR_PREDICTIONS,
    ScoredEpisode,
    model_epoch_in_force,
    prediction_basis_in_force,
    standing,
)
from hope.scoring.standing_method import (
    curve_params_in_force,
    load_standing_entries,
    method_params,
    promotion_margin_abs,
)
from hope.scoring.tenure import (
    short_tenure_hotkeys,
    tenure_gate_enabled,
    tenure_min_days,
)
from hope.scoring.weight_curve import CurveParams, curve_weights

logger = logging.getLogger(__name__)

FLAG_ENV = "SN21_DAILY_STREAM_WEIGHTS"
D3_MIN_ENV = "SN21_D3_MIN_DAILY_EPISODES"

# [D3] ratified 2026-07-28 (The ruling: "agree 150"): the published minimum daily
# episode volume. The ENV VAR governs at runtime — unset keeps the gate off
# until the M4 cutover sets SN21_D3_MIN_DAILY_EPISODES=150 (cutover
# checklist step 1) — but the ratified number lives here so code, checklist
# and amendment cannot drift apart.
DEFAULT_D3_MIN_DAILY_EPISODES = 150


def daily_stream_enabled(environ=os.environ) -> bool:
    return environ.get(FLAG_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def d3_min_daily_episodes(environ=os.environ) -> int:
    """[D3] published minimum; 0 disables the gate (pre-ratification)."""
    raw = environ.get(D3_MIN_ENV, "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


@dataclass(frozen=True)
class DailyAllocation:
    day: date
    gated: bool                      # [D3]: True → hold previous weights
    day_episode_volume: int
    standings: dict = field(default_factory=dict)        # hotkey → D13 average
    weights: dict = field(default_factory=dict)          # hotkey → curve weight
    earning_set_size: int = 0
    promotion: PromotionDecision | None = None        # [D8], never gated
    evicted: tuple = ()                                  # liveness exclusions
    # True when eviction ENFORCEMENT is what emptied the earning set: the
    # same day would have paid somebody with the flag off. Not a patched
    # behaviour — a declared blast radius. See allocation_from_ledger.
    enforcement_emptied_earning_set: bool = False
    # The anti-clone working: which hotkeys lost a seat, to which principal,
    # under which parameter version, and the pairwise numbers behind every
    # grouping. Published in the receipt so a suppression can be recomputed
    # and argued with rather than merely announced.
    collapse_audit: dict = field(default_factory=dict)
    # hotkey -> age-weighted mean of the ABSOLUTE scores over the window and
    # half-life in force, no shrinkage: the accuracy number the board shows as
    # its headline while `standings` (relative from the amendment's date) is
    # what ranks and pays. Identical to `standings` under the absolute rule.
    standings_absolute: dict = field(default_factory=dict)


MODEL_SENIORITY_FROM_ENV = "SN21_MODEL_SENIORITY_FROM"
_NEVER = "9999-12-31"


def model_seniority_on(environ, day) -> bool:
    """Copy-group precedence by the model's own first run, from the date in
    SN21_MODEL_SENIORITY_FROM (unset = off, the receipt order as before)."""
    raw = (environ.get(MODEL_SENIORITY_FROM_ENV) or "").strip()
    try:
        return bool(raw) and str(day)[:10] >= date.fromisoformat(raw).isoformat()
    except ValueError:
        return False


def rank_by_model_line(root: str, day, environ, one_payer_stats: dict,
                       lineage_groups: list, first_receipt: Mapping,
                       persist: bool = True, lineage_audit: Mapping | None = None):
    """Record today's copy sets and, from SN21_MODEL_SENIORITY_FROM, choose
    every group's payee by the model's line (hope.scoring.model_line).

    Each member is recorded with the digest it was judged under: for the
    exact tests the digest behind its rows on the receipt read, for the
    lineage test the current-model digest it compared rows under.

    Returns (lineage_groups, suppressed-by-one-payer or None, key or None).
    Off: the groups as the tests named them, and only the record is written
    (so the history is there on the day the rule starts)."""
    from hope.backtest.unchanged_models import load as load_models
    from hope.scoring import model_line
    from hope.scoring.duplication import CopyGroup

    detail = list((one_payer_stats or {}).get("group_detail") or [])
    exact = [[d.get("payee"), *(d.get("eliminated") or [])] for d in detail]
    if not exact and not lineage_groups:
        return lineage_groups, None, None
    models = load_models(root) or {}
    runs = models.get("runs") or {}
    receipt_day = str((one_payer_stats or {}).get("receipt_day")
                      or (lineage_audit or {}).get("receipt_day") or day)[:10]
    rows = model_line.row_digests(root, receipt_day, {m for g in exact for m in g}, runs) \
        if exact else {}
    compared = (lineage_audit or {}).get("current_model") or {}
    judged = ([{m: rows.get(m) or [] for m in g} for g in exact]
              + [{m: [model_line.short(compared.get(m))] if compared.get(m) else []
                  for m in g.members} for g in (lineage_groups or [])])
    if persist:
        try:
            model_line.record(root, day, judged, runs=runs)
        except Exception:
            logger.exception("[model line] copy sets not recorded for %s", day)
    if not model_seniority_on(environ, day):
        return lineage_groups, None, None
    history = {d: v for d, v in model_line.load(root, runs).items() if d < str(day)[:10]}
    current = {hk: e.get("digest") for hk, e in (models.get("hotkeys") or {}).items()}
    from hope.backtest import commit_blocks
    key = model_line.precedence(judged, runs, history, first_receipt, fallback=current,
                                blocks=commit_blocks.load(root))
    reranked = []
    for d in detail:
        order = model_line.ranked([d.get("payee"), *(d.get("eliminated") or [])], key)
        d["payee"], d["eliminated"] = order[0], order[1:]
        reranked.append(CopyGroup(kind=d.get("kind") or "same_predictions",
                                  original=order[0], copies=tuple(order[1:]),
                                  evidence=d.get("evidence") or ""))
    lineage_groups = [
        replace(g, original=o[0], copies=tuple(o[1:]))
        for g in (lineage_groups or []) for o in [model_line.ranked(g.members, key)]]
    suppressed = frozenset(suppressed_copies(
        DuplicationReport(groups=reranked), exempt_hotkeys=copy_exempt_hotkeys(environ)))
    one_payer_stats["seniority"] = {hk: list(k) for hk, k in key.items()}
    one_payer_stats["precedence"] = {
        "rule": "model_line",
        "line_since": {hk: k[0] for hk, k in sorted(key.items())},
        "commit_block": {hk: (k[1] if k[1] != model_line.UNKNOWN_BLOCK else None)
                         for hk, k in sorted(key.items())},
        "first_receipt": {hk: k[-1] for hk, k in sorted(key.items())}}
    return lineage_groups, suppressed, key


def enforced_evictions(states, day, environ=os.environ) -> frozenset:
    """Who the eviction rule keeps out of the earning set on `day`. Nothing
    evicted before the rule's first day is enforced (MINER_MODEL_SPEC §5), even
    if the flag goes on before the run that clears those evictions, or that
    run's liveness step fails (12 Nov 2026)."""
    from hope.scoring.chronic_failure import params_from_env
    out = evicted_hotkeys(states, day)
    eff = params_from_env(environ).effective_from
    if eff is None:
        return out
    return frozenset(hk for hk in out
                     if states[hk].evicted_on is not None and states[hk].evicted_on >= eff)


def absolute_standings(root: str, day: date, environ=os.environ) -> dict:
    """hotkey -> D13 mean of the ledger's absolute scores over the window and
    half-life in force on `day`, without the field prior. Published beside the
    relative standing (audit `standings`, intent `standings_absolute`) so the
    public board can show accuracy as the headline number."""
    from hope.scoring.episode_average import episode_weighted_average, half_life_in_force, window_in_force
    from hope.scoring.standing_method import load_relative_entries, relative_enabled
    w = window_in_force(environ, day)
    hl = half_life_in_force(environ, day)
    if relative_enabled(environ, day):
        # The same entries, dating and weights the relative standing ranks
        # on — absolute scores instead of edges — so the headline number and
        # the rank describe one window. Under the prediction-day basis this
        # is also where the previous-model discount reaches the headline.
        model_since: dict | None = None
        if model_epoch_in_force(environ, day) or prediction_basis_in_force(environ, day):
            from hope.scoring.model_epoch import load_model_since
            model_since = load_model_since(root) or None
        by_hotkey = load_relative_entries(root, day, w, environ=environ,
                                          model_since=model_since, relative=False)
    else:
        by_hotkey = standing_ledger.load_entries(root, as_of=day, window_days=w)
    out: dict = {}
    for hk, eps in by_hotkey.items():
        avg = episode_weighted_average(eps, day, half_life_days=hl, window_days=w, prior_mass=0.0)
        if avg is not None:
            out[hk] = avg
    return out


def standings_block(relative: Mapping[str, float], absolute: Mapping[str, float]) -> dict:
    """The audit's per-hotkey `standings` block: relative standing (what ranks
    and pays), absolute accuracy (the headline number) and the rank by the
    relative standing. Pure."""
    ranked = sorted(relative.items(), key=lambda kv: (-float(kv[1]), kv[0]))
    return {
        hk: {"relative": round(float(v), 6),
             "absolute": (round(float(absolute[hk]), 6) if hk in absolute else None),
             "rank": i}
        for i, (hk, v) in enumerate(ranked, 1)
    }


def allocation_from_api(base_url: str, api_key: str, timeout_s: int = 60) -> DailyAllocation:
    """The committer half of the M4 bridge: fetch the intended daily vector the
    operator (executor) published and return it as a DailyAllocation.

    The executor settles standings and computes the vector on its keyless disk;
    the committer holds the wallet but not the disk, so it reads the vector here
    over the same keyed internal API that serves baskets and outcomes. Fetches
    the LATEST published vector (the executor's settle and the committer's
    scoring run on independent clocks — 'latest' avoids committing nothing just
    because today's vector is not up yet).

    Fails SAFE: any read failure, a missing vector (404), or an unparseable body
    returns a GATED allocation, which the caller reads as "hold the previous
    vector" — it never fabricates or empties weights.
    """
    import json as _json
    import urllib.error
    import urllib.request
    from datetime import date as _date

    url = f"{base_url.rstrip('/')}/internal/bittensor/v1/daily/weights?day=latest"
    try:
        req = urllib.request.Request(url, headers={"X-API-Key": api_key})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = _json.loads(resp.read().decode())
    except Exception as exc:  # 404/network/parse all fail safe
        logger.warning("[daily-stream] weight-vector fetch failed (%s) — "
                       "holding previous vector", exc)
        return DailyAllocation(day=_date.today(), gated=True, day_episode_volume=0)

    raw = payload.get("weights") or {}
    try:
        weights = {str(hk): float(w) for hk, w in raw.items()}
    except (TypeError, ValueError):
        logger.warning("[daily-stream] published vector had non-numeric weights "
                       "— holding previous vector")
        return DailyAllocation(day=_date.today(), gated=True, day_episode_volume=0)

    try:
        day = _date.fromisoformat(str(payload.get("day"))[:10])
    except ValueError:
        day = _date.today()
    return DailyAllocation(
        day=day,
        gated=bool(payload.get("gated", False)),
        day_episode_volume=int(payload.get("day_episode_volume") or 0),
        weights=weights,
        earning_set_size=int(payload.get("earning_set_size") or 0),
    )


def orphaned_payees(groups, suppressed, seniority=None, preferred=()) -> set:
    """Members to restore so that every connected copy set keeps one earner.

    `groups` is [(payee, [excluded, ...]), ...] from every copy test. Groups
    that share a hotkey are one set. A set whose every member is in
    `suppressed` gets back its senior member: the earliest by `seniority`
    (first receipt day), lineage payees (`preferred`) ahead of unknowns,
    then the hotkey as the last tie-break.
    """
    seniority = seniority or {}
    preferred = set(preferred)
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for payee, excluded in groups:
        members = [m for m in [payee, *excluded] if m]
        for m in members[1:]:
            parent[find(m)] = find(members[0])
        for m in members:
            find(m)

    sets: dict = {}
    for m in parent:
        sets.setdefault(find(m), []).append(m)

    restore = set()
    for members in sets.values():
        if all(m in suppressed for m in members):
            senior = min(members, key=lambda m: (
                (0, seniority[m]) if m in seniority else (1,),
                0 if m in preferred else 1, m))
            restore.add(senior)
    return restore


PAYABLE_SEAT_FROM_ENV = "SN21_PAYABLE_SEAT_FROM"


def payable_seat_switch_on(environ, day) -> bool:
    """The copy set's seat goes to its most senior member that can be paid,
    from the date in SN21_PAYABLE_SEAT_FROM (unset = off)."""
    raw = (environ.get(PAYABLE_SEAT_FROM_ENV) or "").strip()
    try:
        return bool(raw) and str(day)[:10] >= date.fromisoformat(raw).isoformat()
    except ValueError:
        return False


def cannot_be_paid(members, placements, *, deregistered=(), coldkey_dropped=(),
                   scored_days=None, tenure_min=0, tenure_exempt=frozenset(),
                   alpha_of=None, alpha_floor=0.0, alpha_hold_enforced=False) -> dict:
    """Copy-set members that could not be paid today if seated, with why.

    The same tests the allocation applies, read before the seat is chosen:
    a seat needs a hotkey still in `placements` (registered, kept by the
    coldkey cap, over the placement floor, not evicted), with tenure, and
    not under the alpha hold when it is enforced. Each test that would stand
    down (empty the curve) counts as passed, as it does in the allocation;
    an alpha the chain did not report is kept, as the hold keeps it.
    """
    members = sorted({m for m in members if m})
    deregistered, coldkey_dropped = set(deregistered), set(coldkey_dropped)
    out: dict = {}
    for m in members:
        if m in placements:
            continue
        out[m] = ("deregistered" if m in deregistered else
                  "second seat on a coldkey" if m in coldkey_dropped else
                  "no placement")
    if tenure_min > 0:
        short = short_tenure_hotkeys(scored_days or {}, placements.keys(),
                                     tenure_min, tenure_exempt)
        if len(short) < len(placements):
            for m in members:
                if m in short and m not in out:
                    out[m] = "short of tenure"
    if alpha_hold_enforced and alpha_of is not None and alpha_floor > 0:
        def under(hk):
            try:
                raw = alpha_of.get(hk)
                return raw is not None and float(raw) < alpha_floor
            except (TypeError, ValueError):
                return False
        if sum(1 for hk in placements if under(hk)) < len(placements):
            for m in members:
                if m not in out and under(m):
                    out[m] = "under the alpha hold"
    return out


def payable_seats(groups, suppressed, unpayable, seniority=None, preferred=()) -> list:
    """Copy sets whose members are all either suppressed or unpayable, and the
    member that takes the seat: the most senior that can be paid, by the same
    order as orphaned_payees (`seniority`, lineage payees ahead, then the
    hotkey). A set with nobody payable is left as it is.
    """
    seniority = seniority or {}
    preferred = set(preferred)
    parent: dict = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    holders = set()
    for payee, excluded in groups:
        members = [m for m in [payee, *excluded] if m]
        if payee:
            holders.add(payee)
        for m in members[1:]:
            parent[find(m)] = find(members[0])
        for m in members:
            find(m)
    sets: dict = {}
    for m in parent:
        sets.setdefault(find(m), []).append(m)

    def order(m):
        return ((0, seniority[m]) if m in seniority else (1,),
                0 if m in preferred else 1, m)

    out = []
    for members in sets.values():
        if any(m not in suppressed and m not in unpayable for m in members):
            continue
        payable = [m for m in members if m not in unpayable]
        if not payable:
            continue
        held = sorted((m for m in members if m in holders), key=order)
        out.append({"to": min(payable, key=order),
                    "instead_of": [{"hotkey": m, "why": unpayable.get(m)}
                                   for m in held if m in unpayable],
                    "members": len(members)})
    return sorted(out, key=lambda p: p["to"])


def compute_daily_allocation(
    entries: dict[str, list[ScoredEpisode]],
    day: date,
    day_episode_volume: int,
    promotion_state: PromotionState,
    min_daily_episodes: int = 0,
    curve_params: CurveParams = CurveParams(),
    promotion_params: PromotionParams = PromotionParams(),
    evicted: frozenset = frozenset(),
    copy_suppressed: frozenset = frozenset(),
    participation: Mapping[str, float] | None = None,
    coldkey_of: Mapping[str, str] | None = None,
    lineage_groups: list | None = None,
    lineage_audit: Mapping | None = None,
    commit_block: Mapping[str, int] | None = None,
    tenure_min: int = 0,
    tenure_exempt: frozenset = frozenset(),
    one_payer_on: bool | None = None,
    one_payer_stats: Mapping | None = None,
    lineage_on: bool | None = None,
    standing_method: Mapping | None = None,
    alpha_of: Mapping[str, float] | None = None,
    alpha_floor: float = 0.0,
    alpha_hold_enforced: bool = False,
    payable_seat_on: bool = False,
) -> DailyAllocation:
    """One day's standings → weights (D7) + promotion observation (D8).

    [D3] gates the WEIGHT UPDATE only. Promotion observation still runs on
    a gated day: [D8]'s consecutive-hold clock is calendar-real and its
    inputs (standings) are facts regardless of whether weights move.
    Placement uses only placement-eligible miners (cold-start floor,
    GAP-2 v2 §3.4); their D13 average drives both curve rank and the
    promotion margin.

    `evicted` is the chronic-failure exclusion set (hope.scoring.
    chronic_failure). It is applied HERE, at the one place that feeds both
    the D7 curve and the D8 promotion margin, so money and champion move
    together. The curve renormalises over whoever is left
    (weight_curve.curve_weights), so removal needs no special-casing. Note
    what eviction does NOT do: ledger entries are untouched (scores are
    facts) and the container keeps being executed daily — that execution is
    how re-entry is observed.

    `copy_suppressed` is the one-payer-per-model exclusion set (ruled
    2026-08-06: identical models pay once, the first submission earns —
    hope.scoring.duplication.suppressed_copies). Same shape and same filter
    point as eviction, and the same limits: standings untouched, container
    still runs, and the exclusion lapses the moment the miner runs a model
    of their own. Unlike eviction it must NOT affect promotion — the
    promotion margin compares MODELS, and a copy's standing is the
    original's standing under another name, so hiding it from the margin
    would let a copy shield its original from a genuine challenger.
    Suppression is applied to the CURVE only.

    `participation` is the coverage gate (hope.scoring.participation), a
    hotkey -> multiplier in [0,1] from how much of each day's bundle the miner
    actually answered. It closes an attack that no anti-clone control can see:
    a skipped episode yields no ledger entry, so answering only the easy third
    of a basket makes a standing the mean of a best third. Cherry-picking is a
    genuinely independent model, so lineage, coldkey caps and precedence are
    all blind to it — coverage is the only thing that prices it.

    Applied to WEIGHTS, after the curve, then renormalised. Two consequences
    worth stating because they are easy to get wrong:

      * It must not touch standings or promotion. Coverage is a liveness-shaped
        fact, not an accuracy one, and the promotion margin compares models.
      * The penalty is RELATIVE, which is what a weight vector can express: the
        chain renormalises whatever we submit, so a multiplier that shrank
        every miner equally would be no penalty at all. It bites exactly when
        one miner covers less than another, which is the case that matters.
    """
    placements: dict[str, float] = {}
    # Scored but not yet placeable: a hotkey whose evidence inside the window
    # is still under the placement floor. It has scores, it has no standing,
    # and until now it had no row anywhere public — the receipts showed it and
    # the board did not, which reads as a gap rather than as a floor. It is
    # published with the evidence it has, so the floor is visible as a floor.
    below_floor: dict[str, dict] = {}
    for hotkey, eps in entries.items():
        if hotkey in evicted:
            continue
        st = standing(eps, as_of=day)
        if st["average"] is None:
            continue
        if st["placement_eligible"]:
            placements[hotkey] = st["average"]
        else:
            below_floor[hotkey] = {
                "scored_predictions": round(float(st["scored_predictions"]), 2)}

    audit: dict = {
        "placement": {"floor": PLACEMENT_FLOOR_PREDICTIONS, "below": below_floor},
    }
    # Everything removed below still belongs on the leaderboard: scores are
    # facts and a hotkey that is not paid is not a hotkey that did not score.
    all_standings = dict(placements)

    # ---- Layer 0: a seat needs a registered hotkey -------------------------
    # A hotkey that has left the metagraph keeps its standing (scores are
    # facts) but cannot be paid: the committer maps hotkeys to uids and drops
    # what it cannot map, so a seat given to it is simply lost. When the
    # identities were read (the coldkey map is the metagraph), such hotkeys
    # are not seated and the next-ranked miner takes the seat. With no
    # identities nothing can be judged and nothing is removed — the audit
    # records which.
    deregistered: list[str] = []
    if coldkey_of:
        deregistered = sorted(hk for hk in placements if hk not in coldkey_of)
        if deregistered:
            placements = {hk: s for hk, s in placements.items()
                          if hk not in set(deregistered)}
            audit["deregistered"] = deregistered

    # ---- Layer 1: one coldkey, one seat -----------------------------------
    # Applied BEFORE promotion, unlike copy suppression: a second hotkey on the
    # same coldkey is not a distinct principal at all, so it should never have
    # been a champion candidate either.
    coldkey_state: dict = {"applied": False, "identities": 0, "dropped": 0}
    coldkey_dropped: set = set()
    if coldkey_of:
        cap = apply_coldkey_cap(placements, coldkey_of, commit_block=commit_block)
        placements = dict(cap.kept)
        coldkey_dropped = set(cap.dropped)
        coldkey_state = {"applied": True, "identities": len(coldkey_of),
                         "dropped": len(cap.dropped)}
        if cap.dropped:
            audit["coldkey_cap"] = cap.as_dict()
    else:
        # Without identities the cap cannot run, and it used to leave no trace
        # when that happened — no key in the audit, which reads exactly like a
        # day on which the cap ran and found nothing to do. The cap normally
        # removes a substantial share of the field, so those two days are very
        # different and must not publish the same record. A control that
        # cannot say "I did not run" cannot be audited.
        coldkey_state["reason"] = "no coldkey identities available"

    scored_days = standing_ledger.scored_day_counts(entries)
    promotion = observe_day(
        promotion_state, day, placements, scored_days, promotion_params
    )

    # ---- Layer 2: one lineage, one payee ----------------------------------
    # Dropped AFTER promotion observed the field, matching copy suppression.
    # NOTE: the design review asks for clone hotkeys to be ignored in the
    # promotion margin too. That is a one-line move of these two blocks and is
    # deliberately NOT made here — it contradicts the reasoning recorded on
    # copy_suppressed below, and which of the two is right is a ruling, not a
    # refactor.
    suppressed = set(copy_suppressed)
    if lineage_groups:
        groups_audit = []
        for i, group in enumerate(lineage_groups):
            suppressed.update(group.copies)
            groups_audit.append({
                "cluster": i,
                "payee": group.original,
                "eliminated": list(group.copies),
                "kind": group.kind,
                "evidence": group.evidence,
            })
        audit["lineage"] = {"groups": groups_audit}

    # One payer per model means exactly one: never none. Two tests that group
    # the same hotkeys can name different payees, and their exclusions add up
    # (7-8 Oct 2026: the lineage test seated uid72, the prediction test uid95,
    # and neither earned). Restore the senior member of any connected set
    # that would otherwise have no earner.
    restored = orphaned_payees(
        [(d.get("payee"), d.get("eliminated") or [])
         for d in ((one_payer_stats or {}).get("group_detail") or [])]
        + [(g.original, list(g.copies)) for g in (lineage_groups or [])],
        suppressed,
        seniority=(one_payer_stats or {}).get("seniority") or {},
        preferred=[g.original for g in (lineage_groups or [])],
    )
    if restored:
        suppressed -= restored
        audit["payee_restored"] = sorted(restored)

    # A seat its holder cannot be paid for (deregistered, a second seat on a
    # coldkey, under the alpha hold, short of tenure, under the placement
    # floor) left the whole copy set unpaid: every day 9-15 Nov 2026 at least
    # one group's seat holder could not be paid while another member could
    # (MrCyRex, 13 Nov). From SN21_PAYABLE_SEAT_FROM the seat passes to the
    # most senior member that can be paid, in the precedence order in force.
    # Before that date the audit records who would take it, changing nothing.
    unpayable = cannot_be_paid(
        [m for d in ((one_payer_stats or {}).get("group_detail") or [])
         for m in [d.get("payee"), *(d.get("eliminated") or [])] if m]
        + [m for g in (lineage_groups or []) for m in [g.original, *g.copies]],
        placements, deregistered=deregistered, coldkey_dropped=coldkey_dropped,
        scored_days=scored_days, tenure_min=tenure_min, tenure_exempt=tenure_exempt,
        alpha_of=alpha_of, alpha_floor=alpha_floor,
        alpha_hold_enforced=alpha_hold_enforced)
    passed = payable_seats(
        [(d.get("payee"), d.get("eliminated") or [])
         for d in ((one_payer_stats or {}).get("group_detail") or [])]
        + [(g.original, list(g.copies)) for g in (lineage_groups or [])],
        suppressed, unpayable,
        seniority=(one_payer_stats or {}).get("seniority") or {},
        preferred=[g.original for g in (lineage_groups or [])],
    )
    audit["payable_seat"] = {"on": bool(payable_seat_on), "passed": passed}
    if payable_seat_on and passed:
        suppressed -= {p["to"] for p in passed}

    # One payer per model: the curve renormalises over genuine models only.
    if suppressed:
        placements = {hk: s for hk, s in placements.items()
                      if hk not in suppressed}
        audit["suppressed"] = sorted(suppressed)
        # The groups behind that list, so each excluded hotkey can be told
        # which submission is earning instead of it. A flat list of the
        # excluded names the accused and not the beneficiary, which reads as
        # an accusation rather than evidence.
        detail = (one_payer_stats or {}).get("group_detail")
        if detail:
            audit["one_payer_groups"] = detail

    # Earning-set tenure (hope.scoring.tenure): the curve pays only hotkeys
    # with >= tenure_min distinct scored days. Same limits as copy
    # suppression: standings untouched, promotion untouched, curve only.
    # Stand-down guard: if gating would empty the curve, gate nobody — a
    # young field must not zero the whole vector.
    if tenure_min > 0:
        short = short_tenure_hotkeys(
            scored_days, placements.keys(), tenure_min, tenure_exempt)
        # The count travels with the verdict. "Fewer than 7 scored days" left
        # a miner to work out their own total, and the obvious way to count it
        # — receipts they appear in — gives a DIFFERENT number, because one
        # receipt can carry entries settled on more than one date. Saying
        # "scored on 6 of the 7 days needed" answers the question and makes
        # the missing days obvious in the same breath.
        scored_for = {hk: scored_days.get(hk, 0) for hk in sorted(short)}
        if short and len(short) < len(placements):
            placements = {hk: s for hk, s in placements.items()
                          if hk not in short}
            audit["tenure_gated"] = {
                "min_days": tenure_min, "hotkeys": sorted(short),
                "scored_days": scored_for}
        elif short:
            audit["tenure_gated"] = {
                "min_days": tenure_min, "stood_down": True,
                "reason": "gating would empty the curve",
                "hotkeys": sorted(short), "scored_days": scored_for}

    # ---- Layer 4: the alpha hold (SN21_STAKING.md) ------------------------
    # An eligibility rule on PAYMENT, applied like tenure: before the curve,
    # so a hotkey under the day's hold is not seated and the next-ranked
    # eligible miner takes the seat — the paid set keeps its published size.
    # Standings and promotion untouched. `alpha_of` is the alpha held per
    # hotkey as read off the metagraph; None means the chain was not read and
    # the hold cannot be judged, which is recorded, never guessed. A hotkey
    # the map does not carry is kept (our silence, not their failure) and
    # named. The gate is computed even when not enforced, so the audit shows
    # who WOULD lose a seat before the switch is thrown; only when enforced
    # does anybody leave the curve. Stand-down guard as tenure: never empty
    # the curve.
    hold_state: dict = {"enforced": bool(alpha_hold_enforced),
                        "floor_alpha": float(alpha_floor),
                        "identities": len(alpha_of or {}), "applied": False,
                        "below_floor": 0, "excluded": 0, "unreadable_kept": 0,
                        "reason": None}
    if alpha_of is None:
        hold_state["reason"] = "no alpha identities read — hold not applied"
    elif alpha_floor <= 0:
        hold_state["reason"] = "floor is zero — nothing to enforce"
    else:
        below: dict[str, float] = {}
        unreadable: list[str] = []
        for hk in placements:
            raw = alpha_of.get(hk)
            try:
                held = None if raw is None else float(raw)
            except (TypeError, ValueError):
                held = None
            if held is None:
                unreadable.append(hk)
            elif held < alpha_floor:
                below[hk] = round(held, 4)
        excluded: list[str] = []
        if alpha_hold_enforced and below:
            if len(below) < len(placements):
                placements = {hk: s for hk, s in placements.items()
                              if hk not in below}
                excluded = sorted(below)
                hold_state["applied"] = True
            else:
                hold_state["reason"] = "gating would empty the curve"
        hold_state.update({"below_floor": len(below), "excluded": len(excluded),
                           "unreadable_kept": len(unreadable)})
        audit["alpha_hold"] = {
            "floor_alpha": float(alpha_floor),
            "enforced": bool(alpha_hold_enforced),
            "below_floor": below,
            "excluded": excluded,
            "unreadable_kept": sorted(unreadable),
            **({"stood_down": True} if hold_state["reason"] else {}),
        }

    if lineage_audit:
        audit.setdefault("lineage", {})["pairwise"] = dict(lineage_audit)

    # ---- every documented control states its status, every day ------------
    # The detail blocks above are written only when a control has something to
    # SAY. That makes silence ambiguous three different ways — the control was
    # off, or it ran and found nothing, or it could not run at all — and all
    # three published an identical record, while meaning very different things
    # about who was paid.
    #
    # SN21_REWARDS.md and SN21_THREAT_MODEL.md name these controls to miners,
    # so "did it run today" has to be answerable from the published document
    # rather than from our logs. This block is that answer, and it is present
    # whether or not anything was suppressed.
    #
    # `None` means the caller did not tell us — recorded as unknown rather
    # than guessed, because a status we invented is worse than one we admit
    # we do not have.
    audit["policies"] = {
        "coldkey_cap": coldkey_state,
        # `fingerprints` is the input, `suppressed` the verdict. Publishing
        # only the verdict makes "nobody copied anything today" and "the
        # detector had no receipts to read" the same statement.
        "one_payer": {
            "enabled": one_payer_on,
            "suppressed": len(suppressed),
            "fingerprints": (one_payer_stats or {}).get("fingerprints_today"),
            "days_indexed": (one_payer_stats or {}).get("days_indexed"),
            "groups": (one_payer_stats or {}).get("groups"),
            "reason": (one_payer_stats or {}).get("reason"),
            # Which day's receipt the verdict was read from: the day's own,
            # or the most recent one before it when the day has none.
            "receipt_day": (one_payer_stats or {}).get("receipt_day"),
            # The two exact tests report separately. Byte-identical predictions
            # and identical point estimates are different claims about a miner,
            # and a single merged count cannot be checked against either.
            "point_estimates": {
                "enabled": (one_payer_stats or {}).get("point_estimates_on"),
                "fingerprints": (one_payer_stats or {}).get(
                    "point_fingerprints_today"),
            },
            # Who keeps a group's seat: "receipt_order" (the first receipt
            # day, any model) or, from SN21_MODEL_SENIORITY_FROM,
            # "model_line" with each grouped hotkey's line start and first
            # receipt day, so the payee can be recomputed.
            "precedence": (one_payer_stats or {}).get("precedence")
            or {"rule": "receipt_order"},
        },
        "lineage": {
            "configured": lineage_on,
            "groups": len(lineage_groups or []),
            "pairs_examined": len(lineage_audit or {}),
            # Which calibration produced the grouping, and whether the
            # published reference exemption was actually in force when it did.
            "params_version": (lineage_audit or {}).get("params_version"),
            "exemption_configured": (lineage_audit or {}).get(
                "exemption_configured"),
            "receipt_day": (lineage_audit or {}).get("receipt_day"),
            "exempt_groups": len((lineage_audit or {}).get("exempt_groups")
                                 or []),
            # Which rows the four signals read, how many hotkeys had any, and
            # the digest each was compared under. Without these the grouping
            # cannot be redone by hand from the receipt, and a control nobody
            # can recompute is an accusation rather than evidence.
            "rows": (lineage_audit or {}).get("rows"),
            "comparable_hotkeys": (lineage_audit or {}).get(
                "comparable_hotkeys"),
            "current_model": (lineage_audit or {}).get("current_model"),
        },
        # The standing method in force (rule amendment 2026-09-04): mode,
        # half-life, prior mass, window — so a reader of the audit knows which
        # published rule produced today's ranks.
        "standing_method": dict(standing_method) if standing_method else method_params(),
        "tenure": {
            "enabled": tenure_min > 0,
            "min_days": tenure_min,
            "gated": len(audit.get("tenure_gated", {}).get("hotkeys", [])),
            "stood_down": bool(audit.get("tenure_gated", {}).get("stood_down")),
        },
        # The placement floor is a control like the others: it decides who
        # can hold a standing at all, so its bar and how many it held out
        # are stated every day, not only when somebody asks.
        "placement_floor": {
            "floor": PLACEMENT_FLOOR_PREDICTIONS,
            "below": len(below_floor),
        },
        "alpha_hold": hold_state,
        "registration": {"applied": bool(coldkey_of),
                         "excluded": len(deregistered)},
    }

    gated = bool(min_daily_episodes) and day_episode_volume < min_daily_episodes
    weights = {} if gated else curve_weights(placements, curve_params)

    if weights and participation:
        # Unknown hotkey -> 1.0: a miner we have no coverage record for has not
        # been observed missing, and absence of a measurement must not cost
        # anyone their earnings.
        weights = {hk: w * participation.get(hk, 1.0) for hk, w in weights.items()}
        total = sum(weights.values())
        weights = ({hk: w / total for hk, w in weights.items()} if total > 0
                   else dict.fromkeys(weights, 0.0))
    return DailyAllocation(
        day=day,
        gated=gated,
        day_episode_volume=day_episode_volume,
        # Standing preserved, weight 0 — a suppressed hotkey stays visible
        # with the score it earned. Removing it would make a payment decision
        # look like a scoring one.
        standings=all_standings,
        weights=weights,
        collapse_audit=audit,
        earning_set_size=sum(1 for w in weights.values() if w > 0),
        promotion=promotion,
        evicted=tuple(sorted(evicted)),
    )


def allocation_from_ledger(
    root: str,
    day: date,
    day_episode_volume: int,
    min_daily_episodes: int | None = None,
    curve_params: CurveParams = CurveParams(),
    promotion_params: PromotionParams = PromotionParams(),
    environ=os.environ,
    coldkey_of: Mapping[str, str] | None = None,
    commit_block: Mapping[str, int] | None = None,
    alpha_of: Mapping[str, float] | None = None,
    alpha_floor: float = 0.0,
    persist: bool = True,
) -> DailyAllocation:
    """Load ledger + promotion state, compute, persist state + log events.

    `persist=False` is the dry-run form: everything is computed exactly as
    it would be, and nothing is written — no promotion state, no promotion
    or vacate events. Used by the standing preview to run the announced
    rule beside the rule in force on a real day.

    The one impure entrypoint: everything it does beyond
    compute_daily_allocation is ledger I/O. Promotion state is persisted
    every call (last_observed advances even on uneventful days — the [D8]
    consecutive-day rule depends on it); events append to the audit log.

    Liveness enforcement is applied here and ONLY when
    SN21_CHRONIC_FAILURE_POLICY is on. With the flag off the state machine
    still runs and still records (daily_loop step 1c) — the evidence base
    accumulates from day one — but the weight vector is byte-identical to
    what it would have been, because eviction retracts a promise the spec
    has already published and must not reach miners before the amendment.
    """
    if min_daily_episodes is None:
        min_daily_episodes = d3_min_daily_episodes(environ)
    # Champion margin under the published standing method: an absolute lead
    # when SN21_PROMOTION_MARGIN_ABS is set (the relative-standing rule),
    # else the 5% relative test. Only the default params are overridden;
    # an explicit caller keeps what it passed.
    _abs = promotion_margin_abs(environ, day)
    if _abs is not None and promotion_params == PromotionParams():
        promotion_params = PromotionParams(margin_abs=_abs)
    # The curve pays the top twenty by standing with the published shares in
    # every mode: the score threshold follows the standing method (0.0 for
    # the absolute standing, not applied for the relative one) and the tail
    # is the one in force on `day` (SN21_CURVE_TAIL_DECAY from its effective
    # date; the published 0.5 before it). Only the default params are
    # overridden; an explicit caller keeps what it passed.
    if curve_params == CurveParams():
        curve_params = curve_params_in_force(environ, day)
    # Standing entries by the published method (hope.scoring.standing_method):
    # the ledger's absolute scores, or receipt-derived scores relative to the
    # field on the same episode when SN21_STANDING_MODE=episode_relative.
    # Under the prediction-day basis (rule amendment 2026-09-14) the executor's
    # model_since map (which model each hotkey runs, since when) feeds the
    # previous-model discount, and what the loader did is published with the
    # method parameters so the day is recomputable from the audit.
    # The copy sets come first: under the prediction-day rule the field mean
    # averages one hotkey per copy group, so the entries load needs to know
    # who the copies are. Both detectors read receipts, not standings.
    copy_suppressed: frozenset = frozenset()
    one_payer_stats: dict = {}
    if one_payer_enabled(environ):
        copy_suppressed = one_payer_suppression_subprocess(
            root, day, environ, stats=one_payer_stats)
        logger.info(
            "[one-payer] %d fingerprint(s) for %s across %d indexed day(s); "
            "%d group(s), %d hotkey(s) suppressed",
            one_payer_stats.get("fingerprints_today", 0), day,
            one_payer_stats.get("days_indexed", 0),
            one_payer_stats.get("groups", 0), len(copy_suppressed))

    first_receipt: dict = {}
    overlap: dict = {}
    lineage_groups, lineage_audit = lineage_from_receipts(
        root, day, environ, first_seen_days=first_receipt, overlap=overlap)
    for hk, seen in ((one_payer_stats or {}).get("seniority") or {}).items():
        if isinstance(seen, str) and (hk not in first_receipt or seen < first_receipt[hk]):
            first_receipt[hk] = seen
    lineage_groups, _reranked, _line_key = rank_by_model_line(
        root, day, environ, one_payer_stats, lineage_groups, first_receipt,
        persist=persist, lineage_audit=lineage_audit)
    if _reranked is not None:
        copy_suppressed = _reranked
    if lineage_groups:
        logger.info("[lineage] %d group(s) collapsed under params@%s",
                    len(lineage_groups), lineage_audit.get("params_version"))

    _standing_stats: dict = {}
    _model_since: dict = {}
    _field_exclude: frozenset = frozenset()
    _epoch_rule = model_epoch_in_force(environ, day) or prediction_basis_in_force(environ, day)
    if _epoch_rule:
        from hope.scoring.model_epoch import load_model_since
        _model_since = load_model_since(root)
        _field_exclude = frozenset(copy_suppressed) | frozenset(
            hk for g in (lineage_groups or []) for hk in g.copies)
    entries = load_standing_entries(root, day, environ,
                                    model_since=(_model_since or None),
                                    stats=_standing_stats,
                                    field_exclude=(_field_exclude or None))
    _standing_method = dict(method_params(environ, day))
    if _epoch_rule:
        _standing_method["model_since"] = {
            hk: d.isoformat() for hk, d in sorted(_model_since.items())}
        _standing_method["previous_model"] = _standing_stats.get("previous_model")
        _standing_method["field_excluded_copies"] = len(_field_exclude)
    state = standing_ledger.load_promotion_state(root)

    evicted: frozenset = frozenset()
    if chronic_failure_policy_enabled(environ):
        evicted = enforced_evictions(standing_ledger.load_eviction_states(root), day, environ)
        if state.champion is not None and state.champion in evicted:
            # Force-vacate: omission alone would leave a crashing incumbent
            # seated for the full [D8] hold (champion_promotion.vacate_seat).
            vac = vacate_seat(state, day, "chronic_failure_eviction")
            state = vac.state
            if vac.event and persist:
                standing_ledger.append_promotion_event(root, vac.event)
    # A model removed for running unchanged for 40 days earns nothing from its
    # removal day, like an evicted one: standings untouched, no seat (Sir Rob,
    # KzoNlmEF, 2 Nov 2026). Empty until SN21_UNCHANGED_REMOVAL_FROM is set.
    from hope.backtest.unchanged_models import removed_hotkeys
    removed = removed_hotkeys(root, day)
    if removed:
        evicted = evicted | removed
        if state.champion is not None and state.champion in removed:
            vac = vacate_seat(state, day, "unchanged_model_removed")
            state = vac.state
            if vac.event and persist:
                standing_ledger.append_promotion_event(root, vac.event)
    # A hotkey its owner stopped (sn21-model:v1:stop) earns nothing and holds
    # no seat while stopped, the same way; its standings are untouched.
    from hope.backtest.miner_stops import stopped_hotkeys
    stopped = stopped_hotkeys(root, day, environ)
    if stopped:
        evicted = evicted | stopped
        if state.champion is not None and state.champion in stopped:
            vac = vacate_seat(state, day, "stopped_by_miner")
            state = vac.state
            if vac.event and persist:
                standing_ledger.append_promotion_event(root, vac.event)

    tenure_min = tenure_min_days(environ) if tenure_gate_enabled(environ) else 0
    _house = chronic_failure.house_hotkey_from(environ)
    tenure_exempt = frozenset({_house}) if _house else frozenset()
    if tenure_min:
        logger.info("[tenure] earning-set gate active: min %d scored days",
                    tenure_min)

    participation: dict = {}
    if participation_gate_enabled(environ):
        participation = participation_multipliers(root, day, environ)
        thin = sorted(hk for hk, m in participation.items() if m < 1.0)
        if thin:
            logger.info("[participation] %d hotkey(s) below the coverage floor: %s",
                        len(thin), ", ".join(thin[:10]))

    # Layer 2 runs off the published receipts, so its verdicts are
    # recomputable by anyone holding them. Empty unless the parameters have
    # been calibrated and set.
    alloc = compute_daily_allocation(
        entries, day, day_episode_volume, state,
        min_daily_episodes=min_daily_episodes,
        curve_params=curve_params,
        promotion_params=promotion_params,
        evicted=evicted,
        copy_suppressed=copy_suppressed,
        participation=participation,
        coldkey_of=coldkey_of,
        commit_block=commit_block,
        lineage_groups=lineage_groups,
        lineage_audit=lineage_audit,
        tenure_min=tenure_min,
        tenure_exempt=tenure_exempt,
        alpha_of=alpha_of,
        alpha_floor=alpha_floor,
        alpha_hold_enforced=_alpha_hold_enforced(environ),
        payable_seat_on=payable_seat_switch_on(environ, day),
        # Read from the environment HERE, where the switches actually live, so
        # the published status is what the run was configured with rather than
        # something inferred from an empty result. "Suppressed nobody" and
        # "was switched off" are different facts and must not share a record.
        one_payer_on=one_payer_enabled(environ),
        one_payer_stats=one_payer_stats,
        lineage_on=lineage_params_from_env(environ).configured(),
        standing_method=_standing_method,
    )

    # BLAST RADIUS, declared not patched: with the flag on, evicting every
    # placement-eligible model empties the whole weight vector. On this
    # subnet today that is one model (reference-v1, ours), so a single
    # eviction stops all weight movement. Whether that is acceptable is a
    # GOVERNANCE call — a floor that keeps a non-running model earning is
    # exactly the punishment-free promise the amendment retracts — so the
    # behaviour is left alone and made LOUD instead. The counterfactual is
    # computed only on the empty-vector path, and only to prove enforcement
    # (rather than a thin field) is the cause.
    # Absolute accuracy beside the relative standing (see DailyAllocation).
    _absolute = absolute_standings(root, day, environ)
    # Below-floor rows carry their accuracy so far beside the evidence count,
    # so the board shows a number the miner recognises rather than a zero.
    _placement = dict(alloc.collapse_audit.get("placement") or {})
    _placement["below"] = {
        hk: {**dict(info or {}), "absolute": _absolute.get(hk)}
        for hk, info in (_placement.get("below") or {}).items()}
    alloc = dataclasses.replace(
        alloc,
        standings_absolute={hk: _absolute[hk] for hk in alloc.standings if hk in _absolute},
        collapse_audit={**alloc.collapse_audit,
                        "standings": standings_block(alloc.standings, _absolute),
                        "placement": _placement,
                        **_exact_overlap_block(overlap, alloc.weights)},
    )
    if evicted and not alloc.gated and alloc.earning_set_size == 0:
        counterfactual = compute_daily_allocation(
            entries, day, day_episode_volume, state,
            min_daily_episodes=min_daily_episodes,
            curve_params=curve_params,
            promotion_params=promotion_params,
            evicted=frozenset(),
        )
        if counterfactual.earning_set_size > 0:
            alloc = replace(alloc, enforcement_emptied_earning_set=True)
            logger.warning(
                "REFUSING NOTHING, BUT SAY IT LOUD: %s=on emptied the entire "
                "earning set on %s. Evicted %s; without enforcement %d model(s) "
                "would have earned (%s). No model is weighted today, so the "
                "runner will retain the previous epoch vector and no weight "
                "moves at all. This is the declared blast radius of enabling "
                "the chronic-failure policy on a subnet with this few "
                "placement-eligible models — not a bug to route around.",
                chronic_failure.FLAG_ENV, day, list(alloc.evicted),
                counterfactual.earning_set_size,
                sorted(counterfactual.weights),
            )

    if alloc.promotion is not None and persist:
        standing_ledger.save_promotion_state(root, alloc.promotion.state)
        if alloc.promotion.event:
            standing_ledger.append_promotion_event(root, alloc.promotion.event)
    return alloc


def pairs_for_uids(
    weights: dict,
    uid_by_hotkey: dict,
    allowed_uids: set | None = None,
) -> list:
    """(uid, weight) pairs for the runner — allowlist-aware and pure.

    Audit 2026-07-29: the runner's daily block built pairs from the raw
    uid_by_hotkey map, silently bypassing SN21_WEIGHT_ALLOWLIST_UIDS.
    ``allowed_uids=None`` means no restriction; a set (even empty)
    restricts exactly. Deterministic order (hotkey asc) for stable
    vectors; zero/negative weights and unmapped hotkeys drop.
    """
    pairs = []
    for hk in sorted(weights):
        w = weights[hk]
        if w is None or w <= 0:
            continue
        uid = uid_by_hotkey.get(hk)
        if uid is None:
            continue
        if allowed_uids is not None and uid not in allowed_uids:
            continue
        pairs.append((uid, float(w)))
    return pairs


def _fingerprint_index_dir(root: str) -> str:
    return os.path.join(root, "fingerprints")


def _load_day_fingerprints(root: str, day_name: str, kind: str = "exact") -> dict | None:
    """{hotkey: fingerprint} for one settle day — from the index if present.

    The index file is a few KB; the receipt it derives from can carry tens
    of thousands of entries. Reading receipts every day made the one-payer
    check cost ~1GB of transient memory and OOM-killed the 2G executor pod
    (kill loops on 26 and 27 Aug). Missing or unreadable index → derive from
    the receipt once and persist, so the heavy path runs at most once per
    day ever. None → no usable source; the caller skips the day.

    `kind` selects which fingerprint: "exact" over the whole prediction, or
    "point" over the point estimates alone. They are cached in SEPARATE index
    files so that adding the second one neither rewrites nor invalidates the
    indexes already on disk — an existing day keeps serving its exact
    fingerprints from cache and pays the receipt read only for the new kind,
    once, ever.
    """
    suffix = "" if kind == "exact" else f".{kind}"
    ipath = os.path.join(_fingerprint_index_dir(root), f"{day_name}{suffix}.json")
    try:
        with open(ipath) as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            return loaded
    except (OSError, ValueError):
        pass
    rpath = os.path.join(root, "receipts", f"{day_name}.json")
    try:
        with ledger_files.open_text(rpath) as f:
            envelope = json.load(f)
    except (OSError, ValueError):
        return None
    entries = (envelope.get("document") or {}).get("metrics", {}).get("entries", [])
    prints = (fingerprints_from_receipt(entries) if kind == "exact"
              else point_fingerprints_from_receipt(entries))
    try:
        os.makedirs(_fingerprint_index_dir(root), exist_ok=True)
        tmp = ipath + ".tmp"
        with open(tmp, "w") as f:
            json.dump(prints, f)
        os.replace(tmp, ipath)
    except OSError:
        pass    # index is an optimisation; the derived prints still serve
    return prints


def ensure_fingerprint_indexes(root: str, up_to_day=None) -> int:
    """Backfill fingerprint indexes for every receipt day lacking one.

    Loads receipts ONE AT A TIME and frees each before the next — call this
    while the process is still light (early in the pipeline), so the one-off
    heavy pass never lands on top of settle's peak. Returns how many were
    built; 0 on a warm ledger, making it free to call daily.
    """
    rdir = os.path.join(root, "receipts")
    if not os.path.isdir(rdir):
        return 0
    built = 0
    for name in sorted(ledger_files.listdir(rdir)):
        if not name.endswith(".json") or name.startswith("_"):
            continue
        day_name = name[:-5]
        if up_to_day is not None and day_name > str(up_to_day):
            continue
        ipath = os.path.join(_fingerprint_index_dir(root), name)
        if os.path.exists(ipath):
            continue
        if _load_day_fingerprints(root, day_name) is not None:
            built += 1
    return built


def one_payer_suppression_subprocess(
    root: str, day: date, environ, timeout_s: int = 600,
    stats: dict | None = None,
) -> frozenset:
    """one_payer_suppression_from_receipts behind a process boundary.

    Fingerprinting a ledger of receipts means json-loading documents with
    tens of thousands of entries; the transient allocation on top of a
    settle process already holding the day's ledger OOM-killed the 2G pod
    three times on 2026-08-26 — a kill loop, because the day had no run
    record yet. The subprocess caps the blast radius the same way the
    collector's batches do: the child pays the memory bill and dies alone.

    Fails EMPTY on any child failure — same direction as the in-process
    reader: missing evidence never suppresses anybody.
    """
    import subprocess
    import sys
    payload = json.dumps({
        "root": root, "day": str(day),
        "env": {k: v for k, v in dict(environ).items()
                if k.startswith(("SN21_", "HOPE_"))},
    })
    # The child reports what it READ as well as what it decided, so an empty
    # verdict can be told apart from an empty ledger on the other side of the
    # process boundary.
    child = (
        "import json, sys, os\n"
        "from datetime import date\n"
        "spec = json.loads(sys.stdin.read())\n"
        "os.environ.update(spec['env'])\n"
        "from hope.validator.daily_stream_weights import "
        "one_payer_suppression_from_receipts\n"
        "st = {}\n"
        "out = one_payer_suppression_from_receipts(\n"
        "    spec['root'], date.fromisoformat(spec['day']), os.environ, st)\n"
        "print(json.dumps({'suppressed': sorted(out), 'stats': st}))\n"
    )
    if stats is not None:
        stats.update({"ran": False, "reason": None})
    try:
        proc = subprocess.run(
            [sys.executable, "-c", child], input=payload,
            capture_output=True, text=True, timeout=timeout_s, check=False)
        if proc.returncode != 0:
            logger.warning(
                "one-payer child exited %d — suppressing NOBODY for %s "
                "(stderr tail: %s)", proc.returncode, day,
                (proc.stderr or "")[-200:])
            if stats is not None:
                stats["reason"] = f"child exited {proc.returncode}"
            return frozenset()
        parsed = json.loads(proc.stdout.strip() or "{}")
        if stats is not None:
            stats.update(parsed.get("stats") or {})
            stats["ran"] = True
        return frozenset(parsed.get("suppressed") or [])
    except Exception as exc:
        logger.exception(
            "one-payer subprocess failed — suppressing NOBODY for %s", day)
        if stats is not None:
            stats["reason"] = f"{type(exc).__name__}: {exc}"
        return frozenset()


# How far back a receipt may stand in for a day that has none of its own.
# A day gets no receipt when every outcome that settled on it was scored by
# a later run (the rows travel in that run's receipt). The copy verdicts are
# about the models, which do not change because a receipt is dated a day
# later — but a week-old receipt would be describing models that may have
# been replaced since, so the stand-in is bounded.
RECEIPT_STAND_IN_MAX_DAYS = 3


def receipt_stand_in_day(history, day: date) -> str | None:
    """The most recent receipt day before `day`, within the bound, or None.

    `history` is a sequence of (day_name, ...) pairs in ascending day order,
    as the receipt readers already hold it.
    """
    candidates = [d for d, *_ in history if d < str(day)]
    if not candidates:
        return None
    latest = max(candidates)
    try:
        age = (day - date.fromisoformat(latest)).days
    except ValueError:
        return None
    return latest if age <= RECEIPT_STAND_IN_MAX_DAYS else None


def one_payer_suppression_from_receipts(root: str, day: date, environ,
                                        stats: dict | None = None) -> frozenset:
    """The one-payer exclusion set for `day`, derived from published receipts.

    Behaviour-only, deliberately. Same-digest copies produce identical
    predictions once they are scored, and only scored models can earn — so
    for PAYMENT purposes the fingerprint detector subsumes the digest one,
    and this needs nothing but the ledger the loop already owns. (Digest
    collisions still matter earlier, at intake, where the registry-side
    report is built with chain access.)

    Exemptions available here: the house hotkey (SN21_HOUSE_HOTKEY) — a
    group containing the house model IS the reference behaviour that day,
    which exempts reference-runners before the reference image has ever
    been pushed digest-pinned. The digest list (SN21_COPY_EXEMPT_DIGESTS)
    additionally applies wherever active digests are known.

    Fails EMPTY, never loud: an unreadable receipt history must not zero
    anybody's weight. Missing evidence is a reason to not suppress, not a
    reason to suppress.
    """
    # Why the counts are reported and not just the verdict: every early return
    # below is an empty set, and an empty set is also the honest answer on a
    # day with no copies. Without the inputs, "no duplicates in the field" and
    # "no receipts to read" are the same published record — and the second is
    # a broken control wearing the first one's clothes.
    if stats is not None:
        stats.update({"receipts_dir": False, "days_indexed": 0,
                      "fingerprints_today": 0, "groups": 0})
    try:
        receipt_dir_path = os.path.join(root, "receipts")
        if not os.path.isdir(receipt_dir_path):
            return frozenset()
        if stats is not None:
            stats["receipts_dir"] = True
        days = sorted(
            name[:-5] for name in ledger_files.listdir(receipt_dir_path)
            if name.endswith(".json") and not name.startswith("_")
        )
        # Two exact tests, run the same way over the same history.
        #
        #   exact  the whole prediction object, byte for byte.
        #   point  the point estimates alone, so that jittering an interval
        #          bound — the cheapest evasion there is, and the one seen in
        #          production — no longer buys a second seat.
        #
        # Both are exact: no tolerance, no parameters. Their groups are unioned
        # because either is sufficient evidence on its own, and a hotkey caught
        # by both must not be counted twice.
        kinds = ("exact", "point") if point_fingerprints_enabled(environ) else ("exact",)
        history_days: dict[str, list] = {"exact": [], "point": []}
        today: dict[str, dict] = {"exact": {}, "point": {}}
        for day_name in days:
            if day_name > str(day):
                continue
            for kind in kinds:
                prints = _load_day_fingerprints(root, day_name, kind)
                if prints is None:
                    continue
                history_days[kind].append((day_name, prints))
                if day_name == str(day):
                    today[kind] = prints

        # A day with no receipt of its own — every outcome that settled on it
        # was scored by a later run and travels in that run's receipt — has
        # no fingerprints "today", and this used to suppress nobody: a vector
        # published on such a day paid every copy the day before had
        # excluded. The verdict is about the MODELS, which did not change
        # overnight, so the most recent receipt before the day stands in,
        # and the audit names which day's receipt the verdict came from.
        receipt_day = str(day)
        if not today["exact"] and not today["point"]:
            fallback = receipt_stand_in_day(history_days["exact"], day)
            if fallback is not None:
                receipt_day = fallback
                for kind in kinds:
                    today[kind] = dict(next(
                        (p for d_, p in history_days[kind] if d_ == fallback), {}))
        if stats is not None:
            stats["days_indexed"] = len(history_days["exact"])
            stats["fingerprints_today"] = len(today["exact"])
            stats["point_estimates_on"] = "point" in kinds
            stats["point_fingerprints_today"] = len(today["point"])
            stats["receipt_day"] = receipt_day

        if not today["exact"] and not today["point"]:
            return frozenset()

        # Behaviour seniority: the first receipt day each hotkey appears in,
        # the same order the lineage test uses (lineage_from_receipts). It
        # breaks the tie the fingerprint history cannot: a day's fingerprint
        # covers that day's basket, so every member of a group first produces
        # it on the same day, and before 2026-10-09 the tie fell through to
        # the hotkey string. That named a later hotkey payee here while the
        # lineage test named the earlier one, and the two exclusions together
        # left the model with no seat (uid72/uid95, 7-8 Oct 2026).
        seniority: dict = {}
        for kind in kinds:
            for day_name, prints in history_days[kind]:
                for hotkey in prints:
                    if hotkey not in seniority or day_name < seniority[hotkey]:
                        seniority[hotkey] = day_name

        groups = []
        for kind in kinds:
            if not today[kind]:
                continue
            history = first_seen_fingerprints(history_days[kind])
            groups.extend(prediction_collisions(today[kind], precedence=seniority,
                                                history=history))
        if stats is not None:
            stats["seniority"] = {hk: seniority[hk] for g in groups
                                  for hk in (g.original, *g.copies) if hk in seniority}

        # Behavioural grouping is NOT done here. It lives in
        # lineage_from_receipts, which uses the four-signal test and publishes
        # its working. This path keeps the exact-fingerprint detector only:
        # byte-identical predictions are the cheapest, clearest evidence there
        # is, and unlike the behavioural test it needs no calibration — so it
        # is the one thing protecting the stream before parameters are set. It
        # is deliberately NOT the real control.
        if stats is not None:
            stats["groups"] = len(groups)
            # WHO the model is already earning under. Without this the row
            # said "this model is already earning under an earlier
            # submission" and named nobody, which is an assertion a miner
            # cannot check and can only deny. The group is already computed
            # here; only the naming was missing.
            stats["group_detail"] = [
                {"payee": g.original, "eliminated": list(g.copies),
                 "kind": g.kind, "evidence": g.evidence}
                for g in groups
            ]

        if not groups:
            return frozenset()

        return frozenset(suppressed_copies(
            DuplicationReport(groups=groups),
            exempt_hotkeys=copy_exempt_hotkeys(environ),
        ))
    except Exception:
        logger.exception(
            "one-payer suppression failed — suppressing NOBODY for %s", day)
        return frozenset()


def _short_digest(value) -> str:
    """A digest in the form the receipt publishes: 16 hex characters.

    The receipt carries a short digest and the model map a full one, so
    neither side can be compared as-is.
    """
    text = str(value or "").strip()
    if ":" in text:
        text = text.rsplit(":", 1)[1]
    return text[:16].lower()


def predictions_from_receipt(entries, current_digest=None) -> dict:
    """{miner: {episode: {horizon: prediction}}} from the receipt entries.

    With `current_digest` ({hotkey: digest}) only rows a hotkey produced
    under the model it is running NOW are returned. A hotkey with no known
    current digest, or none of whose rows came from it, returns no rows.

    WHY THE ROWS ARE NARROWED (2026-09-21)

        A hotkey that stopped running still has settled rows landing for
        weeks. Its only overlap with everyone else is that one old basket,
        and on a basket where many models agree it correlates 1.0 with all
        of them — so it joins every lineage it touches, and being similar
        to everyone makes it the MEDOID, which then decides the group. On
        2026-09-21 one such hotkey merged sixteen models that correlate
        about 0.71 on current rows, and the day's highest standing earned
        nothing. Comparing models on the rows they produce now is what the
        published rule already promises: the exclusion "lapses the moment
        the hotkey runs a model of its own" (SN21_REWARDS.md), and
        precedence follows "the earliest commitment that actually produced
        the behaviour in question" (SN21_THREAT_MODEL.md §1.7).

    WHY AN UNKNOWN DIGEST CONTRIBUTES NOTHING

        The discount fails OPEN on an unknown boundary because the question
        there is "should this evidence shrink?". Here the question is
        "should this hotkey lose its earnings to another?", and the
        protective direction is the opposite: a hotkey is never suppressed
        on behaviour we cannot tie to the model it runs today. The exact
        tests — byte-identical predictions and matching point estimates —
        are untouched and still read every row.
    """
    out: dict = {}
    for entry in entries or []:
        miner = entry.get("miner")
        prediction = entry.get("prediction")
        if not miner or prediction is None:
            continue
        if current_digest is not None:
            want = _short_digest(current_digest.get(miner))
            if not want or _short_digest(entry.get("model")) != want:
                continue
        (out.setdefault(miner, {})
            .setdefault(str(entry.get("episode_id")), {})
            [str(entry.get("horizon_days"))]) = prediction
    return out


def actuals_from_receipt(outcomes) -> dict:
    """{(episode, horizon, metric): actual} — the scale behind each distance.

    The receipt already publishes every settled actual it scored against, so a
    grouping computed here can be recomputed by anyone holding the same
    document. That is what makes a suppression contestable instead of merely
    announced.
    """
    metrics = ("cost_delta_pct", "conversions_delta_pct", "efficiency_delta_pct")
    out: dict = {}
    for row in outcomes or []:
        episode = str(row.get("episode_id"))
        horizon = str(row.get("horizon_days"))
        for metric in metrics:
            value = row.get(metric)
            if isinstance(value, (int, float)):
                out[(episode, horizon, metric)] = float(value)
    return out


PARTICIPATION_ENABLED_ENV = "SN21_PARTICIPATION_GATE"
PARTICIPATION_WINDOW_DAYS = 7


def participation_gate_enabled(environ) -> bool:
    """Off by default. The gate changes who is paid, so it goes live when the
    coverage floor has been published to miners — not when the code lands."""
    return (environ.get(PARTICIPATION_ENABLED_ENV) or "").strip().lower() in (
        "1", "true", "yes", "on")


def participation_multipliers(
    root: str,
    day: date,
    environ,
    window_days: int = PARTICIPATION_WINDOW_DAYS,
) -> dict:
    """hotkey -> weight multiplier from recent bundle coverage.

    Reads the shadow ledger's own `episodes_in` / `predictions_out` records, so
    it needs no new plumbing and no new source of truth.

    A day the SUBNET did not run is dropped entirely — it neither rewards nor
    punishes, and it does not break a run of misses. On 2026-08-03 a worker
    died, no bundle shipped, and a naive gate would have marked every hotkey
    absent for OUR failure and propagated that to five mirroring validators
    within the hour. `day_verdict` already encodes this; the caller must supply
    an honest `subnet_ran`.
    """
    from datetime import timedelta

    from hope.backtest import shadow
    from hope.scoring import participation as P

    params = P.params_from_env(environ)
    days = [(day - timedelta(days=n)).isoformat()
            for n in range(window_days - 1, -1, -1)]   # chronological

    verdicts: dict = {}
    for d in days:
        ran = shadow.subnet_ran(root, d)
        coverage = shadow.day_coverage(root, d) if ran else {}
        if not ran:
            # Nothing to record: a day we did not ship tells us nothing about
            # anyone, so it is not appended for ANY hotkey.
            continue
        for hotkey, (episodes_in, predictions_out) in coverage.items():
            verdicts.setdefault(hotkey, []).append(
                P.day_verdict(episodes_in, predictions_out, True, params))

    return {hk: P.bridge_multiplier(v, params) for hk, v in verdicts.items()}


# ---------------------------------------------------------------------------
# Lineage parameters as published configuration.
#
# Every value is unset by default and `configured()` is False until ALL of them
# are supplied, which keeps the collapse OFF rather than running on numbers
# nobody calibrated. The ruling is explicit that these come from the operator's
# own red team against known copies and known-independent models, never from a
# participant's proposal — however well argued, and this one was.

LINEAGE_ENV = {
    "corr_min": "SN21_LINEAGE_CORR_MIN",
    "sign_agree_min": "SN21_LINEAGE_SIGN_MIN",
    "distance_max": "SN21_LINEAGE_DISTANCE_MAX",
    "disagree_max": "SN21_LINEAGE_DISAGREE_MAX",
}
LINEAGE_DELTA_ENV = "SN21_LINEAGE_DISAGREE_DELTA"
LINEAGE_VERSION_ENV = "SN21_LINEAGE_PARAMS_VERSION"


def lineage_params_from_env(environ) -> LineageParams:
    """Unset or malformed leaves the field None, which leaves the whole control
    off. A deploy typo must never quietly decide who is paid."""
    values: dict = {}
    for field_name, key in LINEAGE_ENV.items():
        raw = (environ.get(key) or "").strip()
        if not raw:
            continue
        try:
            values[field_name] = float(raw)
        except ValueError:
            logger.warning("%s=%r is not a number — lineage collapse stays OFF",
                           key, raw)
            return LineageParams()
    delta_raw = (environ.get(LINEAGE_DELTA_ENV) or "").strip()
    if delta_raw:
        try:
            values["disagree_delta"] = float(delta_raw)
        except ValueError:
            logger.warning("%s=%r is not a number — using the default delta",
                           LINEAGE_DELTA_ENV, delta_raw)
    values["version"] = (environ.get(LINEAGE_VERSION_ENV) or "unset").strip() or "unset"
    return LineageParams(**values)


def copy_exempt_hotkeys(environ) -> frozenset:
    """Hotkeys that never condemn a copy group, from both configured sources.

    The house hotkey runs the reference model, so a group containing it IS
    the reference behaviour that day. The explicit list covers a reference
    run by anyone else, and is the only lever available before a house model
    exists on chain.

    Deliberately shared by the exact-fingerprint path and the lineage path.
    They used to derive this separately — in practice only one of them did,
    so switching the other on would have suppressed reference runners while
    the published rules promised they were exempt.
    """
    house = chronic_failure.house_hotkey_from(environ)
    return ((frozenset({house}) if house else frozenset())
            | exempt_hotkeys_from(environ))


def _exact_overlap_block(overlap: Mapping, weights: Mapping) -> dict:
    """The audit's exact_overlap block: pairs with an earner, reported only. Empty when nothing was measured."""
    if not overlap:
        return {}
    from hope.scoring.exact_overlap import earning_pairs
    return {"exact_overlap": {"receipt_day": overlap.get("receipt_day"), "miners": overlap.get("miners"),
                              "pairs": earning_pairs(overlap, weights)}}


def lineage_from_receipts(root: str, day: date, environ,
                          first_seen_days: dict | None = None, overlap: dict | None = None):
    """(groups, pairwise_audit) for `day`, from the published receipts.

    Reads the same documents a miner reads, so any grouping this produces can
    be recomputed by anyone holding them — which is what makes a suppression
    contestable rather than merely announced.

    Precedence inside a group is behaviour seniority: the earliest day on which
    a hotkey appears in the published receipts. Nobody can appear in the record
    before the model they copied existed, which is the property that makes this
    resistant to back-dated or empty commitments.
    """
    params = lineage_params_from_env(environ)
    if not params.configured():
        return [], {}

    receipt_dir_path = os.path.join(root, "receipts")
    try:
        days = sorted(fn[:-5] for fn in ledger_files.listdir(receipt_dir_path)
                      if fn.endswith(".json"))
    except OSError:
        return [], {}

    first_seen: dict = {}
    predictions: dict = {}
    actuals: dict = {}
    on_or_before = [d for d in days if d <= str(day)]
    # No receipt for the day itself (see one_payer_suppression_from_receipts):
    # the most recent receipt before it carries the behaviour the grouping is
    # judged on, and the audit names it.
    receipt_day = str(day) if str(day) in on_or_before else \
        receipt_stand_in_day([(d, None) for d in on_or_before], day)
    receipt_entries: list = []
    # First appearance needs only each entry's miner, so every receipt but the
    # one judged is read through its standing index (14 Oct 2026: parsing every
    # whole receipt since launch here, each run, was the larger part of the
    # daily run's memory after settle). Same entries in the same order, so
    # the precedence is unchanged.
    from hope.scoring.standing_method import _entries_of as _standing_entries
    for rank, day_name in enumerate(on_or_before):
        path = os.path.join(receipt_dir_path, f"{day_name}.json")
        try:
            if day_name == receipt_day:
                with ledger_files.open_text(path) as fh:
                    envelope = json.load(fh)
                metrics = (envelope.get("document") or {}).get("metrics", {})
                entries = metrics.get("entries", [])
            else:
                entries = _standing_entries(path)
        except (OSError, ValueError):
            continue
        for entry in entries:
            hotkey = entry.get("miner")
            if hotkey and hotkey not in first_seen:
                first_seen[hotkey] = rank
        if day_name == receipt_day:
            receipt_entries = entries
            actuals = actuals_from_receipt(metrics.get("outcomes", []))

    # Each hotkey's CURRENT model, so the four signals compare the models
    # that are running rather than whatever a hotkey last left behind. An
    # empty map means the boundary file is missing entirely: fall back to
    # every row and say so in the audit, because a silent map failure must
    # not switch copy detection off.
    from hope.scoring.model_epoch import load_model_since_raw
    current_digest = {hk: (rec or {}).get("digest")
                      for hk, rec in (load_model_since_raw(root) or {}).items()
                      if isinstance(rec, dict) and rec.get("digest")}
    scoped = bool(current_digest)
    if not scoped:
        logger.warning("[lineage] no current-model map — pair signals fall "
                       "back to every row on the receipt")
    if overlap is not None and receipt_entries:
        # Reported only (hope.scoring.exact_overlap): every row of the judged receipt, as anyone can recompute.
        from hope.scoring.exact_overlap import pair_overlaps
        overlap.update(pair_overlaps(receipt_entries), receipt_day=receipt_day)
    predictions = predictions_from_receipt(
        receipt_entries, current_digest if scoped else None)

    if not predictions:
        return [], {}

    if first_seen_days is not None:
        first_seen_days.update({hk: on_or_before[r] for hk, r in first_seen.items()})
    # Receipt order here; from SN21_MODEL_SENIORITY_FROM the caller re-ranks
    # every group by the model's line (rank_by_model_line).
    groups, audit = lineage_collisions(predictions, actuals, params,
                                       precedence=first_seen)

    # The reference exemption, applied HERE rather than at the suppression
    # site, because the caller updates the suppressed set straight from the
    # groups it is handed. An exempt group is still detected and still
    # published — "evidence, not accusation" means showing the grouping and
    # showing that it was stood down, not hiding it.
    exempt = copy_exempt_hotkeys(environ)
    enforced, exempted = [], []
    for group in groups:
        if exempt and any(hk in exempt for hk in group.members):
            exempted.append(group)
        else:
            enforced.append(group)

    # What the run compared is recorded whether or not it found anything: a
    # day with no groups is itself a claim, and it is only checkable if the
    # rows behind it are named.
    audit = dict(audit)
    audit["params_version"] = params.version
    audit["receipt_day"] = receipt_day
    audit["rows"] = ("each hotkey's current model only" if scoped
                     else "every row on the receipt (no current-model map)")
    audit["comparable_hotkeys"] = len(predictions)
    # The filter has to be recomputable from published documents, so the
    # digest each hotkey was compared under is published beside the
    # signals. The receipt already carries a digest on every row.
    if scoped:
        audit["current_model"] = {hk: _short_digest(current_digest.get(hk))
                                  for hk in sorted(predictions)}
    if groups:
        audit["exemption_configured"] = bool(exempt)
        if exempted:
            audit["exempt_groups"] = [
                {"payee": g.original, "stood_down": list(g.copies),
                 "reason": "contains an exempt hotkey (reference model)"}
                for g in exempted
            ]
    return enforced, audit
