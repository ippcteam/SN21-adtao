# SN21 — Training a model (one path, end to end)

| | |
| :---- | :---- |
| **Audience** | Miners |
| **Status** | Authoritative training path for the daily stream |
| **Last updated** | 2026-12-08 |
| **Prerequisites** | Registered hotkey ([quickstart §2](./miner_quickstart.md)) |

One route from published data to a container the subnet will run. Six steps,
each with the exact command. If a step needs something that does not exist
yet, it says so rather than inventing a CLI.

> **From 20 Dec 2026, train on v5, v6, v7, v8 and v9 together** (section 1).
> v9 (`training-v9-2026-12`) adds the next windows, **19 Oct – 1 Nov 2026**, in
> v8's shape, and is the first slice with **shared negative-list changes**.
> v8 (`training-v8-2026-12`) adds the windows **5 – 18 Oct 2026**, in v7's
> shape, and is the first slice in which **each action in a combined bundle
> is its own change** on every record, as in live payloads from 2026-12-01
> ([MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md#each-action-in-a-combined-bundle-is-its-own-change-payload-correction-effective-2026-12-01)).
> v7 (`training-v7-2026-11`) covers **21 Sep – 4 Oct 2026** and is the first
> slice with **the two payload corrections applied** (below). v6
> (`training-v6-2026-11`) covers **15 Aug – 20 Sep 2026** and v5
> (`training-v5-2026-10`) keeps v4's windows (15 Jun – 14 Aug). All four are
> Search campaigns only, with the change descriptions, account context and
> measurement rules that apply from the run of 2026-10-30.
>
> **From the run of 2026-11-07, two payload fields are corrected**: a target on
> Maximize Conversion Value is sent as ROAS, and `conversion_value_micros` is
> in micros (so `avg_roas` is a real ratio). v7 and v8 carry the corrected
> values; v6 and earlier carry the old ones. How to line them up:
> [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md#two-payload-corrections-published-2026-10-31-effective-2026-11-07).
>
> **What you are training on, plainly.** **v4**
> (`training-v4-2026-10`): windows **15 Jun – 14 Aug 2026**, every record in
> **exactly the shape of a live daily basket episode**: the same payload the
> executor sends your container each day (campaign type, bid strategy,
> industry, change velocity, diagnostics, daily clicks, impressions and
> impression share), with the labels the scorer grades on. v2
> (`training-v2-2026-08`, windows 15 Jun – 4 Aug) and v3
> (`training-v3-2026-09`, windows 5 – 14 Aug) cover the same period in an
> older, thinner shape and remain available. The live contract is the
> **daily stream** (`BD-*` baskets, 7/14/**28**-day), and the expanded change
> types are in these bundles **and** in live daily baskets from
> **20 August 2026**.
>
> Two things are deliberately excluded from the live baskets: IP-blocklist
> hygiene churn, and budget moves under 5 per day. A budget move is left out
> when the episode's only change is the budget and its **net** move over the
> episode window (the budget before the window against the budget after it) is
> under 5 in the account's own currency. A budget change inside a window with
> other changes is a composite episode and is kept. This applies to episodes
> from windows ending 2026-08-20.
>
> **Corrected 2026-11-03.** This note said the budget rule also applies to the
> training bundles. It does not apply to v5 or earlier: their windows were
> classified before the rule, and about half of v5's budget episodes move less
> than 5. To match live baskets, drop pure-budget episodes whose
> `|to − from|` is under 5. v6's windows from 2026-08-20 follow the rule. Asked
> by a miner.
>
> **Release policy.** A slice is published once every window in it is old
> enough for all three horizons to have settled **and** the held-out
> evaluation set has moved past it. The held-out set is always drawn from
> windows *after* the last published slice, so later windows stay
> unpublished until the next rotation. Slices are announced here and on the
> releases page; nothing is refreshed silently.
>
> **Schedule: a new slice every 2 weeks (from 2026-11-04).** Each release adds
> the next 2 weeks of windows whose 28-day results have settled, and the
> held-out set moves to the days after them first. Windows settle about 5 weeks
> after they close, so a slice always ends about 6 weeks before its release
> date.
>
> | Slice | Windows | Release (about) |
> | :---- | :---- | :---- |
> | v6 | 2026-08-15 – 2026-09-20 | published 2026-11-03 |
> | v7 | 2026-09-21 – 2026-10-04 | published 2026-11-19 |
> | v8 | 2026-10-05 – 2026-10-18 | published 2026-12-08 |
> | v9 | 2026-10-19 – 2026-11-01 | published 2026-12-20 |
> | v10 | 2026-11-02 – 2026-11-15 | about 2026-12-31 |
>
> and every 2 weeks after that. A date can move by a few days when the checks
> before publishing find something to fix; the new date is posted here first.

---

> **Account and campaign codes: new in every slice from the next one (12 Oct 2026).**
> Accounts, campaigns and ad groups appear as one-way codes, never as their
> real IDs. In v4 and earlier slices an advertiser keeps the same code across
> slices. From the next slice on, every slice gets its own codes: within one
> slice the same campaign always has the same code, so its records still link
> up, but the same advertiser has a different code in every slice, so slices
> cannot be joined to follow one advertiser over time. v4 and earlier stay
> exactly as published. Each slice's `_manifest` says which codes it uses.

## 1. Get the data

**Training data v9: the next windows (published 2026-12-20):**
7,051 episodes, windows **2026-10-19 – 2026-11-01**, gzipped JSONL (43 MB;
595 MB unpacked), first line a `_manifest`. The same record shape and label
rules as v8, with one addition:

- **Shared negative-list changes** are episodes: adding or removing negative
  keywords in a shared list applied to Search campaigns (types
  `SHARED_NEGATIVE_KEYWORD_ADD` / `SHARED_NEGATIVE_KEYWORD_REMOVE`, on their
  own or inside a combined bundle). 822 of the 7,051 records include one.
- Each action in a combined bundle is its own change, and the two payload
  corrections from the run of 2026-11-07 are applied, as in v8. **Search
  campaigns only**; every record has all three horizons.

Codes in v9 are new to this slice: records cannot be joined to v8 or earlier.
Performance Max episodes are not in v9 (they reach live baskets from the run
of 2026-11-08). The held-out evaluation set has moved to windows after
2026-11-01.

```bash
curl -L -o SN21_training_v9.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v9-2026-12/SN21_training_v9.jsonl.gz
gunzip SN21_training_v9.jsonl.gz
```

**Training data v8: the next windows (published 2026-12-08):**
5,286 episodes, windows **2026-10-05 – 2026-10-18**, gzipped JSONL (22 MB;
267 MB unpacked), first line a `_manifest`. The same record shape and label
rules as v7, with one difference:

- **Each action in a combined bundle is its own change**, on every record,
  as in live payloads from the run of 2026-12-01: its own `type` and its own
  `magnitude`, and a target's metric from the campaign's own bid strategy
  (MINER_MODEL_SPEC.md, "Each action in a combined bundle is its own
  change"). v7 and earlier carry the old form: inside a combined bundle, read
  an action's `type` and `magnitude` as the bundle's.
- The two payload corrections from the run of 2026-11-07 are applied, as in
  v7. **Search campaigns only**; every record has all three horizons.

Codes in v8 are new to this slice: records cannot be joined to v7 or earlier.
Shared negative-list changes and Performance Max episodes are not in v8 (the
first shared-list episodes are from the week of 19 Oct; they come with v9,
about 17 Dec). The held-out evaluation set has moved to windows after
2026-10-18.

```bash
curl -L -o SN21_training_v8.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v8-2026-12/SN21_training_v8.jsonl.gz
gunzip SN21_training_v8.jsonl.gz
```

**Training data v7: the next windows (published 2026-11-19):**
5,982 episodes, windows **2026-09-21 – 2026-10-04**, gzipped JSONL (27 MB;
403 MB unpacked), first line a `_manifest`. The same record shape and label
rules as v5 and v6, with one difference:

- **The two payload corrections from the run of 2026-11-07 are applied**, as
  in live payloads: `conversion_value_micros` is in micros, `avg_roas` is a
  real ratio, and a target on Maximize Conversion Value is sent as ROAS. v6
  and earlier carry the old values; to train on them together, line the
  older slices up as MINER_MODEL_SPEC.md, "Two payload corrections", says.
- **Search campaigns only**, with the change descriptions, account context and
  the industry path one level up, each built as of the end of its own change
  window. Every record has all three horizons.

Codes in v7 are new to this slice: records cannot be joined to v6 or earlier.
Shared negative-list changes and Performance Max episodes are not in v7 (the
first shared-list episodes are from the week of 19 Oct; they come with v9,
about 17 Dec). The held-out evaluation set has moved to windows after
2026-10-04.

```bash
curl -L -o SN21_training_v7.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v7-2026-11/SN21_training_v7.jsonl.gz
gunzip SN21_training_v7.jsonl.gz
```

**Training data v6: the next windows (published 2026-11-03):**
13,224 episodes, windows **2026-08-15 – 2026-09-20**, gzipped JSONL (53 MB;
1.1 GB unpacked), first line a `_manifest`. Same record shape, same payload
contents and same label rules as v5 (below), so the two can be used together:

- **Search campaigns only**, with the change descriptions, account context and
  the industry path one level up, each built as of the end of its own change
  window.
- **Labels measured live.** Almost all of these windows (92–100% by week) were
  measured as the live daily results are, at the live age (10 / 17 / 31 days
  after the change, the 2-day settling window in SN21_SCORING.md), so they
  include no more late-reported conversions than a live label. The labels
  follow the measurement rules in force from 2026-10-30.
- **The two payload corrections from the run of 2026-11-07 are not applied**,
  as in v5 (MINER_MODEL_SPEC.md, "Two payload corrections", says how to line
  them up).

Codes in v6 are new to this slice: records cannot be joined to v5 or earlier.
Shared negative-list changes and Performance Max episodes are not in v6 (they
start after its windows). The held-out evaluation set has moved to windows
after 2026-09-20.

```bash
curl -L -o SN21_training_v6.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v6-2026-11/SN21_training_v6.jsonl.gz
gunzip SN21_training_v6.jsonl.gz
```

**Training data v5: the rules from 30 Oct 2026 (published 2026-10-23):**
27,325 episodes, windows **2026-06-15 – 2026-08-14** (the same windows
as v4), gzipped JSONL (85 MB; 1.7 GB unpacked), first line a `_manifest`. The record shape is v4's
(below), with three differences:

- **Search campaigns only.** Records on campaigns of another type (1.3% of
  v4, see "Campaign types" under v4) are left out.

- **Payloads carry the change descriptions and account context** that live
  baskets carry from the run of 2026-10-30 (`descriptor` on each action,
  `bundle_summary.change_descriptor`, `action_bundle.change_context`; see
  MINER_MODEL_SPEC.md, "Change descriptions and account context"), and the
  account's industry path one level up (MINER_MODEL_SPEC.md, "Industry path
  one level up"). Each is built as of the end of its own change window,
  exactly as for a live episode.
- **Labels follow the measurement rules in force from 2026-10-30**
  (SN21_SCORING.md, "How each result is measured"): the 28 days before the
  change as the comparison period, every day with data counted in both
  periods, no efficiency result when the period after spent money and got no
  conversions, and no conversion or efficiency result when fewer than 3
  conversions were expected after the change. Such a label has
  `conversions_delta_pct` and/or `efficiency_delta_pct` set to `null`; its
  `cost_delta_pct` is still there and is still scored. Train your cost head
  on these records too.

Codes in v5 are new to this slice: records cannot be joined to v4 or earlier.
Shared negative-list changes are not in v5 (they are recorded from 17 Oct
2026, after its windows).

```bash
curl -L -o SN21_training_v5.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v5-2026-10/SN21_training_v5.jsonl.gz
gunzip SN21_training_v5.jsonl.gz
```

v5 is the slice to train on for scoring from 2026-10-30: v4's windows, with
what the live basket will then carry and labels measured the way the live
results will be.

**Training data v4: live basket shape (9 Oct 2026):** 27,768
episodes, windows **2026-06-15 – 2026-08-14**, gzipped JSONL (61 MB; 1.1 GB
unpacked), first line a `_manifest`. Each record is
`{"episode_id", "input", "labels"}`:

- `input` is a daily basket episode exactly as served:
  `{"episode_id", "transition_key", "payload", "system_estimate"}`. Read it
  the way you read a live episode.
- `labels` has `"7"`, `"14"` and `"28"` on every record, each with
  `cost_delta_pct`, `conversions_delta_pct`, `efficiency_delta_pct`,
  `goal_basis` and `finalized_on`. `efficiency_delta_pct` is the CPA delta on
  a `cpa` basis and the conversion-value delta on a `conversion_value` basis,
  as the scorer grades it. Goal basis: cpa 25,802 · conversion_value 1,966.
- Every payload is built **as of the end of its own change window**: no field
  uses data from after the change.
- Episode ids are basket ids, so they do not match v2/v3 ids for the same
  change.
- **Campaign types.** 368 of the 27,768 records (1.3%) are changes on
  campaigns that are not Search campaigns: Performance Max 133, Shopping 116,
  Demand Gen 67, Display 39, Video 6, Local Services 4, Travel 3. On every
  record, `input.payload.campaign_metadata[0].campaign_type` names the
  campaign's type. Daily baskets are selected from campaigns recorded as
  Search, and nearly all episodes in them since September are on Search
  campaigns, so you may want to leave these 368 records out of training.
  From `BD-2026-11-08`, baskets also hold campaign-level changes on
  Performance Max campaigns (MINER_MODEL_SPEC.md, *Performance Max
  campaigns*); the 133 Performance Max records here were built before that
  rule.

```bash
curl -L -o SN21_training_v4.jsonl.gz \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v4-2026-10/SN21_training_v4.jsonl.gz
gunzip SN21_training_v4.jsonl.gz
```

A note on v2/v3: their `pre_window.weekly_series` values are per-day averages
over the spending days of each week, not weekly totals. v4 carries the live
basket's daily series instead. The reference model (`reference_model/model.py`)
reads the budget change from the live layout
(`payload.action_bundle.actions[].magnitude`), so its budget lean works on live
baskets and on v4 records alike.

**Rich training bundle v3 — slice 2 (24 Sep 2026):** 7,132
reconstructed daily-stream episodes, windows **2026-08-05 – 2026-08-14**,
one JSON object per line, first line a `_manifest`. Same record shape as v2,
plus `account_state.goal_basis` inline on every record (the basis you are
graded on — no join needed). Label coverage: 7-day 6,951 · 14-day 7,060 ·
28-day 7,132.

```bash
curl -L -o SN21_rich_training_v3.jsonl \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v3-2026-09/SN21_rich_training_v3.jsonl
```

**Rich training bundle v2 (train on this too):** 29,129 reconstructed
daily-stream episodes, windows **2026-06-15 – 2026-08-04**. Labels are
measured results, not simulations.

```bash
curl -L -o SN21_rich_training_v2.jsonl \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v2-2026-08/SN21_rich_training_v2.jsonl
```

Both are on the [releases page](https://github.com/ippcteam/SN21-adtao/releases).
The two slices share no episode; concatenate them (skip each file's
`_manifest` line).

Each record is `{"episode_id", "input": {"payload", "transition_key"}, "labels"}`.
`input.payload` is what you train on:

| Field | What it is |
| :---- | :---- |
| `pre_window` | 60-day baseline (`avg_daily_cost_micros`, conversions, conversion value, `baseline_days` / `active_days`) plus an 8-week `weekly_series` (`cost_micros`, `conversions`; a week may be `null`) |
| `account_state.archetypes` | Detected archetypes in the 30 days before the change — present on **84%** of records |
| `action_bundle.actions` | Each change: `type`, `ts`, `op`, `entity_type`, `client_type`, plus `from_value` / `to_value` or `from_strategy` / `to_strategy` when they apply |
| `action_bundle.bundle_summary` | `action_count`, `action_types`, `transition_key`, `source_mix` (`user` / `system` from the Google Ads client type) |
| `labels` | Settled deltas vs the 60-day baseline: `cost_delta_pct`, `conversions_delta_pct`, `cpa_delta_pct`, `conversion_value_delta_pct` at horizons **7** (28,592), **14** (23,384), **28** (14,849) |

> **Which efficiency label is graded — the basis map.** Every record carries
> both `cpa_delta_pct` and `conversion_value_delta_pct`, but each episode is
> graded on only **one**, the account's own optimization basis. The map from
> `episode_id` to that basis is published for this exact corpus at
> `https://hope-bittensor-api.onrender.com/v1/daily/training-basis-map`
> (`{episode_id, efficiency_basis, source, guarded}`; `efficiency_basis` is
> `cpa` or `conversion_value`). It covers the training-v2 episodes; the daily
> map at `/v1/daily/episode-basis-map` covers settled daily-receipt episodes
> up to 2026-08-23 (later receipts carry `efficiency_basis` on each outcome)
> and does not overlap this corpus. From the next refresh, the basis also ships
> inline on each record as `account_state.goal_basis`. See
> [MINER_MODEL_SPEC](./MINER_MODEL_SPEC.md#account_stategoal_basis--which-efficiency-metric-you-are-scored-on).

**Change types (v2 counts; v3 has the same families — 3,099 budget, 1,773
negative-keyword adds, 828 target-value, 821 bid-strategy, 594 criterion, 468
asset, 433 pause; 1,526 of its 7,132 records are composite).** Not only budget
and pause. About 16.9k v2 records are **composite** windows — several changes
land together; predict the net effect.

| Type | Episodes containing it | Signal |
| :---- | ---: | :---- |
| `BUDGET_CHANGE` | 15,422 | `from_value` / `to_value` (daily budget) |
| `NEGATIVE_KEYWORD_ADD` | 6,720 | criterion create |
| `CAMPAIGN_PAUSE` | 3,465 | campaign status → paused |
| `TARGET_VALUE_CHANGE` | 2,801 | new tCPA / tROAS |
| `CRITERION_CHANGE` | 2,434 | campaign / ad-group criterion update |
| `BID_STRATEGY_CHANGE` | 1,721 | `from_strategy` / `to_strategy` |
| `ASSET_CHANGE` | 804 | campaign asset |
| `NEGATIVE_KEYWORD_REMOVE` | 602 | criterion remove |
| Also present | — | `GEO_CHANGE`, `SCHEDULE_CHANGE`, `AUDIENCE_CHANGE`, `KEYWORD_ADD` / `KEYWORD_REMOVE`, `AD_CREATE` / `AD_PAUSE` / `AD_ENABLE` / `AD_REMOVE`, `ADGROUP_*`, `DEMOGRAPHIC_CHANGE`, `DEVICE_TARGETING_CHANGE`, `PLACEMENT_CHANGE`, `CRITERION_*` |

Campaign identifiers are one-way hashes. This release is
**campaign-resolvable** changes; keyword-level (ad-group-scoped) episodes
follow in a later release. Outcome deltas naturally skew negative: many real
changes intentionally cut volume. `source_mix` treats web/mobile as `user`
and scripts/API/rules as `system`.

A held-out evaluation set is **never** published. It is drawn from windows
after the last published slice, and any training episode overlapping it has
been removed from the bundles. That set is the only clean benchmark that
exists; publishing it would destroy it permanently.

**Weekly-era bundle (superseded for training):** the 10,791-record
[`SN21_training_bundle.jsonl`](https://github.com/ippcteam/SN21-adtao/releases/tag/training-bundle-2026-08)
is still available. It is almost entirely `BUDGET_CHANGE` / `CAMPAIGN_PAUSE`
and predates the 72-hour episode cap now live on the daily stream. Use v2.

**Weekly-era exports (in this repo):** still useful as a second, narrower
corpus. Pair by epoch id:
`data/episodes/WR-2026-W21-PUB-E1.json` ↔
`data/outcomes/WR-2026-W21-PUB-E1.json`.
Shapes: [episodes](../data/episodes/README.md) ·
[outcomes](../data/outcomes/README.md).

```bash
ls data/episodes/    # weekly-era inputs
ls data/outcomes/    # weekly-era labels
```

---

## 2. Join inputs to labels

The rich bundle is already joined. Skip the first line (`_manifest`), then
`json.loads` per line. Features live under `input.payload`; labels under
`labels` keyed `"7"` / `"14"` / `"28"`.

```python
import json

records = []
for path in ("SN21_rich_training_v2.jsonl", "SN21_rich_training_v3.jsonl"):
    with open(path) as f:
        for line in f:
            obj = json.loads(line)
            if "_manifest" in obj:
                continue
            records.append((obj["input"]["payload"], obj["labels"]))

print(f"{len(records)} (payload, labels) pairs")
```

Weekly-era files still join on `episode_id` (both carry an `episodes` array):

```python
import json, glob, os

pairs = []
for ep_path in sorted(glob.glob("data/episodes/*.json")):
    out_path = os.path.join("data/outcomes", os.path.basename(ep_path))
    if not os.path.exists(out_path):
        continue                                   # not every epoch is revealed
    eps = {e["episode_id"]: e["input"]
           for e in json.load(open(ep_path))["episodes"]}
    for o in json.load(open(out_path))["episodes"]:
        if o["episode_id"] in eps:
            pairs.append((eps[o["episode_id"]], o))

print(f"{len(pairs)} (input, outcome) pairs")
```

> **One schema, several wrappings.** Weekly-era exports are `v1.9` with
> fields under `input`. The rich v2 bundle wraps the same ideas as
> `input.payload` (`schema_version: v2.0`). The live daily payload is v2.0
> with those fields at top level. Read `input.payload` when present, else
> `input`, else the top level, and the same code handles all three. See
> [MINER_MODEL_SPEC](./MINER_MODEL_SPEC.md). The container still emits
> `cost_delta_pct` / `conversions_delta_pct` / `efficiency_delta_pct`; map
> the v2 `cpa_delta_pct` (or conversion-value) label onto the efficiency
> head from the account's own goal.

---

## 3. Train and export weights

Any framework. What matters is the output shape: per episode, per horizon
(7/14/28), monotone **p10 ≤ p50 ≤ p90** for `cost_delta_pct`,
`conversions_delta_pct` and `efficiency_delta_pct`.

A worked starting point ships in the repo:

```bash
python scripts/train_example_model.py \
    --data-file data/training/training_episodes.json
```

> This is a **pipeline check on 10 episodes**, not a competitive model. It
> proves your loop runs; it will not clear the admission gate.

Scoring rewards calibrated *ranges*, not point guesses — quantile accuracy is
50% of the score and interval coverage another 10%. A confident, narrow, wrong
band scores far worse than an honest wide one. See
[SN21_SCORING](./SN21_SCORING.md).

---

## 4. Bake the weights into a container

The sandbox has **no network**, so everything must be inside the image.

```dockerfile
FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY model_weights.pkl predict.py ./     # weights INSIDE the image
ENTRYPOINT ["python", "-u", "predict.py"]
```

Contract: one episode JSON per line on **stdin** → one prediction JSON per line
on **stdout**. Budget: 3,072 MB virtual address space (the memory limit), 15 CPU-minutes per
basket (the address-space cap: [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md)).

---

## 5. Smoke-test locally, exactly as the subnet runs it

```bash
docker build -t sn21-miner:v1 .

# One real episode in, one prediction out
python - <<'EOF' > /tmp/one_episode.ndjson
import json
d = json.load(open("data/episodes/WR-2026-W21-PUB-E1.json"))
print(json.dumps(d["episodes"][0]["input"]))
EOF

docker run --rm -i --network none --memory 1g \
    sn21-miner:v1 < /tmp/one_episode.ndjson
```

`--network none` matters: it is how the subnet runs you, and it is the fastest
way to find a model that secretly phones home.

What to check: exactly one output line per input line; valid JSON; all three
horizons; p10 ≤ p50 ≤ p90 on every metric. **A container that exits 0 while
printing nothing usable counts as zero predictions** — it is recorded as a
missed day, not an error.

---

## 6. Score yourself before you ship

```bash
python scripts/score_predictions.py \
    --training-data data/training/training_episodes.json --run-baseline
```

`--run-baseline` is the part that matters: admission requires **beating the
naive baseline** and covering **≥90%** of what the reference model covers. If
you do not beat the baseline locally, you will not pass the gate.

> **Accuracy caveat.** `score_predictions.py` implements the weekly-era
> scorer. It is directionally right — same four components, same quantile
> emphasis — but the live daily formula weights quantile 0.50 / coverage 0.10 /
> direction 0.15 / goal 0.15, renormalised over 0.90, and scores direction and
> goal on the **account's own goal metric**. Use it to catch regressions, not
> to predict your exact live score.

---

## Then what

Publish and commit the digest: [quickstart §5](./miner_quickstart.md#5-publish-your-image-and-commit-the-digest).
Confirm it landed: [quickstart §5b](./miner_quickstart.md). How you get paid:
[SN21_REWARDS](./SN21_REWARDS.md).
