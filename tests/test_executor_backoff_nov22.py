"""22 Nov 2026: after failed runs in a row the executor waits longer before the next try (5, 10, 20, then every
30 min), so a run that fails by overloading the backend can't hit it every 5 minutes for hours (21 Nov), and it
never gives up on the day."""
from scripts.executor_daemon import next_wait


def test_a_clean_tick_waits_the_normal_interval():
    assert next_wait(0, interval_s=300, max_s=1800) == 300


def test_each_failure_in_a_row_doubles_the_wait_up_to_the_ceiling():
    assert [next_wait(n, interval_s=300, max_s=1800) for n in range(1, 7)] == [300, 600, 1200, 1800, 1800, 1800]


def test_the_wait_never_drops_below_the_interval_when_the_ceiling_is_lower():
    assert next_wait(3, interval_s=3600, max_s=1800) == 3600
