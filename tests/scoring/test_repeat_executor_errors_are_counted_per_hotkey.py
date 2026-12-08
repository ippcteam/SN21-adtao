"""A hotkey whose model makes our runner raise on several days is counted and reported (not charged); many
hotkeys on one day is reported as our side; a day with no record is not a clean day."""
import json
import os

from hope.scoring import executor_error_watch as w
from scripts.run_daily_pipeline import note_executor_error_watch, shadow_run_health

HK_A, HK_B = "5Arepeat" + "a" * 40, "5Bonce" + "b" * 42


def _record(root, day, errors):
    d = os.path.join(root, "pipeline_runs")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"{day}.json"), "w") as f:
        json.dump({"day": day, "stages": {"shadow": {"health": {"executor_errors": errors}}}}, f)


def test_the_exception_type_is_read_only_from_an_executor_error():
    assert w.exception_type("executor_error: KeyError: 'entrypoint'") == "KeyError"
    assert w.exception_type("pull_failed: timeout") is None
    assert w.exception_type("model_error: output unreadable: x") is None
    assert w.exception_type(None) is None


def test_the_days_health_keeps_each_executor_error_with_its_type():
    results = {HK_A: {"ok": False, "error": "executor_error: ValueError: bad"},
               HK_B: {"ok": False, "error": "exit=1"},
               "5Cok": {"ok": True, "predictions": []}}
    h = shadow_run_health(results, {}, "2026-12-08")
    assert h["executor_errors"] == {HK_A: "ValueError"}


def test_a_hotkey_on_three_days_is_a_repeat_and_one_day_is_not(tmp_path):
    root = str(tmp_path)
    _record(root, "2026-12-01", {HK_A: "KeyError", HK_B: "OSError"})
    _record(root, "2026-12-03", {HK_A: "KeyError"})
    _record(root, "2026-12-05", {HK_A: "ValueError"})
    report = w.watch(w.recorded_days(root, "2026-12-08"))
    assert [r["hotkey"] for r in report["repeat"]] == [HK_A]
    assert report["repeat"][0]["days"] == ["2026-12-01", "2026-12-03", "2026-12-05"]
    assert report["repeat"][0]["types"] == {"KeyError": 2, "ValueError": 1}
    assert report["hotkeys_with_any"] == 2


def test_a_day_without_a_record_or_without_the_field_is_not_recorded(tmp_path):
    root = str(tmp_path)
    _record(root, "2026-12-07", {})
    d = os.path.join(root, "pipeline_runs")
    with open(os.path.join(d, "2026-12-06.json"), "w") as f:
        json.dump({"day": "2026-12-06", "stages": {"shadow": {"health": {"ok": 150}}}}, f)
    days = w.recorded_days(root, "2026-12-08")
    assert len(days) == 14
    assert days["2026-12-07"] == {} and days["2026-12-06"] is None and days["2026-12-08"] is None
    assert w.watch(days)["days_recorded"] == 1


def test_many_hotkeys_on_one_day_is_reported_as_our_side():
    day = {f"5H{i}" + "x" * 44: "RuntimeError" for i in range(w.SPIKE_MIN_HOTKEYS)}
    report = w.watch({"2026-12-08": day})
    assert report["spike_days"] == [{"day": "2026-12-08", "hotkeys": w.SPIKE_MIN_HOTKEYS}]
    assert any("check our runner" in p for p in w.problems(report, "2026-12-08"))


def test_a_past_spike_stays_in_the_report_but_is_not_a_new_problem():
    spike = {f"5H{i}" + "x" * 44: "RuntimeError" for i in range(w.SPIKE_MIN_HOTKEYS)}
    report = w.watch({"2026-12-01": spike, "2026-12-08": {}})
    assert report["spike_days"] == [{"day": "2026-12-01", "hotkeys": w.SPIKE_MIN_HOTKEYS}]
    assert not any("check our runner" in p for p in w.problems(report, "2026-12-08"))


def test_the_run_counts_today_before_its_record_is_written_and_names_no_hotkey(tmp_path):
    root = str(tmp_path)
    _record(root, "2026-12-06", {HK_A: "KeyError"})
    _record(root, "2026-12-07", {HK_A: "KeyError"})
    health = {"executor_errors": {HK_A: "KeyError"}, "problems": []}
    stage = {}
    report = note_executor_error_watch(root, "2026-12-08", health, stage)
    assert stage["executor_error_watch"] is report
    assert [r["hotkey"] for r in report["repeat"]] == [HK_A]
    assert health["problems"] == ["1 hotkey(s) hit an executor error today and on 3+ of the last 14 run days"]
    assert not any(HK_A[:8] in p for p in health["problems"])


def test_a_repeat_hotkey_clean_today_is_in_the_report_but_raises_no_alert():
    days = {"2026-12-01": {HK_A: "KeyError"}, "2026-12-02": {HK_A: "KeyError"},
            "2026-12-03": {HK_A: "KeyError"}, "2026-12-08": {}}
    report = w.watch(days)
    assert [r["hotkey"] for r in report["repeat"]] == [HK_A]
    assert w.problems(report, "2026-12-08") == []
