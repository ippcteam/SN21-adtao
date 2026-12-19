"""The SN21 daily pipeline — one entrypoint, run once a day on the executor.

    python3 -m scripts.run_daily_pipeline [--day YYYY-MM-DD] [--basket BD-...]
        [--ledger-root DIR] [--corpus-size N] [--intake-limit N] [--dry-run]

WHAT IT DOES, IN ORDER (each stage fail-soft, with its own summary line):

  0. resolve   — today's basket (BD-<date>), full episode payloads fetched from
                 the operator data API over HTTP. No operator database login.
  1. intake    — gate every newly-committed model image through the namespace
                 sandbox against the held-out admission corpus; write the admitted-digest
                 set. Idempotent: a digest with a final verdict is never
                 re-gated.
  2. shadow    — execute every ADMITTED model against today's basket in the
                 sandbox; seal the predictions into the shadow ledger BEFORE any
                 outcome exists.
  3. settle    — settle whatever (episode × horizon) rows have matured, score
                 them with the production scorer, fold into standings, publish
                 the day's signed receipt + accuracy document.

WHAT IT DELIBERATELY DOES NOT DO

  - It does NOT set weights on chain. The daily curve stays OFF; the bridge
    (last weekly vector + alpha hold) pays until real daily scores accumulate,
    exactly as the transition plan mandates. Turning it on before scores exist
    would commit an empty vector.
  - It does NOT anchor the feed root on chain (SN21_ANCHOR_COMMITS stays off).
  Both are deliberate future flips, gated on real settled scores, not on this
  pipeline running.

  The single run record under <ledger>/pipeline_runs/ lets a heartbeat check
  that the pipeline actually ran, the way the OBI daily pipeline is watched.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), os.pardir))

from hope.backtest import admission_corpus
from hope.backtest.execution_mode import basket_runner, executor_mode
from hope.backtest.gate_service import gate_submission
from hope.backtest.intake_runner import run_intake
from hope.backtest.shadow import ShadowModel, run_shadow_day


def log(msg):
    print(msg, flush=True)


# ---- 0. basket resolution over the operator data API -------------------------

def _api_base_and_key():
    url = (os.environ.get("HOPE_API_URL") or "").strip().rstrip("/")
    key = (os.environ.get("HOPE_API_KEY") or "").strip()
    if not url or not key:
        raise SystemExit("HOPE_API_URL and HOPE_API_KEY are required to fetch "
                         "the basket from the operator data API")
    return url, key


def _api_get_bytes(path: str, timeout_s: int = 600) -> bytes:
    url, key = _api_base_and_key()
    req = urllib.request.Request(f"{url}/internal/bittensor/v1/{path.lstrip('/')}",
                                 headers={"X-API-Key": key})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return resp.read()


def _api_get(path: str, timeout_s: int = 120):
    url, key = _api_base_and_key()
    req = urllib.request.Request(f"{url}/internal/bittensor/v1/{path.lstrip('/')}",
                                 headers={"X-API-Key": key})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode())


# The package endpoint builds every episode payload on the request, about
# 0.2-0.35 s per episode on the live database (1,132 took 4 min 38 s on 11 Nov
# 2026); the listing is a small query. The limit was 600 s until 12 Nov 2026,
# and the two largest baskets ran past it: BD-2026-11-03 (2,915 payloads, 4 Nov)
# and BD-2026-11-07 (2,417, 8 Nov, the build took 680 s), each losing 15 min to
# the next tick. 1,800 s covers about 6,000 episodes at the slow rate.
PACKAGE_TIMEOUT_S = 1800


def _api_post(path: str, body: dict):
    url, key = _api_base_and_key()
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        f"{url}/internal/bittensor/v1/{path.lstrip('/')}", data=data,
        method="POST",
        headers={"X-API-Key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode())


# The exit code of a run that found the day's basket not ready yet (19 Dec 2026). The executor's daemon looks
# again every minute on this code, instead of counting it as a failed run and backing off (5, 10, 20, then 30
# minutes): from 5 to 18 Dec the backoff alone added 6-15 minutes after the basket had landed.
EXIT_BASKET_NOT_READY = 75


class BasketNotReady(RuntimeError):
    """The day's own basket is not in the operator listing yet. TRANSIENT by
    definition — the upstream build may simply be late — so the caller must
    NOT write a run record for it (the daemon then retries next tick and the
    day self-heals when the basket lands)."""


def process_memory_mb() -> tuple[float, float]:
    """(resident now, resident peak) of THIS process in MiB.

    Peak from rusage (kilobytes on Linux, bytes on macOS); current from
    /proc when it exists, else 0. Children (the sandboxed models) are not
    included — they have their own published budget; this is the executor's
    own footprint, which is what decides the plan it runs on.
    """
    import resource
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak = raw / 1024 if sys.platform.startswith("linux") else raw / (1024 * 1024)
    now = 0.0
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    now = float(line.split()[1]) / 1024
                    break
    except OSError:
        pass
    return now, peak


def container_memory_mb(root: str = "/sys/fs/cgroup") -> dict | None:
    """The whole container's memory, split into program memory (anon) and file
    cache, in MiB. None when no cgroup files are readable.

    12 Oct 2026: Render showed the executor at 8.0 GB of its 8 GB plan during
    mirror-sync while this process peaked at 4.2 GB. Render's figure includes
    the kernel's file cache (the 100 MB receipt and the 3.2M-entry performance
    file are read and written in this window), which is reclaimed under
    pressure; only anon memory gets a container killed. This line tells the
    two apart each morning. cgroup v2 first, then v1."""
    def read(name):
        with open(os.path.join(root, name)) as fh:
            return fh.read()
    try:
        try:
            total = int(read("memory.current"))
            keys = ("anon", "file")
        except OSError:
            total = int(read("memory/memory.usage_in_bytes"))
            root = os.path.join(root, "memory")
            keys = ("rss", "cache")
        stat = {}
        for line in read("memory.stat").splitlines():
            k, _, v = line.partition(" ")
            if k in keys:
                stat[k] = int(v)
        mib = 1024 * 1024
        return {"total": round(total / mib), "anon": round(stat.get(keys[0], 0) / mib),
                "file_cache": round(stat.get(keys[1], 0) / mib)}
    except (OSError, ValueError):
        return None


# When the run started (time.time()), set by main(); note_memory stamps each
# stage boundary with the seconds since then (1 Nov 2026), so where a run's
# time went is in the heartbeat, not only in the log lines.
_RUN_STARTED: float | None = None


def note_memory(stage: str, record: dict) -> None:
    """One line per stage boundary, and the numbers into the run record (and
    so the heartbeat), so growth is seen weeks before it becomes a kill.
    `at_s` is the seconds from the run's start to the end of the stage."""
    now, peak = process_memory_mb()
    entry = {"rss": round(now), "peak": round(peak)}
    if _RUN_STARTED is not None:
        entry["at_s"] = round(time.time() - _RUN_STARTED)
    box = container_memory_mb()
    if box:
        entry["container"] = box
    record.setdefault("memory_mb", {})[stage] = entry
    log(f"[mem] after {stage}: rss={now:.0f} MiB peak={peak:.0f} MiB"
        + (f" at {entry['at_s']}s" if "at_s" in entry else "")
        + (f" | container={box['total']} MiB (programs {box['anon']}, file cache {box['file_cache']})"
           if box else ""))


def resolve_basket(explicit: str | None, day: date) -> str:
    """The basket release key. Explicit wins; else BD-<yesterday> (a basket is
    named for the day whose changes it holds and delivered the next morning),
    verified to exist in the operator listing.

    FAIL LOUDLY, NEVER FALL BACK (fixed 2026-08-25). This used to fall back to
    the newest BD- release when the day's basket was missing. Three incidents:
    a stale 11:53 run published a wrong-day report (22 Aug), and on 24+25 Aug —
    with the upstream basket build stalled — two consecutive runs silently
    re-predicted the SAME stale 5-episode basket, re-writing an already-locked
    shadow day. A wrong basket is strictly worse than a late one: predictions
    land against episodes nobody meant to serve, and the miss is invisible.
    """
    if explicit:
        return explicit
    candidate = f"BD-{day - timedelta(days=1)}"
    releases = {r.get("release_key") for r in _api_get("releases").get("releases", [])}
    if candidate in releases:
        return candidate
    newest = sorted(r for r in releases if str(r).startswith("BD-"))
    raise BasketNotReady(
        f"{candidate} is not in the operator listing (newest BD- present: "
        f"{newest[-1] if newest else 'none'}). Refusing to run against a stale "
        f"basket; will retry next tick. Pass --basket explicitly to override.")


# Descriptions in the scored run (19 Oct 2026). Change descriptions are made for
# the basket day's episodes from ~07:20 on the operator's side; the package
# carries only those already stored. From SN21_WAIT_FOR_DESCRIPTIONS_FROM the run
# waits (up to SN21_WAIT_FOR_DESCRIPTIONS_MAX_S) until nearly all of the basket
# is described, then fetches; past the limit it runs with what is there.
DESC_WAIT_ENV = "SN21_WAIT_FOR_DESCRIPTIONS_FROM"
DESC_WAIT_MAX_ENV = "SN21_WAIT_FOR_DESCRIPTIONS_MAX_S"
DESC_READY_SHARE = 0.98
DESC_POLL_S = 60


def wait_for_descriptions(release_key, day, api_get=None, sleep=time.sleep,
                          clock=time.monotonic, environ=os.environ) -> dict:
    raw = (environ.get(DESC_WAIT_ENV) or "").strip()
    try:
        on = bool(raw) and day >= date.fromisoformat(raw)
    except ValueError:
        on = False
    if not on:
        return {"waited": False}
    api_get = api_get or _api_get
    try:
        max_s = int(environ.get(DESC_WAIT_MAX_ENV) or 2400)
    except ValueError:
        max_s = 2400
    t0, cov = clock(), {}
    while True:
        try:
            cov = api_get(f"releases/{release_key}/descriptor-coverage")
        except Exception as e:   # an unreadable count is waited on, then run past
            cov = {"error": str(e)[:200]}
        waited = round(clock() - t0)
        if cov.get("publishing") is False:
            return {"waited": True, "ready": None, "reason": "not publishing", "waited_s": waited, "coverage": cov}
        if ((cov.get("described_share") or 0) >= DESC_READY_SHARE
                and (cov.get("context_share") or 0) >= DESC_READY_SHARE):
            return {"waited": True, "ready": True, "waited_s": waited, "coverage": cov}
        if waited >= max_s:
            return {"waited": True, "ready": False, "timed_out": True, "waited_s": waited, "coverage": cov}
        sleep(DESC_POLL_S)


def fetch_basket_payloads(release_key: str) -> list:
    """Full episode payloads (episode_id + v2.0 blocks) for the basket — the
    same package the validator serves to miners, no outcomes.

    The episode_id is on the OUTER episode object, not inside the payload
    (payload carries account_state / action_bundle / pre_window / … but no id).
    The model contract wants episode_id at the TOP LEVEL of the payload it
    reads on stdin, so we inject it — matching the training-bundle shape the
    models were built against. Getting this wrong drops every episode silently
    (observed 2026-08-12: 328 payloads → 0).
    """
    pkg = _api_get(f"releases/{release_key}/package", timeout_s=PACKAGE_TIMEOUT_S)
    payloads = []
    for ep in pkg.get("episodes", []):
        payload = ep.get("payload")
        eid = ep.get("episode_id")
        if payload and eid:
            payload = dict(payload)
            payload["episode_id"] = str(eid)
            payloads.append(payload)
    return payloads


# ---- 1. intake ---------------------------------------------------------------

def stage_intake(ledger_root, corpus, key, timeout_s, limit, corpus_info=None):
    import bittensor as bt

    from hope.backtest.chain_commitments import (
        as_single_reader,
        bulk_model_commitments,
    )
    from scripts.run_model_intake import (
        _persist,
        _rewrite_admitted,
        commitments_from_chain,
    )
    netuid = int(os.environ.get("SN21_NETUID", "21"))
    st = bt.Subtensor(network=os.environ.get("SN21_NETWORK", "finney"))
    hotkeys = list(st.metagraph(netuid=netuid).hotkeys)
    commits = bulk_model_commitments(st, netuid, hotkeys)
    read = as_single_reader(commits)

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    run_basket = basket_runner()
    post_check, probes = _removed_model_check(ledger_root, corpus, corpus_info, run_basket)

    def gate_runner(pinned_ref):
        return gate_submission(
            pinned_ref, corpus[0], corpus[1], generated_at=now,
            private_key=key, timeout_s=timeout_s,
            runner=lambda ref, eps, _t: run_basket(ref, eps),
            corpus_info=corpus_info, post_check=post_check)

    # Bound a single sweep so a run cannot be a hundred untrusted container
    # starts unattended. The bound applies to digests that still NEED a
    # verdict: it used to rank ALL commitments earliest-first, so once more
    # than `limit` digests existed on chain the same long-admitted earliest
    # window was selected every day and NEWLY committed digests were starved
    # forever — UID 136/138 (2026-08-24): fixed containers committed a day
    # earlier sat pending_admission while every sweep gated 0. Filtering the
    # already-verdicted out FIRST keeps the container-start cap and gates the
    # earliest-committed of the digests actually awaiting judgement.
    from hope.backtest.intake_runner import verdicted_digests
    commitments, _unparse = commitments_from_chain(hotkeys, read)
    _done = verdicted_digests(ledger_root)
    fresh = [c for c in commitments if c.digest not in _done]
    if limit and len(fresh) > limit:
        block_of = {c.digest: (commits.get(c.hotkey) or (0, ""))[0]
                    for c in fresh}
        fresh = sorted(fresh,
                       key=lambda c: block_of.get(c.digest, 0))[:limit]
    keep = {c.digest for c in fresh}
    reader = lambda hk: (read(hk) if _digest_of(read(hk)) in keep else None)

    # In sandbox mode the intake's OWN pull step must not use docker (there is
    # none). The namespace sandbox pulls each image by digest itself and
    # REFUSES any blob whose bytes do not match — the digest verification the
    # docker pre-pull did is not lost, it just moves into the runner. So pass a
    # no-op puller/inspector that let pull_by_digest hand the pinned ref
    # straight to the sandbox gate_runner.
    from hope.backtest.execution_mode import MODE_SANDBOX
    if executor_mode() == MODE_SANDBOX:
        def _sandbox_puller(_pinned):
            return True, ""              # the sandbox does the real pull+verify

        def _sandbox_inspector(pinned):
            return [pinned]             # pinned == repo@digest -> passes the check
        puller, inspector = _sandbox_puller, _sandbox_inspector
    else:
        puller = inspector = None       # docker path unchanged

    # As many checks at once as the daily stage runs models (SN21_SHADOW_WORKERS).
    from hope.backtest.shadow import shadow_workers
    result = run_intake(ledger_root, hotkeys, reader, gate_runner,
                        puller=puller, inspector=inspector,
                        persist=_persist(ledger_root),
                        workers=shadow_workers())
    admitted = _rewrite_admitted(ledger_root)
    # Per-model verdicts so a rejection sweep is legible: is the gate correctly
    # filtering weak models, or is something systematically wrong?
    reasons = [{"uid": None, "status": d.get("status"),
                "detail": (d.get("detail") or "")[:80]}
               for d in (result.details or [])]
    return {"gated": result.gated, "admitted": result.admitted,
            "rejected": result.rejected, "admitted_total": len(admitted),
            "verdicts": reasons, "removed_model_check": probes}


def _removed_model_check(ledger_root, corpus, corpus_info, run_basket):
    """From SN21_UNCHANGED_REMOVAL_FROM: run today's due probes (removed models
    on the corpus in force) and return the admission check that refuses a new
    model predicting the same as one of them, with a summary for the run
    record. Off, on a corpus without a sha, or with the copy check unset:
    (None, reason). A failure here never stops the intake."""
    from hope.backtest import unchanged_models as U
    from hope.validator.daily_stream_weights import lineage_params_from_env
    today = datetime.now(timezone.utc).date().isoformat()
    if not U.enabled(today):
        return None, "off"
    sha = (corpus_info or {}).get("sha256")
    params = lineage_params_from_env(os.environ)
    if not sha or not params.configured():
        return None, ("no corpus sha" if not sha else "copy check (SN21_LINEAGE_*) not set")
    from hope.privacy import keep
    ran, failed, from_copy = 0, 0, 0
    try:
        for dg, ref in U.probes_due(ledger_root, sha, today=today):   # all of them on a new corpus's first day
            ours = ref == keep.kept_ref(ledger_root, dg)   # our private copy (bpJwwF1S), else the miner's image
            res = run_basket(ref, corpus[0])
            if getattr(res, "ok", False) and getattr(res, "predictions", None):
                U.save_probe(ledger_root, sha, dg, res.predictions)
                ran += 1
                from_copy += ours
            else:
                failed += 1
        probes = U.load_probes(ledger_root, sha)
    except Exception as exc:
        return None, f"probes failed: {str(exc)[:160]}"
    removed = len((U.load(ledger_root) or {}).get("removed") or {})
    log(f"[intake] removed-model check: {len(probes)} of {removed} removed models probed "
        f"on corpus {sha[:12]} ({ran} today, {failed} failed; {from_copy} from our copy, "
        f"{ran - from_copy} from the miner's image)")

    def post_check(predictions):
        return U.same_as_removed(predictions, corpus[1], probes, params)

    return post_check, {"probed": len(probes), "removed": removed, "probed_today": ran,
                        "probe_failed_today": failed}


def _digest_of(raw):
    if not raw:
        return None
    from hope.backtest.model_registry import parse_model_commitment
    p = parse_model_commitment(raw)
    return p.get("digest") if p else None


# ---- 2. shadow day -----------------------------------------------------------

def _write_model_since(ledger_root) -> None:
    """Which model each hotkey runs and the first basket day it ran — the
    boundary the standing's previous-model discount reads (rule amendment
    2026-09-14). Read from the shadow ledger after today's records exist (or
    on a locked day, from the records already there), cached day to day so
    an unchanged digest costs one record read. The settle stage and the
    audit read the file. Fail-open: a day without the file discounts nobody."""
    try:
        from hope.scoring.model_epoch import load_model_since_raw, model_since_from_shadow, write_model_since
        mapping = model_since_from_shadow(ledger_root, load_model_since_raw(ledger_root),
                                          min_gap_days=None)
        with_change = sum(1 for rec in mapping.values() if int(rec.get("changes") or 0) > 0)
        log(f"[shadow] model_since: {write_model_since(ledger_root, mapping)} hotkeys "
            f"({with_change} changed model inside the window)")
    except Exception as exc:
        log(f"[shadow] model_since not written ({exc}) — no previous-model discount today")


def _ours_without_predictions(ledger_root, day) -> list:
    """Hotkeys whose last line on `day` failed on our side and delivered nothing."""
    from hope.backtest import shadow as _shadow_store
    from hope.scoring.absence_penalty import PUBLISHED_RUN_BUDGET_S, operator_fault
    out = []
    for hk in sorted(_shadow_store.day_models(ledger_root, day)):
        last = _shadow_store.last_record(ledger_root, day, hk) or {}
        if (last.get("ok") is False and not last.get("predictions_out")
                and operator_fault(last.get("error"), PUBLISHED_RUN_BUDGET_S)):
            out.append(hk)
    return out


def stage_shadow(ledger_root, basket_key, episodes, include_reference):
    from scripts.run_shadow_day_bd import (
        REFERENCE_HOTKEY,
        REFERENCE_IMAGE,
        admitted_models,
    )

    # PREDICTIONS ARE LOCKED (added 2026-08-25). A basket day that already
    # has a shadow run marker must never be executed again by the pipeline:
    # on 24+25 Aug the stale-basket fallback made two runs shadow the SAME
    # day, silently re-writing predictions that the contract says lock once.
    # An operator who truly must re-run a day removes the day's _run.json
    # deliberately — the pipeline never does it by accident.
    _guard_day = basket_key.replace("BD-", "")
    from hope.backtest import shadow as _shadow_store
    already_ran = _shadow_store.subnet_ran(ledger_root, _guard_day)

    as_of = str(date.today() if not hasattr(date, "today") else datetime.now(
        timezone.utc).date())
    from scripts.run_shadow_day_bd import _run_day
    models, stats = admitted_models(
        ledger_root, os.environ.get("SN21_NETWORK", "finney"),
        int(os.environ.get("SN21_NETUID", "21")), as_of,
        run_day=_run_day(_guard_day))
    # A day cut off part way (model files but no end marker; the executor was
    # killed for memory on 4 Nov 2026) is finished, not skipped: only the
    # models with no record yet are run, so every prediction already written
    # stays as it was.
    # A day kept compressed (older than 45 days) is closed to new runs: refused before any record is written
    _shadow_store.refuse_compressed_day(ledger_root, _guard_day)
    resumed = already_ran and not _shadow_store.run_complete(ledger_root, _guard_day)
    # A finished day whose models failed on OUR side (low disk, a failed pull,
    # our timeout) with nothing delivered is run again for those models only
    # (4 Nov 2026: 112 refused for low disk). Their last line wins, as
    # day_run_status reads it; every prediction already written stays.
    retry = (set(_ours_without_predictions(ledger_root, _guard_day))
             if already_ran and not resumed else set())
    if retry:
        day = basket_key.replace("BD-", "")
        models = [m for m in models if m.hotkey in retry]
        log(f"[shadow] {day} finished, {len(models)} model(s) failed on our side "
            "with no predictions: running those again")
        _shadow_store.record_later_run(ledger_root, day, "retry", [m.hotkey for m in models])
        run_basket = basket_runner()
        summary = run_shadow_day(day, episodes, models, lambda m, eps: run_basket(m.image_digest, eps),
                                 ledger_root)
        _shadow_store.record_run_marker(ledger_root, day, len(episodes),
                                        len(_shadow_store.day_models(ledger_root, day)))
        _write_model_since(ledger_root)
        workdir = os.environ.get("SN21_EXECUTOR_WORKDIR", "/tmp/executor")
        return {"registry": stats, "models_run": summary.get("models_run"), "retried_ours": len(models),
                "health": shadow_run_health(summary.get("results", {}),
                                            disk_free_mb(ledger_root, workdir), day),
                "results": {hk: r.get("predictions")
                            for hk, r in summary.get("results", {}).items()}}
    if already_ran and not resumed:
        _write_model_since(ledger_root)
        return {"registry": stats, "models_run": 0,
                "skipped": (f"shadow day {_guard_day} already ran — "
                            f"predictions are locked; refusing to re-run")}

    if include_reference:
        models.append(ShadowModel(hotkey=REFERENCE_HOTKEY,
                                  image_digest=REFERENCE_IMAGE,
                                  admitted_at=as_of))

    day = basket_key.replace("BD-", "")
    done = _shadow_store.day_models(ledger_root, day) if resumed else set()
    if resumed:
        # The settle after the cut charged the models it never reached as
        # absent; those charges are cancelled first, while they still have no
        # record (a model that then fails on its own is not charged again).
        from hope.scoring.absence_penalty import cancel_cut_off_charges
        cancelled = cancel_cut_off_charges(ledger_root, day)
        if cancelled:
            log(f"[shadow] {len(cancelled)} absence charge(s) on {day} cancelled: "
                "the run was cut off before those models ran")
        models = [m for m in models if m.hotkey not in done]
        log(f"[shadow] resuming {day}: {len(done)} model(s) already ran, "
            f"{len(models)} to run")
        _shadow_store.record_later_run(ledger_root, day, "resumed", [m.hotkey for m in models])
    else:
        _shadow_store.open_run_record(ledger_root, day)
    run_basket = basket_runner()

    def runner(m, eps):
        return run_basket(m.image_digest, eps)

    summary = run_shadow_day(day, episodes, models, runner, ledger_root)
    if resumed:
        _shadow_store.record_run_marker(ledger_root, day, len(episodes),
                                        len(done) + len(summary.get("results", {})))
        summary["resumed_after"] = len(done)
    _write_model_since(ledger_root)
    workdir = os.environ.get("SN21_EXECUTOR_WORKDIR", "/tmp/executor")
    return {"registry": stats, "models_run": summary.get("models_run"),
            **({"resumed_after": summary["resumed_after"]} if resumed else {}),
            "health": shadow_run_health(summary.get("results", {}),
                                        disk_free_mb(ledger_root, workdir), day),
            "results": {hk: r.get("predictions")
                        for hk, r in summary.get("results", {}).items()}}


# Free disk under which the run reports a problem (17 Oct 2026). Image unpacks
# refuse below 2 GB (local_executor.MIN_FREE_DISK_BYTES); from 5 to 11 Oct
# 58-66 models a day were refused that way and nothing reported it, because a
# failure on our side is excused from absence and the stage itself succeeded.
DISK_WARN_MB = 5 * 1024


def disk_free_mb(*paths) -> dict:
    """Free MB on each path's volume; an unreadable path is left out."""
    import shutil
    out = {}
    for p in paths:
        try:
            out[p] = int(shutil.disk_usage(p).free // (1 << 20))
        except OSError:
            continue
    return out


def shadow_run_health(results: dict, disk: dict | None = None, day: str | None = None) -> dict:
    """What the day's shadow run did, for the run record and heartbeat.

    results: hotkey -> {"ok", "predictions", "error"} (run_shadow_day).
    A failure on OUR side (operator_fault: pull, low disk, no sandbox, a
    timeout under the published budget) is excused from absence, so the
    miner loses the day without any charge or trace; it is counted here so
    the operator sees it the same morning. `day` is the basket day: from
    SN21_PULL_REFUSAL_FROM a refused pull is the miner's and is not counted."""
    from hope.scoring.absence_penalty import PUBLISHED_RUN_BUDGET_S, operator_fault, pull_refusal_from
    basket_day = date.fromisoformat(day) if day else None
    refused_from = pull_refusal_from(os.environ)
    by_error: dict = {}
    ours: list = []
    ok = 0
    for hk, r in (results or {}).items():
        if r.get("ok"):
            ok += 1
            continue
        err = str(r.get("error") or "unknown")
        kind = err.split(":")[0].split(">")[0].strip() or "unknown"
        by_error[kind] = by_error.get(kind, 0) + 1
        if operator_fault(err, PUBLISHED_RUN_BUDGET_S, basket_day, refused_from):
            ours.append(hk)
    low = {p: mb for p, mb in (disk or {}).items() if mb < DISK_WARN_MB}
    problems = []
    if ours:
        problems.append(f"{len(ours)} model(s) failed on our side ({', '.join(f'{k} {v}' for k, v in sorted(by_error.items()))})")
    if low:
        problems.append("low disk: " + ", ".join(f"{p} {mb} MB free" for p, mb in low.items()))
    from hope.scoring.executor_error_watch import executor_errors
    return {"ok": ok, "failed": sum(by_error.values()), "failed_by_error": by_error,
            "operator_faults": len(ours), "operator_fault_hotkeys": sorted(ours)[:20],
            # Every hotkey whose run raised inside our runner, with the exception
            # type: what executor_error_watch counts across days.
            "executor_errors": executor_errors(results),
            "disk_free_mb": disk or {}, "problems": problems,
            "model_time_s": model_time_summary(results, PUBLISHED_RUN_BUDGET_S),
            "model_peak_rss_mb": _spread([r.get("peak_rss_mb") for r in (results or {}).values()])}


def note_executor_error_watch(ledger_root, day: str, health: dict, shadow_stage: dict) -> dict:
    """The 14-day count of repeat executor errors (hope.scoring.executor_error_watch), today's
    health included before its run record is written. Logged, kept on the shadow stage and
    added to the health problems (so the heartbeat carries it). Report only: no charge changes."""
    from hope.scoring import executor_error_watch as w
    days = w.recorded_days(ledger_root, day)
    days[day] = dict(health.get("executor_errors") or {})
    report = w.watch(days)
    shadow_stage["executor_error_watch"] = report
    health.setdefault("problems", []).extend(w.problems(report, day))
    log(f"[executor-error-watch] days_recorded={report['days_recorded']}/{report['window_days']} "
        f"any={report['hotkeys_with_any']} "
        f"repeat={[(r['hotkey'][:8], len(r['days']), r['types']) for r in report['repeat']]} "
        f"spike_days={report['spike_days']}")
    return report


def _spread(values) -> dict | None:
    """Median, 90th and 95th percentile and maximum of the numbers given (None skipped)."""
    xs = sorted(float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    if not xs:
        return None
    at = lambda q: round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)
    return {"n": len(xs), "p50": at(0.5), "p90": at(0.9), "p95": at(0.95), "max": round(xs[-1], 1)}


def model_time_summary(results: dict, budget_s: int) -> dict | None:
    """How long the day's models took, for the heartbeat (31 Oct 2026): the spread, how many
    ran past 5 and 10 minutes and how many reached the published budget, and the five slowest
    (hotkey prefix, seconds). Until now these lived only in the per-model records on the
    executor's disk, read through its shell."""
    timed = {hk: r.get("duration_s") for hk, r in (results or {}).items()
             if isinstance(r.get("duration_s"), (int, float))}
    s = _spread(timed.values())
    if s is None:
        return None
    s.update({"over_300s": sum(1 for v in timed.values() if v > 300),
              "over_600s": sum(1 for v in timed.values() if v > 600),
              "at_budget": sum(1 for v in timed.values() if v >= budget_s),
              "slowest": [[hk[:8], round(v, 1)] for hk, v in
                          sorted(timed.items(), key=lambda kv: -kv[1])[:5]]})
    return s


# ---- 3. settle + publish -----------------------------------------------------

COLDKEY_READ_ATTEMPTS = 3
COLDKEY_READ_BACKOFF_S = 5

# A hung read is not a slow read. bt.Subtensor().metagraph() has no timeout of
# its own, so when the websocket stalls instead of erroring it blocks forever —
# and a retry loop that only catches EXCEPTIONS never gets a turn. That is not
# hypothetical: the settle stage sat silent for eleven minutes mid-run, and the
# day's vector could not publish at all. Failing open needs the read to fail
# first, so it is given a deadline.
COLDKEY_READ_TIMEOUT_S = 90


def _coldkey_reader(attempts=COLDKEY_READ_ATTEMPTS,
                    backoff_s=COLDKEY_READ_BACKOFF_S,
                    timeout_s=COLDKEY_READ_TIMEOUT_S,
                    sleep=time.sleep):
    """hotkey_ss58 -> coldkey_ss58 from the CURRENT metagraph, so the settle's
    one-coldkey-one-seat cap (Layer 1) can group a principal's hotkeys and keep
    only its best-standing seat before the vector is published.

    Metagraph reads need no wallet, so the keyless executor can do this. A read
    failure returns None: daily_loop then applies NO cap, which is the fail-OPEN
    direction — an identity we could not read must not cost anyone a seat.

    RETRIED, because fail-open plus a single attempt is not a policy, it is a
    coin toss. A websocket keepalive timeout on one call is enough to disable
    the cap for a whole day, and the day still publishes and reports clean —
    the cap normally removes ~85 hotkeys, so its silent absence is the largest
    single-day change to who gets paid that this pipeline can make. One
    transient network fault must not decide that.

    An EMPTY map is treated as a failed read, not a successful one. A metagraph
    with no hotkeys is not a subnet with no miners, it is a bad read, and
    passing {} on would let the cap "run" over nothing and report success.
    """
    maps = _metagraph_maps(attempts=attempts, backoff_s=backoff_s,
                           timeout_s=timeout_s, sleep=sleep)
    return None if maps is None else maps["coldkey"]


def _alpha_reader(attempts=COLDKEY_READ_ATTEMPTS,
                  backoff_s=COLDKEY_READ_BACKOFF_S,
                  timeout_s=COLDKEY_READ_TIMEOUT_S,
                  sleep=time.sleep):
    """hotkey_ss58 -> alpha held, from the CURRENT metagraph, for the alpha
    hold on the published vector (SN21_STAKING.md). Same read, same retry,
    same fail-OPEN contract as the coldkey map: None means the hold is not
    applied today, and the audit records that it was not."""
    maps = _metagraph_maps(attempts=attempts, backoff_s=backoff_s,
                           timeout_s=timeout_s, sleep=sleep)
    return None if maps is None else maps["alpha"]


def _shared_metagraph_readers():
    """One guarded metagraph read for the settle stage, handed to the loop as
    the two readers it takes. The coldkey cap and the alpha hold must judge
    the SAME snapshot — and a metagraph read costs ~20 s, so it is not
    repeated for a second column of the same table."""
    holder: dict = {}

    def once():
        if "maps" not in holder:
            holder["maps"] = _metagraph_maps()
        return holder["maps"]

    def coldkey():
        maps = once()
        return None if maps is None else maps["coldkey"]

    def alpha():
        maps = once()
        return None if maps is None else maps["alpha"]

    return coldkey, alpha


def _metagraph_maps(attempts=COLDKEY_READ_ATTEMPTS,
                    backoff_s=COLDKEY_READ_BACKOFF_S,
                    timeout_s=COLDKEY_READ_TIMEOUT_S,
                    sleep=time.sleep):
    """{"coldkey": {hotkey: coldkey}, "alpha": {hotkey: alpha held}} from one
    metagraph read behind a deadline, retried; None when the chain could not
    be read. `alpha` is the subnet-alpha column when the SDK exposes it
    (`alpha_stake`), else total stake, else empty — a missing column must not
    read as "everyone holds zero"."""
    net = (os.environ.get("SN21_REG_INDEX_ARCHIVE_URL")
           or os.environ.get("BT_NETWORK") or "finney")
    netuid = int(os.environ.get("SN21_NETUID", "21"))
    delay = backoff_s
    last = None

    def _read():
        import bittensor as bt
        mg = bt.Subtensor(network=net).metagraph(netuid)
        hotkeys = [str(h) for h in mg.hotkeys]
        coldkey = {hotkeys[i]: str(mg.coldkeys[i]) for i in range(len(hotkeys))}
        alpha: dict = {}
        column = None
        for name in ("alpha_stake", "S", "total_stake", "stake"):
            column = getattr(mg, name, None)
            if column is not None:
                break
        if column is not None:
            for i in range(len(hotkeys)):
                try:
                    alpha[hotkeys[i]] = float(column[i])
                except (IndexError, TypeError, ValueError):
                    continue
        return {"coldkey": coldkey, "alpha": alpha}

    for attempt in range(1, attempts + 1):
        try:
            # Run behind a deadline. NOT via `with ThreadPoolExecutor(...)`:
            # its __exit__ calls shutdown(wait=True), which blocks until the
            # hung worker finishes and so reinstates exactly the hang the
            # timeout exists to escape. The pool is shut down without waiting
            # and the stuck thread is left to its fate — it is a daemon
            # thread, and the process must not be held hostage by a socket
            # that will not close.
            pool = ThreadPoolExecutor(max_workers=1)
            try:
                maps = pool.submit(_read).result(timeout=timeout_s)
            finally:
                pool.shutdown(wait=False)
            if not maps["coldkey"]:
                raise ValueError("metagraph returned no hotkeys")
            log(f"[settle] coldkey map: {len(maps['coldkey'])} hotkeys "
                f"(one-seat cap active, attempt {attempt}/{attempts}); "
                f"alpha held for {len(maps['alpha'])}")
            return maps
        except Exception as exc:   # fail OPEN, loudly
            last = exc
            if attempt < attempts:
                log(f"[settle] coldkey read attempt {attempt}/{attempts} "
                    f"failed ({exc}); retrying in {delay}s")
                sleep(delay)
                delay *= 2

    log(f"[settle] metagraph read failed after {attempts} attempts ({last}) — "
        f"one-seat cap and alpha hold NOT applied today")
    return None



def transition_key_map_from_payloads(payloads) -> dict:
    """episode_id -> transition_key, from the payloads exactly as fetched.

    The id used is the top-level `episode_id` fetch_basket_payloads injects —
    the SAME id the models echo in their predictions and the settle flow
    scores under, so the map matches the scorer's key space by construction.
    """
    out = {}
    for p in payloads:
        if not isinstance(p, dict):
            continue
        eid = p.get("episode_id")
        tkey = ((p.get("action_bundle") or {}).get("bundle_summary")
                or {}).get("transition_key")
        if eid is not None and tkey:
            out[str(eid)] = str(tkey)
    return out


def tkeys_dir(ledger_root: str) -> str:
    return os.path.join(ledger_root, "tkeys")


def write_transition_key_map(ledger_root: str, basket_key: str,
                             payloads) -> int:
    """Persist the basket's episode->transition_key map beside the ledger.

    WHY THIS EXISTS (2026-09-01). The accuracy-by-type page — promised to
    miners in miner_quickstart.md ("win/lose by change type") — showed every
    one of 31,073 scored entries as UNKNOWN. The old provider walked the
    shadow store looking for payload-shaped records, but the shadow store
    holds per-miner PREDICTION rows ({"hotkey", "predictions": {id: ...}})
    and the payloads themselves are fetched over HTTP each morning and were
    never written to disk. The provider scanned real files for a shape they
    do not have, found nothing, and failed soft to {} — so every entry
    bucketed as UNKNOWN and nothing reported a failure.

    The payloads are in memory at resolve time, so the map is captured here:
    one small JSON per basket (~1,500 ids), written before any model runs.
    An episode settles 15-36 days after its basket, so settle reads the map
    from the file written on the episode's OWN basket day — which is why
    these persist per-basket instead of living in the run's memory.
    """
    m = transition_key_map_from_payloads(payloads)
    if not m:
        return 0
    d = tkeys_dir(ledger_root)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{basket_key}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(m, fh, sort_keys=True)
    os.replace(tmp, path)
    return len(m)


def _basket_day_provider(ledger_root):
    """episode_id -> basket day (YYYY-MM-DD), from the same per-basket map
    files the transition-key provider reads: each file is named for its
    basket, and every episode in it was predicted on that basket's day. Fails
    soft to a partial map — an episode with no known day is published
    without `predicted_on` and a reader derives it from the settle schedule."""
    import json as _json

    def provider(episode_ids):
        wanted = {str(e) for e in episode_ids}
        out: dict = {}
        root = tkeys_dir(ledger_root)
        if not os.path.isdir(root):
            return out
        for fn in sorted(os.listdir(root)):
            if not (fn.startswith("BD-") and fn.endswith(".json")):
                continue
            day = fn[3:-5]
            try:
                date.fromisoformat(day)
            except ValueError:
                continue
            try:
                with open(os.path.join(root, fn)) as fh:
                    m = _json.load(fh)
            except Exception:  # one bad file must not kill the stage
                continue
            for eid in (m.keys() if isinstance(m, dict) else []):
                if eid in wanted:
                    out[eid] = day
        return out

    return provider


def _transition_key_provider(ledger_root):
    """episode_id -> transition_key, from the per-basket maps in tkeys/.

    Reads the small map files write_transition_key_map persists at resolve
    time. Union across all baskets: an episode settling today came from a
    basket 15-36 days ago, so no single day's map is enough. Fails soft to
    partial/{} — daily_loop buckets missing ids as UNKNOWN rather than
    failing the stage, which also covers episodes from baskets that ran
    before this fix existed (backfill: scripts/backfill_transition_key_maps).
    """
    import json as _json

    def provider(episode_ids):
        wanted = {str(e) for e in episode_ids}
        out = {}
        root = tkeys_dir(ledger_root)
        if not os.path.isdir(root):
            return out
        for fn in sorted(os.listdir(root)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(root, fn)) as fh:
                    m = _json.load(fh)
            except Exception:  # one bad file must not kill the page
                continue
            if not isinstance(m, dict):
                continue
            for eid, tkey in m.items():
                if eid in wanted and tkey and eid not in out:
                    out[eid] = str(tkey)
            if wanted <= set(out):
                break
        return out

    return provider


def _type_weight_fn(ledger_root):
    """Change-type weight multiplier for new standing entries, or None.

    OFF unless SN21_TYPE_WEIGHTS_FILE names a table that load_table_for_scoring
    accepts — and that loader refuses anything not RATIFIED, so a draft table
    in the env cannot reach scoring. Missing/invalid config downgrades to
    None (weight 1.0 everywhere) with the reason logged: scoring must never
    be half-configured silently.

    The fn resolves episode -> transition_key through the same per-basket
    maps the by-type page uses, so the label an entry is weighted by and the
    label it is displayed under cannot disagree.
    """
    path = (os.environ.get("SN21_TYPE_WEIGHTS_FILE") or "").strip()
    if not path:
        return None
    try:
        from hope.scoring.type_weights import load_table_for_scoring
        table = load_table_for_scoring(path)
    except Exception as e:   # refuse loudly, run neutrally
        log(f"[type-weights] DISABLED — {e}")
        return None

    # Load the WHOLE label union once. The provider interface takes a wanted
    # set and scans map files until satisfied; calling it per-episode from
    # inside settle would re-read every file per entry — 31k entries x N
    # files. One eager load, then every lookup is a dict hit.
    all_labels: dict = {}
    root = tkeys_dir(ledger_root)
    if os.path.isdir(root):
        for fn_ in sorted(os.listdir(root)):
            if not fn_.endswith(".json"):
                continue
            try:
                with open(os.path.join(root, fn_)) as fh:
                    m = json.load(fh)
            except Exception:  # one bad file degrades to partial
                continue
            if isinstance(m, dict):
                for k, v in m.items():
                    all_labels.setdefault(str(k), str(v))

    def fn(episode_id):
        return table.weight_for(all_labels.get(str(episode_id)))

    log(f"[type-weights] ACTIVE — {path} ({len(table.families)} families, "
        f"window {table.window_start}..{table.window_end})")
    return fn


def stage_settle(ledger_root, day):
    from hope.validator.daily_loop import run_daily_loop
    from scripts.run_daily_loop import (
        _basket_volume,
        _key_loader,
        _outcomes_provider,
    )

    key = _key_loader()
    coldkey_reader, alpha_reader = _shared_metagraph_readers()
    summary = run_daily_loop(
        shadow_root=ledger_root,
        ledger_root=ledger_root,
        day=day,
        outcomes_provider=_outcomes_provider(),
        key_loader=(lambda: key) if key is not None else None,
        day_volume_provider=_basket_volume,
        chain_committer=None,     # NEVER anchor from this pipeline
        # The executor now computes the intended weight vector (daily-stream flag
        # on), so it is the weight path — apply the one-coldkey-one-seat cap and
        # the alpha hold here so the PUBLISHED vector is already fully gated and
        # the committer commits it verbatim.
        coldkey_reader=coldkey_reader,
        alpha_reader=alpha_reader,
        transition_key_provider=_transition_key_provider(ledger_root),
        basket_day_provider=_basket_day_provider(ledger_root),
        type_weight_fn=_type_weight_fn(ledger_root),
    )
    # Trim the noisy nested prediction index out of the summary. Keep
    # absence_penalty: it moves standings and, on its first live days, "who was
    # charged and how much" must show in the run log and heartbeat rather than
    # being knowable only from the published penalty file.
    return {k: v for k, v in summary.items()
            if k in ("day", "settle", "receipt", "publish", "weights",
                     "collateral_floor_alpha", "absence_penalty",
                     "standing_preview", "liveness")}


def stage_publish_weights(ledger_root, day):
    """Publish the intended daily weight vector to the operator API so the
    on-chain committer — which cannot see this disk — can fetch and commit it.

    The vector is written by the settle step's daily_loop as
    intended_weights_<day>.json when SN21_DAILY_STREAM_WEIGHTS is set. An absent
    file means nothing to publish (the flag is off, or the day was gated to hold
    the previous vector): a no-op, not an error.
    """
    path = os.path.join(ledger_root, f"intended_weights_{day}.json")
    if not os.path.exists(path):
        return {"published": False, "reason": "no intended_weights file"}
    with open(path) as f:
        intent = json.load(f)
    weights = intent.get("weights") or {}
    if not weights:
        return {"published": False, "reason": "empty vector (gated or no standings)"}
    # Burn the operator's committer applies ON TOP of this miner vector, so a
    # tracking validator can commit the SAME on-chain vector (miners scaled to
    # 1-burn, the burn UID at burn) instead of the bare miner distribution — a
    # validator that drops the burn UID diverges from consensus by the burn
    # share and its vtrust caps at ~1-burn. Published as metadata, not applied
    # here (the operator's committer still applies it at 9.C.3).
    from datetime import date as _date

    from hope.scoring.collateral_floor import resolve_burn_fraction
    _day = day if isinstance(day, _date) else _date.fromisoformat(str(day))
    _override = (os.environ.get("SN21_OVERRIDE_WEIGHT_UID") or "").strip()
    _burn_uid = int(_override) if _override.lstrip("-").isdigit() else None
    # Burn applies only when the operator sets an override UID; without it the
    # committer commits the miner vector unscaled — publish burn_fraction 0.
    _burn_fraction = resolve_burn_fraction(os.environ, _day)[0] if _burn_uid is not None else 0.0

    resp = _api_post("daily/weights", {
        "day": str(day),
        "gated": bool(intent.get("gated", False)),
        "day_episode_volume": intent.get("day_episode_volume"),
        "earning_set_size": intent.get("earning_set_size"),
        "weights": weights,
        "meta": {"champion": intent.get("champion"),
                 "evicted": intent.get("evicted"),
                 # The rule working — one-payer suppression groups and the
                 # tenure-gated list — published with the vector so the
                 # docs' "evidence, not accusation" promise holds off-disk.
                 "collapse_audit": intent.get("collapse_audit") or {},
                 # Burn a tracking validator must replicate to match consensus.
                 "burn_uid": _burn_uid,
                 "burn_fraction": _burn_fraction},
    })
    return {"published": True, "hotkeys": len(weights),
            "gated": bool(intent.get("gated", False)),
            "api_ok": resp.get("success")}


def _report_publish_gate():
    """Return (allowed, reason). BOTH locks must be open before a daily report
    reaches the public CMS, so nothing appears on the site ahead of the
    published transition-plan reveal:

      1. SN21_DAILY_REPORT_PUBLISH must be truthy — the master switch, OFF by
         default. The stage runs every day and builds nothing observable until
         this is flipped.
      2. Today (UTC) must be on/after SN21_DAILY_REPORT_NOT_BEFORE (default
         2026-08-18, the first-settlement date on /sn21/daily). A date lock so
         even an early flag flip cannot reveal a day before the calendar says.
    """
    flag = os.environ.get("SN21_DAILY_REPORT_PUBLISH", "0").strip().lower()
    if flag not in ("1", "true", "yes", "on"):
        return False, "publish flag off (SN21_DAILY_REPORT_PUBLISH)"
    not_before = os.environ.get("SN21_DAILY_REPORT_NOT_BEFORE", "2026-08-18")
    try:
        nb = date.fromisoformat(not_before)
    except ValueError:
        return False, f"bad SN21_DAILY_REPORT_NOT_BEFORE ({not_before!r})"
    today = datetime.now(timezone.utc).date()
    if today < nb:
        return False, f"before reveal date {nb.isoformat()}"
    return True, "open"


def _uid_by_hotkey():
    """hotkey_ss58 -> uid from the live metagraph. None on any read failure —
    the report stage then no-ops rather than publish rows with unknown UIDs."""
    try:
        import bittensor as bt
        net = os.environ.get("BT_NETWORK") or "finney"
        netuid = int(os.environ.get("SN21_NETUID", "21"))
        mg = bt.Subtensor(network=net).metagraph(netuid)
        return {str(mg.hotkeys[i]): int(mg.uids[i])
                for i in range(len(mg.hotkeys))}
    except Exception as exc:
        log(f"[report] metagraph read failed ({exc})")
        return None


def stage_publish_report(ledger_root, day):
    """Build the daily EpochReport from the settled standings and POST it to the
    CMS — the public leaderboard's data source. Reuses the SAME aggregate() ->
    post_payload pipe the weekly path uses (via build_daily_artifact), so the
    site needs no special case.

    GATED. Nothing is posted before the transition-plan reveal (see
    _report_publish_gate). The stage still runs daily so the wiring is exercised;
    it simply reports why it held.
    """
    allowed, reason = _report_publish_gate()
    if not allowed:
        return {"published": False, "gated": True, "reason": reason}

    path = os.path.join(ledger_root, f"intended_weights_{day}.json")
    if not os.path.exists(path):
        return {"published": False, "reason": "no intended_weights file"}
    with open(path) as f:
        intent = json.load(f)
    standings = intent.get("standings") or {}
    if not standings:
        return {"published": False, "reason": "no standings (gated day or empty)"}

    uid_by_hotkey = _uid_by_hotkey()
    if not uid_by_hotkey:
        # Publishing rows with uid=-1 would be rejected by the payload schema;
        # hold rather than post a broken table.
        return {"published": False, "reason": "metagraph unavailable"}

    api_key = os.environ.get("SN21_LEADERBOARD_API_KEY", "")
    if not api_key:
        return {"published": False, "reason": "SN21_LEADERBOARD_API_KEY unset"}

    from hope.reporting.aggregator import aggregate
    from hope.reporting.epoch_artifact import build_daily_artifact
    from scripts.post_epoch_report import DEFAULT_ENDPOINT, post_with_correction

    # Headline number = absolute accuracy over the same window; ranking, tiers
    # and the funded set follow `standings` (relative from the amendment date).
    _absolute = intent.get("standings_absolute") or {}
    # Scored hotkeys still under the placement floor, from today's audit: they
    # hold no standing, so without this they were in the receipts and absent
    # from the board. Today's evidence is the fact, whichever vector is shown.
    _below_floor = ((intent.get("collapse_audit") or {}).get("placement") or {}).get("below") or {}
    artifact = build_daily_artifact(
        standings={str(k): float(v) for k, v in standings.items()},
        uid_by_hotkey=uid_by_hotkey,
        total_registered_uids=len(uid_by_hotkey),
        day=str(day),
        display_scores=({str(k): float(v) for k, v in _absolute.items()} or None),
        below_floor={str(k): dict(v or {}) for k, v in _below_floor.items()},
    )
    # Accuracy-by-type: attach the day's PUBLIC cut when the 1c stage
    # produced it (fail-soft: a missing or unreadable artifact publishes
    # the report without the block, never blocks the report itself).
    _acc = None
    try:
        _acc_path = os.path.join(ledger_root, "accuracy_by_type", f"{day}.json")
        if os.path.exists(_acc_path):
            with open(_acc_path) as _f:
                _acc = json.load(_f)
    except Exception as _e:
        log(f"[publish-report] accuracy artifact unreadable ({_e}) — publishing without it")
    # The allocation audit travels with the report so each miner's row can
    # carry the reason a control acted on it. Without this the audit is
    # published only as fleet-level lists, and a miner has to search several
    # arrays — or the leaderboard reader has to guess — to learn why somebody
    # is not being paid.
    # Who is actually paid today. The report's tiers come from standings, which
    # the earning controls never touch, so without this a suppressed miner is
    # published as funded and the policy note under it reads as a contradiction.
    # The vector this report describes, with the audit that produced it.
    # A held day publishes no NEW vector; it does not stop anyone earning.
    # The previous vector stays on chain and the heartbeat keeps re-asserting
    # it, so the miners paid yesterday are still being paid today. Reporting
    # nobody as funded told them their income had stopped when it had not,
    # which is a worse error than the one it replaced. So a held day reports
    # the vector that is actually live — the most recent published one —
    # together with THAT day's control decisions, never today's
    # (hope.reporting.held_day).
    import glob as _glob
    import re as _re

    from hope.reporting.held_day import live_allocation
    _older = []
    for path in sorted(_glob.glob(os.path.join(ledger_root, "intended_weights_*.json")), reverse=True):
        m = _re.search(r"intended_weights_(\d{4}-\d{2}-\d{2})\.json$", path)
        if not m or m.group(1) >= str(day):
            continue
        try:
            with open(path) as fh:
                _older.append((m.group(1), json.load(fh)))
        except (OSError, ValueError):
            continue
    _live = live_allocation(str(day), intent, _older)
    _earning, _held = set(_live.earning_set), _live.held
    for _note in _live.notes:
        log(f"[publish-report] {_note}")
    # A gated day pays nobody, and that is a fact about the DAY — no per-miner
    # control can express it, so without saying it here the miners who would
    # otherwise have earned show "not funded" against no reason at all. Which
    # is the one thing every other row on the page now avoids.
    _gated_note = None
    if intent.get("gated") or _held:
        _gated_note = (
            "Today's basket was below the minimum size to score a new "
            "allocation, so no new weights were set. The previous "
            "allocation stays in force on chain and continues to pay — "
            "the rows below show who it pays. Nobody's earnings stopped, "
            "and every model kept running."
        )
    payload = aggregate(artifact, accuracy_by_type=_acc,
                        commentary_markdown=_gated_note,
                        collapse_audit=_live.collapse_audit,
                        # An empty vector is passed through as an empty set,
                        # NOT as "leave the tiers alone".
                        #
                        # That was the earlier behaviour and it was wrong. On
                        # a gated day no weights publish and nobody is paid,
                        # so preserving the standings-derived tiers reported
                        # all 119 miners as funded while 96 of the same rows
                        # carried a note saying they were excluded. Nobody
                        # earning reads correctly as nobody funded; everybody
                        # funded is a claim about payment that never happened.
                        earning_set=_earning)
    endpoint = os.environ.get("SN21_LEADERBOARD_ENDPOINT") or DEFAULT_ENDPOINT

    # A re-run of an already-published day gets 409: the epoch is frozen
    # (IA D-13). Posting once and stopping there left the LEDGER and the chain
    # vector corrected while the public leaderboard still showed the
    # superseded numbers — the one surface everybody actually looks at was the
    # only one that did not get the correction. The successor flow already
    # existed for hand-driven posts; the daily path now uses the same one.
    # Report what is actually being published, not just that something was.
    # "miners: 123" is true of a report where every row is funded with no
    # reason on it and of a correct one, which is how a leaderboard that
    # contradicted the weight vector passed as healthy for several runs.
    _funded = sum(1 for m in payload.miner_results if m.tier)
    _reasoned = sum(1 for m in payload.miner_results if m.policies)
    _unexplained_rows = [m for m in payload.miner_results
                         if not m.tier and not m.policies]
    _unexplained = len(_unexplained_rows)
    if _unexplained:
        # Naming the two key spaces because every failure here so far has
        # been one identity written two ways, and the counts alone cannot
        # tell "nobody was acted on" apart from "the lookup missed".
        #
        # The sample must come from an UNEXPLAINED row. It used to be
        # miner_results[0] — the first row of the report, which on a healthy
        # day is a funded miner and tells you nothing about the rows the
        # message is complaining about. A diagnostic that names an unrelated
        # hotkey sends the reader looking in the wrong place, which is worse
        # than printing no hotkey at all.
        _audit = (intent.get("collapse_audit") or {}).get("suppressed") or []
        log(f"[publish-report] {_unexplained} row(s) unfunded with no reason "
            f"— report hotkey={_unexplained_rows[0].hotkey[:12]}.. "
            f"audit hotkey={(str(_audit[0])[:12] + '..') if _audit else 'none'} "
            f"earning hotkey={(min(_earning)[:12] + '..') if _earning else 'none'}")

    resp, posted_as = post_with_correction(
        artifact, payload, endpoint=endpoint, api_key=api_key)
    ok = 200 <= resp.status_code < 300
    out = {"published": ok, "epoch_id": posted_as,
           "miners": len(payload.miner_results), "funded": _funded,
           "with_reason": _reasoned, "unexplained": _unexplained,
           "status": resp.status_code}
    if posted_as != payload.epoch_id:
        out["supersedes"] = payload.epoch_id
    return out


# ---- prediction performance (cumulative by-change-type page) -----------------

def _load_receipt_entries(ledger_root):
    """Every per-(episode,horizon,miner) entry from every published receipt.

    The receipts are the page's only score source — same discipline as the
    winner series: nothing on the page that cannot be recomputed from the
    published per-entry documents. One unreadable receipt is skipped, not
    fatal."""
    directory = os.path.join(ledger_root, "receipts")
    if not os.path.isdir(directory):
        return
    from hope import ledger_files
    for name in sorted(ledger_files.listdir(directory)):
        if not name.endswith(".json") or name.startswith("_"):
            continue
        try:
            with ledger_files.open_text(os.path.join(directory, name)) as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        # The receipt file is a signed envelope: entries sit at
        # document.metrics.entries (verified against the live feed on
        # 2 Sept — reading document.entries silently yields nothing).
        doc = doc.get("document") or doc
        metrics = doc.get("metrics") or doc
        yield from metrics.get("entries") or []


def _load_tkey_and_basket_maps(ledger_root):
    """episode -> (transition_key, basket day) from the per-basket maps.

    The filename carries the basket day (BD-YYYY-MM-DD.json), which is what
    decides rich-era membership — the cutoff is by the basket that carried
    the episode, never by when it settled."""
    key_of: dict = {}
    basket_day_of: dict = {}
    root = tkeys_dir(ledger_root)
    if not os.path.isdir(root):
        return key_of, basket_day_of
    for fn in sorted(os.listdir(root)):
        if not (fn.startswith("BD-") and fn.endswith(".json")):
            continue
        bday = fn[3:-5]
        try:
            with open(os.path.join(root, fn)) as fh:
                m = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(m, dict):
            continue
        for eid, tkey in m.items():
            key_of.setdefault(str(eid), str(tkey))
            basket_day_of.setdefault(str(eid), bday)
    return key_of, basket_day_of


def _funnel_block(api: dict, doc: dict) -> dict:
    """The five numbers the page shows, from the operator's funnel reading
    and this document. Pure."""
    t = api.get("totals") or {}
    days = api.get("days") or []
    n_days = len(days) or 1
    return {
        "since": api.get("since"),
        "until": api.get("until"),
        "days": len(days),
        "captured_raw_rows_per_day": round(int(t.get("captured_raw_rows") or 0) / n_days),
        "candidates": int(t.get("candidates") or 0),
        "excluded": int(t.get("excluded") or 0),
        "excluded_by_reason": dict(t.get("excluded_by_reason") or {}),
        "eligible": int(t.get("eligible") or 0),
        "held_out": int(t.get("held_out") or 0),
        "own_accounts": int(t.get("own_accounts") or 0),
        "served": int(t.get("served") or 0),
        "measured_outcome_rows": int(t.get("measured_outcome_rows") or 0),
        "settled_episodes": int((doc.get("totals") or {}).get("settled_episodes") or 0),
        "scored_predictions": int((doc.get("totals") or {}).get("entries") or 0),
    }


FUNNEL_TIMEOUT_S = 300


def stage_publish_performance(ledger_root, day):
    """Build the cumulative Prediction Performance document and POST it to
    the CMS as a draft. Same publish gate and same identity sources as the
    daily report, so the two public surfaces cannot disagree about who the
    winner is or whether publishing is open.

    Fail-soft end to end: the document also lands on disk (and from there on
    the public mirror) even when the CMS post fails, so a rejected POST
    never makes the day's numbers unavailable."""
    allowed, reason = _report_publish_gate()
    if not allowed:
        return {"published": False, "gated": True, "reason": reason}

    from hope.reporting.prediction_performance import (
        build_performance_document,
    )

    winner = None
    intent_path = os.path.join(ledger_root, f"intended_weights_{day}.json")
    if os.path.exists(intent_path):
        with open(intent_path) as fh:
            standings = json.load(fh).get("standings") or {}
        if standings:
            winner = max(standings, key=lambda hk: float(standings[hk]))

    uid_by_hotkey = _uid_by_hotkey() or {}
    key_of, basket_day_of = _load_tkey_and_basket_maps(ledger_root)
    doc = build_performance_document(
        _load_receipt_entries(ledger_root), key_of, basket_day_of,
        as_of=str(day), winner=winner, uid_of=uid_by_hotkey)
    # The funnel behind the page's settled count: captured -> candidates ->
    # eligible (minus holdout and own accounts) -> served -> settled here.
    # Counted by the operator from its tables; fail-soft, the page renders
    # without the strip when the reading is unavailable.
    # The operator counts every change-history row per day for this, which
    # took 150-175 s in October 2026 (past the 120 s default), so the strip
    # was missing from every page that month. One call a day: allow 5 min.
    try:
        funnel = _api_get(f"daily/funnel?since={doc.get('cutoff_day')}",
                          timeout_s=FUNNEL_TIMEOUT_S)
        if funnel.get("success"):
            doc["funnel"] = _funnel_block(funnel, doc)
    except Exception as e:
        log(f"[publish-performance] funnel unavailable ({e})")

    out_dir = os.path.join(ledger_root, "prediction_performance")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"{day}.json")
    tmp = out_path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(doc, fh, sort_keys=True)
    os.replace(tmp, out_path)

    # NEVER overwrite a good page with an empty one. If this run computed no
    # entries (a receipt-loading gap, an empty ledger, a bad day), publishing
    # would blank the public page — the CMS upserts by as_of, so a zero-entry
    # doc becomes the latest and the page reads empty. Hold instead: the last
    # good document stays live and a real run repairs it. (Observed 3 Sept: a
    # disk-path run produced 0 entries and blanked the page until republished.)
    if doc["totals"]["entries"] == 0:
        return {"published": False, "written": out_path,
                "reason": "refused: 0 entries would blank the page",
                "entries": 0}

    api_key = os.environ.get("SN21_LEADERBOARD_API_KEY", "")
    if not api_key:
        return {"published": False, "written": out_path,
                "reason": "SN21_LEADERBOARD_API_KEY unset"}
    endpoint = (os.environ.get("SN21_PERFORMANCE_ENDPOINT")
                or "https://cms.adtao.io/api/sn21-prediction-performance")
    import httpx
    resp = httpx.post(endpoint, json=doc, timeout=30.0, headers={
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    })
    return {"published": 200 <= resp.status_code < 300,
            "status": resp.status_code,
            "entries": doc["totals"]["entries"],
            "groups": doc["totals"]["groups"],
            "winner_uid": doc["winner_uid"],
            "written": out_path}


# ---- run record --------------------------------------------------------------

def write_run_record(ledger_root, record):
    d = os.path.join(ledger_root, "pipeline_runs")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{record['day']}.json")
    with open(path + ".tmp", "w") as f:
        json.dump(record, f, indent=1, default=str)
    os.replace(path + ".tmp", path)
    return path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--day", default=None, help="pipeline day (default: today UTC)")
    p.add_argument("--basket", default=None, help="basket key (default: BD-yesterday)")
    p.add_argument("--ledger-root",
                   default=os.environ.get("SN21_LEDGER_ROOT", "/var/data/sn21/ledger"))
    p.add_argument("--corpus-size", type=int, default=200)
    p.add_argument("--intake-limit", type=int, default=0)
    p.add_argument("--gate-timeout-s", type=int, default=120)
    p.add_argument("--no-reference", action="store_true")
    p.add_argument("--skip-intake", action="store_true")
    p.add_argument("--dry-run", action="store_true",
                   help="resolve + fetch + build corpus; run no models, write nothing")
    args = p.parse_args()

    day = (date.fromisoformat(args.day) if args.day
           else datetime.now(timezone.utc).date())
    os.makedirs(args.ledger_root, exist_ok=True)
    workdir = os.environ.get("SN21_EXECUTOR_WORKDIR", "/tmp/executor")
    os.makedirs(workdir, exist_ok=True)

    global _RUN_STARTED
    started = _RUN_STARTED = time.time()
    record = {"day": str(day), "mode": executor_mode(), "stages": {}}

    # Unpacked images left by earlier runs (17 Oct 2026: 6.5 GB had collected,
    # part of what filled the disk from 5 to 11 Oct). Only stale sn21-img-*
    # folders; never a model running now or the forecast's warm image.
    try:
        import tempfile

        from hope.backtest.ns_sandbox import sweep_stale_images
        # At the start of a run nothing of this process is unpacking yet, so any
        # folder older than a few minutes is a leftover: 4 Nov 2026 a run killed
        # for memory left 4 images (about 7 GB) that the 6-hour rule kept, and
        # 112 models of the re-run were refused for low disk.
        sweeps = {d: sweep_stale_images(d, older_than_s=600)
                  for d in sorted({workdir, tempfile.gettempdir()})}
        record["disk_sweep"] = sweeps
        log(f"[disk] stale image sweep {json.dumps(sweeps)} | free_mb={disk_free_mb(args.ledger_root, workdir)}")
    except Exception as e:   # housekeeping must never stop the run
        log(f"[disk] sweep skipped: {e}")
    log("===PIPELINE-START===")
    log(f"[pipeline] day={day} mode={executor_mode()} ledger={args.ledger_root}")

    # 0. resolve + fetch basket
    try:
        basket_key = resolve_basket(args.basket, day)
        desc_wait = wait_for_descriptions(basket_key, day)
        if desc_wait.get("waited"):
            record["descriptions"] = desc_wait
            log(f"[descriptions] {json.dumps(desc_wait, default=str)}")
        episodes = fetch_basket_payloads(basket_key)
        record["stages"]["resolve"] = {"basket": basket_key,
                                       "episodes": len(episodes)}
        log(f"[resolve] basket {basket_key}: {len(episodes)} full payloads")

        # Persist the episode -> transition_key map NOW, while the payloads
        # are in memory. Settle reads it 15-36 days from now to label each
        # scored entry's change type; without it the by-type page reads
        # UNKNOWN for everything (see write_transition_key_map).
        try:
            _n = write_transition_key_map(args.ledger_root, basket_key,
                                          episodes)
            log(f"[tkey-map] {basket_key}: {_n} transition keys persisted")
        except Exception as e:   # labelling, never fatal
            log(f"[tkey-map] skipped ({e})")

        # 0b. fingerprint indexes — build any missing ones NOW, while this
        # process is still light. The one-payer check at settle then reads
        # only the small index files; deriving them lazily at settle time
        # put a receipt-sized allocation on top of settle's peak.
        try:
            from hope.validator.daily_stream_weights import (
                ensure_fingerprint_indexes,
            )
            _built = ensure_fingerprint_indexes(args.ledger_root)
            log(f"[fingerprint-index] built={_built}")
        except Exception as e:   # an optimisation, never fatal
            log(f"[fingerprint-index] skipped ({e})")

        # 0c. standing indexes — the same idea for the standing reads: settle
        # then reads seven fields per entry from small files instead of
        # parsing every receipt in the window (twice) on top of its peak.
        try:
            from hope.scoring.standing_method import ensure_standing_indexes
            _built = ensure_standing_indexes(args.ledger_root)
            log(f"[standing-index] built={_built}")
        except Exception as e:   # an optimisation, never fatal
            log(f"[standing-index] skipped ({e})")
        note_memory("indexes", record)
    except BasketNotReady as e:
        # TRANSIENT: no run record, so the once-per-day daemon guard does not
        # trip and the next hourly tick retries — the day self-heals when the
        # late basket lands instead of burning on a stale one.
        log(f"[resolve] BASKET NOT READY — {e}")
        log("===PIPELINE-END=== (will retry next tick)")
        return EXIT_BASKET_NOT_READY
    except Exception as e:
        # Also no run record. Nothing has been executed or written yet, so
        # retrying next tick costs one listing call and one package fetch
        # and can only help; a record here would mark the day done with
        # nothing published and stop the daemon from ever trying again.
        # (A read timeout on the package endpoint did exactly that once —
        # the day then needed a hand-run.)
        log(f"[resolve] ERROR {type(e).__name__}: {e} — no run record; "
            "will retry next tick")
        log("===PIPELINE-END=== (resolve failed; will retry next tick)")
        return 1

    if not episodes:
        log("[resolve] empty basket — nothing to run today (not a failure)")
        record["stages"]["resolve"]["empty"] = True
        write_run_record(args.ledger_root, record)
        log("===PIPELINE-END===")
        return 0

    note_memory("resolve", record)

    # corpus for admission — the served held-out corpus, cached on the
    # ledger disk by sha; the public bundle only if nothing else is available
    from scripts.run_daily_loop import _key_loader
    key = _key_loader()
    episodes_c, outcomes_c, corpus_info = admission_corpus.load_corpus(
        args.ledger_root, args.corpus_size, _api_get, _api_get_bytes, workdir, log=log)
    corpus = (episodes_c, outcomes_c)
    record["corpus"] = corpus_info
    log(f"[corpus] {corpus_info['source']} {corpus_info.get('key') or ''} "
        f"{corpus_info['episodes']} episodes, {corpus_info['outcome_rows']} outcome rows"
        + (f", sha {corpus_info['sha256'][:12]}" if corpus_info.get('sha256') else ""))

    if args.dry_run:
        log("[pipeline] DRY RUN — nothing executed or written past this point")
        log("===PIPELINE-END===")
        return 0

    # 1. intake
    if not args.skip_intake:
        try:
            s = stage_intake(args.ledger_root, corpus, key,
                             args.gate_timeout_s, args.intake_limit,
                             corpus_info=corpus_info)
            record["stages"]["intake"] = s
            log(f"[intake] gated={s['gated']} admitted={s['admitted']} "
                f"rejected={s['rejected']} admitted_total={s['admitted_total']}")
            for v in s.get("verdicts", []):
                log(f"[intake]   verdict {v['status']}: {v['detail']}")
        except Exception as e:
            record["stages"]["intake"] = {"error": str(e)}
            log(f"[intake] ERROR {e}")
    note_memory("intake", record)

    # 2. shadow day
    try:
        s = stage_shadow(args.ledger_root, basket_key, episodes,
                         include_reference=not args.no_reference)
        record["stages"]["shadow"] = {"registry": s["registry"],
                                      "models_run": s["models_run"],
                                      **({"health": s["health"]} if "health" in s else {}),
                                      **({"skipped": s["skipped"]}
                                         if "skipped" in s else {})}
        if "skipped" in s:
            log(f"[shadow] SKIPPED — {s['skipped']}")
        else:
            log(f"[shadow] registry={s['registry']} models_run={s['models_run']}")
            h = s.get("health") or {}
            log(f"[shadow-health] ok={h.get('ok')} failed={h.get('failed')} "
                f"by_error={h.get('failed_by_error')} ours={h.get('operator_faults')} "
                f"disk_free_mb={h.get('disk_free_mb')}"
                + (f" PROBLEMS: {'; '.join(h['problems'])}" if h.get("problems") else ""))
            if "health" in s:
                try:   # a report: it never fails the shadow stage
                    note_executor_error_watch(args.ledger_root, str(day), h, record["stages"]["shadow"])
                except Exception as e:  # noqa: BLE001
                    log(f"[executor-error-watch] not computed ({type(e).__name__}: {e})")
    except Exception as e:
        record["stages"]["shadow"] = {"error": str(e)}
        log(f"[shadow] ERROR {e}")
    note_memory("shadow", record)

    # 3. settle + publish
    try:
        s = stage_settle(args.ledger_root, day)
        record["stages"]["settle"] = s
        log(f"[settle] {json.dumps(s, default=str)[:400]}")
        # The 400-char cap above can cut the absence-penalty summary off the
        # log tail; a money-moving rule's charges get their own line.
        if isinstance(s, dict) and "absence_penalty" in s:
            log(f"[absence] {json.dumps(s['absence_penalty'], default=str)[:400]}")
    except Exception as e:
        record["stages"]["settle"] = {"error": str(e)}
        log(f"[settle] ERROR {e}")
    note_memory("settle", record)

    # 4. publish the intended weight vector for the on-chain committer
    try:
        s = stage_publish_weights(args.ledger_root, day)
        record["stages"]["publish_weights"] = s
        log(f"[publish-weights] {json.dumps(s, default=str)}")
    except Exception as e:
        record["stages"]["publish_weights"] = {"error": str(e)}
        log(f"[publish-weights] ERROR {e}")

    # 4b. model release (docs/SN21_MODEL_PRIVACY.md): the release ledger from
    #     today's weights, and a public copy of each newly released model.
    #     Off until SN21_MODEL_RELEASE_FROM is set; after the weights so a slow
    #     copy never delays them, and fail-soft like every step after settle.
    try:
        from hope.privacy.release_step import run_release_step
        s = run_release_step(args.ledger_root, day)
        record["stages"]["model_release"] = s
        log(f"[model-release] {json.dumps(s, default=str)[:600]}")
    except Exception as e:
        record["stages"]["model_release"] = {"error": str(e)}
        log(f"[model-release] ERROR {e}")
    note_memory("model release", record)

    # 4c. the operator's private copy of each model it ran (hope/privacy/keep.py),
    #     so removed-model probes and release copies don't depend on the miner
    #     keeping the image. Off until SN21_MODEL_KEEP is set, and only into a
    #     repository GitHub reports as private; capped per run.
    try:
        from hope.privacy.keep import run_keep_step
        s = run_keep_step(args.ledger_root)
        record["stages"]["model_keep"] = s
        log(f"[model-keep] {json.dumps(s, default=str)[:600]}")
    except Exception as e:
        record["stages"]["model_keep"] = {"error": str(e)}
        log(f"[model-keep] ERROR {e}")

    # 5. publish the daily leaderboard report to the CMS (GATED — nothing is
    #    posted before the transition-plan reveal date; see _report_publish_gate)
    try:
        s = stage_publish_report(args.ledger_root, day)
        record["stages"]["publish_report"] = s
        log(f"[publish-report] {json.dumps(s, default=str)}")
    except Exception as e:
        record["stages"]["publish_report"] = {"error": str(e)}
        log(f"[publish-report] ERROR {e}")

    # 5b. publish the cumulative Prediction Performance document (same gate
    #     as the report; fail-soft — the page must never block the pipeline)
    try:
        s = stage_publish_performance(args.ledger_root, day)
        record["stages"]["publish_performance"] = s
        log(f"[publish-performance] {json.dumps(s, default=str)}")
    except Exception as e:
        record["stages"]["publish_performance"] = {"error": str(e)}
        log(f"[publish-performance] ERROR {e}")
    note_memory("publish", record)

    # 6. sync the verification feeds to the operator API mirror. The public
    #    validator API serves a different host's ledger, so without this push
    #    the receipts and accuracy documents exist but nobody can fetch them
    #    (found 21 Aug: every daily feed endpoint answered "never published"
    #    while attested documents sat on this disk). Best-effort: a mirror
    #    failure must never fail the pipeline; the next run re-syncs
    #    everything anyway because proofs and the root are re-rendered in
    #    full each time.
    try:
        from hope.publication.mirror_sync import sync_mirror
        _api_url = (os.environ.get("HOPE_API_URL") or "").strip()
        _api_key = (os.environ.get("HOPE_API_KEY") or "").strip()
        _mirror_url = (os.environ.get("SN21_MIRROR_API_URL") or "").strip()
        if _mirror_url:
            _api_url = _mirror_url
        if _api_url and _api_key:
            # Recent days only: receipts and accuracy docs are immutable,
            # so the daily run re-ships a short window plus the always-
            # changing proofs/index/root. Backfills use recent_days=None.
            s = sync_mirror(args.ledger_root, _api_url, _api_key,
                            recent_days=int(os.environ.get(
                                "SN21_MIRROR_SYNC_DAYS", "10")))
            record["stages"]["mirror_sync"] = s
            log(f"[mirror-sync] {json.dumps(s, default=str)}")
        else:
            record["stages"]["mirror_sync"] = {
                "skipped": "HOPE_API_URL/HOPE_API_KEY unset"}
    except Exception as e:
        record["stages"]["mirror_sync"] = {"error": str(e)}
        log(f"[mirror-sync] ERROR (non-fatal) {e}")
    note_memory("mirror", record)

    # 9. the ledger disk (hope/backtest/ledger_keep.py): every folder's size,
    #    and the files no step reads again - removed only with
    #    SN21_LEDGER_KEEP_APPLY=1, otherwise counted (a dry run).
    try:
        from hope.backtest.ledger_keep import run_ledger_keep
        s = run_ledger_keep(args.ledger_root, day)
        record["stages"]["ledger_keep"] = s
        log(f"[ledger-keep] {json.dumps(s, default=str)[:900]}")
    except Exception as e:
        record["stages"]["ledger_keep"] = {"error": str(e)}
        log(f"[ledger-keep] ERROR (non-fatal) {e}")
    # 9b. old receipts kept compressed (hope/backtest/ledger_compress.py): with
    #     SN21_LEDGER_COMPRESS_APPLY=1, otherwise counted (a dry run).
    try:
        from hope.backtest.ledger_compress import run_ledger_compress
        s = run_ledger_compress(args.ledger_root, day)
        record["stages"]["ledger_compress"] = s
        log(f"[ledger-compress] {json.dumps(s, default=str)[:900]}")
    except Exception as e:
        record["stages"]["ledger_compress"] = {"error": str(e)}
        log(f"[ledger-compress] ERROR (non-fatal) {e}")
    # 9c. old shadow days kept compressed the same way, with SN21_LEDGER_COMPRESS_SHADOW_APPLY=1 (19 Dec 2026)
    try:
        from hope.backtest.ledger_compress import run_shadow_compress
        s = run_shadow_compress(args.ledger_root, day)
        record["stages"]["shadow_compress"] = s
        log(f"[shadow-compress] {json.dumps(s, default=str)[:900]}")
    except Exception as e:
        record["stages"]["shadow_compress"] = {"error": str(e)}
        log(f"[shadow-compress] ERROR (non-fatal) {e}")

    record["elapsed_s"] = round(time.time() - started, 1)
    path = write_run_record(args.ledger_root, record)
    log(f"[pipeline] run record -> {path}")

    # 5. publish a heartbeat so a watcher that is NOT this box can see the run
    #    happened and whether any stage failed. Best-effort — a heartbeat POST
    #    failure must never fail the pipeline itself.
    try:
        h = publish_pipeline_heartbeat(str(day), record)
        log(f"[heartbeat] {json.dumps(h, default=str)}")
    except Exception as e:
        log(f"[heartbeat] publish failed (non-fatal): {e}")

    log("===PIPELINE-END===")
    return 0


def publish_pipeline_heartbeat(day, record):
    """POST a compact run summary to the operator API so an independent watcher
    can detect a missed day or a failed stage. `ok` = no stage errored."""
    stages = record.get("stages", {})
    failed = [name for name, s in stages.items()
              if isinstance(s, dict) and s.get("error")]
    ok = not failed
    summary = {
        "mode": record.get("mode"),
        "elapsed_s": record.get("elapsed_s"),
        "failed_stages": failed,
        # Resident memory per stage boundary (MiB) and the run's peak, so a
        # watcher sees the footprint grow long before the host's limit does.
        "memory_mb": record.get("memory_mb") or {},
        "peak_rss_mb": max((v.get("peak", 0) for v in
                            (record.get("memory_mb") or {}).values()), default=None),
        # keep the summary compact but diagnostic: per-stage keys, errors verbatim
        "stages": {name: (s if isinstance(s, dict) else {"value": s})
                   for name, s in stages.items()},
        # Problems that do not fail a stage but cost miners a day: models that
        # failed on our side, low disk (17 Oct 2026). The operator's watcher
        # alerts on these.
        "problems": list(((stages.get("shadow") or {}).get("health") or {}).get("problems") or []),
    }
    resp = _api_post("daily/pipeline-heartbeat",
                     {"day": day, "ok": ok, "summary": summary})
    return {"ok": ok, "failed_stages": failed, "api_ok": resp.get("success")}


if __name__ == "__main__":
    raise SystemExit(main())
