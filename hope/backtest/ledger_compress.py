"""Old receipts kept compressed on the executor's disk (YMupX0du, 29 Nov 2026).

The ledger and the executor's work area share one 45 GB disk, and the receipts grow about 300 MB a day
(12,484 MB on 29 Nov). No receipt can be removed: copy precedence, the copy check's day list, the
performance page, the winner series, the API and the mirror read every published day. They read them
through hope.ledger_files, so a day kept as receipts/<day>.json.gz reads exactly as before.

Each run gzips the oldest receipts older than SN21_LEDGER_COMPRESS_DAYS (45; the standings read 42 days,
and read them through their index anyway), at most SN21_LEDGER_COMPRESS_MAX (5) a run, because the mirror
reads each one once more. For each: <day>.json.gz.tmp is written and read back, and its content's sha256
must equal the plain file's; then it becomes <day>.json.gz, the standing index is pointed at it, and
<day>.json is removed. Only with SN21_LEDGER_COMPRESS_APPLY=1. Otherwise a dry run: it lists what is due
and compresses the oldest one in memory to report the ratio, and writes nothing.

Old shadow days too (19 Dec 2026): the model files of a shadow day older than SN21_LEDGER_COMPRESS_SHADOW_DAYS
(45), shadow/<day>/<hotkey>.jsonl, are kept the same way, at most SN21_LEDGER_COMPRESS_SHADOW_MAX_DAYS (3) days a
run, only with SN21_LEDGER_COMPRESS_SHADOW_APPLY=1 (a dry run otherwise). Every reader of them goes through
hope.ledger_files, and appending to a compressed day is refused (hope.backtest.shadow). The longest look back
at a shadow day is 45 days (the digest check in hope.privacy.release_ledger); the full scans (first settle,
the 40-day rule's day sizes) read them through ledger_files too. The day's marker files stay plain.

The way back: a commit from before hope.ledger_files reads only <day>.json, so it would lose every compressed day
without a word (and copy precedence would change). Before running such a commit, restore them all:
  python3 -m hope.backtest.ledger_compress --restore            # lists what it would restore
  python3 -m hope.backtest.ledger_compress --restore --apply    # each .gz back to <day>.json, same bytes checked
"""
from __future__ import annotations

import gzip
import hashlib
import os
import zlib
from datetime import date, timedelta

from hope import ledger_files

APPLY_ENV = "SN21_LEDGER_COMPRESS_APPLY"
DAYS_ENV = "SN21_LEDGER_COMPRESS_DAYS"
MAX_ENV = "SN21_LEDGER_COMPRESS_MAX"
DEFAULT_DAYS = 45
DEFAULT_MAX = 5
SHADOW_APPLY_ENV = "SN21_LEDGER_COMPRESS_SHADOW_APPLY"
SHADOW_DAYS_ENV = "SN21_LEDGER_COMPRESS_SHADOW_DAYS"
SHADOW_MAX_ENV = "SN21_LEDGER_COMPRESS_SHADOW_MAX_DAYS"
DEFAULT_SHADOW_MAX_DAYS = 3
CHUNK = 1 << 20
LEVEL = 6


def _int(environ, name: str, default: int) -> int:
    try:
        return max(1, int(environ.get(name) or default))
    except ValueError:
        return default


def due(root: str, today: date, keep_days: int) -> list[tuple[str, int]]:
    """(path, bytes) of each plain receipt older than keep_days, oldest first."""
    d = os.path.join(root, "receipts")
    if not os.path.isdir(d):
        return []
    floor = (today - timedelta(days=keep_days)).isoformat()
    out = []
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".json") or fn.startswith("_"):
            continue
        day = fn[:-5]
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        if day < floor:
            p = os.path.join(d, fn)
            out.append((p, os.path.getsize(p)))
    return out


def shadow_due(root: str, today: date, keep_days: int) -> list[tuple[str, list[tuple[str, int]]]]:
    """(day, [(path, bytes)]) of each shadow day older than keep_days with a plain model file, oldest first."""
    base = os.path.join(root, "shadow")
    if not os.path.isdir(base):
        return []
    floor = (today - timedelta(days=keep_days)).isoformat()
    out = []
    for day in sorted(os.listdir(base)):
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        d = os.path.join(base, day)
        if day >= floor or not os.path.isdir(d):
            continue
        files = [(os.path.join(d, fn), os.path.getsize(os.path.join(d, fn))) for fn in sorted(os.listdir(d))
                 if fn.endswith(".jsonl") and not fn.startswith("_")]
        if files:
            out.append((day, files))
    return out


def _sha256_of(stream) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: stream.read(CHUNK), b""):
        h.update(chunk)
    return h.hexdigest()


def compressed_size(path: str) -> int:
    """What the file would take gzipped, computed in memory; nothing is written."""
    z = zlib.compressobj(LEVEL, zlib.DEFLATED, 31)
    n = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(CHUNK), b""):
            n += len(z.compress(chunk))
    return n + len(z.flush())


def _is_receipt(path: str) -> bool:
    return os.path.basename(os.path.dirname(path)) == "receipts"


def compress_one(path: str) -> int:
    """Keep one receipt, or one model file of an old shadow day, as <path>.gz, the same bytes inside. Returns
    the .gz size. Raises, leaving the plain file as it was, when the copy does not read back the same."""
    from hope.scoring.standing_method import _receipt_stamp, restamp_standing_index

    gz, tmp = path + ledger_files.GZ, path + ledger_files.GZ + ".tmp"
    receipt = _is_receipt(path)
    old_stamp = _receipt_stamp(path) if receipt else None
    try:
        with open(path, "rb") as src, open(tmp, "wb") as raw:
            with gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=LEVEL, mtime=0) as dst:
                h = hashlib.sha256()
                for chunk in iter(lambda: src.read(CHUNK), b""):
                    h.update(chunk)
                    dst.write(chunk)
            raw.flush()
            os.fsync(raw.fileno())
        with gzip.open(tmp, "rb") as back:
            if _sha256_of(back) != h.hexdigest():
                raise ValueError(f"{os.path.basename(path)}: the compressed copy does not read back the same")
        os.replace(tmp, gz)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.remove(path)
    if receipt:
        restamp_standing_index(path, old_stamp)
    return os.path.getsize(gz)


def run_ledger_compress(root: str, today: date, environ=os.environ) -> dict:
    """Compress (or, by default, only count) the receipts that are due."""
    keep_days = _int(environ, DAYS_ENV, DEFAULT_DAYS)
    most = _int(environ, MAX_ENV, DEFAULT_MAX)
    apply = (environ.get(APPLY_ENV) or "").strip() == "1"
    files = due(root, today, keep_days)
    out = {"mode": "apply" if apply else "dry run", "keep_days": keep_days, "max": most,
           "due": len(files), "due_mb": round(sum(b for _, b in files) / 1e6, 1),
           "done": 0, "mb_before": 0.0, "mb_after": 0.0, "failed": []}
    if not files:
        return out
    if not apply:
        p, b = files[0]
        gz = compressed_size(p)
        out["sample"] = {"file": os.path.basename(p), "mb": round(b / 1e6, 1), "gz_mb": round(gz / 1e6, 1),
                         "ratio": round(gz / b, 3) if b else None}
        return out
    before = after = 0
    for p, b in files[:most]:
        try:
            after += compress_one(p)
            before += b
            out["done"] += 1
        except (OSError, ValueError) as e:
            out["failed"].append(f"{os.path.basename(p)}: {str(e)[:120]}")
    out["mb_before"], out["mb_after"] = round(before / 1e6, 1), round(after / 1e6, 1)
    return out


def run_shadow_compress(root: str, today: date, environ=os.environ) -> dict:
    """Compress (or, by default, only count) the model files of the shadow days that are due, whole days at a
    time, oldest first. A file that fails is left plain and named; the rest of its day goes on."""
    keep_days = _int(environ, SHADOW_DAYS_ENV, DEFAULT_DAYS)
    most = _int(environ, SHADOW_MAX_ENV, DEFAULT_SHADOW_MAX_DAYS)
    apply = (environ.get(SHADOW_APPLY_ENV) or "").strip() == "1"
    days = shadow_due(root, today, keep_days)
    out = {"mode": "apply" if apply else "dry run", "keep_days": keep_days, "max_days": most,
           "due_days": len(days), "due_mb": round(sum(b for _, fs in days for _, b in fs) / 1e6, 1),
           "days_done": [], "files": 0, "mb_before": 0.0, "mb_after": 0.0, "failed": []}
    if not days:
        return out
    if not apply:
        p, b = max(days[0][1], key=lambda f: f[1])
        gz = compressed_size(p)
        out["sample"] = {"file": f"{days[0][0]}/{os.path.basename(p)}", "mb": round(b / 1e6, 1),
                         "gz_mb": round(gz / 1e6, 1), "ratio": round(gz / b, 3) if b else None}
        return out
    before = after = 0
    for day, files in days[:most]:
        for p, b in files:
            try:
                after += compress_one(p)
                before += b
                out["files"] += 1
            except (OSError, ValueError) as e:
                out["failed"].append(f"{day}/{os.path.basename(p)}: {str(e)[:120]}")
        out["days_done"].append(day)
    out["mb_before"], out["mb_after"] = round(before / 1e6, 1), round(after / 1e6, 1)
    return out


def restore_one(path: str) -> int:
    """<path>.gz back to the plain <path>, the same bytes checked, the standing index moved back. Returns the plain
    size. Raises, leaving the .gz as it was, when the copy does not read back the same."""
    from hope.scoring.standing_method import _receipt_stamp, restamp_standing_index

    gz, tmp = path + ledger_files.GZ, path + ".restore.tmp"
    receipt = _is_receipt(path)
    old_stamp = _receipt_stamp(path) if receipt else None
    try:
        with gzip.open(gz, "rb") as src, open(tmp, "wb") as dst:
            h = hashlib.sha256()
            for chunk in iter(lambda: src.read(CHUNK), b""):
                h.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        with open(tmp, "rb") as back:
            if _sha256_of(back) != h.hexdigest():
                raise ValueError(f"{os.path.basename(path)}: the restored copy does not read back the same")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.remove(gz)
    if receipt:
        restamp_standing_index(path, old_stamp)
    return os.path.getsize(path)


def compressed(root: str) -> list[str]:
    """The plain path of every receipt, then every shadow model file, kept compressed, oldest first."""
    out = []
    d = os.path.join(root, "receipts")
    if os.path.isdir(d):
        out += [os.path.join(d, n[:-len(ledger_files.GZ)]) for n in sorted(os.listdir(d))
                if n.endswith(".json" + ledger_files.GZ)]
    base = os.path.join(root, "shadow")
    for day in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        sd = os.path.join(base, day)
        if os.path.isdir(sd):
            out += [os.path.join(sd, n[:-len(ledger_files.GZ)]) for n in sorted(os.listdir(sd))
                    if n.endswith(".jsonl" + ledger_files.GZ)]
    return out


def main(argv=None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Restore every compressed receipt and shadow file "
                                             "(before running an older commit).")
    ap.add_argument("--restore", action="store_true", required=True)
    ap.add_argument("--apply", action="store_true", help="restore them; without it, only list")
    ap.add_argument("--ledger-root", default=os.environ.get("SN21_LEDGER_ROOT", "/var/data/sn21/ledger"))
    a = ap.parse_args(argv)
    paths = compressed(a.ledger_root)
    out = {"mode": "apply" if a.apply else "list", "compressed": len(paths), "restored": 0, "failed": []}
    for p in paths if a.apply else []:
        try:
            restore_one(p)
            out["restored"] += 1
        except (OSError, ValueError) as e:
            out["failed"].append(f"{os.path.basename(p)}: {str(e)[:120]}")
    print(json.dumps(out))
    return 1 if out["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
