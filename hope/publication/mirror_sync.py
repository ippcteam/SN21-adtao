"""Push the daily verification feeds to the operator API mirror.

The feeds (receipt, accuracy document, proofs, root, index) are written by
the daily loop to the EXECUTOR's ledger disk — a background worker with no
public HTTP. The public validator API serves its own host's ledger, which
the daily loop never writes. Found 21 Aug 2026: every feed endpoint
answered "never published" while attested documents sat on the executor.
A receipt nobody can fetch verifies nothing (daily.py says the same), so
this module closes the transport half: after the publish step, the
pipeline renders the exact route bodies the daily router would serve and
POSTs them to the operator API, which stores and serves them verbatim at
the same /v1/daily/... paths — so `scripts/verify_day.py --url` works
against the mirror unchanged.

Rendering reuses the same pure functions the router uses (day_proof,
feed_root, published_days, build_series_document) and serves envelope
files verbatim, so there is no second implementation of any hash or
proof — only a second place to read the same bytes. Proofs and the root
change every time a new day publishes (rolling root), which is why the
sync re-renders and re-POSTs them all on every run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request

from hope import ledger_files
from hope.publication.miner_day import miner_day_documents
from hope.publication.rail import canonical_bytes

MIRROR_POST_PATH = "/internal/bittensor/v1/daily/mirror"
MIRROR_OBJECT_UPLOAD_PATH = "/internal/bittensor/v1/daily/mirror/object-upload"
MIRROR_OBJECT_COMMIT_PATH = "/internal/bittensor/v1/daily/mirror/object-commit"

_PROOF_HOW = (
    "leaf = sha256(0x00 || document_sha256); walk `proof` hashing "
    "sha256(0x01 || left || right) per step; the result must equal "
    "`feed_root`, which must equal the sha256 committed on chain by the "
    "validator hotkey"
)

_INDEX_HOW = (
    "each row's prev_sha256 must equal the previous row's sha256; "
    "fetch /v1/daily/{day}/receipt and run scripts/verify_day.py "
    "to reproduce that day's scores"
)


def _sha256_of(body) -> str:
    """Digest of the exact bytes that would be posted.

    Canonicalised (sorted keys, no incidental whitespace) so an unchanged
    document produces the same digest run after run — otherwise dict ordering
    alone would make every document look modified and nothing would ever be
    skipped.
    """
    import hashlib
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _read_envelope(path: str) -> dict:
    with ledger_files.open_text(path) as fh:
        return json.load(fh)


# Publish the standing dry run as a feed (see build_mirror_items). Off by
# default: the operator decides when miners see it.
PREVIEW_PUBLISH_ENV = "SN21_STANDING_PREVIEW_PUBLISH"


def _feed_days(root: str, feed_dir: str) -> list[str]:
    d = os.path.join(root, feed_dir)
    if not os.path.isdir(d):
        return []
    return sorted(f[:-5] for f in ledger_files.listdir(d)
                  if f.endswith(".json") and not f.startswith("_"))


def build_mirror_items(ledger_root: str,
                       recent_days: int | None = None,
                       lazy: bool = False) -> list[dict]:
    """Every mirrored path and its exact response body, current as of now.

    recent_days limits which RECEIPT and ACCURACY bodies are included (the
    last N by day) — they are immutable once published, so the daily run
    has no reason to re-ship history it already shipped. Proofs, index,
    root, and the series are always rendered in full: they legitimately
    change whenever a new day publishes. None = everything (backfill).

    lazy=True emits the receipt and allocation-audit items with a `file`
    (the envelope's path) instead of a `body`. A receipt is tens of
    megabytes of JSON and several times that as objects; ten of them at
    once was the executor's memory peak (4.5 GB on 13 Sept 2026, on a run
    that skipped nine of them as already shipped). The sync reads a file
    only when it is about to send it. Default False keeps the eager shape.
    """
    from hope.publication.feed_root import (
        day_proof,
        feed_root,
        published_days,
    )

    items: list[dict] = []

    def _doc(path: str, file: str) -> dict:
        return ({"path": path, "file": file} if lazy
                else {"path": path, "body": _read_envelope(file)})

    rec_days = _feed_days(ledger_root, "receipts")
    ship_rec = set(rec_days if recent_days is None else rec_days[-recent_days:])
    for day in rec_days:
        if day not in ship_rec:
            continue
        items.append(_doc(f"/v1/daily/{day}/receipt",
                          os.path.join(ledger_root, "receipts", f"{day}.json")))

    # The allocation audit ships with the receipt it is derived from: a
    # grouping is only checkable next to the predictions it was computed
    # over, so mirroring one without the other publishes an assertion
    # instead of evidence.
    audit_days = _feed_days(ledger_root, "allocation_audit")
    ship_audit = set(audit_days if recent_days is None
                     else audit_days[-recent_days:])
    for day in audit_days:
        if day not in ship_audit:
            continue
        items.append(_doc(f"/v1/daily/{day}/allocation-audit",
                          os.path.join(ledger_root, "allocation_audit", f"{day}.json")))

    # The standing dry run (rule amendment 2026-09-14) is published only when
    # the operator says so: it is what the amended rule WOULD rank, beside the
    # rule in force, so miners can see how the switch would move them before
    # it applies. Off by default — the file stays in the operator's store.
    if (os.environ.get(PREVIEW_PUBLISH_ENV) or "").strip().lower() in ("1", "true", "yes", "on"):
        prev_days = _feed_days(ledger_root, "standing_preview")
        ship_prev = set(prev_days if recent_days is None else prev_days[-recent_days:])
        for day in prev_days:
            if day not in ship_prev:
                continue
            items.append(_doc(f"/v1/daily/{day}/standing-preview",
                              os.path.join(ledger_root, "standing_preview", f"{day}.json")))

    acc_days = _feed_days(ledger_root, "accuracy")
    ship_acc = set(acc_days if recent_days is None else acc_days[-recent_days:])
    index_rows = []
    for day in acc_days:
        env = _read_envelope(
            os.path.join(ledger_root, "accuracy", f"{day}.json"))
        if day in ship_acc:
            items.append({"path": f"/v1/daily/{day}/accuracy", "body": env})
        receipt_sha = (env.get("document", {}).get("metrics", {})
                       .get("receipt_sha256"))
        index_rows.append({
            "day": day,
            "sha256": env.get("sha256"),
            "prev_sha256": env.get("document", {}).get("prev_sha256"),
            "receipt_sha256": receipt_sha,
            "receipt_available": bool(receipt_sha) and ledger_files.exists(
                os.path.join(ledger_root, "receipts", f"{day}.json")),
        })
        proof = day_proof(ledger_root, day)
        if proof is not None:
            proof = {**proof, "how_to_verify": _PROOF_HOW}
            items.append({"path": f"/v1/daily/{day}/proof", "body": proof})

    items.append({
        "path": "/v1/daily/index",
        "body": {"days": index_rows, "count": len(index_rows),
                 "how_to_verify": _INDEX_HOW}
        if index_rows else
        {"days": [], "count": 0, "note": "no daily documents published yet"},
    })

    days = published_days(ledger_root)
    items.append({
        "path": "/v1/daily/root",
        "body": {
            "feed_root": feed_root(ledger_root),
            "leaf_count": len(days),
            "covers": ({"first_day": days[0][0], "last_day": days[-1][0]}
                       if days else None),
            "note": ("null root means nothing has published yet — no anchor "
                     "should exist on chain either" if not days else
                     "compare against the sha256 committed on chain by the "
                     "validator hotkey"),
        },
    })

    try:
        from hope.publication.series_feed import build_series_document
        items.append({"path": "/v1/daily/accuracy-series",
                      "body": build_series_document(ledger_root)})
    except Exception:
        # The series is a convenience surface; its absence must not stop
        # receipts from reaching miners.
        pass

    # Admission verdicts — so "was my model admitted?" is answerable from
    # outside (two miners asked on the same day and the record could not
    # answer). Everything in it is already public at source.
    try:
        from hope.publication.verdict_feed import build_verdicts_document
        items.append({"path": "/v1/daily/admission-verdicts",
                      "body": build_verdicts_document(ledger_root)})
    except Exception:
        pass

    # Registration status — per hotkey, the digest CURRENTLY committed on chain,
    # whether it is admitted/pending/rejected, and (for an admitted-but-unscored
    # hotkey) the date its first predictions settle. Turns "admitted but the
    # dashboard shows nothing" into a self-answering question. Opens a subtensor,
    # so any chain hiccup just skips this convenience feed for the run.
    try:
        from hope.publication.registration_status_feed import build_registration_status_document
        items.append({"path": "/v1/daily/registration-status",
                      "body": build_registration_status_document(ledger_root)})
    except Exception:
        pass

    # The cumulative Prediction Performance document — the latest one only,
    # at a stable path. Like the series it is a convenience surface derived
    # entirely from the receipts above, so a reader can recompute it.
    try:
        perf_dir = os.path.join(ledger_root, "prediction_performance")
        if os.path.isdir(perf_dir):
            perf_days = sorted(n[:-5] for n in os.listdir(perf_dir)
                               if n.endswith(".json"))
            if perf_days:
                with open(os.path.join(perf_dir,
                                       f"{perf_days[-1]}.json")) as fh:
                    items.append({"path": "/v1/daily/prediction-performance",
                                  "body": json.load(fh)})
    except Exception:
        pass

    # Each group's accuracy day by day over the last 30 documents, for the
    # website's chart: a few numbers per group and day, not 30 whole
    # documents (13 Nov 2026).
    try:
        from hope.reporting.performance_series import build_series
        series = build_series(os.path.join(ledger_root, "prediction_performance"))
        if series:
            items.append({"path": "/v1/daily/prediction-performance-series", "body": series})
    except Exception:
        pass

    # Absence penalties change standings, and standings must stay
    # reproducible from public documents alone — so the applied-penalty log
    # publishes beside the receipts. Empty log publishes as an empty list,
    # which is itself the statement "no penalties have been charged".
    try:
        from hope.scoring.absence_penalty import penalty_log
        from hope.scoring.standing_ledger import load_cancellations
        items.append({"path": "/v1/daily/absence-penalties",
                      "body": {"note": ("every applied absence penalty: one "
                                        "standing entry per missed episode "
                                        "at the published floor score. A "
                                        "charge caused by an operator-side "
                                        "failure is corrected by a record in "
                                        "`cancellations`, never deleted — "
                                        "standings exclude cancelled entries."),
                               "penalties": penalty_log(ledger_root),
                               "cancellations": load_cancellations(ledger_root)}})
    except Exception:
        pass

    return items


# Keep each POST comfortably inside proxy/worker request limits. The
# reconstruction-era receipts are tens of megabytes; one monolithic POST
# 502'd at the gateway on the first live run (21 Aug), which is how this
# number earned its existence.
MAX_POST_BYTES = 4_000_000

# Documents over this size never travel in a batch: they are published to
# object storage through a presigned upload (_ship_object). A receipt grows
# with every horizon that matures, and a large one pushed through the operator
# API in a batch exhausted the receiving process, taking the rest of that
# day's documents down with it.
LARGE_OBJECT_BYTES = 4_000_000

# Committing has the operator read the whole object back to check it.
OBJECT_COMMIT_TIMEOUT = 900

_HOTKEY_RE = re.compile(r"^[A-Za-z0-9]{40,64}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


# Gateway statuses worth a retry: the operator backend can 502/503/504 on cold
# start or under load, and one blip must not leave the public mirror stale until
# the next hourly run (2026-08-24: a single 502 mid-sync did exactly that, and
# because index/root ship in the LAST batches, the whole feed read as of the
# previous day for an hour). 4xx (bad key, bad payload) never fixes on retry.
_RETRY_STATUSES = frozenset({502, 503, 504})


class MirrorSyncError(RuntimeError):
    """Raised when batches remain failed after retries. Carries the summary so
    the caller (and the heartbeat) can see what shipped and what did not."""

    def __init__(self, summary: dict):
        self.summary = summary
        failed_paths = [p for f in summary["failed_posts"] for p in f["paths"]]
        super().__init__(
            f"{len(summary['failed_posts'])} of {summary['posts']} mirror "
            f"batches failed after retries (stored {summary['stored']}; "
            f"index/root/absence-penalties were still attempted). "
            f"failed paths: {failed_paths[:8]}")


def wire_items(items: list[dict]) -> list[dict]:
    """The POST form of mirror items: each document travels as `body_raw`,
    its rail-canonical bytes as one string, instead of as a parsed `body`.
    The mirror stores that string verbatim and lets its database parse it,
    so a large receipt (tens of megabytes on a busy day) never has to be
    rebuilt as objects on the receiving side. The bytes are the same ones
    the executor signs (rail.canonical_bytes), so attestation is
    unchanged. Pure."""
    out = []
    for it in items:
        body = it.get("body")
        if isinstance(body, (dict, list)):
            out.append({"path": it.get("path"),
                        "body_raw": canonical_bytes(body).decode()})
        else:
            out.append(dict(it))
    return out


def _request(build, timeout: int, retries: int = 3,
             backoff: float = 2.0) -> bytes:
    """Send `build()` with the mirror's retry policy: gateway statuses and
    transport errors retry with backoff; any other HTTP error raises at once."""
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(build(), timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code not in _RETRY_STATUSES or attempt == retries:
                raise
        except urllib.error.URLError:
            # socket timeout / connection reset / DNS blip — all transient.
            if attempt == retries:
                raise
        time.sleep(backoff * (2 ** attempt))   # 2s, 4s, 8s
    raise RuntimeError("unreachable: retry loop neither returned nor raised")


def _api_json(api_url: str, api_key: str, route: str, payload: dict,
              timeout: int, retries: int = 3, backoff: float = 2.0) -> dict:
    data = json.dumps(payload).encode()

    def build():
        return urllib.request.Request(
            api_url.rstrip("/") + route,
            data=data,
            method="POST",
            headers={"X-API-Key": api_key, "Content-Type": "application/json"})

    return json.loads(_request(build, timeout, retries, backoff).decode())


def _post(api_url: str, api_key: str, items: list[dict],
          timeout: int, retries: int = 3, backoff: float = 2.0) -> dict:
    return _api_json(api_url, api_key, MIRROR_POST_PATH,
                     {"items": wire_items(items)}, timeout, retries, backoff)


def _put_object(upload_url: str, data: bytes, timeout: int) -> None:
    """PUT the exact bytes to a presigned URL. The signature covers the
    content type, so it must be the one the URL was issued for."""
    def build():
        return urllib.request.Request(
            upload_url, data=data, method="PUT",
            headers={"Content-Type": "application/json"})

    _request(build, timeout)


def receipt_summary(envelope: dict) -> dict:
    """What the mirror needs to answer a per-miner request for a hotkey that
    has no slice: how many miners scored, and which hotkeys have entries.
    "No entries" is only a true answer for a hotkey not on the list. Pure."""
    metrics = envelope.get("document", {}).get("metrics", {})
    hotkeys = sorted({e.get("miner") for e in metrics.get("entries", [])
                      if isinstance(e.get("miner"), str)
                      and _HOTKEY_RE.match(e["miner"])})
    return {"miners": metrics.get("miners"), "hotkeys": hotkeys}


def _ship_object(api_url: str, api_key: str, path: str, raw: bytes,
                 envelope_sha: str | None, summary: dict | None,
                 timeout: int) -> dict:
    """Publish one large document through object storage: ask for an upload
    URL, PUT the exact bytes, then commit. The operator reads the object back
    and refuses the commit unless size and sha256 match, so a path can never
    point at bytes other than the ones signed here.

    Takes the envelope's own sha256 and the receipt summary as values, not
    the parsed document: by the time a large receipt is uploaded its parsed
    form has been released (see sync_mirror), and only the bytes remain."""
    if not (isinstance(envelope_sha, str) and _HEX64_RE.match(envelope_sha)):
        envelope_sha = None
    spec = {
        "path": path,
        "size_bytes": len(raw),
        "content_sha256": hashlib.sha256(raw).hexdigest(),
        "envelope_sha256": envelope_sha,
        "summary": summary,
    }
    grant = _api_json(api_url, api_key, MIRROR_OBJECT_UPLOAD_PATH, spec, timeout)
    _put_object(grant["upload_url"], raw, timeout)
    return _api_json(api_url, api_key, MIRROR_OBJECT_COMMIT_PATH, spec,
                     OBJECT_COMMIT_TIMEOUT)


# Key in the shipped record for file-backed documents: path -> [size, mtime,
# digest]. Not a mirrored path, so it can never collide with one.
_FILES_KEY = "_files"


# Receipts the mirror may hold whose per-miner slices did not all arrive. Kept in
# the shipped record (never a mirrored path), so the next run renders the slices
# again instead of taking the receipt as done because the mirror holds it.
_SLICES_OWED_KEY = "_slices_owed"


def _shipped_path(ledger_root: str) -> str:
    return os.path.join(ledger_root, "_mirror_shipped.json")


def _load_shipped(ledger_root: str) -> dict:
    try:
        with open(_shipped_path(ledger_root)) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        # No record, or an unreadable one, means ship everything. Re-sending a
        # document the mirror already holds costs a request; skipping one it
        # does not hold costs a day nobody can verify.
        return {}


def _record_shipped(ledger_root: str, confirmed: dict) -> None:
    tmp = _shipped_path(ledger_root) + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(confirmed, fh)
        os.replace(tmp, _shipped_path(ledger_root))
    except OSError:
        # Losing the record only costs a re-send next run.
        pass


ENVELOPE_SHA_HEADER = "X-Envelope-SHA256"


def _mirror_has(api_url: str, path: str, timeout: int = 20,
                expected_sha: str | None = None) -> bool:
    """Whether the mirror already serves THIS document at `path`, without
    fetching the body.

    Needed because the documents worth skipping are exactly the ones that
    could never be recorded: the three biggest receipts time out on upload,
    so a record built only from successful posts would never contain them and
    they would be retried for ever. The mirror has held them since the day
    they were first published — this asks, in a request that transfers no
    body, rather than pushing 35MB to find out.

    Existence alone is not enough: an attested document can be re-signed
    (a chain repair re-issues every later day at the same path), and a path
    that merely exists would then be adopted and the corrected document
    never shipped. The mirror reports the envelope sha256 it holds in
    `X-Envelope-SHA256`; when `expected_sha` is given the answer is yes only
    if they match. A mirror that does not report one is treated as not
    holding the document — the safe direction is "send it".
    """
    req = urllib.request.Request(api_url.rstrip("/") + path, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if not (200 <= resp.status < 300):
                return False
            if expected_sha is None:
                return True
            held = (resp.headers.get(ENVELOPE_SHA_HEADER) or "").strip()
            return bool(held) and held == expected_sha
    except Exception:      # absent, unreachable, anything
        return False       # the safe answer is "send it"


def _is_immutable(path: str) -> bool:
    """Documents that never change once published.

    A receipt and an accuracy document are attested and hash-chained; the
    rail refuses to republish them, so their bytes are fixed for ever. Proofs,
    the root, the index and the accuracy series are NOT immutable — they are
    re-rendered every time a day publishes, because the root rolls — and must
    ship on every run.
    """
    return (path.endswith(("/receipt", "/accuracy"))
            # a miner's slice is derived from an immutable receipt
            or "/miner/" in path)


def sync_mirror(ledger_root: str, api_url: str, api_key: str,
                timeout: int = 120,
                recent_days: int | None = None) -> dict:
    """Render and POST everything, batched by size. An oversized single
    item still ships alone — the endpoint has no per-item cap, only the
    gateway's request limit, and one item per request is as small as a
    request gets.

    Documents that cannot change are sent once. The feed re-sent every
    published receipt on every run — the three largest are 35MB, 29MB and
    13MB — and those uploads timed out, so a run that had published
    correctly reported a failed sync and turned the heartbeat red. Nothing
    was ever missing; the same frozen bytes were being pushed daily. A
    document is skipped only after the mirror has confirmed storing that
    exact sha256, so a changed document always ships.
    """
    items = build_mirror_items(ledger_root, recent_days=recent_days, lazy=True)

    shipped = _load_shipped(ledger_root)
    # The record also remembers, per file-backed document, the file's size
    # and mtime next to the digest it produced (under `_files`, never a
    # mirrored path). An unchanged immutable file with a shipped digest is
    # then skipped WITHOUT being read: the only receipts that are parsed on
    # a normal day are the ones that are new.
    files: dict = dict(shipped.get(_FILES_KEY) or {})
    owed: set = set(shipped.get(_SLICES_OWED_KEY) or [])
    # Kept beside the items, never inside them: the ingest endpoint validates
    # the item shape, so an extra key would travel to the mirror and could be
    # rejected there.
    digest_of: dict[str, str] = {}
    skipped: list[str] = []
    adopted: list[str] = []
    # Small documents travel in batches; large ones go to object storage
    # (see below). A large document is kept here as its canonical BYTES
    # only. The parsed form of a busy day's receipt is many times the size
    # of the bytes, and the loop used to hold every one of them — plus a
    # second serialisation for the digest, a third for the batch — until the
    # end of the run; that is what pushed the mirror stage's memory into the
    # gigabytes. Now a document is serialised once, its digest is taken from
    # those bytes, and the objects are released as soon as the bytes exist.
    small: list[dict] = []
    large: list[tuple[str, bytes, str | None]] = []
    for it in items:
        path = it.get("path") or ""
        if "file" in it:
            file = it["file"]
            try:
                st = ledger_files.stat(file)
                stamp = [st.st_size, int(st.st_mtime)]
            except OSError:
                stamp = None
            cached = files.get(path)
            if (stamp is not None and cached and list(cached[:2]) == stamp
                    and _is_immutable(path) and shipped.get(path) == cached[2]
                    and path not in owed):
                digest_of[path] = cached[2]
                skipped.append(path)
                continue
            body = _read_envelope(file)
        else:
            stamp = None
            body = it.get("body")
        if isinstance(body, (dict, list)):
            raw = canonical_bytes(body)
            digest = hashlib.sha256(raw).hexdigest()
        else:
            raw = None
            digest = _sha256_of(body)
        if stamp is not None:
            files[path] = [stamp[0], stamp[1], digest]
        digest_of[path] = digest
        envelope_sha = body.get("sha256") if isinstance(body, dict) else None
        if _is_immutable(path) and path not in owed:
            if shipped.get(path) == digest:
                skipped.append(path)
                continue
            # No record, but the mirror may already hold it from before this
            # bookkeeping existed — which is true of every receipt published
            # so far, including the ones too large to re-upload. Ask before
            # sending. (A receipt that still owes slices is never taken as
            # done here: the mirror holding it says nothing about its slices.)
            if _mirror_has(api_url, path, expected_sha=envelope_sha):
                shipped[path] = digest
                adopted.append(path)
                skipped.append(path)
                continue
        if raw is not None and len(raw) > LARGE_OBJECT_BYTES:
            large.append((path, raw, envelope_sha))
        else:
            small.append({"path": path, "body": body})
        del body, raw

    stored = 0
    rejected: list = []
    failed: list = []
    posts = 0
    items_sent = 0
    confirmed = dict(shipped)

    def _post_batched(docs: list[dict]) -> None:
        """POST `docs` in size-bounded batches, recording what the mirror
        accepted. Never aborts on a failed batch: the index, root and the
        absence-penalty log ride in the final batches, and a stale root is
        worse than a missing receipt. Failures are surfaced after every
        batch has been attempted."""
        nonlocal stored, posts, items_sent
        batch: list[dict] = []
        batch_bytes = 0

        def flush() -> None:
            nonlocal stored, posts, items_sent, batch, batch_bytes
            if not batch:
                return
            index = posts
            posts += 1
            items_sent += len(batch)
            try:
                out = _post(api_url, api_key, batch, timeout)
                stored += int(out.get("stored") or 0)
                batch_rejected = out.get("rejected") or []
                rejected.extend(batch_rejected)
                # Only what the mirror actually accepted. A rejected path
                # must not be recorded as shipped, or it is never sent again.
                bad = {r.get("path") if isinstance(r, dict) else r
                       for r in batch_rejected}
                for it in batch:
                    p = it.get("path") or ""
                    if _is_immutable(p) and p not in bad and p in digest_of:
                        confirmed[p] = digest_of[p]
            except Exception as e:
                failed.append({"batch": index,
                               "paths": [it.get("path") for it in batch],
                               "error": str(e)})
            batch, batch_bytes = [], 0

        for it in docs:
            size = len(json.dumps(it))
            if batch and batch_bytes + size > MAX_POST_BYTES:
                flush()
            batch.append(it)
            batch_bytes += size
        flush()

    # Every small document ships first: the index, root and allocation audit
    # must never wait on a receipt.
    _post_batched(small)
    del small

    # Large documents are published to object storage, one at a time. A
    # receipt published that way has no parsed copy on the mirror to filter
    # per miner, so its per-miner route bodies are rendered here, with the
    # validator route's own function, posted, and released — all before the
    # next receipt is parsed, so the run holds at most one parsed receipt.
    for path, raw, envelope_sha in large:
        summary = None
        slice_prefix = None
        if path.endswith("/receipt"):
            body = json.loads(raw)
            if isinstance(body, dict):
                day = path.split("/")[3]
                slice_prefix = path[: -len("receipt")] + "miner/"
                summary = receipt_summary(body)
                slices: list[dict] = []
                for hotkey, doc in miner_day_documents(body, day).items():
                    if not _HOTKEY_RE.match(hotkey):
                        continue
                    slice_path = f"{slice_prefix}{hotkey}"
                    digest = _sha256_of(doc)
                    digest_of[slice_path] = digest
                    if shipped.get(slice_path) == digest:
                        skipped.append(slice_path)
                        continue
                    slices.append({"path": slice_path, "body": doc})
                del body
                _post_batched(slices)
                del slices
        # A receipt that only owes slices is not uploaded a second time when
        # the mirror already holds these exact bytes.
        held = path in owed and _mirror_has(api_url, path, expected_sha=envelope_sha)
        if not held:
            try:
                _ship_object(api_url, api_key, path, raw, envelope_sha, summary,
                             timeout)
            except Exception as e:
                failed.append({"batch": f"object:{path}", "paths": [path],
                               "error": str(e)})
                continue
            stored += 1
        # A receipt counts as shipped only together with its miner slices.
        # Slices are rendered only for receipts a run sends, so recording the
        # receipt while one of its slices failed would leave that slice
        # missing for good.
        failed_paths = {p for f in failed for p in f["paths"]}
        rejected_paths = {r.get("path") if isinstance(r, dict) else r
                          for r in rejected}
        slices_ok = slice_prefix is None or not any(
            p and p.startswith(slice_prefix)
            for p in failed_paths | rejected_paths)
        if _is_immutable(path) and path in digest_of and slices_ok:
            confirmed[path] = digest_of[path]
        if slice_prefix is not None:
            # The receipt is on the mirror now. Until every slice is too, it
            # stays owed, so the next run renders and sends the missing ones.
            (owed.discard if slices_ok else owed.add)(path)
    if files:
        confirmed[_FILES_KEY] = files
    if owed:
        confirmed[_SLICES_OWED_KEY] = sorted(owed)
    else:
        confirmed.pop(_SLICES_OWED_KEY, None)
    _record_shipped(ledger_root, confirmed)
    summary = {"success": not failed, "stored": stored, "rejected": rejected,
               "items_sent": items_sent, "posts": posts,
               "objects": len(large),
               "skipped_unchanged": len(skipped),
               "adopted_from_mirror": len(adopted), "failed_posts": failed}
    if failed:
        raise MirrorSyncError(summary)
    return summary
