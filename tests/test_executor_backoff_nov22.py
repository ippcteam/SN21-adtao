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


def test_the_second_failure_in_a_row_alerts_then_every_sixth():
    from scripts.executor_daemon import should_alert
    assert [n for n in range(1, 21) if should_alert(n)] == [2, 8, 14, 20]


def test_the_failed_heartbeat_is_not_ok_and_names_the_failures():
    from scripts.executor_daemon import failure_heartbeat
    body = failure_heartbeat("2026-11-21", 2, 600)
    assert body["day"] == "2026-11-21" and body["ok"] is False
    assert body["summary"]["failed_stages"] == ["run"]
    assert "failed 2 times in a row" in body["summary"]["problems"][0]
    assert "10 min" in body["summary"]["problems"][0]
