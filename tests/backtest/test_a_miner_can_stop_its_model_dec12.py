"""A miner stops its own model by committing `sn21-model:v1:stop` (12 Dec 2026).

Stopped: not run, not charged for absence, not paid, no seat. At least 7 run
days; then the first run that sees a model commitment made after the stop
runs it. Off until SN21_MINER_STOP_FROM.
"""

import sys
from datetime import date, timedelta
from types import SimpleNamespace

import scripts.run_shadow_day_bd as B
from hope.backtest import miner_stops as S
from hope.backtest.model_registry import build_registry, parse_model_commitment
from hope.publication.registration_status_feed import add_stops

ON = {S.SWITCH_ENV: "2026-12-20"}
STOP = "sn21-model:v1:stop"
MODEL = "sn21-model:v1:repo/a@sha256:" + "a" * 64


def _day(n):
    return (date(2026, 12, 20) + timedelta(days=n)).isoformat()


# ---- the commitment ---------------------------------------------------------------------

def test_only_the_exact_stop_commitment_is_a_stop():
    assert S.is_stop(STOP) and S.is_stop("  " + STOP + "\n")
    assert not S.is_stop("sn21-model:v1:STOP")
    assert not S.is_stop(STOP + "x")
    assert not S.is_stop(MODEL)
    assert not S.is_stop(None)


def test_a_stop_is_no_model_so_the_registry_holds_none_for_it():
    assert parse_model_commitment(STOP) is None
    reg = build_registry(["hk"], lambda hk: [(10, STOP)], {"sha256:" + "a" * 64}, "2026-12-20")
    assert reg["active"] == {} and reg["pending_admission"] == {}


# ---- the switch ---------------------------------------------------------------------------

def test_with_the_switch_unset_nothing_is_stopped_or_written(tmp_path):
    root = str(tmp_path)
    assert S.apply(root, {"hk": (10, STOP)}, _day(0), environ={}) == frozenset()
    assert S.load(root) == S.empty()
    assert S.apply(root, {"hk": (10, STOP)}, _day(-1), environ=ON) == frozenset()   # before the date


def test_a_stop_committed_in_the_notice_week_is_honoured_from_the_first_run_in_force(tmp_path):
    root = str(tmp_path)
    for n in (-7, -3, -1):                      # the stop is on chain before the rule's date
        assert S.apply(root, {"hk": (10, STOP)}, _day(n), environ=ON) == frozenset()
        assert S.stopped_hotkeys(root, _day(n), environ=ON) == frozenset()
    assert S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON) == {"hk"}
    assert S.load(root)["periods"]["hk"] == [{"from": _day(0), "block": 10, "to": None}]
    st = S.status(S.load(root), "hk", STOP, _day(0))
    assert st == {"status": "stopped", "stopped_from": _day(0), "can_restart_from": _day(7)}


# ---- stopping and restarting -------------------------------------------------------------

def test_a_stop_holds_seven_run_days_and_a_later_model_ends_it(tmp_path):
    root = str(tmp_path)
    assert S.apply(root, {"hk": (10, STOP), "other": (5, MODEL)}, _day(0), environ=ON) == {"hk"}
    # Committing a model again inside the 7 days does not bring it back early.
    for n in range(1, 7):
        assert S.apply(root, {"hk": (20, MODEL)}, _day(n), environ=ON) == {"hk"}
    # Day 7: the model committed after the stop runs.
    assert S.apply(root, {"hk": (20, MODEL)}, _day(7), environ=ON) == frozenset()
    assert S.load(root)["periods"]["hk"] == [{"from": _day(0), "block": 10, "to": _day(7)}]
    # The days it was stopped stay stopped for the charge and pay checks.
    assert S.stopped_hotkeys(root, _day(6), environ=ON) == {"hk"}
    assert S.stopped_hotkeys(root, _day(7), environ=ON) == frozenset()


def test_a_stop_with_no_model_after_it_stays_stopped(tmp_path):
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    assert S.apply(root, {"hk": (10, STOP)}, _day(30), environ=ON) == {"hk"}


def test_committing_the_stop_again_does_not_extend_it(tmp_path):
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    S.apply(root, {"hk": (15, STOP)}, _day(3), environ=ON)     # a second stop on day 3
    assert S.apply(root, {"hk": (20, MODEL)}, _day(7), environ=ON) == frozenset()


def test_a_model_commitment_with_no_block_still_ends_a_stop(tmp_path):
    """The chain reader records block 0 when a record carries none; the chain
    keeps only the latest commitment, so the model was committed after the stop."""
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    assert S.apply(root, {"hk": (0, MODEL)}, _day(7), environ=ON) == frozenset()


def test_unsetting_the_switch_ends_every_stop(tmp_path):
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    assert S.stopped_hotkeys(root, _day(1), environ=ON) == {"hk"}
    assert S.stopped_hotkeys(root, _day(1), environ={}) == frozenset()
    assert S.apply(root, {"hk": (10, STOP)}, _day(1), environ={}) == frozenset()


def test_a_chain_read_that_returns_nothing_ends_no_stop(tmp_path):
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    assert S.apply(root, {}, _day(8), environ=ON) == {"hk"}


def test_a_miner_can_stop_again_after_a_restart(tmp_path):
    root = str(tmp_path)
    S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON)
    S.apply(root, {"hk": (20, MODEL)}, _day(7), environ=ON)
    assert S.apply(root, {"hk": (30, STOP)}, _day(9), environ=ON) == {"hk"}
    assert S.stopped_hotkeys(root, _day(8), environ=ON) == frozenset()


def test_only_the_first_run_of_a_day_decides_it(tmp_path):
    """A resumed or repeated pass over the same run day, and a catch-up over an
    earlier one, read the record and never change it."""
    root = str(tmp_path)
    S.apply(root, {"a": (5, MODEL)}, _day(2), environ=ON)
    assert S.apply(root, {"a": (10, STOP)}, _day(2), environ=ON) == frozenset()   # same day, later pass
    assert S.apply(root, {"a": (10, STOP)}, _day(1), environ=ON) == frozenset()   # catch-up
    assert S.load(root)["periods"] == {}
    assert S.apply(root, {"a": (10, STOP)}, _day(3), environ=ON) == {"a"}


def test_a_dry_run_writes_nothing(tmp_path):
    root = str(tmp_path)
    assert S.apply(root, {"hk": (10, STOP)}, _day(0), environ=ON, save_it=False) == {"hk"}
    assert S.load(root) == S.empty()


# ---- the run: a stopped miner's model is not run, nor its last admitted one -------------

def test_the_run_leaves_a_stopped_miner_out_even_with_a_last_admitted_model(tmp_path, monkeypatch):
    root = str(tmp_path)
    monkeypatch.setenv(S.SWITCH_ENV, "2026-12-20")
    monkeypatch.setenv("SN21_KEEP_LAST_ADMITTED_FROM", "2026-01-01")
    meta = SimpleNamespace(hotkeys=["stopper", "runner"])
    fake_bt = SimpleNamespace(Subtensor=lambda network: SimpleNamespace(metagraph=lambda netuid: meta))
    monkeypatch.setitem(sys.modules, "bittensor", fake_bt)
    admitted = {"sha256:" + "a" * 64, "sha256:" + "b" * 64}
    monkeypatch.setattr(B, "load_admitted", lambda r: admitted)
    commits = {"stopper": (10, STOP), "runner": (5, MODEL)}
    monkeypatch.setattr(B, "bulk_model_commitments", lambda sub, netuid, hks: commits)
    from hope.backtest import last_admitted
    last_admitted.save(root, {"stopper": {"image_digest": "repo/b@sha256:" + "b" * 64, "since": "2026-12-01"}})

    models, stats = B.admitted_models(root, "finney", 21, _day(0), run_day=_day(0))
    assert [m.hotkey for m in models] == ["runner"]
    assert stats["stopped_by_miner"] == 1

    # Inside the 7 days a model committed again (pending or admitted) is not run either.
    commits["stopper"] = (20, "sn21-model:v1:repo/b@sha256:" + "b" * 64)
    models, _ = B.admitted_models(root, "finney", 21, _day(3), run_day=_day(3))
    assert sorted(m.hotkey for m in models) == ["runner"]
    models, _ = B.admitted_models(root, "finney", 21, _day(7), run_day=_day(7))
    assert sorted(m.hotkey for m in models) == ["runner", "stopper"]


# ---- no absence charge ---------------------------------------------------------------------

def test_a_stopped_miner_is_not_charged_for_the_basket_its_stop_run_served(tmp_path):
    """The run of D serves basket D-1: a stop first honoured by the run of 25 Aug
    spares the basket of 24 Aug, and the basket of 25 Aug after it."""
    from tests.scoring.test_absence_penalty import _shadow_day

    from hope.scoring.absence_penalty import compute_penalties
    root = str(tmp_path)
    _shadow_day(root, "2026-08-23", {"bob": (90, 90)})
    _shadow_day(root, "2026-08-24", {"alice": (100, 100)})
    _shadow_day(root, "2026-08-25", {"alice": (100, 100)})
    S.save(root, {"through": "2026-08-25",
                  "periods": {"bob": [{"from": "2026-08-25", "block": 1, "to": None}]}})
    on = {S.SWITCH_ENV: "2026-08-01"}
    assert compute_penalties(root, date(2026, 8, 24), environ=on) == []
    assert compute_penalties(root, date(2026, 8, 25), environ=on) == []
    # With the switch unset the stop is not honoured: the basket is charged.
    assert [p["hotkey"] for p in compute_penalties(root, date(2026, 8, 24), environ={})] == ["bob"]


def test_a_miner_stopped_from_the_next_run_is_charged_for_a_basket_it_skipped(tmp_path):
    from tests.scoring.test_absence_penalty import _shadow_day

    from hope.scoring.absence_penalty import compute_penalties
    root = str(tmp_path)
    _shadow_day(root, "2026-08-23", {"bob": (90, 90)})
    _shadow_day(root, "2026-08-24", {"alice": (100, 100)})
    S.save(root, {"through": "2026-08-26",
                  "periods": {"bob": [{"from": "2026-08-26", "block": 1, "to": None}]}})
    on = {S.SWITCH_ENV: "2026-08-01"}
    assert [p["hotkey"] for p in compute_penalties(root, date(2026, 8, 24), environ=on)] == ["bob"]


# ---- no pay, no seat ----------------------------------------------------------------------

def test_a_stopped_champion_loses_the_seat_and_its_pay_and_keeps_its_standings(tmp_path):
    from tests.scoring.test_chronic_failure import DAY, _seed_standings

    from hope.scoring import standing_ledger as sl
    from hope.validator.daily_stream_weights import allocation_from_ledger
    root = str(tmp_path)
    _seed_standings(root, DAY, {"alpha": 0.9, "beta": 0.4})
    seated = allocation_from_ledger(root, DAY, 300, min_daily_episodes=0, environ={})
    assert seated.promotion.state.champion == "alpha"

    nxt = DAY + timedelta(days=1)
    S.save(root, {"through": str(nxt),
                  "periods": {"alpha": [{"from": str(nxt), "block": 1, "to": None}]}})
    off = allocation_from_ledger(root, nxt, 300, min_daily_episodes=0, environ={}, persist=False)
    assert set(off.weights) == {"alpha", "beta"}            # switch unset: not honoured
    after = allocation_from_ledger(root, nxt, 300, min_daily_episodes=0,
                                   environ={S.SWITCH_ENV: "2026-01-01"})
    assert set(after.weights) == {"beta"}
    assert after.promotion.state.champion == "beta"
    assert after.promotion.event["reason"] == "stopped_by_miner"
    assert set(sl.load_entries(root, as_of=nxt)) == {"alpha", "beta"}


# ---- the public status ---------------------------------------------------------------------

def test_the_status_feed_shows_a_stop_and_when_the_miner_can_restart():
    record = {"through": _day(0),
              "periods": {"old": [{"from": _day(0), "block": 10, "to": None}],
                          "back": [{"from": _day(-9), "block": 3, "to": _day(-2)}]}}
    statuses = [{"hotkey": "back", "uid": 3, "current_digest": "aaaa", "status": "active",
                 "scored": True, "first_settle_date": None},
                {"hotkey": "old", "uid": 2, "current_digest": "bbbb", "status": "pending",
                 "scored": True, "first_settle_date": None, "running_digest": "cccc"}]
    commits = {"old": (20, MODEL), "new": (30, STOP), "back": (5, MODEL)}
    out = add_stops(statuses, record, commits, {"old": 2, "new": 1, "back": 3}, _day(1), environ=ON)
    by = {r["hotkey"]: r for r in out}
    assert [r["hotkey"] for r in out] == ["new", "old", "back"]
    assert by["new"]["status"] == "stopped" and by["new"]["stopped_from"] is None   # the next run
    assert by["old"] == {**by["old"], "status": "stopped", "stopped_from": _day(0),
                         "can_restart_from": _day(7), "current_digest": "bbbb"}
    assert "running_digest" not in by["old"]
    assert by["back"]["status"] == "active"


def test_a_deregistered_hotkey_is_not_listed():
    out = add_stops([], {"periods": {"gone": [{"from": _day(0), "block": 1, "to": None}]}},
                    {}, {}, _day(1), environ=ON)
    assert out == []


def test_before_the_rule_is_in_force_nobody_is_shown_as_stopped():
    """In the notice week a stop commitment is not honoured (the miner is
    charged), so the feed must not say stopped."""
    rec = {"hotkey": "hk", "uid": 1, "current_digest": None, "status": "pending",
           "scored": False, "first_settle_date": None}
    out = add_stops([dict(rec)], S.empty(), {"hk": (10, STOP)}, {"hk": 1}, _day(-1), environ=ON)
    assert out == [rec]
    assert add_stops([], S.empty(), {"hk": (10, STOP)}, {"hk": 1}, _day(1), environ={}) == []


def test_the_runner_unchanged_list_does_not_see_a_stopped_miner(tmp_path, monkeypatch):
    """A stopped miner's model never reaches the 40-day step, so its digest is
    not removed while it is stopped."""
    seen = {}
    from hope.backtest import unchanged_models
    monkeypatch.setattr(unchanged_models, "apply",
                        lambda root, models, day, save_it=True: seen.setdefault("m", dict(models)) and {})
    monkeypatch.setenv(S.SWITCH_ENV, "2026-12-20")
    meta = SimpleNamespace(hotkeys=["stopper"])
    monkeypatch.setitem(sys.modules, "bittensor",
                        SimpleNamespace(Subtensor=lambda network: SimpleNamespace(metagraph=lambda netuid: meta)))
    S.save(str(tmp_path), {"through": _day(0),
                           "periods": {"stopper": [{"from": _day(0), "block": 1, "to": None}]}})
    monkeypatch.setattr(B, "load_admitted", lambda r: {"sha256:" + "a" * 64})
    monkeypatch.setattr(B, "bulk_model_commitments", lambda *a: {"stopper": (20, MODEL)})
    B.admitted_models(str(tmp_path), "finney", 21, _day(2), run_day=_day(2))
    assert seen["m"] == {}
