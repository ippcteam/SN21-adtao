# SN21 — Miner Quickstart (daily stream)

> **Reading order:** [Why daily](./SN21_WHY_DAILY.md) →
> [Transition plan](./SN21_TRANSITION_PLAN.md) → this quickstart →
> [Training](./SN21_TRAINING.md) → [Scoring](./SN21_SCORING.md) → [Verifying](./SN21_VERIFYING.md) → [Rewards](./SN21_REWARDS.md) →
> [Staking](./SN21_STAKING.md) → [Model spec](./MINER_MODEL_SPEC.md)

**For:** Miners joining SN21 on Bittensor  
**Subnet:** SN21 on mainnet `finney`, netuid **21**  
**Validator URL:** https://validator.adtao.io  
**Model contract:** [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md)  
**Rules:** [SN21_SCORING.md](./SN21_SCORING.md) · [SN21_REWARDS.md](./SN21_REWARDS.md) · [SN21_STAKING.md](./SN21_STAKING.md) · [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md)

SN21 runs on mainnet `finney`, netuid **21**, only. Testnet netuid 466 is not run: no basket is served there and no model registered there is scored. Every command below targets finney 21. (Clarified 2026-11-22: earlier versions used testnet 466 in the examples, and a miner registered there thinking it was the start.)

> **Weekly `hope-miner` prediction commits are obsolete.** You no longer submit a sealed prediction bundle each week. You ship a **container image**; the subnet runs it against each **daily basket**. Cutover dates: [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md).

---

## 1. What you're doing

Each day the subnet reveals a **basket** of real Google Ads account changes (episodes). Your admitted **model container** is executed in a sandbox against that basket. Outputs are locked as your predictions **before** outcomes exist.

Later, each prediction is scored once at **7 / 14 / 28 days** (+ settle window). Scores feed a moving-average **standing**; emissions follow a published **weight curve**. See scoring & rewards docs above.

You output **probabilistic distributions** (P10/P50/P90), not point estimates. Domain knowledge helps; the core task is calibrated prediction.

---

## 2. Register on the subnet (still required)

You **must** register on-chain to participate and earn emissions. Registration burns a small amount of TAO.

### Step 1: Install tooling

```bash
git clone https://github.com/ippcteam/SN21-adtao.git
cd SN21-adtao
pip install -e ".[miner]"
```

You also need **Docker** to build and test your model image locally.

### Step 2: Create wallet and register

```bash
# Create a coldkey (the keys-of-keys for your wallet)
btcli wallet new_coldkey --wallet.name my_miner
```

`btcli` will prompt you for three things — what to enter:

| Prompt | What to enter |
|---|---|
| `Enter the path to the wallets directory:` | Press **Enter** to accept the default `~/.bittensor/wallets/` |
| `Choose the number of words [12/15/18/21/24]:` | Type `12` and Enter (12 is the default; gives 128 bits of entropy) |
| `Specify password for key encryption:` | Pick a strong password and **save it in your password manager**. You'll need it for every chain transaction. |
| `Retype your password:` | Same password again |

**Scripting / CI tip:** to avoid the wallet-path prompt entirely, pass
`--wallet-path ~/.bittensor/wallets` explicitly on every `btcli wallet`
and `btcli subnet` command. The default works for interactive users; the
explicit flag is the only reliable form under `cron`, `docker run -i`,
or any non-TTY environment where stdin is closed.

**The mnemonic prints to your terminal.** Read it from the screen and
write it directly into your password manager. **Never copy/paste it
anywhere else** — terminal output goes to scrollback, screenshot tools,
clipboard managers. After saving, run `clear` to wipe scrollback.

```bash
# Create a hotkey under that coldkey (the per-purpose signing key)
btcli wallet new_hotkey --wallet.name my_miner --wallet.hotkey default
```

Same flow — choose `12` words, save the mnemonic in your password
manager, run `clear`. The hotkey is stored unencrypted (no password
prompt), which is intentional — it's for automated signing.

```bash
# Register on SN21 (mainnet finney, netuid 21)
btcli subnet register --netuid 21 \
    --wallet.name my_miner --wallet.hotkey default \
    --subtensor.network finney
```

This shows the registration cost (it varies, read it there), asks
`Do you want to continue? [y/n]:` (type `y`), then prompts
`Enter your password:` — that's the **coldkey password** from the
first command above.

```bash
# Verify registration
btcli subnet metagraph --netuid 21 --subtensor.network finney
```

The Rich-formatted table truncates the SS58 column to `5…` on most
terminals. To confirm your full hotkey is registered, drop into Python:

```python
import bittensor as bt
mg = bt.Subtensor(network='finney').metagraph(netuid=21)
print('your hotkey present:', '<your-ss58>' in mg.hotkeys)
print('your UID:', mg.hotkeys.index('<your-ss58>') if '<your-ss58>' in mg.hotkeys else 'NOT REGISTERED')
```

> **Validator-side delay.** The validator's authentication cache refreshes
> the metagraph every ~2 minutes. Brand-new registrations may see a
> `403 Hotkey not registered on subnet` from the validator for up to
> that long after the on-chain registration lands. Wait 2–3 minutes and
> retry.

**SN21-specific community channel:**
[adtao SN21 #general](https://discord.com/channels/799672011265015819/1489651673944297472)
— for protocol questions, announcements, and operator support.

Registration costs TAO and the price varies: see the `btcli subnet register` output for the live cost.

### Step 3: Generate an ed25519 signing key (required, one-time)

Your hotkey↔ed25519 binding is still required for miner identity and
authenticated validator API access (e.g. training endpoints).

```bash
python scripts/sn21_keys.py generate \
    --role miner \
    --output ~/sn21-miner.pem
# Prints the ed25519 public key (safe to share). The private PEM
# stays on disk at ~/sn21-miner.pem (mode 0600). Save the file or
# its contents in a password manager — losing it means you can't
# sign new authenticated requests.
```

### Step 4: Register the ed25519 binding on chain (one-time)

Tells the chain: "ed25519 public key X belongs to my hotkey."

```bash
python scripts/sn21_keys.py register \
    --role miner --network finney --netuid 21 \
    --wallet-name my_miner --wallet-hotkey default \
    --key ~/sn21-miner.pem
# Prompts:
#   "Submit registration commit? [y/N]" → type 'y'   (or pass --yes)
#   coldkey password (the one you set in Step 2)
# On success, prints `success: True`, `block: <N>`, and `extrinsic_hash:
# 0x...`. Save the block number — useful for audit.
```

**Scripting / cron note:** add `--yes` to skip the interactive prompt.
The script also auto-confirms when stdin isn't a TTY.

> **Commitments slot is last-write-wins.** Later model-digest commits
> overwrite the registration payload at chain *head*. Validators keep your
> binding via the registration index / lookback — this is expected. Capture
> the `block:` / `extrinsic_hash:` from the register command for audit.

---

## 3. The daily cycle (how submission works now)

**Daily wall clock:** miner submissions follow a **midnight EST** cut-off each day. That is the day boundary for the daily basket / prediction-lock cycle (not UTC unless stated elsewhere).

| Step | Who | What |
| :---- | :---- | :---- |
| 1 | **You** | Build an OCI/Docker image that implements the model contract |
| 2 | **You** | Push it to a registry the subnet can pull; commit `sn21-model:v1:<repo>@sha256:<digest>` on chain |
| 3 | **Subnet** | Runs the **backtest gate** on a held-out corpus — must beat the published naive baseline by 5% |
| 4 | **Subnet (daily)** | Executes your admitted image against that day’s basket (`--network=none`, 3,072 MB virtual memory / 15 CPU-min) |
| 5 | **Subnet** | Locks stdout predictions; scores later at 7 / 14 / 28 (+ settle) |

Full contract: [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md).  
You do **not** fetch live baskets and POST predictions yourself — the operator sandbox runs your image.

Cover every episode of each day's basket: each one you leave out is charged by the absence penalty — see [SN21_REWARDS.md](./SN21_REWARDS.md).

---

## 4. Build and test your model container

### Contract (stdin / stdout)

- **In:** one episode JSON per line on **stdin**
- **Out:** one prediction JSON per line on **stdout**
- Horizons: **`7`**, **`14`**, **`28`**
- Per horizon: monotone p10/p50/p90 for `cost_delta_pct`, `conversions_delta_pct`, `efficiency_delta_pct`; plus `goal_miss_probability` and `instability_risk` in `[0, 1]` (accepted, **not scored** — no ground truth)
- **No network** inside the sandbox — bake weights / constants into the image
- Budget: **3,072 MB virtual address space** (the memory limit), **15 CPU-minutes** per daily basket (the address-space cap and how to test with it: [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md))

### Reference image

```bash
cd reference_model
docker build -t sn21-reference-model:v1 .
```

Smoke-test the contract locally:

```bash
# One fake episode line (shape only — use real training payloads for quality)
printf '%s\n' '{"episode_id":"demo","action_type":"BUDGET_CHANGE","from_value":100,"to_value":120}' \
  | docker run --rm -i --network=none --memory=3g --read-only sn21-reference-model:v1
```

You should see one JSON line with `episode_id` and `horizons.7` / `.14` / `.28`.

The production sandbox runs with no network, a read-only root and the 3,072 MB
address-space cap (how to test with it: [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md)).

### Prediction line shape

```json
{
  "episode_id": "37b646dcdf02bd6e",
  "horizons": {
    "7": {
      "cost_delta_pct": {"p10": -0.05, "p50": -0.025, "p90": 0.01},
      "conversions_delta_pct": {"p10": -0.06, "p50": -0.035, "p90": 0.005},
      "efficiency_delta_pct": {"p10": -0.03, "p50": 0.01, "p90": 0.04},
      "goal_miss_probability": 0.30,
      "instability_risk": 0.15
    },
    "14": { "...": "same keys" },
    "28": { "...": "same keys" }
  }
}
```

Deltas are fractional relative change from the pre-window baseline:

```
delta = (post_window_avg - pre_window_avg) / pre_window_avg
```

A prediction of `cost_delta_pct.p50 = -0.05` means “I expect daily cost ~5% lower than the pre-window average.” Keep `p10 ≤ p50 ≤ p90`.

---

## 5. Publish your image and commit the digest

### Push a digest-pinned image

```bash
# Example — use your registry namespace
docker tag sn21-reference-model:v1 ghcr.io/<you>/sn21-miner:v1
docker push ghcr.io/<you>/sn21-miner:v1

# Record the repo digest (must match what you commit)
docker inspect --format='{{index .RepoDigests 0}}' ghcr.io/<you>/sn21-miner:v1
# → ghcr.io/<you>/sn21-miner@sha256:<64 hex>
```

### On-chain commitment format

```
sn21-model:v1:<repo>@sha256:<64hex>
```

Example:

```
sn21-model:v1:ghcr.io/you/sn21-miner@sha256:0123abcd...  (64 hex chars)
```

How to commit it (no dedicated CLI yet — python SDK, same wallet as
registration):

```python
import bittensor as bt
wallet = bt.wallet(name="my_miner", hotkey="default")
sub = bt.subtensor(network="finney")
sub.commit(wallet=wallet, netuid=21,
           data="sn21-model:v1:ghcr.io/<you>/sn21-miner@sha256:<64hex>")
# Verify what actually landed (last write wins):
print(sub.get_commitment(netuid=21, uid=<your_uid>))
```

> **Protect your model: commit BEFORE the image is publicly pullable.**
> Precedence over a model belongs to whoever committed it first on chain, and
> that is also how ties between identical models are settled. If your image is
> public before your commitment lands, anyone watching the registry can commit
> your digest ahead of you — the digest is content-addressed, so re-pushing
> your bytes to their own repo does not change it. The safe order:
>
> 1. push to a **private** repo and take the digest from `RepoDigests`
> 2. commit `sn21-model:v1:<repo>@sha256:<digest>` on chain
> 3. **then** make the repo public
>
> An intake sweep that runs while the repo is still private simply fails to
> pull and retries later — a pull failure is never a permanent verdict, only a
> gate result is. Rebuilding your own image later is also safe: identity over
> a behaviour follows the published daily record, not just commit order, so a
> rebuild does not reset your seniority to someone who copied the old build.

Rules (enforced by `hope/backtest/model_registry.py`):

- Repo lowercase, no image tag on the name segment (digest pins the bits)
- Digest exactly `sha256:` + 64 hex
- Keep the full string short enough for the Commitments Raw field (~128 bytes)

Updating your model = **new digest** = re-enters the backtest gate.

Stopping your model (from the run of 2026-12-20) = commit `sn21-model:v1:stop`
with the same call. From the first run that reads it you are not run, charged or paid, for at least 7 run
days; commit a model to start again. Full rule:
[MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md), "Stopping your model".

> **Intake / gate.** The subnet pulls by digest, verifies `RepoDigests`, and
> runs the admission gate (beat naive baseline on the held-out corpus).
> The published verdict carries the gate's pooled scores and the same
> scores per horizon (7 / 14 / 28), so a miner can see which horizon is weak.
> Coordinate publication with the AdTAO operator via Discord if you need the
> current intake window or registry allow-list details while tooling lands.
> Gate results are published when admission completes.

---

## 5b. Check your submission actually landed

Four checks, in the order things can fail. Where a self-serve surface does not
exist yet, the interim path is the operator via Discord — stated plainly rather
than pretending a CLI exists.

**1. Is the digest commitment on chain for your hotkey?**

```python
import bittensor as bt
sub = bt.subtensor(network="finney")
print(sub.get_commitment(netuid=21, uid=<your_uid>))
# Expect exactly: sn21-model:v1:<repo>@sha256:<64hex>
```

The Commitments slot is last-write-wins: whatever this prints is what the
subnet will pull. If it shows an older digest, re-commit.

**2. Did intake pull the matching image?**

Intake pulls by digest and verifies the image's `RepoDigests` against your
commitment; a registry serving different bits fails intake. Pull-failures and
digest mismatches are surfaced with the gate result (below). Self-check first:

```bash
docker pull <repo>@sha256:<digest>   # if this fails publicly, intake fails too
```

**3. Did your model pass the admission gate?**

The gate (beat the naive baseline's gate score by 5%; predict ≥90% of the outcomes the baseline is scored on)
is run by the operator when a new digest lands. Results are announced in the
Discord miner channel and on [adtao.io/sn21](https://adtao.io/sn21/) as
admission completes. There is no self-serve gate API yet — interim path is the
Discord announcement or asking the operator. *(Code TODO: publish per-digest
gate verdicts to the site automatically.)*

The **registration status feed** (`registration-status`, published daily on
the same host as the receipts) has one record per hotkey: `current_digest`
(the first 16 hex characters of the digest you committed), `status`
(`active` = admitted and run, `pending` = committed and awaiting a verdict,
`rejected` = judged and not passed), `scored`, and, for an admitted model not
yet scored, `first_settle_date`. `active` with a future `first_settle_date` is
normal settlement lag, not a fault. A hotkey whose owner stopped it
(`sn21-model:v1:stop`) reads `status: stopped`, with `stopped_from` and
`can_restart_from` (MINER_MODEL_SPEC.md, "Stopping your model").

From the run of **2026-10-30** (rule amendment, published 2026-10-23), a
`pending` or `rejected` record can also carry `running_digest`: your last
admitted model, which keeps running and being scored until the new one is
admitted. See [SN21_REWARDS.md](./SN21_REWARDS.md), "Absence and model
updates".

From the run of **2026-11-10** (rule amendment of 2026-11-09, effective with the run of 2026-11-16), a
record whose committed digest is the one running also carries `model_since`,
`days_unchanged` and `not_run_from`: a model unchanged for 40 days is not run
from `not_run_from` on. See [SN21_REWARDS.md](./SN21_REWARDS.md), "Models
unchanged for 40 days".

From 2026-11-13 every record also carries `strikes`: the strikes in the last 14
runs, the count eviction uses (eviction rule, in force from the run of
2026-11-17). An evicted hotkey carries `evicted_on`, the first run it is not
paid, and `returns_from`, the first run whose clean result can bring it back.
Like every date in this feed, both are run days. See [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md) §5.

**4. Is your model being run each day, and did the day count?**

Per-day, per-miner coverage (`episodes_in` / `predictions_out`) is recorded by
the validator's shadow ledger. A day counts as **submitted** when
`predictions_out / episodes_in ≥ 0.75` — delivered predictions, not "the
container exited 0". **Champion vs earner.** Earning is the rank curve; the *champion* (the model
that runs live) is a separate, stricter rule — the two seats are explained in
[SN21_REWARDS §champion-vs-earner](./SN21_REWARDS.md). Champion status is
published alongside standing on the leaderboard.

The leaderboard at
[adtao.io/sn21](https://adtao.io/sn21/) shows standing / rank / champion as the
daily cutover lands there this week; until then coverage questions go to the Discord
miner channel and are answered from the ledger.

---

## 5c. Verify your score (once scores exist)

Daily scores settle since 16 August. You can recompute your own scores and
check they match ours:

```bash
python scripts/verify_day.py --url https://hope-bittensor-api.onrender.com --day 2026-08-18
```

`"ok": true` means every one of your scores reproduces from the published
outcomes and your own published predictions. A failure names the exact entry
that disagrees.

No tooling needed for a quick look: <https://adtao.io/sn21/miner-status>
shows your scored entries per day and your win/lose by change type against
the field, straight from the same receipts.

Full walkthrough, including reading the on-chain root yourself and what to do
when a check fails: **[SN21_VERIFYING.md](./SN21_VERIFYING.md)**.

---

## 6. Train before you ship

> **Full end-to-end training path:** [SN21_TRAINING.md](./SN21_TRAINING.md)
> — data → join → train → containerise → smoke test → self-score.

Train on the **rich bundles**: v2 (29,129 reconstructed daily-stream
episodes, windows 15 Jun – 4 Aug) and v3 (7,132 episodes, windows 5 – 14 Aug,
with `account_state.goal_basis` inline). All change types — not only budget /
pause; those types are already in live daily baskets from **20 August 2026**.
Weekly-era public exports under `data/episodes/` / `data/outcomes/` and the
in-repo sample remain available but will not prepare you for that population:

```bash
curl -L -o SN21_rich_training_v2.jsonl \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v2-2026-08/SN21_rich_training_v2.jsonl
curl -L -o SN21_rich_training_v3.jsonl \
  https://github.com/ippcteam/SN21-adtao/releases/download/training-v3-2026-09/SN21_rich_training_v3.jsonl

# Bundled sample — a PIPELINE CHECK only (10 episodes). A model trained
# on this alone will not clear the gate; train on the v2 bundle.
python scripts/train_example_model.py \
    --data-file data/training/training_episodes.json

# Authenticated training API (hotkey-signed; same auth shape as before)
# GET https://validator.adtao.io/training/episodes
```

Bake the trained weights **into your container**. The sandbox has **no network**,
so the image must be self-contained.

Cutover training + live baskets: [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md)
(from **4 August 2026** — the first live basket, `BD-2026-08-03`, covers
Monday 3 August and was delivered on Tuesday 4 August).

---

## 7. What an episode looks like

Episodes describe account state before interventions. Fields include metadata,
account state, a 60-day pre-window baseline plus an 8-week history series,
detected archetypes when present, and an action bundle (single change or a
**composite** window). Full field list and counts:
[SN21_TRAINING.md](./SN21_TRAINING.md).

Launch types already in live baskets:

| Type | Key signal |
|------|------------|
| `BUDGET_CHANGE` | `from_value` / `to_value` (daily budget) |
| `BID_STRATEGY_CHANGE` | strategy `from` / `to` — expect learning-period volatility |
| `TARGET_VALUE_CHANGE` | new tCPA/tROAS vs current |
| `CAMPAIGN_PAUSE` | spend change ≈ −100% |

These types are already in the v2 training bundle **and** in live baskets
from **20 August 2026**: `NEGATIVE_KEYWORD_ADD` / `REMOVE`, `CRITERION_*`,
`GEO_CHANGE`, `SCHEDULE_CHANGE`, `AUDIENCE_CHANGE`, `ASSET_CHANGE`,
`KEYWORD_ADD` / `REMOVE`, `AD_*`, `ADGROUP_*`, `DEMOGRAPHIC_CHANGE`,
`DEVICE_TARGETING_CHANGE`, `PLACEMENT_CHANGE`, and composite windows
(`transition_key` starts `COMPOSITE:`). Predict the **net** effect.

`coverage_status = "trust_enriched"` episodes may include archetypes, guardrails,
health, and portfolio context — use them when present. v2 records carry
`account_state.archetypes` on 84% of rows and `source_mix` (`user` vs `system`)
on every bundle.

Full field walkthrough examples remain in repo training JSON and public episode
exports; the **execution contract** is NDJSON in → NDJSON out as in §4.

---

## 8. How you get paid (pointers)

| Topic | Doc |
| :---- | :---- |
| Per-prediction score & standing | [SN21_SCORING.md](./SN21_SCORING.md) |
| Weight curve & champion | [SN21_REWARDS.md](./SN21_REWARDS.md) |
| Alpha hold ramp | [SN21_STAKING.md](./SN21_STAKING.md) |
| Cutover dates, bridge, indicative burn | [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md) |

**Current requirement (since 8 September 2026):** hold **≥700 alpha** on your
miner and be delivering daily predictions via your admitted container. The
hold steps to **1,000 alpha on 15 September 2026**. The full ramp schedule is
in [SN21_STAKING.md](./SN21_STAKING.md); scoring does not require the hold —
payment does. From the 14 September 2026 run the hold is enforced on the
weight vector: a hotkey below the day's hold is not seated in the paid set
that day and the next-ranked miner who meets the hold takes the seat, so the
paid set keeps its published size. The allocation audit's `alpha_hold` block
shows the floor and the alpha read for every hotkey found below it.

**Earning rules active since 26 August 2026** (details and reasoning in
[SN21_REWARDS.md](./SN21_REWARDS.md), "Earning-set activation"):

1. **Identical models pay once.** If two or more hotkeys run the same model
   (same digest, or byte-identical predictions in the published receipts),
   only the earliest submission earns. The others stay on the leaderboard
   and become payable again as soon as they run a distinct model.
2. **7 scored days before payment.** A hotkey enters the paid earning set
   once it has scored entries on at least 7 distinct settle days. Scores
   count from your first settled entry; keep your model running and the
   maturing horizons build your track record.

Neither rule ever changes past days, scores, or receipts.

**Standing rule change from the 17 September 2026 run** (details in
[SN21_SCORING.md](./SN21_SCORING.md), "Current model, current form"): entries
from a model you replaced are weighted down in proportion to the evidence
your current model has shown, reaching a quarter once it carries 250
prediction-mass, and the field mean counts one hotkey per copy group. Ageing,
half-life, window and prior are unchanged. The model you are running is what
ranks you.

Burn rates in the transition plan are **planned and indicative only** and may
change to protect alpha for holders.

---

## 9. Validator API (still useful)

Base URL: **`https://validator.adtao.io`**

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| `GET` | `/health` | None | Service health / status |
| `GET` | `/training/episodes` | Hotkey | Training data |
| `GET` | `/training/summary` | Hotkey | Training stats |

Daily basket execution is **not** via HTTP prediction POST. Authenticated
requests (when `REQUIRE_SIGNATURES=true`) need:

| Header | Value |
|---|---|
| `X-Miner-Hotkey` | Your SS58 hotkey |
| `X-Miner-Nonce` | Unix timestamp within validator skew window |
| `X-Miner-Signature` | sr25519 over the canonical message |

Canonical construction: `hope/validator/api/auth.py:verify_miner`.

---

## 10. Troubleshooting

### `validator returns 403 Hotkey not registered on subnet`

You haven't run `btcli subnet register`, or the metagraph hasn't refreshed.
Confirm:

```bash
btcli subnet metagraph --netuid 21 --subtensor.network finney
```

### `verify-reg` says "no Raw payload at the latest block"

Expected after a later commitment (e.g. model digest) overwrites head.
Use the `--block-hash` from your original `sn21_keys.py register` success
output against an archive RPC, or trust the validator registration index.

### "do I need my coldkey password every time?"

No. Only coldkey-signed extrinsics (`btcli subnet register`, binding register,
etc.). Hotkey signing for routine commits does not prompt for the coldkey password.

### `btcli ... --quiet` returns no output — did it work?

Avoid `--quiet` here. Verify with:

```bash
btcli wallet overview --wallet.name my_miner --subtensor.network finney
btcli subnet metagraph --netuid 21 --subtensor.network finney
```

### `bittensor.MaxRetriesExceeded` / `keepalive ping timeout`

Public RPCs flake under load. Retry 2–3 times on a fresh WebSocket.

### `Subnet mechanism ... does not exist`

`--bt-network` / `--netuid` mismatch. SN21 is `finney` + `21`.

### Container runs locally but produces zero predictions on a basket

Non-JSON lines are ignored. Ensure every episode gets a valid JSON prediction
line with `episode_id` and `horizons`. Crashes / OOM / timeout → **no scores
that day**, and every uncovered episode is charged by the absence penalty.
Cover every episode.

### Image fails the gate

Admission requires beating the published naive baseline's gate score by 5% on the
held-out corpus, and predicting ≥90% of the outcomes the baseline is scored on
(see MINER_MODEL_SPEC.md §3). Re-train, widen calibration, use action
magnitudes for direction, rebuild, and commit a **new digest**.

### Other common symptoms

| Symptom | Likely cause | Fix |
|---|---|---|
| Registered + staked but **never scored**; admission verdict `no_scoreable_predictions` | Your container runs but its output does not match the prediction contract, so every line is dropped | Emit **one JSON object per line on stdout**: `{"episode_id": "...", "horizons": {"7": {...}, "14": {...}, "28": {...}}}`. Echo `episode_id` back exactly; horizon keys are the strings `"7"`/`"14"`/`"28"`; each horizon needs monotone `p10`/`p50`/`p90` for **all three** metrics (`cost_delta_pct`, `conversions_delta_pct`, `efficiency_delta_pct`) plus `goal_miss_probability` and `instability_risk` in `[0,1]`. No nulls/NaN, no point estimates, no log lines on stdout. Run your image against a sample basket and confirm every line parses before re-committing. |
| Digest mismatch at intake | Registry tag moved after you committed | Re-commit the digest you actually pushed; never rely on tags |
| Paid nothing despite scoring | Below the 250-unit evidence floor, below the score threshold, or stake below the day's alpha hold | Check standing and the [staking ladder](./SN21_STAKING.md) |
| **Score** fell after missed days | Absence penalty (from 2026-08-24 amendment): every uncovered episode of a subnet-run day enters your standing as a full-weight zero | Cover every day fully; the charge log is public at `/v1/daily/absence-penalties` — see [SN21_REWARDS.md](./SN21_REWARDS.md) |
| Evicted | 5 miner-fault failed days in a rolling 14 | Fix the container; return after 7 days on a clean run |
| `verify_day` says `score_reproduction` FAIL | Your recomputed score differs from the published one | The output names the entry — post the diff in the Discord miner channel; see [SN21_VERIFYING.md](./SN21_VERIFYING.md) |

---

## 11. Quick reference

| Item | Value |
|------|-------|
| Subnet | SN21, mainnet `finney`, netuid 21 (testnet 466 is not run) |
| Validator | https://validator.adtao.io |
| What you submit | OCI image + on-chain `sn21-model:v1:<repo>@sha256:…` |
| Execution | Operator sandbox daily; stdin/stdout NDJSON |
| Horizons | 7, 14, 28 (+ 2-day settle) |
| Budget | 3,072 MB virtual memory / 15 CPU-min per basket |
| Scoring | [SN21_SCORING.md](./SN21_SCORING.md) |
| Rewards | [SN21_REWARDS.md](./SN21_REWARDS.md) |
| Staking | [SN21_STAKING.md](./SN21_STAKING.md) |
| Cutover | [SN21_TRANSITION_PLAN.md](./SN21_TRANSITION_PLAN.md) |
| Model contract | [MINER_MODEL_SPEC.md](./MINER_MODEL_SPEC.md) |
| Reference image | `reference_model/` |

---

*Weekly epoch quickstart material (per-epoch `hope-miner` TimelockEncrypted
bundles, Monday–Sunday mining windows, Tier-2/3 archives) is retired. Registration
and ed25519 binding steps above remain authoritative.*
