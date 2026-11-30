"""Exact overlap between two miners on part of a day: reported, never acted on (30 Nov 2026).

WHY
    The exact copy test makes one fingerprint per miner per day (duplication.fingerprints_from_receipt), and
    the behavioural test groups a pair only when all four signals agree (SN21_THREAT_MODEL.md 1.2). Two models
    that publish byte-identical predictions on a fifth of the day pass both: a report to section 6 of the threat
    model (29 Nov 2026) measured 16-19% for two earning pairs, while across the whole field the 99.9th
    percentile was under 1%.

WHAT IS MEASURED
    A cell is one (episode, horizon) in the day's receipt. For a pair of miners, `shared_cells` is how many
    cells both predicted, and `identical_cells` how many of those carry the same prediction, byte for byte
    (canonical JSON), that no other miner published. `share` is identical over shared. Values more than two
    miners published are left out, so a common answer (every model saying 0 on a quiet campaign) is not
    counted as overlap.

    Every row of the receipt is read, whichever model wrote it, so anyone holding the receipt gets the same
    numbers. Nothing here changes a weight, a group or a seat: whether a share should ever group a pair is a
    separate decision, made with a new parameter version and a notice, forward only (1.3).
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping

SHARE_DIGITS = 4


def _value_key(prediction) -> int:
    """The prediction's canonical JSON, held as its hash: a receipt has over a million rows."""
    return hash(json.dumps(prediction, sort_keys=True, separators=(",", ":"), default=str))


def pair_overlaps(entries: Iterable[Mapping]) -> dict:
    """{"pairs": [...], "miners": n} for one receipt: every pair with at least one identical cell only they hold.

    Each pair row: hotkeys (sorted), shared_cells, identical_cells, share. Pairs are sorted by share, highest
    first, then by hotkeys.
    """
    cell_ids: dict = {}
    by_cell: dict = {}           # cell id -> {value: [miner, ...]}
    cells_of: dict = {}          # miner -> set of cell ids
    for entry in entries or []:
        miner, prediction = entry.get("miner"), entry.get("prediction")
        if not miner or prediction is None:
            continue
        cell = cell_ids.setdefault((str(entry.get("episode_id")), str(entry.get("horizon_days"))), len(cell_ids))
        holders = by_cell.setdefault(cell, {}).setdefault(_value_key(prediction), [])
        if miner not in holders:
            holders.append(miner)
        cells_of.setdefault(miner, set()).add(cell)
    identical: dict = {}
    for values in by_cell.values():
        for holders in values.values():
            if len(holders) == 2:
                pair = tuple(sorted(holders))
                identical[pair] = identical.get(pair, 0) + 1
    pairs = []
    for (a, b), same in identical.items():
        shared = len(cells_of[a] & cells_of[b])
        pairs.append({"hotkeys": [a, b], "shared_cells": shared, "identical_cells": same,
                      "share": round(same / shared, SHARE_DIGITS) if shared else None})
    pairs.sort(key=lambda p: (-(p["share"] or 0), p["hotkeys"]))
    return {"miners": len(cells_of), "pairs": pairs}


def earning_pairs(overlap: Mapping | None, weights: Mapping) -> list:
    """The pairs in which at least one hotkey earns today (weight above 0)."""
    earners = {hk for hk, w in (weights or {}).items() if w and w > 0}
    return [p for p in (overlap or {}).get("pairs") or [] if earners & set(p["hotkeys"])]
