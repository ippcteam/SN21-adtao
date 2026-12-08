"""A receipt entry whose prediction came from a later run of its basket day (resumed after a cut, or a retry of a
model that failed on our side) says which; an entry from the day's first run is unchanged."""
import json
from datetime import date

import pytest

import scripts.run_daily_pipeline as P
from hope.backtest import shadow
from hope.backtest.container_runner import RunResult
from hope.backtest.shadow import ShadowModel
from hope.publication.receipt_feed import build_receipt_metrics
from hope.scoring.settle_day_flow import HorizonResult
from tests.scripts.test_shadow_resume_nov4 import EPS, _setup

DAY = "2026-11-03"


def test_a_resumed_day_records_the_models_it_set_out_to_run(tmp_path, monkeypatch):
    root, ran = str(tmp_path), []
    _setup(monkeypatch, ran)
    shadow.record_day(root, DAY, ShadowModel("a", "r@sha256:a", "x"),
                      RunResult(ok=True, predictions={"e1": {}}, episodes_in=2, predictions_out=1))
    P.stage_shadow(root, f"BD-{DAY}", EPS, include_reference=False)
    assert shadow.later_run_hotkeys(root, DAY) == {"b": "resumed", "c": "resumed"}


def test_a_retry_is_recorded_and_the_last_run_naming_a_hotkey_wins(tmp_path, monkeypatch):
    root, ran = str(tmp_path), []
    _setup(monkeypatch, ran)
    shadow.record_later_run(root, DAY, "resumed", ["b", "c"])
    shadow.record_day(root, DAY, ShadowModel("a", "r@sha256:a", "x"),
                      RunResult(ok=True, predictions={"e1": {}}, episodes_in=2, predictions_out=1))
    shadow.record_day(root, DAY, ShadowModel("b", "r@sha256:b", "x"),
                      RunResult(ok=False, error="disk_low: 1500 MB free", episodes_in=2, predictions_out=0))
    shadow.record_day(root, DAY, ShadowModel("c", "r@sha256:c", "x"),
                      RunResult(ok=True, predictions={"e1": {}}, episodes_in=2, predictions_out=1))
    shadow.record_run_marker(root, DAY, 2, 3)
    P.stage_shadow(root, f"BD-{DAY}", EPS, include_reference=False)
    assert shadow.later_run_hotkeys(root, DAY) == {"b": "retry", "c": "resumed"}


def test_a_day_run_once_is_recorded_with_no_later_runs_and_an_unknown_kind_is_refused(tmp_path, monkeypatch):
    root, ran = str(tmp_path), []
    _setup(monkeypatch, ran)
    assert not shadow.runs_recorded(root, DAY)
    P.stage_shadow(root, f"BD-{DAY}", EPS, include_reference=False)
    assert shadow.runs_recorded(root, DAY) and shadow.later_run_hotkeys(root, DAY) == {}
    with pytest.raises(ValueError):
        shadow.record_later_run(root, DAY, "rerun", ["a"])


def _entries(run_map, runs_recorded=None):
    results = [HorizonResult(episode_id=e, horizon_days=7, miner=m, score=0.5,
                             finalized_on=date(2026, 11, 13), resolution="high")
               for e in ("e1", "e2") for m in ("a", "b")]
    return build_receipt_metrics([], {}, results, {}, environ={}, predicted_on_map={"e1": DAY, "e2": "2026-11-04"},
                                 run_map=run_map, runs_recorded=runs_recorded)


def test_only_entries_from_a_later_run_carry_the_run_and_the_receipt_names_the_recorded_days():
    doc = _entries({(DAY, "b"): "resumed"}, runs_recorded=[DAY])
    runs = {(e["episode_id"], e["miner"]): e.get("run") for e in doc["entries"]}
    assert runs == {("e1", "a"): None, ("e1", "b"): "resumed", ("e2", "a"): None, ("e2", "b"): None}
    # e2 was predicted on 2026-11-04, a day with no run record: its missing run claims nothing.
    assert doc["runs_recorded_for"] == [DAY]


def test_a_basket_day_run_before_records_were_kept_is_not_listed(tmp_path, monkeypatch):
    root, ran = str(tmp_path), []
    _setup(monkeypatch, ran)
    shadow.record_day(root, DAY, ShadowModel("a", "r@sha256:a", "x"),
                      RunResult(ok=True, predictions={"e1": {}}, episodes_in=2, predictions_out=1))
    shadow.record_run_marker(root, DAY, 2, 1)
    assert not shadow.runs_recorded(root, DAY)


def test_a_receipt_with_no_later_runs_is_byte_identical_to_before():
    before = json.dumps(_entries(None), sort_keys=True)
    assert json.dumps(_entries({}, runs_recorded=[]), sort_keys=True) == before
    assert '"run"' not in before and "runs_recorded_for" not in before


def test_a_retry_on_a_day_first_run_before_records_were_kept_leaves_it_unlisted(tmp_path, monkeypatch):
    root, ran = str(tmp_path), []
    _setup(monkeypatch, ran)
    shadow.record_day(root, DAY, ShadowModel("a", "r@sha256:a", "x"),
                      RunResult(ok=True, predictions={"e1": {}}, episodes_in=2, predictions_out=1))
    shadow.record_day(root, DAY, ShadowModel("b", "r@sha256:b", "x"),
                      RunResult(ok=False, error="disk_low: 1500 MB free", episodes_in=2, predictions_out=0))
    shadow.record_run_marker(root, DAY, 2, 2)
    P.stage_shadow(root, f"BD-{DAY}", EPS, include_reference=False)
    assert shadow.later_run_hotkeys(root, DAY) == {"b": "retry"}
    assert not shadow.runs_recorded(root, DAY)
