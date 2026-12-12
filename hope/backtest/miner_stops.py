"""A miner can stop its own model: `sn21-model:v1:stop` committed on chain.

A hotkey whose latest commitment is the stop commitment is not run from the
first daily run that reads it: no score, no pay, no absence charge, no seat.
Its past scores are kept and age as they do for any model. It stays stopped
for at least MIN_DAYS run days; from then on, the first run that sees a model
commitment from it (made after the stop) runs that model, if it is admitted,
as on any day. A stop committed again while stopped changes nothing.
The chain keeps only each hotkey's latest commitment, so a model commitment
seen while a stop is open was made after it.

Only the hotkey's owner can write its commitment, so the chain is the proof
of who asked; no other request is needed. Off until the notice sets the date
(SN21_MINER_STOP_FROM, YYYY-MM-DD). With the switch unset, or before its
date, nobody is stopped on any day: unsetting it ends every stop at once.

The record lives in the ledger (registry/_miner_stops.json):
  through  the last run day decided
  periods  hotkey -> [{"from": run day, "block": stop block,
                       "to": first run day it runs again, or None}]
Only the first run of a run day decides it: a resumed or repeated pass over
the same run day, and a catch-up over an earlier one, read the record as it
is and never change it. A chain read that returns nothing ends no stop: a stop
ends only on a model commitment the run actually saw.
"""

from __future__ import annotations

import json
import os
from datetime import date, timedelta

from hope.backtest.model_registry import MODEL_COMMIT_PREFIX

STOP_COMMITMENT = MODEL_COMMIT_PREFIX + "stop"
SWITCH_ENV = "SN21_MINER_STOP_FROM"
RECORD = os.path.join("registry", "_miner_stops.json")
MIN_DAYS = 7


def is_stop(raw) -> bool:
    """True for exactly the stop commitment (surrounding spaces ignored)."""
    return isinstance(raw, str) and raw.strip() == STOP_COMMITMENT


def switch_date(environ=os.environ) -> str | None:
    """The first run day a stop is honoured (YYYY-MM-DD), or None when unset or unreadable."""
    raw = (environ.get(SWITCH_ENV) or "").strip()
    try:
        return date.fromisoformat(raw).isoformat() if raw else None
    except ValueError:
        return None


def enabled(run_day: str, environ=os.environ) -> bool:
    start = switch_date(environ)
    return bool(start) and str(run_day)[:10] >= start


def empty() -> dict:
    return {"through": None, "periods": {}}


def load(root: str) -> dict:
    """The record; an empty one when there is none yet (or it is unreadable)."""
    try:
        with open(os.path.join(root, RECORD)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) and "periods" in data else empty()
    except (OSError, ValueError):
        return empty()


def save(root: str, record: dict) -> None:
    path = os.path.join(root, RECORD)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(record, f, indent=1, sort_keys=True)
    os.replace(path + ".tmp", path)


def _open(periods: list) -> dict | None:
    return next((p for p in periods if p.get("to") is None), None)


def restart_from(period: dict) -> str:
    """The first run day a stopped hotkey can run again."""
    return (date.fromisoformat(period["from"]) + timedelta(days=MIN_DAYS)).isoformat()


def decide(record: dict, commitments: dict, run_day: str) -> dict:
    """The record with run day `run_day` decided. commitments: hotkey ->
    (block, raw) as the run read them from chain. Pure."""
    d = str(run_day)[:10]
    periods = {hk: [dict(p) for p in ps] for hk, ps in (record.get("periods") or {}).items()}
    for hk, value in sorted((commitments or {}).items()):
        try:
            block, raw = value
            block = int(block or 0)
        except (TypeError, ValueError):
            continue
        mine = periods.get(hk) or []
        current = _open(mine)
        if is_stop(raw):
            if current is None:
                mine.append({"from": d, "block": block, "to": None})
                periods[hk] = mine
        elif current is not None and d >= restart_from(current):
            current["to"] = d
    return {**record, "periods": periods, "through": d}


def stopped_on(record: dict, run_day: str) -> frozenset:
    """Hotkeys stopped on run day `run_day`."""
    d = str(run_day)[:10]
    return frozenset(hk for hk, ps in (record.get("periods") or {}).items()
                     if any(p["from"] <= d and (p.get("to") is None or d < p["to"]) for p in ps))


def apply(root: str, commitments: dict, run_day: str, environ=os.environ,
          save_it: bool = True) -> frozenset:
    """The run's step: decide the run day if it is the first run of a new day
    (and the switch is on), then return the hotkeys stopped on it."""
    d = str(run_day)[:10]
    if not enabled(d, environ):
        return frozenset()
    record = load(root)
    through = record.get("through")
    if through is None or d > through:
        record = decide(record, commitments, d)
        if save_it:
            save(root, record)
    return stopped_on(record, d)


def stopped_hotkeys(root: str, run_day, environ=os.environ) -> frozenset:
    """Hotkeys not run on run day `run_day` because they stopped: neither
    charged for absence nor paid nor seated. None while the switch is off."""
    d = str(run_day)[:10]
    return stopped_on(load(root), d) if enabled(d, environ) else frozenset()


def status(record: dict, hotkey: str, raw, run_day: str) -> dict | None:
    """What the status feed shows for one hotkey while the rule is in force:
    stopped (with its first day and the first day it can run again), a stop
    committed that the next run will honour, or None."""
    current = _open((record.get("periods") or {}).get(hotkey) or [])
    if current is not None:
        return {"status": "stopped", "stopped_from": current["from"],
                "can_restart_from": restart_from(current)}
    if is_stop(raw):
        return {"status": "stopped", "stopped_from": None,
                "can_restart_from": None}
    return None
