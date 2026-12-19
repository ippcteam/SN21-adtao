"""M3 — shadow mode: models run daily against live baskets while the legacy
flow still pays. Launch day becomes a switch of which standings drive
weights, not a big-bang (transition plan §4, Phase M3).

Storage: append-only JSONL per day under a shadow ledger dir, each day's
file finalized with a rail-attested document (hash-chained via the D11
rail) — auditability without a DB migration, trivially migrated later.

Pure orchestration core: I/O boundaries injected (basket provider, model
registry, runner, clock strings). The daily entrypoint stitches:
  basket episodes -> run each admitted model -> record predictions ->
  (later, when horizons settle) score -> D13 shadow standings.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from hope import ledger_files
from hope.backtest.container_runner import RunResult
from hope.publication.rail import attest, build_document, document_sha256
from hope.scoring.episode_average import ScoredEpisode, standing


@dataclass(frozen=True)
class ShadowModel:
    hotkey: str
    image_digest: str          # what runs (docker mode) …
    admitted_at: str           # ISO date of gate pass


def shadow_dir(root: str, day: str) -> str:
    return os.path.join(root, "shadow", day)


# Day-level marker: proof the subnet ATTEMPTED the day, written even when
# zero models were admitted. Without it an empty/absent day directory is
# ambiguous between "nobody ran" and "we never ran it" — see subnet_ran.
RUN_MARKER = "_run.json"
# The hotkeys a day's run set out to run, written before the first model:
# on a day cut off part way it tells a model the run never reached (ours)
# from a hotkey that had no model to run that day (its own absence).
RUN_PLAN = "_plan.json"
# Every run of the day after the first (resumed after a cut, or a retry of
# models that failed on our side), with the hotkeys each set out to run.
LATER_RUNS = "_runs.json"
LATER_RUN_KINDS = ("resumed", "retry")

# The error a model's line carries when OUR executor raised while running it
# (absence_penalty.operator_fault reads it as ours).
EXECUTOR_ERROR_PREFIX = "executor_error:"

# Shadow day directories are named by the BASKET day (BD-<day> minus the
# prefix), never by the day the script happened to execute.
_DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def day_compressed(root: str, day: str) -> bool:
    """Is any model file of the day kept compressed? Such a day is closed to new runs until it is restored."""
    d = shadow_dir(root, day)
    return os.path.isdir(d) and any(n.endswith(".jsonl" + ledger_files.GZ) for n in os.listdir(d))


def refuse_compressed_day(root: str, day: str) -> None:
    """Refuse a run on a compressed day BEFORE any model runs (the per-file check in record_day comes only
    after a model has run). Restore: python3 -m hope.backtest.ledger_compress --restore --apply"""
    if day_compressed(root, day):
        raise RuntimeError(f"shadow day {day} is kept compressed; restore it before running models on it")


def _refuse_compressed(path: str) -> None:
    """A model's file on an old day may be kept compressed (hope.backtest.ledger_compress). Appending to it
    would start a plain file beside the .gz, and the plain file is the one read: refuse instead."""
    if os.path.exists(path + ledger_files.GZ):
        raise RuntimeError(f"{path}: this day's predictions are kept compressed; restore it before writing to it")


def record_day(root: str, day: str, model: ShadowModel, result: RunResult) -> str:
    """Append one model's day-run to the shadow ledger. Returns the path."""
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{model.hotkey}.jsonl")
    _refuse_compressed(path)
    with open(path, "a") as f:
        f.write(json.dumps({
            "day": day, "hotkey": model.hotkey, "image_digest": model.image_digest,
            "ok": result.ok, "error": result.error,
            "episodes_in": result.episodes_in, "predictions_out": result.predictions_out,
            # How long the model actually took — the evidence the wall
            # ceiling gets chosen from. None = the run never started.
            "duration_s": getattr(result, "duration_s", None),
            # Highest resident memory seen — the evidence the published
            # 1 GB budget is enforced against.
            "peak_rss_mb": getattr(result, "peak_rss_mb", None),
            "predictions": result.predictions,
        }, default=str) + "\n")
    return path


def record_run_marker(root: str, day: str, episodes: int, models: int,
                      generated_at: str | None = None) -> str:
    """Mark that the subnet RAN this shadow day. Written atomically."""
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, RUN_MARKER)
    rec = {"day": day, "episodes": episodes, "models": models}
    if generated_at:
        rec["generated_at"] = generated_at
    with open(path + ".tmp", "w") as f:
        json.dump(rec, f)
    os.replace(path + ".tmp", path)
    return path


def last_record(root: str, day: str, hotkey: str) -> dict | None:
    """The operative (last) ledger line for one model on one day, or None."""
    path = os.path.join(shadow_dir(root, day), f"{hotkey}.jsonl")
    if not ledger_files.exists(path):
        return None
    last = None
    with ledger_files.open_text(path) as f:
        for line in f:
            line = line.strip()
            if line:
                last = json.loads(line)
    return last


def merged_supplement(previous: dict | None, result: RunResult,
                      added_ids: list[str], basket_key: str) -> dict:
    """Pure: the ledger line that follows a supplement run.

    Every reader of this ledger takes the LAST line per model
    (day_run_status, day_coverage, finalize_day; load_prediction_index
    unions per episode across lines). A line that carried only the added
    episodes would therefore erase the day's coverage facts, so the merged
    line carries the whole picture: the original predictions kept verbatim,
    the added ones joined, episodes_in and predictions_out over the union,
    `ok` true only when both runs were, and a `supplement` block naming what
    was added so the line explains itself.
    """
    prev = previous or {}
    predictions = dict(prev.get("predictions") or {})
    predictions.update(result.predictions or {})
    prev_in = int(prev.get("episodes_in") or 0)
    prev_ok = prev.get("ok")
    return {
        "day": prev.get("day"),
        "hotkey": prev.get("hotkey"),
        "image_digest": prev.get("image_digest"),
        "ok": bool(result.ok) and (prev_ok is not False),
        "error": result.error or prev.get("error"),
        "episodes_in": prev_in + len(added_ids),
        "predictions_out": len(predictions),
        "duration_s": getattr(result, "duration_s", None),
        "peak_rss_mb": getattr(result, "peak_rss_mb", None),
        "predictions": predictions,
        "supplement": {"basket": basket_key, "added": len(added_ids),
                       "added_predicted": sum(1 for e in added_ids
                                              if e in (result.predictions or {})),
                       "previous_ok": prev_ok, "previous_episodes_in": prev_in,
                       "previous_duration_s": prev.get("duration_s")},
    }


def record_supplement(root: str, day: str, model: ShadowModel, result: RunResult,
                      added_ids: list[str], basket_key: str) -> str:
    """Append the merged line for a supplement run (see merged_supplement)."""
    prev = last_record(root, day, model.hotkey)
    line = merged_supplement(prev, result, added_ids, basket_key)
    line["day"] = day
    line["hotkey"] = model.hotkey
    line["image_digest"] = line.get("image_digest") or model.image_digest
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{model.hotkey}.jsonl")
    _refuse_compressed(path)
    with open(path, "a") as f:
        f.write(json.dumps(line, default=str) + "\n")
    return path


def subnet_ran(root: str, day: str) -> bool:
    """Did WE execute this shadow day at all?

    True when the day carries a run marker or at least one model file.
    False for a missing/empty day directory — which is a statement about
    the SUBNET, not about any miner: the shadow day is driven by a manual
    script (scripts/run_shadow_day_bd.py, no automated caller), which is
    why 2026-07-30 is absent from the live ledger while 07-27/28/29/31 are
    present. Liveness consumers MUST skip a day that returns False.
    """
    d = shadow_dir(root, day)
    if not os.path.isdir(d):
        return False
    if os.path.exists(os.path.join(d, RUN_MARKER)):
        return True
    return any(fn.endswith(".jsonl") for fn in ledger_files.listdir(d))


def run_complete(root: str, day: str) -> bool:
    """Did the day's run reach its end? run_shadow_day writes the marker
    last, so a day with model files and no marker was cut off part way (the
    executor was killed for memory on 4 Nov 2026 with about a fifth of the
    models run): the models after the cut were never run, which is our fault,
    not the miners'."""
    return os.path.exists(os.path.join(shadow_dir(root, day), RUN_MARKER))


def record_run_plan(root: str, day: str, hotkeys) -> str:
    """Add `hotkeys` to the day's plan. A resumed or retried day adds to the
    first run's plan, never replaces it. Written atomically."""
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, RUN_PLAN)
    plan = sorted((day_plan(root, day) or set()) | set(hotkeys))
    with open(path + ".tmp", "w") as f:
        json.dump({"day": day, "hotkeys": plan}, f)
    os.replace(path + ".tmp", path)
    return path


def record_later_run(root: str, day: str, kind: str, hotkeys) -> str:
    """Note a run of the day after its first one: `kind` is "resumed" (the
    first run was cut off; these are the models it never reached) or "retry"
    (these failed on our side and are run again). Written before the models
    run, so a run cut off again still says which models it set out to run.
    Appended, never replaced: the receipt reads it to mark each entry whose
    prediction came from a later run."""
    if kind not in LATER_RUN_KINDS:
        raise ValueError(f"unknown run kind {kind!r}")
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, LATER_RUNS)
    rec = _read_record(path) or {"day": day}
    rec["runs"] = list(rec.get("runs") or []) + [{"run": kind, "hotkeys": sorted(set(hotkeys))}]
    with open(path + ".tmp", "w") as f:
        json.dump(rec, f)
    os.replace(path + ".tmp", path)
    return path


def open_run_record(root: str, day: str) -> str:
    """Start the day's run record as the first run begins (no later runs
    yet). A day with a record can say which run made each prediction: one
    without a later run named its hotkey came from the first run. Days run
    before records were kept have none, and say nothing. Never resets a
    record a later run already wrote."""
    d = shadow_dir(root, day)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, LATER_RUNS)
    if not os.path.exists(path):
        with open(path + ".tmp", "w") as f:
            json.dump({"day": day, "opened_by": "first", "runs": []}, f)
        os.replace(path + ".tmp", path)
    return path


def runs_recorded(root: str, day: str) -> bool:
    """Was the day's record opened by its first run, so every later run is in
    it? A later run on a day first run before records were kept writes a
    record without that mark: the day stays unrecorded, since a run before
    it may be missing."""
    rec = _read_record(os.path.join(shadow_dir(root, day), LATER_RUNS))
    return bool(rec) and rec.get("opened_by") == "first"


def _read_record(path: str) -> dict | None:
    """The day's run record, None when there is none. A record that cannot be
    read raises: the receipt is not built on a guess."""
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _read_later_runs(path: str) -> list:
    """The later runs in a record; [] when there is none."""
    return list((_read_record(path) or {}).get("runs") or [])


def later_run_hotkeys(root: str, day: str) -> dict:
    """{hotkey: "resumed" | "retry"} for the models a later run of the day ran;
    the last run that named a hotkey wins, as its last ledger line does. Empty
    when the day ran once, or has no run record (runs_recorded says which)."""
    out = {}
    for run in _read_later_runs(os.path.join(shadow_dir(root, day), LATER_RUNS)):
        for hk in run["hotkeys"]:
            out[hk] = run["run"]
    return out


def day_plan(root: str, day: str) -> set | None:
    """The hotkeys the day's run set out to run, or None for a day recorded
    before the plan was kept (or an unreadable one)."""
    try:
        with open(os.path.join(shadow_dir(root, day), RUN_PLAN)) as f:
            return set(json.load(f)["hotkeys"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def day_models(root: str, day: str) -> set:
    """Hotkeys with a record on the day."""
    d = shadow_dir(root, day)
    if not os.path.isdir(d):
        return set()
    return {fn[:-6] for fn in ledger_files.listdir(d) if fn.endswith(".jsonl")}


def shadow_days(root: str) -> list:
    """Every shadow day present on disk that the subnet RAN, ascending.

    The shadow ledger is keyed by BASKET day, and the basket a run covers is
    NOT the day the run happens: scripts/shadow_daily.sh runs `BD-$(date -d
    yesterday)`, so the day written on 2026-07-30 is 2026-07-29. Any consumer
    that wants "the execution facts we have" must ask the ledger which days
    exist rather than assume its own calendar day is one of them (the
    liveness step in validator/daily_loop.py did assume that, and therefore
    observed nothing on every real day).
    """
    d = os.path.join(root, "shadow")
    if not os.path.isdir(d):
        return []
    return sorted(name for name in os.listdir(d)
                  if _DAY_DIR_RE.match(name) and subnet_ran(root, name))


def day_run_status(root: str, day: str) -> dict:
    """hotkey -> (ok, error) for one shadow day: the EXECUTION facts.

    LAST record wins per hotkey (same `lines[-1]` discipline as
    finalize_day and settle_day_flow.load_prediction_index): record_day
    appends, so a failed run followed by a same-day re-run reads as the
    re-run — a recovered day must never become a permanent strike.

    An empty dict means THE SUBNET DID NOT RUN — never "everybody failed".
    Pair it with subnet_ran() before drawing any conclusion from silence.

    A record whose operative line carries NO `ok` field (or a null one) is
    skipped, not reported as a failure. record_day always writes `ok`, but
    other producers of shadow lines (fixtures, prediction-only writers) do
    not, and `bool(last.get("ok"))` turned every such line into ok=False with
    no error string — which the liveness policy reads as an unattributable
    failed run and records against the miner's day. Absence of a status is
    not a status.
    """
    d = shadow_dir(root, day)
    out: dict = {}
    if not os.path.isdir(d):
        return out
    for fn in sorted(ledger_files.listdir(d)):
        if not fn.endswith(".jsonl"):
            continue
        hotkey = fn[:-6]
        # The operative record is the last line that CARRIES a status, not the
        # last line full stop. Skipping the hotkey whenever the final append
        # happens to lack `ok` would erase a genuine ok:false recorded earlier
        # in the same day — turning a real failed run into "did not run", which
        # is precisely backwards for a liveness policy. Absence of a status is
        # not a status; it is also not an eraser of one.
        last_with_status = None
        with ledger_files.open_text(os.path.join(d, fn)) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("ok") is not None:
                    last_with_status = rec
        if last_with_status is None:
            continue
        out[hotkey] = (bool(last_with_status["ok"]),
                       last_with_status.get("error"))
    return out



def day_coverage(root: str, day: str) -> dict:
    """hotkey -> (episodes_in, predictions_out) for one shadow day.

    The COVERAGE facts, as `day_run_status` is the execution facts. Same
    last-record-wins discipline for the same reason: a re-run supersedes the
    run it repeated.

    Why coverage and not `ok`: a container that prints rubbish exits cleanly
    and is recorded as a SUCCESSFUL run with zero predictions, because
    _parse_output treats non-JSON as never fatal. So `ok=True` is satisfiable
    by a model that did nothing, and a participation gate reading `ok` would
    pay exactly the free-riding it exists to stop. What was actually delivered
    is the only honest measure.

    A record missing `episodes_in` is skipped rather than counted as zero —
    absence of a measurement is not a measurement of absence.
    """
    d = shadow_dir(root, day)
    out: dict = {}
    if not os.path.isdir(d):
        return out
    for fn in sorted(ledger_files.listdir(d)):
        if not fn.endswith(".jsonl"):
            continue
        hotkey = fn[:-6]
        last_with_coverage = None
        with ledger_files.open_text(os.path.join(d, fn)) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("episodes_in") is not None:
                    last_with_coverage = rec
        if last_with_coverage is None:
            continue
        out[hotkey] = (int(last_with_coverage.get("episodes_in") or 0),
                       int(last_with_coverage.get("predictions_out") or 0))
    return out


def finalize_day(root: str, day: str, generated_at: str,
                 private_key=None, prev_sha: str | None = None) -> dict:
    """Summarise + (optionally) attest the day's shadow ledger via the rail."""
    d = shadow_dir(root, day)
    per_model = {}
    if os.path.isdir(d):
        for fn in sorted(ledger_files.listdir(d)):
            if not fn.endswith(".jsonl"):
                continue
            hotkey = fn[:-6]
            with ledger_files.open_text(os.path.join(d, fn)) as f:
                raw = f.read().splitlines()
            lines = [json.loads(l) for l in raw if l.strip()]
            last = lines[-1] if lines else {}
            per_model[hotkey] = {
                "ok": last.get("ok"), "episodes_in": last.get("episodes_in"),
                "predictions_out": last.get("predictions_out"),
                "image_digest": last.get("image_digest"),
            }
    doc = build_document("sn21-shadow-daily", day,
                         {"models": per_model, "model_count": len(per_model)},
                         generated_at, prev_sha)
    out = {"document": doc, "sha256": document_sha256(doc)}
    if private_key is not None:
        att = attest(doc, private_key)
        out["signature_hex"] = att.signature_hex
        out["public_key_hex"] = att.public_key_hex
    return out


def shadow_workers(environ=None) -> int:
    """How many models run at once (SN21_SHADOW_WORKERS, default 2).

    Each model is its own sandboxed process with its own memory and CPU
    budget, so two in flight cost two budgets and halve the stage's wall
    time — 103 models took 30 minutes single-file on 12 Sept 2026. 1
    restores the single-file run."""
    raw = ((environ or os.environ).get("SN21_SHADOW_WORKERS") or "2").strip()
    try:
        return max(1, min(4, int(raw)))
    except ValueError:
        return 2


def run_shadow_day(day: str, episodes: list[dict], models: Iterable[ShadowModel],
                   runner: Callable[[ShadowModel, list[dict]], RunResult],
                   root: str, workers: int | None = None) -> dict:
    """Execute every admitted model against the day's basket; ledger each.

    Models run `workers` at a time (see shadow_workers). The ledger is
    written from this thread as each result lands — record_day appends one
    file per model, so the order only decides which line is written first,
    never what it says."""
    models = list(models)
    workers = shadow_workers() if workers is None else max(1, int(workers))
    summary = {}
    refuse_compressed_day(root, day)
    record_run_plan(root, day, [m.hotkey for m in models])

    def _note(m, res):
        record_day(root, day, m, res)
        summary[m.hotkey] = {"ok": res.ok, "predictions": res.predictions_out,
                             "error": res.error,
                             "duration_s": getattr(res, "duration_s", None),
                             "peak_rss_mb": getattr(res, "peak_rss_mb", None)}

    def _run(m):
        # One model's run never ends the day: a runner that raises is recorded
        # as our failure for that model alone (EXECUTOR_ERROR_PREFIX is an
        # operator fault: no charge, no strike) and the other models still run.
        try:
            return runner(m, episodes)
        except Exception as exc:  # noqa: BLE001 - recorded on the model's line
            return RunResult(ok=False, episodes_in=len(episodes),
                             error=f"{EXECUTOR_ERROR_PREFIX} {type(exc).__name__}: {exc}"[:500])

    if workers > 1 and len(models) > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="sn21-shadow") as pool:
            futures = {pool.submit(_run, m): m for m in models}
            # Each line is written when its model finishes, not in the order
            # submitted: a model stuck on a slow pull no longer holds back the
            # records of the models that finished behind it.
            for fut in as_completed(futures):
                _note(futures[fut], fut.result())
    else:
        for m in models:
            _note(m, _run(m))
    # Marker last: the day is "run" once every admitted model has been
    # attempted. A zero-model day still marks, so liveness can tell it
    # apart from a day nobody ever launched.
    record_run_marker(root, day, len(episodes), len(summary))
    return {"day": day, "episodes": len(episodes), "models_run": len(summary),
            "results": summary}


def cutover_ready(shadow_entries: dict[str, list[ScoredEpisode]],
                  as_of, min_scored_days: int = 7) -> dict:
    """The M3->M4 gate: which models have >= N distinct scored days in shadow.
    (Operator decision: >=7 scored days before the weights switch.)"""
    verdicts = {}
    for hotkey, eps in shadow_entries.items():
        days = {e.scored_on for e in eps}
        st = standing(eps, as_of)
        verdicts[hotkey] = {
            "scored_days": len(days),
            "ready": len(days) >= min_scored_days,
            "standing": st["average"],
            "placement_eligible": st["placement_eligible"],
        }
    ready = sum(1 for v in verdicts.values() if v["ready"])
    return {"models": verdicts, "ready_count": ready,
            "cutover_possible": ready >= 1}
