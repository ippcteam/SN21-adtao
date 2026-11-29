"""The forecast cache holds one unpacked image on disk, whatever this process remembers (29 Nov 2026)."""
import os
import stat

import pytest

from hope.forecast import champion_forecast as F


def _image_folder(root, name, read_only=True):
    d = root / name / "rootfs" / "usr"
    d.mkdir(parents=True)
    (d / "big.bin").write_bytes(b"x" * 1024)
    if read_only:
        os.chmod(d, stat.S_IRUSR | stat.S_IXUSR)       # 0500, as image layers often are
    return root / name


@pytest.fixture
def fake_pull(monkeypatch):
    import hope.backtest.oci_pull as P
    pulled = []

    class Image:
        def __init__(self, dest):
            self.rootfs = dest

    def pull_and_unpack(repo, digest, dest):
        pulled.append(digest)
        os.makedirs(os.path.join(dest, "rootfs"), exist_ok=True)
        return Image(dest)
    monkeypatch.setattr(P, "pull_and_unpack", pull_and_unpack)
    return pulled


def test_an_image_left_by_an_earlier_process_is_removed_before_the_next_pull(tmp_path, fake_pull):
    runner = F.WarmRunner(workdir_root=str(tmp_path))
    cache = tmp_path / "forecast-cache"
    left = _image_folder(cache, "sha256_" + "a" * 64)            # from before a restart, read-only inside
    runner._image_for("ghcr.io/m/model@sha256:" + "b" * 64)
    assert not left.exists()
    assert sorted(os.listdir(cache)) == ["sha256_" + "b" * 64]


def test_the_same_image_is_reused_without_a_second_pull(tmp_path, fake_pull):
    runner = F.WarmRunner(workdir_root=str(tmp_path))
    ref = "ghcr.io/m/model@sha256:" + "c" * 64
    runner._image_for(ref)
    runner._image_for(ref)
    assert fake_pull == ["sha256:" + "c" * 64]


def test_a_new_champion_replaces_the_old_image_on_disk(tmp_path, fake_pull):
    runner = F.WarmRunner(workdir_root=str(tmp_path))
    runner._image_for("ghcr.io/m/one@sha256:" + "d" * 64)
    runner._image_for("ghcr.io/m/two@sha256:" + "e" * 64)
    assert sorted(os.listdir(tmp_path / "forecast-cache")) == ["sha256_" + "e" * 64]


def test_clearing_an_empty_or_missing_cache_does_nothing(tmp_path):
    assert F.clear_cache(str(tmp_path / "missing")) == 0
    (tmp_path / "c").mkdir()
    assert F.clear_cache(str(tmp_path / "c")) == 0
