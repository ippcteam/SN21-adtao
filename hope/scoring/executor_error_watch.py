"""Repeat executor errors per hotkey: a count for the operator, not a charge.

An `executor_error` (hope.backtest.shadow.EXECUTOR_ERROR_PREFIX) is a failure
raised inside our runner while it handled one model. It is an operator fault:
no absence charge, no strike. Because the runner reads what a miner ships, a
hotkey whose model makes it raise day after day would never be charged, so
this module counts, over a rolling window of run days:

  * hotkeys with an executor error on at least `repeat_min_days` days, with
    the exception types seen (a repeat on one hotkey points at its model);
  * days on which at least `spike_min_hotkeys` hotkeys had one (many hotkeys on
    one day points at our side).

It reads only the run records under <ledger>/pipeline_runs/, where each day's
shadow health keeps `executor_errors` {hotkey: exception type}. A day with no
record, or a record written before that field existed, is "not recorded" and
counted apart: it is neither a clean day nor an error day.

Report only. Nothing here changes a charge, a strike or a weight.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import date, timedelta

from hope.backtest.shadow import EXECUTOR_ERROR_PREFIX

WINDOW_DAYS = 14
REPEAT_MIN_DAYS = 3
SPIKE_MIN_HOTKEYS = 5


def exception_type(error: str | None) -> str | None:
    """'executor_error: KeyError: x' -> 'KeyError'; None for any other error."""
    err = str(error or "")
    if not err.startswith(EXECUTOR_ERROR_PREFIX):
        return None
    rest = err[len(EXECUTOR_ERROR_PREFIX):].strip()
    return rest.split(":", 1)[0].strip() or "unknown"


def executor_errors(results: Mapping[str, Mapping]) -> dict:
    """{hotkey: exception type} for the day's results that ended in an executor error."""
    out = {}
    for hk, r in (results or {}).items():
        kind = None if r.get("ok") else exception_type(r.get("error"))
        if kind:
            out[hk] = kind
    return out


def recorded_days(ledger_root: str, end_day: str, window_days: int = WINDOW_DAYS) -> dict:
    """{run day: {hotkey: exception type} or None} for the window ending on end_day (inclusive).
    None: no run record that day, or one without the field."""
    end = date.fromisoformat(end_day)
    out = {}
    for k in range(window_days - 1, -1, -1):
        d = (end - timedelta(days=k)).isoformat()
        path = os.path.join(ledger_root, "pipeline_runs", f"{d}.json")
        try:
            with open(path) as f:
                rec = json.load(f)
        except (OSError, ValueError):
            out[d] = None
            continue
        health = ((rec.get("stages") or {}).get("shadow") or {}).get("health") or {}
        errs = health.get("executor_errors")
        out[d] = dict(errs) if isinstance(errs, dict) else None
    return out


def watch(days: Mapping[str, Mapping | None], repeat_min_days: int = REPEAT_MIN_DAYS,
          spike_min_hotkeys: int = SPIKE_MIN_HOTKEYS) -> dict:
    """The repeat hotkeys and the spike days over `days` (recorded_days' shape). Pure."""
    per_hotkey: dict = {}
    spikes = []
    for d in sorted(days):
        errs = days[d]
        if errs is None:
            continue
        for hk, kind in errs.items():
            seen = per_hotkey.setdefault(hk, {"days": [], "types": {}})
            seen["days"].append(d)
            seen["types"][kind] = seen["types"].get(kind, 0) + 1
        if len(errs) >= spike_min_hotkeys:
            spikes.append({"day": d, "hotkeys": len(errs)})
    repeat = [{"hotkey": hk, "days": v["days"], "types": v["types"]}
              for hk, v in per_hotkey.items() if len(v["days"]) >= repeat_min_days]
    repeat.sort(key=lambda x: (-len(x["days"]), x["hotkey"]))
    return {"window_days": len(days),
            "days_recorded": sum(1 for v in days.values() if v is not None),
            "repeat_min_days": repeat_min_days, "repeat": repeat,
            "spike_min_hotkeys": spike_min_hotkeys, "spike_days": spikes,
            "hotkeys_with_any": len(per_hotkey)}


def problems(report: Mapping, today: str) -> list:
    """Plain lines for the run's problems list (no hotkeys: the heartbeat carries counts). The operator's watcher
    alerts on these, so each names only what happened today: a repeat hotkey that hit an executor error again
    today, and a spike on its own day. The window's full repeats and spikes stay in the report."""
    out = []
    again = [r for r in report.get("repeat") or [] if today in r["days"]]
    if again:
        out.append(f"{len(again)} hotkey(s) hit an executor error today and on "
                   f"{report['repeat_min_days']}+ of the last {report['window_days']} run days")
    for s in report.get("spike_days") or []:
        if s["day"] == today:
            out.append(f"executor errors on {s['hotkeys']} hotkeys on {s['day']}: check our runner")
    return out
