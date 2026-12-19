"""An old shadow day kept compressed reads exactly as before (YMupX0du, 19 Dec 2026).

The model predictions (shadow/<day>/<hotkey>.jsonl) were the largest folder left on the executor's disk once old
receipts were compressed. Old days' model files are now kept as <hotkey>.jsonl.gz, and every reader goes through
hope.ledger_files, so each answer below is the same with the old days compressed as with them plain: who ran,
what they delivered, the predictions settle scores, the 40-day rule's record, the model-change dates, the digest
look-backs and the first-settle dates. A reader that still listed '*.jsonl' would lose those days silently.
"""
import os
from datetime import date, timedelta

import pytest

from hope import ledger_files
from hope.backtest import last_admitted, ledger_compress as LC, shadow, unchanged_models
from hope.backtest.container_runner import RunResult
from hope.backtest.shadow import ShadowModel
from hope.forecast import champion_forecast
from hope.privacy import release_ledger
from hope.publication import registration_status_feed
from hope.scoring import model_epoch
from hope.scoring.settle_day_flow import load_prediction_index

TODAY = date(2026, 12, 19)
DAYS = [(TODAY - timedelta(days=n)).isoformat() for n in (60, 59, 58, 50, 10, 2)]   # 4 old, 2 recent
APPLY = {LC.SHADOW_APPLY_ENV: "1", LC.SHADOW_MAX_ENV: "10"}
HOTKEYS = ("alice", "bob", "carol")


def _pred(p50):
    return {"7": {"cost_delta_pct": {"p10": p50 - 0.3, "p50": p50, "p90": p50 + 0.3}}}


def _ledger(root):
    for k, day in enumerate(DAYS):
        for j, hk in enumerate(HOTKEYS):
            if hk == "carol" and k == 0:
                continue                                    # carol starts a day later
            digest = f"repo/{hk}@sha256:{'a' * 63}{(k // 3) + j}"   # a new model every third day
            eps = {f"ep{k}-{i}": _pred(0.1 * i + j) for i in range(30)}
            model = ShadowModel(hk, digest, DAYS[0])
            shadow.record_day(str(root), day, model, RunResult(False, error="pull_failed"))
            if hk != "bob" or k % 2:                          # bob's failure stands on even days
                shadow.record_day(str(root), day, model, RunResult(True, eps, None, 30, len(eps), 12.5, 300.0))
        shadow.record_run_marker(str(root), day, 30, len(HOTKEYS))
        shadow.record_run_plan(str(root), day, list(HOTKEYS))


def _answers(root):
    r = str(root)
    out = {"days": shadow.shadow_days(r)}
    for day in DAYS:
        out[day] = {
            "ran": shadow.subnet_ran(r, day), "complete": shadow.run_complete(r, day),
            "models": sorted(shadow.day_models(r, day)), "status": shadow.day_run_status(r, day),
            "coverage": shadow.day_coverage(r, day),
            "last": {hk: shadow.last_record(r, day, hk) for hk in HOTKEYS},
            "summary": shadow.finalize_day(r, day, "2026-12-19T00:00:00Z"),
            "ran_on": unchanged_models._ran_on(r, day), "held": unchanged_models._day_held(r, day),
        }
    models = {}
    out["index"] = load_prediction_index(r, models=models)
    out["index_models"] = models
    out["unchanged"] = unchanged_models.refresh(r, save_it=False)
    out["seed"] = last_admitted.seed_from_ledger(r, {f"sha256:{'a' * 63}{n}" for n in range(6)}, days=60)
    out["since"] = model_epoch.model_since_from_shadow(r, as_of=TODAY, window_days=70)
    out["ref_before"] = {hk: release_ledger._ref_before(r, TODAY, hk) for hk in HOTKEYS}
    out["pinned"] = {hk: champion_forecast._pinned_ref(r, hk) for hk in HOTKEYS}
    out["first_settle"] = registration_status_feed._first_settle_by_hotkey(r)
    return out


@pytest.fixture
def ledger(tmp_path):
    _ledger(tmp_path)
    return tmp_path


def test_every_reader_answers_the_same_with_the_old_days_compressed(ledger):
    before = _answers(ledger)
    s = LC.run_shadow_compress(str(ledger), TODAY, APPLY)
    assert s["mode"] == "apply" and s["failed"] == [] and s["days_done"] == DAYS[:4] and s["files"] == 11
    for day in DAYS[:4]:
        names = os.listdir(os.path.join(ledger, "shadow", day))
        assert not [n for n in names if n.endswith(".jsonl")]                       # all model files compressed
        assert {"_run.json", "_plan.json"} <= set(names)                             # markers stay plain
    for day in DAYS[4:]:
        assert not [n for n in os.listdir(os.path.join(ledger, "shadow", day)) if n.endswith(".gz")]
    assert _answers(ledger) == before


def test_a_dry_run_writes_nothing_and_reports_what_is_due(ledger):
    s = LC.run_shadow_compress(str(ledger), TODAY, {})
    assert s["mode"] == "dry run" and s["due_days"] == 4 and s["days_done"] == [] and s["sample"]["ratio"] < 1
    assert not LC.compressed(str(ledger))


def test_at_most_the_set_number_of_days_a_run_oldest_first(ledger):
    s = LC.run_shadow_compress(str(ledger), TODAY, {LC.SHADOW_APPLY_ENV: "1"})
    assert s["days_done"] == DAYS[:3]
    s = LC.run_shadow_compress(str(ledger), TODAY, {LC.SHADOW_APPLY_ENV: "1"})
    assert s["days_done"] == DAYS[3:4] and s["due_days"] == 1


def test_appending_to_a_compressed_day_is_refused(ledger):
    LC.run_shadow_compress(str(ledger), TODAY, APPLY)
    with pytest.raises(RuntimeError, match="kept compressed"):
        shadow.record_day(str(ledger), DAYS[0], ShadowModel("alice", "repo/alice@sha256:" + "b" * 64, DAYS[0]),
                          RunResult(True, {}, None, 0, 0))


def test_the_restore_puts_back_the_same_bytes(ledger):
    plain = {}
    for day in DAYS:
        d = os.path.join(ledger, "shadow", day)
        for n in os.listdir(d):
            with open(os.path.join(d, n), "rb") as f:
                plain[(day, n)] = f.read()
    LC.run_shadow_compress(str(ledger), TODAY, APPLY)
    assert all(ledger_files.plain_size(os.path.join(ledger, "shadow", d, n)) == len(b) for (d, n), b in plain.items())
    assert LC.main(["--restore", "--apply", "--ledger-root", str(ledger)]) == 0
    after = {}
    for day in DAYS:
        d = os.path.join(ledger, "shadow", day)
        for n in os.listdir(d):
            with open(os.path.join(d, n), "rb") as f:
                after[(day, n)] = f.read()
    assert after == plain


def test_a_run_on_a_compressed_day_is_refused_before_any_model_runs(ledger):
    LC.run_shadow_compress(str(ledger), TODAY, APPLY)
    plan = os.path.join(ledger, "shadow", DAYS[0], "_plan.json")
    with open(plan) as f:
        plan_before = f.read()
    ran = []
    with pytest.raises(RuntimeError, match="kept compressed"):
        shadow.run_shadow_day(DAYS[0], [{"episode_id": "x"}], [ShadowModel("alice", "repo/a@sha256:" + "c" * 64,
                              DAYS[0])], lambda m, eps: ran.append(m) or RunResult(True, {}, None, 1, 0),
                              str(ledger), workers=1)
    assert ran == []
    with open(plan) as f:
        assert f.read() == plan_before
    assert shadow.day_compressed(str(ledger), DAYS[0]) and not shadow.day_compressed(str(ledger), DAYS[-1])
