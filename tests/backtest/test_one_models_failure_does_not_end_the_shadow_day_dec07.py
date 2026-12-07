"""One model's failure on the operator side never ends the day's run: it is
recorded on that model's line and the other models still run."""
import os
import threading
import urllib.error

import pytest

from hope.backtest import local_executor as L
from hope.backtest import shadow
from hope.backtest.container_runner import RunResult
from hope.backtest.shadow import ShadowModel, run_shadow_day
from hope.scoring.absence_penalty import PUBLISHED_RUN_BUDGET_S, operator_fault

EPS = [{"episode_id": "e1"}, {"episode_id": "e2"}]
DAY = "2026-12-05"


def _models(*hotkeys):
    return [ShadowModel(hotkey=h, image_digest=f"r@sha256:{h}", admitted_at="2026-12-06") for h in hotkeys]


def _ok(eps):
    return RunResult(ok=True, predictions={"e1": {}, "e2": {}}, episodes_in=len(eps), predictions_out=2)


@pytest.mark.parametrize("workers", [1, 2])
def test_a_runner_that_raises_costs_one_model_not_the_day(tmp_path, workers):
    root = str(tmp_path)

    def runner(m, eps):
        if m.hotkey == "b":
            raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
        return _ok(eps)

    out = run_shadow_day(DAY, EPS, _models("a", "b", "c"), runner, root, workers=workers)
    assert out["models_run"] == 3 and shadow.run_complete(root, DAY)
    assert shadow.day_models(root, DAY) == {"a", "b", "c"}
    failed = shadow.last_record(root, DAY, "b")
    assert failed["ok"] is False and failed["predictions_out"] == 0 and failed["episodes_in"] == 2
    assert failed["error"].startswith(shadow.EXECUTOR_ERROR_PREFIX) and "Connection reset" in failed["error"]
    assert shadow.last_record(root, DAY, "a")["ok"] and shadow.last_record(root, DAY, "c")["ok"]


def test_an_executor_error_is_ours_so_the_miner_is_not_charged():
    assert operator_fault("executor_error: URLError: <urlopen error [Errno 104] Connection reset by peer>",
                          PUBLISHED_RUN_BUDGET_S)
    assert not operator_fault("no runnable entrypoint in image", PUBLISHED_RUN_BUDGET_S)


def test_a_finished_model_is_recorded_while_an_earlier_one_is_still_running(tmp_path):
    root = str(tmp_path)
    seen = {}

    def runner(m, eps):
        if m.hotkey == "a":          # submitted first, finishes last: waits for b's line on disk
            path = os.path.join(shadow.shadow_dir(root, DAY), "b.jsonl")
            waited = threading.Event()
            for _ in range(200):
                if os.path.exists(path):
                    break
                waited.wait(0.05)
            seen["b_recorded_while_a_ran"] = os.path.exists(path)
        return _ok(eps)

    run_shadow_day(DAY, EPS, _models("a", "b"), runner, root, workers=2)
    assert seen["b_recorded_while_a_ran"] is True


def test_a_network_error_under_the_pull_is_a_failed_pull_not_a_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "_free_disk_bytes", lambda p: 50 << 30)

    def reset(image_ref, digest, dest):
        raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
    monkeypatch.setattr(L, "pull_and_unpack", reset)
    out = L.run_basket_local("repo", "sha256:" + "0" * 64, EPS, workdir_root=str(tmp_path))
    assert out.ok is False and out.episodes_in == 2
    assert out.error.startswith("pull_failed:") and "Connection reset" in out.error
    assert operator_fault(out.error, PUBLISHED_RUN_BUDGET_S) and L._IN_FLIGHT == 0


def test_an_image_or_output_that_makes_our_code_raise_is_the_models_failure(tmp_path, monkeypatch):
    """Not ours: a miner must not be able to earn 'operator fault, no charge' by shipping something our
    reader chokes on."""
    monkeypatch.setattr(L, "_free_disk_bytes", lambda p: 50 << 30)
    monkeypatch.setattr(L, "pull_and_unpack", lambda image_ref, digest, dest: object())

    def bad_config(image, override):
        raise KeyError("Entrypoint")
    monkeypatch.setattr(L, "_resolve_entrypoint", bad_config)
    out = L.run_basket_local("repo", "sha256:" + "0" * 64, EPS, workdir_root=str(tmp_path))
    assert out.ok is False and out.error.startswith(L.MODEL_ERROR_PREFIX + " entrypoint unreadable")
    assert not operator_fault(out.error, PUBLISHED_RUN_BUDGET_S)


def test_an_output_our_reader_cannot_take_is_the_models_failure(tmp_path, monkeypatch):
    from types import SimpleNamespace
    image = SimpleNamespace(rootfs=str(tmp_path), config=SimpleNamespace(env=[], working_dir=None))
    monkeypatch.setattr(L, "_free_disk_bytes", lambda p: 50 << 30)
    monkeypatch.setattr(L, "pull_and_unpack", lambda image_ref, digest, dest: image)
    monkeypatch.setattr(L, "_resolve_entrypoint", lambda image, override: ["/model"])
    monkeypatch.setattr(L, "run_sandboxed", lambda spec, blob: SimpleNamespace(ok=True, stdout=b"x", peak_rss_bytes=0))

    def choke(stdout, ids, horizons):
        raise RecursionError("nested too deep")
    monkeypatch.setattr(L, "_parse_output", choke)
    out = L.run_basket_local("repo", "sha256:" + "0" * 64, EPS, workdir_root=str(tmp_path))
    assert out.ok is False and out.error.startswith(L.MODEL_ERROR_PREFIX + " output unreadable")
    assert out.duration_s is not None and not operator_fault(out.error, PUBLISHED_RUN_BUDGET_S)
