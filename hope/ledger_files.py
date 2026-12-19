"""Ledger files that may be kept compressed (YMupX0du, 29 Nov 2026).

An old receipt, receipts/<day>.json, can be kept as <day>.json.gz: the same bytes, gzipped
(hope.backtest.ledger_compress). Every reader still names the file by its plain name and goes through
here, so a compressed day reads exactly as before:

  listdir(d)    the names in d, with '.gz' taken off: 'X.json.gz' lists as 'X.json', once
  exists(p)     p, or p + '.gz'
  stat(p)       os.stat of whichever of the two is there
  open_text(p)  p, else p + '.gz' decompressed; FileNotFoundError for p when neither is there
  plain_size(p) the size of p as a plain file, whichever of the two is there

Since 19 Dec 2026 the same holds for the model files of an old shadow day, shadow/<day>/<hotkey>.jsonl.

The plain file wins when both are there (the compression step writes the .gz, then removes the plain
file). Derived names (the standing index, the fingerprint index, the mirror's paths) stay the plain
name's.
"""
from __future__ import annotations

import gzip
import os

GZ = ".gz"


def actual(path: str) -> str:
    """The file on disk for `path`: path itself, else path + '.gz' when only that is there."""
    if not os.path.exists(path) and os.path.exists(path + GZ):
        return path + GZ
    return path


def exists(path: str) -> bool:
    return os.path.exists(path) or os.path.exists(path + GZ)


def stat(path: str) -> os.stat_result:
    try:
        return os.stat(path)
    except FileNotFoundError:
        if os.path.exists(path + GZ):
            return os.stat(path + GZ)
        raise


def open_text(path: str):
    # The plain file first, and the .gz only when it is not there: the compression step removes the plain file
    # after the .gz is in place, so a reader racing it always finds one of the two.
    try:
        return open(path)
    except FileNotFoundError:
        if os.path.exists(path + GZ):
            return gzip.open(path + GZ, "rt", encoding="utf-8")
        raise


def plain_size(path: str) -> int:
    """The bytes of `path` as a plain file: its own size, or, for a .gz, the size the gzip trailer records
    (exact below 4 GB, which every ledger file is)."""
    try:
        return os.stat(path).st_size
    except FileNotFoundError:
        if not os.path.exists(path + GZ):
            raise
    with open(path + GZ, "rb") as f:
        f.seek(-4, os.SEEK_END)
        return int.from_bytes(f.read(4), "little")


def listdir(directory: str) -> list[str]:
    names = os.listdir(directory)
    have = set(names)
    plain = [n for n in names if not n.endswith(GZ)]
    return plain + [n[:-len(GZ)] for n in names if n.endswith(GZ) and n[:-len(GZ)] not in have]
