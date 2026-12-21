"""Settled outcomes over HTTP — so the loop's host needs no database login.

The daily loop must know what actually happened to each advertising account
before it can score anything, and that lives in the operator's database. The
natural host for the loop is the public-facing validator, and putting database
credentials there to read a few columns is a poor trade.

The loop already takes its outcomes provider as an argument, so this is a
different provider rather than a different architecture. The validator holds an
API key to one read-only endpoint instead of a login to a database.
"""

import json
from datetime import date
from unittest.mock import patch

import pytest

from hope.scoring.settle_day_flow import SettledHorizon, http_outcomes_provider

PAYLOAD = {"outcomes": [
    {"episode_id": "28935", "horizon_days": 7,
     "cost_delta_pct": -0.0396, "conversions_delta_pct": 0.38,
     "efficiency_delta_pct": -0.304, "finalized_on": "2026-08-18",
     "goal_basis": "cpa"},
    {"episode_id": "28938", "horizon_days": 28,
     "cost_delta_pct": 0.12, "conversions_delta_pct": -0.05,
     "efficiency_delta_pct": 0.18, "finalized_on": "2026-09-08",
     "goal_basis": "conversion_value"},
]}


class _Resp:
    def __init__(self, body): self._b = json.dumps(body).encode()
    def read(self): return self._b
    def __enter__(self): return self
    def __exit__(self, *a): return False


def test_it_returns_the_same_shape_as_the_database_provider():
    """The two must be interchangeable — the scoring path cannot be allowed to
    behave differently depending on where the truth came from."""
    with patch("urllib.request.urlopen", return_value=_Resp(PAYLOAD)):
        rows = http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18))

    assert all(isinstance(r, SettledHorizon) for r in rows)
    assert rows[0].episode_id == "28935"
    assert rows[0].horizon_days == 7
    assert rows[0].finalized_on == date(2026, 8, 18)
    assert rows[0].goal_basis == "cpa"
    assert rows[1].horizon_days == 28
    assert rows[1].goal_basis == "conversion_value"


def test_the_api_key_is_sent_and_the_day_is_the_filter():
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["key"] = req.get_header("X-api-key")
        return _Resp(PAYLOAD)

    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example/", "secret")(date(2026, 8, 18))

    assert captured["key"] == "secret"
    assert "settled_on_or_before=2026-08-18" in captured["url"]
    assert captured["url"].startswith("https://api.example/internal/")


def test_a_missing_goal_basis_defaults_to_cpa():
    """Preserves the pre-v2 behaviour, where efficiency was always CPA."""
    thin = {"outcomes": [dict(PAYLOAD["outcomes"][0])]}
    thin["outcomes"][0].pop("goal_basis")
    with patch("urllib.request.urlopen", return_value=_Resp(thin)):
        rows = http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18))
    assert rows[0].goal_basis == "cpa"


def test_an_empty_day_is_not_an_error():
    with patch("urllib.request.urlopen", return_value=_Resp({"outcomes": []})):
        assert http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18)) == []


def test_a_failing_endpoint_raises_rather_than_scoring_a_partial_day():
    """Silently scoring whatever arrived would write receipts that never settle
    correctly, and receipts are not rewritable."""
    import urllib.error

    err = urllib.error.HTTPError("u", 503, "down", None, None)
    with patch("urllib.request.urlopen", side_effect=err), pytest.raises(RuntimeError, match="cannot score"):
        http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18))


def test_the_request_is_bounded_to_the_lookback_window():
    """Every settled row ever was 140k rows / 35 MB and ~85% of it discarded
    by the entered markers. The default asks only for rows finalized in the
    last OUTCOMES_LOOKBACK_DAYS; None keeps the unbounded request."""
    from datetime import timedelta

    from hope.scoring.settle_day_flow import OUTCOMES_LOOKBACK_DAYS
    captured = {}

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        return _Resp(PAYLOAD)

    monday = date(2026, 9, 14)
    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example", "k")(monday)
    after = monday - timedelta(days=OUTCOMES_LOOKBACK_DAYS)
    assert f"finalized_after={after.isoformat()}" in captured["url"]
    assert "settled_on_or_before=2026-09-14" in captured["url"]

    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example", "k", lookback_days=None)(monday)
    assert "finalized_after" not in captured["url"]


def _windows(urls):
    """(finalized_after or None, settled_on_or_before) of each request, in order."""
    from urllib.parse import parse_qs, urlparse
    out = []
    for u in urls:
        q = parse_qs(urlparse(u).query)
        out.append((q.get("finalized_after", [None])[0], q["settled_on_or_before"][0]))
    return out


def test_sunday_is_the_weekly_unbounded_fetch():
    """A row never entered for longer than the window (an outage) must still
    enter late rather than never; the markers make the extra rows a no-op.
    Since 21 Dec 2026 the whole range is asked for in pieces (below), so the
    first piece is the one with no lower bound."""
    from hope.scoring.settle_day_flow import full_fetch_day
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _Resp(PAYLOAD)

    sunday = date(2026, 9, 13)
    assert full_fetch_day(sunday) and not full_fetch_day(date(2026, 9, 14))
    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example", "k")(sunday)
    assert "finalized_after" not in urls[0]


def test_sundays_full_fetch_comes_in_pieces_that_cover_every_day_once():
    """20 Dec 2026: the unbounded Sunday request had grown to 350,586 rows and
    reached the executor as HTTP 520, so no miner was scored that day. The same
    range is now asked for in pieces of at most FULL_FETCH_PIECE_DAYS: the first
    has no lower bound, each next one starts where the last ended (the endpoint's
    finalized_after is exclusive, settled_on_or_before inclusive), and the last
    ends on the day, so together they are exactly the unbounded answer."""
    from datetime import date as _d, timedelta

    from hope.scoring.settle_day_flow import FULL_FETCH_FLOOR, FULL_FETCH_PIECE_DAYS
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _Resp({"outcomes": []})

    sunday = date(2026, 12, 27)
    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example", "k")(sunday)
    w = _windows(urls)
    assert len(w) > 1
    assert w[0] == (None, FULL_FETCH_FLOOR.isoformat())
    assert w[-1][1] == sunday.isoformat()
    for (a_prev, b_prev), (a, b) in zip(w, w[1:]):
        assert a == b_prev
        assert 0 < (_d.fromisoformat(b) - _d.fromisoformat(a)).days <= FULL_FETCH_PIECE_DAYS
    assert all(f"settled_on_or_before={sunday.isoformat()}" not in u for u in urls[:-1])
    assert sunday - FULL_FETCH_FLOOR > timedelta(days=FULL_FETCH_PIECE_DAYS)


def test_sundays_pieces_return_every_row_and_the_days_censored_counts():
    """The rows of all pieces are returned together; the censored counts are the
    last piece's, the only one asked for the day itself."""
    from hope.scoring.settle_day_flow import last_censored_counts
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req.full_url)
        n = len(calls)
        row = dict(PAYLOAD["outcomes"][0], episode_id=f"e{n}")
        return _Resp({"outcomes": [row], "censored_on_day": {"left_system": n}})

    with patch("urllib.request.urlopen", fake_urlopen):
        rows = http_outcomes_provider("https://api.example", "k")(date(2026, 12, 27))
    assert [r.episode_id for r in rows] == [f"e{i}" for i in range(1, len(calls) + 1)]
    assert last_censored_counts() == {"left_system": len(calls)}


def test_a_failing_piece_fails_the_whole_sunday():
    """One piece missing would score a partial day: the whole fetch raises."""
    import urllib.error
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(1)
        if len(calls) == 3:
            raise urllib.error.HTTPError("u", 520, "edge", None, None)
        return _Resp({"outcomes": []})

    with patch("urllib.request.urlopen", fake_urlopen), pytest.raises(RuntimeError, match="cannot score"):
        http_outcomes_provider("https://api.example", "k")(date(2026, 12, 27))


def test_a_weekday_is_still_one_bounded_request():
    from hope.scoring.settle_day_flow import OUTCOMES_LOOKBACK_DAYS
    from datetime import timedelta
    urls = []

    def fake_urlopen(req, timeout=None):
        urls.append(req.full_url)
        return _Resp(PAYLOAD)

    monday = date(2026, 12, 28)
    with patch("urllib.request.urlopen", fake_urlopen):
        http_outcomes_provider("https://api.example", "k")(monday)
    assert _windows(urls) == [((monday - timedelta(days=OUTCOMES_LOOKBACK_DAYS)).isoformat(), monday.isoformat())]


def test_the_lookback_is_wider_than_the_index_window():
    """A row measured late must still find its predictions: the outcomes
    window has to reach at least as far back as the shadow-day window."""
    from hope.scoring.settle_day_flow import INDEX_LOOKBACK_DAYS, OUTCOMES_LOOKBACK_DAYS
    assert OUTCOMES_LOOKBACK_DAYS >= INDEX_LOOKBACK_DAYS


def test_the_conversion_counts_reach_the_count_score():
    """The endpoint sends expected and actual conversions when the conversions %
    is missing; without them the count score never applies to the HTTP path."""
    body = {"outcomes": [
        {"episode_id": "e1", "horizon_days": 28, "cost_delta_pct": 0.1,
         "conversions_delta_pct": None, "efficiency_delta_pct": None,
         "finalized_on": "2026-11-02", "goal_basis": "cpa",
         "expected_conversions": 1.4, "actual_conversions": 0},
        PAYLOAD["outcomes"][0]]}
    with patch("urllib.request.urlopen", return_value=_Resp(body)):
        small, usual = http_outcomes_provider("https://api.example", "k")(date(2026, 11, 2))
    assert (small.expected_conversions, small.actual_conversions) == (1.4, 0.0)
    assert small.conversions_delta_pct is None and small.cost_delta_pct == 0.1
    assert usual.expected_conversions is None and usual.actual_conversions is None


def test_censored_counts_reach_the_receipt_over_http():
    """4 Nov 2026: only the database reader filled the receipt's `censored`,
    so every receipt the executor wrote over HTTP said {} (a miner found it)."""
    from hope.scoring.settle_day_flow import last_censored_counts
    body = dict(PAYLOAD, censored_on_day={"left_system": 4, "spend_inactive": 9})
    with patch("urllib.request.urlopen", return_value=_Resp(body)):
        http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18))
    assert last_censored_counts() == {"left_system": 4, "spend_inactive": 9}


def test_an_operator_without_the_field_reads_as_nothing_censored():
    """An older operator sends no `censored_on_day`; the last day's counts must
    not carry over into this day's receipt."""
    from hope.scoring.settle_day_flow import last_censored_counts
    with patch("urllib.request.urlopen", return_value=_Resp(
            dict(PAYLOAD, censored_on_day={"left_system": 1}))):
        http_outcomes_provider("https://api.example", "k")(date(2026, 8, 18))
    with patch("urllib.request.urlopen", return_value=_Resp(PAYLOAD)):
        http_outcomes_provider("https://api.example", "k")(date(2026, 8, 19))
    assert last_censored_counts() == {}
