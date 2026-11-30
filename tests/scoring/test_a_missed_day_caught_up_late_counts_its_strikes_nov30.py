"""A missed day caught up after a later day counts its strikes and never ends an eviction (30 Nov 2026).

The strike floor is the last observed day. When a catch-up fails, the next day's run goes ahead and the missed
day succeeds later, it lands before the floor and was never folded: its failed runs were never strikes. It is now
folded late: its strikes and clean runs are recorded with its own day, and the strikes count in the window from
then on, but the late day decides nothing by itself (no eviction, no reinstatement, no retraction).
"""
from datetime import date, timedelta

from hope.backtest import shadow
from hope.backtest.container_runner import ERR_EXIT_PREFIX
from hope.scoring import chronic_failure as cf
from hope.scoring.chronic_failure import ChronicFailureParams, EvictionState, StrikeEvent
from hope.validator import daily_loop

P = ChronicFailureParams(strikes_to_evict=3, window_days=14)
FAIL = (False, f"{ERR_EXIT_PREFIX}1: boom")
OK = (True, None)
D = date(2026, 11, 20)


def _obs(day, hk="hk", kind=cf.KIND_CLEAN):
    return StrikeEvent(day=day, hotkey=hk, kind=kind, fault=cf.FAULT_NONE, reason=cf.REASON_NONE)


def test_a_day_before_the_floor_that_was_never_observed_is_folded_late(monkeypatch):
    days = [D + timedelta(days=i) for i in range(5)]                     # 20..24 Nov on disk
    monkeypatch.setattr(shadow, "shadow_days", lambda root: [str(d) for d in days])
    prior = [_obs(D), _obs(D + timedelta(days=1)), _obs(D + timedelta(days=3))]   # 22 Nov missed, then caught up
    today = D + timedelta(days=5)
    assert daily_loop.liveness_days_to_observe("r", prior, today) == [D + timedelta(days=3), D + timedelta(days=4)]
    assert daily_loop.liveness_late_days("r", prior, today) == [D + timedelta(days=2)]
    assert daily_loop.liveness_late_days("r", prior, today, lookback_days=2) == []    # outside the reach
    assert daily_loop.liveness_late_days("r", [], today) == []                         # a cold ledger has no floor


def test_a_late_strike_is_recorded_and_counts_toward_the_next_eviction():
    states, log = {}, []
    for d, runs in ((D, {"hk": FAIL, "b": OK}), (D + timedelta(days=2), {"hk": FAIL, "b": OK})):
        dec = cf.observe_day(states, log, d, runs, P)
        states, log = dec.states, log + list(dec.events)
    late = cf.observe_day(states, log, D + timedelta(days=1), {"hk": FAIL, "b": OK}, P, late=True)
    assert late.struck == ("hk",) and late.evicted == ()                 # three strikes, yet the late day evicts nobody
    assert [e.kind for e in late.events] == [cf.KIND_CLEAN, cf.KIND_STRIKE]   # b, hk
    log = log + list(late.events)
    assert cf.strikes_in_window(log, "hk", D + timedelta(days=3), P.window_days) == 3
    nxt = cf.observe_day(late.states, log, D + timedelta(days=3), {"hk": FAIL, "b": OK}, P)
    assert nxt.evicted == ("hk",)                                        # the next strike evicts with it counted


def test_a_clean_run_on_a_late_day_never_ends_an_eviction():
    evicted = {"hk": EvictionState(hotkey="hk", evicted_on=D + timedelta(days=5), evictions_total=1,
                                   last_eviction_on=D + timedelta(days=5), reinstate_not_before=D)}
    dec = cf.observe_day(evicted, [], D + timedelta(days=2), {"hk": (True, None)}, P, late=True)
    assert dec.reinstated == () and dec.states["hk"].evicted_on == D + timedelta(days=5)
    assert [e.kind for e in dec.events] == [cf.KIND_CLEAN]
    on_time = cf.observe_day(evicted, [], D + timedelta(days=6), {"hk": (True, None)}, P)
    assert on_time.reinstated == ("hk",)                                 # the same run on a day in order does


def test_a_late_day_never_retracts_an_eviction():
    st = {"hk": EvictionState(hotkey="hk", evicted_on=D, evictions_total=1, last_eviction_on=D)}
    log = [_obs(D, kind=cf.KIND_STRIKE)]
    dec = cf.observe_day(st, log, D, {"hk": (True, None)}, P, late=True)
    assert dec.retracted == () and dec.states["hk"].evicted_on == D
