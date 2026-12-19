"""22 Nov 2026 (bpJwwF1S): the intake's removed-model line says how many probes ran from our private copy and how
many from the miner's image."""
from types import SimpleNamespace

from scripts import run_daily_pipeline as rdp


def test_the_probe_line_counts_our_copy_and_the_miners_image(monkeypatch):
    from hope.backtest import unchanged_models as U
    from hope.privacy import keep
    from hope.validator import daily_stream_weights as w
    monkeypatch.setattr(U, "enabled", lambda day: True)
    monkeypatch.setattr(w, "lineage_params_from_env", lambda env: SimpleNamespace(configured=lambda: True))
    monkeypatch.setattr(U, "probes_due", lambda root, sha, today=None: [("d1", "ghcr.io/us/kept@d1"), ("d2", "miner/img@d2"),
                                                            ("d3", "ghcr.io/us/kept@d3")])
    monkeypatch.setattr(keep, "kept_ref", lambda root, dg: {"d1": "ghcr.io/us/kept@d1",
                                                            "d3": "ghcr.io/us/kept@d3"}.get(dg))
    monkeypatch.setattr(U, "save_probe", lambda *a: None)
    monkeypatch.setattr(U, "load_probes", lambda root, sha: {"d1": {}, "d2": {}})
    monkeypatch.setattr(U, "load", lambda root: {"removed": {"d1": {}, "d2": {}, "d3": {}}})
    lines = []
    monkeypatch.setattr(rdp, "log", lines.append)
    ok = SimpleNamespace(ok=True, predictions={"e": 1})
    bad = SimpleNamespace(ok=False, predictions=None)
    rdp._removed_model_check("/x", ([], []), {"sha256": "abc"}, lambda ref, eps: bad if ref.endswith("d3") else ok)
    line = [x for x in lines if "removed-model check" in x][0]
    assert "(2 today, 1 failed; 1 from our copy, 1 from the miner's image)" in line
