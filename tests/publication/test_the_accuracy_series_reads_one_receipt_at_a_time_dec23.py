"""The accuracy series reads one receipt at a time (23 Dec 2026).

The mirror step built the accuracy series from a list of every published
receipt's entries, one dict per scored prediction since launch. It grew with
every day and every basket, and on 23 Dec 2026 it took the executor's mirror
step to 15.7 GB on a 16 GB plan (a read-only probe on the executor passed
9 GB inside this one call). The receipts are now streamed through the roll-up,
which keeps only the winning model's scores, so memory stays near one receipt
whatever the number of days published, and the points are the same.
"""

import json
import os
import tracemalloc
from datetime import date, timedelta

from hope.publication import series_feed
from hope.publication.series_feed import build_series_document, iter_receipt_metrics
from hope.publication.winner_series import roll_up
from hope.scoring.daily_score_flow import WeightedEntry
from hope.scoring.standing_ledger import append_entries

DAYS = 60
ENTRIES_PER_DAY = 4000
FIRST = date(2026, 8, 3)                 # a Monday


def _write_receipt(root, day, entries):
    d = os.path.join(root, "receipts")
    os.makedirs(d, exist_ok=True)
    envelope = {"document": {"feed": "daily_receipt", "as_of": str(day),
                             "metrics": {"entries": entries}},
                "sha256": "0" * 64}
    with open(os.path.join(d, f"{day}.json"), "w") as f:
        json.dump(envelope, f)


def _ledger(root):
    for i in range(DAYS):
        day = FIRST + timedelta(days=i)
        _write_receipt(root, day, [
            {"episode_id": f"e{i}-{j}", "horizon_days": (7, 14, 28)[j % 3],
             "miner": f"hk{j % 40:02d}", "score": round((j % 97) / 97, 6),
             "finalized_on": str(day), "prediction": {"cost_delta_pct": {"p50": 0.01 * j}}}
            for j in range(ENTRIES_PER_DAY)])
    # hk01 leads every week; hk02 trails
    for i in range(0, DAYS, 7):
        day = FIRST + timedelta(days=i)
        append_entries(root, [WeightedEntry(miner=m, episode_id=f"s{i}{m}", horizon_days=7,
                                            score=s, weight=1.0, entered_on=day)
                              for m, s in (("hk01", 0.9), ("hk02", 0.4))])


def test_the_series_holds_about_one_receipt_not_every_published_day(tmp_path):
    root = str(tmp_path)
    _ledger(root)
    one_day = os.path.getsize(os.path.join(root, "receipts", f"{FIRST}.json"))

    tracemalloc.start()
    doc = build_series_document(root)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert doc["points"] and {p["winner"] for p in doc["points"]} == {"hk01"}
    # Measured: streaming peaks near 11 times one day's file (one parsed
    # receipt), the same at 20 or 60 days; holding every day's entries peaked
    # near 120 times it at 60 days and grows with each day.
    assert peak < 20 * one_day, (peak, one_day)


def test_the_receipts_are_read_only_when_the_roll_up_reaches_them(tmp_path, monkeypatch):
    root = str(tmp_path)
    for i in range(3):
        day = FIRST + timedelta(days=i)
        _write_receipt(root, day, [{"miner": "hkA", "score": 0.5, "horizon_days": 7,
                                    "finalized_on": str(day)}])
    reads = []
    from hope.scoring import standing_method
    real = standing_method._entries_of
    monkeypatch.setattr(standing_method, "_entries_of",
                        lambda path: reads.append(path) or real(path))

    receipts = iter_receipt_metrics(root)
    assert reads == []
    next(receipts)
    assert len(reads) == 1


def test_streaming_gives_the_same_points_as_the_whole_list(tmp_path):
    root = str(tmp_path)
    _ledger(root)
    weeks = {}
    standings = {}
    for i in range(DAYS):
        week = date.fromisoformat(str(FIRST + timedelta(days=i))).isocalendar()
        key = f"{week[0]}-W{week[1]:02d}"
        standings[key] = {"hk01": 0.9, "hk02": 0.4, "hk03": 0.9}
        weeks[key] = {"hk01": 5, "hk03": 2}

    whole = roll_up(list(iter_receipt_metrics(root)), standings, weeks)
    streamed = roll_up(iter_receipt_metrics(root), standings, weeks)

    assert [p.as_dict() for p in streamed] == [p.as_dict() for p in whole]
    assert whole and {p.winner for p in whole} == {"hk01"}   # tie on 0.9 broken by evidence
    assert series_feed.build_series_document(root)["points"]
