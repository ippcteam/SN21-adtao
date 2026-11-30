"""Exact overlap on part of a day is reported for pairs with an earner, and changes nothing (30 Nov 2026).

A report to SN21_THREAT_MODEL.md section 6 (29 Nov) showed two earning pairs publishing byte-identical predictions
on 16-19% of the cells they shared, which neither the whole-day fingerprint nor the four-signal test can see. The
day's allocation audit now carries that share for every pair with an earner, computed from the receipt alone.
"""
from hope.publication.allocation_audit import build_document
from hope.scoring.exact_overlap import earning_pairs, pair_overlaps


def _e(miner, ep, p50, h=7):
    return {"miner": miner, "episode_id": ep, "horizon_days": h,
            "prediction": {"cost_delta_pct": {"p10": p50 - 1, "p50": p50, "p90": p50 + 1}}}


def _receipt():
    rows = []
    for i in range(10):
        rows.append(_e("a", f"ep{i}", 0.1 * i))
        rows.append(_e("b", f"ep{i}", 0.1 * i if i < 3 else 0.1 * i + 0.01))   # same as a on 3 of 10
        rows.append(_e("c", f"ep{i}", 5.0 + i))
    for i in range(4):
        rows.append(_e("d", f"ep{i}", 0.0))                                     # d and e: a common answer ...
        rows.append(_e("e", f"ep{i}", 0.0))
        rows.append(_e("f", f"ep{i}", 0.0))                                     # ... held by a third miner too
    return rows


def test_the_share_counts_identical_cells_no_other_miner_published():
    out = pair_overlaps(_receipt())
    assert out["miners"] == 6
    ab = next(p for p in out["pairs"] if p["hotkeys"] == ["a", "b"])
    assert ab == {"hotkeys": ["a", "b"], "shared_cells": 10, "identical_cells": 2, "share": 0.2}
    # ep0 is the same for a and b too, but d, e and f hold that value as well: three or more holders count for nobody
    assert not any(set(p["hotkeys"]) & {"d", "e", "f"} for p in out["pairs"])


def test_horizons_are_separate_cells():
    rows = [_e("a", "ep0", 0.3, h) for h in (7, 14, 30)] + [_e("b", "ep0", 0.3, 7), _e("b", "ep0", 9.0, 14)]
    (ab,) = pair_overlaps(rows)["pairs"]
    assert (ab["shared_cells"], ab["identical_cells"], ab["share"]) == (2, 1, 0.5)


def test_only_pairs_with_an_earner_are_published_and_nothing_is_acted_on():
    rows = _receipt() + [_e("x", "ep9", 77.0), _e("y", "ep9", 77.0)]          # x-y: 100%, neither earns
    overlap = {**pair_overlaps(rows), "receipt_day": "2026-11-29"}
    weights = {"a": 0.6, "c": 0.4, "x": 0.0}
    assert [p["hotkeys"] for p in earning_pairs(overlap, weights)] == [["a", "b"]]
    doc = build_document("2026-11-30", {"exact_overlap": {"receipt_day": "2026-11-29", "miners": overlap["miners"],
                                                           "pairs": earning_pairs(overlap, weights)}})
    block = doc["exact_overlap"]
    assert block["acted_on"] is False and block["receipt_day"] == "2026-11-29" and block["miners_compared"] == 8
    assert block["pairs"][0]["share"] == 0.2
    assert doc["summary"]["groups"] == 0 and doc["groups"] == []
    assert build_document("2026-11-30", {})["exact_overlap"] is None                # a day it was not measured


def test_the_days_allocation_audit_carries_it_from_the_receipt(tmp_path):
    from datetime import date, timedelta

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from hope.publication.receipt_feed import run_daily_receipt
    from hope.scoring.daily_score_flow import HorizonResult
    from hope.scoring.settle_day_flow import SettledHorizon, score_entry_v2
    from hope.validator.daily_stream_weights import allocation_from_ledger

    key, root, day = Ed25519PrivateKey.generate(), str(tmp_path), date(2026, 9, 1)
    pred = {m: {"p10": 0.1, "p50": 0.4, "p90": 0.7}
            for m in ("cost_delta_pct", "conversions_delta_pct", "efficiency_delta_pct")}
    other = {m: {"p10": -0.2, "p50": 0.1, "p90": 0.4} for m in pred}
    outcomes = [SettledHorizon(f"ep{i}", 7, 0.4, 0.2, -0.1, day) for i in range(4)]
    index = {o.episode_id: {"alice": {"7": pred}, "bob": {"7": pred if o.episode_id == "ep0" else other},
                            "carol": {"7": {m: {"p10": -1.0, "p50": -0.5, "p90": 0.0} for m in pred}}}
             for o in outcomes}
    actual = {"cost_delta_pct": 0.4, "conversions_delta_pct": 0.2, "efficiency_delta_pct": -0.1}
    results = [HorizonResult(o.episode_id, 7, m, score_entry_v2(index[o.episode_id][m]["7"], actual), day)
               for o in outcomes for m in ("alice", "bob", "carol")]
    run_daily_receipt(root, day, outcomes, index, results, {}, key, f"{day}T00:00:00Z",
                      environ={"SN21_SETTLE_SCORING_V2": "true"})
    env = {"SN21_LINEAGE_CORR_MIN": "0.98", "SN21_LINEAGE_SIGN_MIN": "0.95", "SN21_LINEAGE_DISTANCE_MAX": "0.05",
           "SN21_LINEAGE_DISAGREE_MAX": "0.10", "SN21_LINEAGE_PARAMS_VERSION": "test-v1"}
    alloc = allocation_from_ledger(root, day + timedelta(days=1), 0, environ=env, persist=False)
    block = alloc.collapse_audit.get("exact_overlap")
    assert block and block["receipt_day"] == str(day) and block["miners"] == 3
    # four episodes are under the placement floor, so nobody earns: the pair is measured but not published
    assert alloc.weights == {} and block["pairs"] == []
    with_earner = earning_pairs(pair_overlaps(_entries(root, day)), {"alice": 1.0})
    assert [(p["hotkeys"], p["identical_cells"], p["shared_cells"]) for p in with_earner] == [(["alice", "bob"], 1, 4)]


def _entries(root, day):
    import json

    from hope import ledger_files
    from hope.publication.receipt_feed import receipt_path
    with ledger_files.open_text(receipt_path(root, str(day))) as f:
        return json.load(f)["document"]["metrics"]["entries"]
