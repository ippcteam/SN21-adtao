"""While the day's basket is not ready, the executor looks again every minute, without counting a failed run
(19 Dec 2026). From 5 to 18 Dec the failure backoff (5, 10, 20, then 30 minutes) added 6-15 minutes after the
basket had landed. After 90 minutes of waiting the tries count as failed runs again, so a basket that never comes
is still backed off and reported."""
from datetime import datetime, timedelta, timezone

from scripts import executor_daemon as d

T0 = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)


def test_the_daemon_and_the_pipeline_agree_on_the_code():
    from scripts.run_daily_pipeline import EXIT_BASKET_NOT_READY
    assert d.BASKET_NOT_READY_RC == EXIT_BASKET_NOT_READY
    assert EXIT_BASKET_NOT_READY not in (0, 1)


def test_a_basket_not_ready_is_looked_at_again_in_a_minute_and_not_counted():
    failures, since, wait, waiting = d.after_tick(d.BASKET_NOT_READY_RC, False, 0, None, T0)
    assert (failures, since, wait, waiting) == (0, T0, 60, True)
    failures, since, wait, waiting = d.after_tick(d.BASKET_NOT_READY_RC, False, failures, since,
                                                  T0 + timedelta(minutes=45))
    assert (failures, since, wait, waiting) == (0, T0, 60, True)    # the wait runs from the first look
    assert not d.should_alert(failures)


def test_after_90_minutes_of_waiting_the_tries_count_as_failed_runs():
    later = T0 + timedelta(minutes=90)
    failures, since, wait, waiting = d.after_tick(d.BASKET_NOT_READY_RC, False, 0, T0, later)
    assert waiting is False and failures == 1 and since == T0
    assert wait == d.next_wait(1)
    failures, _, wait, _ = d.after_tick(d.BASKET_NOT_READY_RC, False, failures, since, later + timedelta(minutes=5))
    assert failures == 2 and d.should_alert(2) and wait == d.next_wait(2)


def test_a_run_that_lands_ends_the_wait():
    failures, since, wait, waiting = d.after_tick(0, False, 0, T0, T0 + timedelta(minutes=12))
    assert (failures, since, waiting) == (0, None, False) and wait == d.next_wait(0)


def test_another_failure_in_the_same_tick_still_counts():
    """A catch-up day that failed this tick is backed off as before, even while today's basket is awaited."""
    failures, _, wait, waiting = d.after_tick(d.BASKET_NOT_READY_RC, True, 0, None, T0)
    assert waiting is False and failures == 1 and wait == d.next_wait(1)


def test_a_failed_run_is_backed_off_as_before():
    failures, since, wait, waiting = d.after_tick(1, True, 2, None, T0)
    assert (failures, since, waiting) == (3, None, False) and wait == d.next_wait(3)


def test_the_poll_and_its_limit_are_settings():
    assert d.basket_poll_wait(0, poll_s=30, max_s=600) == 30
    assert d.basket_poll_wait(599, poll_s=30, max_s=600) == 30
    assert d.basket_poll_wait(600, poll_s=30, max_s=600) is None
