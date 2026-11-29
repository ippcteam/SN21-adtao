"""The 40-day record folds a shadow day again when models are written to it after it was folded (KzoNlmEF, 29 Nov 2026).

A resumed run or a supplement writes models to a day the record already folded part-way. Before, those models never
counted: a digest first run in that second pass started its 40 days the next day. A record written before the fix
takes each day as it is, so no published date moves.
"""
from hope.backtest import shadow
from hope.backtest import unchanged_models as U
from hope.backtest.container_runner import RunResult

A = "repo/a@sha256:" + "a" * 64
B = "repo/b@sha256:" + "b" * 64


def _run(root, day, hotkey, ref):
    shadow.record_day(root, day, shadow.ShadowModel(hotkey, ref, "2026-11-01"),
                      RunResult(ok=True, predictions={"e1": {"7": 0.5}}, episodes_in=1, predictions_out=1))


def test_a_model_written_after_its_day_was_folded_counts_from_that_day(tmp_path):
    root = str(tmp_path)
    _run(root, "2026-11-20", "hk1", A)
    _run(root, "2026-11-21", "hk1", A)
    U.refresh(root)                           # 21 Nov folded with hk1 only: the run stopped part-way
    _run(root, "2026-11-21", "hk2", B)        # the resumed run writes hk2
    _run(root, "2026-11-22", "hk2", B)
    rec = U.refresh(root)
    assert rec["hotkeys"]["hk2"] == {"digest": "sha256:" + "b" * 64, "since": "2026-11-21"}
    assert rec["digests"]["sha256:" + "b" * 64] == "2026-11-21"


def test_a_day_that_did_not_change_is_not_folded_again(tmp_path, monkeypatch):
    root = str(tmp_path)
    _run(root, "2026-11-20", "hk1", A)
    U.refresh(root)
    calls = []
    real = U._ran_on
    monkeypatch.setattr(U, "_ran_on", lambda r, d: calls.append(d) or real(r, d))
    U.refresh(root)
    assert calls == []


def test_a_record_from_before_the_fix_moves_no_date(tmp_path):
    root = str(tmp_path)
    _run(root, "2026-11-20", "hk1", A)
    _run(root, "2026-11-21", "hk1", A)
    rec = U.refresh(root)
    rec.pop("held")                           # as the executor's record is today
    U.save(root, rec)
    _run(root, "2026-11-21", "hk2", B)        # written after the old code folded the day
    _run(root, "2026-11-22", "hk2", B)
    rec = U.refresh(root)
    assert rec["hotkeys"]["hk2"]["since"] == "2026-11-22"   # as the old code had it
    assert set(rec["held"]) == {"2026-11-20", "2026-11-21", "2026-11-22"}
    _run(root, "2026-11-22", "hk3", A)        # from now on a day that grows is folded again
    rec = U.refresh(root)
    assert rec["hotkeys"]["hk3"] == {"digest": "sha256:" + "a" * 64, "since": "2026-11-20"}
