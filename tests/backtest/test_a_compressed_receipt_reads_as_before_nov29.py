"""An old receipt kept compressed reads exactly as before (YMupX0du, 29 Nov 2026).

The executor's disk fills with receipts that every published day's readers still need (copy precedence, the
copy check's day list, the series, the API, the mirror, the performance page, the verifier). Old ones are kept as
<day>.json.gz; each reader goes through hope.ledger_files, so every answer below is the same with the old days
compressed as with them plain. A reader that still listed '*.json' would lose those days silently, which would
change who is paid.
"""
import asyncio
import json
import os
import shutil
import sys
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hope import ledger_files
from hope.backtest import ledger_compress as LC
from hope.publication import mirror_sync, series_feed
from hope.publication.daily_accuracy_runner import publish_day
from hope.publication.receipt_feed import receipt_path, run_daily_receipt
from hope.scoring import standing_method as SM
from hope.scoring.daily_score_flow import HorizonResult
from hope.scoring.model_line import row_digests
from hope.scoring.settle_day_flow import SettledHorizon, score_entry_v2
from hope.validator import daily_stream_weights as W
from hope.validator.api import daily as api
from scripts import run_daily_pipeline as rdp

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
from verify_day import verify_day

KEY = Ed25519PrivateKey.generate()
V2 = {"SN21_SETTLE_SCORING_V2": "true"}
DAYS = [date(2026, 9, 1) + timedelta(days=i) for i in range(4)]
TODAY = date(2026, 11, 29)
LINEAGE_ON = {"SN21_LINEAGE_CORR_MIN": "0.98", "SN21_LINEAGE_SIGN_MIN": "0.95", "SN21_LINEAGE_DISTANCE_MAX": "0.05",
              "SN21_LINEAGE_DISAGREE_MAX": "0.10", "SN21_LINEAGE_PARAMS_VERSION": "test-v1"}
APPLY = {LC.APPLY_ENV: "1", LC.DAYS_ENV: "86"}   # 1-3 Sep are older than 86 days on 29 Nov; 4 Sep is not


def _pred(p50):
    return {m: {"p10": p50 - 0.3, "p50": p50, "p90": p50 + 0.3}
            for m in ("cost_delta_pct", "conversions_delta_pct", "efficiency_delta_pct")}


def _publish(root, day):
    outcomes = [SettledHorizon(f"ep{i}", 7, 0.4, 0.2, -0.1, day) for i in range(4)]
    # bob runs alice's model: the copy check must group them on every day, compressed or not
    index = {o.episode_id: {"alice": {"7": _pred(0.4)}, "bob": {"7": _pred(0.4)}, "carol": {"7": _pred(0.1)}}
             for o in outcomes}
    results = [HorizonResult(o.episode_id, 7, m, score_entry_v2(index[o.episode_id][m]["7"], {
        "cost_delta_pct": 0.4, "conversions_delta_pct": 0.2, "efficiency_delta_pct": -0.1}), day)
        for o in outcomes for m in ("alice", "bob", "carol")]
    rec = run_daily_receipt(root, day, outcomes, index, results, {}, KEY, f"{day}T00:00:00Z", environ=V2)
    publish_day(root, day, results, KEY, f"{day}T00:00:00Z", receipt_sha256=rec.sha256)


@pytest.fixture(autouse=True)
def _no_chain(monkeypatch):
    # The mirror's registration-status item opens a subtensor; the receipt items are what this checks.
    from hope.publication import registration_status_feed
    monkeypatch.setattr(registration_status_feed, "build_registration_status_document", lambda root: {})


@pytest.fixture
def ledgers(tmp_path):
    plain = str(tmp_path / "plain")
    for d in DAYS:
        _publish(plain, d)
    SM.ensure_standing_indexes(plain)
    packed = str(tmp_path / "packed")
    shutil.copytree(plain, packed)
    out = LC.run_ledger_compress(packed, TODAY, APPLY)
    assert out["done"] == 3 and out["failed"] == []
    return plain, packed


def _answers(root):
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(validator={"ledger_root": root})))
    stats: dict = {}
    after = DAYS[-1] + timedelta(days=1)
    return {
        "standing_files": [(d, os.path.basename(p)) for d, p in SM._receipt_files(root, after, 120)],
        "standing_entries": [SM._entries_of(receipt_path(root, str(d))) for d in DAYS],
        "standings": SM.load_relative_entries(root, after, environ={}, window_days=120),
        "series_days": series_feed.published_receipt_days(root),
        "series": list(series_feed.iter_receipt_metrics(root)),
        "mirror_days": mirror_sync._feed_days(root, "receipts"),
        "mirror": [it for it in mirror_sync.build_mirror_items(root) if "/receipt" in it["path"]],
        "one_payer": (W.one_payer_suppression_from_receipts(root, after, {}, stats), stats),
        "fingerprints": [W._load_day_fingerprints(root, str(d)) for d in DAYS],
        "api_receipt": [asyncio.run(api.get_receipt(str(d), req)) for d in DAYS],
        "api_index": asyncio.run(api.get_index(req)),
        "verify": [verify_day(root, str(d))["ok"] for d in DAYS],
        # copy precedence: first appearance over every day, the judged day's predictions read whole
        "lineage": [W.lineage_from_receipts(root, d, LINEAGE_ON, seen) for d in (DAYS[1], after)
                    for seen in [{}]],
        "lineage_first_seen": _first_seen(root, after),
        "performance_page": list(rdp._load_receipt_entries(root)),
        "model_line": [row_digests(root, str(d), ["alice", "bob", "carol"], {}) for d in DAYS],
    }


def _first_seen(root, day):
    seen: dict = {}
    W.lineage_from_receipts(root, day, LINEAGE_ON, seen)
    return seen


def test_every_reader_answers_the_same_with_old_receipts_compressed(ledgers):
    plain, packed = ledgers
    names = sorted(os.listdir(os.path.join(packed, "receipts")))
    assert [n for n in names if n.endswith(".gz")] == [f"{d}.json.gz" for d in DAYS[:3]]
    assert f"{DAYS[0]}.json" not in names
    a, b = _answers(plain), _answers(packed)
    for key in a:
        assert a[key] == b[key], key
    assert b["one_payer"][0] == frozenset({"bob"})
    assert b["lineage_first_seen"] and b["performance_page"] and b["standings"]
    assert all(b["verify"])


def test_the_standing_index_is_kept_not_rebuilt(ledgers, monkeypatch):
    _, packed = ledgers
    monkeypatch.setattr(SM, "_rows_of", lambda path: pytest.fail(f"parsed {path} again"))
    assert SM.ensure_standing_indexes(packed) == 0
    assert SM._entries_of(receipt_path(packed, str(DAYS[0])))


def test_a_compressed_day_is_never_published_again(ledgers):
    _, packed = ledgers
    with pytest.raises(FileExistsError):
        _publish(packed, DAYS[0])


def test_the_compressed_copy_holds_the_same_bytes(tmp_path):
    root = str(tmp_path)
    _publish(root, DAYS[0])
    p = receipt_path(root, str(DAYS[0]))
    raw = open(p, "rb").read()
    LC.compress_one(p)
    import gzip
    assert gzip.open(p + ".gz", "rb").read() == raw
    assert not os.path.exists(p) and not os.path.exists(p + ".gz.tmp")


def test_a_copy_that_does_not_read_back_the_same_leaves_the_receipt(tmp_path, monkeypatch):
    root = str(tmp_path)
    _publish(root, DAYS[0])
    p = receipt_path(root, str(DAYS[0]))
    monkeypatch.setattr(LC, "_sha256_of", lambda stream: "0" * 64)
    out = LC.run_ledger_compress(root, TODAY, APPLY)
    assert out["done"] == 0 and len(out["failed"]) == 1
    assert os.path.exists(p) and not os.path.exists(p + ".gz") and not os.path.exists(p + ".gz.tmp")


def test_the_dry_run_writes_nothing_and_counts_what_is_due(tmp_path):
    root = str(tmp_path)
    for d in DAYS:
        _publish(root, d)
    before = sorted(os.listdir(os.path.join(root, "receipts")))
    out = LC.run_ledger_compress(root, TODAY, {LC.DAYS_ENV: "86"})
    assert out["mode"] == "dry run" and out["due"] == 3 and out["done"] == 0
    assert 0 < out["sample"]["ratio"] < 1
    assert sorted(os.listdir(os.path.join(root, "receipts"))) == before


def test_no_more_than_the_limit_a_run_oldest_first(tmp_path):
    root = str(tmp_path)
    for d in DAYS:
        _publish(root, d)
    out = LC.run_ledger_compress(root, TODAY, {**APPLY, LC.MAX_ENV: "2"})
    assert out["done"] == 2
    gz = sorted(n for n in os.listdir(os.path.join(root, "receipts")) if n.endswith(".gz"))
    assert gz == [f"{d}.json.gz" for d in DAYS[:2]]


def test_a_reader_finds_the_receipt_while_it_is_being_compressed(tmp_path):
    root = str(tmp_path)
    _publish(root, DAYS[0])
    p = receipt_path(root, str(DAYS[0]))
    want = json.load(open(p))
    shutil.copy(p, p + ".tmp-copy")
    import gzip
    with open(p + ".tmp-copy", "rb") as src, gzip.open(p + ".gz", "wb") as dst:
        dst.write(src.read())
    assert json.load(ledger_files.open_text(p)) == want      # both there: the plain file
    os.remove(p)
    assert json.load(ledger_files.open_text(p)) == want      # only the .gz
    assert ledger_files.listdir(os.path.dirname(p)).count(os.path.basename(p)) == 1


def test_every_compressed_receipt_can_be_restored_as_it_was(ledgers, monkeypatch):
    plain, packed = ledgers
    assert LC.main(["--restore", "--ledger-root", packed]) == 0       # lists only
    assert len(LC.compressed(packed)) == 3
    assert LC.main(["--restore", "--apply", "--ledger-root", packed]) == 0
    assert LC.compressed(packed) == []
    for d in DAYS:
        a, b = receipt_path(plain, str(d)), receipt_path(packed, str(d))
        assert open(a, "rb").read() == open(b, "rb").read()
    monkeypatch.setattr(SM, "_rows_of", lambda path: pytest.fail(f"parsed {path} again"))
    assert SM.ensure_standing_indexes(packed) == 0                    # the index followed it back
