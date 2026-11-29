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


def compress_one(path: str) -> int:
    """Keep one receipt as <path>.gz, the same bytes inside. Returns the .gz size. Raises, leaving the plain
    file as it was, when the copy does not read back the same."""
    from hope.scoring.standing_method import _receipt_stamp, restamp_standing_index

    gz, tmp = path + ledger_files.GZ, path + ledger_files.GZ + ".tmp"
    old_stamp = _receipt_stamp(path)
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
