"""On the first day a held-out set is in force, every removed model is probed before any new model is judged
(bpJwwF1S, 19 Dec 2026). At 4 probes a day, a held-out move left the removed models not yet probed uncovered for
days, so a rebuilt copy of one could be admitted in that gap. After the first day the daily limit applies again,
for models removed later."""
from hope.backtest import unchanged_models as U


def _removed(root, n):
    rec = U.empty()
    rec["removed"] = {f"sha256:{i:064x}": {"hotkey": f"h{i}", "removed_on": f"2026-11-{10 + i:02d}",
                                            "image_ref": f"r@sha256:{i:064x}"} for i in range(n)}
    U.save(root, rec)


def test_on_a_new_sets_first_day_every_removed_model_is_due(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    assert len(U.probes_due(root, "set-a", {}, today="2026-12-28")) == 12


def test_after_the_first_day_the_daily_limit_applies_again(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    U.probes_due(root, "set-a", {}, today="2026-12-28")
    assert len(U.probes_due(root, "set-a", {}, today="2026-12-29")) == U.DEFAULT_PROBES_PER_DAY


def test_a_rerun_on_the_first_day_still_probes_all(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    U.probes_due(root, "set-a", {}, today="2026-12-28")
    assert len(U.probes_due(root, "set-a", {}, today="2026-12-28")) == 12


def test_the_next_set_gets_its_own_first_day(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    U.probes_due(root, "set-a", {}, today="2026-12-28")
    assert len(U.probes_due(root, "set-b", {}, today="2027-01-11")) == 12
    assert U.corpus_first_day(root, "set-a", "2027-01-11") == "2026-12-28"


def test_the_first_day_has_a_safety_limit(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    assert len(U.probes_due(root, "set-a", {U.PROBES_NEW_CORPUS_ENV: "5"}, today="2026-12-28")) == 5


def test_without_a_day_the_daily_limit_holds_as_before(tmp_path):
    root = str(tmp_path)
    _removed(root, 12)
    assert len(U.probes_due(root, "set-a")) == U.DEFAULT_PROBES_PER_DAY
